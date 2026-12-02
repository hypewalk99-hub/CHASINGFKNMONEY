"""API REST e hospedagem local do painel da fábrica."""

from __future__ import annotations

import asyncio
import errno
import hmac
import inspect
import json
import logging
import ntpath
import os
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, closing, contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

import httpx
import yaml
from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from filelock import Timeout
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import FileResponse, JSONResponse, StreamingResponse

from .benchmark_eval import parse_skill_document
from .ceo_panel import list_pending
from .db import SQLITE_TIMEOUT
from .heartbeat_schema import HeartbeatsConfig, load_heartbeats_config
from .llm import CODE_MODEL, DEFAULT_LITELLM_BASE_URL, FAST_MODEL, MEDIA_MODEL, TRIAGE_MODEL
from .runner import (
    TaskAlreadyDecidedError, TaskNotFoundError, _read_workflow_progress,
    _task_lock, run_task,
)
from .scheduler import _load_dotenv_if_present, run_factory_loop, run_relay_once
from .secrets_scanner import mask_secrets
from .self_build import promote_approved_capability, reject_pending_approvals
from .telemetry_budget import alias_cooldown_active, get_office_activity, open_model_usage
from .ticket_inbox import (
    OFFICE_DESK_ROLES,
    get_active_ticket,
    get_office_desks,
    get_relay_control,
    list_recent_handoffs,
    mark_approval_resolved_in_office,
)
from .workflow import APP_NAME, WITH_AGENTS_STATE_KEY, WITH_ESTUDIOSO_STATE_KEY, build_app, open_session_service
from google.adk.runners import Runner
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.genai import types
from .db import initialize_db, save_task_run
from .telemetry_budget import model_usage_scope

logger = logging.getLogger(__name__)
_PROTECTED_PATHS = (".env", ".env.*", ".git/", "src/factory/guardrails.py", "AGENTS.md", "*.db*")
_MUTATIONS = {"PUT", "POST", "PATCH", "DELETE"}
_AGENT_NAMES = {
    "triagem": "triage", "triagem_agent": "triage", "triage_agent": "triage",
    "pesquisador": "research", "pesquisador_agent": "research", "research_agent": "research",
    "revisor": "reviewer", "revisor_agent": "reviewer", "reviewer_agent": "reviewer",
    "estudioso": "estudioso", "estudioso_agent": "estudioso",
    "coder_free_agent": "coder", "coder_agent": "coder",
    "evolution": "evolution",
    "agent_factory": "agent-factory", "approval_workflow": "factory",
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
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS panel_heartbeats (
                name TEXT PRIMARY KEY,
                triggered_at TEXT NOT NULL,
                status TEXT NOT NULL,
                last_status TEXT NOT NULL
            );
        """)


def _approval_id(user_id: str, session_id: str, invocation_id: str, call_id: str) -> str:
    scope = json.dumps([user_id, session_id, invocation_id, call_id], ensure_ascii=False,
                       separators=(",", ":"))
    return __import__("hashlib").sha256(scope.encode("utf-8")).hexdigest()[:32]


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
    approval_id = _approval_id(task_run.user_id, task_run.session_id,
                               task_run.invocation_id, task_run.call_id)
    dedupe_key = json.dumps([task_run.user_id, task_run.session_id,
                             task_run.invocation_id, task_run.call_id],
                            ensure_ascii=False, separators=(",", ":"))
    created = _iso_time(getattr(session, "last_update_time", None)) \
        or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    with closing(_open_wal(db_path)) as conn, conn:
        conn.execute("""INSERT OR IGNORE INTO panel_approvals
            (id,dedupe_key,user_id,session_id,invocation_id,call_id,agent_name,tool_name,
             summary,payload_json,status,created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,'pending',?)""",
            (approval_id, dedupe_key, task_run.user_id, task_run.session_id,
             task_run.invocation_id, task_run.call_id, mask_secrets(agent_name),
             task_run.call_name, summary, json.dumps(payload, ensure_ascii=False), created))
        row = conn.execute("SELECT * FROM panel_approvals WHERE dedupe_key=?", (dedupe_key,)).fetchone()
    return _public_approval(row)


def _public_approval(row: sqlite3.Row) -> dict:
    try:
        payload = json.loads(row["payload_json"])
    except (TypeError, ValueError):
        payload = {}
    return {"id": row["id"], "sessionId": mask_secrets(row["session_id"]),
            "agentName": mask_secrets(row["agent_name"]), "toolName": mask_secrets(row["tool_name"]),
            "summary": mask_secrets(row["summary"]),
            "payload": _mask_json(payload) if isinstance(payload, dict) else {}, "status": row["status"],
            "createdAt": row["created_at"], "decidedAt": row["decided_at"]}


def _mask_json(value):
    if isinstance(value, str):
        return mask_secrets(value)
    if isinstance(value, list):
        return [_mask_json(item) for item in value]
    if isinstance(value, dict):
        return {key: _mask_json(item) for key, item in value.items()}
    return value


def _task_json(row: sqlite3.Row) -> dict:
    return {"id": row["id"], "title": mask_secrets(row["title"]),
            "description": mask_secrets(row["description"]), "status": row["status"],
            "priority": row["priority"], "assignedAgent": mask_secrets(row["assigned_agent"])
            if row["assigned_agent"] else None, "lockedBy": row["locked_by"],
            "lockedAt": row["locked_at"], "createdAt": row["created_at"],
            "updatedAt": row["updated_at"]}


def _sse(data: Mapping) -> bytes:
    return ("data: " + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n\n").encode("utf-8")


async def _default_chat_events(db_path: Path, workspace: Path, session_id: str,
                              agent_name: str, message: str) -> AsyncIterator[dict]:
    """Executa o workflow real do ADK e traduz seus eventos para o protocolo SSE local."""
    from .db import TaskRun

    await initialize_db(db_path)
    _ensure_runtime_tables(db_path)
    async with open_session_service(db_path) as sessions:
        key = {"app_name": APP_NAME, "user_id": "local", "session_id": session_id}
        session = await sessions.get_session(**key)
        if session is None:
            session = await sessions.create_session(
                **key, state={WITH_AGENTS_STATE_KEY: False, WITH_ESTUDIOSO_STATE_KEY: False})
        paused_tool = None
        async with Runner(app=build_app(db_path, workspace=workspace),
                          session_service=sessions) as runner:
            with model_usage_scope(db_path, session_id):
                async for event in runner.run_async(
                    user_id="local", session_id=session_id,
                    new_message=types.Content(role="user", parts=[types.Part.from_text(text=message)]),
                    run_config=RunConfig(streaming_mode=StreamingMode.SSE),
                ):
                    for call in event.get_function_calls():
                        if not call.name:
                            continue
                        args = dict(call.args or {})
                        yield {"type": "tool_call", "id": call.id or "", "name": call.name,
                               "args": args}
                        if call.name == "adk_request_input":
                            paused_tool = (call.id, call.name, args, event.invocation_id)
                    for response in event.get_function_responses():
                        if response.name:
                            output = json.dumps(response.response or {}, ensure_ascii=False)
                            yield {"type": "tool_result", "id": response.id or "",
                                   "name": response.name, "output": mask_secrets(output)}
                    content = event.content
                    if content is not None:
                        for part in content.parts or []:
                            if part.text:
                                yield {"type": "message", "content": mask_secrets(part.text)}
        session = await sessions.get_session(**key)
    progress = _read_workflow_progress(session) if session is not None else None
    if progress is not None:
        await save_task_run(db_path, progress)
    if progress is not None and progress.status == "paused":
        approval = await _save_approval(db_path, session, progress, agent_name)
        yield {"type": "needs_approval", "approvalId": approval["id"],
               "sessionId": session_id, "agentName": agent_name,
               "toolName": approval["toolName"], "summary": approval["summary"],
               "payload": approval["payload"]}
        yield {"type": "done", "sessionId": session_id, "status": "paused"}
    else:
        yield {"type": "done", "sessionId": session_id, "status": "completed"}


def _heartbeat_defaults() -> list[dict]:
    return [{"name": "scheduler-recovery", "trigger": "interval", "schedule": "every 5 minutes",
             "agentName": "scheduler", "enabled": True, "maxTurns": 1, "timeoutSeconds": 60}]


def _read_heartbeats(root: Path, db_path: Path) -> list[dict]:
    path = root / "config" / "heartbeats.yaml"
    if path.is_file():
        config = load_heartbeats_config(path)
    else:
        config = HeartbeatsConfig.model_validate({"heartbeats": _heartbeat_defaults()})
    result = []
    last = {}
    if db_path.is_file():
        with _read_db(db_path) as conn:
            if "panel_heartbeats" in _tables(conn):
                last = {row["name"]: row for row in conn.execute("SELECT * FROM panel_heartbeats")}
    for item in config.heartbeats:
        previous = last.get(item.name)
        result.append({
            "name": mask_secrets(item.name),
            "trigger": item.trigger,
            "schedule": item.schedule,
            "agentName": mask_secrets(item.agentName),
            "enabled": item.enabled,
            "maxTurns": item.maxTurns,
            "timeoutSeconds": item.timeoutSeconds,
            "lastRunAt": previous["triggered_at"] if previous else None,
            "lastStatus": previous["last_status"] if previous else None,
        })
    return result


def _error(status: int, code: str, detail: str, *, headers=None) -> _JSON:
    return _JSON({"detail": mask_secrets(detail), "code": code}, status_code=status, headers=headers)


def _agent_name(author: str) -> str:
    return _AGENT_NAMES.get(author.casefold(), author)


@contextmanager
def _read_db(db_path: Path):
    with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True,
                                 timeout=SQLITE_TIMEOUT)) as conn:
        conn.row_factory = sqlite3.Row
        yield conn


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _iso_time(value: str | float | None) -> str | None:
    if value is None:
        return None
    instant = (datetime.fromisoformat(value) if isinstance(value, str)
               else datetime.fromtimestamp(value, tz=timezone.utc))
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    return instant.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _session_rows(db_path: Path, *, active_only: bool = False, agent: str | None = None) -> list[sqlite3.Row]:
    if not db_path.is_file():
        return []
    with _read_db(db_path) as conn:
        tables = _tables(conn)
        if "sessions" not in tables:
            return []
        if "events" in tables:
            fields = {row[1] for row in conn.execute("PRAGMA table_info(events)")}
            author = ("CASE WHEN json_valid(e.event_data) THEN json_extract(e.event_data, '$.author') END"
                      if "event_data" in fields else "e.author")
            event_scope = "e.app_name=s.app_name AND e.user_id=s.user_id AND e.session_id=s.id"
            latest_author = f"(SELECT {author} FROM events e WHERE {event_scope} AND {author} != 'user' ORDER BY e.timestamp DESC, e.id DESC LIMIT 1)"
        else:
            latest_author = "NULL"
        if "task_runs" in tables:
            join = "LEFT JOIN task_runs t ON s.app_name=? AND t.user_id=s.user_id AND t.session_id=s.id"
            status = "t.status"
            params = [APP_NAME]
        else:
            join, status, params = "", "NULL", []
        conditions = []
        if active_only:
            conditions.append(f"COALESCE({status}, '') != 'completed'")
        if agent is not None:
            conn.create_function("panel_agent_name", 1, _agent_name, deterministic=True)
            author_match = (f" OR EXISTS (SELECT 1 FROM events e WHERE {event_scope} "
                            f"AND panel_agent_name(COALESCE({author}, '')) = ?)" if "events" in tables else "")
            conditions.append(f"(panel_agent_name(s.app_name) = ?{author_match})")
            params.extend([agent] * (2 if "events" in tables else 1))
        where = "WHERE " + " AND ".join(conditions) if conditions else ""
        limit = "" if active_only else "LIMIT 10"
        return conn.execute(f"""
            SELECT s.id, s.user_id, s.app_name, s.create_time, s.update_time,
                   {status} AS task_status, {latest_author} AS author
            FROM sessions s {join} {where}
            ORDER BY s.update_time DESC, s.id {limit}
        """, params).fetchall()


def _running_session(db_path: Path, row: sqlite3.Row) -> bool:
    if row["app_name"] != APP_NAME or not (db_path.parent / ".factory-locks").is_dir():
        return False
    lock = _task_lock(db_path, row["user_id"], row["id"])
    if not Path(lock.lock_file).is_file():
        return False
    try:
        with lock:
            return False
    except Timeout:
        return True


def _public_session(row: sqlite3.Row, status: str) -> dict:
    return {"sessionId": mask_secrets(row["id"]), "userId": mask_secrets(row["user_id"]),
            "status": status, "updatedAt": _iso_time(row["update_time"])}


async def _pending_sessions(db_path: Path, rows: list[sqlite3.Row]) -> set[tuple[str, str]]:
    paused_rows = [row for row in rows if row["task_status"] == "paused"]
    pending: set[tuple[str, str]] = set()
    known: set[tuple[str, str]] = set()
    has_approvals_table = False
    if db_path.is_file():
        with _read_db(db_path) as conn:
            if "panel_approvals" in _tables(conn):
                has_approvals_table = True
                for row in conn.execute("SELECT user_id,session_id,status FROM panel_approvals"):
                    key = (row["user_id"], row["session_id"])
                    known.add(key)
                    if row["status"] == "pending":
                        pending.add(key)
    if paused_rows and (
        not has_approvals_table
        or any((row["user_id"], row["id"]) not in known for row in paused_rows)
    ):
        pending.update((item["user_id"], item["session_id"]) for item in await list_pending(db_path))
    return pending


def _pending_approval_count(db_path: Path, fallback: int = 0) -> int:
    if not db_path.is_file():
        return fallback
    with _read_db(db_path) as conn:
        if "panel_approvals" not in _tables(conn):
            return fallback
        return conn.execute("SELECT count(*) FROM panel_approvals WHERE status='pending'").fetchone()[0]


def _session_status(db_path: Path, row: sqlite3.Row, pending: set[tuple[str, str]]) -> str:
    if row["task_status"] == "completed":
        return "completed"
    if _running_session(db_path, row):
        return "running"
    if (row["user_id"], row["id"]) in pending and row["app_name"] == APP_NAME:
        return "paused"
    return "idle"


def _active_runs(db_path: Path, rows: list[sqlite3.Row], pending: set[tuple[str, str]]) -> list[dict]:
    active = []
    for row in rows:
        status = _session_status(db_path, row, pending)
        if status in {"running", "paused"}:
            active.append({
                "sessionId": mask_secrets(row["id"]),
                "agentName": mask_secrets(_agent_name(row["author"] or row["app_name"])),
                "status": status, "waitingForInput": status == "paused",
                "startedAt": _iso_time(row["create_time"]), "updatedAt": _iso_time(row["update_time"]),
            })
    return active


def _agent_catalog(db_path: Path, skills: list[dict]) -> dict[str, dict]:
    names = {skill["name"] for skill in skills}
    activity = {_agent_name(row["agent_name"]): row for row in get_office_activity(db_path)}
    agents = {}
    for name, (role, model, skill) in _CORE_AGENTS.items():
        row = activity.get(name, {})
        status = row.get("status", "idle")
        agents[name] = {"name": name, "role": role, "modelAlias": model or mask_secrets(row.get("model_alias", "")),
                        "status": "running" if status == "working" else status,
                        "skills": [skill] if skill in names else []}
    if db_path.is_file():
        with _read_db(db_path) as conn:
            if "agent_proposals" in _tables(conn):
                for row in conn.execute("SELECT name, model_alias, description FROM agent_proposals WHERE status='approved' ORDER BY id DESC"):
                    name = _agent_name(row["name"])
                    status = activity.get(name, {}).get("status", "idle")
                    agents.setdefault(name, {"name": mask_secrets(name), "role": mask_secrets(row["description"]),
                                             "modelAlias": row["model_alias"], "status": "running" if status == "working" else status,
                                             "skills": [name] if name in names else []})
    return agents


def _fallback_aliases(root: Path, alias: str) -> list[str]:
    configured = os.getenv("LITELLM_CONFIG_PATH")
    config = Path(configured) if configured else root / "config" / "litellm_combos.example.yaml"
    if not config.is_absolute():
        config = root / config
    if not config.is_file():
        return []
    data = yaml.safe_load(config.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(router := data.get("router_settings"), dict):
        return []
    groups = router.get("fallbacks")
    if isinstance(groups, list):
        for group in groups:
            if isinstance(group, dict) and isinstance(fallbacks := group.get(alias), list):
                return [mask_secrets(item) for item in fallbacks if isinstance(item, str)]
    return []


def _service_base(raw: str, *, strip: tuple[str, ...] = ()) -> str:
    parts = urlsplit(raw)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise ValueError("Endpoint de saúde inválido.")
    path = parts.path.rstrip("/")
    for suffix in strip:
        if path.endswith(suffix):
            path = path.removesuffix(suffix)
            break
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


async def _probe_service(client: httpx.AsyncClient, configured: str | None, endpoint: str,
                         *, models: bool = False, strip: tuple[str, ...] = ()) -> dict:
    result = {"status": "disabled" if configured is None else "offline", "url": None, "latencyMs": None}
    if models:
        result["models"] = []
    if configured is None:
        return result
    try:
        base = _service_base(configured, strip=strip)
        result["url"] = mask_secrets(base)
        start = time.monotonic()
        async with asyncio.timeout(0.8), client.stream("GET", base + endpoint) as response:
            result["latencyMs"] = round((time.monotonic() - start) * 1000)
            result["status"] = "ok" if response.is_success else "degraded"
            if models and response.is_success:
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > 1024 * 1024:
                        raise ValueError("Resposta de saúde excede o limite.")
                payload = json.loads(body)
                if not isinstance(payload, dict) or not isinstance(entries := payload.get("models"), list):
                    raise ValueError("Ollama não retornou uma lista de modelos.")
                result["models"] = [mask_secrets(entry["name"]) for entry in entries
                                    if isinstance(entry, dict) and isinstance(entry.get("name"), str)]
    except (TimeoutError, httpx.HTTPError, OSError):
        result.update(status="offline", latencyMs=None)
    except (UnicodeError, ValueError, httpx.InvalidURL):
        result["status"] = "degraded" if result["url"] else "offline"
    return result


async def _service_health(transport: httpx.AsyncBaseTransport | None) -> dict:
    async with httpx.AsyncClient(transport=transport, timeout=0.7, trust_env=False) as client:
        probes = await asyncio.gather(
            _probe_service(client, os.getenv("LITELLM_BASE_URL") or DEFAULT_LITELLM_BASE_URL,
                           "/health/liveliness", strip=("/v1",)),
            _probe_service(client, "http://127.0.0.1:11434", "/api/tags", models=True),
            _probe_service(client, os.getenv("PHOENIX_COLLECTOR_ENDPOINT") or None,
                           "/healthz", strip=("/v1/traces", "/v1")),
        )
    return dict(zip(("litellm", "ollama", "phoenix"), probes, strict=True))


def _origin_matches(value: str, origins: set[str], *, referer: bool = False) -> bool:
    if not referer:
        return value in origins
    try:
        parsed = urlsplit(value)
        return f"{parsed.scheme}://{parsed.netloc}" in origins
    except ValueError:
        return False


def _office_snapshot(db_path: Path, *, handoff_limit: int = 30) -> dict:
    """Agrega o estado ao vivo das mesas, passagens de bastão e cadência sem criar banco."""
    now = time.time()
    desks_raw = get_office_desks(db_path)
    handoffs_raw = list_recent_handoffs(db_path, limit=handoff_limit)
    active_ticket = get_active_ticket(db_path)
    relay = get_relay_control(db_path)

    desks = []
    for desk in desks_raw:
        role_desc, default_model = OFFICE_DESK_ROLES.get(
            desk.agent_name, ("Agente do escritório", desk.model_alias),
        )
        desks.append({
            "agentName": mask_secrets(desk.agent_name),
            "role": mask_secrets(role_desc),
            "status": desk.status,
            "ticketId": mask_secrets(desk.ticket_id) or None,
            "ticketTitle": mask_secrets(desk.ticket_title) or None,
            "stage": mask_secrets(desk.stage) or None,
            "lastHandoffId": desk.last_handoff_id,
            "lastHandoffSummary": mask_secrets(desk.last_handoff_summary),
            "modelAlias": mask_secrets(desk.model_alias or default_model),
            "updatedAt": desk.updated_at_iso or None,
        })

    handoffs = [
        {
            "id": item.id,
            "ticketId": mask_secrets(item.ticket_id),
            "ticketTitle": mask_secrets(item.ticket_title),
            "fromAgent": mask_secrets(item.from_agent),
            "toAgent": mask_secrets(item.to_agent),
            "stage": mask_secrets(item.stage),
            "status": item.status,
            "summary": mask_secrets(item.summary),
            "attempt": item.attempt,
            "createdAt": item.created_at_iso,
        }
        for item in handoffs_raw
    ]

    ticket_json = None
    if active_ticket is not None:
        payload = active_ticket.payload if isinstance(active_ticket.payload, dict) else {}
        ticket_json = {
            "id": mask_secrets(active_ticket.id),
            "title": mask_secrets(str(payload.get("title") or active_ticket.id)),
            "stage": mask_secrets(str(payload.get("current_stage") or payload.get("stage") or "")),
            "currentAgent": mask_secrets(str(payload.get("current_agent") or active_ticket.locked_by or "")),
            "track": mask_secrets(str(payload.get("track") or "")),
            "reviewReturns": int(payload.get("review_returns") or 0),
            "status": active_ticket.status,
            "updatedAt": _iso_time(active_ticket.updated_at),
        }

    cooldown_remaining = max(0, int(round(relay.next_allowed_at - now))) if relay.next_allowed_at > now else 0
    return {
        "desks": desks,
        "handoffs": handoffs,
        "activeTicket": ticket_json,
        "relay": {
            "lastStatus": relay.last_status,
            "lastTicketId": mask_secrets(relay.last_ticket_id) or None,
            "lastError": mask_secrets(relay.last_error) or None,
            "cyclesCompleted": relay.cycles_completed,
            "nextAllowedAt": _iso_time(relay.next_allowed_at) if relay.next_allowed_at > 0 else None,
            "cooldownRemainingSeconds": cooldown_remaining,
            "updatedAt": relay.updated_at_iso or None,
        },
    }


def _office_digest(payload: Mapping) -> str:
    relay = dict(payload.get("relay") or {})
    relay.pop("cooldownRemainingSeconds", None)
    stable = {
        "active": payload.get("active", []),
        "desks": payload.get("desks", []),
        "handoffs": payload.get("handoffs", []),
        "activeTicket": payload.get("activeTicket"),
        "relay": relay,
    }
    return json.dumps(stable, ensure_ascii=False, sort_keys=True)


def create_app(
    workspace_root: Path | str | None = None,
    *,
    db_path: Path | str | None = None,
    token: str | None = None,
    allow_test_host: bool = False,
    allow_vite_dev: bool = False,
    port: int = 8080,
    health_transport: httpx.AsyncBaseTransport | None = None,
    chat_runner: Callable | None = None,
    enable_background_relay: bool | None = None,
) -> FastAPI:
    """Cria o painel com workspace, banco e sondas injetáveis em testes."""
    root = Path(workspace_root or os.getenv("FACTORY_WORKSPACE_ROOT") or Path.cwd()).resolve()
    running_under_pytest = "PYTEST_CURRENT_TEST" in os.environ or "pytest" in sys.modules
    if not running_under_pytest and not allow_test_host:
        _load_dotenv_if_present(root)
    database = Path(db_path or os.getenv("FACTORY_DB_PATH") or "factory.db")
    database = (root / database).resolve()
    session_token = token if token is not None else os.getenv("FACTORY_PANEL_TOKEN") or secrets.token_urlsafe(32)
    if not session_token:
        raise ValueError("O token do painel não pode ser vazio.")
    if enable_background_relay is not None:
        should_run_relay = enable_background_relay
    else:
        should_run_relay = (
            os.getenv("FACTORY_AUTO_RELAY", "1") == "1"
            and not running_under_pytest
            and not allow_test_host
        )
    started = time.monotonic()
    manual_cycle_task: asyncio.Task[dict[str, object]] | None = None

    @asynccontextmanager
    async def lifespan(_fastapi_app: FastAPI) -> AsyncIterator[None]:
        stop_event = asyncio.Event()
        relay_task: asyncio.Task[None] | None = None
        if should_run_relay:
            _load_dotenv_if_present(root)
            relay_task = asyncio.create_task(
                run_factory_loop(
                    database,
                    office_root=root,
                    sandbox_root=root / "sandbox",
                    stop_event=stop_event,
                ),
                name="factory-living-office",
            )
        try:
            yield
        finally:
            stop_event.set()
            pending_tasks = [t for t in (relay_task, manual_cycle_task) if t is not None and not t.done()]
            for pending_task in pending_tasks:
                pending_task.cancel()
            if pending_tasks:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*pending_tasks, return_exceptions=True),
                        timeout=2.0,
                    )
                except TimeoutError:
                    pass

    app = FastAPI(
        title="Factory Panel API",
        default_response_class=_JSON,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    if port == 80:
        hosts |= {"127.0.0.1", "localhost"}
    if allow_test_host:
        hosts |= {"testserver", f"testserver:{port}"}
    origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
    if port == 80:
        origins |= {"http://127.0.0.1", "http://localhost"}
    vite_origins = {"http://127.0.0.1:5173", "http://localhost:5173"} if (
        allow_vite_dev or os.getenv("FACTORY_PANEL_VITE_DEV") == "1"
    ) else set()
    if vite_origins:
        origins.update(vite_origins)
        app.add_middleware(CORSMiddleware, allow_origins=sorted(vite_origins),
                           allow_methods=["GET", "PUT", "POST", "PATCH", "DELETE"],
                           allow_headers=["X-Factory-Token", "Content-Type"])

    @app.middleware("http")
    async def local_boundary(request: Request, call_next):
        received_hosts = request.headers.getlist("host")
        if len(received_hosts) != 1 or received_hosts[0].casefold() not in hosts:
            return _error(403, "INVALID_HOST", "Invalid Host")
        if (request.method == "OPTIONS" and request.url.path.startswith("/api/")
                and (preflight := request.headers.get("access-control-request-method"))):
            values = request.headers.getlist("origin")
            if len(values) != 1 or values[0] not in origins:
                return _error(403, "INVALID_ORIGIN", "Invalid Origin")
            allowed_headers = {"content-type", "x-factory-token"}
            requested_headers = {value.strip().casefold() for value in
                                 request.headers.get("access-control-request-headers", "").split(",")} - {""}
            if preflight not in _MUTATIONS | {"GET"} or not requested_headers <= allowed_headers:
                return _error(400, "BAD_REQUEST", "Invalid CORS preflight")
            return _JSON({}, headers={"Access-Control-Allow-Origin": values[0], "Vary": "Origin",
                                     "Access-Control-Allow-Methods": "GET, PUT, POST, PATCH, DELETE",
                                     "Access-Control-Allow-Headers": "Content-Type, X-Factory-Token"})
        if request.method in _MUTATIONS:
            received = request.headers.getlist("origin")
            referer = not received
            if referer:
                received = request.headers.getlist("referer")
            if received and (len(received) != 1 or not _origin_matches(received[0], origins, referer=referer)):
                return _error(403, "INVALID_ORIGIN", "Invalid Origin")
            if (request.url.path.startswith("/api/workspace/")
                    or request.url.path == "/api/chat/stream"
                    or request.url.path.startswith(("/api/approvals", "/api/tasks", "/api/heartbeats", "/api/office"))):
                supplied = request.headers.getlist("x-factory-token")
                if len(supplied) != 1 or not hmac.compare_digest(supplied[0].encode(), session_token.encode()):
                    origin = request.headers.get("origin")
                    cors = {"Access-Control-Allow-Origin": origin, "Vary": "Origin"} if origin in vite_origins else None
                    return _error(401, "UNAUTHORIZED", "Unauthorized", headers=cors)
        return await call_next(request)

    @app.exception_handler(ApiError)
    async def domain_error(_request: Request, error: ApiError):
        return _error(error.status_code, error.code, error.detail)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, _exception: RequestValidationError):
        return _error(422, "VALIDATION_ERROR", "Invalid request parameters")

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_request: Request, error: StarletteHTTPException):
        code = {400: "BAD_REQUEST", 401: "UNAUTHORIZED", 403: "FORBIDDEN", 404: "NOT_FOUND",
                405: "METHOD_NOT_ALLOWED", 503: "UNAVAILABLE"}.get(error.status_code, "HTTP_ERROR")
        return _error(error.status_code, code, str(error.detail), headers=error.headers)

    async def resource_error(_request: Request, error: Exception):
        logger.warning("Falha de recurso na API (%s).", mask_secrets(type(error).__name__))
        return _error(503, "RESOURCE_UNAVAILABLE", "Local resource unavailable")

    for error_type in (OSError, sqlite3.Error, UnicodeError, yaml.YAMLError):
        app.add_exception_handler(error_type, resource_error)

    @app.exception_handler(500)
    async def internal_error(_request: Request, error: Exception):
        logger.error("Erro interno da API (%s).", mask_secrets(type(error).__name__))
        return _error(500, "INTERNAL_ERROR", "Internal server error")

    @app.get("/api/auth/needs-setup")
    def needs_setup():
        return {"needsSetup": False, "mode": "local-single-user"}

    @app.get("/api/auth/me")
    def auth_me():
        return _JSON({"user": {"id": "local", "name": "Operador Local", "role": "owner"},
                      "sessionToken": session_token}, headers={"Cache-Control": "no-store"})

    @app.get("/api/settings/workspace")
    def workspace_settings():
        return {"workspaceRoot": root.as_posix(), "sandboxDir": "sandbox", "protectedPaths": list(_PROTECTED_PATHS),
                "blockSymlinksAndJunctions": True}

    async def _active_snapshot() -> dict:
        rows, office = await asyncio.gather(
            asyncio.to_thread(_session_rows, database, active_only=True),
            asyncio.to_thread(_office_snapshot, database),
        )
        pending = await _pending_sessions(database, rows)
        active = await asyncio.to_thread(_active_runs, database, rows, pending)
        return {"active": active, **office}

    @app.get("/api/agents/active")
    async def active_agents():
        return await _active_snapshot()

    @app.get("/api/agents/active/stream")
    async def active_agents_stream(request: Request, once: bool = False):
        async def events() -> AsyncIterator[bytes]:
            last_digest: str | None = None
            last_keepalive = time.monotonic()
            while True:
                try:
                    snapshot = await _active_snapshot()
                except (OSError, sqlite3.Error, RuntimeError, ValueError, TimeoutError) as error:
                    logger.warning("Falha ao consultar Escritório Vivo (%s).", mask_secrets(type(error).__name__))
                    yield _sse({"type": "error", "code": "OFFICE_UNAVAILABLE", "detail": "Office stream unavailable"})
                    return
                digest = _office_digest(snapshot)
                if digest != last_digest:
                    last_digest = digest
                    last_keepalive = time.monotonic()
                    yield _sse({"type": "office_snapshot", **snapshot})
                elif time.monotonic() - last_keepalive >= 15.0:
                    last_keepalive = time.monotonic()
                    yield b": keepalive\n\n"
                if once or await request.is_disconnected():
                    return
                await asyncio.sleep(1.0)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/office/cycle")
    async def trigger_office_cycle(body: OfficeCycleRequest | None = None, force: bool = True):
        nonlocal manual_cycle_task
        effective_force = body.force if body is not None else force
        if manual_cycle_task is not None and not manual_cycle_task.done():
            return {"triggered": False, "status": "busy"}
        if await asyncio.to_thread(get_active_ticket, database) is not None:
            return {"triggered": False, "status": "busy"}

        async def execute_cycle() -> dict[str, object]:
            try:
                return await run_relay_once(
                    database,
                    office_root=root,
                    sandbox_root=root / "sandbox",
                    force=effective_force,
                    allow_live_study=not (running_under_pytest or allow_test_host),
                )
            except (OSError, sqlite3.Error, RuntimeError, ValueError, TimeoutError) as error:
                logger.warning("Disparo manual do Escritório falhou (%s).", mask_secrets(type(error).__name__))
                return {"status": "error", "error": mask_secrets(type(error).__name__)}

        manual_cycle_task = asyncio.create_task(execute_cycle(), name="office:manual-cycle")
        return {"triggered": True, "status": "queued"}

    @app.get("/api/agents")
    def agents():
        result = []
        for agent in _agent_catalog(database, _list_skills(root)).values():
            result.append({key: value for key, value in agent.items() if key != "skills"}
                          | {"skillsCount": len(agent["skills"])})
        return {"agents": result}

    @app.get("/api/agents/{name}")
    async def agent_detail(name: str):
        canonical = _agent_name(name)
        catalog = await asyncio.to_thread(lambda: _agent_catalog(database, _list_skills(root)))
        agent = catalog.get(canonical)
        if agent is None:
            raise ApiError(404, "AGENT_NOT_FOUND", "Agent not found")
        rows = await asyncio.to_thread(_session_rows, database, agent=canonical)
        pending = await _pending_sessions(database, rows)
        def recent():
            return [_public_session(row, _session_status(database, row, pending)) for row in rows]
        runs, fallbacks = await asyncio.gather(asyncio.to_thread(recent),
                                              asyncio.to_thread(_fallback_aliases, root, agent["modelAlias"]))
        return agent | {"fallbackAliases": fallbacks, "recentRuns": runs}

    @app.get("/api/overview")
    async def overview():
        services, active_rows, recent_rows, activity, desks, skills, count, cost = await asyncio.gather(
            _service_health(health_transport),
            asyncio.to_thread(_session_rows, database, active_only=True),
            asyncio.to_thread(_session_rows, database),
            asyncio.to_thread(get_office_activity, database),
            asyncio.to_thread(get_office_desks, database),
            asyncio.to_thread(_list_skills, root),
            asyncio.to_thread(_memory_count, database),
            asyncio.to_thread(_today_cost, database),
        )
        pending = await _pending_sessions(database, active_rows)
        active = await asyncio.to_thread(_active_runs, database, active_rows, pending)
        pending_approval_count = await asyncio.to_thread(
            _pending_approval_count, database,
            sum(row["waitingForInput"] for row in active),
        )
        active_names = {row["agentName"] for row in active if row["status"] == "running"}
        active_names.update(_agent_name(row["agent_name"]) for row in activity if row["status"] == "working")
        active_names.update(_agent_name(desk.agent_name) for desk in desks if desk.status == "trabalhando")
        recent = await asyncio.to_thread(
            lambda: [_public_session(row, _session_status(database, row, pending)) for row in recent_rows]
        )
        return {
            "status": "ok" if all(service["status"] in {"ok", "disabled"} for service in services.values()) else "degraded",
            "uptimeSeconds": int(time.monotonic() - started), "services": services,
            "metrics": {"activeAgents": len(active_names), "pendingApprovals": pending_approval_count,
                        "totalSkills": len(skills), "memoryEntries": count, "todayCostUsd": cost},
            "recentSessions": recent,
        }

    @app.post("/api/chat/stream")
    async def chat_stream(body: ChatRequest):
        session_id = body.sessionId or secrets.token_urlsafe(18)

        async def events():
            yield _sse({"type": "session", "sessionId": session_id, "agentName": mask_secrets(body.agentName)})
            try:
                source = (chat_runner(session_id, body.agentName, body.message) if chat_runner else
                          _default_chat_events(database, root, session_id, body.agentName, body.message))
                if inspect.isawaitable(source):
                    source = await source
                async for event in source:
                    if not isinstance(event, Mapping) or event.get("type") == "session":
                        continue
                    if event.get("type") not in {"tool_call", "tool_result", "message", "needs_approval", "done", "error"}:
                        continue
                    yield _sse(event)
            except (OSError, sqlite3.Error, RuntimeError, ValueError, TimeoutError) as error:
                logger.warning("Falha na execução SSE (%s).", mask_secrets(type(error).__name__))
                yield _sse({"type": "error", "code": "CHAT_UNAVAILABLE",
                            "detail": "Chat execution unavailable"})
            except Exception as error:
                logger.warning("Falha inesperada na execução SSE (%s).",
                               mask_secrets(type(error).__name__))
                yield _sse({"type": "error", "code": "CHAT_UNAVAILABLE",
                            "detail": "Chat execution unavailable"})

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/api/approvals")
    def approvals(status: Literal["pending", "approved", "rejected", "all"] = "pending"):
        if not database.is_file():
            return {"approvals": []}
        with _read_db(database) as conn:
            if "panel_approvals" not in _tables(conn):
                return {"approvals": []}
            query = "SELECT * FROM panel_approvals"
            params: tuple = ()
            if status != "all":
                query += " WHERE status=?"
                params = (status,)
            query += " ORDER BY created_at DESC, id"
            rows = conn.execute(query, params).fetchall()
        return {"approvals": [_public_approval(row) for row in rows]}

    @app.post("/api/approvals/reject-pending")
    async def reject_all_pending(body: BatchRejectRequest | None = None):
        comment = (body.comment if body and body.comment else "Rejeitado em lote pelo operador.")
        rejected = await asyncio.to_thread(reject_pending_approvals, database, comment=comment)
        return {"rejected": rejected}

    @app.post("/api/approvals/{approval_id}")
    async def decide_approval(approval_id: str, body: ApprovalDecision):
        if not database.is_file():
            raise ApiError(404, "APPROVAL_NOT_FOUND", "Approval not found")
        with closing(_open_wal(database)) as conn, conn:
            if "panel_approvals" not in _tables(conn):
                raise ApiError(404, "APPROVAL_NOT_FOUND", "Approval not found")
            row = conn.execute("SELECT * FROM panel_approvals WHERE id=?", (approval_id,)).fetchone()
            if row is None:
                raise ApiError(404, "APPROVAL_NOT_FOUND", "Approval not found")
            if row["status"] != "pending":
                raise ApiError(409, "APPROVAL_ALREADY_DECIDED", "Approval already decided")
            decided_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            decision = "approved" if body.decision == "approve" else "rejected"
            changed = conn.execute("""UPDATE panel_approvals SET status=?, decided_at=?, comment=?
                WHERE id=? AND status='pending'""",
                (decision, decided_at, mask_secrets(body.comment or ""), approval_id)).rowcount
            if not changed:
                raise ApiError(409, "APPROVAL_ALREADY_DECIDED", "Approval already decided")
        try:
            task_run = await run_task(database, row["user_id"], row["session_id"], "decide",
                                      approved=body.decision == "approve")
        except TaskAlreadyDecidedError as error:
            raise ApiError(409, "APPROVAL_ALREADY_DECIDED", "Approval already decided") from error
        except (TaskNotFoundError, ValueError) as error:
            with closing(_open_wal(database)) as conn, conn:
                conn.execute("UPDATE panel_approvals SET status='pending',decided_at=NULL,comment=NULL "
                             "WHERE id=? AND status=?", (approval_id, decision))
            raise ApiError(404, "APPROVAL_NOT_FOUND", "Approval session not found") from error
        except (OSError, sqlite3.Error, RuntimeError, TimeoutError) as error:
            with closing(_open_wal(database)) as conn, conn:
                conn.execute("UPDATE panel_approvals SET status='pending',decided_at=NULL,comment=NULL "
                             "WHERE id=? AND status=?", (approval_id, decision))
            logger.warning("Falha ao retomar aprovação (%s).", mask_secrets(type(error).__name__))
            raise ApiError(503, "APPROVAL_RESUME_FAILED", "Approval could not be resumed") from error
        promotion = None
        if decision == "approved":
            try:
                parsed_payload = json.loads(row["payload_json"] or "{}")
            except (TypeError, ValueError):
                parsed_payload = {}
            if isinstance(parsed_payload, dict):
                try:
                    promotion = await asyncio.to_thread(
                        promote_approved_capability, root, database, parsed_payload,
                    )
                except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
                    logger.warning("Promoção de capacidade falhou (%s).", mask_secrets(type(error).__name__))
                    promotion = {"promoted": False, "error": mask_secrets(str(error))}
        result = decision
        resumed = task_run is not None
        if task_run is not None:
            stored_result = json.dumps({"decision": decision, "promotion": promotion}, ensure_ascii=False) if promotion else result
            with closing(_open_wal(database)) as conn, conn:
                conn.execute("UPDATE panel_approvals SET result=? WHERE id=?", (stored_result, approval_id))
        await asyncio.to_thread(
            mark_approval_resolved_in_office,
            database,
            row["session_id"],
            decision,
            f"Decisão humana ({decision}): {row['summary']}",
        )
        response_payload: dict[str, object] = {
            "id": approval_id,
            "sessionId": mask_secrets(row["session_id"]),
            "status": decision,
            "resumed": resumed,
            "result": result if resumed else None,
        }
        if promotion is not None:
            response_payload["promotion"] = promotion
        return response_payload

    @app.get("/api/tasks")
    def tasks(status: Literal["todo", "in_progress", "blocked", "done"] | None = None):
        if not database.is_file():
            return {"tasks": []}
        with _read_db(database) as conn:
            if "panel_tasks" not in _tables(conn):
                return {"tasks": []}
            query, params = "SELECT * FROM panel_tasks", ()
            if status:
                query += " WHERE status=?"
                params = (status,)
            query += " ORDER BY created_at DESC, id"
            rows = conn.execute(query, params).fetchall()
        return {"tasks": [_task_json(row) for row in rows]}

    @app.post("/api/tasks", status_code=201)
    def create_task(body: TaskCreate):
        _ensure_runtime_tables(database)
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        task_id = secrets.token_urlsafe(12)
        with closing(_open_wal(database)) as conn, conn:
            conn.execute("""INSERT INTO panel_tasks
                (id,title,description,status,priority,assigned_agent,created_at,updated_at)
                VALUES (?,?,?,'todo',?,?,?,?)""",
                (task_id, mask_secrets(body.title), mask_secrets(body.description), body.priority,
                 mask_secrets(body.assignedAgent) if body.assignedAgent else None, now, now))
            row = conn.execute("SELECT * FROM panel_tasks WHERE id=?", (task_id,)).fetchone()
        return _task_json(row)

    @app.get("/api/tasks/{task_id}")
    def task_detail(task_id: str):
        if not database.is_file():
            raise ApiError(404, "TASK_NOT_FOUND", "Task not found")
        with _read_db(database) as conn:
            if "panel_tasks" not in _tables(conn):
                raise ApiError(404, "TASK_NOT_FOUND", "Task not found")
            row = conn.execute("SELECT * FROM panel_tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise ApiError(404, "TASK_NOT_FOUND", "Task not found")
        return _task_json(row)

    @app.patch("/api/tasks/{task_id}")
    def update_task(task_id: str, body: TaskPatch):
        if not database.is_file():
            raise ApiError(404, "TASK_NOT_FOUND", "Task not found")
        _ensure_runtime_tables(database)
        changes = body.model_dump(exclude_unset=True)
        if not changes:
            return task_detail(task_id)
        columns = {"title": "title", "description": "description", "status": "status",
                   "priority": "priority", "assignedAgent": "assigned_agent"}
        updates = []
        values = []
        for key, value in changes.items():
            if value is None and key != "assignedAgent":
                continue
            updates.append(f"{columns[key]}=?")
            values.append(mask_secrets(value) if isinstance(value, str) else value)
        if updates:
            updates.append("updated_at=?")
            values.extend([datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"), task_id])
            with closing(_open_wal(database)) as conn, conn:
                changed = conn.execute(f"UPDATE panel_tasks SET {','.join(updates)} WHERE id=?", values).rowcount
            if not changed:
                raise ApiError(404, "TASK_NOT_FOUND", "Task not found")
        return task_detail(task_id)

    @app.get("/api/heartbeats")
    def heartbeats():
        return {"heartbeats": _read_heartbeats(root, database)}

    @app.post("/api/heartbeats/{name}/trigger")
    async def trigger_heartbeat(name: str):
        configured = {item["name"]: item for item in _read_heartbeats(root, database)}.get(name)
        if configured is None:
            raise ApiError(404, "HEARTBEAT_NOT_FOUND", "Heartbeat not found")
        if not configured["enabled"]:
            raise ApiError(409, "HEARTBEAT_DISABLED", "Heartbeat is disabled")
        _ensure_runtime_tables(database)
        triggered = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with closing(_open_wal(database)) as conn, conn:
            conn.execute("""INSERT INTO panel_heartbeats(name,triggered_at,status,last_status)
                VALUES (?,?,'queued','queued') ON CONFLICT(name) DO UPDATE SET
                triggered_at=excluded.triggered_at,status='queued',last_status='queued'""",
                (name, triggered))

        async def execute() -> None:
            from .scheduler import run_cycle
            status = "completed"
            try:
                await run_cycle(database, office_root=root)
            except (OSError, sqlite3.Error, RuntimeError, ValueError) as error:
                status = "failed"
                logger.warning("Heartbeat falhou (%s).", mask_secrets(type(error).__name__))
            finally:
                with closing(_open_wal(database)) as conn, conn:
                    conn.execute("UPDATE panel_heartbeats SET status=?,last_status=? WHERE name=?",
                                 (status, status, name))

        asyncio.create_task(execute(), name=f"heartbeat:{name}")
        return {"name": mask_secrets(name), "triggered": True, "status": "queued", "triggeredAt": triggered}

    register_workspace_routes(app, root)
    register_catalog_routes(app, root, database)
    register_usage_routes(app, database)

    @app.get("/{page:path}", include_in_schema=False)
    def spa(page: str):
        if page == "api" or page.startswith("api/"):
            raise ApiError(404, "NOT_FOUND", "API route not found")
        dist = _workspace_path(root, "web/dist")
        index = _workspace_path(dist, "index.html") if dist.is_dir() else dist / "index.html"
        if not index.is_file():
            raise ApiError(503, "FRONTEND_UNAVAILABLE", "Frontend build is unavailable (web/dist/index.html)")
        if page.startswith("assets/"):
            asset = _workspace_path(dist, page)
            if not asset.is_file() or not asset.is_relative_to(dist / "assets"):
                raise ApiError(404, "NOT_FOUND", "Asset not found")
            return FileResponse(asset)
        return FileResponse(index, media_type="text/html")

    return app


_WORKSPACE_IGNORED_DIRS = frozenset({".git", ".venv", "__pycache__", ".pytest_cache", "node_modules"})
_WORKSPACE_DEVICES = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])", re.I)
_WORKSPACE_SHORT_NAME = re.compile(r"~[0-9]+(?:[.]|$)")
_WORKSPACE_INVALID_CHAR = re.compile(r'[<>:"|?*\\\x00-\x1f\ud800-\udfff]')
_WORKSPACE_BINARY = re.compile(r"[\x00-\x08\x0e-\x1f\x7f]")


def _workspace_protected(parts: tuple[str, ...], *, write: bool) -> bool:
    names = tuple(part.rstrip(" .").casefold() for part in parts)
    if any(name in {".env", ".git"} or name.startswith(".env.") for name in names):
        return True
    return write and (
        names[:3] == ("src", "factory", "guardrails.py")
        or any(name == "agents.md" or ".db" in name for name in names)
    )


def _workspace_validate_name(part: str) -> None:
    stem = part.split(".", 1)[0].rstrip(" ")
    if (
        part.endswith((" ", "."))
        or _WORKSPACE_INVALID_CHAR.search(part)
        or _WORKSPACE_DEVICES.fullmatch(stem)
        or _WORKSPACE_SHORT_NAME.search(part)
    ):
        raise ApiError(400, "INVALID_PATH", "Invalid workspace path")


def _workspace_metadata(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None


def _workspace_is_reparse(path: Path, metadata: os.stat_result) -> bool:
    is_junction = getattr(os.path, "isjunction", lambda _: False)
    return (
        stat.S_ISLNK(metadata.st_mode) or path.is_symlink() or is_junction(path)
        or bool(getattr(metadata, "st_file_attributes", 0)
                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    )


def _workspace_check_entry(path: Path) -> None:
    metadata = _workspace_metadata(path)
    if metadata is None:
        return
    if _workspace_is_reparse(path, metadata):
        raise ApiError(403, "REPARSE_POINT_BLOCKED", "Symlinks and reparse points are blocked")
    if stat.S_ISREG(metadata.st_mode) and metadata.st_nlink > 1:
        raise ApiError(403, "PROTECTED_PATH", "Hard-linked files are protected")


def _workspace_path(root: Path, raw: str, *, write: bool = False) -> Path:
    """Resolve a workspace path only after validating each lexical component."""
    if "\x00" in raw:
        raise ApiError(400, "INVALID_PATH", "Invalid workspace path")
    if raw.startswith(("/", "\\")) or ntpath.splitdrive(raw)[0]:
        raise ApiError(403, "PATH_TRAVERSAL", "Path must stay inside the workspace")
    _workspace_check_entry(root)
    root = root.resolve()
    parts: list[str] = []
    for part in raw.replace("\\", "/").split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            if not parts:
                raise ApiError(403, "PATH_TRAVERSAL", "Path must stay inside the workspace")
            parts.pop()
            continue
        parts.append(part)
        if _workspace_protected(tuple(parts), write=write):
            raise ApiError(403, "PROTECTED_PATH", "Workspace path is protected")
        _workspace_validate_name(part)
        _workspace_check_entry(root.joinpath(*parts))
    if write and not parts:
        raise ApiError(400, "INVALID_PATH", "The workspace root cannot be modified")

    candidate = root.joinpath(*parts).resolve()
    if not candidate.is_relative_to(root):
        raise ApiError(403, "PATH_TRAVERSAL", "Path must stay inside the workspace")
    if _workspace_protected(candidate.relative_to(root).parts, write=write):
        raise ApiError(403, "PROTECTED_PATH", "Workspace path is protected")
    return candidate


def _workspace_relative(root: Path, path: Path) -> str:
    relative = path.relative_to(root)
    return relative.as_posix() if relative.parts else ""


def _workspace_tree(root: Path, directory: Path) -> list[dict]:
    items = []
    for entry in directory.iterdir():
        parts = entry.relative_to(root).parts
        if _workspace_protected(parts, write=False):
            continue
        metadata = _workspace_metadata(entry)
        if metadata is None or _workspace_is_reparse(entry, metadata):
            continue
        is_directory = stat.S_ISDIR(metadata.st_mode)
        if is_directory and entry.name.casefold() in _WORKSPACE_IGNORED_DIRS:
            continue
        if not is_directory and not stat.S_ISREG(metadata.st_mode):
            continue
        try:
            _workspace_validate_name(entry.name)
        except ApiError:
            continue
        item = {
            "name": entry.name,
            "path": _workspace_relative(root, entry),
            "type": "directory" if is_directory else "file",
            "protected": _workspace_protected(parts, write=True)
                         or (not is_directory and metadata.st_nlink > 1),
        }
        if is_directory:
            item["children"] = _workspace_tree(root, entry)
        else:
            item["size"] = metadata.st_size
        items.append(item)
    return sorted(items, key=lambda item: (item["type"] != "directory", item["name"].casefold(), item["name"]))


@contextmanager
def _workspace_io_errors():
    try:
        yield
    except (FileNotFoundError, NotADirectoryError):
        raise ApiError(404, "FILE_NOT_FOUND", "Workspace file or directory not found") from None
    except OSError as error:
        safe_error = mask_secrets(f"{type(error).__name__} ({error.errno})")
        logging.getLogger(__name__).warning("Workspace I/O operation failed: %s", safe_error)
        raise ApiError(500, "WORKSPACE_IO_ERROR", "Workspace I/O operation failed") from None


def _workspace_content_bytes(content: str) -> bytes:
    try:
        return content.lstrip("\ufeff").encode("utf-8")
    except UnicodeEncodeError:
        raise ApiError(400, "INVALID_CONTENT", "Content must be valid UTF-8 text") from None


def _workspace_atomic_write(target: Path, payload: bytes, *, create: bool) -> None:
    fd, temp = tempfile.mkstemp(prefix=".factory-workspace-", dir=target.parent)
    staged = Path(temp)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if create:
            if os.name == "nt":
                staged.rename(target)
            else:
                os.link(staged, target)
        else:
            _workspace_check_entry(target)
            shutil.copymode(target, staged)
            staged.replace(target)
    finally:
        staged.unlink(missing_ok=True)


def _workspace_validate_move(root: Path, source: Path, target: Path) -> None:
    pending = [source]
    while pending:
        directory = pending.pop()
        for entry in directory.iterdir():
            mapped = target / entry.relative_to(source)
            if (
                _workspace_protected(entry.relative_to(root).parts, write=True)
                or _workspace_protected(mapped.relative_to(root).parts, write=True)
            ):
                raise ApiError(403, "PROTECTED_PATH", "Directory contains a protected path")
            _workspace_validate_name(entry.name)
            _workspace_check_entry(entry)
            if entry.is_dir():
                pending.append(entry)


class _WorkspacePathBody(BaseModel):
    path: str


class _WorkspaceFileBody(_WorkspacePathBody):
    content: str


class _WorkspaceRenameBody(BaseModel):
    fromPath: str
    toPath: str


def register_workspace_routes(app: FastAPI, root: Path) -> None:
    root = root.resolve()
    lock = threading.Lock()

    @app.get("/api/workspace/tree")
    def get_workspace_tree(path: str = ""):
        with lock, _workspace_io_errors():
            directory = _workspace_path(root, path)
            if not directory.is_dir() or any(
                part.casefold() in _WORKSPACE_IGNORED_DIRS for part in directory.relative_to(root).parts
            ):
                raise ApiError(404, "FILE_NOT_FOUND", "Workspace directory not found")
            return {"root": _workspace_relative(root, directory), "items": _workspace_tree(root, directory)}

    @app.get("/api/workspace/file")
    def get_workspace_file(path: str):
        with lock, _workspace_io_errors():
            target = _workspace_path(root, path)
            if target == root:
                raise ApiError(400, "INVALID_PATH", "Invalid workspace path")
            if not target.is_file():
                raise ApiError(404, "FILE_NOT_FOUND", "Workspace file not found")
            payload = target.read_bytes()
            try:
                content = payload.decode("utf-8-sig")
            except UnicodeDecodeError:
                raise ApiError(415, "UNSUPPORTED_MEDIA_TYPE", "Workspace file is not UTF-8 text") from None
            if _WORKSPACE_BINARY.search(content):
                raise ApiError(415, "UNSUPPORTED_MEDIA_TYPE", "Workspace file is not UTF-8 text")
            return {"path": _workspace_relative(root, target), "content": content,
                    "encoding": "utf-8", "size": len(payload)}

    @app.put("/api/workspace/file")
    def update_workspace_file(body: _WorkspaceFileBody):
        with lock, _workspace_io_errors():
            target = _workspace_path(root, body.path, write=True)
            if not target.is_file():
                raise ApiError(404, "FILE_NOT_FOUND", "Workspace file not found")
            payload = _workspace_content_bytes(body.content)
            _workspace_atomic_write(target, payload, create=False)
            return {"path": _workspace_relative(root, target), "size": len(payload), "updated": True}

    @app.post("/api/workspace/file", status_code=201)
    def create_workspace_file(body: _WorkspaceFileBody):
        with lock, _workspace_io_errors():
            target = _workspace_path(root, body.path, write=True)
            if target.exists():
                raise ApiError(409, "FILE_ALREADY_EXISTS", "Workspace file already exists")
            payload = _workspace_content_bytes(body.content)
            try:
                _workspace_atomic_write(target, payload, create=True)
            except FileExistsError:
                raise ApiError(409, "FILE_ALREADY_EXISTS", "Workspace file already exists") from None
            return {"path": _workspace_relative(root, target), "size": len(payload), "created": True}

    @app.delete("/api/workspace/file")
    def delete_workspace_file(path: str):
        with lock, _workspace_io_errors():
            target = _workspace_path(root, path, write=True)
            if target.is_dir():
                try:
                    target.rmdir()
                except OSError as error:
                    if error.errno not in {errno.ENOTEMPTY, errno.EEXIST} and getattr(error, "winerror", None) != 145:
                        raise
                    raise ApiError(409, "DIRECTORY_NOT_EMPTY", "Workspace directory is not empty") from None
            elif target.is_file():
                target.unlink()
            else:
                raise ApiError(404, "FILE_NOT_FOUND", "Workspace file or directory not found")
            return {"path": _workspace_relative(root, target), "deleted": True}

    @app.post("/api/workspace/folder", status_code=201)
    def create_workspace_folder(body: _WorkspacePathBody):
        with lock, _workspace_io_errors():
            target = _workspace_path(root, body.path, write=True)
            try:
                target.mkdir()
            except FileExistsError:
                raise ApiError(409, "FOLDER_ALREADY_EXISTS", "Workspace folder already exists") from None
            return {"path": _workspace_relative(root, target), "created": True}

    @app.post("/api/workspace/rename")
    def rename_workspace_path(body: _WorkspaceRenameBody):
        with lock, _workspace_io_errors():
            source = _workspace_path(root, body.fromPath, write=True)
            target = _workspace_path(root, body.toPath, write=True)
            if not (source.is_file() or source.is_dir()):
                raise ApiError(404, "FILE_NOT_FOUND", "Workspace file or directory not found")
            if target.exists():
                raise ApiError(409, "TARGET_ALREADY_EXISTS", "Workspace destination already exists")
            if source.is_dir():
                if target.is_relative_to(source):
                    raise ApiError(400, "INVALID_PATH", "Directory cannot be moved into itself")
                _workspace_validate_move(root, source, target)
            try:
                source.rename(target)
            except FileExistsError:
                raise ApiError(409, "TARGET_ALREADY_EXISTS", "Workspace destination already exists") from None
            return {"fromPath": _workspace_relative(root, source), "toPath": _workspace_relative(root, target),
                    "renamed": True}


_SKILL_ROOTS = {
    "agents": Path(".agents/skills"),
    "factory": Path("src/factory/skills"),
}
_MEMORY_FILE = re.compile(r"notes/([1-9][0-9]{0,18})\.md")


def _catalog_path(root: Path, relative: Path) -> Path | None:
    try:
        return _workspace_path(root, relative.as_posix())
    except ApiError as error:
        if error.status_code in {400, 403, 404}:
            return None
        raise


def _skill_item(root: Path, source: str, relative: Path, metadata: dict) -> dict:
    name = metadata.get("name")
    description = metadata.get("description")
    has_references = metadata.get("hasReferences")
    if not isinstance(has_references, bool):
        references = _catalog_path(root, relative.parent / "references")
        has_references = references is not None and references.is_dir()
    return {
        "name": name if isinstance(name, str) and name.strip() else relative.parent.name,
        "source": source,
        "path": relative.as_posix(),
        "description": description if isinstance(description, str) else "",
        "hasReferences": has_references,
    }


def _indexed_agent_skills(root: Path, relative: Path) -> list[dict] | None:
    index = _catalog_path(root, relative / "index.json")
    if index is None or not index.is_file():
        return None
    try:
        data = json.loads(index.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    entries = data.get("skills") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        return None
    items = []
    for metadata in entries:
        if not isinstance(metadata, dict):
            continue
        path = metadata.get("path")
        name = metadata.get("name")
        if not isinstance(path, str):
            if not isinstance(name, str) or not name:
                continue
            path = f"{name}/SKILL.md"
        entry = Path(path.replace("\\", "/"))
        if not entry.is_relative_to(relative):
            entry = relative / entry
        if not entry.is_relative_to(relative):
            continue
        parts = entry.relative_to(relative).parts
        if len(parts) != 2 or parts[0].startswith(".") or parts[1] != "SKILL.md":
            continue
        skill = _catalog_path(root, entry)
        if skill is not None and skill.is_file():
            if not isinstance(metadata.get("description"), str):
                try:
                    _, frontmatter, _ = parse_skill_document(skill)
                except UnicodeDecodeError:
                    continue
                metadata = {**frontmatter, **metadata}
            items.append(_skill_item(root, "agents", entry, metadata))
    return items


def _list_skills(root: Path, source: str | None = None) -> list[dict]:
    items = []
    factory_by_name: dict[str, dict] = {}
    for origin, relative in _SKILL_ROOTS.items():
        if source is not None and source != origin:
            continue
        if origin == "agents":
            indexed = _indexed_agent_skills(root, relative)
            if indexed is not None:
                items.extend(indexed)
                continue
        folder = _catalog_path(root, relative)
        if folder is None or not folder.is_dir():
            continue
        for entry in folder.iterdir():
            if entry.name.startswith("."):
                continue
            skill_path = relative / entry.name / "SKILL.md"
            skill = _catalog_path(root, skill_path)
            if skill is not None and skill.is_file():
                try:
                    _, metadata, _ = parse_skill_document(skill)
                except UnicodeDecodeError:
                    continue
                built = _skill_item(root, origin, skill_path, metadata)
                if origin == "factory":
                    factory_by_name[built["name"].casefold()] = built
                else:
                    items.append(built)
    if source in {None, "factory"}:
        ov_rel = Path("sandbox/self_build_overlay/skills")
        ov_folder = _catalog_path(root, ov_rel)
        if ov_folder is not None and ov_folder.is_dir():
            for entry in ov_folder.iterdir():
                if entry.name.startswith("."):
                    continue
                skill_path = ov_rel / entry.name / "SKILL.md"
                skill = _catalog_path(root, skill_path)
                if skill is not None and skill.is_file():
                    try:
                        _, metadata, _ = parse_skill_document(skill)
                    except UnicodeDecodeError:
                        continue
                    built = _skill_item(root, "factory", skill_path, metadata)
                    factory_by_name[built["name"].casefold()] = built
        items.extend(factory_by_name.values())
    return sorted(items, key=lambda item: (item["name"].casefold(), item["source"], item["path"]))


def _skill_files(root: Path, skill_dir: Path) -> list[str]:
    files = []
    for folder, subdirs, filenames in skill_dir.walk():
        subdirs[:] = [
            name for name in subdirs
            if _catalog_path(root, (folder / name).relative_to(root)) is not None
        ]
        for name in filenames:
            path = folder / name
            safe_file = _catalog_path(root, path.relative_to(root))
            if safe_file is not None and safe_file.is_file():
                files.append(path.relative_to(skill_dir).as_posix())
    return sorted(files)


@contextmanager
def _memory_database(db_path: Path) -> Iterator[sqlite3.Connection | None]:
    if not db_path.is_file():
        yield None
        return
    with _read_db(db_path) as db:
        db.execute("BEGIN")
        yield db if "factory_memories" in _tables(db) else None


def _memory_count(db_path: Path) -> int:
    with _memory_database(db_path) as db:
        return db.execute("SELECT count(*) FROM factory_memories").fetchone()[0] if db else 0


def _memory_row_agent(author: str | None) -> str:
    return _agent_name(author) if author else "unknown"


def _memory_entry(row: sqlite3.Row) -> dict:
    return {
        "id": str(row["id"]),
        "filepath": f"notes/{row['id']}.md",
        "summary": " ".join(mask_secrets(row["body"]).split())[:240],
        "updatedAt": _iso_time(row["timestamp"]),
    }


def _search_memory(db_path: Path, q: str | None, limit: int) -> tuple[list[sqlite3.Row], int]:
    words = re.findall(r"\w+", q or "")
    if q and q.strip() and not words:
        return [], 0
    with _memory_database(db_path) as db:
        if db is None:
            return [], 0
        table = "FROM factory_memories m"
        order = "m.timestamp DESC, m.id DESC"
        args = ()
        if words:
            table += " JOIN factory_memories_fts ON factory_memories_fts.rowid = m.id"
            table += " WHERE factory_memories_fts MATCH ?"
            args = (" OR ".join(f'"{word}"' for word in words),)
            order = "bm25(factory_memories_fts), " + order
        total = db.execute(f"SELECT count(*) {table}", args).fetchone()[0]
        rows = db.execute(
            f"SELECT m.id, m.author, m.timestamp, m.body {table} ORDER BY {order} LIMIT ?",
            (*args, limit),
        ).fetchall()
        return rows, total


def _agent_memories(db_path: Path, name: str) -> list[sqlite3.Row]:
    with _memory_database(db_path) as db:
        if db is None:
            return []
        db.create_function("panel_agent_name", 1, _memory_row_agent, deterministic=True)
        return db.execute(
            "SELECT id, timestamp, body FROM factory_memories WHERE panel_agent_name(author)=?"
            " ORDER BY timestamp DESC, id DESC",
            (name,),
        ).fetchall()


def _read_memory(db_path: Path, filepath: str) -> sqlite3.Row:
    if re.search(r"[\x00-\x1f\\:]", filepath) or any(
        segment in {"", ".", ".."} for segment in filepath.split("/")
    ):
        raise ApiError(400, "INVALID_PATH", "Invalid memory path")
    match = _MEMORY_FILE.fullmatch(filepath)
    if match is not None and (note_id := int(match[1])) <= 2 ** 63 - 1:
        with _memory_database(db_path) as db:
            if db is not None:
                row = db.execute(
                    "SELECT author, timestamp, body FROM factory_memories WHERE id=?", (note_id,),
                ).fetchone()
                if row is not None:
                    return row
    raise ApiError(404, "MEMORY_NOT_FOUND", "Memory entry not found")


def register_catalog_routes(app: FastAPI, root: Path, db_path: Path) -> None:
    @app.get("/api/skills")
    def skills(source: Literal["factory", "agents"] | None = None) -> dict:
        return {"skills": _list_skills(root, source)}

    @app.get("/api/skills/{name}")
    def skill(name: str) -> dict:
        for item in _list_skills(root):
            if item["name"] != name:
                continue
            path = _catalog_path(root, Path(item["path"]))
            if path is not None and path.is_file():
                try:
                    content, _, _ = parse_skill_document(path)
                except UnicodeDecodeError:
                    continue
                return {
                    "name": item["name"],
                    "source": item["source"],
                    "path": item["path"],
                    "description": item["description"],
                    "content": content,
                    "files": _skill_files(root, path.parent),
                }
        raise ApiError(404, "SKILL_NOT_FOUND", "Skill not found")

    @app.get("/api/memory")
    def memory(q: str | None = None, limit: int = Query(default=50, ge=1, le=200)) -> dict:
        rows, total = _search_memory(db_path, q, limit)
        return {
            "entries": [
                {**_memory_entry(row), "agentName": mask_secrets(_memory_row_agent(row["author"]))}
                for row in rows
            ],
            "total": total,
        }

    @app.get("/api/memory/agents/{name}")
    def agent_memory(name: str) -> dict:
        name = _agent_name(name)
        return {
            "agentName": mask_secrets(name),
            "entries": [_memory_entry(row) for row in _agent_memories(db_path, name)],
        }

    @app.get("/api/memory/{filepath:path}")
    def memory_file(filepath: str) -> dict:
        row = _read_memory(db_path, filepath)
        return {
            "filepath": filepath,
            "agentName": mask_secrets(_memory_row_agent(row["author"])),
            "content": mask_secrets(row["body"]),
            "updatedAt": _iso_time(row["timestamp"]),
        }


def _usage_dates(days: int) -> tuple[datetime, str, str]:
    now = datetime.now(timezone.utc)
    today = now.date()
    first = date.fromordinal(max(1, today.toordinal() - days + 1))
    tomorrow = date.fromordinal(today.toordinal() + 1)
    return now, first.isoformat(), tomorrow.isoformat()


def _today_cost(db_path: Path) -> float:
    _, first, tomorrow = _usage_dates(1)
    with open_model_usage(db_path) as conn:
        if conn is None:
            return 0.0
        return float(conn.execute(
            "SELECT TOTAL(cost_usd) FROM model_usage WHERE recorded_at >= ? AND recorded_at < ?",
            (first, tomorrow),
        ).fetchone()[0])


def register_usage_routes(app: FastAPI, db_path: Path) -> None:
    @app.get("/api/costs")
    def costs(days: int = Query(30, ge=1)) -> dict:
        now, first, tomorrow = _usage_dates(days)
        with open_model_usage(db_path) as conn:
            rows = [] if conn is None else conn.execute("""
                SELECT alias, COUNT(*) AS requests, SUM(input_tokens) AS input_tokens,
                       SUM(output_tokens) AS output_tokens, TOTAL(cost_usd) AS cost_usd,
                       MAX(cooldown_until) AS cooldown_until
                FROM model_usage WHERE recorded_at >= ? AND recorded_at < ?
                GROUP BY alias ORDER BY alias
            """, (first, tomorrow)).fetchall()
        by_alias = [
            {"alias": row["alias"], "requests": row["requests"],
             "inputTokens": row["input_tokens"], "outputTokens": row["output_tokens"],
             "costUsd": row["cost_usd"], "cooldownActive": (
                 row["cooldown_until"] > now.isoformat()
                 or alias_cooldown_active(row["alias"])
             )}
            for row in rows
        ]
        known_aliases = {item["alias"] for item in by_alias}
        by_alias.extend(
            {"alias": alias, "requests": 0, "inputTokens": 0, "outputTokens": 0,
             "costUsd": 0.0, "cooldownActive": True}
            for alias in (TRIAGE_MODEL, FAST_MODEL, CODE_MODEL, MEDIA_MODEL)
            if alias not in known_aliases and alias_cooldown_active(alias)
        )
        by_alias.sort(key=lambda item: item["alias"])
        return {"periodDays": days,
                "totalCostUsd": sum((item["costUsd"] for item in by_alias), 0.0),
                "totalTokens": sum(item["inputTokens"] + item["outputTokens"] for item in by_alias),
                "totalRequests": sum(item["requests"] for item in by_alias), "byAlias": by_alias}

    @app.get("/api/costs/daily")
    def daily_costs(days: int = Query(14, ge=1)) -> dict:
        _, first, tomorrow = _usage_dates(days)
        with open_model_usage(db_path) as conn:
            rows = [] if conn is None else conn.execute("""
                SELECT substr(recorded_at, 1, 10) AS day, COUNT(*) AS requests,
                       SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens,
                       TOTAL(cost_usd) AS cost_usd
                FROM model_usage WHERE recorded_at >= ? AND recorded_at < ?
                GROUP BY day ORDER BY day
            """, (first, tomorrow)).fetchall()
        return {"days": [{"date": row["day"], "requests": row["requests"],
                          "inputTokens": row["input_tokens"], "outputTokens": row["output_tokens"],
                          "costUsd": row["cost_usd"]} for row in rows]}

    @app.get("/api/routines/image-costs")
    def image_costs() -> dict:
        with open_model_usage(db_path) as conn:
            rows = [] if conn is None else conn.execute("""
                SELECT routine_id, CASE
                    WHEN route LIKE '%gemma3:4b' THEN 'gemma3:4b'
                    WHEN route = 'holding-ollama-media-fallback' THEN route
                    ELSE alias END AS media_alias,
                    COUNT(*) AS calls, TOTAL(cost_usd) AS cost_usd, MAX(recorded_at) AS last_run_at
                FROM model_usage
                WHERE alias = ? OR route IN (?, 'holding-ollama-media-fallback')
                      OR route LIKE '%gemma3:4b'
                GROUP BY routine_id, media_alias ORDER BY last_run_at DESC, routine_id, media_alias
            """, (MEDIA_MODEL, MEDIA_MODEL)).fetchall()
        items = [
            {"routineId": mask_secrets(row["routine_id"]), "alias": row["media_alias"],
             "calls": row["calls"], "costUsd": row["cost_usd"],
             "lastRunAt": row["last_run_at"].removesuffix("+00:00") + "Z"}
            for row in rows
        ]
        return {"totalCostUsd": sum((item["costUsd"] for item in items), 0.0),
                "totalCalls": sum(item["calls"] for item in items), "items": items}


app = create_app()
