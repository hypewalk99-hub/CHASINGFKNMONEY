"""Consultas de estado, saúde dos serviços, Escritório Vivo e eventos ADK."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx
import yaml
from filelock import Timeout

from ..ceo_panel import list_pending
from ..heartbeat_schema import HeartbeatsConfig, load_heartbeats_config
from ..llm import DEFAULT_LITELLM_BASE_URL, resolve_litellm_config_path
from ..runner import _task_lock
from ..secrets_scanner import mask_secrets
from ..telemetry_budget import get_office_activity
from ..workflow import APP_NAME
from .chat_runtime import (
    _build_chat_office_tools,
    _default_chat_events,
    build_chat_specialist_app,
)
from .common import _CORE_AGENTS, _agent_name, _iso_time, _read_db, _tables
from .office_metrics import (
    _SPECIALIST_CHAT_MAP,
    _SPECIALIST_DISPLAY,
    _merge_intervals,
    _office_digest,
    _office_metrics,
    _office_snapshot,
    get_agent_skill_wallet,
)


def _heartbeat_defaults() -> list[dict]:
    return [
        {
            "name": "scheduler-recovery",
            "trigger": "interval",
            "schedule": "every 5 minutes",
            "agentName": "scheduler",
            "enabled": True,
            "maxTurns": 1,
            "timeoutSeconds": 60,
        }
    ]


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
        enabled = item.enabled
        last_run_at = None
        last_status = None
        if previous is not None:
            keys = set(previous.keys())
            if "enabled" in keys and previous["enabled"] is not None:
                enabled = bool(previous["enabled"])
            last_run_at = previous["triggered_at"] or None
            last_status = previous["last_status"] or None
        result.append(
            {
                "name": mask_secrets(item.name),
                "trigger": item.trigger,
                "schedule": item.schedule,
                "agentName": mask_secrets(item.agentName),
                "enabled": enabled,
                "maxTurns": item.maxTurns,
                "timeoutSeconds": item.timeoutSeconds,
                "lastRunAt": last_run_at,
                "lastStatus": last_status,
            }
        )
    return result


def _session_rows(
    db_path: Path, *, active_only: bool = False, agent: str | None = None
) -> list[sqlite3.Row]:
    if not db_path.is_file():
        return []
    with _read_db(db_path) as conn:
        tables = _tables(conn)
        if "sessions" not in tables:
            return []
        if "events" in tables:
            fields = {row[1] for row in conn.execute("PRAGMA table_info(events)")}
            author = (
                "CASE WHEN json_valid(e.event_data) THEN json_extract(e.event_data, '$.author') END"
                if "event_data" in fields
                else "e.author"
            )
            event_scope = "e.app_name=s.app_name AND e.user_id=s.user_id AND e.session_id=s.id"
            latest_author = (
                f"(SELECT {author} FROM events e WHERE {event_scope} "
                f"AND {author} != 'user' ORDER BY e.timestamp DESC, e.id DESC LIMIT 1)"
            )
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
            author_match = (
                f" OR EXISTS (SELECT 1 FROM events e WHERE {event_scope} "
                f"AND panel_agent_name(COALESCE({author}, '')) = ?)"
                if "events" in tables
                else ""
            )
            conditions.append(f"(panel_agent_name(s.app_name) = ?{author_match})")
            params.extend([agent] * (2 if "events" in tables else 1))
        where = "WHERE " + " AND ".join(conditions) if conditions else ""
        limit = "" if active_only else "LIMIT 10"
        return conn.execute(
            f"""
            SELECT s.id, s.user_id, s.app_name, s.create_time, s.update_time,
                   {status} AS task_status, {latest_author} AS author
            FROM sessions s {join} {where}
            ORDER BY s.update_time DESC, s.id {limit}
        """,
            params,
        ).fetchall()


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
    return {
        "sessionId": mask_secrets(row["id"]),
        "userId": mask_secrets(row["user_id"]),
        "status": status,
        "updatedAt": _iso_time(row["update_time"]),
    }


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


def _active_runs(
    db_path: Path, rows: list[sqlite3.Row], pending: set[tuple[str, str]]
) -> list[dict]:
    active = []
    for row in rows:
        status = _session_status(db_path, row, pending)
        if status in {"running", "paused"}:
            active.append(
                {
                    "sessionId": mask_secrets(row["id"]),
                    "agentName": mask_secrets(_agent_name(row["author"] or row["app_name"])),
                    "status": status,
                    "waitingForInput": status == "paused",
                    "startedAt": _iso_time(row["create_time"]),
                    "updatedAt": _iso_time(row["update_time"]),
                }
            )
    return active


def _agent_catalog(db_path: Path, skills: list[dict]) -> dict[str, dict]:
    names = {skill["name"] for skill in skills}
    activity = {_agent_name(row["agent_name"]): row for row in get_office_activity(db_path)}
    agents = {}
    for name, (role, model, skill) in _CORE_AGENTS.items():
        row = activity.get(name, {})
        status = row.get("status", "idle")
        agents[name] = {
            "name": name,
            "role": role,
            "modelAlias": model or mask_secrets(row.get("model_alias", "")),
            "status": "running" if status == "working" else status,
            "skills": [skill] if skill in names else [],
        }
    if db_path.is_file():
        with _read_db(db_path) as conn:
            if "agent_proposals" in _tables(conn):
                for row in conn.execute(
                    "SELECT name, model_alias, description FROM agent_proposals WHERE status='approved' ORDER BY id DESC"
                ):
                    name = _agent_name(row["name"])
                    status = activity.get(name, {}).get("status", "idle")
                    agents.setdefault(
                        name,
                        {
                            "name": mask_secrets(name),
                            "role": mask_secrets(row["description"]),
                            "modelAlias": row["model_alias"],
                            "status": "running" if status == "working" else status,
                            "skills": [name] if name in names else [],
                        },
                    )
    return agents


def _fallback_aliases(root: Path, alias: str) -> list[str]:
    config = resolve_litellm_config_path(root)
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


async def _probe_service(
    client: httpx.AsyncClient,
    configured: str | None,
    endpoint: str,
    *,
    models: bool = False,
    strip: tuple[str, ...] = (),
) -> dict:
    result = {
        "status": "disabled" if configured is None else "offline",
        "url": None,
        "latencyMs": None,
    }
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
                result["models"] = [
                    mask_secrets(entry["name"])
                    for entry in entries
                    if isinstance(entry, dict) and isinstance(entry.get("name"), str)
                ]
    except (TimeoutError, httpx.HTTPError, OSError):
        result.update(status="offline", latencyMs=None)
    except (UnicodeError, ValueError, httpx.InvalidURL):
        result["status"] = "degraded" if result["url"] else "offline"
    return result


async def _service_health(transport: httpx.AsyncBaseTransport | None) -> dict:
    async with httpx.AsyncClient(transport=transport, timeout=0.7, trust_env=False) as client:
        probes = await asyncio.gather(
            _probe_service(
                client,
                os.getenv("LITELLM_BASE_URL") or DEFAULT_LITELLM_BASE_URL,
                "/health/liveliness",
                strip=("/v1",),
            ),
            _probe_service(client, "http://127.0.0.1:11434", "/api/tags", models=True),
            _probe_service(
                client,
                os.getenv("PHOENIX_COLLECTOR_ENDPOINT") or None,
                "/healthz",
                strip=("/v1/traces", "/v1"),
            ),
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

__all__ = [
    "_SPECIALIST_CHAT_MAP",
    "_SPECIALIST_DISPLAY",
    "_active_runs",
    "_agent_catalog",
    "_build_chat_office_tools",
    "_default_chat_events",
    "_fallback_aliases",
    "_heartbeat_defaults",
    "_merge_intervals",
    "_office_digest",
    "_office_metrics",
    "_office_snapshot",
    "_origin_matches",
    "_pending_approval_count",
    "_pending_sessions",
    "_probe_service",
    "_public_session",
    "_read_heartbeats",
    "_running_session",
    "_service_base",
    "_service_health",
    "_session_rows",
    "_session_status",
    "build_chat_specialist_app",
    "get_agent_skill_wallet",
]
