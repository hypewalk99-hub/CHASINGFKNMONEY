"""Dispatch real por mesa com fila `agent_wakeups`, coalescing, admissão de cota e cooldown calmo."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .agent_memory import normalize_memory_agent
from .collaboration_hall import post_hall_message
from .db import SQLITE_TIMEOUT
from .governance_gate import has_pending_review_work
from .living_desk_runner import default_llm_desk_executor
from .llm import CODE_MODEL, FAST_MODEL, MODEL_ALIASES, TRIAGE_MODEL
from .office_control import reset_idle_backoff
from .panel.common import _ensure_runtime_tables, _read_db, _tables
from .run_liveness import classify_run_liveness
from .secrets_scanner import mask_secrets
from .team_roster import TEAM_ROSTER, record_office_event
from .telemetry_budget import alias_cooldown_active, open_model_usage
from .work_products import record_work_product

AUTONOMOUS_COOLDOWN_SECONDS = 300.0  # 5 min sem novidade para não piscar nem gerar spam

AGENT_MODEL_ALIAS: dict[str, str] = {
    "estudioso": FAST_MODEL,
    "triagem": TRIAGE_MODEL,
    "pesquisador": FAST_MODEL,
    "coder": CODE_MODEL,
    "evolution": FAST_MODEL,
    "revisor": FAST_MODEL,
}

LlmDeskExecutor = Callable[[dict[str, Any]], dict[str, Any] | Awaitable[dict[str, Any]]]

DISPATCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_wakeups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    agent_name TEXT NOT NULL,
    task_id TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'assignment',
    reason TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    coalesced_count INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK(status IN ('queued', 'running', 'done', 'failed', 'cancelled')),
    run_id TEXT NOT NULL DEFAULT '',
    created_at_epoch REAL NOT NULL,
    updated_at_epoch REAL NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_wakeups_agent_status
    ON agent_wakeups(agent_name, status, id ASC);

CREATE TABLE IF NOT EXISTS agent_autonomous_cooldown (
    agent_name TEXT PRIMARY KEY,
    last_noop_at_epoch REAL NOT NULL,
    last_outcome TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
"""


def _iso_from_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat().replace("+00:00", "Z")


def ensure_dispatch_tables(db_path: Path) -> sqlite3.Connection:
    """Abre conexão SQLite WAL garantindo `agent_wakeups` e `agent_autonomous_cooldown`."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _ensure_runtime_tables(path)
    conn = sqlite3.connect(path, timeout=max(float(SQLITE_TIMEOUT), 30.0))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(DISPATCH_SCHEMA)
    return conn


def enqueue_agent_wakeup(
    db_path: Path,
    agent_name: str,
    *,
    task_id: str = "",
    source: str = "assignment",
    reason: str = "",
    payload: Mapping[str, Any] | None = None,
    idempotency_key: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Enfileira wakeup para uma mesa fazendo coalescing quando já há aviso pendente."""
    canon = normalize_memory_agent(agent_name)
    ts = time.time() if now is None else float(now)
    iso = _iso_from_ts(ts)
    clean_task = mask_secrets((task_id or "").strip())[:100]
    clean_source = mask_secrets((source or "assignment").strip())[:40] or "assignment"
    clean_reason = mask_secrets(" ".join((reason or "").split()))[:240]
    incoming_payload = dict(payload or {})

    with closing(ensure_dispatch_tables(db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if idempotency_key:
            dup = conn.execute(
                "SELECT id, coalesced_count, status FROM agent_wakeups WHERE dedupe_key = ?",
                (idempotency_key,),
            ).fetchone()
            if dup is not None:
                return {
                    "ok": True,
                    "coalesced": False,
                    "deduplicated": True,
                    "wakeupId": int(dup["id"]),
                    "coalescedCount": int(dup["coalesced_count"]),
                    "status": str(dup["status"]),
                }

        queued = conn.execute(
            "SELECT * FROM agent_wakeups WHERE agent_name = ? AND status = 'queued' ORDER BY id ASC LIMIT 1",
            (canon,),
        ).fetchone()
        if queued is not None:
            try:
                merged = json.loads(str(queued["payload_json"] or "{}"))
            except (TypeError, ValueError):
                merged = {}
            if not isinstance(merged, dict):
                merged = {}
            reasons = list(merged.get("coalescedReasons") or [])
            if clean_reason and clean_reason not in reasons:
                reasons.append(clean_reason)
            task_ids = list(merged.get("coalescedTaskIds") or [])
            if str(queued["task_id"] or "") and queued["task_id"] not in task_ids:
                task_ids.append(str(queued["task_id"]))
            if clean_task and clean_task not in task_ids:
                task_ids.append(clean_task)
            merged.update(incoming_payload)
            if reasons:
                merged["coalescedReasons"] = reasons[-10:]
            if task_ids:
                merged["coalescedTaskIds"] = task_ids[-10:]
            next_count = int(queued["coalesced_count"] or 1) + 1
            next_task = str(queued["task_id"] or "") or clean_task
            next_reason = clean_reason or str(queued["reason"] or "")
            conn.execute(
                """UPDATE agent_wakeups
                   SET task_id = ?, reason = ?, payload_json = ?, coalesced_count = ?,
                       updated_at_epoch = ?, updated_at = ?
                   WHERE id = ?""",
                (next_task, next_reason, json.dumps(merged, ensure_ascii=False), next_count, ts, iso, int(queued["id"])),
            )
            return {
                "ok": True,
                "coalesced": True,
                "wakeupId": int(queued["id"]),
                "coalescedCount": next_count,
                "taskId": next_task,
            }

        eff_key = idempotency_key or f"wake:{canon}:{uuid.uuid4().hex[:16]}"
        cur = conn.execute(
            """INSERT INTO agent_wakeups
               (dedupe_key, agent_name, task_id, source, reason, payload_json, coalesced_count,
                status, run_id, created_at_epoch, updated_at_epoch, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, 1, 'queued', '', ?, ?, ?, ?)""",
            (
                eff_key,
                canon,
                clean_task,
                clean_source,
                clean_reason,
                json.dumps(incoming_payload, ensure_ascii=False),
                ts,
                ts,
                iso,
                iso,
            ),
        )
        wid = int(cur.lastrowid)
    reset_idle_backoff(db_path, now=ts)
    return {"ok": True, "coalesced": False, "wakeupId": wid, "coalescedCount": 1, "taskId": clean_task}


def claim_agent_wakeup(
    db_path: Path,
    agent_name: str,
    run_id: str,
    *,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Checkout atômico de wakeup (ou tarefa `todo` atribuída) vinculado ao `run_id`."""
    canon = normalize_memory_agent(agent_name)
    ts = time.time() if now is None else float(now)
    iso = _iso_from_ts(ts)

    with closing(ensure_dispatch_tables(db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        active = conn.execute(
            "SELECT id, run_id FROM agent_wakeups WHERE agent_name = ? AND status = 'running' LIMIT 1",
            (canon,),
        ).fetchone()
        if active is not None:
            return None

        queued = conn.execute(
            "SELECT * FROM agent_wakeups WHERE agent_name = ? AND status = 'queued' ORDER BY id ASC LIMIT 1",
            (canon,),
        ).fetchone()
        if queued is not None:
            wid = int(queued["id"])
            task_id = str(queued["task_id"] or "").strip()
            if task_id:
                cur_task = conn.execute(
                    """UPDATE panel_tasks
                       SET status = 'in_progress', locked_by = ?, locked_at = ?, updated_at = ?
                       WHERE id = ? AND status IN ('todo', 'in_progress')
                         AND (locked_by IS NULL OR locked_by = '' OR locked_by = ?)""",
                    (run_id, iso, iso, task_id, run_id),
                )
                task_exists = conn.execute("SELECT 1 FROM panel_tasks WHERE id = ?", (task_id,)).fetchone()
                if task_exists is not None and int(cur_task.rowcount or 0) == 0:
                    conn.execute(
                        "UPDATE agent_wakeups SET status = 'cancelled', updated_at_epoch = ?, updated_at = ? WHERE id = ?",
                        (ts, iso, wid),
                    )
                    return None
            cur_wake = conn.execute(
                """UPDATE agent_wakeups
                   SET status = 'running', run_id = ?, updated_at_epoch = ?, updated_at = ?
                   WHERE id = ? AND status = 'queued'""",
                (run_id, ts, iso, wid),
            )
            if int(cur_wake.rowcount or 0) != 1:
                return None
            task_row = (
                conn.execute("SELECT * FROM panel_tasks WHERE id = ?", (task_id,)).fetchone()
                if task_id
                else None
            )
            return {
                "kind": "task" if task_row is not None else "wakeup",
                "wakeupId": wid,
                "runId": run_id,
                "taskId": task_id,
                "taskTitle": str(task_row["title"]) if task_row else str(queued["reason"] or ""),
                "taskDescription": str(task_row["description"]) if task_row else str(queued["reason"] or ""),
                "source": str(queued["source"]),
                "coalescedCount": int(queued["coalesced_count"] or 1),
            }

        pending_task = conn.execute(
            """SELECT * FROM panel_tasks
               WHERE assigned_agent = ? AND status = 'todo'
                 AND (locked_by IS NULL OR locked_by = '')
               ORDER BY CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, created_at ASC
               LIMIT 1""",
            (canon,),
        ).fetchone()
        if pending_task is None:
            return None
        tid = str(pending_task["id"])
        cur_claim = conn.execute(
            """UPDATE panel_tasks
               SET status = 'in_progress', locked_by = ?, locked_at = ?, updated_at = ?
               WHERE id = ? AND status = 'todo' AND (locked_by IS NULL OR locked_by = '')""",
            (run_id, iso, iso, tid),
        )
        if int(cur_claim.rowcount or 0) != 1:
            return None
        conn.execute(
            """INSERT OR IGNORE INTO agent_wakeups
               (dedupe_key, agent_name, task_id, source, reason, payload_json, coalesced_count,
                status, run_id, created_at_epoch, updated_at_epoch, created_at, updated_at)
               VALUES (?, ?, ?, 'task_poll', ?, '{}', 1, 'running', ?, ?, ?, ?, ?)""",
            (f"taskrun:{run_id}", canon, tid, str(pending_task["title"])[:200], run_id, ts, ts, iso, iso),
        )
        return {
            "kind": "task",
            "wakeupId": None,
            "runId": run_id,
            "taskId": tid,
            "taskTitle": str(pending_task["title"]),
            "taskDescription": str(pending_task["description"]),
            "source": "task_poll",
            "coalescedCount": 1,
        }


def complete_agent_wakeup(
    db_path: Path,
    run_id: str,
    *,
    status: str = "done",
    result_summary: str = "",
    unlock_task: bool = False,
    now: float | None = None,
) -> None:
    """Finaliza wakeup `running` e atualiza ou destrava a tarefa vinculada ao `run_id`."""
    ts = time.time() if now is None else float(now)
    iso = _iso_from_ts(ts)
    safe_status = status if status in {"done", "failed", "cancelled"} else "done"
    clean_summary = mask_secrets(" ".join((result_summary or "").split()))[:500]
    with closing(ensure_dispatch_tables(db_path)) as conn, conn:
        row = conn.execute(
            "SELECT task_id FROM agent_wakeups WHERE run_id = ? AND status = 'running' LIMIT 1",
            (run_id,),
        ).fetchone()
        conn.execute(
            """UPDATE agent_wakeups
               SET status = ?, updated_at_epoch = ?, updated_at = ?
               WHERE run_id = ? AND status = 'running'""",
            (safe_status, ts, iso, run_id),
        )
        task_id = str(row["task_id"] or "") if row else ""
        if unlock_task:
            conn.execute(
                """UPDATE panel_tasks
                   SET status = 'todo', locked_by = NULL, locked_at = NULL, updated_at = ?
                   WHERE locked_by = ? AND status = 'in_progress'""",
                (iso, run_id),
            )
        elif safe_status == "done":
            conn.execute(
                """UPDATE panel_tasks
                   SET status = 'done', locked_by = NULL, locked_at = NULL,
                       result_summary = ?, updated_at = ?
                   WHERE locked_by = ? OR (id = ? AND locked_by = ?)""",
                (clean_summary, iso, run_id, task_id, run_id),
            )
        else:
            conn.execute(
                """UPDATE panel_tasks
                   SET locked_by = NULL, locked_at = NULL, result_summary = ?, updated_at = ?
                   WHERE locked_by = ?""",
                (clean_summary, iso, run_id),
            )


def check_quota_admission(
    db_path: Path,
    agent_name: str,
    *,
    window_seconds: float = 900.0,
    max_calls_window: int = 24,
    now: float | None = None,
) -> dict[str, Any]:
    """Admissão preventiva de cota antes de disparar cada mesa para evitar 429 em cascata."""
    canon = normalize_memory_agent(agent_name)
    alias = AGENT_MODEL_ALIAS.get(canon, FAST_MODEL)
    ts = time.time() if now is None else float(now)
    now_iso = _iso_from_ts(ts)
    cutoff_iso = _iso_from_ts(ts - window_seconds)

    cooldown_aliases = [a for a in MODEL_ALIASES if alias_cooldown_active(a)]
    recent_calls = 0
    recent_errors = 0

    path = Path(db_path)
    if path.is_file():
        with open_model_usage(path) as conn:
            if conn is not None:
                for row in conn.execute(
                    "SELECT DISTINCT alias, cooldown_until FROM model_usage WHERE cooldown_until > ?",
                    (now_iso,),
                ).fetchall():
                    a_val = str(row["alias"])
                    if a_val not in cooldown_aliases:
                        cooldown_aliases.append(a_val)
                cnt_row = conn.execute(
                    "SELECT COUNT(*) FROM model_usage WHERE alias = ? AND recorded_at >= ?",
                    (alias, cutoff_iso),
                ).fetchone()
                recent_calls = int(cnt_row[0] or 0) if cnt_row else 0
                cols = {r[1] for r in conn.execute("PRAGMA table_info(model_usage)").fetchall()}
                if "status" in cols:
                    err_row = conn.execute(
                        "SELECT COUNT(*) FROM model_usage WHERE recorded_at >= ? AND status != 'ok'",
                        (cutoff_iso,),
                    ).fetchone()
                    recent_errors = int(err_row[0] or 0) if err_row else 0

    blocked_by_cooldown = alias in cooldown_aliases or bool(cooldown_aliases)
    blocked_by_rate = recent_calls >= max_calls_window or recent_errors >= 3
    allowed = not (blocked_by_cooldown or blocked_by_rate)

    reason = ""
    retry_after = 0
    if blocked_by_cooldown:
        reason = f"Admissão negada preventivamente: cooldown ativo ({', '.join(sorted(cooldown_aliases))})."
        retry_after = 60
    elif blocked_by_rate:
        reason = (
            f"Admissão negada preventivamente: teto recente atingido "
            f"({recent_calls}/{max_calls_window} chamadas, {recent_errors} erros)."
        )
        retry_after = 90

    return {
        "allowed": allowed,
        "agentName": canon,
        "modelAlias": alias,
        "recentCalls": recent_calls,
        "recentErrors": recent_errors,
        "cooldownAliases": sorted(cooldown_aliases),
        "retryAfterSeconds": retry_after,
        "reason": reason,
    }


def is_in_autonomous_cooldown(
    db_path: Path,
    agent_name: str,
    *,
    cooldown_seconds: float = AUTONOMOUS_COOLDOWN_SECONDS,
    now: float | None = None,
) -> tuple[bool, float]:
    """Verifica se a mesa já rodou missão autônoma sem novidade nos últimos 5 min."""
    canon = normalize_memory_agent(agent_name)
    path = Path(db_path)
    if not path.is_file():
        return False, 0.0
    ts = time.time() if now is None else float(now)
    with _read_db(path) as conn:
        if "agent_autonomous_cooldown" not in _tables(conn):
            return False, 0.0
        row = conn.execute(
            "SELECT last_noop_at_epoch FROM agent_autonomous_cooldown WHERE agent_name = ?",
            (canon,),
        ).fetchone()
    if row is None:
        return False, 0.0
    elapsed = ts - float(row["last_noop_at_epoch"] or 0.0)
    if elapsed < cooldown_seconds:
        return True, round(cooldown_seconds - elapsed, 1)
    return False, 0.0


def record_autonomous_cooldown(
    db_path: Path,
    agent_name: str,
    *,
    outcome: str = "noop",
    now: float | None = None,
) -> None:
    """Registra timestamp do último noop autônomo para acalmar ciclos ociosos por 5 min."""
    canon = normalize_memory_agent(agent_name)
    ts = time.time() if now is None else float(now)
    iso = _iso_from_ts(ts)
    with closing(ensure_dispatch_tables(db_path)) as conn, conn:
        conn.execute(
            """INSERT INTO agent_autonomous_cooldown (agent_name, last_noop_at_epoch, last_outcome, updated_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(agent_name) DO UPDATE SET
                   last_noop_at_epoch = excluded.last_noop_at_epoch,
                   last_outcome = excluded.last_outcome,
                   updated_at = excluded.updated_at""",
            (canon, ts, mask_secrets(outcome)[:80], iso),
        )


async def run_desk_dispatch(
    db_path: Path,
    office_root: Path,
    sandbox_root: Path,
    agent_name: str,
    *,
    llm_executor: LlmDeskExecutor | None = None,
    cooldown_seconds: float = AUTONOMOUS_COOLDOWN_SECONDS,
    now: float | None = None,
) -> dict[str, Any]:
    """Executa uma mesa da Equipe Viva com admissão preventiva, checkout atômico, liveness e work_product."""
    canon = normalize_memory_agent(agent_name)
    ts = time.time() if now is None else float(now)
    effective_cooldown = max(AUTONOMOUS_COOLDOWN_SECONDS, float(cooldown_seconds))
    run_id = f"run-{canon}-{uuid.uuid4().hex[:10]}"

    admission = await asyncio.to_thread(check_quota_admission, db_path, canon, now=ts)
    if not admission["allowed"]:
        return {"agent": canon, "status": "quota_deferred", "reason": admission["reason"]}

    claimed = await asyncio.to_thread(claim_agent_wakeup, db_path, canon, run_id, now=ts)
    if claimed is None:
        has_review_work = canon == "revisor" and await asyncio.to_thread(has_pending_review_work, db_path)
        if not has_review_work:
            in_cd, remaining = await asyncio.to_thread(
                is_in_autonomous_cooldown, db_path, canon, cooldown_seconds=effective_cooldown, now=ts
            )
            if in_cd:
                return {"agent": canon, "status": "cooldown", "cooldownRemaining": remaining}

    executor = llm_executor or default_llm_desk_executor
    raw = executor(
        {
            "dbPath": db_path,
            "officeRoot": office_root,
            "sandboxRoot": sandbox_root,
            "agentName": canon,
            "runId": run_id,
            "claimed": claimed,
        }
    )
    out = dict(await raw if asyncio.iscoroutine(raw) else raw)
    evidence = dict(out.get("evidence") or {})
    output_text = str(out.get("outputText") or "")
    liveness = classify_run_liveness(output_text, evidence)

    if not liveness["isComplete"]:
        if claimed is not None:
            await asyncio.to_thread(
                complete_agent_wakeup,
                db_path,
                run_id,
                status="failed",
                result_summary=f"[{liveness['state']}] {liveness['reason']}",
                unlock_task=(liveness["state"] == "planning_only"),
                now=ts,
            )
        else:
            await asyncio.to_thread(record_autonomous_cooldown, db_path, canon, outcome=liveness["state"], now=ts)
        return {
            "agent": canon,
            "status": liveness["state"],
            "liveness": liveness,
            "taskId": claimed["taskId"] if claimed else "",
        }

    is_novel = bool(out.get("novelty")) or liveness["hasEvidence"] or claimed is not None
    if claimed is None and not is_novel:
        await asyncio.to_thread(record_autonomous_cooldown, db_path, canon, outcome="noop", now=ts)
        return {"agent": canon, "status": "noop", "liveness": liveness}
    if claimed is None:
        await asyncio.to_thread(record_autonomous_cooldown, db_path, canon, outcome="autonomous_ok", now=ts)

    title = mask_secrets(str(out.get("title") or (claimed["taskTitle"] if claimed else f"Entrega {canon}")))[:180]
    summary = mask_secrets(str(out.get("summary") or output_text))[:240]
    files = list(out.get("filesChanged") or [])
    wp = await asyncio.to_thread(
        record_work_product,
        db_path,
        product_type=str(out.get("productType") or "task_delivery"),
        agent_name=canon,
        title=title,
        summary=summary,
        files_changed=files,
        review_state=str(out.get("reviewState") or "pending_review"),
        branch_or_url=str(out.get("branchOrUrl") or ""),
        ticket_id=str(claimed["taskId"] if claimed else f"auto-{run_id}"),
        steps=max(1, int(evidence.get("tool_calls") or 1)),
        now=ts,
    )
    if claimed is not None:
        await asyncio.to_thread(
            complete_agent_wakeup, db_path, run_id, status="done", result_summary=summary, now=ts
        )
    record_office_event(
        db_path,
        ticket_id=wp["ticketId"] or run_id,
        from_agent=canon,
        to_agent="painel",
        stage="entrega_equipe",
        status="livre",
        summary=f"{TEAM_ROSTER[canon]['displayName']}: {summary[:160]}",
        ticket_title=title,
        payload={"workProductId": wp["id"], "type": wp["type"], "files": files[:10]},
        dedupe_key=f"wp-ev:{wp['id']}",
        now=ts,
    )
    default_next = "revisor" if wp["reviewState"] == "pending_review" else ("revisor" if canon == "revisor" else "coder")
    next_owner = str(out.get("nextOwner") or default_next)
    post_hall_message(
        db_path,
        card_key=wp["ticketId"] or run_id,
        agent_name=canon,
        summary=f"{TEAM_ROSTER[canon]['displayName']}: {summary[:180]}",
        ticket_id=wp["ticketId"] or "",
        title=title,
        stage="review" if wp["reviewState"] == "pending_review" else "discussion",
        handoff={
            "goal": title,
            "currentResult": summary,
            "doneWhen": str(out.get("doneWhen") or "Validado pelo revisor e aprovado pelo CEO"),
            "blockers": list(out.get("blockers") or []),
            "nextOwner": next_owner,
        },
        dedupe_key=f"hall-wp:{wp['id']}",
        enforce_lock=False,
        now=ts,
    )
    return {
        "agent": canon,
        "status": "ok",
        "liveness": liveness,
        "workProduct": wp,
        "taskId": wp["ticketId"],
    }
