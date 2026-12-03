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
