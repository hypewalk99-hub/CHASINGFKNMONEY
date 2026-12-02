"""Persistência concorrente de tickets para workers locais do swarm."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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
    connection.execute("BEGIN IMMEDIATE")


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
    cutoff = timestamp - ttl_seconds
    with closing(_connect(Path(db_path))) as connection:
        _begin(connection)
        cursor = connection.execute(
            """UPDATE swarm_tickets SET status = 'queued', locked_at = NULL,
               locked_by = NULL, updated_at = ?
               WHERE status = 'locked' AND locked_at IS NOT NULL AND locked_at <= ?""",
            (timestamp, cutoff),
        )
        count = cursor.rowcount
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
