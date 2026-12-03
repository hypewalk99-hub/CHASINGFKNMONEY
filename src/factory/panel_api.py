"""API REST e hospedagem local do painel da fábrica."""

from __future__ import annotations

import asyncio
import hmac
import inspect
import json
import logging
import os
import secrets
import sqlite3
import sys
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager, closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import httpx
import yaml
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import FileResponse, StreamingResponse

from .backup import create_backup
from .db import initialize_db
from .estudioso import run_study_cycle
from .nightly_challenger import record_durable_lesson
from .office_control import get_office_control, quarantine_target, record_target_outcome
from .panel.catalog import _list_skills, _memory_count, register_catalog_routes
from .panel.common import (
    _JSON, _MUTATIONS, _PROTECTED_PATHS, ApiError, ApprovalDecision,
    BatchRejectRequest, ChatRequest, HeartbeatPatch, OfficeCycleRequest, TaskCreate, TaskPatch,
    _agent_name, _ensure_runtime_tables, _error, _open_wal, _public_approval,
    _read_db, _sse, _tables, _task_json,
)
from .panel.control import register_control_routes
from .panel.queries import (
    _active_runs, _agent_catalog, _default_chat_events, _fallback_aliases,
    _office_digest, _office_snapshot, _origin_matches, _pending_approval_count,
    _pending_sessions, _public_session, _read_heartbeats, _service_health,
    _session_rows, _session_status,
)
from .panel.usage import _today_cost, register_usage_routes
from .panel.workspace import _workspace_path, register_workspace_routes
from .runner import TaskAlreadyDecidedError, TaskNotFoundError, run_task
from .scheduler import _load_dotenv_if_present, run_factory_loop, run_relay_once
from .secrets_scanner import mask_secrets
from .self_build import (
    promote_approved_capability,
    reject_pending_approvals,
    update_manual_panel_task_state,
)
from .supervisor import recover_pending
from .telemetry_budget import alias_cooldown_active, get_office_activity
from .ticket_inbox import get_active_ticket, get_office_desks, mark_approval_resolved_in_office

__all__ = [
    "ApiError", "app", "create_app",
    "register_catalog_routes", "register_usage_routes", "register_workspace_routes",
]

logger = logging.getLogger(__name__)


def _rollback_approval(db_path: Path, approval_id: str, decision: str) -> None:
    with closing(_open_wal(db_path)) as conn, conn:
        conn.execute(
            "UPDATE panel_approvals SET status='pending',decided_at=NULL,comment=NULL WHERE id=? AND status=?",
            (approval_id, decision),
        )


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
    database = (root / Path(db_path or os.getenv("FACTORY_DB_PATH") or "factory.db")).resolve()
    session_token = token if token is not None else os.getenv("FACTORY_PANEL_TOKEN") or secrets.token_urlsafe(32)
    if not session_token:
        raise ValueError("O token do painel não pode ser vazio.")
    if enable_background_relay is not None:
        should_run_relay = enable_background_relay
    else:
        should_run_relay = (
            os.getenv("FACTORY_AUTO_RELAY", "1") == "1"
            and not running_under_pytest and not allow_test_host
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
                run_factory_loop(database, office_root=root, sandbox_root=root / "sandbox", stop_event=stop_event),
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
                    await asyncio.wait_for(asyncio.gather(*pending_tasks, return_exceptions=True), timeout=2.0)
                except TimeoutError:
                    pass

    app = FastAPI(
        title="Factory Panel API", default_response_class=_JSON,
        docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan,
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
        app.add_middleware(
            CORSMiddleware, allow_origins=sorted(vite_origins),
            allow_methods=["GET", "PUT", "POST", "PATCH", "DELETE"],
            allow_headers=["X-Factory-Token", "Content-Type"],
        )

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
            return _JSON({}, headers={
                "Access-Control-Allow-Origin": values[0], "Vary": "Origin",
                "Access-Control-Allow-Methods": "GET, PUT, POST, PATCH, DELETE",
                "Access-Control-Allow-Headers": "Content-Type, X-Factory-Token",
            })
        if request.method in _MUTATIONS:
            received = request.headers.getlist("origin")
            referer = not received
            if referer:
                received = request.headers.getlist("referer")
            if received and (len(received) != 1 or not _origin_matches(received[0], origins, referer=referer)):
                return _error(403, "INVALID_ORIGIN", "Invalid Origin")
            if (request.url.path.startswith("/api/workspace/") or request.url.path == "/api/chat/stream"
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
        code = {
            400: "BAD_REQUEST", 401: "UNAUTHORIZED", 403: "FORBIDDEN",
            404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED", 503: "UNAVAILABLE",
        }.get(error.status_code, "HTTP_ERROR")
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
        return _JSON(
            {"user": {"id": "local", "name": "Operador Local", "role": "owner"}, "sessionToken": session_token},
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/settings/workspace")
    def workspace_settings():
        return {
            "workspaceRoot": root.as_posix(), "sandboxDir": "sandbox",
            "protectedPaths": list(_PROTECTED_PATHS), "blockSymlinksAndJunctions": True,
        }

    async def _active_snapshot() -> dict:
        rows, office = await asyncio.gather(
            asyncio.to_thread(_session_rows, database, active_only=True),
            asyncio.to_thread(_office_snapshot, database, root=root),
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
            events(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/office/cycle")
    async def trigger_office_cycle(body: OfficeCycleRequest | None = None, force: bool = True):
        nonlocal manual_cycle_task
        effective_force = body.force if body is not None else force
        ctrl = await asyncio.to_thread(get_office_control, database, root)
        if ctrl["paused"]:
            return {"triggered": False, "status": "paused"}
        if manual_cycle_task is not None and not manual_cycle_task.done():
            return {"triggered": False, "status": "busy"}
        if await asyncio.to_thread(get_active_ticket, database) is not None:
            return {"triggered": False, "status": "busy"}

        async def execute_cycle() -> dict[str, object]:
            try:
                return await run_relay_once(
                    database, office_root=root, sandbox_root=root / "sandbox",
                    force=effective_force, allow_live_study=not (running_under_pytest or allow_test_host),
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

        runs, fallbacks = await asyncio.gather(
            asyncio.to_thread(recent),
            asyncio.to_thread(_fallback_aliases, root, agent["modelAlias"]),
        )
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
            _pending_approval_count, database, sum(row["waitingForInput"] for row in active)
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
            "metrics": {
                "activeAgents": len(active_names), "pendingApprovals": pending_approval_count,
                "totalSkills": len(skills), "memoryEntries": count, "todayCostUsd": cost,
            },
            "recentSessions": recent,
        }

    @app.post("/api/chat/stream")
    async def chat_stream(body: ChatRequest):
        session_id = body.sessionId or secrets.token_urlsafe(18)

        async def events():
            yield _sse({"type": "session", "sessionId": session_id, "agentName": mask_secrets(body.agentName)})
            try:
                source = (
                    chat_runner(session_id, body.agentName, body.message)
                    if chat_runner
                    else _default_chat_events(database, root, session_id, body.agentName, body.message)
                )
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
                yield _sse({"type": "error", "code": "CHAT_UNAVAILABLE", "detail": "Chat execution unavailable"})
            except Exception as error:
                logger.warning("Falha inesperada na execução SSE (%s).", mask_secrets(type(error).__name__))
                yield _sse({"type": "error", "code": "CHAT_UNAVAILABLE", "detail": "Chat execution unavailable"})

        return StreamingResponse(
            events(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/approvals")
    def approvals(status: Literal["pending", "approved", "rejected", "all"] = "pending"):
        if not database.is_file():
            return {"approvals": []}
        with _read_db(database) as conn:
            if "panel_approvals" not in _tables(conn):
                return {"approvals": []}
            query, params = "SELECT * FROM panel_approvals", ()
            if status != "all":
                query += " WHERE status=?"
                params = (status,)
            rows = conn.execute(query + " ORDER BY created_at DESC, id", params).fetchall()
        return {"approvals": [_public_approval(row) for row in rows]}

    @app.post("/api/approvals/reject-pending")
    async def reject_all_pending(body: BatchRejectRequest | None = None):
        comment = body.comment if body and body.comment else "Rejeitado em lote pelo operador."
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
            changed = conn.execute(
                "UPDATE panel_approvals SET status=?, decided_at=?, comment=? WHERE id=? AND status='pending'",
                (decision, decided_at, mask_secrets(body.comment or ""), approval_id),
            ).rowcount
            if not changed:
                raise ApiError(409, "APPROVAL_ALREADY_DECIDED", "Approval already decided")
        try:
            task_run = await run_task(
                database, row["user_id"], row["session_id"], "decide", approved=body.decision == "approve"
            )
        except TaskAlreadyDecidedError as error:
            raise ApiError(409, "APPROVAL_ALREADY_DECIDED", "Approval already decided") from error
        except (TaskNotFoundError, ValueError) as error:
            _rollback_approval(database, approval_id, decision)
            raise ApiError(404, "APPROVAL_NOT_FOUND", "Approval session not found") from error
        except (OSError, sqlite3.Error, RuntimeError, TimeoutError) as error:
            _rollback_approval(database, approval_id, decision)
            logger.warning("Falha ao retomar aprovação (%s).", mask_secrets(type(error).__name__))
            raise ApiError(503, "APPROVAL_RESUME_FAILED", "Approval could not be resumed") from error
        try:
            parsed_payload = json.loads(row["payload_json"] or "{}")
        except (TypeError, ValueError):
            parsed_payload = {}
        payload_dict = parsed_payload if isinstance(parsed_payload, dict) else {}
        target_key = str(payload_dict.get("targetKey") or payload_dict.get("skillName") or "").strip()
        source_task_id = str(payload_dict.get("sourceTaskId") or "").strip()
        title_label = str(payload_dict.get("title") or row["summary"] or approval_id)
        clean_comment = mask_secrets((body.comment or "").strip())

        promotion = None
        quarantine_info = None
        if decision == "approved":
            if payload_dict:
                try:
                    promotion = await asyncio.to_thread(promote_approved_capability, root, database, payload_dict)
                except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
                    logger.warning("Promoção de capacidade falhou (%s).", mask_secrets(type(error).__name__))
                    promotion = {"promoted": False, "error": mask_secrets(str(error))}
            if target_key:
                await asyncio.to_thread(
                    record_target_outcome, database, target_key,
                    target_label=title_label, target_kind=str(payload_dict.get("route") or "skill"),
                    succeeded=True, reason="Aprovado pelo CEO.",
                )
            if source_task_id:
                await asyncio.to_thread(
                    update_manual_panel_task_state, database, source_task_id,
                    status="done", locked_by=None, summary=f"Aprovado pelo CEO: {title_label}",
                )
        else:
            if clean_comment:
                try:
                    await asyncio.to_thread(
                        record_durable_lesson,
                        database,
                        root_cause=f"CEO rejeitou '{title_label[:120]}': {clean_comment[:300]}",
                        fix_applied="Proposta rejeitada pelo CEO no painel.",
                        preventive_rule=f"Respeitar orientação do CEO para {target_key or 'entregas'}: {clean_comment[:240]}",
                        source="ceo_feedback",
                        dedupe_key=f"ceo-reject:{approval_id}",
                    )
                except ValueError:
                    pass
            if body.quarantineHours:
                q_key = target_key or title_label
                try:
                    quarantine_info = await asyncio.to_thread(
                        quarantine_target, database, q_key,
                        target_label=title_label,
                        target_kind=str(payload_dict.get("route") or "skill"),
                        hours=float(body.quarantineHours),
                        reason=clean_comment or "Quarentena 24h aplicada pelo CEO.",
                    )
                except ValueError:
                    quarantine_info = None
            elif target_key:
                await asyncio.to_thread(
                    record_target_outcome, database, target_key,
                    target_label=title_label, target_kind=str(payload_dict.get("route") or "skill"),
                    succeeded=False, reason=clean_comment or "Rejeitado pelo CEO.",
                )
            if source_task_id:
                await asyncio.to_thread(
                    update_manual_panel_task_state, database, source_task_id,
                    status="blocked", locked_by=None, summary=f"Rejeitado pelo CEO: {clean_comment or title_label}",
                )

        result, resumed = decision, task_run is not None
        if task_run is not None:
            stored = json.dumps({"decision": decision, "promotion": promotion}, ensure_ascii=False) if promotion else result
            with closing(_open_wal(database)) as conn, conn:
                conn.execute("UPDATE panel_approvals SET result=? WHERE id=?", (stored, approval_id))
        await asyncio.to_thread(
            mark_approval_resolved_in_office, database, row["session_id"], decision,
            f"Decisão humana ({decision}): {row['summary']}",
        )
        response_payload: dict[str, object] = {
            "id": approval_id, "sessionId": mask_secrets(row["session_id"]),
            "status": decision, "resumed": resumed, "result": result if resumed else None,
        }
        if promotion is not None:
            response_payload["promotion"] = promotion
        if quarantine_info is not None:
            response_payload["quarantine"] = quarantine_info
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
            rows = conn.execute(query + " ORDER BY created_at DESC, id", params).fetchall()
        return {"tasks": [_task_json(row) for row in rows]}

    @app.post("/api/tasks", status_code=201)
    def create_task(body: TaskCreate):
        _ensure_runtime_tables(database)
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        task_id = secrets.token_urlsafe(12)
        with closing(_open_wal(database)) as conn, conn:
            conn.execute(
                """INSERT INTO panel_tasks
                (id,title,description,status,priority,assigned_agent,created_at,updated_at)
                VALUES (?,?,?,'todo',?,?,?,?)""",
                (
                    task_id, mask_secrets(body.title), mask_secrets(body.description), body.priority,
                    mask_secrets(body.assignedAgent) if body.assignedAgent else None, now, now,
                ),
            )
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
        columns = {
            "title": "title", "description": "description", "status": "status",
            "priority": "priority", "assignedAgent": "assigned_agent",
        }
        updates, values = [], []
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

    @app.patch("/api/heartbeats/{name}")
    def update_heartbeat(name: str, body: HeartbeatPatch):
        configured = {item["name"]: item for item in _read_heartbeats(root, database)}.get(name)
        if configured is None:
            raise ApiError(404, "HEARTBEAT_NOT_FOUND", "Heartbeat not found")
        _ensure_runtime_tables(database)
        updated_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with closing(_open_wal(database)) as conn, conn:
            conn.execute(
                """INSERT INTO panel_heartbeats(name,triggered_at,status,last_status,enabled,updated_at)
                   VALUES (?,'','','',?,?)
                   ON CONFLICT(name) DO UPDATE SET
                   enabled=excluded.enabled,updated_at=excluded.updated_at""",
                (name, int(bool(body.enabled)), updated_at),
            )
        updated = next(item for item in _read_heartbeats(root, database) if item["name"] == name)
        return updated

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
            conn.execute(
                """INSERT INTO panel_heartbeats(name,triggered_at,status,last_status,updated_at)
                VALUES (?,?,'queued','queued',?) ON CONFLICT(name) DO UPDATE SET
                triggered_at=excluded.triggered_at,status='queued',last_status='queued',updated_at=excluded.updated_at""",
                (name, triggered, triggered),
            )

        async def execute() -> None:
            from . import scheduler

            status = "completed"
            agent_alias = str(configured.get("agentName") or "").casefold()
            trigger_kind = str(configured.get("trigger") or "").casefold()
            try:
                if name == "backup-diario":
                    await initialize_db(database)
                    backup_dir = database.parent / ".factory-locks" / "backups"
                    await asyncio.to_thread(
                        create_backup,
                        root,
                        backup_dir,
                        db_path=database,
                        keep_last=7,
                        include_env=False,
                    )
                elif name == "estudioso-radar" or agent_alias == "estudioso":
                    radar_res = await run_study_cycle(database, root / "sandbox", interval_seconds=0)
                    if getattr(radar_res, "circuit_open", False):
                        status = "failed"
                elif name == "approval-resume" or trigger_kind == "approval_decision":
                    rec = await recover_pending(database)
                    if rec.get("failed", 0) > 0:
                        status = "failed"
                elif name in {"pesquisa-manual", "triage-inbox", "mention-reviewer"} or agent_alias in {
                    "research", "pesquisador", "triage", "triagem", "reviewer", "revisor",
                }:
                    outcome = await run_relay_once(
                        database,
                        office_root=root,
                        sandbox_root=root / "sandbox",
                        force=True,
                        allow_live_study=not (running_under_pytest or allow_test_host),
                    )
                    if outcome.get("status") == "error":
                        status = "failed"
                    elif outcome.get("status") == "paused":
                        status = "paused"
                else:
                    await scheduler.run_cycle(database, office_root=root)
            except (OSError, sqlite3.Error, RuntimeError, ValueError, TimeoutError) as error:
                status = "failed"
                logger.warning("Heartbeat falhou (%s).", mask_secrets(type(error).__name__))
            finally:
                finished_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                with closing(_open_wal(database)) as conn, conn:
                    conn.execute(
                        "UPDATE panel_heartbeats SET status=?,last_status=?,updated_at=? WHERE name=?",
                        (status, status, finished_at, name),
                    )

        asyncio.create_task(execute(), name=f"heartbeat:{name}")
        return {"name": mask_secrets(name), "triggered": True, "status": "queued", "triggeredAt": triggered}

    register_workspace_routes(app, root)
    register_catalog_routes(app, root, database)
    register_usage_routes(app, database, cooldown_checker=lambda alias: alias_cooldown_active(alias))
    register_control_routes(app, root, database)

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


app = create_app()
