"""Memória entre sessões, isolada por aplicação e usuário, com FTS5, RRF e Compiled Truth."""

import asyncio
import hashlib
import json
import re
import sqlite3
from concurrent.futures import ProcessPoolExecutor
from collections.abc import Callable, Sequence
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import aiosqlite
from google.adk.memory import BaseMemoryService
from google.adk.memory.base_memory_service import SearchMemoryResponse
from google.adk.memory.memory_entry import MemoryEntry
from google.adk.sessions import Session
from google.genai import types

from .db import SQLITE_TIMEOUT
from .memory_hybrid import (
    CrossEncoderReranker,
    ONNXCPUEmbedder,
    compute_exponential_decay,
    ensure_stage1_vec_table,
    fuse_rrf_with_consensus,
    parse_iso_timestamp,
    safe_fts5_or_query,
    two_stage_vec_search,
    upsert_stage1_vector,
)


TIMELINE_MARKER = "<!-- timeline -->"
_WIKILINK_RE = re.compile(r"\[\[([^\]|]+?)(?:\|[^\]]+)?\]\]")
_TIMELINE_DATE_RE = re.compile(r"^-?\s*\d{4}-\d{2}-\d{2}\b")
_RRF_K = 60

_LOCAL_MODELS: dict[str, object] = {}
_UNAVAILABLE_LOCAL_MODELS: set[str] = set()


def _encode_local_embedding(model_name: str, text: str) -> list[float] | None:
    """Executa o modelo local em CPU (prioriza ONNX/FastEmbed leve, fallback SentenceTransformer)."""
    if model_name in _UNAVAILABLE_LOCAL_MODELS:
        return None
    model = _LOCAL_MODELS.get(model_name)
    if model is None:
        onnx_emb = ONNXCPUEmbedder(model_name)
        vec = onnx_emb.encode(text)
        if vec is not None:
            _LOCAL_MODELS[model_name] = onnx_emb
            return vec
        try:
            from sentence_transformers import SentenceTransformer

            model = SentenceTransformer(model_name, device="cpu", local_files_only=True)
        except (ImportError, OSError, RuntimeError):
            # O extra de vetores e os pesos são opcionais; FTS5 continua disponível.
            _UNAVAILABLE_LOCAL_MODELS.add(model_name)
            return None
        _LOCAL_MODELS[model_name] = model
    if isinstance(model, ONNXCPUEmbedder):
        return model.encode(text)
    try:
        return model.encode(text).tolist()
    except (OSError, RuntimeError):
        _LOCAL_MODELS.pop(model_name, None)
        _UNAVAILABLE_LOCAL_MODELS.add(model_name)
        return None


def split_compiled_truth_and_timeline(text: str) -> tuple[str, str]:
    """Separa o topo reescritível (Compiled Truth) do histórico abaixo de `<!-- timeline -->`."""
    if not text:
        return "", ""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.strip() == TIMELINE_MARKER:
            top = "\n".join(lines[:index]).strip()
            bottom = "\n".join(lines[index + 1 :]).strip()
            return top, bottom
    return text.strip(), ""


def compose_compiled_truth_document(
    compiled_truth: str,
    timeline_entries: Sequence[str] = (),
    *,
    existing_text: str | None = None,
    today: str | None = None,
) -> str:
    """Reescreve apenas o topo Compiled Truth preservando o histórico abaixo de `<!-- timeline -->`."""
    existing_lines: list[str] = []
    if existing_text:
        _, existing_timeline = split_compiled_truth_and_timeline(existing_text)
        if existing_timeline:
            existing_lines = [line for line in existing_timeline.splitlines() if line.strip()]

    day_str = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    seen = {line.strip() for line in existing_lines}
    appended = list(existing_lines)
    for entry in timeline_entries:
        cleaned = " ".join(str(entry).split()).strip()
        if not cleaned:
            continue
        formatted = (
            cleaned
            if _TIMELINE_DATE_RE.match(cleaned)
            else f"- {day_str}: {cleaned}"
        )
        if not formatted.startswith("- "):
            formatted = f"- {formatted}"
        if formatted not in seen:
            seen.add(formatted)
            appended.append(formatted)

    top = compiled_truth.strip()
    parts = [top] if top else []
    parts.append(TIMELINE_MARKER)
    if appended:
        parts.append("\n".join(appended))
    return "\n\n".join(parts) + "\n"


def extract_wikilinks(text: str) -> tuple[str, ...]:
    """Extrai `[[wikilinks]]` normalizados via regex sem chamadas a LLM."""
    if not text:
        return ()
    seen: list[str] = []
    seen_cf: set[str] = set()
    for raw in _WIKILINK_RE.findall(text):
        normalized = " ".join(raw.split()).strip()
        if not normalized:
            continue
        key = normalized.casefold()
        if key not in seen_cf:
            seen_cf.add(key)
            seen.append(normalized)
    return tuple(seen)


def canonicalize_url_for_dedup(url: str) -> str:
    """Normaliza URL HTTP(S) em CPU removendo fragmentos e parâmetros de rastreamento."""
    if not isinstance(url, str) or any(ord(c) < 32 for c in url):
        raise ValueError("URL inválida.")
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise ValueError("Somente URLs HTTP(S) sem credenciais são aceitas.")
    host = parts.hostname.lower().encode("idna").decode("ascii")
    if ":" in host:
        host = f"[{host}]"
    port = parts.port
    netloc = host + (
        f":{port}" if port and (parts.scheme.lower(), port) not in {("http", 80), ("https", 443)} else ""
    )
    query = urlencode(sorted(
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in {"fbclid", "gclid"}
    ))
    scheme = "https" if host == "arxiv.org" and parts.scheme.lower() == "http" else parts.scheme.lower()
    return urlunsplit((scheme, netloc, parts.path or "/", query, ""))


def compute_content_hash(content: str) -> str:
    """Calcula SHA-256 determinístico do conteúdo normalizado em CPU."""
    normalized = re.sub(r"\s+", " ", content or "").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def check_duplicate_source(
    db_path: Path,
    *,
    url: str | None = None,
    content: str | None = None,
    app_name: str | None = None,
    user_id: str | None = None,
) -> bool:
    """Verifica deduplicação em CPU por URL canônica ou content_hash antes de chamar LLM."""
    db_path = Path(db_path)
    if not db_path.is_file():
        return False
    canonical = canonicalize_url_for_dedup(url) if url else None
    digest = compute_content_hash(content) if content is not None else None
    if canonical is None and digest is None:
        return False

    with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "factory_memory_sources" in tables:
            clauses: list[str] = []
            params: list[str] = []
            if canonical is not None:
                clauses.append("canonical_url = ?")
                params.append(canonical)
            if digest is not None:
                clauses.append("content_hash = ?")
                params.append(digest)
            scope = ""
            if app_name is not None and user_id is not None:
                scope = " AND app_name = ? AND user_id = ?"
                params.extend((app_name, user_id))
            sql = f"SELECT 1 FROM factory_memory_sources WHERE ({' OR '.join(clauses)}){scope} LIMIT 1"
            if conn.execute(sql, params).fetchone():
                return True
        if "radar_notes" in tables:
            if canonical is not None and conn.execute(
                "SELECT 1 FROM radar_notes WHERE canonical_url = ? LIMIT 1", (canonical,)
            ).fetchone():
                return True
            if digest is not None and conn.execute(
                "SELECT 1 FROM radar_notes WHERE content_hash = ? LIMIT 1", (digest,)
            ).fetchone():
                return True
    return False


def rrf_score(rank: int, *, k: int = _RRF_K, weight: float = 1.0) -> float:
    """Reciprocal Rank Fusion determinística para rank 1-indexado."""
    if rank < 1:
        raise ValueError("rank deve ser >= 1.")
    return weight / (k + rank)


class VectorBackend(Protocol):
    async def upsert(self, *, app_name: str, user_id: str, session_id: str,
                     event_id: str, text: str) -> None: ...

    async def search(self, *, app_name: str, user_id: str,
                     query: str) -> list[tuple[str, str]]: ...


_SCHEMA = """
CREATE TABLE IF NOT EXISTS factory_memories (
    id INTEGER PRIMARY KEY,
    app_name TEXT NOT NULL,
    user_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    author TEXT,
    timestamp TEXT,
    content_json TEXT NOT NULL,
    body TEXT NOT NULL,
    UNIQUE(app_name, user_id, session_id, event_id)
);
CREATE VIRTUAL TABLE IF NOT EXISTS factory_memories_fts
USING fts5(body, content='factory_memories', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS factory_memories_insert AFTER INSERT ON factory_memories BEGIN
    INSERT INTO factory_memories_fts(rowid, body) VALUES (new.id, new.body);
END;
CREATE TRIGGER IF NOT EXISTS factory_memories_delete AFTER DELETE ON factory_memories BEGIN
    INSERT INTO factory_memories_fts(factory_memories_fts, rowid, body)
    VALUES ('delete', old.id, old.body);
END;
CREATE TRIGGER IF NOT EXISTS factory_memories_update AFTER UPDATE ON factory_memories BEGIN
    INSERT INTO factory_memories_fts(factory_memories_fts, rowid, body)
    VALUES ('delete', old.id, old.body);
    INSERT INTO factory_memories_fts(rowid, body) VALUES (new.id, new.body);
END;
CREATE TABLE IF NOT EXISTS factory_memory_sources (
    id INTEGER PRIMARY KEY,
    app_name TEXT NOT NULL,
    user_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    canonical_url TEXT,
    content_hash TEXT NOT NULL,
    dedupe_key TEXT NOT NULL UNIQUE,
    compiled_truth TEXT NOT NULL DEFAULT '',
    wikilinks_json TEXT NOT NULL DEFAULT '[]',
    last_verified TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_sources_url ON factory_memory_sources(canonical_url);
CREATE INDEX IF NOT EXISTS idx_memory_sources_hash ON factory_memory_sources(content_hash);
"""


class SQLiteMemoryService(BaseMemoryService):
    def __init__(
        self,
        db_path: Path,
        vector_backend: VectorBackend | None = None,
        reranker: CrossEncoderReranker | None = None,
    ):
        self.db_path = Path(db_path)
        self.vector_backend = vector_backend
        self.reranker = reranker

    async def _initialize(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.db_path, timeout=SQLITE_TIMEOUT) as db:
            async with db.execute("PRAGMA journal_mode=WAL") as cursor:
                if (await cursor.fetchone())[0].lower() != "wal":
                    raise RuntimeError("Não foi possível ativar WAL para a memória.")
            await db.executescript(_SCHEMA)
            await db.commit()

    async def has_duplicate(
        self,
        *,
        url: str | None = None,
        content: str | None = None,
        app_name: str | None = None,
        user_id: str | None = None,
    ) -> bool:
        """Checa em CPU se URL canônica ou hash de conteúdo já existem na memória."""
        await self._initialize()
        return await asyncio.to_thread(
            check_duplicate_source,
            self.db_path,
            url=url,
            content=content,
            app_name=app_name,
            user_id=user_id,
        )

    async def upsert_compiled_note(
        self,
        *,
        app_name: str,
        user_id: str,
        session_id: str,
        event_id: str,
        compiled_truth: str,
        timeline_entries: Sequence[str] = (),
        url: str | None = None,
        author: str = "knowledge-consolidation",
        last_verified: str | None = None,
        deduplicate_source: bool = True,
    ) -> bool:
        """Atualiza Compiled Truth preservando histórico abaixo de `<!-- timeline -->`."""
        await self._initialize()
        canonical = canonicalize_url_for_dedup(url) if url else None
        payload_for_hash = "\n".join([compiled_truth, *timeline_entries])
        content_hash = compute_content_hash(payload_for_hash)
        if deduplicate_source and await asyncio.to_thread(
            check_duplicate_source,
            self.db_path,
            url=canonical,
            content=payload_for_hash,
            app_name=app_name,
            user_id=user_id,
        ):
            return False

        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")
        timestamp = now.isoformat()
        verified = last_verified or today

        existing_body: str | None = None
        async with aiosqlite.connect(self.db_path, timeout=SQLITE_TIMEOUT) as db:
            async with db.execute(
                """SELECT body FROM factory_memories
                   WHERE app_name = ? AND user_id = ? AND session_id = ? AND event_id = ?""",
                (app_name, user_id, session_id, event_id),
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    existing_body = row[0]

            full_body = compose_compiled_truth_document(
                compiled_truth,
                timeline_entries,
                existing_text=existing_body,
                today=today,
            )
            top, _ = split_compiled_truth_and_timeline(full_body)
            wikilinks = extract_wikilinks(full_body)
            content = types.Content(role="model", parts=[types.Part(text=full_body)])

            await db.execute(
                """INSERT INTO factory_memories
                   (app_name, user_id, session_id, event_id, author, timestamp, content_json, body)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(app_name, user_id, session_id, event_id) DO UPDATE SET
                     author=excluded.author, timestamp=excluded.timestamp,
                     content_json=excluded.content_json, body=excluded.body""",
                (app_name, user_id, session_id, event_id, author, timestamp,
                 content.model_dump_json(), full_body),
            )
            dedupe_basis = canonical or f"{app_name}:{user_id}:{session_id}:{event_id}:{content_hash}"
            dedupe_key = hashlib.sha256(dedupe_basis.encode("utf-8")).hexdigest()
            await db.execute(
                """INSERT INTO factory_memory_sources
                   (app_name, user_id, session_id, event_id, canonical_url, content_hash,
                    dedupe_key, compiled_truth, wikilinks_json, last_verified, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(dedupe_key) DO UPDATE SET
                     compiled_truth=excluded.compiled_truth,
                     wikilinks_json=excluded.wikilinks_json,
                     last_verified=excluded.last_verified,
                     content_hash=excluded.content_hash""",
                (app_name, user_id, session_id, event_id, canonical, content_hash,
                 dedupe_key, top, json.dumps(list(wikilinks), ensure_ascii=False), verified, timestamp),
            )
            await db.commit()

        if self.vector_backend is not None:
            await self.vector_backend.upsert(
                app_name=app_name, user_id=user_id,
                session_id=session_id, event_id=event_id, text=full_body,
            )
        return True

    async def add_session_to_memory(self, session: Session) -> None:
        await self._initialize()
        async with aiosqlite.connect(self.db_path, timeout=SQLITE_TIMEOUT) as db:
            for event in session.events:
                if not event.content or not event.content.parts:
                    continue
                parts = [part for part in event.content.parts if part.text and not part.thought]
                if not parts:
                    continue
                body = " ".join(part.text for part in parts)
                content = types.Content(role=event.content.role, parts=parts)
                timestamp = datetime.fromtimestamp(event.timestamp, timezone.utc).isoformat()
                await db.execute(
                    """INSERT INTO factory_memories
                       (app_name, user_id, session_id, event_id, author, timestamp, content_json, body)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(app_name, user_id, session_id, event_id) DO UPDATE SET
                         author=excluded.author, timestamp=excluded.timestamp,
                         content_json=excluded.content_json, body=excluded.body""",
                    (session.app_name, session.user_id, session.id, event.id, event.author,
                     timestamp, content.model_dump_json(), body),
                )
            await db.commit()
        if self.vector_backend is not None:
            for event in session.events:
                if event.content and event.content.parts:
                    body = " ".join(
                        part.text for part in event.content.parts if part.text and not part.thought
                    )
                    if body:
                        await self.vector_backend.upsert(
                            app_name=session.app_name, user_id=session.user_id,
                            session_id=session.id, event_id=event.id, text=body,
                        )

    async def search_memory(
        self, *, app_name: str, user_id: str, query: str
    ) -> SearchMemoryResponse:
        await self._initialize()
        tokens = re.findall(r"\w+", query, flags=re.UNICODE)
        query_terms = {word.casefold() for word in tokens if word}
        query_wikilinks = {link.casefold() for link in extract_wikilinks(query)}
        expression = safe_fts5_or_query(query)

        candidates: dict[tuple[str, str], tuple[str, str, str, str, str, str]] = {}
        fts_ranks: dict[tuple[str, str], int] = {}
        vec_ranks: dict[tuple[str, str], int] = {}

        async with aiosqlite.connect(self.db_path, timeout=SQLITE_TIMEOUT) as db:
            if expression:
                async with db.execute(
                    """SELECT m.session_id, m.event_id, m.author, m.timestamp, m.content_json, m.body
                       FROM factory_memories_fts f
                       JOIN factory_memories m ON m.id = f.rowid
                       WHERE factory_memories_fts MATCH ? AND m.app_name = ? AND m.user_id = ?
                       ORDER BY bm25(factory_memories_fts) LIMIT 20""",
                    (expression, app_name, user_id),
                ) as cursor:
                    fts_rows = await cursor.fetchall()
                for rank, (session_id, event_id, author, timestamp, content_json, body) in enumerate(fts_rows, 1):
                    key = (session_id, event_id)
                    candidates[key] = (session_id, event_id, author, timestamp, content_json, body)
                    fts_ranks[key] = rank

            if self.vector_backend is not None:
                matches = await self.vector_backend.search(
                    app_name=app_name, user_id=user_id, query=query
                )
                vec_rank = 0
                for session_id, event_id in matches:
                    key = (session_id, event_id)
                    if key not in candidates:
                        async with db.execute(
                            """SELECT session_id, event_id, author, timestamp, content_json, body
                               FROM factory_memories WHERE app_name = ? AND user_id = ?
                               AND session_id = ? AND event_id = ?""",
                            (app_name, user_id, session_id, event_id),
                        ) as cursor:
                            row = await cursor.fetchone()
                        if not row:
                            continue
                        candidates[key] = row
                    vec_rank += 1
                    vec_ranks.setdefault(key, vec_rank)

        now_ts = datetime.now(timezone.utc).timestamp()
        extra_scores: dict[tuple[str, str], float] = {}
        for key, (_, _, _, timestamp, _, body) in candidates.items():
            bonus = 0.0
            top, timeline = split_compiled_truth_and_timeline(body)
            if timeline and query_terms:
                top_terms = {w.casefold() for w in re.findall(r"\w+", top, flags=re.UNICODE)}
                overlap = len(query_terms & top_terms)
                if overlap:
                    bonus += (0.5 * (overlap / len(query_terms))) / _RRF_K
            doc_links = {link.casefold() for link in extract_wikilinks(body)}
            if doc_links:
                link_hits = len(doc_links & query_wikilinks)
                if not link_hits and query_terms:
                    link_hits = sum(
                        1 for link in doc_links
                        if any(term in link for term in query_terms)
                    )
                if link_hits:
                    bonus += (0.4 * min(link_hits, 3)) / _RRF_K
            ts_ep = parse_iso_timestamp(timestamp)
            if ts_ep is not None:
                age_days = max(0.0, (now_ts - ts_ep) / 86400.0)
                bonus += compute_exponential_decay(age_days)["score"] * 0.002
            extra_scores[key] = bonus

        fused = fuse_rrf_with_consensus(fts_ranks, vec_ranks, rrf_k=_RRF_K, extra_scores=extra_scores)
        ordered_rows = [candidates[item["key"]] for item in fused if item["key"] in candidates]
        if self.reranker is not None and ordered_rows:
            ordered_rows = await self.reranker.rerank(
                query,
                ordered_rows,
                text_fn=lambda r: str(r[5]),
                limit=10,
            )
        return SearchMemoryResponse(memories=[
            MemoryEntry(id=event_id, author=author, timestamp=timestamp,
                        content=types.Content.model_validate_json(content_json))
            for _, event_id, author, timestamp, content_json, _ in ordered_rows[:10]
        ])


class CPUEmbedder:
    """Executa embeddings CPU num processo dedicado e criado somente no primeiro uso."""

    def __init__(self, model: str = "all-MiniLM-L6-v2", *, max_workers: int = 1):
        if max_workers < 1:
            raise ValueError("O número de workers deve ser positivo.")
        self.model_name = model
        self.max_workers = max_workers
        self._executor: ProcessPoolExecutor | None = None

    def _get_executor(self) -> ProcessPoolExecutor:
        if self._executor is None:
            self._executor = ProcessPoolExecutor(max_workers=self.max_workers)
        return self._executor

    async def encode_async(self, text: str) -> Sequence[float] | None:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._get_executor(), _encode_local_embedding, self.model_name, text
        )

    def close(self) -> None:
        """Encerra o pool, se ele chegou a ser inicializado."""
        if self._executor is not None:
            self._executor.shutdown(wait=True, cancel_futures=True)
            self._executor = None

    async def aclose(self) -> None:
        """Fecha o pool sem bloquear o event loop que atende o painel."""
        await asyncio.to_thread(self.close)


class SQLiteVecBackend:
    """Camada opcional sqlite-vec com quantização `int8`/`binary` em 2 estágios e fallback float32."""

    def __init__(self, db_path: Path, embedder: Callable[[str], Sequence[float]] | None = None,
                 dimensions: int = 384, *, precision: str = "float",
                 rerank: bool = True, rerank_depth: int = 40):
        if dimensions < 1:
            raise ValueError("A dimensão do vetor deve ser positiva.")
        if precision not in {"float", "int8", "binary"}:
            raise ValueError(f"precision inválida: {precision!r}")
        self.db_path = Path(db_path)
        self.embedder = embedder if embedder is not None else CPUEmbedder()
        self.dimensions = dimensions
        self.precision = precision
        self.rerank = rerank
        self.rerank_depth = max(10, int(rerank_depth))
        self.active_stage1_precision = "float"

    async def _encode(self, text: str) -> Sequence[float] | None:
        async_encoder = getattr(self.embedder, "encode_async", None)
        if async_encoder is not None:
            return await async_encoder(text)
        assert callable(self.embedder)
        return await asyncio.to_thread(self.embedder, text)

    def _connection(self) -> sqlite3.Connection:
        import sqlite_vec

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.db_path, timeout=SQLITE_TIMEOUT)
        try:
            db.enable_load_extension(True)
            sqlite_vec.load(db)
            db.enable_load_extension(False)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS factory_vector_keys (
                id INTEGER PRIMARY KEY, app_name TEXT NOT NULL, user_id TEXT NOT NULL,
                session_id TEXT NOT NULL, event_id TEXT NOT NULL,
                UNIQUE(app_name, user_id, session_id, event_id)
            )""")
            db.execute(f"""CREATE VIRTUAL TABLE IF NOT EXISTS factory_vectors
                USING vec0(embedding FLOAT[{self.dimensions}])""")
            self.active_stage1_precision = ensure_stage1_vec_table(db, self.precision, self.dimensions)
            return db
        except (sqlite3.Error, OSError):
            db.close()
            raise

    async def upsert(self, *, app_name: str, user_id: str, session_id: str,
                     event_id: str, text: str) -> None:
        vector = await self._encode(text)
        if vector is None:
            return
        await asyncio.to_thread(
            self._upsert, app_name, user_id, session_id, event_id, vector
        )

    def _upsert(self, app_name: str, user_id: str, session_id: str,
                event_id: str, vector: Sequence[float]) -> None:
        import sqlite_vec

        vector = list(vector)
        if len(vector) != self.dimensions:
            raise ValueError("Dimensão inesperada do embedding.")
        with closing(self._connection()) as db, db:
            db.execute("""INSERT OR IGNORE INTO factory_vector_keys
                (app_name,user_id,session_id,event_id) VALUES (?,?,?,?)""",
                (app_name, user_id, session_id, event_id))
            key = db.execute("""SELECT id FROM factory_vector_keys WHERE app_name=?
                AND user_id=? AND session_id=? AND event_id=?""",
                (app_name, user_id, session_id, event_id)).fetchone()[0]
            db.execute("DELETE FROM factory_vectors WHERE rowid=?", (key,))
            db.execute("INSERT INTO factory_vectors(rowid,embedding) VALUES (?,?)",
                       (key, sqlite_vec.serialize_float32(vector)))
            upsert_stage1_vector(db, int(key), vector, self.active_stage1_precision)

    async def search(self, *, app_name: str, user_id: str,
                     query: str) -> list[tuple[str, str]]:
        vector = await self._encode(query)
        if vector is None:
            return []
        return await asyncio.to_thread(self._search, app_name, user_id, vector)

    def _search(self, app_name: str, user_id: str,
                vector: Sequence[float]) -> list[tuple[str, str]]:
        vector = list(vector)
        if len(vector) != self.dimensions:
            raise ValueError("Dimensão inesperada do embedding.")
        with closing(self._connection()) as db, db:
            count = db.execute("SELECT count(*) FROM factory_vector_keys").fetchone()[0]
            if not count:
                return []
            return two_stage_vec_search(
                db,
                app_name=app_name,
                user_id=user_id,
                vector=vector,
                precision=self.active_stage1_precision,
                count=int(count),
                rerank=self.rerank,
                rerank_depth=self.rerank_depth,
            )
