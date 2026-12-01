"""Telemetria leve (0-LLM) de atividade dos especialistas e controle de cota."""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
from collections.abc import Mapping
from contextlib import asynccontextmanager, closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import SQLITE_TIMEOUT

SPECIALISTS: tuple[str, ...] = (
    "triagem",
    "pesquisador",
    "estudioso",
    "coder",
    "revisor",
    "agent-factory",
    "scheduler",
)

DEFAULT_MAX_CALLS_PER_MISSION = 20
logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_activity (
    agent_name TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK(status IN ('idle', 'working', 'waiting_approval', 'rate_limited', 'error')),
    model_alias TEXT NOT NULL DEFAULT '',
    task_summary TEXT NOT NULL DEFAULT '',
    free_calls INTEGER NOT NULL DEFAULT 0,
    ollama_calls INTEGER NOT NULL DEFAULT 0,
    paid_calls INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
"""


class BudgetExceededError(RuntimeError):
    """Freio de orçamento atingido antes de consumir cota adicional."""


def check_budget(calls_used: int, max_calls: int = DEFAULT_MAX_CALLS_PER_MISSION) -> None:
    if calls_used >= max_calls:
        raise BudgetExceededError(
            f"Limite de chamadas atingido ({calls_used}/{max_calls}); aprovação humana necessária."
        )


def _classify_tier(model_alias: str) -> str | None:
    parts = re.split(r"[^a-z0-9]+", model_alias.casefold())
    if "ollama" in parts:
        return "ollama"
    if "free" in parts:
        return "free"
    if "paid" in parts or "pro" in parts:
        return "paid"
    return None


def record_agent_activity(
    db_path: Path,
    agent_name: str,
    status: str,
    *,
    model_alias: str = "",
    task_summary: str = "",
    calls_delta: int = 0,
    requested_alias: str = "",
    cycle_event: str = "",
) -> None:
    """Atualiza o estado e contadores de cota de um especialista em SQLite WAL."""
    db_path = Path(db_path)
    if not db_path.parent.exists():
        return
    tier = _classify_tier(model_alias) or _classify_tier(requested_alias) or "free"
    free_inc = calls_delta if tier == "free" else 0
    ollama_inc = calls_delta if tier == "ollama" else 0
    paid_inc = calls_delta if tier == "paid" else 0
    now = datetime.now(timezone.utc).isoformat()
    summary = task_summary[:240]
    started_at = now if cycle_event == "start" else ""
    finished_at = now if cycle_event == "finish" else ""
    with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(_SCHEMA)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(agent_activity)")}
        for column in ("started_at", "finished_at"):
            if column not in columns:
                conn.execute(f"ALTER TABLE agent_activity ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        conn.execute(
            """INSERT INTO agent_activity
               (agent_name, status, model_alias, task_summary, free_calls, ollama_calls,
                paid_calls, updated_at, started_at, finished_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(agent_name) DO UPDATE SET
                   status=CASE WHEN ? = 'call' THEN agent_activity.status ELSE excluded.status END,
                   model_alias=CASE WHEN excluded.model_alias != '' OR excluded.started_at != ''
                       THEN excluded.model_alias ELSE agent_activity.model_alias END,
                   task_summary=CASE WHEN excluded.task_summary != '' THEN excluded.task_summary ELSE agent_activity.task_summary END,
                   free_calls=agent_activity.free_calls + excluded.free_calls,
                   ollama_calls=agent_activity.ollama_calls + excluded.ollama_calls,
                   paid_calls=agent_activity.paid_calls + excluded.paid_calls,
                   updated_at=excluded.updated_at,
                   started_at=COALESCE(NULLIF(excluded.started_at, ''), agent_activity.started_at),
                   finished_at=CASE WHEN excluded.started_at != '' THEN ''
                       ELSE COALESCE(NULLIF(excluded.finished_at, ''), agent_activity.finished_at) END""",
            (agent_name, status, model_alias[:160], summary, free_inc, ollama_inc,
             paid_inc, now, started_at, finished_at, cycle_event),
        )


@dataclass
class _Cycle:
    db_path: Path
    agent_name: str
    summary: str
    failed: bool = False

    def record(self, status: str, **fields) -> None:
        try:
            record_agent_activity(self.db_path, self.agent_name, status, **fields)
        except sqlite3.Error as exc:
            logger.warning("Falha na telemetria de %s (%s).", self.agent_name, type(exc).__name__)


_active_cycle: ContextVar[_Cycle | None] = ContextVar("agent_activity_cycle", default=None)


@asynccontextmanager
async def track_agent_cycle(db_path: Path, agent_name: str, summary: str):
    cycle = _Cycle(db_path, agent_name, summary)
    await asyncio.to_thread(cycle.record, "working", task_summary=summary, cycle_event="start")
    token = _active_cycle.set(cycle)
    completed = False
    try:
        yield cycle
        completed = True
    finally:
        _active_cycle.reset(token)
        status = "idle" if completed and not cycle.failed else "error"
        await asyncio.to_thread(cycle.record, status, task_summary=cycle.summary, cycle_event="finish")


@dataclass
class _ModelCall:
    model: str

    def observe(self, model: object, headers: Mapping[str, str] | None = None) -> None:
        requested = self.model
        if isinstance(model, str) and model:
            self.model = model
        if not headers:
            return
        group = headers.get("x-litellm-model-group", "")
        base = headers.get("x-litellm-model-api-base", "")
        if re.match(r"https?://(?:127\.0\.0\.1|localhost|\[::1\]):11434(?:/|$)", base, re.I):
            if _classify_tier(self.model) != "ollama":
                self.model = f"ollama/{self.model}"
        elif _classify_tier(group) and (self.model == requested or not _classify_tier(self.model)):
            self.model = group


@contextmanager
def track_model_call(requested_alias: str):
    """Conta uma tentativa ao proxy e usa a rota retornada quando identificável."""
    cycle = _active_cycle.get()
    call = _ModelCall(requested_alias)
    try:
        yield call
    finally:
        if cycle is not None:
            model = call.model if isinstance(call.model, str) else requested_alias
            cycle.record("working", model_alias=model, requested_alias=requested_alias,
                         calls_delta=1, cycle_event="call")


def get_office_activity(db_path: Path) -> list[dict[str, Any]]:
    """Retorna o estado atual de todos os especialistas do escritório."""
    db_path = Path(db_path)
    by_name: dict[str, dict[str, Any]] = {}
    if db_path.exists():
        with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn:
            has_activity = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_activity'"
            ).fetchone()
            if has_activity:
                conn.row_factory = sqlite3.Row
                for row in conn.execute("SELECT * FROM agent_activity"):
                    by_name[row["agent_name"]] = {"started_at": "", "finished_at": "", **dict(row)}
    result: list[dict[str, Any]] = []
    for name in SPECIALISTS:
        result.append(
            by_name.get(
                name,
                {
                    "agent_name": name,
                    "status": "idle",
                    "model_alias": "",
                    "task_summary": "",
                    "free_calls": 0,
                    "ollama_calls": 0,
                    "paid_calls": 0,
                    "updated_at": "",
                    "started_at": "",
                    "finished_at": "",
                },
            )
        )
    for name, item in by_name.items():
        if name not in SPECIALISTS:
            result.append(item)
    return result
