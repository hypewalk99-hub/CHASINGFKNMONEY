"""Memória Nuclear estilo Letta por agente, fatos temporais com blindagem de confiança e compactação ADK."""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .compaction import DeterministicSummarizer
from .db import SQLITE_TIMEOUT
from .guardrails import _has_injection
from .secrets_scanner import mask_secrets

logger = logging.getLogger(__name__)

AGENT_NAMES: tuple[str, ...] = (
    "estudioso",
    "triagem",
    "pesquisador",
    "coder",
    "evolution",
    "revisor",
)
_AGENT_ALIASES: dict[str, str] = {
    "estudioso": "estudioso",
    "estudioso_agent": "estudioso",
    "triagem": "triagem",
    "triage": "triagem",
    "triagem_agent": "triagem",
    "triage_agent": "triagem",
    "pesquisador": "pesquisador",
    "research": "pesquisador",
    "pesquisador_agent": "pesquisador",
    "research_agent": "pesquisador",
    "coder": "coder",
    "coder_agent": "coder",
    "coder_free_agent": "coder",
    "evolution": "evolution",
    "evolution_agent": "evolution",
    "revisor": "revisor",
    "reviewer": "revisor",
    "revisor_agent": "revisor",
    "reviewer_agent": "revisor",
}

DEFAULT_CORE_BLOCKS: tuple[str, ...] = ("persona", "foco_ceo", "aprendizados", "equipe")
MAX_CORE_BLOCK_CHARS = 1200
_BLOCK_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")

TRUST_LEVELS: tuple[str, ...] = ("ceo_verified", "internal_tool", "untrusted_external")
TRUST_RANK: dict[str, int] = {
    "untrusted_external": 1,
    "internal_tool": 2,
    "ceo_verified": 3,
}

AGENT_SKILL_WALLET: dict[str, tuple[str, ...]] = {
    "estudioso": ("holding-estudioso", "auto-research", "scout"),
    "triagem": ("holding-triage", "scout"),
    "pesquisador": ("holding-research", "url-dump", "harvest"),
    "coder": ("holding-coder", "sqlite-wal-concurrency", "structured-json-recovery", "context-budget-guard"),
    "evolution": ("holding-research", "holding-coder", "holding-triage", "holding-reviewer", "holding-estudioso"),
    "revisor": ("holding-reviewer", "knowledge-consolidation", "memory-hygiene"),
}

_DEFAULT_BLOCK_TEXT: dict[str, dict[str, str]] = {
    "estudioso": {
        "persona": "Sou o Estudioso: garimpo oportunidades de alto retorno no radar e nas lições internas.",
        "foco_ceo": "Priorizar entregas úteis sem desperdiçar chamadas em alvos saturados ou em quarentena.",
        "aprendizados": "Sempre checar duplicatas e histórico antes de abrir um novo ticket.",
    },
    "triagem": {
        "persona": "Sou a Triagem: aplico o filtro scout para aprovar só o que gera ganho real.",
        "foco_ceo": "Cortar ruído cedo (PULAR) e rotear com precisão entre tool, skill, evolução ou coder.",
        "aprendizados": "Definir target_files exatos e critérios objetivos evita retrabalho no Coder.",
    },
    "pesquisador": {
        "persona": "Sou o Pesquisador: investigo evidências citáveis via IterResearch com orçamento enxuto.",
        "foco_ceo": "Usar cache e memória FTS5 antes de buscar na web e entregar contexto objetivo ao Coder.",
        "aprendizados": "Separar fatos verificados de hipóteses reduz alucinações e voltas no Revisor.",
    },
    "coder": {
        "persona": "Sou o Coder: implemento módulos Python 3.13 limpos, SQLite WAL e pytest no sandbox.",
        "foco_ceo": "Código enxuto, UTF-8 sem BOM, zero CUDA e respeito estrito ao contrato do AGENTS.md.",
        "aprendizados": "Sempre validar sintaxe e pytest isolado antes de passar o bastão ao Revisor.",
    },
    "evolution": {
        "persona": "Sou o Evolution: refino skills em worktrees isolados medindo ganho real em holdout.",
        "foco_ceo": "Nunca aceitar mutação sem melhora mensurável acima do baseline do overlay.",
        "aprendizados": "Respeitar o teto de saturação (97%) evita ciclos inúteis em skills já maduras.",
    },
    "revisor": {
        "persona": "Sou o Revisor: audito AST, segurança, segredos, SQLite WAL e pytest antes da sua decisão.",
        "foco_ceo": "Devolver ao Coder no máximo 2 vezes com apontamentos cirúrgicos e objetivos.",
        "aprendizados": "Bloquear except amplo, CUDA, BOM e desvios de escopo garante entregas seguras.",
    },
}

_MEMORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_core_memory (
    agent_name TEXT NOT NULL,
    block_key TEXT NOT NULL,
    dedupe_key TEXT NOT NULL UNIQUE,
    content TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    updated_by TEXT NOT NULL DEFAULT 'agent',
    PRIMARY KEY (agent_name, block_key)
);

CREATE TABLE IF NOT EXISTS agent_memory_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    agent_scope TEXT NOT NULL,
    fact_key TEXT NOT NULL DEFAULT '',
    fact TEXT NOT NULL,
    trust_level TEXT NOT NULL CHECK(trust_level IN ('ceo_verified', 'internal_tool', 'untrusted_external')),
    source TEXT NOT NULL DEFAULT '',
    valid_from TEXT NOT NULL,
    valid_to TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_memory_scope_valid
    ON agent_memory_entries(agent_scope, valid_to, id DESC);
CREATE INDEX IF NOT EXISTS idx_agent_memory_fact_key
    ON agent_memory_entries(agent_scope, fact_key);
"""


def _iso_now(now: float | None = None) -> str:
    ts = time.time() if now is None else now
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _open_wal(db_path: Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=max(float(SQLITE_TIMEOUT), 30.0))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(_MEMORY_SCHEMA)
    return conn


def _open_ro(db_path: Path) -> sqlite3.Connection | None:
    path = Path(db_path)
    if not path.is_file():
        return None
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=SQLITE_TIMEOUT)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _existing_tables(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }


def normalize_memory_agent(agent_name: str) -> str:
    """Resolve o identificador canônico do especialista do escritório."""
    key = (agent_name or "").strip().casefold()
    canon = _AGENT_ALIASES.get(key)
    if canon is None:
        raise ValueError(f"Agente inválido para memória nuclear: {agent_name!r}")
    return canon


def normalize_memory_scope(scope: str) -> str:
    """Normaliza escopo de memória (`holding` ou um dos 6 especialistas)."""
    key = (scope or "").strip().casefold()
    if key == "holding":
        return "holding"
    return normalize_memory_agent(key)


def get_core_memory(db_path: Path, agent_name: str) -> list[dict[str, Any]]:
    """Lê blocos de Memória Nuclear do agente sem criar banco inexistente."""
    canon = normalize_memory_agent(agent_name)
    stored: dict[str, sqlite3.Row] = {}
    conn = _open_ro(db_path)
    if conn is not None:
        with closing(conn):
            if "agent_core_memory" in _existing_tables(conn):
                for row in conn.execute(
                    "SELECT * FROM agent_core_memory WHERE agent_name = ? ORDER BY block_key ASC",
                    (canon,),
                ):
                    stored[str(row["block_key"])] = row

    defaults = dict(_DEFAULT_BLOCK_TEXT.get(canon, {}))
    if "equipe" not in stored:
        from .team_roster import render_team_roster_block

        defaults["equipe"] = render_team_roster_block(canon)
    seen: set[str] = set()
    blocks: list[dict[str, Any]] = []
    for key in DEFAULT_CORE_BLOCKS:
        seen.add(key)
        row = stored.get(key)
        blocks.append(
            {
                "agentName": canon,
                "blockKey": key,
                "content": mask_secrets(row["content"]) if row is not None else defaults.get(key, ""),
                "updatedAt": row["updated_at"] if row is not None else None,
                "updatedBy": row["updated_by"] if row is not None else "default",
                "isDefault": row is None,
            }
        )
    for key, row in sorted(stored.items()):
        if key in seen:
            continue
        blocks.append(
            {
                "agentName": canon,
                "blockKey": key,
                "content": mask_secrets(row["content"]),
                "updatedAt": row["updated_at"],
                "updatedBy": row["updated_by"],
                "isDefault": False,
            }
        )
    return blocks


def render_core_memory_prompt(db_path: Path, agent_name: str) -> str:
    """Renderiza a Memória Nuclear estilo Letta pronta para injeção no contexto do agente."""
    canon = normalize_memory_agent(agent_name)
    blocks = get_core_memory(db_path, canon)
    facts = recall_agent_facts(db_path, canon, include_holding=True, limit=6)
    lines = [f"[MEMÓRIA NUCLEAR | {canon}]"]
    for block in blocks:
        text = str(block["content"] or "").strip()
        if text:
            lines.append(f"- {block['blockKey']}: {text}")
    if facts:
        lines.append("[FATOS ATIVOS]")
        for item in facts:
            lines.append(f"- ({item['agentScope']} | {item['trustLevel']}): {item['fact']}")
    return "\n".join(lines)


def set_core_memory_block(
    db_path: Path,
    agent_name: str,
    block_key: str,
    content: str,
    *,
    updated_by: str = "ceo",
    caller_agent: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Atualiza bloco de Memória Nuclear com isolamento estrito por agente e sanitização."""
    canon = normalize_memory_agent(agent_name)
    if caller_agent is not None and normalize_memory_agent(caller_agent) != canon:
        raise PermissionError("Um agente só pode modificar sua própria Memória Nuclear.")
    key = (block_key or "").strip().casefold()
    if not _BLOCK_KEY_RE.fullmatch(key):
        raise ValueError("block_key inválido (use 2-40 caracteres a-z, 0-9, _).")
    if not isinstance(content, str):
        raise ValueError("content deve ser texto.")
    cleaned = mask_secrets(content.strip())
    if _has_injection(cleaned):
        raise ValueError("Conteúdo bloqueado por padrão suspeito de prompt injection.")
    if len(cleaned) > MAX_CORE_BLOCK_CHARS:
        cleaned = cleaned[:MAX_CORE_BLOCK_CHARS]
    iso = _iso_now(now)
    dedupe_key = f"core:{canon}:{key}"
    safe_by = mask_secrets((updated_by or "ceo").strip())[:64] or "ceo"

    with closing(_open_wal(db_path)) as conn, conn:
        conn.execute(
            """INSERT INTO agent_core_memory
               (agent_name, block_key, dedupe_key, content, updated_at, updated_by)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(agent_name, block_key) DO UPDATE SET
                   content = excluded.content,
                   updated_at = excluded.updated_at,
                   updated_by = excluded.updated_by""",
            (canon, key, dedupe_key, cleaned, iso, safe_by),
        )
    return {
        "agentName": canon,
        "blockKey": key,
        "content": cleaned,
        "updatedAt": iso,
        "updatedBy": safe_by,
        "isDefault": False,
    }


def remember_fact(
    db_path: Path,
    fact: str,
    *,
    scope: str = "holding",
    trust_level: str = "internal_tool",
    fact_key: str = "",
    source: str = "",
    valid_from: str | None = None,
    valid_to: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Persiste fato temporal em SQLite WAL impedindo sobrescrita de ceo_verified por fonte não confiável."""
    norm_scope = normalize_memory_scope(scope)
    if trust_level not in TRUST_LEVELS:
        raise ValueError(f"trust_level inválido: {trust_level!r}")
    clean_fact = mask_secrets((fact or "").strip())
    if not clean_fact:
        raise ValueError("fact não pode ser vazio.")
    if _has_injection(clean_fact):
        raise ValueError("Fato bloqueado por padrão suspeito de prompt injection.")
    clean_fact = clean_fact[:800]
    norm_key = re.sub(r"[^a-z0-9_:-]+", "-", (fact_key or "").strip().casefold()).strip("-")[:80]
    iso = _iso_now(now)
    effective_from = (valid_from or iso).strip()
    effective_to = valid_to.strip() if isinstance(valid_to, str) and valid_to.strip() else None
    incoming_rank = TRUST_RANK[trust_level]

    with closing(_open_wal(db_path)) as conn, conn:
        if norm_key:
            existing_rows = conn.execute(
                """SELECT id, trust_level FROM agent_memory_entries
                   WHERE agent_scope = ? AND fact_key = ?
                     AND (valid_to IS NULL OR valid_to > ?)
                   ORDER BY id DESC""",
                (norm_scope, norm_key, iso),
            ).fetchall()
            for existing in existing_rows:
                existing_rank = TRUST_RANK.get(str(existing["trust_level"]), 1)
                if existing_rank > incoming_rank:
                    raise PermissionError(
                        f"Fato protegido por trust_level='{existing['trust_level']}' "
                        f"não pode ser sobrescrito por '{trust_level}'."
                    )
            if existing_rows:
                conn.executemany(
                    "UPDATE agent_memory_entries SET valid_to = ?, updated_at = ? WHERE id = ?",
                    [(iso, iso, int(r["id"])) for r in existing_rows],
                )

        digest = hashlib.sha256(
            f"{norm_scope}|{norm_key}|{clean_fact}|{trust_level}|{effective_from}".encode("utf-8")
        ).hexdigest()[:24]
        dedupe_key = f"fact:{norm_scope}:{digest}"
        conn.execute(
            """INSERT OR IGNORE INTO agent_memory_entries
               (dedupe_key, agent_scope, fact_key, fact, trust_level, source, valid_from, valid_to, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                dedupe_key,
                norm_scope,
                norm_key,
                clean_fact,
                trust_level,
                mask_secrets((source or "").strip())[:160],
                effective_from,
                effective_to,
                iso,
                iso,
            ),
        )
        row = conn.execute(
            "SELECT * FROM agent_memory_entries WHERE dedupe_key = ?",
            (dedupe_key,),
        ).fetchone()
    assert row is not None
    return {
        "id": int(row["id"]),
        "agentScope": row["agent_scope"],
        "factKey": row["fact_key"],
        "fact": mask_secrets(row["fact"]),
        "trustLevel": row["trust_level"],
        "source": mask_secrets(row["source"]),
        "validFrom": row["valid_from"],
        "validTo": row["valid_to"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def recall_agent_facts(
    db_path: Path,
    scope: str,
    *,
    include_holding: bool = True,
    as_of: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Recupera fatos temporais válidos na data informada sem criar banco."""
    norm_scope = normalize_memory_scope(scope)
    conn = _open_ro(db_path)
    if conn is None:
        return []
    check_at = as_of or _iso_now()
    scopes = [norm_scope]
    if include_holding and norm_scope != "holding":
        scopes.append("holding")
    placeholders = ", ".join("?" for _ in scopes)
    safe_limit = max(1, min(int(limit or 20), 100))
    with closing(conn):
        if "agent_memory_entries" not in _existing_tables(conn):
            return []
        rows = conn.execute(
            f"""SELECT * FROM agent_memory_entries
                WHERE agent_scope IN ({placeholders})
                  AND valid_from <= ?
                  AND (valid_to IS NULL OR valid_to > ?)
                ORDER BY CASE trust_level WHEN 'ceo_verified' THEN 3 WHEN 'internal_tool' THEN 2 ELSE 1 END DESC,
                         id DESC
                LIMIT ?""",
            (*scopes, check_at, check_at, safe_limit),
        ).fetchall()
    return [
        {
            "id": int(row["id"]),
            "agentScope": row["agent_scope"],
            "factKey": row["fact_key"],
            "fact": mask_secrets(row["fact"]),
            "trustLevel": row["trust_level"],
            "source": mask_secrets(row["source"]),
            "validFrom": row["valid_from"],
            "validTo": row["valid_to"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }
        for row in rows
    ]


def build_agent_memory_tools(db_path: Path, agent_name: str) -> list[Callable]:
    """Cria ferramentas seguras de Memória Nuclear e Fatos vinculadas ao próprio agente."""
    owner_agent = normalize_memory_agent(agent_name)

    def update_my_core_memory(block_key: str, content: str) -> dict[str, Any]:
        """Atualiza um bloco curto da própria Memória Nuclear (`persona`, `foco_ceo`, `aprendizados`)."""
        try:
            saved = set_core_memory_block(
                db_path,
                owner_agent,
                block_key,
                content,
                updated_by=owner_agent,
                caller_agent=owner_agent,
            )
            return {"updated": True, **saved}
        except (PermissionError, ValueError) as err:
            return {"updated": False, "error": str(err)}

    def remember_fact_tool(
        fact: str,
        scope: str = "holding",
        trust_level: str = "internal_tool",
        fact_key: str = "",
    ) -> dict[str, Any]:
        """Grava um fato com escopo e nível de confiança (`internal_tool` ou `untrusted_external`)."""
        # Agentes autônomos não podem forjar fatos ceo_verified pelo chat.
        effective_trust = "internal_tool" if trust_level == "ceo_verified" else trust_level
        try:
            stored = remember_fact(
                db_path,
                fact,
                scope=scope,
                trust_level=effective_trust,
                fact_key=fact_key,
                source=owner_agent,
            )
            return {"stored": True, **stored}
        except (PermissionError, ValueError) as err:
            return {"stored": False, "error": str(err)}

    remember_fact_tool.__name__ = "remember_fact"
    return [update_my_core_memory, remember_fact_tool]


def build_events_compaction_config(
    *,
    token_threshold: int = 16000,
    event_retention_size: int = 5,
):
    """Instancia EventsCompactionConfig nativo do ADK com fallback seguro entre versões."""
    try:
        from google.adk.apps._configs import EventsCompactionConfig

        return EventsCompactionConfig(
            token_threshold=token_threshold,
            event_retention_size=event_retention_size,
            summarizer=DeterministicSummarizer(),
        )
    except (ImportError, TypeError, ValueError) as err:
        logger.debug("EventsCompactionConfig indisponível nesta versão do ADK (%s).", type(err).__name__)
        return None
