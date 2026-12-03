"""Watchdog de tarefas delegadas paradas com stop_fingerprint anti-spam."""

from __future__ import annotations

import hashlib
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import SQLITE_TIMEOUT
from .panel.common import _ensure_runtime_tables
from .secrets_scanner import mask_secrets

WATCHDOG_SCHEMA = """
CREATE TABLE IF NOT EXISTS office_task_watchdogs (
    task_id TEXT PRIMARY KEY,
    dedupe_key TEXT NOT NULL UNIQUE,
    stop_fingerprint TEXT NOT NULL,
    assigned_agent TEXT NOT NULL DEFAULT '',
    action_taken TEXT NOT NULL DEFAULT 'requeued_wakeup',
    trigger_count INTEGER NOT NULL DEFAULT 1,
    last_triggered_at REAL NOT NULL,
    last_triggered_at_iso TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS office_stall_heal_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    agent_name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK(status IN ('healthy', 'stalled', 'healed')),
    evidence_age_ms INTEGER NOT NULL DEFAULT 0,
    lock_age_ms INTEGER NOT NULL DEFAULT 0,
    action_taken TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    created_at_iso TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stall_heal_created
    ON office_stall_heal_audit(created_at DESC, id DESC);
"""


def _iso_from_epoch(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso_epoch(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _open_wal(db_path: Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _ensure_runtime_tables(path)
    conn = sqlite3.connect(path, timeout=max(float(SQLITE_TIMEOUT), 30.0))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(WATCHDOG_SCHEMA)
    return conn


def compute_stop_fingerprint(
    task_id: str,
    status: str,
    assigned_agent: str,
    locked_by: str | None,
    updated_at: str,
) -> str:
    """Gera impressão determinística do estado parado para impedir recuperações duplicadas."""
    raw = f"{task_id}|{status}|{assigned_agent}|{locked_by or ''}|{updated_at}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def scan_stalled_delegated_tasks(
    db_path: Path,
    *,
    stall_seconds: float = 300.0,
    grace_seconds: float = 60.0,
    now: float | None = None,
) -> dict[str, Any]:
    """Detecta tarefas delegadas paradas sem run ativo e recupera 1x por stop_fingerprint."""
    path = Path(db_path)
    if not path.is_file():
        return {"checked": 0, "recovered": [], "alreadyReviewed": 0, "liveSkipped": 0}

    ts = time.time() if now is None else float(now)
    iso = _iso_from_epoch(ts)

    from .living_dispatch import ensure_dispatch_tables, enqueue_agent_wakeup

    with closing(ensure_dispatch_tables(path)) as conn:
        conn.close()

    candidates: list[sqlite3.Row] = []
    active_task_ids: set[str] = set()
    active_agent_tasks: set[tuple[str, str]] = set()
    existing_wd: dict[str, str] = {}

    with closing(_open_wal(path)) as conn:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "panel_tasks" not in tables:
            return {"checked": 0, "recovered": [], "alreadyReviewed": 0, "liveSkipped": 0}

        if "office_delegations" in tables:
            candidates = conn.execute(
                """SELECT * FROM panel_tasks
                   WHERE status IN ('todo', 'in_progress', 'blocked')
                     AND (id LIKE 'del-%' OR id IN (SELECT task_id FROM office_delegations))
                   ORDER BY created_at ASC"""
            ).fetchall()
        else:
            candidates = conn.execute(
                """SELECT * FROM panel_tasks
                   WHERE status IN ('todo', 'in_progress', 'blocked')
                     AND id LIKE 'del-%'
                   ORDER BY created_at ASC"""
            ).fetchall()

        if "agent_wakeups" in tables:
            for row in conn.execute(
                "SELECT agent_name, task_id FROM agent_wakeups WHERE status IN ('queued', 'running')"
            ).fetchall():
                tid = str(row["task_id"] or "").strip()
                ag = str(row["agent_name"] or "").strip()
                if tid:
                    active_task_ids.add(tid)
                if ag and tid:
                    active_agent_tasks.add((ag, tid))

        for row in conn.execute("SELECT task_id, stop_fingerprint FROM office_task_watchdogs").fetchall():
            existing_wd[str(row["task_id"])] = str(row["stop_fingerprint"])

    recovered: list[dict[str, Any]] = []
    already_reviewed = 0
    live_skipped = 0

    for row in candidates:
        task_id = str(row["id"])
        status = str(row["status"])
        assigned = str(row["assigned_agent"] or "").strip().casefold()
        locked_by = str(row["locked_by"] or "").strip() or None
        updated_at = str(row["updated_at"] or row["created_at"] or "")
        created_epoch = _parse_iso_epoch(str(row["created_at"] or "")) or ts
        ref_epoch = _parse_iso_epoch(str(row["locked_at"] or updated_at)) or created_epoch

        if not assigned:
            continue
        if task_id in active_task_ids or (assigned, task_id) in active_agent_tasks:
            live_skipped += 1
            continue
        if (ts - created_epoch) < grace_seconds or (ts - ref_epoch) < stall_seconds:
            live_skipped += 1
            continue

        fp = compute_stop_fingerprint(task_id, status, assigned, locked_by, updated_at)
        if existing_wd.get(task_id) == fp:
            already_reviewed += 1
            continue

        new_updated_iso = iso if status in {"in_progress", "blocked"} else updated_at
        new_fp = (
            compute_stop_fingerprint(task_id, "todo", assigned, None, new_updated_iso)
            if status in {"in_progress", "blocked"}
            else fp
        )
        with closing(_open_wal(path)) as conn, conn:
            if status in {"in_progress", "blocked"}:
                conn.execute(
                    """UPDATE panel_tasks
                       SET status = 'todo', locked_by = NULL, locked_at = NULL, updated_at = ?
                       WHERE id = ? AND status = ?""",
                    (new_updated_iso, task_id, status),
                )
            conn.execute(
                """INSERT INTO office_task_watchdogs
                   (task_id, dedupe_key, stop_fingerprint, assigned_agent, action_taken, trigger_count, last_triggered_at, last_triggered_at_iso)
                   VALUES (?, ?, ?, ?, 'requeued_wakeup', 1, ?, ?)
                   ON CONFLICT(task_id) DO UPDATE SET
                       stop_fingerprint = excluded.stop_fingerprint,
                       assigned_agent = excluded.assigned_agent,
                       action_taken = excluded.action_taken,
                       trigger_count = office_task_watchdogs.trigger_count + 1,
                       last_triggered_at = excluded.last_triggered_at,
                       last_triggered_at_iso = excluded.last_triggered_at_iso""",
                (task_id, f"wd:{task_id}", new_fp, assigned, ts, iso),
            )

        wake_res = enqueue_agent_wakeup(
            path,
            assigned,
            task_id=task_id,
            source="watchdog",
            reason=f"Watchdog recuperou tarefa delegada parada: {mask_secrets(str(row['title']))[:120]}",
            payload={"watchdogFingerprint": new_fp, "previousStatus": status},
            now=ts,
        )
        recovered.append(
            {
                "taskId": task_id,
                "assignedAgent": assigned,
                "stopFingerprint": new_fp,
                "wakeup": wake_res,
            }
        )

    return {
        "checked": len(candidates),
        "recovered": recovered,
        "alreadyReviewed": already_reviewed,
        "liveSkipped": live_skipped,
    }


def _collect_run_candidates(
    conn: sqlite3.Connection,
    ts: float,
    *,
    evidence_max_age_ms: int,
    lock_max_age_ms: int,
) -> list[dict[str, Any]]:
    tables = {
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    latest_evidence_by_agent: dict[str, float] = {}
    if "office_handoffs" in tables:
        for row in conn.execute(
            "SELECT from_agent, MAX(created_at) AS ts FROM office_handoffs GROUP BY from_agent"
        ).fetchall():
            if row["ts"] is not None:
                latest_evidence_by_agent[str(row["from_agent"]).casefold()] = float(row["ts"])

    items: list[dict[str, Any]] = []
    if "panel_tasks" in tables:
        rows = conn.execute(
            "SELECT id, assigned_agent, locked_by, locked_at, updated_at, created_at FROM panel_tasks WHERE status = 'in_progress' AND locked_by IS NOT NULL AND locked_by != ''"
        ).fetchall()
        for row in rows:
            agent = str(row["assigned_agent"] or "").strip().casefold()
            lock_ep = _parse_iso_epoch(str(row["locked_at"] or "")) or _parse_iso_epoch(str(row["updated_at"] or "")) or ts
            ev_ep = max(
                _parse_iso_epoch(str(row["updated_at"] or row["created_at"] or "")) or lock_ep,
                latest_evidence_by_agent.get(agent, 0.0),
            )
            lock_age_ms = max(0, int(round((ts - lock_ep) * 1000.0)))
            ev_age_ms = max(0, int(round((ts - ev_ep) * 1000.0)))
            stalled = ev_age_ms > evidence_max_age_ms or lock_age_ms > lock_max_age_ms
            items.append(
                {
                    "targetType": "panel_task",
                    "targetId": str(row["id"]),
                    "agentName": agent,
                    "lockedBy": str(row["locked_by"]),
                    "evidenceAgeMs": ev_age_ms,
                    "lockAgeMs": lock_age_ms,
                    "stalled": stalled,
                    "status": "stalled" if stalled else "healthy",
                }
            )

    if "collaboration_hall_cards" in tables:
        for row in conn.execute(
            "SELECT card_key, locked_by, locked_at, updated_at FROM collaboration_hall_cards WHERE locked_by IS NOT NULL AND locked_by != ''"
        ).fetchall():
            agent = str(row["locked_by"] or "").strip().casefold()
            lock_ep = float(row["locked_at"] or row["updated_at"] or ts)
            ev_ep = max(float(row["updated_at"] or lock_ep), latest_evidence_by_agent.get(agent, 0.0))
            lock_age_ms = max(0, int(round((ts - lock_ep) * 1000.0)))
            ev_age_ms = max(0, int(round((ts - ev_ep) * 1000.0)))
            stalled = ev_age_ms > evidence_max_age_ms or lock_age_ms > lock_max_age_ms
            items.append(
                {
                    "targetType": "hall_card",
                    "targetId": str(row["card_key"]),
                    "agentName": agent,
                    "lockedBy": agent,
                    "evidenceAgeMs": ev_age_ms,
                    "lockAgeMs": lock_age_ms,
                    "stalled": stalled,
                    "status": "stalled" if stalled else "healthy",
                }
            )

    if "office_agent_states" in tables:
        for row in conn.execute(
            "SELECT agent_name, ticket_id, updated_at FROM office_agent_states WHERE status = 'trabalhando'"
        ).fetchall():
            agent = str(row["agent_name"] or "").strip().casefold()
            upd_ep = float(row["updated_at"] or ts)
            ev_ep = max(upd_ep, latest_evidence_by_agent.get(agent, 0.0))
            lock_age_ms = max(0, int(round((ts - upd_ep) * 1000.0)))
            ev_age_ms = max(0, int(round((ts - ev_ep) * 1000.0)))
            stalled = ev_age_ms > evidence_max_age_ms or lock_age_ms > lock_max_age_ms
            items.append(
                {
                    "targetType": "desk_state",
                    "targetId": agent,
                    "agentName": agent,
                    "lockedBy": str(row["ticket_id"] or agent),
                    "evidenceAgeMs": ev_age_ms,
                    "lockAgeMs": lock_age_ms,
                    "stalled": stalled,
                    "status": "stalled" if stalled else "healthy",
                }
            )
    return items


def inspect_stalled_runs(
    db_path: Path,
    *,
    evidence_max_age_seconds: float = 1800.0,
    lock_max_age_seconds: float = 300.0,
    now: float | None = None,
) -> dict[str, Any]:
    """Lê em modo somente leitura o estado de travamentos (`evidenceAgeMs` + `lockAgeMs`) para a UI."""
    path = Path(db_path)
    if not path.is_file():
        return {"status": "healthy", "stalledCount": 0, "healedTodayCount": 0, "recentHeals": [], "runs": []}
    ts = time.time() if now is None else float(now)
    ev_ms = max(1, int(round(evidence_max_age_seconds * 1000.0)))
    lk_ms = max(1, int(round(lock_max_age_seconds * 1000.0)))
    today_prefix = datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=SQLITE_TIMEOUT)
    conn.row_factory = sqlite3.Row
    try:
        candidates = _collect_run_candidates(conn, ts, evidence_max_age_ms=ev_ms, lock_max_age_ms=lk_ms)
        stalled = [c for c in candidates if c["stalled"]]
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        healed_today = 0
        recent_heals: list[dict[str, Any]] = []
        if "office_stall_heal_audit" in tables:
            row_cnt = conn.execute(
                "SELECT COUNT(*) FROM office_stall_heal_audit WHERE status = 'healed' AND created_at_iso >= ?",
                (today_prefix,),
            ).fetchone()
            healed_today = int(row_cnt[0] or 0) if row_cnt is not None else 0
            for hrow in conn.execute(
                "SELECT * FROM office_stall_heal_audit WHERE status = 'healed' ORDER BY id DESC LIMIT 10"
            ).fetchall():
                recent_heals.append(
                    {
                        "targetType": str(hrow["target_type"]),
                        "targetId": mask_secrets(str(hrow["target_id"])),
                        "agentName": mask_secrets(str(hrow["agent_name"])),
                        "status": str(hrow["status"]),
                        "evidenceAgeMs": int(hrow["evidence_age_ms"]),
                        "lockAgeMs": int(hrow["lock_age_ms"]),
                        "actionTaken": mask_secrets(str(hrow["action_taken"])),
                        "createdAt": str(hrow["created_at_iso"]),
                    }
                )
        return {
            "status": "stalled" if stalled else "healthy",
            "stalledCount": len(stalled),
            "healedTodayCount": healed_today,
            "recentHeals": recent_heals,
            "runs": candidates,
        }
    finally:
        conn.close()


def scan_stalled_runs_and_heal(
    db_path: Path,
    *,
    evidence_max_age_seconds: float = 1800.0,
    lock_max_age_seconds: float = 300.0,
    now: float | None = None,
) -> dict[str, Any]:
    """Combina `evidenceAgeMs` + `lockAgeMs`, libera locks órfãos e audita em `office_stall_heal_audit`."""
    path = Path(db_path)
    if not path.is_file():
        return {"status": "healthy", "checked": 0, "stalledCount": 0, "healedCount": 0, "healed": [], "runs": []}
    ts = time.time() if now is None else float(now)
    iso = _iso_from_epoch(ts)
    ev_ms = max(1, int(round(evidence_max_age_seconds * 1000.0)))
    lk_ms = max(1, int(round(lock_max_age_seconds * 1000.0)))

    with closing(_open_wal(path)) as conn, conn:
        candidates = _collect_run_candidates(conn, ts, evidence_max_age_ms=ev_ms, lock_max_age_ms=lk_ms)
        stalled = [c for c in candidates if c["stalled"]]
        healed: list[dict[str, Any]] = []
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        for item in stalled:
            ttype = item["targetType"]
            tid = item["targetId"]
            agent = item["agentName"]
            action = ""
            if ttype == "panel_task":
                cur = conn.execute(
                    "UPDATE panel_tasks SET status = 'todo', locked_by = NULL, locked_at = NULL, updated_at = ? WHERE id = ? AND status = 'in_progress'",
                    (iso, tid),
                )
                if "agent_wakeups" in tables and item.get("lockedBy"):
                    conn.execute(
                        "UPDATE agent_wakeups SET status = 'failed', updated_at_epoch = ?, updated_at = ? WHERE run_id = ? AND status = 'running'",
                        (ts, iso, item["lockedBy"]),
                    )
                action = "released_task_lock" if int(cur.rowcount or 0) > 0 else "checked"
            elif ttype == "hall_card":
                cur = conn.execute(
                    "UPDATE collaboration_hall_cards SET locked_by = NULL, locked_at = NULL, locked_at_iso = '', stage = 'review', updated_at = ?, updated_at_iso = ? WHERE card_key = ? AND locked_by IS NOT NULL",
                    (ts, iso, tid),
                )
                action = "released_hall_lock" if int(cur.rowcount or 0) > 0 else "checked"
            elif ttype == "desk_state":
                cur = conn.execute(
                    "UPDATE office_agent_states SET status = 'livre', ticket_id = '', ticket_title = '', stage = '', updated_at = ?, updated_at_iso = ? WHERE agent_name = ? AND status = 'trabalhando'",
                    (ts, iso, tid),
                )
                action = "reset_desk_to_livre" if int(cur.rowcount or 0) > 0 else "checked"

            if action and action != "checked":
                audit_key = f"heal:{ttype}:{tid}:{int(ts * 1000)}"
                conn.execute(
                    """INSERT OR IGNORE INTO office_stall_heal_audit
                       (dedupe_key, target_type, target_id, agent_name, status, evidence_age_ms, lock_age_ms, action_taken, detail, created_at, created_at_iso)
                       VALUES (?, ?, ?, ?, 'healed', ?, ?, ?, ?, ?, ?)""",
                    (
                        audit_key,
                        ttype,
                        tid,
                        agent,
                        int(item["evidenceAgeMs"]),
                        int(item["lockAgeMs"]),
                        action,
                        f"evidenceAgeMs={item['evidenceAgeMs']} lockAgeMs={item['lockAgeMs']}",
                        ts,
                        iso,
                    ),
                )
                healed.append({**item, "status": "healed", "actionTaken": action, "healedAt": iso})

        return {
            "status": "healed" if healed else ("stalled" if stalled else "healthy"),
            "checked": len(candidates),
            "stalledCount": len(stalled),
            "healedCount": len(healed),
            "healed": healed,
            "runs": candidates,
        }
