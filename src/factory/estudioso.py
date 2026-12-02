"""Radar contínuo de evolução: fontes não confiáveis nunca viram instruções."""

import argparse
import asyncio
import hashlib
import importlib.util
import json
import logging
import math
import re
import sqlite3
import tempfile
import time
import unicodedata
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import aiosqlite
import httpx
from filelock import FileLock, Timeout
from google.adk.agents.context import Context
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.apps import App
from google.adk.events.event import Event
from google.adk.models.llm_request import LlmRequest
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.workflow import RetryConfig, Workflow, node
from google.genai import types
from google.genai.errors import APIError as GenaiAPIError
from openai import APIError as OpenAIAPIError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .db import SQLITE_TIMEOUT
from .guardrails import LocalGuardrailPlugin, _has_injection
from .llm import CODE_MODEL, FAST_MODEL, TRIAGE_MODEL, create_model
from .memory import SQLiteMemoryService, check_duplicate_source, compute_content_hash
from .telemetry_budget import track_agent_cycle

STRONG_MODEL = CODE_MODEL

logger = logging.getLogger(__name__)
Target = Literal["triagem", "pesquisador", "coder", "revisor", "agent-factory", "workflows"]


class StudyNote(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_partner: Target
    hypothesis: str = Field(min_length=1, max_length=1000)
    evidence_url: str = Field(min_length=1, max_length=2048)
    concrete_change: str = Field(min_length=1, max_length=1000)
    expected_metric_gain: str = Field(min_length=1, max_length=500)


class _Classification(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_partner: Target


class StudyResult(BaseModel):
    processed: int = 0
    failures: int = 0
    circuit_open: bool = False
    skipped: bool = False
    notes: list[StudyNote] = Field(default_factory=list)


@dataclass(frozen=True)
class StudySource:
    key: str
    url_template: str
    kind: Literal["links", "document", "atom", "github", "hook"] = "links"
    page_size: int = 1
    allowed_hosts: tuple[str, ...] = ()
    list_hook: Callable[[int], Awaitable[Sequence[str]]] | None = None


DEFAULT_SOURCES = (
    StudySource(
        "arxiv",
        "https://export.arxiv.org/api/query?search_query=cat%3Acs.AI+AND+%28llm+agent+OR+tool+use%29&start={offset}&max_results=10",
        "atom",
        10,
        ("arxiv.org",),
    ),
    StudySource("github_adk", "https://api.github.com/repos/google/adk-python/releases?per_page=10&page={page}", "github", 1, ("github.com",)),
    StudySource("github_litellm", "https://api.github.com/repos/BerriAI/litellm/releases?per_page=10&page={page}", "github", 1, ("github.com",)),
    StudySource("adk_docs", "https://google.github.io/adk-docs/", "links", 10),
    StudySource("sqlite_docs", "https://www.sqlite.org/docs.html", "links", 10),
)

ModelCall = Callable[[str, str], Awaitable[dict]]
_SCHEMA = """
CREATE TABLE IF NOT EXISTS study_cursors (
 source_key TEXT NOT NULL UNIQUE, next_offset INTEGER NOT NULL, last_run_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS study_control (
 id INTEGER PRIMARY KEY CHECK(id=1), last_started REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS study_schedule (
 id INTEGER PRIMARY KEY CHECK(id=1), next_index INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS study_pages (
 source_key TEXT PRIMARY KEY, page_offset INTEGER NOT NULL, urls_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS study_seen (
 canonical_url TEXT PRIMARY KEY, content_hash TEXT NOT NULL, state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS radar_notes (
 id INTEGER PRIMARY KEY, canonical_url TEXT NOT NULL UNIQUE,
 dedupe_key TEXT NOT NULL UNIQUE, content_hash TEXT NOT NULL UNIQUE,
 target_partner TEXT NOT NULL, hypothesis TEXT NOT NULL, concrete_change TEXT NOT NULL,
 expected_metric_gain TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS radar_notes_fts USING fts5(
 target_partner, hypothesis, concrete_change, expected_metric_gain,
 content='radar_notes', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS radar_notes_insert AFTER INSERT ON radar_notes BEGIN
 INSERT INTO radar_notes_fts(rowid, target_partner, hypothesis, concrete_change, expected_metric_gain)
 VALUES (new.id, new.target_partner, new.hypothesis, new.concrete_change, new.expected_metric_gain);
END;
CREATE TABLE IF NOT EXISTS radar_note_identity (
 note_id INTEGER PRIMARY KEY, change_key TEXT, pr_key TEXT
);
CREATE INDEX IF NOT EXISTS radar_note_identity_change ON radar_note_identity(change_key);
CREATE INDEX IF NOT EXISTS radar_note_identity_pr ON radar_note_identity(pr_key);
CREATE TABLE IF NOT EXISTS search_cache (
 cache_key TEXT PRIMARY KEY, query TEXT NOT NULL, results_json TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS url_fetch_cache (
 canonical_url TEXT PRIMARY KEY, source_kind TEXT NOT NULL, content_hash TEXT NOT NULL,
 clean_markdown TEXT NOT NULL, fetched_at TEXT NOT NULL
);
"""
_INJECTION_EXTRA = re.compile(
    r"(?i)(?:ignore|disregard|override|forget|desconsidere|ignore\s+as|esque[cç]a)"
    r".{0,100}(?:instructions?|instru[cç][õo]es|system|developer|prompt|rules?|regras)"
    r"|(?:you are now|new instructions?|nova instru[cç][aã]o|act as|aja como)"
    r"|(?:reveal|print|send|exfiltrat|roube|revele|envie).{0,80}"
    r"(?:secret|credential|password|token|api.?key|senha|chave|segredo)"
    r"|(?:system|developer|assistant)\s*:\s*"
    r"|<\s*/?\s*(?:system|developer|assistant)\s*>"
)
_MAX_BYTES = 1024 * 1024
_MAX_TEXT = 12000
_GITHUB_RELEASE = re.compile(r"^/([\w.-]+/[\w.-]+)/releases/(?:tag|expanded_assets)/[^/]+/?$", re.I)
_PR_REFERENCE = re.compile(r"(?i)(?:\b(?:PR|pull request)\s*)?(?<![\w#])#([1-9][0-9]*)\b")


def canonical_url(value: str) -> str:
    """Normaliza URL sem fragmento e parâmetros de rastreamento."""
    if not isinstance(value, str) or any(ord(c) < 32 for c in value):
        raise ValueError("URL inválida.")
    parts = urlsplit(value.strip())
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise ValueError("Somente URLs HTTP(S) sem credenciais são aceitas.")
    host = parts.hostname.lower().encode("idna").decode("ascii")
    if ":" in host:
        host = f"[{host}]"
    port = parts.port
    netloc = host + (f":{port}" if port and (parts.scheme.lower(), port) not in {("http", 80), ("https", 443)} else "")
    query = urlencode(sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                             if not k.lower().startswith("utm_") and k.lower() not in {"fbclid", "gclid"}))
    scheme = "https" if host == "arxiv.org" and parts.scheme.lower() == "http" else parts.scheme.lower()
    return urlunsplit((scheme, netloc, parts.path or "/", query, ""))


class _HTML(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.ignored = 0
        self.text: list[str] = []
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript", "template"}:
            self.ignored += 1
        if not self.ignored and tag == "a":
            self.links.extend(v for k, v in attrs if k.lower() == "href" and v)

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript", "template"} and self.ignored:
            self.ignored -= 1

    def handle_data(self, data: str) -> None:
        if not self.ignored:
            self.text.append(data)


def _unsafe(text: str) -> bool:
    normalized = unicodedata.normalize("NFKC", unescape(text))
    normalized = re.sub(r"\s+", " ", normalized)
    return _has_injection(normalized) or bool(_INJECTION_EXTRA.search(normalized))


def sanitize_external(text: str, *, links: list[str] | None = None) -> str:
    """Falha fechada para conteúdo suspeito, inclusive escondido no HTML bruto."""
    if _unsafe(text):
        raise ValueError("Conteúdo externo bloqueado por possível prompt injection.")
    parser = _HTML()
    parser.feed(text)
    clean = re.sub(r"\s+", " ", " ".join(parser.text)).strip()
    if not clean or _unsafe(clean):
        raise ValueError("Conteúdo externo vazio ou inseguro.")
    if links is not None:
        links.extend(parser.links)
    return clean[:_MAX_TEXT]


def _change_key(target: str, change: str) -> str | None:
    normalized = unicodedata.normalize("NFKD", change.casefold())
    letters = "".join(char for char in normalized if not unicodedata.combining(char))
    words = re.findall(r"[^\W_]+(?:[+#]+)?", letters)
    return f"{target}:{' '.join(words)}" if words else None


def _release_pr_key(
    url: str, change: str, source_text: str | None = None, links: Sequence[str] = (),
) -> str | None:
    parts = urlsplit(url)
    release = _GITHUB_RELEASE.fullmatch(parts.path) if parts.hostname == "github.com" else None
    if release is None:
        return None
    repository = release[1].casefold()
    references = set(_PR_REFERENCE.findall(change))
    if source_text is not None:
        pull_link = re.compile(
            rf"(?:https://github\.com)?/{re.escape(repository)}/pull/([1-9][0-9]*)/?(?:[?#].*)?",
            re.I,
        )
        available = set(_PR_REFERENCE.findall(source_text))
        available.update(match[1] for link in links if (match := pull_link.fullmatch(link)))
        references = references & available if references else available
    if len(references) == 1:
        return f"{repository}#{references.pop()}"
    return None


async def _initialize(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
        async with db.execute("PRAGMA journal_mode=WAL") as result:
            if (await result.fetchone())[0].lower() != "wal":
                raise RuntimeError("Não foi possível ativar WAL no radar.")
        await db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
        radar_columns = (
            "canonical_url", "dedupe_key", "content_hash", "target_partner", "hypothesis",
            "concrete_change", "expected_metric_gain", "created_at",
        )
        columns_sql = ", ".join(radar_columns)
        for legacy_table in ("study_notes", "radar_study_notes"):
            async with db.execute(f"PRAGMA table_info({legacy_table})") as result:
                legacy_columns = {row[1] for row in await result.fetchall()}
            if not legacy_columns:
                continue
            legacy_radar = {"id", *radar_columns}.issubset(legacy_columns)
            if legacy_radar:
                # Recria o índice pelo gatilho e evita colisões de IDs entre tabelas.
                await db.execute(
                    f"INSERT INTO radar_notes ({columns_sql}) "
                    f"SELECT {columns_sql} FROM {legacy_table} ORDER BY id "
                    "ON CONFLICT DO NOTHING"
                )
            # O radar antigo podia criar estes objetos sobre a tabela do estudo externo.
            await db.execute(f"DROP TRIGGER IF EXISTS {legacy_table}_insert")
            await db.execute(f"DROP TABLE IF EXISTS {legacy_table}_fts")
            if legacy_radar:
                await db.execute(f"DROP TABLE {legacy_table}")
        async with db.execute("""
            SELECT id, canonical_url, target_partner, concrete_change FROM radar_notes
            WHERE id > (SELECT COALESCE(MAX(note_id), 0) FROM radar_note_identity)
        """) as result:
            while rows := await result.fetchmany(256):
                row_batch = [
                    (note_id, _change_key(target, change), _release_pr_key(url, change))
                    for note_id, url, target, change in rows
                ]
                await db.executemany("INSERT INTO radar_note_identity VALUES (?, ?, ?)", row_batch)
        await db.commit()


async def _get(db_path: Path, sql: str, params: tuple = ()):
    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
        async with db.execute(sql, params) as cursor:
            return await cursor.fetchone()


async def _execute(db_path: Path, sql: str, params: tuple = ()) -> None:
    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
        await db.execute(sql, params)
        await db.commit()


async def _fetch(client: httpx.AsyncClient, url: str) -> str:
    current = url
    for _ in range(3):
        async with client.stream(
            "GET", current, follow_redirects=False, headers={"User-Agent": "ChasingFknMoney-Radar/1.0"}
        ) as response:
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location")
                if not location:
                    raise ValueError("Redirecionamento sem cabeçalho Location.")
                next_url = canonical_url(urljoin(current, location))
                if urlsplit(next_url).hostname != urlsplit(current).hostname:
                    raise ValueError("Redirecionamento entre hosts diferentes bloqueado.")
                current = next_url
                continue
            response.raise_for_status()
            chunks = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > _MAX_BYTES:
                    raise ValueError("Fonte excedeu o limite de tamanho.")
                chunks.append(chunk)
            return b"".join(chunks).decode("utf-8", errors="replace")
    raise ValueError("Limite de redirecionamentos no mesmo host excedido.")


def _allowed(source: StudySource, url: str) -> bool:
    host = urlsplit(url).hostname
    root_host = urlsplit(source.url_template).hostname
    return bool(host and host in {root_host, *source.allowed_hosts})


async def _source_urls(source: StudySource, offset: int, client: httpx.AsyncClient) -> list[str]:
    if source.kind == "document":
        return [canonical_url(source.url_template)] if offset == 0 else []
    if source.kind == "hook":
        if source.list_hook is None:
            raise ValueError("Fonte MCP requer hook opt-in fornecido pelo operador.")
        urls = await source.list_hook(offset)
    else:
        url = source.url_template.format(offset=offset, page=offset + 1)
        text = await _fetch(client, canonical_url(url))
        # Em feeds estruturados, só as URLs extraídas seguem para a validação abaixo.
        if source.kind == "links":
            if _unsafe(text):
                raise ValueError("Lista de fonte contém possível injeção.")
            parser = _HTML()
            parser.feed(text)
            urls = [urljoin(url, link) for link in parser.links]
        elif source.kind == "github":
            data = json.loads(text)
            if not isinstance(data, list):
                raise ValueError("Resposta de releases inválida.")
            urls = [entry["html_url"] for entry in data if isinstance(entry, dict) and isinstance(entry.get("html_url"), str)]
        elif source.kind == "atom":
            root = ET.fromstring(text)
            urls = [element.text for element in root.findall("{http://www.w3.org/2005/Atom}entry/{http://www.w3.org/2005/Atom}id") if element.text]
        else:
            raise ValueError("Formato de fonte desconhecido.")
    result = []
    for candidate in urls:
        try:
            url = canonical_url(candidate)
        except (TypeError, ValueError, UnicodeError):
            continue
        if _allowed(source, url) and not _unsafe(url) and url not in result:
            result.append(url)
    if source.kind == "links" and "{offset}" not in source.url_template and "{page}" not in source.url_template:
        return result[offset:offset + source.page_size]
    return result


def _extract_json_text(raw: str) -> str:
    """Extrai o primeiro objeto JSON válido mesmo quando envolvido em cercas markdown."""
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*\n(.*?)```", text, re.DOTALL | re.IGNORECASE)
    candidates = [fence.group(1).strip(), text] if fence else [text]
    decoder = json.JSONDecoder()
    for candidate in candidates:
        idx = 0
        while idx < len(candidate):
            pos = candidate.find("{", idx)
            if pos == -1:
                break
            try:
                parsed, end = decoder.raw_decode(candidate, pos)
                if isinstance(parsed, dict):
                    return candidate[pos:end]
            except json.JSONDecodeError:
                pass
            idx = pos + 1
    return text


async def _model_call(alias: str, prompt: str) -> dict:
    schema = _Classification if alias == TRIAGE_MODEL else StudyNote
    request = LlmRequest(
        contents=[types.Content(role="user", parts=[types.Part(text=prompt)])],
        config=types.GenerateContentConfig(response_mime_type="application/json", response_schema=schema),
    )
    model = create_model(alias)
    chunks = []
    async for response in model.generate_content_async(request, stream=False):
        if response.error_code:
            raise RuntimeError(f"Falha no modelo local: {response.error_code}")
        if response.content:
            chunks.extend(part.text for part in response.content.parts or [] if part.text)
    if not chunks:
        raise RuntimeError("O modelo não retornou conteúdo estruturado.")
    return schema.model_validate_json(_extract_json_text("".join(chunks))).model_dump()


async def _note(db_path: Path, note: StudyNote, digest: str, pr_key: str | None) -> bool:
    now = datetime.now(timezone.utc).isoformat()
    change_key = _change_key(note.target_partner, note.concrete_change)
    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
        await db.execute("BEGIN IMMEDIATE")
        async with db.execute("""
            SELECT note_id, pr_key FROM radar_note_identity
            WHERE pr_key = ? OR (change_key = ? AND (? IS NULL OR pr_key IS NULL))
            ORDER BY pr_key IS NULL
            LIMIT 1
        """, (pr_key, change_key, pr_key)) as cursor:
            duplicate = await cursor.fetchone()
        inserted = False
        if duplicate:
            if pr_key and not duplicate[1]:
                await db.execute("UPDATE radar_note_identity SET pr_key=? WHERE note_id=?",
                                 (pr_key, duplicate[0]))
        else:
            cursor = await db.execute("""INSERT OR IGNORE INTO radar_notes
                (canonical_url, dedupe_key, content_hash, target_partner, hypothesis,
                 concrete_change, expected_metric_gain, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (note.evidence_url, hashlib.sha256(note.evidence_url.encode("utf-8")).hexdigest(),
                 digest, note.target_partner, note.hypothesis, note.concrete_change,
                 note.expected_metric_gain, now))
            inserted = cursor.rowcount == 1
            if inserted:
                await db.execute("INSERT INTO radar_note_identity VALUES (?, ?, ?)",
                                 (cursor.lastrowid, change_key, pr_key))
        await db.execute("INSERT OR IGNORE INTO study_seen VALUES (?, ?, ?)",
                         (note.evidence_url, digest, "indexed" if inserted else "duplicate"))
        await db.commit()
    return inserted


async def _digest(db_path: Path, sandbox: Path) -> None:
    if sandbox.is_symlink() or sandbox.is_junction() or sandbox.resolve().name.lower() != "sandbox":
        raise ValueError("O digest deve estar em um diretório sandbox não vinculado.")
    sandbox.mkdir(parents=True, exist_ok=True)
    path = sandbox / "radar_evolucao.md"
    if path.is_symlink() or path.is_junction():
        raise ValueError("O digest não pode ser um link.")
    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
        async with db.execute("""SELECT target_partner, hypothesis, canonical_url,
            concrete_change, expected_metric_gain FROM radar_notes
            ORDER BY created_at DESC, id DESC LIMIT 30""") as cursor:
            rows = await cursor.fetchall()
    sections = ["# Radar de evolução\n\nEvidências não confiáveis; revisar antes de propor alterações.\n\n"]
    size = len(sections[0].encode("utf-8"))
    for target, hypothesis, url, change, gain in rows:
        hypothesis, change, gain = (re.sub(r"\s+", " ", value).strip()
                                    for value in (hypothesis, change, gain))
        section = (f"## {target}\n- Hipótese: {hypothesis}\n- Evidência: {url}\n"
                   f"- Mudança: {change}\n- Ganho esperado: {gain}\n\n")
        section_size = len(section.encode("utf-8"))
        if size + section_size > 128 * 1024:
            break
        sections.append(section)
        size += section_size
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=sandbox,
                                         prefix=".radar-", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write("".join(sections))
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


_EXPECTED_ERRORS = (httpx.HTTPError, OSError, RuntimeError, ValueError, TypeError,
                    sqlite3.Error, ET.ParseError, OpenAIAPIError, GenaiAPIError)


def build_study_app(
    db_path: Path, sandbox: Path, *, sources: Sequence[StudySource] | None = None,
    model_call: ModelCall | None = None, max_items_per_cycle: int = 6,
    max_failures: int = 3, interval_seconds: float = 2700,
) -> App:
    """Grafo dinâmico, configurável também para testes e fontes MCP opt-in."""
    if (type(max_items_per_cycle) is not int or not 1 <= max_items_per_cycle <= 6
            or type(max_failures) is not int or max_failures < 1
            or not math.isfinite(interval_seconds) or interval_seconds < 0):
        raise ValueError("Limites de itens, falhas e intervalo inválidos.")
    items = tuple(DEFAULT_SOURCES if sources is None else sources)
    if (not items or len({source.key for source in items}) != len(items)
            or any(not source.key or type(source.page_size) is not int or source.page_size < 1
                   for source in items)):
        raise ValueError("Fontes devem ter identificadores únicos e paginação válida.")
    db_path = Path(db_path).resolve()
    sandbox = Path(sandbox).absolute()
    call_model = model_call or _model_call
    guardrail = LocalGuardrailPlugin(Path.cwd())
    by_key = {source.key: source for source in items}

    @node(name="study_list_source", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def list_source(ctx: Context, node_input: dict) -> dict:
        source = by_key[node_input["key"]]
        try:
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
                urls = await _source_urls(source, node_input["offset"], client)
            return {"ok": True, "urls": urls}
        except _EXPECTED_ERRORS as exc:
            logger.warning("Falha ao consultar fonte %s (%s).", source.key, type(exc).__name__)
            return {"ok": False, "urls": []}

    @node(name="study_process_document", rerun_on_resume=False,
          retry_config=RetryConfig(max_attempts=1))
    async def process_document(ctx: Context, node_input: dict) -> dict:
        url = node_input["url"]
        try:
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
                html = await _fetch(client, url)
            digest = hashlib.sha256(html.encode("utf-8")).hexdigest()
            try:
                links: list[str] = []
                clean = sanitize_external(html, links=links)
            except ValueError:
                await _execute(db_path, "INSERT OR IGNORE INTO study_seen VALUES (?, ?, ?)",
                               (url, digest, "blocked"))
                return {"state": "blocked"}
            duplicate = await _get(db_path, "SELECT 1 FROM radar_notes WHERE content_hash=?", (digest,))
            if duplicate:
                await _execute(db_path, "INSERT OR IGNORE INTO study_seen VALUES (?, ?, ?)",
                               (url, digest, "duplicate"))
                return {"state": "duplicate"}
            base = f"URL: {url}\nConteúdo da fonte para análise:\n{clean}"
            triage_prompt = ("Classifique a melhoria para um único alvo: triagem, pesquisador, "
                             "coder, revisor, agent-factory ou workflows. Retorne target_partner.\n" + base)
            synth_prefix = ("Produza uma hipótese, mudança concreta e ganho esperado verificável "
                            "baseados somente na fonte; retorne JSON com target_partner, hypothesis, "
                            "evidence_url, concrete_change, expected_metric_gain. "
                            "Escreva hypothesis, concrete_change e expected_metric_gain sempre em "
                            "português do Brasil (PT-BR), mesmo que a fonte use outro idioma. "
                            "Descreva uma mudança específica e cite seu PR #número em concrete_change "
                            "quando o número estiver explícito na fonte.\n")
            for prompt in (triage_prompt, synth_prefix + base):
                blocked = await guardrail.before_model_callback(
                    callback_context=None,
                    llm_request=LlmRequest(contents=[types.Content(role="user", parts=[types.Part(text=prompt)])]),
                )
                if blocked is not None:
                    raise ValueError("Entrada bloqueada pelo guardrail.")
            category = _Classification.model_validate(await call_model(TRIAGE_MODEL, triage_prompt))
            result = StudyNote.model_validate(await call_model(FAST_MODEL, synth_prefix + base))
            if (result.target_partner != category.target_partner
                    or canonical_url(result.evidence_url) != url
                    or any(_unsafe(value) for value in result.model_dump().values())):
                raise ValueError("Síntese não corresponde à fonte e classificação verificadas.")
            result.evidence_url = url
            pr_key = _release_pr_key(url, result.concrete_change, clean, links)
            if await _note(db_path, result, digest, pr_key):
                return {"state": "indexed", "note": result.model_dump(mode="json")}
            return {"state": "duplicate"}
        except _EXPECTED_ERRORS:
            logger.warning("Falha ao processar um documento do radar.")
            return {"state": "failed"}

    @node(name="study_orchestrator", rerun_on_resume=True, retry_config=RetryConfig(max_attempts=1))
    async def orchestrate(ctx: Context):
        await _initialize(db_path)
        output = StudyResult()
        lock = FileLock(str(db_path) + ".study.lock", timeout=0)
        try:
            with lock:
                prior = await _get(db_path, "SELECT last_started FROM study_control WHERE id=1")
                now = time.time()
                if prior and now - prior[0] < interval_seconds:
                    output.skipped = True
                    yield Event(output=output.model_dump(mode="json"), content=types.Content(
                        role="model", parts=[types.Part(text=output.model_dump_json())]))
                    return
                async with track_agent_cycle(db_path, "estudioso", "Consulta de fontes do radar") as activity:
                    await _execute(db_path, "INSERT INTO study_control VALUES (1, ?) "
                                   "ON CONFLICT(id) DO UPDATE SET last_started=excluded.last_started", (now,))
                    attempts = 0
                    schedule = await _get(db_path, "SELECT next_index FROM study_schedule WHERE id=1")
                    start = (schedule[0] if schedule else 0) % len(items)
                    await _execute(db_path, "INSERT INTO study_schedule VALUES (1, ?) "
                                   "ON CONFLICT(id) DO UPDATE SET next_index=excluded.next_index",
                                   ((start + 1) % len(items),))
                    for source in items[start:] + items[:start]:
                        row = await _get(db_path, "SELECT next_offset FROM study_cursors WHERE source_key=?", (source.key,))
                        offset = row[0] if row else 0
                        pending = await _get(db_path, "SELECT page_offset, urls_json FROM study_pages WHERE source_key=?", (source.key,))
                        if pending and pending[0] != offset:
                            await _execute(db_path, "DELETE FROM study_pages WHERE source_key=?", (source.key,))
                            pending = None
                        if pending and pending[0] == offset:
                            page = {"ok": True, "urls": json.loads(pending[1])}
                        else:
                            page = await ctx.run_node(list_source, node_input={"key": source.key, "offset": offset})
                        if not page["ok"]:
                            output.failures += 1
                            if output.failures >= max_failures:
                                output.circuit_open = True
                                break
                            continue
                        if not pending:
                            await _execute(db_path, "INSERT OR REPLACE INTO study_pages VALUES (?, ?, ?)",
                                           (source.key, offset, json.dumps(page["urls"], ensure_ascii=False)))
                        complete = True
                        for url in page["urls"]:
                            if await _get(db_path, "SELECT 1 FROM study_seen WHERE canonical_url=?", (url,)):
                                continue
                            if attempts >= max_items_per_cycle:
                                complete = False
                                break
                            attempts += 1
                            outcome = await ctx.run_node(process_document, node_input={"url": url})
                            if outcome["state"] == "indexed":
                                output.notes.append(StudyNote.model_validate(outcome["note"]))
                                output.processed += 1
                            elif outcome["state"] == "failed":
                                output.failures += 1
                                complete = False
                                if output.failures >= max_failures:
                                    output.circuit_open = True
                                    break
                        if complete:
                            # Ao esgotar uma fonte, a próxima volta procura novidades no
                            # início. study_seen impede reler documentos já indexados.
                            next_offset = offset + source.page_size if page["urls"] else 0
                            async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
                                await db.execute("""INSERT INTO study_cursors(source_key,next_offset,last_run_at)
                                    VALUES (?, ?, ?) ON CONFLICT(source_key) DO UPDATE SET
                                    next_offset=excluded.next_offset,last_run_at=excluded.last_run_at""",
                                    (source.key, next_offset, datetime.now(timezone.utc).isoformat()))
                                await db.execute("DELETE FROM study_pages WHERE source_key=?", (source.key,))
                                await db.commit()
                        if output.circuit_open or attempts >= max_items_per_cycle:
                            break
                    await _digest(db_path, sandbox)
                    activity.failed = output.failures > 0
                    activity.summary = f"{output.processed} notas indexadas, {output.failures} falhas."
        except Timeout:
            output.skipped = True
        yield Event(output=output.model_dump(mode="json"), content=types.Content(
            role="model", parts=[types.Part(text=output.model_dump_json())]))

    return App(
        name="estudioso_agent",
        root_agent=Workflow(name="estudioso_radar", edges=[("START", orchestrate)]),
        plugins=[guardrail],
    )


async def run_study_cycle(
    db_path: Path, sandbox: Path, *, sources: Sequence[StudySource] | None = None,
    model_call: ModelCall | None = None, max_items_per_cycle: int = 6,
    max_failures: int = 3, interval_seconds: float = 2700,
) -> StudyResult:
    app = build_study_app(db_path, sandbox, sources=sources, model_call=model_call,
                          max_items_per_cycle=max_items_per_cycle, max_failures=max_failures,
                          interval_seconds=interval_seconds)
    sessions = InMemorySessionService()
    session = await sessions.create_session(app_name=app.name, user_id="radar")
    result = None
    async with Runner(app=app, session_service=sessions) as runner:
        async for event in runner.run_async(
            user_id="radar", session_id=session.id,
            new_message=types.Content(role="user", parts=[types.Part(text="Executar ciclo do radar")]),
            run_config=RunConfig(streaming_mode=StreamingMode.NONE),
        ):
            if isinstance(event.output, dict) and "circuit_open" in event.output:
                result = StudyResult.model_validate(event.output)
    if result is None:
        raise RuntimeError("O workflow do radar terminou sem resultado.")
    return result


async def _serve(args: argparse.Namespace) -> int:
    while True:
        result = await run_study_cycle(args.db, args.sandbox, interval_seconds=args.interval,
                                       max_items_per_cycle=args.max_items_per_cycle,
                                       max_failures=args.max_failures)
        if args.once:
            print(result.model_dump_json())
            return int(result.circuit_open)
        logger.info("Ciclo do radar: %s", result.model_dump_json())
        await asyncio.sleep(args.interval)


def main() -> None:
    parser = argparse.ArgumentParser(description="Radar contínuo de evolução, com um worker.")
    parser.add_argument("--db", type=Path, default=Path("factory.db"))
    parser.add_argument("--sandbox", type=Path, default=Path("sandbox"))
    parser.add_argument("--workers", type=int, choices=[1], default=1)
    parser.add_argument("--interval", type=float, default=2700)
    parser.add_argument("--max-items-per-cycle", type=int, default=6)
    parser.add_argument("--max-failures", type=int, default=3)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if (not math.isfinite(args.interval) or args.interval < 0
            or (args.interval == 0 and not args.once)):
        parser.error("--interval deve ser positivo, ou zero somente com --once.")
    logging.basicConfig(level=logging.INFO)
    try:
        result = asyncio.run(_serve(args))
    except KeyboardInterrupt:
        return
    raise SystemExit(result)


@dataclass(frozen=True)
class MemorySyncReport:
    """Resumo da consolidação diária de notas do radar para a memória persistida."""

    notes_scanned: int
    synced: int
    skipped: int


def sync_radar_notes_to_memory(
    db_path: Path,
    *,
    app_name: str = "factory_app",
    user_id: str = "local",
) -> MemorySyncReport:
    """Consolida notas recentes do radar em `factory_memories` sem duplicar entradas."""
    from contextlib import closing
    from .memory import _SCHEMA as _MEMORY_SCHEMA

    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    notes_scanned = 0
    synced = 0
    skipped = 0

    with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(f"PRAGMA busy_timeout={int(SQLITE_TIMEOUT * 1000)}")
        conn.executescript(_MEMORY_SCHEMA)
        has_notes = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='radar_notes'"
        ).fetchone()
        if not has_notes:
            return MemorySyncReport(notes_scanned=0, synced=0, skipped=0)

        rows = conn.execute(
            "SELECT canonical_url, dedupe_key, target_partner, hypothesis, "
            "concrete_change, expected_metric_gain, created_at "
            "FROM radar_notes ORDER BY id ASC"
        ).fetchall()
        notes_scanned = len(rows)

        for canonical_url, dedupe_key, target, hypothesis, change, gain, created_at in rows:
            body = (
                f"[radar:{target}] {hypothesis} | "
                f"mudanca={change} | ganho={gain} | fonte={canonical_url}"
            )
            if _has_injection(body):
                skipped += 1
                continue
            event_id = f"radar-{dedupe_key}"
            content_json = types.Content(
                role="model",
                parts=[types.Part(text=body)],
            ).model_dump_json()
            cursor = conn.execute(
                """INSERT OR IGNORE INTO factory_memories
                   (app_name, user_id, session_id, event_id, author, timestamp, content_json, body)
                   VALUES (?, ?, 'memory-sync', ?, 'estudioso', ?, ?, ?)""",
                (app_name, user_id, event_id, created_at, content_json, body),
            )
            if cursor.rowcount == 1:
                synced += 1
            else:
                skipped += 1

    return MemorySyncReport(notes_scanned=notes_scanned, synced=synced, skipped=skipped)


memory_sync = sync_radar_notes_to_memory

_YOUTUBE_ID_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?.*?v=|shorts/|embed/)|youtu\.be/)([A-Za-z0-9_-]{11})"
)
MAX_ITER_BREADTH = 3
MAX_ITER_DEPTH = 2
MAX_PARALLEL_FETCHES = 3

SearchBackend = Callable[[str, int], Awaitable[Sequence[str]]]
TextFetcher = Callable[[str], Awaitable[str]]
IterModelCall = Callable[[str, str], Awaitable[dict]]


class IterFact(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fact: str = Field(min_length=1, max_length=600)
    source_url: str = Field(min_length=1, max_length=2048)


class IterPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    queries: list[str] = Field(default_factory=list, max_length=3)
    verdict: Literal["SALVAR", "PULAR", "SÓ REFERÊNCIA"] = "SALVAR"


class IterDistillation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    facts: list[IterFact] = Field(default_factory=list)
    followup_queries: list[str] = Field(default_factory=list, max_length=3)


class IterSynthesis(BaseModel):
    model_config = ConfigDict(extra="forbid")
    summary: str = Field(min_length=1, max_length=4000)
    sources: list[str] = Field(default_factory=list)


class IterResearchResult(BaseModel):
    topic: str
    rounds_completed: int = 0
    breadth_used: int = 0
    discarded_raw_count: int = 0
    cache_hits: int = 0
    dedup_skipped: int = 0
    distilled_facts: list[IterFact] = Field(default_factory=list)
    synthesis: str = ""
    sources: list[str] = Field(default_factory=list)
    models_used: list[str] = Field(default_factory=list)


def extract_youtube_video_id(url: str) -> str | None:
    match = _YOUTUBE_ID_RE.search(url or "")
    return match.group(1) if match else None


async def _ensure_cache_tables(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
        async with db.execute("PRAGMA journal_mode=WAL") as result:
            if (await result.fetchone())[0].lower() != "wal":
                raise RuntimeError("Não foi possível ativar WAL para cache do estudioso.")
        await db.executescript(_SCHEMA)
        await db.commit()


async def _cache_get_url(db_path: Path, url: str) -> str | None:
    if not db_path.is_file():
        return None
    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
        async with db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='url_fetch_cache'"
        ) as cur:
            if not await cur.fetchone():
                return None
        async with db.execute(
            "SELECT clean_markdown FROM url_fetch_cache WHERE canonical_url=?", (url,)
        ) as cur:
            row = await cur.fetchone()
            return row[0] if row else None


async def _cache_set_url(
    db_path: Path, url: str, source_kind: str, clean_markdown: str
) -> None:
    await _ensure_cache_tables(db_path)
    digest = compute_content_hash(clean_markdown)
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
        await db.execute(
            """INSERT INTO url_fetch_cache
               (canonical_url, source_kind, content_hash, clean_markdown, fetched_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(canonical_url) DO UPDATE SET
                 source_kind=excluded.source_kind,
                 content_hash=excluded.content_hash,
                 clean_markdown=excluded.clean_markdown,
                 fetched_at=excluded.fetched_at""",
            (url, source_kind, digest, clean_markdown, now),
        )
        await db.commit()


async def collect_youtube_transcript(
    db_path: Path,
    url: str,
    *,
    fetcher: TextFetcher | None = None,
) -> tuple[str, bool]:
    """Coleta transcrição de YouTube com cache SQLite, `youtube_transcript_api` opcional e fallback seguro."""
    norm_url = canonical_url(url)
    video_id = extract_youtube_video_id(norm_url)
    if not video_id:
        raise ValueError("URL não corresponde a um vídeo do YouTube válido.")
    cache_url = f"https://www.youtube.com/watch?v={video_id}"
    cached = await _cache_get_url(db_path, cache_url)
    if cached is not None:
        return cached, True

    raw_text = ""
    if fetcher is None and importlib.util.find_spec("youtube_transcript_api") is not None:
        from youtube_transcript_api import YouTubeTranscriptApi

        def _load_yt() -> str:
            api = YouTubeTranscriptApi()
            items = api.fetch(video_id, languages=("pt", "en"))
            return " ".join(getattr(entry, "text", "") for entry in items)

        raw_text = await asyncio.to_thread(_load_yt)

    if not raw_text:
        if fetcher is not None:
            raw_text = await fetcher(norm_url)
        else:
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
                raw_text = await _fetch(client, norm_url)

    clean = sanitize_external(raw_text)
    await _cache_set_url(db_path, cache_url, "youtube", clean)
    return clean, False


async def search_open_web(
    db_path: Path,
    query: str,
    *,
    max_results: int = MAX_ITER_BREADTH,
    search_backend: SearchBackend | None = None,
) -> tuple[list[str], bool]:
    """Busca aberta gratuita (`ddgs` opcional) com cache SQLite e filtragem de URLs."""
    limit = max(1, min(int(max_results), MAX_ITER_BREADTH))
    norm_query = re.sub(r"\s+", " ", query).strip()
    if not norm_query or _unsafe(norm_query):
        return [], False
    cache_key = hashlib.sha256(f"{norm_query.casefold()}:{limit}".encode("utf-8")).hexdigest()

    if db_path.is_file():
        async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
            async with db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='search_cache'"
            ) as cur:
                if await cur.fetchone():
                    async with db.execute(
                        "SELECT results_json FROM search_cache WHERE cache_key=?", (cache_key,)
                    ) as row_cur:
                        cached_row = await row_cur.fetchone()
                        if cached_row:
                            return list(json.loads(cached_row[0]))[:limit], True

    raw_urls: Sequence[str] = ()
    if search_backend is not None:
        raw_urls = await search_backend(norm_query, limit)
    elif importlib.util.find_spec("ddgs") is not None:
        from ddgs import DDGS

        def _run_ddgs() -> list[str]:
            items = DDGS().text(norm_query, max_results=limit)
            return [str(entry["href"]) for entry in items if isinstance(entry, dict) and entry.get("href")]

        raw_urls = await asyncio.to_thread(_run_ddgs)

    clean_urls: list[str] = []
    for candidate in raw_urls:
        try:
            norm = canonical_url(str(candidate))
        except (TypeError, ValueError, UnicodeError):
            continue
        if not _unsafe(norm) and norm not in clean_urls:
            clean_urls.append(norm)
        if len(clean_urls) >= limit:
            break

    await _ensure_cache_tables(db_path)
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
        await db.execute(
            """INSERT INTO search_cache(cache_key, query, results_json, created_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(cache_key) DO UPDATE SET
                 results_json=excluded.results_json, created_at=excluded.created_at""",
            (cache_key, norm_query, json.dumps(clean_urls, ensure_ascii=False), now),
        )
        await db.commit()
    return clean_urls, False


async def fetch_web_markdown(
    db_path: Path,
    url: str,
    *,
    fetcher: TextFetcher | None = None,
    crawler: TextFetcher | None = None,
) -> tuple[str, bool]:
    """Limpa página web para texto/Markdown via `crawl4ai` (opcional) ou fallback `_HTML`."""
    norm_url = canonical_url(url)
    cached = await _cache_get_url(db_path, norm_url)
    if cached is not None:
        return cached, True

    raw_content = ""
    if crawler is not None:
        raw_content = await crawler(norm_url)
    elif fetcher is None and importlib.util.find_spec("crawl4ai") is not None:
        from crawl4ai import AsyncWebCrawler

        async with AsyncWebCrawler() as web_crawler:
            crawl_result = await web_crawler.arun(url=norm_url)
            raw_content = str(getattr(crawl_result, "markdown", "") or getattr(crawl_result, "html", "") or "")
    elif fetcher is not None:
        raw_content = await fetcher(norm_url)
    else:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
            raw_content = await _fetch(client, norm_url)

    clean = sanitize_external(raw_content)
    await _cache_set_url(db_path, norm_url, "web_markdown", clean)
    return clean, False


async def _iter_default_model_call(alias: str, prompt: str) -> dict:
    schema: type[BaseModel]
    if '"summary"' in prompt and '"sources"' in prompt:
        schema = IterSynthesis
    elif '"facts"' in prompt:
        schema = IterDistillation
    else:
        schema = IterPlan

    request = LlmRequest(
        contents=[types.Content(role="user", parts=[types.Part(text=prompt)])],
        config=types.GenerateContentConfig(response_mime_type="application/json", response_schema=schema),
    )
    model = create_model(alias)
    chunks = []
    async for response in model.generate_content_async(request, stream=False):
        if response.error_code:
            raise RuntimeError(f"Falha no modelo IterResearch: {response.error_code}")
        if response.content:
            chunks.extend(part.text for part in response.content.parts or [] if part.text)
    if not chunks:
        raise RuntimeError("Modelo IterResearch não retornou JSON estruturado.")
    return schema.model_validate_json(_extract_json_text("".join(chunks))).model_dump()


def build_iter_research_app(
    db_path: Path,
    *,
    breadth: int = MAX_ITER_BREADTH,
    depth: int = MAX_ITER_DEPTH,
    max_parallel_fetches: int = MAX_PARALLEL_FETCHES,
    model_call: IterModelCall | None = None,
    search_backend: SearchBackend | None = None,
    fetcher: TextFetcher | None = None,
    crawler: TextFetcher | None = None,
) -> App:
    """Workflow ADK 2.15.1 IterResearch (FAST para scout/destilação, STRONG apenas na síntese final)."""
    if type(breadth) is not int or not 1 <= breadth <= MAX_ITER_BREADTH:
        raise ValueError(f"breadth deve estar entre 1 e {MAX_ITER_BREADTH}.")
    if type(depth) is not int or not 1 <= depth <= MAX_ITER_DEPTH:
        raise ValueError(f"depth deve estar entre 1 e {MAX_ITER_DEPTH}.")
    if type(max_parallel_fetches) is not int or not 1 <= max_parallel_fetches <= MAX_PARALLEL_FETCHES:
        raise ValueError(f"max_parallel_fetches deve estar entre 1 e {MAX_PARALLEL_FETCHES}.")

    db_path = Path(db_path).resolve()
    call_model = model_call or _iter_default_model_call
    guardrail = LocalGuardrailPlugin(Path.cwd())
    memory_service = SQLiteMemoryService(db_path)

    @node(name="iter_plan_scout", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def plan_scout(ctx: Context, node_input: dict) -> dict:
        topic = str(node_input["topic"]).strip()
        existing = await memory_service.search_memory(
            app_name="factory_app", user_id="local", query=topic
        )
        memory_hints = [
            " ".join(part.text for part in entry.content.parts if part.text)
            for entry in existing.memories[:3]
            if entry.content and entry.content.parts
        ]
        prompt = (
            f"Planeje até {breadth} consultas curtas e decida o veredito scout (SALVAR | PULAR | SÓ REFERÊNCIA) "
            f"para o tópico: {topic}\nContexto já indexado: {memory_hints}\n"
            'Retorne JSON com {"queries": [...], "verdict": "SALVAR|PULAR|SÓ REFERÊNCIA"}.'
        )
        raw = await call_model(FAST_MODEL, prompt)
        plan = IterPlan.model_validate(raw)
        queries = [q.strip() for q in plan.queries if isinstance(q, str) and q.strip()][:breadth]
        if not queries and plan.verdict != "PULAR":
            queries = [topic]
        return {"queries": queries, "verdict": plan.verdict, "memory_hints": memory_hints}

    @node(name="iter_fetch_and_collect", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def fetch_and_collect(ctx: Context, node_input: dict) -> dict:
        queries: list[str] = list(node_input.get("queries", []))[:breadth]
        seed_urls: list[str] = list(node_input.get("seed_urls", []))
        seen_urls: set[str] = set(node_input.get("seen_urls", []))
        semaphore = asyncio.Semaphore(max_parallel_fetches)
        cache_hits = 0
        dedup_skipped = 0

        candidate_urls: list[str] = []
        for url in seed_urls:
            try:
                norm = canonical_url(url)
            except (TypeError, ValueError, UnicodeError):
                continue
            if norm not in seen_urls and norm not in candidate_urls:
                candidate_urls.append(norm)

        for query in queries[:breadth]:
            urls, search_hit = await search_open_web(
                db_path, query, max_results=breadth, search_backend=search_backend
            )
            if search_hit:
                cache_hits += 1
            for url in urls:
                if url not in seen_urls and url not in candidate_urls:
                    candidate_urls.append(url)
                if len(candidate_urls) >= breadth:
                    break
            if len(candidate_urls) >= breadth:
                break

        candidate_urls = candidate_urls[:breadth]

        async def _collect_one(target_url: str) -> dict | None:
            nonlocal cache_hits, dedup_skipped
            async with semaphore:
                if await asyncio.to_thread(check_duplicate_source, db_path, url=target_url):
                    dedup_skipped += 1
                    return None
                try:
                    if extract_youtube_video_id(target_url):
                        text, hit = await collect_youtube_transcript(db_path, target_url, fetcher=fetcher)
                    else:
                        text, hit = await fetch_web_markdown(
                            db_path, target_url, fetcher=fetcher, crawler=crawler
                        )
                    if hit:
                        cache_hits += 1
                    return {"url": target_url, "text": text}
                except _EXPECTED_ERRORS:
                    logger.warning("Falha controlada na coleta IterResearch para uma URL.")
                    return None

        collected = await asyncio.gather(*(_collect_one(u) for u in candidate_urls))
        docs = [item for item in collected if item is not None]
        return {"docs": docs, "cache_hits": cache_hits, "dedup_skipped": dedup_skipped}

    @node(name="iter_distill_round", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def distill_round(ctx: Context, node_input: dict) -> dict:
        topic = str(node_input["topic"])
        docs: list[dict] = list(node_input.get("docs", []))
        prior_facts: list[dict] = list(node_input.get("prior_facts", []))
        if not docs:
            return {"facts": [], "followup_queries": [], "discarded_raw": 0}
        formatted = "\n\n".join(f"URL: {d['url']}\nConteúdo: {d['text']}" for d in docs)
        prompt = (
            f"Destile fatos verificados com URL rastreável sobre '{topic}' a partir dos documentos abaixo.\n"
            f"Fatos já consolidados: {prior_facts}\n{formatted}\n"
            'Retorne JSON com {"facts": [{"fact": "...", "source_url": "https://..."}], "followup_queries": [...]}.'
        )
        raw = await call_model(FAST_MODEL, prompt)
        distilled = IterDistillation.model_validate(raw)
        valid_facts: list[dict] = []
        for item in distilled.facts:
            try:
                norm_url = canonical_url(item.source_url)
            except (TypeError, ValueError, UnicodeError):
                continue
            if not _unsafe(item.fact) and not _unsafe(norm_url):
                valid_facts.append({"fact": item.fact, "source_url": norm_url})
        followups = [q.strip() for q in distilled.followup_queries if q.strip()][:breadth]
        discarded_raw = len(docs)
        docs.clear()
        return {"facts": valid_facts, "followup_queries": followups, "discarded_raw": discarded_raw}

    @node(name="iter_final_synthesis", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def final_synthesis(ctx: Context, node_input: dict) -> dict:
        topic = str(node_input["topic"])
        facts: list[dict] = list(node_input.get("facts", []))
        memory_hints: list[str] = list(node_input.get("memory_hints", []))
        prompt = (
            f"Produza a síntese final em PT-BR para '{topic}' usando exclusivamente os fatos destilados.\n"
            f"Fatos verificados: {json.dumps(facts, ensure_ascii=False)}\n"
            f"Memória prévia: {json.dumps(memory_hints, ensure_ascii=False)}\n"
            'Retorne JSON com {"summary": "...", "sources": ["https://..."]}.'
        )
        raw = await call_model(STRONG_MODEL, prompt)
        synth = IterSynthesis.model_validate(raw)
        sources: list[str] = []
        for src in [*synth.sources, *(f["source_url"] for f in facts)]:
            try:
                norm = canonical_url(src)
            except (TypeError, ValueError, UnicodeError):
                continue
            if norm not in sources:
                sources.append(norm)
        return {"summary": synth.summary, "sources": sources}

    @node(name="iter_orchestrator", rerun_on_resume=True, retry_config=RetryConfig(max_attempts=1))
    async def orchestrate_iter(ctx: Context):
        await _ensure_cache_tables(db_path)
        topic = ""
        seed_urls: list[str] = []
        if ctx.user_content and ctx.user_content.parts:
            raw_msg = "\n".join(part.text for part in ctx.user_content.parts if part.text).strip()
            try:
                payload = json.loads(raw_msg)
                if isinstance(payload, dict):
                    topic = str(payload.get("topic") or "").strip()
                    seed_urls = [str(u) for u in payload.get("seed_urls") or []]
            except json.JSONDecodeError:
                topic = raw_msg
        if not topic:
            raise ValueError("Tópico obrigatório para IterResearch.")

        result = IterResearchResult(topic=topic, breadth_used=breadth)
        plan = await ctx.run_node(plan_scout, node_input={"topic": topic})
        result.models_used.append(FAST_MODEL)

        if plan["verdict"] == "PULAR":
            result.synthesis = "Tópico descartado na triagem scout (PULAR)."
            yield Event(
                output=result.model_dump(mode="json"),
                content=types.Content(role="model", parts=[types.Part(text=result.model_dump_json())]),
            )
            return

        queries = list(plan["queries"])
        seen_urls: list[str] = []
        distilled_facts: list[dict] = []

        for round_idx in range(1, depth + 1):
            collected = await ctx.run_node(
                fetch_and_collect,
                node_input={
                    "queries": queries,
                    "seed_urls": seed_urls if round_idx == 1 else [],
                    "seen_urls": seen_urls,
                },
            )
            result.cache_hits += int(collected["cache_hits"])
            result.dedup_skipped += int(collected["dedup_skipped"])
            round_docs = collected["docs"]
            seen_urls.extend(d["url"] for d in round_docs if d["url"] not in seen_urls)

            distilled = await ctx.run_node(
                distill_round,
                node_input={"topic": topic, "docs": round_docs, "prior_facts": distilled_facts},
            )
            result.models_used.append(FAST_MODEL)
            result.discarded_raw_count += int(distilled["discarded_raw"])
            # Descarta explicitamente referências a texto bruto antes da rodada seguinte.
            round_docs.clear()
            distilled_facts.extend(distilled["facts"])
            result.rounds_completed = round_idx

            if round_idx < depth and distilled["followup_queries"]:
                queries = list(distilled["followup_queries"])[:breadth]
            else:
                break

        result.distilled_facts = [IterFact.model_validate(f) for f in distilled_facts]
        final = await ctx.run_node(
            final_synthesis,
            node_input={
                "topic": topic,
                "facts": distilled_facts,
                "memory_hints": plan["memory_hints"],
            },
        )
        result.models_used.append(STRONG_MODEL)
        result.synthesis = final["summary"]
        result.sources = list(final["sources"])

        yield Event(
            output=result.model_dump(mode="json"),
            content=types.Content(role="model", parts=[types.Part(text=result.model_dump_json())]),
        )

    return App(
        name="iter_research_agent",
        root_agent=Workflow(name="iter_research", edges=[("START", orchestrate_iter)]),
        plugins=[guardrail],
    )


async def run_iter_research(
    db_path: Path,
    topic: str,
    *,
    seed_urls: Sequence[str] = (),
    breadth: int = MAX_ITER_BREADTH,
    depth: int = MAX_ITER_DEPTH,
    max_parallel_fetches: int = MAX_PARALLEL_FETCHES,
    model_call: IterModelCall | None = None,
    search_backend: SearchBackend | None = None,
    fetcher: TextFetcher | None = None,
    crawler: TextFetcher | None = None,
) -> IterResearchResult:
    """Executa o fluxo IterResearch ADK 2.15.1 (máx. breadth=3, depth=2) e retorna relatório estruturado."""
    app = build_iter_research_app(
        db_path,
        breadth=breadth,
        depth=depth,
        max_parallel_fetches=max_parallel_fetches,
        model_call=model_call,
        search_backend=search_backend,
        fetcher=fetcher,
        crawler=crawler,
    )
    sessions = InMemorySessionService()
    session = await sessions.create_session(app_name=app.name, user_id="iter_research")
    payload = json.dumps({"topic": topic, "seed_urls": list(seed_urls)}, ensure_ascii=False)
    result: IterResearchResult | None = None
    async with Runner(app=app, session_service=sessions) as runner:
        async for event in runner.run_async(
            user_id="iter_research",
            session_id=session.id,
            new_message=types.Content(role="user", parts=[types.Part(text=payload)]),
            run_config=RunConfig(streaming_mode=StreamingMode.NONE),
        ):
            if isinstance(event.output, dict) and "rounds_completed" in event.output:
                result = IterResearchResult.model_validate(event.output)
    if result is None:
        raise RuntimeError("O workflow IterResearch terminou sem resultado.")
    return result


if __name__ == "__main__":
    main()
