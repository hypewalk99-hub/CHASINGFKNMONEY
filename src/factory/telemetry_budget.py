"""Telemetria leve (0-LLM) de atividade dos especialistas e controle de cota."""

from __future__ import annotations

import sqlite3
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


def _classify_tier(model_alias: str) -> str:
    lowered = model_alias.casefold()
    if "ollama" in lowered:
        return "ollama"
    if "paid" in lowered or "pro" in lowered:
        return "paid"
    return "free"


def record_agent_activity(
    db_path: Path,
    agent_name: str,
    status: str,
    *,
    model_alias: str = "",
    task_summary: str = "",
    calls_delta: int = 0,
) -> None:
    """Atualiza o estado e contadores de cota de um especialista em SQLite WAL."""
    db_path = Path(db_path)
    if not db_path.parent.exists():
        return
    tier = _classify_tier(model_alias)
    free_inc = calls_delta if tier == "free" else 0
    ollama_inc = calls_delta if tier == "ollama" else 0
    paid_inc = calls_delta if tier == "paid" else 0
    now = datetime.now(timezone.utc).isoformat()
    summary = task_summary[:240]
    with sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(_SCHEMA)
        conn.execute(
            """INSERT INTO agent_activity
               (agent_name, status, model_alias, task_summary, free_calls, ollama_calls, paid_calls, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(agent_name) DO UPDATE SET
                   status=excluded.status,
                   model_alias=CASE WHEN excluded.model_alias != '' THEN excluded.model_alias ELSE agent_activity.model_alias END,
                   task_summary=CASE WHEN excluded.task_summary != '' THEN excluded.task_summary ELSE agent_activity.task_summary END,
                   free_calls=agent_activity.free_calls + excluded.free_calls,
                   ollama_calls=agent_activity.ollama_calls + excluded.ollama_calls,
                   paid_calls=agent_activity.paid_calls + excluded.paid_calls,
                   updated_at=excluded.updated_at""",
            (agent_name, status, model_alias, summary, free_inc, ollama_inc, paid_inc, now),
        )
        conn.commit()


def get_office_activity(db_path: Path) -> list[dict[str, Any]]:
    """Retorna o estado atual de todos os especialistas do escritório."""
    db_path = Path(db_path)
    by_name: dict[str, dict[str, Any]] = {}
    if db_path.exists():
        with sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(_SCHEMA)
            conn.row_factory = sqlite3.Row
            for row in conn.execute("SELECT * FROM agent_activity").fetchall():
                by_name[row["agent_name"]] = dict(row)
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
                },
            )
        )
    for name, item in by_name.items():
        if name not in SPECIALISTS:
            result.append(item)
    return result
