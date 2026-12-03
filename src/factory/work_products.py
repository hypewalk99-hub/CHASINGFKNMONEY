"""Entregas tipadas `office_work_products` em SQLite WAL inspiradas no Paperclip."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Sequence
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import SQLITE_TIMEOUT
from .secrets_scanner import mask_secrets

VALID_REVIEW_STATES: tuple[str, ...] = (
    "none",
    "pending_review",
    "approved",
    "rejected",
    "needs_changes",
)

WORK_PRODUCTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS office_work_products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    type TEXT NOT NULL,
    agent_name TEXT NOT NULL,
    ticket_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    files_changed TEXT NOT NULL DEFAULT '[]',
    review_state TEXT NOT NULL DEFAULT 'none'
        CHECK(review_state IN ('none', 'pending_review', 'approved', 'rejected', 'needs_changes')),
    branch_or_url TEXT NOT NULL DEFAULT '',
    steps INTEGER NOT NULL DEFAULT 1,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    created_at_epoch REAL NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_office_work_products_created
    ON office_work_products(created_at_epoch DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_office_work_products_agent
    ON office_work_products(agent_name, id DESC);
"""


def _iso_from_epoch(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _open_wal(db_path: Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=max(float(SQLITE_TIMEOUT), 30.0))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(WORK_PRODUCTS_SCHEMA)
    return conn


def _open_ro(db_path: Path) -> sqlite3.Connection | None:
    path = Path(db_path)
    if not path.is_file():
        return None
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=SQLITE_TIMEOUT)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _normalize_files(files_changed: Sequence[str] | str | None) -> list[str]:
    if not files_changed:
        return []
    raw_items = [files_changed] if isinstance(files_changed, str) else list(files_changed)
    seen: set[str] = set()
    result: list[str] = []
    for item in raw_items:
        text = mask_secrets(str(item).strip())[:240]
        if text and text not in seen:
            seen.add(text)
            result.append(text)
        if len(result) >= 50:
            break
    return result


def _parse_files_json(raw: Any) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [mask_secrets(str(x).strip()) for x in parsed if str(x).strip()]


def _serialize_row(row: sqlite3.Row) -> dict[str, Any]:
    files = _parse_files_json(row["files_changed"])
    return {
        "id": int(row["id"]),
        "type": str(row["type"]),
        "agentName": str(row["agent_name"]),
        "ticketId": str(row["ticket_id"] or ""),
        "title": mask_secrets(str(row["title"])),
        "summary": mask_secrets(str(row["summary"] or "")),
        "filesChanged": files,
        "filesCount": len(files),
        "reviewState": str(row["review_state"]),
        "branchOrUrl": mask_secrets(str(row["branch_or_url"] or "")),
        "steps": int(row["steps"] or 1),
        "durationMs": int(row["duration_ms"] or 0),
        "createdAt": str(row["created_at"]),
    }


def record_work_product(
    db_path: Path,
    *,
    product_type: str,
    agent_name: str,
    title: str,
    summary: str = "",
    files_changed: Sequence[str] | str | None = None,
    review_state: str = "pending_review",
    branch_or_url: str = "",
    ticket_id: str = "",
    steps: int = 1,
    duration_ms: int = 0,
    dedupe_key: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Grava entrega tipada real em `office_work_products` (SQLite WAL idempotente)."""
    clean_type = mask_secrets(" ".join((product_type or "task_delivery").split()))[:48] or "task_delivery"
    clean_agent = mask_secrets(" ".join((agent_name or "").split())).casefold()[:40]
    clean_title = mask_secrets(" ".join((title or "").split()))[:200]
    if not clean_agent or not clean_title:
        raise ValueError("agent_name e title são obrigatórios para registrar work_product.")
    if review_state not in VALID_REVIEW_STATES:
        raise ValueError(f"review_state inválido: {review_state!r}")

    clean_summary = mask_secrets(" ".join((summary or "").split()))[:500]
    clean_branch = mask_secrets((branch_or_url or "").strip())[:240]
    clean_ticket = mask_secrets((ticket_id or "").strip())[:100]
    files = _normalize_files(files_changed)
    files_json = json.dumps(files, ensure_ascii=False)
    safe_steps = max(1, int(steps or 1))
    safe_dur = max(0, int(duration_ms or 0))
    ts = time.time() if now is None else float(now)
    iso = _iso_from_epoch(ts)

    if dedupe_key:
        effective_key = mask_secrets(dedupe_key.strip())[:120]
    else:
        digest = hashlib.sha256(
            f"{clean_type}|{clean_agent}|{clean_ticket}|{clean_title.casefold()}".encode("utf-8")
        ).hexdigest()[:24]
        effective_key = f"wp:{digest}"

    with closing(_open_wal(db_path)) as conn, conn:
        conn.execute(
            """INSERT INTO office_work_products
               (dedupe_key, type, agent_name, ticket_id, title, summary, files_changed,
                review_state, branch_or_url, steps, duration_ms, created_at_epoch, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(dedupe_key) DO UPDATE SET
                   summary = CASE WHEN excluded.summary != '' THEN excluded.summary ELSE office_work_products.summary END,
                   files_changed = CASE WHEN excluded.files_changed != '[]' THEN excluded.files_changed ELSE office_work_products.files_changed END,
                   review_state = excluded.review_state,
                   branch_or_url = CASE WHEN excluded.branch_or_url != '' THEN excluded.branch_or_url ELSE office_work_products.branch_or_url END,
                   steps = MAX(office_work_products.steps, excluded.steps),
                   duration_ms = MAX(office_work_products.duration_ms, excluded.duration_ms)""",
            (
                effective_key,
                clean_type,
                clean_agent,
                clean_ticket,
                clean_title,
                clean_summary,
                files_json,
                review_state,
                clean_branch,
                safe_steps,
                safe_dur,
                ts,
                iso,
            ),
        )
        row = conn.execute(
            "SELECT * FROM office_work_products WHERE dedupe_key = ?",
            (effective_key,),
        ).fetchone()
    assert row is not None
    return _serialize_row(row)


def list_work_products(
    db_path: Path,
    *,
    limit: int = 30,
    review_state: str | None = None,
    agent_name: str | None = None,
) -> list[dict[str, Any]]:
    """Lista entregas tipadas recentes em modo somente leitura sem criar banco inexistente."""
    conn = _open_ro(db_path)
    if conn is None:
        return []
    safe_limit = max(1, min(int(limit or 30), 100))
    where: list[str] = []
    params: list[Any] = []
    if review_state and review_state in VALID_REVIEW_STATES:
        where.append("review_state = ?")
        params.append(review_state)
    if agent_name and agent_name.strip():
        where.append("agent_name = ?")
        params.append(agent_name.strip().casefold())
    sql_where = f"WHERE {' AND '.join(where)}" if where else ""

    with closing(conn):
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "office_work_products" not in tables:
            return []
        rows = conn.execute(
            f"""SELECT * FROM office_work_products
                {sql_where}
                ORDER BY created_at_epoch DESC, id DESC
                LIMIT ?""",
            (*params, safe_limit),
        ).fetchall()
    return [_serialize_row(row) for row in rows]


def update_work_product_review_state(
    db_path: Path,
    *,
    review_state: str,
    product_id: int | None = None,
    ticket_id: str | None = None,
) -> int:
    """Atualiza estado de revisão de work_product por id ou ticket_id."""
    if review_state not in VALID_REVIEW_STATES:
        raise ValueError(f"review_state inválido: {review_state!r}")
    if product_id is None and not ticket_id:
        return 0
    if not Path(db_path).is_file():
        return 0
    with closing(_open_wal(db_path)) as conn, conn:
        if product_id is not None:
            cur = conn.execute(
                "UPDATE office_work_products SET review_state = ? WHERE id = ?",
                (review_state, int(product_id)),
            )
            return int(cur.rowcount or 0)
        cur = conn.execute(
            "UPDATE office_work_products SET review_state = ? WHERE ticket_id = ?",
            (review_state, str(ticket_id).strip()),
        )
        return int(cur.rowcount or 0)
