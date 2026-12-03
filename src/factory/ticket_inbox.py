"""Persistência concorrente de tickets para workers locais do swarm."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

OFFICE_STATUSES: tuple[str, ...] = (
    "trabalhando",
    "aguardando_revisao",
    "devolvido",
    "aguardando_aprovacao",
    "livre",
)
OFFICE_DESKS: tuple[str, ...] = (
    "estudioso",
    "triagem",
    "pesquisador",
    "coder",
    "evolution",
    "revisor",
)
OFFICE_DESK_ROLES: dict[str, tuple[str, str]] = {
    "estudioso": ("Garimpo de oportunidades e radar", "holding-fast-free"),
    "triagem": ("Filtro scout e roteamento", "holding-triage-free"),
    "pesquisador": ("Pesquisa IterResearch com evidências", "holding-fast-free"),
    "coder": ("Implementação e pytest no sandbox", "holding-code-free"),
    "evolution": ("Evolução de skills com holdout", "holding-fast-free"),
    "revisor": ("Auditoria AST, regras e DoD", "holding-fast-free"),
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS swarm_tickets (
    id TEXT PRIMARY KEY,
    dedupe_key TEXT NOT NULL UNIQUE,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'locked', 'completed')),
    locked_at REAL,
    locked_by TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    completed_at REAL,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0)
);
CREATE INDEX IF NOT EXISTS idx_swarm_tickets_queue
    ON swarm_tickets(status, created_at, id);
CREATE INDEX IF NOT EXISTS idx_swarm_tickets_lock
    ON swarm_tickets(status, locked_at);

CREATE TABLE IF NOT EXISTS office_handoffs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    ticket_id TEXT NOT NULL,
    ticket_title TEXT NOT NULL DEFAULT '',
    from_agent TEXT NOT NULL,
    to_agent TEXT NOT NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('trabalhando', 'aguardando_revisao', 'devolvido', 'aguardando_aprovacao', 'livre')),
    summary TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    attempt INTEGER NOT NULL DEFAULT 0 CHECK (attempt >= 0),
    created_at REAL NOT NULL,
    created_at_iso TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_office_handoffs_ticket
    ON office_handoffs(ticket_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_office_handoffs_created
    ON office_handoffs(id DESC);

CREATE TABLE IF NOT EXISTS office_agent_states (
    agent_name TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('trabalhando', 'aguardando_revisao', 'devolvido', 'aguardando_aprovacao', 'livre')),
    ticket_id TEXT NOT NULL DEFAULT '',
    ticket_title TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL DEFAULT '',
    last_handoff_id INTEGER,
    last_handoff_summary TEXT NOT NULL DEFAULT '',
    model_alias TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL,
    updated_at_iso TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS office_relay_control (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_cycle_started_at REAL NOT NULL DEFAULT 0.0,
    last_cycle_finished_at REAL NOT NULL DEFAULT 0.0,
    next_allowed_at REAL NOT NULL DEFAULT 0.0,
    last_status TEXT NOT NULL DEFAULT 'idle',
    last_ticket_id TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    cycles_completed INTEGER NOT NULL DEFAULT 0,
    updated_at_iso TEXT NOT NULL DEFAULT ''
);
"""


@dataclass(frozen=True, slots=True)
class Ticket:
    """Snapshot imutável de um ticket armazenado na inbox."""

    id: str
    dedupe_key: str
    payload: Any
    status: str
    locked_at: float | None
    locked_by: str | None
    created_at: float
    updated_at: float
    completed_at: float | None
    attempts: int


@dataclass(frozen=True, slots=True)
class OfficeAgentState:
    """Estado atual da mesa de um especialista no Escritório Vivo."""

    agent_name: str
    status: str
    ticket_id: str
    ticket_title: str
    stage: str
    last_handoff_id: int | None
    last_handoff_summary: str
    model_alias: str
    updated_at: float
    updated_at_iso: str


@dataclass(frozen=True, slots=True)
class HandoffEvent:
    """Registro append-only de uma passagem de bastão entre especialistas."""

    id: int
    dedupe_key: str
    ticket_id: str
    ticket_title: str
    from_agent: str
    to_agent: str
    stage: str
    status: str
    summary: str
    payload: dict[str, Any]
    attempt: int
    created_at: float
    created_at_iso: str


@dataclass(frozen=True, slots=True)
class RelayControlState:
    """Estado persistido de cadência e cooldown da esteira de revezamento."""

    last_cycle_started_at: float
    last_cycle_finished_at: float
    next_allowed_at: float
    last_status: str
    last_ticket_id: str
    last_error: str
    cycles_completed: int
    updated_at_iso: str


def _iso_from_epoch(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _validate_office_status(status: str) -> str:
    if status not in OFFICE_STATUSES:
        raise ValueError(f"Status do escritório inválido: {status!r}.")
    return status


def _connect(db_path: Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA busy_timeout = 5000")
        mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        if str(mode).casefold() != "wal":
            raise RuntimeError("A inbox precisa operar em SQLite WAL.")
        connection.execute("PRAGMA synchronous = NORMAL")
        connection.executescript(_SCHEMA)
    except (sqlite3.Error, RuntimeError):
        connection.close()
        raise
    return connection


def _decode(row: sqlite3.Row | None) -> Ticket | None:
    if row is None:
        return None
    return Ticket(
        id=row["id"],
        dedupe_key=row["dedupe_key"],
        payload=json.loads(row["payload_json"]),
        status=row["status"],
        locked_at=row["locked_at"],
        locked_by=row["locked_by"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        completed_at=row["completed_at"],
        attempts=row["attempts"],
    )


def _begin(connection: sqlite3.Connection) -> None:
    for attempt in range(10):
        try:
            connection.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as error:
            msg = str(error).casefold()
            if ("locked" not in msg and "busy" not in msg) or attempt == 9:
                raise
            time.sleep(min(0.4, 0.05 * (attempt + 1)))


def _read_one(connection: sqlite3.Connection, ticket_id: str) -> Ticket | None:
    return _decode(connection.execute(
        "SELECT * FROM swarm_tickets WHERE id = ?", (ticket_id,)
    ).fetchone())


def enqueue_ticket(
    db_path: Path,
    payload: Any,
    *,
    ticket_id: str | None = None,
    dedupe_key: str | None = None,
    priority: int = 0,
) -> Ticket:
    """Insere ticket de forma idempotente e retorna o ticket existente/criado.

    ``priority`` está reservado para compatibilidade com produtores; a ordenação
    atual da fila preserva a ordem de chegada para não causar starvation.
    """
    if type(priority) is not int:
        raise ValueError("priority precisa ser inteiro.")
    payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    key = dedupe_key or hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
    identifier = ticket_id or uuid.uuid4().hex
    if not key.strip() or not identifier.strip():
        raise ValueError("ticket_id e dedupe_key não podem ser vazios.")
    now = time.time()
    with closing(_connect(Path(db_path))) as connection:
        _begin(connection)
        connection.execute(
            """INSERT INTO swarm_tickets
               (id, dedupe_key, payload_json, status, created_at, updated_at)
               VALUES (?, ?, ?, 'queued', ?, ?)
               ON CONFLICT(dedupe_key) DO NOTHING""",
            (identifier, key, payload_json, now, now),
        )
        row = connection.execute(
            "SELECT * FROM swarm_tickets WHERE dedupe_key = ?", (key,)
        ).fetchone()
        connection.commit()
    ticket = _decode(row)
    if ticket is None:
        raise RuntimeError("O ticket não foi persistido.")
    return ticket


def checkout_next(db_path: Path, agent_name: str, *, now: float | None = None) -> Ticket | None:
    """Reserva atomicamente o ticket mais antigo ainda na fila."""
    if not agent_name.strip():
        raise ValueError("agent_name não pode ser vazio.")
    timestamp = time.time() if now is None else now
    with closing(_connect(Path(db_path))) as connection:
        _begin(connection)
        row = connection.execute(
            "SELECT id FROM swarm_tickets WHERE status = 'queued' "
            "ORDER BY created_at, id LIMIT 1"
        ).fetchone()
        if row is None:
            connection.commit()
            return None
        ticket_id = row["id"]
        updated = connection.execute(
            """UPDATE swarm_tickets SET status = 'locked', locked_at = ?, locked_by = ?,
               updated_at = ?, attempts = attempts + 1
               WHERE id = ? AND locked_at IS NULL AND status = 'queued'""",
            (timestamp, agent_name, timestamp, ticket_id),
        )
        ticket = _read_one(connection, ticket_id)
        connection.commit()
    return ticket if updated.rowcount == 1 and ticket is not None else None


def checkout_ticket(
    db_path: Path, ticket_id: str, agent_name: str, *, now: float | None = None
) -> Ticket | None:
    """Reserva um ID específico se ainda estiver sem lock."""
    if not agent_name.strip():
        raise ValueError("agent_name não pode ser vazio.")
    timestamp = time.time() if now is None else now
    with closing(_connect(Path(db_path))) as connection:
        _begin(connection)
        updated = connection.execute(
            """UPDATE swarm_tickets SET status = 'locked', locked_at = ?, locked_by = ?,
               updated_at = ?, attempts = attempts + 1
               WHERE id = ? AND locked_at IS NULL AND status = 'queued'""",
            (timestamp, agent_name, timestamp, ticket_id),
        )
        ticket = _read_one(connection, ticket_id)
        connection.commit()
    return ticket if updated.rowcount == 1 and ticket is not None else None


def release_ticket(
    db_path: Path,
    ticket_id: str,
    agent_name: str,
    *,
    now: float | None = None,
) -> bool:
    """Devolve à fila um ticket travado pelo agente informado."""
    timestamp = time.time() if now is None else now
    with closing(_connect(Path(db_path))) as connection:
        _begin(connection)
        cursor = connection.execute(
            """UPDATE swarm_tickets SET status = 'queued', locked_at = NULL,
               locked_by = NULL, updated_at = ?
               WHERE id = ? AND status = 'locked' AND locked_by = ?""",
            (timestamp, ticket_id, agent_name),
        )
        connection.commit()
    return cursor.rowcount == 1


def complete_ticket(
    db_path: Path,
    ticket_id: str,
    agent_name: str,
    *,
    now: float | None = None,
) -> bool:
    """Conclui ticket apenas quando o lock pertence ao agente solicitante."""
    timestamp = time.time() if now is None else now
    with closing(_connect(Path(db_path))) as connection:
        _begin(connection)
        cursor = connection.execute(
            """UPDATE swarm_tickets SET status = 'completed', locked_at = NULL,
               locked_by = NULL, completed_at = ?, updated_at = ?
               WHERE id = ? AND status = 'locked' AND locked_by = ?""",
            (timestamp, timestamp, ticket_id, agent_name),
        )
        connection.commit()
    return cursor.rowcount == 1


def reclaim_stale_locks(db_path: Path, ttl_seconds: float = 300.0, *, now: float | None = None) -> int:
    """Libera tickets cuja reserva passou do TTL e retorna a quantidade."""
    if ttl_seconds < 0:
        raise ValueError("ttl_seconds não pode ser negativo.")
    timestamp = time.time() if now is None else now
    with closing(_connect(Path(db_path))) as connection:
        _begin(connection)
        count = _reclaim_stale_in_tx(connection, ttl_seconds, timestamp)
        connection.commit()
    return count


def get_ticket(db_path: Path, ticket_id: str) -> Ticket | None:
    """Consulta um ticket pelo identificador estável."""
    with closing(_connect(Path(db_path))) as connection:
        return _read_one(connection, ticket_id)


def list_tickets(
    db_path: Path,
    *,
    status: str | None = None,
    limit: int = 100,
) -> list[Ticket]:
    """Lista tickets em ordem de criação, opcionalmente filtrados por estado."""
    if type(limit) is not int or limit < 1:
        raise ValueError("limit precisa ser inteiro positivo.")
    if status not in {None, "queued", "locked", "completed"}:
        raise ValueError("status inválido.")
    query = "SELECT * FROM swarm_tickets"
    parameters: tuple[Any, ...] = ()
    if status is not None:
        query += " WHERE status = ?"
        parameters = (status,)
    query += " ORDER BY created_at, id LIMIT ?"
    parameters += (limit,)
    with closing(_connect(Path(db_path))) as connection:
        rows = connection.execute(query, parameters).fetchall()
    return [ticket for row in rows if (ticket := _decode(row)) is not None]


def _read_only_connect(db_path: Path) -> sqlite3.Connection | None:
    path = Path(db_path)
    if not path.is_file():
        return None
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout = 5000")
    return connection


def _existing_tables(connection: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }


def _decode_handoff(row: sqlite3.Row) -> HandoffEvent:
    try:
        payload = json.loads(row["payload_json"])
    except (TypeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {"value": payload}
    return HandoffEvent(
        id=int(row["id"]),
        dedupe_key=row["dedupe_key"],
        ticket_id=row["ticket_id"],
        ticket_title=row["ticket_title"],
        from_agent=row["from_agent"],
        to_agent=row["to_agent"],
        stage=row["stage"],
        status=row["status"],
        summary=row["summary"],
        payload=payload,
        attempt=int(row["attempt"]),
        created_at=float(row["created_at"]),
        created_at_iso=row["created_at_iso"],
    )


def _decode_desk(row: sqlite3.Row) -> OfficeAgentState:
    return OfficeAgentState(
        agent_name=row["agent_name"],
        status=row["status"],
        ticket_id=row["ticket_id"],
        ticket_title=row["ticket_title"],
        stage=row["stage"],
        last_handoff_id=row["last_handoff_id"],
        last_handoff_summary=row["last_handoff_summary"],
        model_alias=row["model_alias"],
        updated_at=float(row["updated_at"]),
        updated_at_iso=row["updated_at_iso"],
    )


def _reclaim_stale_in_tx(connection: sqlite3.Connection, ttl_seconds: float, timestamp: float) -> int:
    cutoff = timestamp - ttl_seconds
    stale_ids = [
        row["id"]
        for row in connection.execute(
            "SELECT id FROM swarm_tickets WHERE status = 'locked' AND locked_at IS NOT NULL AND locked_at <= ?",
            (cutoff,),
        ).fetchall()
    ]
    if not stale_ids:
        return 0
    cursor = connection.execute(
        """UPDATE swarm_tickets SET status = 'queued', locked_at = NULL,
           locked_by = NULL, updated_at = ?
           WHERE status = 'locked' AND locked_at IS NOT NULL AND locked_at <= ?""",
        (timestamp, cutoff),
    )
    iso = _iso_from_epoch(timestamp)
    placeholders = ", ".join("?" for _ in stale_ids)
    connection.execute(
        f"""UPDATE office_agent_states
            SET status = 'livre', stage = 'reclaimed', updated_at = ?, updated_at_iso = ?
            WHERE ticket_id IN ({placeholders}) AND status != 'aguardando_aprovacao'""",
        (timestamp, iso, *stale_ids),
    )
    return cursor.rowcount


def _upsert_desk_in_tx(
    connection: sqlite3.Connection,
    agent_name: str,
    status: str,
    *,
    ticket_id: str,
    ticket_title: str,
    stage: str,
    last_handoff_id: int | None,
    summary: str,
    model_alias: str,
    timestamp: float,
) -> OfficeAgentState:
    _validate_office_status(status)
    iso = _iso_from_epoch(timestamp)
    default_alias = OFFICE_DESK_ROLES.get(agent_name, ("", ""))[1]
    effective_alias = model_alias or default_alias
    connection.execute(
        """INSERT INTO office_agent_states
           (agent_name, status, ticket_id, ticket_title, stage, last_handoff_id,
            last_handoff_summary, model_alias, updated_at, updated_at_iso)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(agent_name) DO UPDATE SET
               status = excluded.status,
               ticket_id = CASE WHEN excluded.ticket_id != '' THEN excluded.ticket_id
                                WHEN excluded.status = 'livre' THEN office_agent_states.ticket_id
                                ELSE office_agent_states.ticket_id END,
               ticket_title = CASE WHEN excluded.ticket_title != '' THEN excluded.ticket_title
                                   ELSE office_agent_states.ticket_title END,
               stage = CASE WHEN excluded.stage != '' THEN excluded.stage
                            ELSE office_agent_states.stage END,
               last_handoff_id = COALESCE(excluded.last_handoff_id, office_agent_states.last_handoff_id),
               last_handoff_summary = CASE WHEN excluded.last_handoff_summary != ''
                                           THEN excluded.last_handoff_summary
                                           ELSE office_agent_states.last_handoff_summary END,
               model_alias = CASE WHEN excluded.model_alias != '' THEN excluded.model_alias
                                  ELSE office_agent_states.model_alias END,
               updated_at = excluded.updated_at,
               updated_at_iso = excluded.updated_at_iso""",
        (
            agent_name,
            status,
            ticket_id,
            ticket_title[:240],
            stage[:80],
            last_handoff_id,
            summary[:400],
            effective_alias[:120],
            timestamp,
            iso,
        ),
    )
    row = connection.execute(
        "SELECT * FROM office_agent_states WHERE agent_name = ?",
        (agent_name,),
    ).fetchone()
    assert row is not None
    return _decode_desk(row)


def has_ticket_dedupe_key(db_path: Path, dedupe_key: str) -> bool:
    """Consulta sem escrita se uma oportunidade/chave já existe na fila."""
    conn = _read_only_connect(db_path)
    if conn is None:
        return False
    with closing(conn):
        if "swarm_tickets" not in _existing_tables(conn):
            return False
        return (
            conn.execute(
                "SELECT 1 FROM swarm_tickets WHERE dedupe_key = ? LIMIT 1",
                (dedupe_key,),
            ).fetchone()
            is not None
        )


def get_active_ticket(db_path: Path) -> Ticket | None:
    """Retorna o único ticket atualmente ativo (`status='locked'`), se houver."""
    conn = _read_only_connect(db_path)
    if conn is None:
        return None
    with closing(conn):
        if "swarm_tickets" not in _existing_tables(conn):
            return None
        row = conn.execute(
            "SELECT * FROM swarm_tickets WHERE status = 'locked' ORDER BY locked_at ASC, id ASC LIMIT 1"
        ).fetchone()
        return _decode(row)


def list_active_tickets(db_path: Path) -> list[Ticket]:
    """Lista todos os tickets atualmente em execução (`status='locked'`)."""
    conn = _read_only_connect(db_path)
    if conn is None:
        return []
    with closing(conn):
        if "swarm_tickets" not in _existing_tables(conn):
            return []
        rows = conn.execute(
            "SELECT * FROM swarm_tickets WHERE status = 'locked' ORDER BY locked_at ASC, id ASC"
        ).fetchall()
        return [t for row in rows if (t := _decode(row)) is not None]


def checkout_single_active(
    db_path: Path,
    agent_name: str,
    *,
    ttl_seconds: float = 900.0,
    max_parallel: int = 1,
    now: float | None = None,
) -> Ticket | None:
    """Reserva o próximo ticket da fila respeitando o teto max_parallel de tickets ativos."""
    if not agent_name.strip():
        raise ValueError("agent_name não pode ser vazio.")
    if ttl_seconds < 0:
        raise ValueError("ttl_seconds não pode ser negativo.")
    limit = max(1, int(max_parallel))
    timestamp = time.time() if now is None else now
    with closing(_connect(Path(db_path))) as connection:
        _begin(connection)
        _reclaim_stale_in_tx(connection, ttl_seconds, timestamp)
        active_count = int(
            connection.execute("SELECT COUNT(*) FROM swarm_tickets WHERE status = 'locked'").fetchone()[0]
        )
        if active_count >= limit:
            connection.commit()
            return None
        row = connection.execute(
            "SELECT id FROM swarm_tickets WHERE status = 'queued' ORDER BY created_at, id LIMIT 1"
        ).fetchone()
        if row is None:
            connection.commit()
            return None
        ticket_id = row["id"]
        updated = connection.execute(
            """UPDATE swarm_tickets SET status = 'locked', locked_at = ?, locked_by = ?,
               updated_at = ?, attempts = attempts + 1
               WHERE id = ? AND locked_at IS NULL AND status = 'queued'""",
            (timestamp, agent_name, timestamp, ticket_id),
        )
        ticket = _read_one(connection, ticket_id)
        connection.commit()
    return ticket if updated.rowcount == 1 and ticket is not None else None


def enqueue_and_checkout_active(
    db_path: Path,
    payload: Any,
    agent_name: str,
    *,
    ticket_id: str | None = None,
    dedupe_key: str | None = None,
    ttl_seconds: float = 900.0,
    max_parallel: int = 1,
    now: float | None = None,
) -> tuple[Ticket | None, bool]:
    """Insere e reserva 1 ticket atomicamente respeitando o teto max_parallel."""
    if not agent_name.strip():
        raise ValueError("agent_name não pode ser vazio.")
    if ttl_seconds < 0:
        raise ValueError("ttl_seconds não pode ser negativo.")
    limit = max(1, int(max_parallel))
    payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    key = dedupe_key or hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
    identifier = ticket_id or uuid.uuid4().hex
    if not key.strip() or not identifier.strip():
        raise ValueError("ticket_id e dedupe_key não podem ser vazios.")
    timestamp = time.time() if now is None else now
    with closing(_connect(Path(db_path))) as connection:
        _begin(connection)
        _reclaim_stale_in_tx(connection, ttl_seconds, timestamp)
        locked_rows = connection.execute(
            "SELECT * FROM swarm_tickets WHERE status = 'locked' ORDER BY locked_at ASC, id ASC"
        ).fetchall()
        if len(locked_rows) >= limit:
            connection.commit()
            return _decode(locked_rows[0]), False
        connection.execute(
            """INSERT INTO swarm_tickets
               (id, dedupe_key, payload_json, status, created_at, updated_at)
               VALUES (?, ?, ?, 'queued', ?, ?)
               ON CONFLICT(dedupe_key) DO NOTHING""",
            (identifier, key, payload_json, timestamp, timestamp),
        )
        row = connection.execute(
            "SELECT * FROM swarm_tickets WHERE dedupe_key = ?",
            (key,),
        ).fetchone()
        if row is None:
            connection.commit()
            raise RuntimeError("O ticket não foi persistido.")
        if row["status"] != "queued":
            connection.commit()
            return _decode(row), False
        updated = connection.execute(
            """UPDATE swarm_tickets SET status = 'locked', locked_at = ?, locked_by = ?,
               updated_at = ?, attempts = attempts + 1
               WHERE id = ? AND locked_at IS NULL AND status = 'queued'""",
            (timestamp, agent_name, timestamp, row["id"]),
        )
        ticket = _read_one(connection, row["id"])
        connection.commit()
    return ticket, updated.rowcount == 1


def set_agent_desk_state(
    db_path: Path,
    agent_name: str,
    status: str,
    *,
    ticket_id: str = "",
    ticket_title: str = "",
    stage: str = "",
    summary: str = "",
    model_alias: str = "",
    now: float | None = None,
) -> OfficeAgentState:
    """Atualiza explicitamente o status da mesa de um especialista no SQLite WAL."""
    _validate_office_status(status)
    timestamp = time.time() if now is None else now
    with closing(_connect(Path(db_path))) as connection:
        _begin(connection)
        state = _upsert_desk_in_tx(
            connection,
            agent_name,
            status,
            ticket_id=ticket_id,
            ticket_title=ticket_title,
            stage=stage,
            last_handoff_id=None,
            summary=summary,
            model_alias=model_alias,
            timestamp=timestamp,
        )
        connection.commit()
    return state


def handoff_ticket(
    db_path: Path,
    ticket_id: str,
    from_agent: str,
    to_agent: str,
    *,
    stage: str,
    status: str,
    summary: str,
    expected_locked_by: str | None = None,
    ticket_title: str = "",
    payload_update: Mapping[str, Any] | None = None,
    dedupe_key: str | None = None,
    attempt: int = 0,
    model_alias: str = "",
    from_status: str = "livre",
    now: float | None = None,
) -> HandoffEvent:
    """Transfere o bastão do ticket ativo, gravando histórico e mesas no SQLite WAL."""
    _validate_office_status(status)
    _validate_office_status(from_status)
    if type(attempt) is not int or attempt < 0:
        raise ValueError("attempt deve ser inteiro não negativo.")
    timestamp = time.time() if now is None else now
    iso = _iso_from_epoch(timestamp)
    key = dedupe_key or f"{ticket_id}:{stage}:{from_agent}:{to_agent}:{status}:{attempt}:{uuid.uuid4().hex[:8]}"
    with closing(_connect(Path(db_path))) as connection:
        _begin(connection)
        row = connection.execute(
            "SELECT * FROM swarm_tickets WHERE id = ?",
            (ticket_id,),
        ).fetchone()
        if row is None or row["status"] != "locked":
            raise RuntimeError(f"Ticket {ticket_id!r} não está ativo para passagem de bastão.")
        if expected_locked_by is not None and row["locked_by"] != expected_locked_by:
            raise RuntimeError(
                f"Ticket {ticket_id!r} pertence a {row['locked_by']!r}, não a {expected_locked_by!r}."
            )
        payload = json.loads(row["payload_json"])
        if not isinstance(payload, dict):
            payload = {"value": payload}
        if payload_update:
            payload.update(dict(payload_update))
        effective_title = ticket_title or str(payload.get("title") or ticket_id)
        payload["current_stage"] = stage
        payload["current_agent"] = to_agent
        payload["current_status"] = status
        payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        new_owner = to_agent if to_agent in OFFICE_DESKS else row["locked_by"]
        connection.execute(
            """UPDATE swarm_tickets
               SET locked_by = ?, payload_json = ?, updated_at = ?
               WHERE id = ? AND status = 'locked'""",
            (new_owner, payload_json, timestamp, ticket_id),
        )
        connection.execute(
            """INSERT INTO office_handoffs
               (dedupe_key, ticket_id, ticket_title, from_agent, to_agent, stage, status,
                summary, payload_json, attempt, created_at, created_at_iso)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(dedupe_key) DO NOTHING""",
            (
                key,
                ticket_id,
                effective_title[:240],
                from_agent,
                to_agent,
                stage[:80],
                status,
                summary[:400],
                payload_json,
                attempt,
                timestamp,
                iso,
            ),
        )
        handoff_row = connection.execute(
            "SELECT * FROM office_handoffs WHERE dedupe_key = ?",
            (key,),
        ).fetchone()
        assert handoff_row is not None
        event = _decode_handoff(handoff_row)
        if from_agent in OFFICE_DESKS and from_agent != to_agent:
            _upsert_desk_in_tx(
                connection,
                from_agent,
                from_status,
                ticket_id=ticket_id,
                ticket_title=effective_title,
                stage=stage,
                last_handoff_id=event.id,
                summary=summary,
                model_alias="",
                timestamp=timestamp,
            )
        if to_agent in OFFICE_DESKS:
            _upsert_desk_in_tx(
                connection,
                to_agent,
                status,
                ticket_id=ticket_id,
                ticket_title=effective_title,
                stage=stage,
                last_handoff_id=event.id,
                summary=summary,
                model_alias=model_alias,
                timestamp=timestamp,
            )
        connection.commit()
    return event


def finish_relay_ticket(
    db_path: Path,
    ticket_id: str,
    owner_agent: str,
    *,
    final_agent: str,
    final_status: str,
    stage: str,
    summary: str,
    ticket_title: str = "",
    payload_update: Mapping[str, Any] | None = None,
    dedupe_key: str | None = None,
    attempt: int = 0,
    now: float | None = None,
) -> HandoffEvent:
    """Conclui o lock do ticket ativo, grava o desfecho e libera as mesas."""
    _validate_office_status(final_status)
    timestamp = time.time() if now is None else now
    iso = _iso_from_epoch(timestamp)
    key = dedupe_key or f"{ticket_id}:{stage}:{owner_agent}:{final_agent}:{final_status}:{attempt}"
    with closing(_connect(Path(db_path))) as connection:
        _begin(connection)
        row = connection.execute(
            "SELECT * FROM swarm_tickets WHERE id = ?",
            (ticket_id,),
        ).fetchone()
        if row is None or row["status"] != "locked":
            raise RuntimeError(f"Ticket {ticket_id!r} não está ativo para finalização.")
        payload = json.loads(row["payload_json"])
        if not isinstance(payload, dict):
            payload = {"value": payload}
        if payload_update:
            payload.update(dict(payload_update))
        effective_title = ticket_title or str(payload.get("title") or ticket_id)
        payload["current_stage"] = stage
        payload["current_agent"] = final_agent
        payload["current_status"] = final_status
        payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        connection.execute(
            """UPDATE swarm_tickets
               SET status = 'completed', locked_at = NULL, locked_by = NULL,
                   completed_at = ?, updated_at = ?, payload_json = ?
               WHERE id = ? AND status = 'locked'""",
            (timestamp, timestamp, payload_json, ticket_id),
        )
        connection.execute(
            """INSERT INTO office_handoffs
               (dedupe_key, ticket_id, ticket_title, from_agent, to_agent, stage, status,
                summary, payload_json, attempt, created_at, created_at_iso)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(dedupe_key) DO NOTHING""",
            (
                key,
                ticket_id,
                effective_title[:240],
                owner_agent,
                final_agent,
                stage[:80],
                final_status,
                summary[:400],
                payload_json,
                attempt,
                timestamp,
                iso,
            ),
        )
        handoff_row = connection.execute(
            "SELECT * FROM office_handoffs WHERE dedupe_key = ?",
            (key,),
        ).fetchone()
        assert handoff_row is not None
        event = _decode_handoff(handoff_row)
        for desk_name in OFFICE_DESKS:
            desk_status = (
                "aguardando_aprovacao"
                if final_status == "aguardando_aprovacao" and desk_name == owner_agent
                else "livre"
            )
            existing = connection.execute(
                "SELECT ticket_id, status FROM office_agent_states WHERE agent_name = ?",
                (desk_name,),
            ).fetchone()
            if existing is not None:
                cur_tid = str(existing["ticket_id"] or "")
                if cur_tid and cur_tid != ticket_id and desk_name != owner_agent:
                    continue
            if existing is not None or desk_name == owner_agent:
                _upsert_desk_in_tx(
                    connection,
                    desk_name,
                    desk_status,
                    ticket_id=ticket_id if desk_status == "aguardando_aprovacao" else "",
                    ticket_title=effective_title if desk_status == "aguardando_aprovacao" else "",
                    stage=stage if desk_status == "aguardando_aprovacao" else "",
                    last_handoff_id=event.id if desk_name == owner_agent else None,
                    summary=summary if desk_name == owner_agent else "",
                    model_alias="",
                    timestamp=timestamp,
                )
        connection.commit()
    return event


def mark_approval_resolved_in_office(
    db_path: Path,
    session_id: str,
    decision: str,
    summary: str,
    *,
    now: float | None = None,
) -> None:
    """Atualiza o escritório quando uma aprovação pendente recebe decisão humana."""
    path = Path(db_path)
    if not path.is_file():
        return
    timestamp = time.time() if now is None else now
    iso = _iso_from_epoch(timestamp)
    ticket_id = session_id.removeprefix("relay-")
    dedupe_key = f"approval-resolved:{session_id}:{decision}"
    with closing(_connect(path)) as connection:
        _begin(connection)
        connection.execute(
            """INSERT INTO office_handoffs
               (dedupe_key, ticket_id, ticket_title, from_agent, to_agent, stage, status,
                summary, payload_json, attempt, created_at, created_at_iso)
               VALUES (?, ?, ?, 'painel', 'concluido', 'aprovacao_decidida', 'livre', ?, ?, 0, ?, ?)
               ON CONFLICT(dedupe_key) DO NOTHING""",
            (
                dedupe_key,
                ticket_id,
                ticket_id,
                summary[:400],
                json.dumps({"session_id": session_id, "decision": decision}, ensure_ascii=False),
                timestamp,
                iso,
            ),
        )
        handoff_row = connection.execute(
            "SELECT id FROM office_handoffs WHERE dedupe_key = ?",
            (dedupe_key,),
        ).fetchone()
        handoff_id = int(handoff_row["id"]) if handoff_row is not None else None
        connection.execute(
            """UPDATE office_agent_states
               SET status = 'livre', stage = 'aprovacao_decidida',
                   last_handoff_id = COALESCE(?, last_handoff_id),
                   last_handoff_summary = ?, updated_at = ?, updated_at_iso = ?
               WHERE status = 'aguardando_aprovacao'
                 AND (ticket_id = ? OR ? = '')""",
            (handoff_id, summary[:400], timestamp, iso, ticket_id, ticket_id),
        )
        connection.commit()


def get_office_desks(db_path: Path) -> list[OfficeAgentState]:
    """Retorna o estado atual de cada mesa no Escritório sem criar banco inexistente."""
    by_name: dict[str, OfficeAgentState] = {}
    conn = _read_only_connect(db_path)
    if conn is not None:
        with closing(conn):
            if "office_agent_states" in _existing_tables(conn):
                for row in conn.execute("SELECT * FROM office_agent_states").fetchall():
                    state = _decode_desk(row)
                    by_name[state.agent_name] = state
    result: list[OfficeAgentState] = []
    for name in OFFICE_DESKS:
        default_alias = OFFICE_DESK_ROLES[name][1]
        result.append(
            by_name.get(
                name,
                OfficeAgentState(
                    agent_name=name,
                    status="livre",
                    ticket_id="",
                    ticket_title="",
                    stage="",
                    last_handoff_id=None,
                    last_handoff_summary="",
                    model_alias=default_alias,
                    updated_at=0.0,
                    updated_at_iso="",
                ),
            )
        )
    for name, state in by_name.items():
        if name not in OFFICE_DESKS:
            result.append(state)
    return result


def list_recent_handoffs(
    db_path: Path,
    *,
    limit: int = 30,
    ticket_id: str | None = None,
) -> list[HandoffEvent]:
    """Lista as passagens de bastão mais recentes em ordem reversa."""
    if type(limit) is not int or limit < 1:
        raise ValueError("limit precisa ser inteiro positivo.")
    conn = _read_only_connect(db_path)
    if conn is None:
        return []
    with closing(conn):
        if "office_handoffs" not in _existing_tables(conn):
            return []
        query = "SELECT * FROM office_handoffs"
        params: list[Any] = []
        if ticket_id is not None:
            query += " WHERE ticket_id = ?"
            params.append(ticket_id)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        rows = conn.execute(query, params).fetchall()
    return [_decode_handoff(row) for row in rows]


def get_relay_control(db_path: Path) -> RelayControlState:
    """Lê o estado persistido de cadência e cooldown entre ciclos."""
    default = RelayControlState(0.0, 0.0, 0.0, "idle", "", "", 0, "")
    conn = _read_only_connect(db_path)
    if conn is None:
        return default
    with closing(conn):
        if "office_relay_control" not in _existing_tables(conn):
            return default
        row = conn.execute("SELECT * FROM office_relay_control WHERE id = 1").fetchone()
        if row is None:
            return default
        return RelayControlState(
            last_cycle_started_at=float(row["last_cycle_started_at"]),
            last_cycle_finished_at=float(row["last_cycle_finished_at"]),
            next_allowed_at=float(row["next_allowed_at"]),
            last_status=row["last_status"],
            last_ticket_id=row["last_ticket_id"],
            last_error=row["last_error"],
            cycles_completed=int(row["cycles_completed"]),
            updated_at_iso=row["updated_at_iso"],
        )


def update_relay_control(
    db_path: Path,
    *,
    last_cycle_started_at: float | None = None,
    last_cycle_finished_at: float | None = None,
    next_allowed_at: float | None = None,
    last_status: str | None = None,
    last_ticket_id: str | None = None,
    last_error: str | None = None,
    increment_cycles: bool = False,
    now: float | None = None,
) -> RelayControlState:
    """Atualiza de forma atômica o controle de cooldown da esteira."""
    timestamp = time.time() if now is None else now
    iso = _iso_from_epoch(timestamp)
    with closing(_connect(Path(db_path))) as connection:
        _begin(connection)
        connection.execute(
            "INSERT OR IGNORE INTO office_relay_control (id, updated_at_iso) VALUES (1, ?)",
            (iso,),
        )
        row = connection.execute("SELECT * FROM office_relay_control WHERE id = 1").fetchone()
        assert row is not None
        started = float(row["last_cycle_started_at"]) if last_cycle_started_at is None else last_cycle_started_at
        finished = float(row["last_cycle_finished_at"]) if last_cycle_finished_at is None else last_cycle_finished_at
        next_at = float(row["next_allowed_at"]) if next_allowed_at is None else next_allowed_at
        status_val = row["last_status"] if last_status is None else last_status
        ticket_val = row["last_ticket_id"] if last_ticket_id is None else last_ticket_id
        error_val = row["last_error"] if last_error is None else last_error[:400]
        cycles = int(row["cycles_completed"]) + (1 if increment_cycles else 0)
        connection.execute(
            """UPDATE office_relay_control
               SET last_cycle_started_at = ?, last_cycle_finished_at = ?, next_allowed_at = ?,
                   last_status = ?, last_ticket_id = ?, last_error = ?,
                   cycles_completed = ?, updated_at_iso = ?
               WHERE id = 1""",
            (started, finished, next_at, status_val, ticket_val, error_val, cycles, iso),
        )
        connection.commit()
    return get_relay_control(db_path)
