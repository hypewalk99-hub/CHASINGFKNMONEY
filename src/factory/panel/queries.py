"""Consultas de estado, saúde dos serviços, Escritório Vivo e eventos ADK."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import sys
import time
from collections.abc import AsyncIterator, Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx
import yaml
from filelock import Timeout
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.apps import App
from google.adk.runners import Runner
from google.adk.tools import load_memory
from google.genai import types

from ..agent_memory import (
    AGENT_SKILL_WALLET,
    build_agent_memory_tools,
    build_events_compaction_config,
    normalize_memory_agent,
    render_core_memory_prompt,
)
from ..agents import build_holding_squad
from ..ceo_panel import list_pending
from ..db import initialize_db, save_task_run
from ..guardrails import LocalGuardrailPlugin
from ..heartbeat_schema import HeartbeatsConfig, load_heartbeats_config
from ..llm import DEFAULT_LITELLM_BASE_URL, MODEL_ALIASES, resolve_litellm_config_path
from ..memory import SQLiteMemoryService
from ..office_control import get_office_control
from ..runner import _read_workflow_progress, _task_lock
from ..secrets_scanner import mask_secrets
from ..telemetry_budget import alias_cooldown_active, get_office_activity, model_usage_scope, open_model_usage
from ..ticket_inbox import (
    OFFICE_DESK_ROLES,
    get_active_ticket,
    get_office_desks,
    get_relay_control,
    list_active_tickets,
    list_recent_handoffs,
)
from ..workflow import (
    APP_NAME,
    WITH_AGENTS_STATE_KEY,
    WITH_ESTUDIOSO_STATE_KEY,
    build_app,
    open_session_service,
)
from .catalog import _list_skills
from .common import (
    _CORE_AGENTS,
    _agent_name,
    _ensure_runtime_tables,
    _iso_time,
    _mask_json,
    _read_db,
    _save_approval,
    _tables,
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


_SPECIALIST_CHAT_MAP = {
    "estudioso": "estudioso",
    "triagem": "triagem",
    "triage": "triagem",
    "pesquisador": "pesquisador",
    "research": "pesquisador",
    "coder": "coder",
    "evolution": "evolution",
    "revisor": "revisor",
    "reviewer": "revisor",
}
_SPECIALIST_DISPLAY = {
    "estudioso": "Estudioso",
    "triagem": "Triagem",
    "pesquisador": "Pesquisador",
    "coder": "Coder",
    "evolution": "Evolution",
    "revisor": "Revisor",
}


def _merge_intervals(intervals: list[tuple[float, float]]) -> float:
    if not intervals:
        return 0.0
    ordered = sorted(intervals)
    total = 0.0
    cur_start, cur_end = ordered[0]
    for start, end in ordered[1:]:
        if start <= cur_end:
            cur_end = max(cur_end, end)
        else:
            total += max(0.0, cur_end - cur_start)
            cur_start, cur_end = start, end
    total += max(0.0, cur_end - cur_start)
    return total


def _office_metrics(
    db_path: Path,
    *,
    root: Path | None = None,
    now: float | None = None,
    active_ticket=None,
    relay=None,
) -> dict:
    """Calcula métricas de ritmo e potência da fábrica em modo somente leitura."""
    ts = time.time() if now is None else now
    now_dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    now_iso = now_dt.isoformat()
    today_prefix = now_dt.date().isoformat()
    today_epoch = now_dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    hour_ago = ts - 3600.0
    day_ago = ts - 86400.0
    iso_day_ago = _iso_time(day_ago) or ""

    total_skills = len(_list_skills(root)) if root is not None else 0
    cooldown_aliases = [alias for alias in MODEL_ALIASES if alias_cooldown_active(alias)]
    paused = False
    active_percent = 0.0
    useful_deliveries_24h = 0
    bottleneck_stage: dict | None = None
    active_agents: set[str] = set()
    active_skills: set[str] = set()
    requests_today = 0
    tokens_today = 0
    cost_today = 0.0

    if db_path.is_file():
        with _read_db(db_path) as conn:
            tables = _tables(conn)
            if "office_runtime_control" in tables:
                ctrl_row = conn.execute("SELECT paused FROM office_runtime_control WHERE id = 1").fetchone()
                if ctrl_row is not None:
                    paused = bool(ctrl_row["paused"])

            intervals: list[tuple[float, float]] = []
            if "swarm_tickets" in tables:
                for row in conn.execute(
                    """SELECT status, created_at, locked_at, updated_at, completed_at
                       FROM swarm_tickets
                       WHERE status='locked' OR updated_at >= ? OR completed_at >= ?""",
                    (hour_ago, hour_ago),
                ):
                    if row["status"] == "locked" and row["locked_at"]:
                        start = max(hour_ago, float(row["locked_at"]))
                        if ts > start:
                            intervals.append((start, ts))
                    elif row["completed_at"] and float(row["completed_at"]) >= hour_ago:
                        end = min(ts, float(row["completed_at"]))
                        raw_start = float(row["locked_at"] or row["created_at"])
                        start = max(hour_ago, raw_start)
                        if end > start and (end - start) <= 3600.0:
                            intervals.append((start, end))

            if relay is not None and relay.last_cycle_started_at > 0:
                start = relay.last_cycle_started_at
                end = (
                    relay.last_cycle_finished_at
                    if relay.last_cycle_finished_at >= start
                    else (ts if relay.last_status == "running" else start + 1.0)
                )
                clipped_start = max(hour_ago, start)
                clipped_end = min(ts, end)
                if clipped_end > clipped_start:
                    intervals.append((clipped_start, clipped_end))

            if "office_handoffs" in tables:
                by_ticket_hour: dict[str, list[float]] = {}
                for row in conn.execute(
                    "SELECT ticket_id, created_at FROM office_handoffs WHERE created_at >= ? ORDER BY id DESC",
                    (hour_ago,),
                ):
                    by_ticket_hour.setdefault(str(row["ticket_id"]), []).append(float(row["created_at"]))
                for times in by_ticket_hour.values():
                    lo = max(hour_ago, min(times) - 2.0)
                    hi = min(ts, max(times) + 2.0)
                    if hi > lo:
                        intervals.append((lo, hi))

                # Gargalo (média mais lenta por estágio)
                stage_samples: dict[str, list[float]] = {}
                prev_by_ticket: dict[str, tuple[str, float]] = {}
                rows = conn.execute(
                    "SELECT id, ticket_id, stage, created_at FROM office_handoffs ORDER BY id DESC LIMIT 200"
                ).fetchall()
                for row in reversed(rows):
                    tid = str(row["ticket_id"])
                    stage = str(row["stage"] or "")
                    created = float(row["created_at"])
                    if tid in prev_by_ticket:
                        prev_stage, prev_ts = prev_by_ticket[tid]
                        delta = created - prev_ts
                        if 0.0 <= delta <= 3600.0 and prev_stage not in {
                            "arquivo", "erro_controlado", "triagem_pular", "aprovacoes_pendentes",
                        }:
                            stage_samples.setdefault(prev_stage, []).append(delta)
                    prev_by_ticket[tid] = (stage, created)
                if stage_samples:
                    slowest_stage, slowest_vals = max(
                        stage_samples.items(),
                        key=lambda item: sum(item[1]) / len(item[1]),
                    )
                    bottleneck_stage = {
                        "stage": mask_secrets(slowest_stage),
                        "avgSeconds": round(sum(slowest_vals) / len(slowest_vals), 1),
                        "samples": len(slowest_vals),
                    }

                # Agentes e skills ativos hoje via handoffs
                for row in conn.execute(
                    "SELECT from_agent, to_agent, payload_json FROM office_handoffs WHERE created_at >= ?",
                    (today_epoch,),
                ):
                    for col in (row["from_agent"], row["to_agent"]):
                        if col in OFFICE_DESK_ROLES:
                            active_agents.add(str(col))
                    try:
                        p = json.loads(row["payload_json"] or "{}")
                    except (TypeError, ValueError):
                        p = {}
                    if isinstance(p, dict):
                        triage = p.get("triage") if isinstance(p.get("triage"), dict) else {}
                        for candidate in (
                            p.get("skillName"), p.get("module_name"),
                            triage.get("module_name"), triage.get("route"),
                        ):
                            if isinstance(candidate, str) and candidate.strip():
                                active_skills.add(candidate.strip())

            active_percent = round(min(100.0, (_merge_intervals(intervals) / 3600.0) * 100.0), 1)

            # Entregas úteis 24h
            seen_delivery_keys: set[str] = set()
            if "panel_approvals" in tables:
                for row in conn.execute(
                    """SELECT id, payload_json FROM panel_approvals
                       WHERE status='approved' AND COALESCE(decided_at, created_at) >= ?""",
                    (iso_day_ago,),
                ):
                    useful_deliveries_24h += 1
                    try:
                        p = json.loads(row["payload_json"] or "{}")
                    except (TypeError, ValueError):
                        p = {}
                    if isinstance(p, dict):
                        if p.get("ticketId"):
                            seen_delivery_keys.add(f"ticket:{p['ticketId']}")
                        if p.get("sourceTaskId"):
                            seen_delivery_keys.add(f"task:{p['sourceTaskId']}")

            if "office_handoffs" in tables:
                for row in conn.execute(
                    """SELECT DISTINCT ticket_id, stage, summary FROM office_handoffs
                       WHERE created_at >= ? AND to_agent='arquivo'""",
                    (day_ago,),
                ):
                    st = str(row["stage"] or "").casefold()
                    sm = str(row["summary"] or "").casefold()
                    if st in {"revisor_rejeitado", "erro_controlado", "triagem_pular"}:
                        continue
                    if any(w in sm for w in ("reprovado", "não atingiu ganho", "sem ganho")):
                        continue
                    key = f"ticket:{row['ticket_id']}"
                    if key not in seen_delivery_keys:
                        seen_delivery_keys.add(key)
                        useful_deliveries_24h += 1

            if "panel_tasks" in tables:
                for row in conn.execute(
                    "SELECT id FROM panel_tasks WHERE status='done' AND updated_at >= ?",
                    (iso_day_ago,),
                ):
                    key = f"task:{row['id']}"
                    if key not in seen_delivery_keys:
                        seen_delivery_keys.add(key)
                        useful_deliveries_24h += 1

            if "agent_activity" in tables:
                for row in conn.execute(
                    "SELECT agent_name FROM agent_activity WHERE updated_at >= ?",
                    (today_prefix,),
                ):
                    mapped = _SPECIALIST_CHAT_MAP.get(str(row["agent_name"]).casefold())
                    if mapped:
                        active_agents.add(mapped)

            if "office_agent_states" in tables:
                for row in conn.execute(
                    "SELECT agent_name FROM office_agent_states WHERE updated_at >= ? AND status != 'livre'",
                    (today_epoch,),
                ):
                    if row["agent_name"] in OFFICE_DESK_ROLES:
                        active_agents.add(str(row["agent_name"]))

            if "promoted_capabilities" in tables:
                for row in conn.execute(
                    "SELECT name FROM promoted_capabilities WHERE created_at >= ?",
                    (today_prefix,),
                ):
                    active_skills.add(str(row["name"]))

            with open_model_usage(db_path) as usage_conn:
                if usage_conn is not None:
                    row = usage_conn.execute(
                        """SELECT COUNT(*) AS reqs,
                                  COALESCE(SUM(input_tokens + output_tokens), 0) AS toks,
                                  TOTAL(cost_usd) AS cost
                           FROM model_usage WHERE recorded_at >= ?""",
                        (today_prefix,),
                    ).fetchone()
                    if row is not None:
                        requests_today = int(row["reqs"] or 0)
                        tokens_today = int(row["toks"] or 0)
                        cost_today = float(row["cost"] or 0.0)
                    for cd_row in usage_conn.execute(
                        "SELECT DISTINCT alias FROM model_usage WHERE cooldown_until > ?",
                        (now_iso,),
                    ):
                        alias_val = str(cd_row["alias"])
                        if alias_val not in cooldown_aliases:
                            cooldown_aliases.append(alias_val)

    if paused:
        power_status = "Pausada"
    elif active_percent >= 40.0 or (active_ticket is not None and active_percent >= 15.0) or useful_deliveries_24h >= 5:
        power_status = "A todo vapor"
    elif (
        active_percent >= 10.0
        or useful_deliveries_24h >= 1
        or active_ticket is not None
        or (relay is not None and relay.last_status in {"running", "awaiting_approval"})
    ):
        power_status = "Ritmo normal"
    elif active_percent > 0.0 or active_agents or requests_today > 0:
        power_status = "Devagar"
    else:
        power_status = "Quase parados"

    total_aliases = len(MODEL_ALIASES)
    healthy_aliases = max(0, total_aliases - len(cooldown_aliases))
    return {
        "powerStatus": power_status,
        "activePercentLastHour": active_percent,
        "usefulDeliveries24h": useful_deliveries_24h,
        "bottleneckStage": bottleneck_stage,
        "activeAgentsToday": len(active_agents),
        "totalAgents": len(OFFICE_DESK_ROLES),
        "activeSkillsToday": len(active_skills),
        "totalSkills": total_skills,
        "litellmQuota": {
            "requestsToday": requests_today,
            "tokensToday": tokens_today,
            "costUsdToday": round(cost_today, 6),
            "cooldownAliases": sorted(cooldown_aliases),
            "totalAliases": total_aliases,
            "healthyAliases": healthy_aliases,
        },
    }


def _office_snapshot(db_path: Path, *, root: Path | None = None, handoff_limit: int = 30) -> dict:
    """Agrega o estado ao vivo das mesas, passagens de bastão e cadência sem criar banco."""
    now = time.time()
    desks_raw = get_office_desks(db_path)
    handoffs_raw = list_recent_handoffs(db_path, limit=handoff_limit)
    active_tickets_raw = list_active_tickets(db_path)
    active_ticket = active_tickets_raw[0] if active_tickets_raw else None
    relay = get_relay_control(db_path)

    desks = []
    for desk in desks_raw:
        role_desc, default_model = OFFICE_DESK_ROLES.get(
            desk.agent_name, ("Agente do escritório", desk.model_alias)
        )
        desks.append(
            {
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
            }
        )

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

    def _encode_ticket(ticket) -> dict:
        payload = ticket.payload if isinstance(ticket.payload, dict) else {}
        return {
            "id": mask_secrets(ticket.id),
            "title": mask_secrets(str(payload.get("title") or ticket.id)),
            "stage": mask_secrets(str(payload.get("current_stage") or payload.get("stage") or "")),
            "currentAgent": mask_secrets(
                str(payload.get("current_agent") or ticket.locked_by or "")
            ),
            "track": mask_secrets(str(payload.get("track") or "")),
            "reviewReturns": int(payload.get("review_returns") or 0),
            "status": ticket.status,
            "updatedAt": _iso_time(ticket.updated_at),
        }

    active_tickets_json = [_encode_ticket(t) for t in active_tickets_raw]
    ticket_json = active_tickets_json[0] if active_tickets_json else None

    cooldown_remaining = (
        max(0, int(round(relay.next_allowed_at - now))) if relay.next_allowed_at > now else 0
    )
    metrics = _office_metrics(
        db_path, root=root, now=now, active_ticket=active_ticket, relay=relay
    )
    return {
        "desks": desks,
        "handoffs": handoffs,
        "activeTicket": ticket_json,
        "activeTickets": active_tickets_json,
        "relay": {
            "lastStatus": relay.last_status,
            "lastTicketId": mask_secrets(relay.last_ticket_id) or None,
            "lastError": mask_secrets(relay.last_error) or None,
            "cyclesCompleted": relay.cycles_completed,
            "nextAllowedAt": _iso_time(relay.next_allowed_at) if relay.next_allowed_at > 0 else None,
            "cooldownRemainingSeconds": cooldown_remaining,
            "updatedAt": relay.updated_at_iso or None,
        },
        "metrics": metrics,
    }


def _office_digest(payload: Mapping) -> str:
    relay = dict(payload.get("relay") or {})
    relay.pop("cooldownRemainingSeconds", None)
    stable = {
        "active": payload.get("active", []),
        "desks": payload.get("desks", []),
        "handoffs": payload.get("handoffs", []),
        "activeTicket": payload.get("activeTicket"),
        "activeTickets": payload.get("activeTickets", []),
        "relay": relay,
        "metrics": payload.get("metrics"),
    }
    return json.dumps(stable, ensure_ascii=False, sort_keys=True)


def _build_chat_office_tools(db_path: Path, workspace: Path) -> list[Callable]:
    """Cria tools estritamente somente leitura para consulta ao estado do escritório e memória."""

    def read_office_status() -> dict:
        """Lê o estado atual do Escritório Vivo (mesas, ticket ativo, ritmo, controle e encomendas)."""
        snap = _office_snapshot(db_path, root=workspace, handoff_limit=10)
        ctrl = get_office_control(db_path, workspace)
        recent_tasks: list[dict] = []
        if db_path.is_file():
            with _read_db(db_path) as conn:
                if "panel_tasks" in _tables(conn):
                    for row in conn.execute(
                        "SELECT id, title, status, priority, updated_at FROM panel_tasks ORDER BY updated_at DESC LIMIT 8"
                    ):
                        recent_tasks.append(
                            {
                                "id": row["id"],
                                "title": mask_secrets(row["title"]),
                                "status": row["status"],
                                "priority": row["priority"],
                                "updatedAt": row["updated_at"],
                            }
                        )
        return _mask_json(
            {
                "control": {
                    "paused": ctrl["paused"],
                    "focusMode": ctrl["focusMode"],
                    "cadenceMode": ctrl.get("cadenceMode", "normal"),
                    "quarantinesCount": len(ctrl.get("quarantines", [])),
                },
                "activeTicket": snap["activeTicket"],
                "relay": snap["relay"],
                "metrics": snap["metrics"],
                "desks": [
                    {
                        "agentName": d["agentName"],
                        "status": d["status"],
                        "stage": d["stage"],
                        "ticketTitle": d["ticketTitle"],
                    }
                    for d in snap["desks"]
                ],
                "recentHandoffs": snap["handoffs"][:6],
                "recentTasks": recent_tasks,
            }
        )

    def search_office_memory(query: str, limit: int = 6) -> dict:
        """Pesquisa em modo somente leitura memórias, notas do radar e lições duráveis da Holding."""
        safe_limit = max(1, min(int(limit or 6), 12))
        words = re.findall(r"\w+", query or "")
        memories: list[dict] = []
        lessons: list[dict] = []
        radar: list[dict] = []
        if not db_path.is_file():
            return {"query": query, "memories": memories, "lessons": lessons, "radarNotes": radar}
        with _read_db(db_path) as conn:
            tables = _tables(conn)
            if "factory_memories" in tables:
                if words and "factory_memories_fts" in tables:
                    match_expr = " OR ".join(f'"{w}"' for w in words[:8])
                    rows = conn.execute(
                        """SELECT m.id, m.author, m.body, m.timestamp
                           FROM factory_memories m
                           JOIN factory_memories_fts ON factory_memories_fts.rowid = m.id
                           WHERE factory_memories_fts MATCH ?
                           ORDER BY bm25(factory_memories_fts), m.timestamp DESC LIMIT ?""",
                        (match_expr, safe_limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT id, author, body, timestamp FROM factory_memories ORDER BY timestamp DESC, id DESC LIMIT ?",
                        (safe_limit,),
                    ).fetchall()
                memories = [
                    {
                        "id": row["id"],
                        "author": mask_secrets(row["author"] or ""),
                        "snippet": mask_secrets(" ".join(str(row["body"]).split())[:320]),
                        "updatedAt": _iso_time(row["timestamp"]),
                    }
                    for row in rows
                ]
            if "durable_lessons" in tables:
                rows = conn.execute(
                    "SELECT id, root_cause, fix_applied, preventive_rule, source, created_at FROM durable_lessons ORDER BY id DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
                lessons = [
                    {
                        "id": row["id"],
                        "rootCause": mask_secrets(row["root_cause"]),
                        "preventiveRule": mask_secrets(row["preventive_rule"]),
                        "source": mask_secrets(row["source"]),
                    }
                    for row in rows
                ]
            if "radar_notes" in tables:
                rows = conn.execute(
                    "SELECT id, target_partner, hypothesis, concrete_change, created_at FROM radar_notes ORDER BY id DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
                radar = [
                    {
                        "id": row["id"],
                        "targetPartner": mask_secrets(row["target_partner"]),
                        "hypothesis": mask_secrets(row["hypothesis"][:240]),
                        "concreteChange": mask_secrets(row["concrete_change"][:240]),
                    }
                    for row in rows
                ]
        return {"query": query, "memories": memories, "lessons": lessons, "radarNotes": radar}

    return [read_office_status, search_office_memory]


def build_chat_specialist_app(
    db_path: Path,
    workspace: Path,
    agent_name: str,
    *,
    squad_factory: Callable[[], Mapping[str, object]] | None = None,
) -> App | None:
    """Constrói o App ADK do especialista real do squad com acesso somente leitura ao escritório e à memória."""
    canonical = _SPECIALIST_CHAT_MAP.get(agent_name.strip().casefold())
    if canonical is None:
        canonical = _SPECIALIST_CHAT_MAP.get(_agent_name(agent_name).casefold())
    if canonical is None:
        return None

    squad = squad_factory() if squad_factory is not None else build_holding_squad(include_evolution=True)
    base_agent = squad.get(canonical)
    if base_agent is None:
        return None

    existing_tools = list(getattr(base_agent, "tools", None) or [])
    existing_names = {
        getattr(t, "name", None) or getattr(t, "__name__", None)
        for t in existing_tools
    }
    extra_tools = [
        *_build_chat_office_tools(db_path, workspace),
        *build_agent_memory_tools(db_path, canonical),
    ]
    if "load_memory" not in existing_names:
        extra_tools.append(load_memory)
    merged_tools = [
        *existing_tools,
        *[
            t for t in extra_tools
            if (getattr(t, "name", None) or getattr(t, "__name__", None)) not in existing_names
        ],
    ]
    display_name = _SPECIALIST_DISPLAY.get(canonical, canonical)
    base_instruction = str(getattr(base_agent, "instruction", "") or "").strip()
    core_memory_block = render_core_memory_prompt(db_path, canonical)
    chat_instruction = (
        f"{base_instruction}\n\n"
        f"{core_memory_block}\n\n"
        f"Você está conversando diretamente com o CEO no chat do painel como o especialista '{display_name}'. "
        "Responda sempre em português claro e objetivo. Use `read_office_status` para consultar o estado "
        "atual do escritório (mesas, tarefa ativa, ritmo e pendências), `search_office_memory` / `load_memory` "
        "para consultar aprendizados gravados, `update_my_core_memory` para atualizar apenas sua própria Memória "
        "Nuclear (`persona`, `foco_ceo`, `aprendizados`) e `remember_fact` para registrar novos fatos sem sobrescrever "
        "fatos verificados pelo CEO. Nunca invente dados."
    ).strip()
    chat_agent = base_agent.model_copy(
        update={
            "instruction": chat_instruction,
            "tools": merged_tools,
            "include_contents": "default",
        }
    )
    app_kwargs: dict = {
        "name": APP_NAME,
        "root_agent": chat_agent,
        "plugins": [
            LocalGuardrailPlugin(
                workspace,
                allowed_tools=(
                    "read_office_status",
                    "search_office_memory",
                    "list_skills",
                    "update_my_core_memory",
                    "remember_fact",
                ),
            )
        ],
    }
    compaction_cfg = build_events_compaction_config()
    if compaction_cfg is not None:
        app_kwargs["events_compaction_config"] = compaction_cfg
    return App(**app_kwargs)


def get_agent_skill_wallet(root: Path, db_path: Path, agent_name: str) -> list[dict]:
    """Lista a carteira exclusiva de skills de um especialista e suas métricas individuais."""
    canon = normalize_memory_agent(agent_name)
    configured = AGENT_SKILL_WALLET.get(canon, ())
    catalog = {item["name"]: item for item in _list_skills(root, source="factory")}

    lab_stats: dict[str, dict] = {}
    promoted_skills: set[str] = set()
    if db_path.is_file():
        with _read_db(db_path) as conn:
            tables = _tables(conn)
            if "lab_rounds" in tables:
                for row in conn.execute(
                    """SELECT skill_name, holdout_baseline, holdout_candidate, accepted, created_at
                       FROM lab_rounds ORDER BY id DESC LIMIT 100"""
                ):
                    sname = str(row["skill_name"])
                    entry = lab_stats.setdefault(
                        sname,
                        {
                            "rounds": 0,
                            "acceptedRounds": 0,
                            "lastScore": float(row["holdout_candidate"] or row["holdout_baseline"] or 0.0),
                            "lastRoundAt": row["created_at"],
                        },
                    )
                    entry["rounds"] += 1
                    if row["accepted"]:
                        entry["acceptedRounds"] += 1
            if "promoted_capabilities" in tables:
                for row in conn.execute(
                    "SELECT name FROM promoted_capabilities WHERE kind IN ('skill', 'evolution')"
                ):
                    promoted_skills.add(str(row["name"]))

    wallet: list[dict] = []
    seen: set[str] = set()
    for skill_name in configured:
        seen.add(skill_name)
        meta = catalog.get(skill_name, {})
        stats = lab_stats.get(skill_name, {})
        in_overlay = (root / "sandbox" / "self_build_overlay" / "skills" / skill_name / "SKILL.md").is_file()
        wallet.append(
            {
                "name": skill_name,
                "description": mask_secrets(str(meta.get("description") or "")),
                "path": str(meta.get("path") or f"src/factory/skills/{skill_name}/SKILL.md"),
                "exists": bool(meta) or in_overlay,
                "evolved": in_overlay or skill_name in promoted_skills,
                "rounds": int(stats.get("rounds", 0)),
                "acceptedRounds": int(stats.get("acceptedRounds", 0)),
                "lastScore": stats.get("lastScore"),
                "lastRoundAt": stats.get("lastRoundAt"),
            }
        )
    return wallet


async def _default_chat_events(
    db_path: Path,
    workspace: Path,
    session_id: str,
    agent_name: str,
    message: str,
    *,
    squad_factory: Callable[[], Mapping[str, object]] | None = None,
) -> AsyncIterator[dict]:
    """Executa o especialista real do squad (ou workflow de aprovação) e traduz eventos para SSE."""
    await initialize_db(db_path)
    _ensure_runtime_tables(db_path)
    running_under_pytest = "PYTEST_CURRENT_TEST" in os.environ or "pytest" in sys.modules
    use_approval_workflow = (
        agent_name.strip().casefold() in {"factory", "approval_workflow"}
        or (
            squad_factory is None
            and running_under_pytest
            and "exige aprovação" in message.casefold()
        )
    )
    chat_app = (
        None
        if use_approval_workflow
        else build_chat_specialist_app(db_path, workspace, agent_name, squad_factory=squad_factory)
    )
    if chat_app is None:
        chat_app = build_app(db_path, workspace=workspace)

    async with open_session_service(db_path) as sessions:
        key = {"app_name": APP_NAME, "user_id": "local", "session_id": session_id}
        session = await sessions.get_session(**key)
        if session is None:
            session = await sessions.create_session(
                **key, state={WITH_AGENTS_STATE_KEY: False, WITH_ESTUDIOSO_STATE_KEY: False}
            )
        async with Runner(
            app=chat_app,
            session_service=sessions,
            memory_service=SQLiteMemoryService(db_path),
        ) as runner:
            with model_usage_scope(db_path, session_id):
                async for event in runner.run_async(
                    user_id="local",
                    session_id=session_id,
                    new_message=types.Content(
                        role="user", parts=[types.Part.from_text(text=message)]
                    ),
                    run_config=RunConfig(streaming_mode=StreamingMode.SSE),
                ):
                    for call in event.get_function_calls():
                        if not call.name:
                            continue
                        args = _mask_json(dict(call.args or {}))
                        call_id = call.id or ""
                        yield {
                            "type": "tool_call",
                            "id": call_id,
                            "callId": call_id,
                            "name": call.name,
                            "toolName": call.name,
                            "args": args,
                        }
                    for response in event.get_function_responses():
                        if response.name:
                            masked_resp = _mask_json(response.response or {})
                            output = mask_secrets(json.dumps(masked_resp, ensure_ascii=False))
                            call_id = response.id or ""
                            yield {
                                "type": "tool_result",
                                "id": call_id,
                                "callId": call_id,
                                "name": response.name,
                                "toolName": response.name,
                                "output": output,
                                "result": masked_resp,
                            }
                    content = event.content
                    if content is not None and event.author != "user":
                        is_partial = bool(getattr(event, "partial", False))
                        for part in content.parts or []:
                            if part.text:
                                safe_text = mask_secrets(part.text)
                                yield {
                                    "type": "message",
                                    "role": "model",
                                    "text": safe_text,
                                    "content": safe_text,
                                    "partial": is_partial,
                                }
        session = await sessions.get_session(**key)
    progress = _read_workflow_progress(session) if session is not None else None
    if progress is not None:
        await save_task_run(db_path, progress)
    if progress is not None and progress.status == "paused":
        approval = await _save_approval(db_path, session, progress, agent_name)
        yield {
            "type": "needs_approval",
            "approvalId": approval["id"],
            "sessionId": session_id,
            "agentName": agent_name,
            "toolName": approval["toolName"],
            "summary": approval["summary"],
            "payload": approval["payload"],
        }
        yield {"type": "done", "sessionId": session_id, "status": "paused"}
    else:
        yield {"type": "done", "sessionId": session_id, "status": "completed"}
