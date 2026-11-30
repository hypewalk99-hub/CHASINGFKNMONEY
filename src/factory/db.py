"""Estado auxiliar do workflow e deduplicação no SQLite local."""

from dataclasses import astuple, dataclass
from pathlib import Path

import aiosqlite
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

SQLITE_TIMEOUT = 30.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_runs (
    user_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    invocation_id TEXT NOT NULL,
    call_id TEXT NOT NULL,
    call_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('paused', 'completed')),
    PRIMARY KEY (user_id, session_id)
);

CREATE TABLE IF NOT EXISTS sent_notifications (
    dedupe_key TEXT UNIQUE NOT NULL
);
"""

_SELECT_TASK_RUNS = """
SELECT user_id, session_id, invocation_id, call_id, call_name, status
FROM task_runs
"""
_SELECT_TASK_RUN = _SELECT_TASK_RUNS + " WHERE user_id = ? AND session_id = ?"


@dataclass(frozen=True, slots=True)
class TaskRun:
    user_id: str
    session_id: str
    invocation_id: str
    call_id: str
    call_name: str
    status: str


def configure_session_engine(engine: AsyncEngine) -> None:
    @event.listens_for(engine.sync_engine, "connect")
    def configure_sqlite_connection(connection, _record):
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
        finally:
            cursor.close()


async def initialize_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
        async with db.execute("PRAGMA journal_mode=WAL") as cursor:
            if await cursor.fetchone() != ("wal",):
                raise RuntimeError("O SQLite precisa operar em modo WAL.")
        await db.executescript(_SCHEMA)
        await db.commit()


async def get_task_run(db_path: Path, user_id: str, session_id: str) -> TaskRun | None:
    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
        async with db.execute(_SELECT_TASK_RUN, (user_id, session_id)) as cursor:
            row = await cursor.fetchone()
    return TaskRun(*row) if row is not None else None


async def get_pending_task_runs(db_path: Path) -> list[TaskRun]:
    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
        async with db.execute(_SELECT_TASK_RUNS + " WHERE status = 'paused'") as cursor:
            return [TaskRun(*row) for row in await cursor.fetchall()]


async def save_task_run(db_path: Path, task_run: TaskRun) -> TaskRun:
    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
        await db.execute(
            """
            INSERT INTO task_runs (
                user_id, session_id, invocation_id, call_id, call_name, status
            )
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (user_id, session_id) DO UPDATE SET status = excluded.status
            WHERE task_runs.invocation_id = excluded.invocation_id
                AND task_runs.call_id = excluded.call_id
                AND task_runs.call_name = excluded.call_name
                AND task_runs.status = 'paused'
            """,
            astuple(task_run),
        )
        async with db.execute(
            _SELECT_TASK_RUN, (task_run.user_id, task_run.session_id)
        ) as cursor:
            saved_run = TaskRun(*(await cursor.fetchone()))
        await db.commit()
    return saved_run
