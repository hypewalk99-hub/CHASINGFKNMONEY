"""Sala de Colaboração multi-agente em linha do tempo com trava explícita de execução."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Query

from .agent_memory import normalize_memory_agent
from .db import SQLITE_TIMEOUT
from .panel.common import _ensure_runtime_tables, _read_db, _tables
from .secrets_scanner import mask_secrets

HALL_SPEAKER_ORDER: tuple[str, ...] = (
    "estudioso",
    "pesquisador",
    "triagem",
    "coder",
    "revisor",
)
VALID_HALL_STAGES = frozenset({"discussion", "execution", "review", "blocked", "done"})

HALL_SCHEMA = """
CREATE TABLE IF NOT EXISTS collaboration_hall_cards (
    card_key TEXT PRIMARY KEY,
    dedupe_key TEXT NOT NULL UNIQUE,
    ticket_id TEXT NOT NULL DEFAULT '',
    idea_id INTEGER,
    title TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL DEFAULT 'discussion'
        CHECK(stage IN ('discussion', 'execution', 'review', 'blocked', 'done')),
    owner_agent TEXT NOT NULL DEFAULT '',
    locked_by TEXT,
    locked_at REAL,
    locked_at_iso TEXT NOT NULL DEFAULT '',
    completed_speakers_json TEXT NOT NULL DEFAULT '[]',
    updated_at REAL NOT NULL,
    updated_at_iso TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS collaboration_hall_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    card_key TEXT NOT NULL,
    ticket_id TEXT NOT NULL DEFAULT '',
    idea_id INTEGER,
    agent_name TEXT NOT NULL,
    stage TEXT NOT NULL DEFAULT 'discussion'
        CHECK(stage IN ('discussion', 'execution', 'review', 'blocked', 'done')),
    summary TEXT NOT NULL DEFAULT '',
    handoff_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    created_at_iso TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hall_messages_card_id
    ON collaboration_hall_messages(card_key, id DESC);
CREATE INDEX IF NOT EXISTS idx_hall_messages_recent
    ON collaboration_hall_messages(id DESC);
"""


class HallExecutionLockError(RuntimeError):
    """Indica tentativa de execução concorrente em um card já travado por outro agente."""

    def __init__(self, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.status_code = status_code


def _iso_from_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _open_wal(db_path: Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _ensure_runtime_tables(path)
    conn = sqlite3.connect(path, timeout=max(float(SQLITE_TIMEOUT), 30.0))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(HALL_SCHEMA)
    return conn


def normalize_structured_handoff(handoff: Mapping[str, Any] | None) -> dict[str, Any]:
    """Normaliza e higieniza campos obrigatórios de handoff estruturado da reunião."""
    if not isinstance(handoff, Mapping) or not handoff:
        return {}
    goal = mask_secrets(" ".join(str(handoff.get("goal") or "").split()))[:280]
    current_result = mask_secrets(
        " ".join(str(handoff.get("currentResult") or handoff.get("current_result") or "").split())
    )[:400]
    done_when = mask_secrets(
        " ".join(str(handoff.get("doneWhen") or handoff.get("done_when") or "").split())
    )[:280]
    raw_blockers = handoff.get("blockers")
    if isinstance(raw_blockers, (list, tuple)):
        blockers = [mask_secrets(str(b).strip())[:160] for b in raw_blockers if str(b).strip()]
    elif isinstance(raw_blockers, str) and raw_blockers.strip():
        blockers = [mask_secrets(b.strip())[:160] for b in raw_blockers.split(",") if b.strip()]
    else:
        blockers = []
    raw_next = str(handoff.get("nextOwner") or handoff.get("next_owner") or "").strip()
    next_owner = normalize_memory_agent(raw_next) if raw_next else ""
    payload = {
        "goal": goal,
        "currentResult": current_result,
        "doneWhen": done_when,
        "blockers": blockers,
        "nextOwner": next_owner,
    }
    if not any((goal, current_result, done_when, blockers, next_owner)):
        return {}
    return payload


def _parse_speakers(raw: str | None) -> list[str]:
    try:
        items = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(items, list):
        return []
    seen: list[str] = []
    for item in items:
        canon = normalize_memory_agent(str(item))
        if canon and canon not in seen:
            seen.append(canon)
    return seen


def _ensure_card_row(
    conn: sqlite3.Connection,
    card_key: str,
    *,
    ticket_id: str,
    idea_id: int | None,
    title: str,
    stage: str,
    owner_agent: str,
    ts: float,
    iso: str,
) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM collaboration_hall_cards WHERE card_key = ?",
        (card_key,),
    ).fetchone()
    if row is not None:
        return row
    clean_title = mask_secrets(" ".join((title or card_key).split()))[:200]
    conn.execute(
        """INSERT INTO collaboration_hall_cards
           (card_key, dedupe_key, ticket_id, idea_id, title, stage, owner_agent,
            locked_by, locked_at, locked_at_iso, completed_speakers_json, updated_at, updated_at_iso)
           VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, '', '[]', ?, ?)""",
        (card_key, f"hall-card:{card_key}", ticket_id, idea_id, clean_title, stage, owner_agent, ts, iso),
    )
    created = conn.execute(
        "SELECT * FROM collaboration_hall_cards WHERE card_key = ?",
        (card_key,),
    ).fetchone()
    assert created is not None
    return created


def resolve_next_hall_speaker(
    db_path: Path,
    card_key: str,
    *,
    completed: list[str] | tuple[str, ...] | None = None,
) -> str | None:
    """Resolve o próximo especialista na ordem oficial de fala da Sala de Reunião."""
    done: set[str]
    if completed is not None:
        done = {normalize_memory_agent(a) for a in completed if a}
    else:
        done = set()
        path = Path(db_path)
        if path.is_file():
            with _read_db(path) as conn:
                if "collaboration_hall_cards" in _tables(conn):
                    row = conn.execute(
                        "SELECT completed_speakers_json FROM collaboration_hall_cards WHERE card_key = ?",
                        (card_key,),
                    ).fetchone()
                    if row is not None:
                        done = set(_parse_speakers(str(row["completed_speakers_json"] or "[]")))
    for candidate in HALL_SPEAKER_ORDER:
        if candidate not in done:
            return candidate
    return None


def acquire_hall_lock(
    db_path: Path,
    card_key: str,
    agent_name: str,
    *,
    title: str = "",
    ticket_id: str = "",
    idea_id: int | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Garante apenas 1 dono executando um card por vez."""
    canon = normalize_memory_agent(agent_name)
    ts = time.time() if now is None else float(now)
    iso = _iso_from_ts(ts)
    clean_key = mask_secrets(card_key.strip())[:120]
    clean_ticket = mask_secrets(ticket_id.strip())[:120]

    with closing(_open_wal(db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        card = _ensure_card_row(
            conn,
            clean_key,
            ticket_id=clean_ticket,
            idea_id=idea_id,
            title=title or clean_ticket or clean_key,
            stage="execution",
            owner_agent=canon,
            ts=ts,
            iso=iso,
        )
        holder = str(card["locked_by"] or "").strip()
        if holder and holder != canon:
            raise HallExecutionLockError(
                f"Card '{clean_key}' já está travado em execução por '{holder}'."
            )
        conn.execute(
            """UPDATE collaboration_hall_cards
               SET stage = 'execution', owner_agent = ?, locked_by = ?,
                   locked_at = COALESCE(locked_at, ?),
                   locked_at_iso = CASE WHEN locked_at_iso = '' THEN ? ELSE locked_at_iso END,
                   updated_at = ?, updated_at_iso = ?
               WHERE card_key = ?""",
            (canon, canon, ts, iso, ts, iso, clean_key),
        )
    return {
        "cardKey": clean_key,
        "lockedBy": canon,
        "stage": "execution",
        "lockedAt": iso,
    }


def release_hall_lock(
    db_path: Path,
    card_key: str,
    *,
    agent_name: str | None = None,
    reason: str = "completed",
    next_stage: str = "review",
    force: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Libera trava explícita de execução de um card na Sala de Colaboração."""
    ts = time.time() if now is None else float(now)
    iso = _iso_from_ts(ts)
    clean_key = mask_secrets(card_key.strip())[:120]
    stage = next_stage if next_stage in VALID_HALL_STAGES else "review"
    canon = normalize_memory_agent(agent_name) if agent_name else ""

    with closing(_open_wal(db_path)) as conn, conn:
        card = conn.execute(
            "SELECT * FROM collaboration_hall_cards WHERE card_key = ?",
            (clean_key,),
        ).fetchone()
        if card is None:
            return {"cardKey": clean_key, "released": False, "reason": "not_found"}
        holder = str(card["locked_by"] or "").strip()
        if holder and canon and holder != canon and not force:
            raise HallExecutionLockError(
                f"Apenas '{holder}' pode liberar a trava do card '{clean_key}'.",
                status_code=403,
            )
        conn.execute(
            """UPDATE collaboration_hall_cards
               SET locked_by = NULL, locked_at = NULL, locked_at_iso = '',
                   stage = ?, updated_at = ?, updated_at_iso = ?
               WHERE card_key = ?""",
            (stage, ts, iso, clean_key),
        )
    return {
        "cardKey": clean_key,
        "released": bool(holder),
        "previousHolder": holder or None,
        "stage": stage,
        "reason": mask_secrets(reason)[:120],
        "releasedAt": iso,
    }


def post_hall_message(
    db_path: Path,
    card_key: str,
    agent_name: str,
    summary: str,
    *,
    ticket_id: str = "",
    idea_id: int | None = None,
    title: str = "",
    stage: str = "discussion",
    handoff: Mapping[str, Any] | None = None,
    dedupe_key: str | None = None,
    enforce_lock: bool = True,
    now: float | None = None,
) -> dict[str, Any]:
    """Registra fala estruturada na Sala de Reunião respeitando trava de execução."""
    canon = normalize_memory_agent(agent_name)
    ts = time.time() if now is None else float(now)
    iso = _iso_from_ts(ts)
    clean_key = mask_secrets(card_key.strip())[:120]
    clean_ticket = mask_secrets(ticket_id.strip())[:120]
    safe_stage = stage if stage in VALID_HALL_STAGES else "discussion"
    clean_summary = mask_secrets(" ".join((summary or "").split()))[:500]
    norm_handoff = normalize_structured_handoff(handoff)
    key = dedupe_key or f"hall:{clean_key}:{canon}:{uuid.uuid4().hex[:10]}"

    with closing(_open_wal(db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        card = _ensure_card_row(
            conn,
            clean_key,
            ticket_id=clean_ticket,
            idea_id=idea_id,
            title=title or clean_ticket or clean_key,
            stage=safe_stage,
            owner_agent=canon,
            ts=ts,
            iso=iso,
        )
        holder = str(card["locked_by"] or "").strip()
        if enforce_lock and card["stage"] == "execution" and holder and holder != canon:
            raise HallExecutionLockError(
                f"Card '{clean_key}' está reservado para '{holder}' durante execução.",
                status_code=403,
            )

        existing = conn.execute(
            "SELECT id FROM collaboration_hall_messages WHERE dedupe_key = ?",
            (key,),
        ).fetchone()
        if existing is not None:
            speakers = _parse_speakers(str(card["completed_speakers_json"] or "[]"))
            next_sp = resolve_next_hall_speaker(db_path, clean_key, completed=speakers)
            return {
                "id": int(existing["id"]),
                "cardKey": clean_key,
                "deduplicated": True,
                "nextSpeaker": next_sp,
                "handoff": norm_handoff or None,
            }

        speakers = _parse_speakers(str(card["completed_speakers_json"] or "[]"))
        if canon not in speakers:
            speakers.append(canon)
        next_owner = norm_handoff.get("nextOwner") or str(card["owner_agent"] or canon)
        cur = conn.execute(
            """INSERT INTO collaboration_hall_messages
               (dedupe_key, card_key, ticket_id, idea_id, agent_name, stage, summary, handoff_json, created_at, created_at_iso)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                key,
                clean_key,
                clean_ticket or str(card["ticket_id"] or ""),
                idea_id if idea_id is not None else card["idea_id"],
                canon,
                safe_stage,
                clean_summary,
                json.dumps(norm_handoff, ensure_ascii=False),
                ts,
                iso,
            ),
        )
        conn.execute(
            """UPDATE collaboration_hall_cards
               SET stage = ?, owner_agent = ?, completed_speakers_json = ?, updated_at = ?, updated_at_iso = ?,
                   title = CASE WHEN ? != '' THEN ? ELSE title END
               WHERE card_key = ?""",
            (
                safe_stage,
                next_owner,
                json.dumps(speakers, ensure_ascii=False),
                ts,
                iso,
                mask_secrets(title)[:200],
                mask_secrets(title)[:200],
                clean_key,
            ),
        )

    next_speaker = resolve_next_hall_speaker(db_path, clean_key, completed=speakers)
    return {
        "id": int(cur.lastrowid or 0),
        "cardKey": clean_key,
        "agentName": canon,
        "stage": safe_stage,
        "summary": clean_summary,
        "handoff": norm_handoff or None,
        "completedSpeakers": speakers,
        "nextSpeaker": next_speaker,
        "createdAt": iso,
    }


def list_hall_feed(
    db_path: Path,
    *,
    card_key: str | None = None,
    limit: int = 40,
) -> dict[str, Any]:
    """Lista cards ativos, travas e mensagens da Sala de Colaboração em modo somente leitura."""
    path = Path(db_path)
    capped = max(1, min(200, int(limit)))
    if not path.is_file():
        return {"speakerOrder": list(HALL_SPEAKER_ORDER), "cards": [], "messages": [], "activeLocks": []}

    with _read_db(path) as conn:
        tables = _tables(conn)
        if "collaboration_hall_cards" not in tables or "collaboration_hall_messages" not in tables:
            return {"speakerOrder": list(HALL_SPEAKER_ORDER), "cards": [], "messages": [], "activeLocks": []}

        card_rows = conn.execute(
            "SELECT * FROM collaboration_hall_cards ORDER BY updated_at DESC LIMIT ?",
            (min(50, capped),),
        ).fetchall()
        if card_key:
            msg_rows = conn.execute(
                "SELECT * FROM collaboration_hall_messages WHERE card_key = ? ORDER BY id DESC LIMIT ?",
                (card_key, capped),
            ).fetchall()
        else:
            msg_rows = conn.execute(
                "SELECT * FROM collaboration_hall_messages ORDER BY id DESC LIMIT ?",
                (capped,),
            ).fetchall()

    cards: list[dict[str, Any]] = []
    active_locks: list[dict[str, Any]] = []
    for row in card_rows:
        speakers = _parse_speakers(str(row["completed_speakers_json"] or "[]"))
        next_sp = next((s for s in HALL_SPEAKER_ORDER if s not in speakers), None)
        locked_by = str(row["locked_by"] or "").strip() or None
        card_item = {
            "cardKey": mask_secrets(str(row["card_key"])),
            "ticketId": mask_secrets(str(row["ticket_id"] or "")) or None,
            "ideaId": row["idea_id"],
            "title": mask_secrets(str(row["title"] or row["card_key"])),
            "stage": str(row["stage"]),
            "ownerAgent": mask_secrets(str(row["owner_agent"] or "")) or None,
            "lockedBy": mask_secrets(locked_by) if locked_by else None,
            "lockedAt": row["locked_at_iso"] or None,
            "completedSpeakers": speakers,
            "nextSpeaker": next_sp,
            "updatedAt": row["updated_at_iso"],
        }
        cards.append(card_item)
        if locked_by:
            active_locks.append(
                {"cardKey": card_item["cardKey"], "lockedBy": card_item["lockedBy"], "lockedAt": card_item["lockedAt"]}
            )

    messages: list[dict[str, Any]] = []
    for row in msg_rows:
        try:
            raw_handoff = json.loads(str(row["handoff_json"] or "{}"))
        except (TypeError, ValueError):
            raw_handoff = {}
        handoff = raw_handoff if isinstance(raw_handoff, dict) and raw_handoff else None
        messages.append(
            {
                "id": int(row["id"]),
                "cardKey": mask_secrets(str(row["card_key"])),
                "ticketId": mask_secrets(str(row["ticket_id"] or "")) or None,
                "ideaId": row["idea_id"],
                "agentName": mask_secrets(str(row["agent_name"])),
                "stage": str(row["stage"]),
                "summary": mask_secrets(str(row["summary"] or "")),
                "handoff": handoff,
                "createdAt": str(row["created_at_iso"]),
            }
        )

    return {
        "speakerOrder": list(HALL_SPEAKER_ORDER),
        "cards": cards,
        "messages": messages,
        "activeLocks": active_locks,
    }


def register_hall_routes(app: FastAPI, database: Path) -> None:
    """Registra endpoint GET /api/office/hall da Sala de Reunião."""

    @app.get("/api/office/hall")
    def get_office_hall(
        card_key: str | None = Query(default=None),
        limit: int = Query(default=40, ge=1, le=200),
    ) -> dict[str, Any]:
        return list_hall_feed(database, card_key=card_key, limit=limit)
