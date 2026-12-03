"""Memória Nuclear estilo Letta por agente, fatos temporais com blindagem de confiança e compactação ADK."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import time
from collections.abc import Sequence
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
ALWAYS_READ_ONLY_BLOCKS: frozenset[str] = frozenset({"equipe"})
MAX_CORE_BLOCK_CHARS = 1200
_MIN_BLOCK_LIMIT = 100
_MAX_BLOCK_LIMIT = 4000
_BLOCK_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")

DEFAULT_BLOCK_DESCRIPTIONS: dict[str, str] = {
    "persona": "Identidade, papel técnico e postura esperada deste especialista.",
    "foco_ceo": "Prioridades e diretrizes definidas pelo CEO; quando travado, é somente leitura para o agente.",
    "aprendizados": "Lições práticas, regras verificadas e erros a evitar no trabalho diário.",
    "equipe": "Diretório vivo dos 6 colegas da Holding e quando delegar ou propor ideias.",
}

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
    read_only INTEGER NOT NULL DEFAULT 0,
    description TEXT NOT NULL DEFAULT '',
    char_limit INTEGER NOT NULL DEFAULT 1200,
    updated_at TEXT NOT NULL,
    updated_by TEXT NOT NULL DEFAULT 'agent',
    PRIMARY KEY (agent_name, block_key)
);

CREATE TABLE IF NOT EXISTS agent_core_memory_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_name TEXT NOT NULL,
    block_key TEXT NOT NULL,
    sequence_number INTEGER NOT NULL,
    value TEXT NOT NULL,
    actor_type TEXT NOT NULL DEFAULT 'ceo',
    actor_id TEXT NOT NULL DEFAULT 'ceo',
    created_at TEXT NOT NULL,
    UNIQUE (agent_name, block_key, sequence_number)
);
CREATE INDEX IF NOT EXISTS idx_agent_core_history_lookup
    ON agent_core_memory_history(agent_name, block_key, sequence_number DESC);

CREATE TABLE IF NOT EXISTS agent_memory_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    agent_scope TEXT NOT NULL,
    fact_key TEXT NOT NULL DEFAULT '',
    fact TEXT NOT NULL,
    tags_json TEXT NOT NULL DEFAULT '[]',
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

CREATE TABLE IF NOT EXISTS agent_memory_sleeptime_state (
    agent_name TEXT PRIMARY KEY,
    last_processed_entry_id INTEGER NOT NULL DEFAULT 0,
    last_run_at TEXT,
    last_status TEXT NOT NULL DEFAULT 'idle'
);

CREATE VIRTUAL TABLE IF NOT EXISTS agent_memory_facts_fts
USING fts5(fact, fact_key, tags_json, content='agent_memory_entries', content_rowid='id');

CREATE TRIGGER IF NOT EXISTS agent_memory_facts_ai AFTER INSERT ON agent_memory_entries BEGIN
    INSERT INTO agent_memory_facts_fts(rowid, fact, fact_key, tags_json)
    VALUES (new.id, new.fact, new.fact_key, new.tags_json);
END;

CREATE TRIGGER IF NOT EXISTS agent_memory_facts_ad AFTER DELETE ON agent_memory_entries BEGIN
    INSERT INTO agent_memory_facts_fts(agent_memory_facts_fts, rowid, fact, fact_key, tags_json)
    VALUES ('delete', old.id, old.fact, old.fact_key, old.tags_json);
END;

CREATE TRIGGER IF NOT EXISTS agent_memory_facts_au AFTER UPDATE ON agent_memory_entries BEGIN
    INSERT INTO agent_memory_facts_fts(agent_memory_facts_fts, rowid, fact, fact_key, tags_json)
    VALUES ('delete', old.id, old.fact, old.fact_key, old.tags_json);
    INSERT INTO agent_memory_facts_fts(rowid, fact, fact_key, tags_json)
    VALUES (new.id, new.fact, new.fact_key, new.tags_json);
END;
"""


def _iso_now(now: float | None = None) -> str:
    ts = time.time() if now is None else now
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _ensure_memory_columns(conn: sqlite3.Connection) -> None:
    core_cols = _table_columns(conn, "agent_core_memory")
    if "read_only" not in core_cols:
        conn.execute("ALTER TABLE agent_core_memory ADD COLUMN read_only INTEGER NOT NULL DEFAULT 0")
    if "description" not in core_cols:
        conn.execute("ALTER TABLE agent_core_memory ADD COLUMN description TEXT NOT NULL DEFAULT ''")
    if "char_limit" not in core_cols:
        conn.execute("ALTER TABLE agent_core_memory ADD COLUMN char_limit INTEGER NOT NULL DEFAULT 1200")
    entry_cols = _table_columns(conn, "agent_memory_entries")
    if "tags_json" not in entry_cols:
        conn.execute("ALTER TABLE agent_memory_entries ADD COLUMN tags_json TEXT NOT NULL DEFAULT '[]'")
    fts_row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_memory_facts_fts'"
    ).fetchone()
    if fts_row is not None:
        conn.execute("INSERT INTO agent_memory_facts_fts(agent_memory_facts_fts) VALUES ('rebuild')")


def _open_wal(db_path: Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=max(float(SQLITE_TIMEOUT), 30.0))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(_MEMORY_SCHEMA)
    _ensure_memory_columns(conn)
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


def _normalize_block_key(block_key: str) -> str:
    key = (block_key or "").strip().casefold()
    if not _BLOCK_KEY_RE.fullmatch(key):
        raise ValueError("block_key inválido (use 2-40 caracteres a-z, 0-9, _).")
    return key


def _default_block_content(canon: str, key: str) -> str:
    if key == "equipe":
        from .team_roster import render_team_roster_block

        return render_team_roster_block(canon)
    return _DEFAULT_BLOCK_TEXT.get(canon, {}).get(key, "")


def _default_block_description(key: str) -> str:
    return DEFAULT_BLOCK_DESCRIPTIONS.get(key, f"Bloco de memória nuclear '{key}'.")


def get_core_memory(db_path: Path, agent_name: str) -> list[dict[str, Any]]:
    """Lê blocos de Memória Nuclear do agente sem criar banco inexistente."""
    canon = normalize_memory_agent(agent_name)
    stored: dict[str, sqlite3.Row] = {}
    history_counts: dict[str, int] = {}
    has_ro_col = False
    has_desc_col = False
    has_limit_col = False

    conn = _open_ro(db_path)
    if conn is not None:
        with closing(conn):
            tables = _existing_tables(conn)
            if "agent_core_memory" in tables:
                cols = _table_columns(conn, "agent_core_memory")
                has_ro_col = "read_only" in cols
                has_desc_col = "description" in cols
                has_limit_col = "char_limit" in cols
                for row in conn.execute(
                    "SELECT * FROM agent_core_memory WHERE agent_name = ? ORDER BY block_key ASC",
                    (canon,),
                ):
                    stored[str(row["block_key"])] = row
            if "agent_core_memory_history" in tables:
                for row in conn.execute(
                    "SELECT block_key, COUNT(*) AS cnt FROM agent_core_memory_history WHERE agent_name = ? GROUP BY block_key",
                    (canon,),
                ):
                    history_counts[str(row["block_key"])] = int(row["cnt"] or 0)

    def _build_entry(key: str, row: sqlite3.Row | None) -> dict[str, Any]:
        content = mask_secrets(row["content"]) if row is not None else _default_block_content(canon, key)
        raw_desc = str(row["description"]) if (row is not None and has_desc_col) else ""
        desc = mask_secrets(raw_desc.strip()) or _default_block_description(key)
        raw_limit = int(row["char_limit"] or 0) if (row is not None and has_limit_col) else 0
        char_limit = raw_limit if raw_limit >= _MIN_BLOCK_LIMIT else MAX_CORE_BLOCK_CHARS
        read_only = True if key in ALWAYS_READ_ONLY_BLOCKS else (bool(row["read_only"]) if (row is not None and has_ro_col) else False)
        total_hist = history_counts.get(key, 0)
        return {
            "agentName": canon,
            "blockKey": key,
            "content": content,
            "description": desc,
            "readOnly": read_only,
            "charLimit": char_limit,
            "charCount": len(content),
            "canUndo": total_hist > 1,
            "historyCount": max(0, total_hist - 1),
            "updatedAt": row["updated_at"] if row is not None else None,
            "updatedBy": row["updated_by"] if row is not None else "default",
            "isDefault": row is None,
        }

    seen: set[str] = set()
    blocks: list[dict[str, Any]] = []
    for key in DEFAULT_CORE_BLOCKS:
        seen.add(key)
        blocks.append(_build_entry(key, stored.get(key)))
    for key, row in sorted(stored.items()):
        if key not in seen:
            blocks.append(_build_entry(key, row))
    return blocks


def set_core_memory_block(
    db_path: Path,
    agent_name: str,
    block_key: str,
    content: str | None = None,
    *,
    read_only: bool | None = None,
    description: str | None = None,
    char_limit: int | None = None,
    updated_by: str = "ceo",
    caller_agent: str | None = None,
    actor_type: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Atualiza bloco de Memória Nuclear com isolamento por agente, metadados e histórico undo."""
    canon = normalize_memory_agent(agent_name)
    if caller_agent is not None and normalize_memory_agent(caller_agent) != canon:
        raise PermissionError("Um agente só pode modificar sua própria Memória Nuclear.")
    key = _normalize_block_key(block_key)
    if caller_agent is not None and (read_only is not None or char_limit is not None):
        raise PermissionError("Somente o CEO pode alterar read_only ou char_limit do bloco.")
    if key in ALWAYS_READ_ONLY_BLOCKS:
        if caller_agent is not None:
            raise PermissionError(f"O bloco '{key}' é somente leitura (read_only=True).")
        if read_only is False:
            raise PermissionError(f"O bloco '{key}' é sempre somente leitura (read_only=True).")

    if content is None and read_only is None and description is None and char_limit is None:
        raise ValueError("Informe content ou metadados para atualizar o bloco.")
    if content is not None and not isinstance(content, str):
        raise ValueError("content deve ser texto.")

    iso = _iso_now(now)
    dedupe_key = f"core:{canon}:{key}"
    safe_by = mask_secrets((updated_by or "ceo").strip())[:64] or "ceo"
    eff_actor_type = actor_type or ("agent" if caller_agent is not None else ("sleeptime" if safe_by == "sleeptime" else "ceo"))

    with closing(_open_wal(db_path)) as conn, conn:
        existing = conn.execute(
            "SELECT * FROM agent_core_memory WHERE agent_name = ? AND block_key = ?",
            (canon, key),
        ).fetchone()
        prev_content = str(existing["content"]) if existing is not None else _default_block_content(canon, key)
        prev_ro = True if key in ALWAYS_READ_ONLY_BLOCKS else (bool(existing["read_only"]) if existing is not None else False)
        if caller_agent is not None and prev_ro:
            raise PermissionError(f"O bloco '{key}' está travado em modo somente leitura (read_only=True).")

        prev_limit = int(existing["char_limit"] or MAX_CORE_BLOCK_CHARS) if existing is not None else MAX_CORE_BLOCK_CHARS
        next_limit = prev_limit if char_limit is None else max(_MIN_BLOCK_LIMIT, min(int(char_limit), _MAX_BLOCK_LIMIT))
        next_ro = True if key in ALWAYS_READ_ONLY_BLOCKS else (prev_ro if read_only is None else bool(read_only))
        prev_desc = str(existing["description"]) if existing is not None else ""
        next_desc = (
            mask_secrets(description.strip())[:300]
            if isinstance(description, str)
            else (prev_desc or _default_block_description(key))
        )

        if content is None:
            cleaned = prev_content[:next_limit]
        else:
            cleaned = mask_secrets(content.strip())
            if _has_injection(cleaned):
                raise ValueError("Conteúdo bloqueado por padrão suspeito de prompt injection.")
            if len(cleaned) > next_limit:
                cleaned = cleaned[:next_limit]

        should_record_history = content is not None and cleaned != prev_content
        if should_record_history:
            max_row = conn.execute(
                "SELECT MAX(sequence_number) AS max_seq FROM agent_core_memory_history WHERE agent_name = ? AND block_key = ?",
                (canon, key),
            ).fetchone()
            max_seq = int(max_row["max_seq"]) if max_row and max_row["max_seq"] is not None else None
            if max_seq is None:
                prev_actor_id = str(existing["updated_by"]) if existing is not None else "default"
                prev_actor_type = "system" if existing is None else ("agent" if prev_actor_id in AGENT_NAMES else "ceo")
                prev_ts = str(existing["updated_at"]) if existing is not None else iso
                conn.execute(
                    """INSERT INTO agent_core_memory_history
                       (agent_name, block_key, sequence_number, value, actor_type, actor_id, created_at)
                       VALUES (?, ?, 1, ?, ?, ?, ?)""",
                    (canon, key, prev_content, prev_actor_type, prev_actor_id, prev_ts),
                )
                next_seq = 2
            else:
                next_seq = max_seq + 1
            conn.execute(
                """INSERT INTO agent_core_memory_history
                   (agent_name, block_key, sequence_number, value, actor_type, actor_id, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (canon, key, next_seq, cleaned, eff_actor_type, safe_by, iso),
            )

        conn.execute(
            """INSERT INTO agent_core_memory
               (agent_name, block_key, dedupe_key, content, read_only, description, char_limit, updated_at, updated_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(agent_name, block_key) DO UPDATE SET
                   content = excluded.content,
                   read_only = excluded.read_only,
                   description = excluded.description,
                   char_limit = excluded.char_limit,
                   updated_at = excluded.updated_at,
                   updated_by = excluded.updated_by""",
            (canon, key, dedupe_key, cleaned, 1 if next_ro else 0, next_desc, next_limit, iso, safe_by),
        )
        hist_cnt_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM agent_core_memory_history WHERE agent_name = ? AND block_key = ?",
            (canon, key),
        ).fetchone()
        total_hist = int(hist_cnt_row["cnt"] or 0) if hist_cnt_row else 0

    return {
        "agentName": canon,
        "blockKey": key,
        "content": cleaned,
        "description": next_desc,
        "readOnly": next_ro,
        "charLimit": next_limit,
        "charCount": len(cleaned),
        "canUndo": total_hist > 1,
        "historyCount": max(0, total_hist - 1),
        "updatedAt": iso,
        "updatedBy": safe_by,
        "isDefault": False,
    }


def _normalize_tags(tags: Sequence[str] | str | None) -> list[str]:
    if not tags:
        return []
    raw_items = tags.split(",") if isinstance(tags, str) else list(tags)
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in raw_items:
        norm = mask_secrets(str(item).strip()).casefold()[:40]
        if norm and norm not in seen:
            seen.add(norm)
            cleaned.append(norm)
        if len(cleaned) >= 16:
            break
    return cleaned


def _parse_tags_json(raw: Any) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [mask_secrets(str(t).strip().casefold()) for t in parsed if str(t).strip()]


def _normalize_iso_bound(value: str, *, end_of_day: bool = False) -> str:
    text = (value or "").strip()
    if not text:
        raise ValueError("Filtro de data/hora não pode ser vazio.")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return f"{text}T23:59:59.999999Z" if end_of_day else f"{text}T00:00:00Z"
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as err:
        raise ValueError(f"Data/hora ISO inválida: {value!r}") from err
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


def _serialize_fact_row(row: sqlite3.Row) -> dict[str, Any]:
    cols = set(row.keys())
    return {
        "id": int(row["id"]),
        "agentScope": row["agent_scope"],
        "factKey": row["fact_key"],
        "fact": mask_secrets(row["fact"]),
        "tags": _parse_tags_json(row["tags_json"]) if "tags_json" in cols else [],
        "trustLevel": row["trust_level"],
        "source": mask_secrets(row["source"]),
        "validFrom": row["valid_from"],
        "validTo": row["valid_to"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def remember_fact(
    db_path: Path,
    fact: str,
    *,
    scope: str = "holding",
    trust_level: str = "internal_tool",
    fact_key: str = "",
    tags: Sequence[str] | str | None = None,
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
    tags_json = json.dumps(_normalize_tags(tags), ensure_ascii=False)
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
               (dedupe_key, agent_scope, fact_key, fact, tags_json, trust_level, source, valid_from, valid_to, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                dedupe_key,
                norm_scope,
                norm_key,
                clean_fact,
                tags_json,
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
    return _serialize_fact_row(row)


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


from .agent_memory_ops import (  # noqa: E402, F401
    build_agent_memory_tools,
    build_surgical_memory_tools,
    get_core_memory_history,
    insert_core_memory_block,
    recall_agent_facts,
    render_core_memory_prompt,
    replace_core_memory_block,
    rethink_core_memory_block,
    run_sleeptime_consolidation,
    undo_core_memory_block,
)
