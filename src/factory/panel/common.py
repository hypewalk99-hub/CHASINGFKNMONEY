"""Constantes, schemas, helpers SQLite WAL e serialização do painel."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Mapping
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field
from starlette.responses import JSONResponse

from ..db import SQLITE_TIMEOUT
from ..llm import CODE_MODEL, FAST_MODEL, TRIAGE_MODEL
from ..secrets_scanner import mask_secrets

_PROTECTED_PATHS = (".env", ".env.*", ".git/", "src/factory/guardrails.py", "AGENTS.md", "*.db*")
_MUTATIONS = {"PUT", "POST", "PATCH", "DELETE"}
_AGENT_NAMES = {
    "triagem": "triage",
    "triagem_agent": "triage",
    "triage_agent": "triage",
    "pesquisador": "research",
    "pesquisador_agent": "research",
    "research_agent": "research",
    "revisor": "reviewer",
    "revisor_agent": "reviewer",
    "reviewer_agent": "reviewer",
    "estudioso": "estudioso",
    "estudioso_agent": "estudioso",
    "coder_free_agent": "coder",
    "coder_agent": "coder",
    "evolution": "evolution",
    "agent_factory": "agent-factory",
    "approval_workflow": "factory",
}
_CORE_AGENTS = {
    "triage": ("Triagem e roteamento inicial", TRIAGE_MODEL, "holding-triage"),
    "research": ("Pesquisa e verificação de evidências", FAST_MODEL, "holding-research"),
    "estudioso": ("Estudo contínuo e memória", FAST_MODEL, "holding-estudioso"),
    "coder": ("Implementação controlada e testes", CODE_MODEL, "holding-coder"),
    "evolution": ("Evolução de skills com holdout", FAST_MODEL, "evolution"),
    "reviewer": ("Revisão e portões de qualidade", FAST_MODEL, "holding-reviewer"),
    "agent-factory": ("Propostas de novos especialistas", "", "agent-factory"),
    "scheduler": ("Recuperação de sessões e agendamento", "", None),
}


class ApiError(Exception):
    """Erro de domínio HTTP com o código estável do contrato."""

    def __init__(self, status_code: int, code: str, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail


class _JSON(JSONResponse):
    media_type = "application/json; charset=utf-8"


class ChatRequest(BaseModel):
    sessionId: str | None = Field(default=None, min_length=1, max_length=200)
    agentName: str = Field(min_length=1, max_length=120)
    message: str = Field(min_length=1, max_length=100_000)


class ApprovalDecision(BaseModel):
    decision: Literal["approve", "reject"]
    comment: str | None = Field(default=None, max_length=10_000)
    quarantineHours: float | None = Field(default=None, gt=0, le=720)


class BatchRejectRequest(BaseModel):
    comment: str | None = Field(default=None, max_length=2_000)


class TaskCreate(BaseModel):
    title: str = Field(min_length=1, max_length=500)
    description: str = Field(default="", max_length=20_000)
    priority: Literal["low", "medium", "high"] = "medium"
    assignedAgent: str | None = Field(default=None, max_length=120)


class TaskPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=500)
    description: str | None = Field(default=None, max_length=20_000)
    status: Literal["todo", "in_progress", "blocked", "done"] | None = None
    priority: Literal["low", "medium", "high"] | None = None
    assignedAgent: str | None = Field(default=None, max_length=120)


class OfficeCycleRequest(BaseModel):
    force: bool = True


class HeartbeatPatch(BaseModel):
    enabled: bool


def _open_wal(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=30000")
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    return connection


def _ensure_runtime_tables(db_path: Path) -> None:
    with closing(_open_wal(db_path)) as conn, conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS panel_approvals (
                id TEXT PRIMARY KEY,
                dedupe_key TEXT NOT NULL UNIQUE,
                user_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                invocation_id TEXT NOT NULL,
                call_id TEXT NOT NULL,
                agent_name TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                summary TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected')),
                created_at TEXT NOT NULL,
                decided_at TEXT,
                comment TEXT,
                result TEXT
            );
            CREATE INDEX IF NOT EXISTS panel_approvals_status_created
                ON panel_approvals(status, created_at DESC);
            CREATE TABLE IF NOT EXISTS panel_tasks (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('todo','in_progress','blocked','done')),
                priority TEXT NOT NULL CHECK(priority IN ('low','medium','high')),
                assigned_agent TEXT,
                locked_by TEXT,
                locked_at TEXT,
                result_summary TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS panel_heartbeats (
                name TEXT PRIMARY KEY,
                triggered_at TEXT NOT NULL,
                status TEXT NOT NULL,
                last_status TEXT NOT NULL,
                enabled INTEGER,
                updated_at TEXT
            );
        """)
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(panel_tasks)").fetchall()}
        if "result_summary" not in cols:
            conn.execute("ALTER TABLE panel_tasks ADD COLUMN result_summary TEXT")
        hb_cols = {row["name"] for row in conn.execute("PRAGMA table_info(panel_heartbeats)").fetchall()}
        if "enabled" not in hb_cols:
            conn.execute("ALTER TABLE panel_heartbeats ADD COLUMN enabled INTEGER")
        if "updated_at" not in hb_cols:
            conn.execute("ALTER TABLE panel_heartbeats ADD COLUMN updated_at TEXT")


def _approval_id(user_id: str, session_id: str, invocation_id: str, call_id: str) -> str:
    scope = json.dumps(
        [user_id, session_id, invocation_id, call_id],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(scope.encode("utf-8")).hexdigest()[:32]


def _approval_call(session, task_run) -> tuple[str, dict]:
    for event in session.events:
        if event.invocation_id != task_run.invocation_id:
            continue
        for call in event.get_function_calls():
            if call.id == task_run.call_id and call.name == task_run.call_name:
                args = dict(call.args or {})
                return mask_secrets(str(args.get("message") or "A aprovação aguarda decisão.")), args
    return "A aprovação aguarda decisão.", {}


async def _save_approval(db_path: Path, session, task_run, agent_name: str) -> dict:
    summary, payload = _approval_call(session, task_run)
    approval_id = _approval_id(
        task_run.user_id, task_run.session_id, task_run.invocation_id, task_run.call_id
    )
    dedupe_key = json.dumps(
        [task_run.user_id, task_run.session_id, task_run.invocation_id, task_run.call_id],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    created = (
        _iso_time(getattr(session, "last_update_time", None))
        or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    )
    with closing(_open_wal(db_path)) as conn, conn:
        conn.execute(
            """INSERT OR IGNORE INTO panel_approvals
            (id,dedupe_key,user_id,session_id,invocation_id,call_id,agent_name,tool_name,
             summary,payload_json,status,created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,'pending',?)""",
            (
                approval_id,
                dedupe_key,
                task_run.user_id,
                task_run.session_id,
                task_run.invocation_id,
                task_run.call_id,
                mask_secrets(agent_name),
                task_run.call_name,
                summary,
                json.dumps(payload, ensure_ascii=False),
                created,
            ),
        )
        row = conn.execute(
            "SELECT * FROM panel_approvals WHERE dedupe_key=?", (dedupe_key,)
        ).fetchone()
    return _public_approval(row)


def _public_approval(row: sqlite3.Row) -> dict:
    try:
        payload = json.loads(row["payload_json"])
    except (TypeError, ValueError):
        payload = {}
    return {
        "id": row["id"],
        "sessionId": mask_secrets(row["session_id"]),
        "agentName": mask_secrets(row["agent_name"]),
        "toolName": mask_secrets(row["tool_name"]),
        "summary": mask_secrets(row["summary"]),
        "payload": _mask_json(payload) if isinstance(payload, dict) else {},
        "status": row["status"],
        "createdAt": row["created_at"],
        "decidedAt": row["decided_at"],
    }


def _mask_json(value):
    if isinstance(value, str):
        return mask_secrets(value)
    if isinstance(value, list):
        return [_mask_json(item) for item in value]
    if isinstance(value, dict):
        return {key: _mask_json(item) for key, item in value.items()}
    return value


def _task_json(row: sqlite3.Row) -> dict:
    payload = {
        "id": row["id"],
        "title": mask_secrets(row["title"]),
        "description": mask_secrets(row["description"]),
        "status": row["status"],
        "priority": row["priority"],
        "assignedAgent": mask_secrets(row["assigned_agent"]) if row["assigned_agent"] else None,
        "lockedBy": row["locked_by"],
        "lockedAt": row["locked_at"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }
    if "result_summary" in row.keys() and row["result_summary"] is not None:
        payload["resultSummary"] = mask_secrets(str(row["result_summary"]))
    return payload


def _sse(data: Mapping) -> bytes:
    return ("data: " + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n\n").encode("utf-8")


def _error(status: int, code: str, detail: str, *, headers=None) -> _JSON:
    return _JSON({"detail": mask_secrets(detail), "code": code}, status_code=status, headers=headers)


def _agent_name(author: str) -> str:
    return _AGENT_NAMES.get(author.casefold(), author)


@contextmanager
def _read_db(db_path: Path):
    with closing(
        sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=SQLITE_TIMEOUT)
    ) as conn:
        conn.row_factory = sqlite3.Row
        yield conn


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _iso_time(value: str | float | None) -> str | None:
    if value is None:
        return None
    instant = (
        datetime.fromisoformat(value)
        if isinstance(value, str)
        else datetime.fromtimestamp(value, tz=timezone.utc)
    )
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    return instant.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
