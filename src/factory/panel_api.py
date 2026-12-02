"""API REST e hospedagem local do painel da fábrica."""

from __future__ import annotations

import asyncio
import errno
import hmac
import json
import logging
import ntpath
import os
import re
import secrets
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

import httpx
import yaml
from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from filelock import Timeout
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import FileResponse, JSONResponse

from .benchmark_eval import parse_skill_document
from .ceo_panel import list_pending
from .db import SQLITE_TIMEOUT
from .llm import CODE_MODEL, DEFAULT_LITELLM_BASE_URL, FAST_MODEL, MEDIA_MODEL, TRIAGE_MODEL
from .runner import _task_lock
from .secrets_scanner import mask_secrets
from .telemetry_budget import get_office_activity, open_model_usage
from .workflow import APP_NAME

logger = logging.getLogger(__name__)
_PROTECTED_PATHS = (".env", ".env.*", ".git/", "src/factory/guardrails.py", "AGENTS.md", "*.db*")
_MUTATIONS = {"PUT", "POST", "DELETE"}
_AGENT_NAMES = {
    "triagem": "triage", "triagem_agent": "triage", "triage_agent": "triage",
    "pesquisador": "research", "pesquisador_agent": "research", "research_agent": "research",
    "revisor": "reviewer", "revisor_agent": "reviewer", "reviewer_agent": "reviewer",
    "estudioso_agent": "estudioso", "coder_free_agent": "coder", "coder_agent": "coder",
    "agent_factory": "agent-factory", "approval_workflow": "factory",
}
_CORE_AGENTS = {
    "triage": ("Triagem e roteamento inicial", TRIAGE_MODEL, "holding-triage"),
    "research": ("Pesquisa e verificação de evidências", FAST_MODEL, "holding-research"),
    "estudioso": ("Estudo contínuo e memória", FAST_MODEL, "holding-estudioso"),
    "coder": ("Implementação controlada e testes", CODE_MODEL, "holding-coder"),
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
    if not any(row["task_status"] == "paused" for row in rows):
        return set()
    return {(item["user_id"], item["session_id"]) for item in await list_pending(db_path)}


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


def create_app(
    workspace_root: Path | str | None = None,
    *,
    db_path: Path | str | None = None,
    token: str | None = None,
    allow_test_host: bool = False,
    allow_vite_dev: bool = False,
    port: int = 8080,
    health_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Cria o painel com workspace, banco e sondas injetáveis em testes."""
    root = Path(workspace_root or os.getenv("FACTORY_WORKSPACE_ROOT") or Path.cwd()).resolve()
    database = Path(db_path or os.getenv("FACTORY_DB_PATH") or "factory.db")
    database = (root / database).resolve()
    session_token = token if token is not None else os.getenv("FACTORY_PANEL_TOKEN") or secrets.token_urlsafe(32)
    if not session_token:
        raise ValueError("O token do painel não pode ser vazio.")
    started = time.monotonic()
    app = FastAPI(title="Factory Panel API", default_response_class=_JSON,
                  docs_url=None, redoc_url=None, openapi_url=None)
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
                           allow_methods=["GET", "PUT", "POST", "DELETE"],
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
                                     "Access-Control-Allow-Methods": "GET, PUT, POST, DELETE",
                                     "Access-Control-Allow-Headers": "Content-Type, X-Factory-Token"})
        if request.method in _MUTATIONS:
            received = request.headers.getlist("origin")
            referer = not received
            if referer:
                received = request.headers.getlist("referer")
            if received and (len(received) != 1 or not _origin_matches(received[0], origins, referer=referer)):
                return _error(403, "INVALID_ORIGIN", "Invalid Origin")
            if request.url.path.startswith("/api/workspace/"):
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

    @app.get("/api/agents/active")
    async def active_agents():
        rows = await asyncio.to_thread(_session_rows, database, active_only=True)
        pending = await _pending_sessions(database, rows)
        return {"active": await asyncio.to_thread(_active_runs, database, rows, pending)}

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
        services, active_rows, recent_rows, activity, skills, count, cost = await asyncio.gather(
            _service_health(health_transport),
            asyncio.to_thread(_session_rows, database, active_only=True),
            asyncio.to_thread(_session_rows, database),
            asyncio.to_thread(get_office_activity, database),
            asyncio.to_thread(_list_skills, root),
            asyncio.to_thread(_memory_count, database),
            asyncio.to_thread(_today_cost, database),
        )
        pending = await _pending_sessions(database, active_rows)
        active = await asyncio.to_thread(_active_runs, database, active_rows, pending)
        active_names = {row["agentName"] for row in active if row["status"] == "running"}
        active_names.update(_agent_name(row["agent_name"]) for row in activity if row["status"] == "working")
        recent = await asyncio.to_thread(
            lambda: [_public_session(row, _session_status(database, row, pending)) for row in recent_rows]
        )
        return {
            "status": "ok" if all(service["status"] in {"ok", "disabled"} for service in services.values()) else "degraded",
            "uptimeSeconds": int(time.monotonic() - started), "services": services,
            "metrics": {"activeAgents": len(active_names), "pendingApprovals": sum(row["waitingForInput"] for row in active),
                        "totalSkills": len(skills), "memoryEntries": count, "todayCostUsd": cost},
            "recentSessions": recent,
        }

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
                items.append(_skill_item(root, origin, skill_path, metadata))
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
             "costUsd": row["cost_usd"], "cooldownActive": row["cooldown_until"] > now.isoformat()}
            for row in rows
        ]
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
