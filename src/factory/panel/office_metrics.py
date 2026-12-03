"""Métricas de ritmo, snapshot do Escritório Vivo e carteira de skills por agente."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

from ..agent_memory import AGENT_SKILL_WALLET, normalize_memory_agent
from ..context_pressure import compute_desks_context_pressure
from ..llm import MODEL_ALIASES
from ..secrets_scanner import mask_secrets
from ..security_trust import get_agent_trust_scores, get_security_posture_summary
from ..task_watchdog import inspect_stalled_runs
from ..telemetry_budget import alias_cooldown_active, open_model_usage
from ..ticket_inbox import (
    OFFICE_DESK_ROLES,
    get_office_desks,
    get_relay_control,
    list_active_tickets,
    list_recent_handoffs,
)
from .catalog import _list_skills
from .common import _iso_time, _read_db, _tables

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


def _parse_iso_epoch(raw: str | None) -> float | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _clip_to_hourly_buckets(
    intervals: list[tuple[float, float]],
    day_start: float,
    buckets: list[float],
) -> None:
    """Distribui intervalos [start, end] pelos 24 baldes horarios a partir de day_start."""
    day_end = day_start + 86400.0
    for start, end in intervals:
        lo = max(day_start, float(start))
        hi = min(day_end, float(end))
        if hi <= lo:
            continue
        first_h = max(0, min(23, int((lo - day_start) // 3600.0)))
        last_h = max(0, min(23, int((hi - day_start - 1e-6) // 3600.0)))
        for h in range(first_h, last_h + 1):
            b_lo = day_start + h * 3600.0
            b_hi = b_lo + 3600.0
            overlap = min(hi, b_hi) - max(lo, b_lo)
            if overlap > 0:
                buckets[h] += overlap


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
    local_day_start = datetime.fromtimestamp(ts).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    hour_ago = ts - 3600.0
    day_ago = ts - 86400.0
    iso_day_ago = _iso_time(day_ago) or ""

    total_skills = len(_list_skills(root)) if root is not None else 0
    cooldown_aliases = [alias for alias in MODEL_ALIASES if alias_cooldown_active(alias)]
    paused = False
    active_percent = 0.0
    useful_deliveries_24h = 0
    wait_wall_ms_today = 0
    active_hour_secs = [0.0] * 24
    waiting_hour_secs = [0.0] * 24
    day_active_intervals: list[tuple[float, float]] = []
    day_wait_intervals: list[tuple[float, float]] = []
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
                        d_start = max(local_day_start, float(row["locked_at"]))
                        if ts > d_start:
                            day_active_intervals.append((d_start, ts))
                    elif row["completed_at"] and float(row["completed_at"]) >= local_day_start:
                        end = min(ts, float(row["completed_at"]))
                        raw_start = float(row["locked_at"] or row["created_at"])
                        d_start = max(local_day_start, raw_start)
                        if end > d_start and (end - d_start) <= 86400.0:
                            day_active_intervals.append((d_start, end))
                        if float(row["completed_at"]) >= hour_ago:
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

            # Gargalo humano (tempo esperando o CEO hoje) e mapa por hora
            if "panel_approvals" in tables:
                for row in conn.execute(
                    "SELECT status, created_at, decided_at FROM panel_approvals WHERE created_at >= ? OR status='pending' OR COALESCE(decided_at, '') >= ?",
                    (iso_day_ago, today_prefix),
                ):
                    c_ep = _parse_iso_epoch(row["created_at"])
                    if c_ep is None:
                        continue
                    d_ep = _parse_iso_epoch(row["decided_at"]) if row["decided_at"] else ts
                    if d_ep is None:
                        d_ep = ts
                    lo = max(local_day_start, c_ep)
                    hi = min(ts, d_ep)
                    if hi > lo:
                        day_wait_intervals.append((lo, hi))
                wait_wall_ms_today = int(round(_merge_intervals(day_wait_intervals) * 1000.0))

            if "office_handoffs" in tables:
                by_ticket_day: dict[str, list[float]] = {}
                for row in conn.execute(
                    "SELECT ticket_id, created_at FROM office_handoffs WHERE created_at >= ?",
                    (local_day_start,),
                ):
                    by_ticket_day.setdefault(str(row["ticket_id"]), []).append(float(row["created_at"]))
                for times in by_ticket_day.values():
                    lo = max(local_day_start, min(times) - 2.0)
                    hi = min(ts, max(times) + 2.0)
                    if hi > lo:
                        day_active_intervals.append((lo, hi))

            _clip_to_hourly_buckets(day_active_intervals, local_day_start, active_hour_secs)
            _clip_to_hourly_buckets(day_wait_intervals, local_day_start, waiting_hour_secs)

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
    stalled_runs = inspect_stalled_runs(db_path, now=ts)
    posture = get_security_posture_summary(db_path, now=ts)
    return {
        "powerStatus": power_status,
        "activePercentLastHour": active_percent,
        "usefulDeliveries24h": useful_deliveries_24h,
        "bottleneckStage": bottleneck_stage,
        "activeAgentsToday": len(active_agents),
        "totalAgents": len(OFFICE_DESK_ROLES),
        "activeSkillsToday": len(active_skills),
        "totalSkills": total_skills,
        "waitWallMsToday": wait_wall_ms_today,
        "stalledRuns": stalled_runs,
        "securityPostureScore": posture["securityPostureScore"],
        "hourlyActivity": [
            {
                "hour": h,
                "activeMinutes": round(active_hour_secs[h] / 60.0, 1),
                "waitingMinutes": round(waiting_hour_secs[h] / 60.0, 1),
            }
            for h in range(24)
        ],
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
    pressure_by_desk, pressure_summary = compute_desks_context_pressure(
        db_path, desks, root=root, now=now
    )
    trust_scores = get_agent_trust_scores(db_path)
    for desk in desks:
        agent_key = desk["agentName"]
        if agent_key in pressure_by_desk:
            desk["contextPressure"] = pressure_by_desk[agent_key]
        desk["trustScore"] = trust_scores.get(agent_key, 1.0)
    metrics["contextPressure"] = pressure_summary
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
