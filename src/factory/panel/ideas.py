"""Mural de Ideias da equipe (SQLite WAL) e decisão executiva do CEO."""

from __future__ import annotations

import asyncio
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field

from ..agent_memory import remember_fact
from ..nightly_challenger import record_durable_lesson
from ..secrets_scanner import mask_secrets
from ..team_roster import ensure_team_tables, record_office_event
from .common import ApiError, _read_db, _tables

_CATEGORY_OWNER: dict[str, str] = {
    "melhoria_escritorio": "triagem",
    "novo_agente": "triagem",
    "nova_ferramenta": "coder",
    "nova_skill": "evolution",
}


class IdeaDismissRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="", max_length=1000)


def _row_to_idea(row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "proposedBy": mask_secrets(str(row["proposed_by"])),
        "category": str(row["category"]),
        "title": mask_secrets(str(row["title"])),
        "benefit": mask_secrets(str(row["benefit"])),
        "effort": str(row["effort"]),
        "status": str(row["status"]),
        "taskId": row["task_id"],
        "decisionReason": mask_secrets(str(row["decision_reason"] or "")),
        "createdAt": str(row["created_at"]),
        "decidedAt": row["decided_at"],
    }


def list_office_ideas(db_path: Path, *, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    """Lista ideias propostas pela equipe em modo somente leitura."""
    if not Path(db_path).is_file():
        return []
    with _read_db(db_path) as conn:
        if "office_ideas" not in _tables(conn):
            return []
        if status and status != "all":
            rows = conn.execute(
                "SELECT * FROM office_ideas WHERE status = ? ORDER BY id DESC LIMIT ?",
                (status, max(1, min(int(limit), 100))),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM office_ideas ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END, id DESC LIMIT ?",
                (max(1, min(int(limit), 100)),),
            ).fetchall()
    return [_row_to_idea(row) for row in rows]


def approve_office_idea(db_path: Path, idea_id: int) -> dict[str, Any]:
    """Aprova uma ideia do Mural e a converte em encomenda real em `panel_tasks`."""
    now = time.time()
    iso = datetime.fromtimestamp(now, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    with closing(ensure_team_tables(db_path)) as conn, conn:
        row = conn.execute("SELECT * FROM office_ideas WHERE id = ?", (idea_id,)).fetchone()
        if row is None:
            raise KeyError(f"Ideia #{idea_id} não encontrada.")
        if row["status"] == "approved" and row["task_id"]:
            task_row = conn.execute("SELECT * FROM panel_tasks WHERE id = ?", (row["task_id"],)).fetchone()
            return {
                "idea": _row_to_idea(row),
                "task": dict(task_row) if task_row is not None else {"id": row["task_id"]},
                "alreadyApproved": True,
            }

        task_id = f"idea-{idea_id}"
        owner = _CATEGORY_OWNER.get(str(row["category"]), "triagem")
        title = str(row["title"])
        desc = (
            f"[Ideia #{idea_id} aprovada pelo CEO — proposta por {row['proposed_by']} "
            f"| categoria: {row['category']} | esforço: {row['effort']}]\n"
            f"Benefício esperado: {row['benefit']}"
        )
        conn.execute(
            """INSERT OR IGNORE INTO panel_tasks
               (id, title, description, status, priority, assigned_agent, created_at, updated_at)
               VALUES (?, ?, ?, 'todo', 'high', ?, ?, ?)""",
            (task_id, title, desc, owner, iso, iso),
        )
        conn.execute(
            """UPDATE office_ideas
               SET status = 'approved', task_id = ?, decided_at = ?
               WHERE id = ?""",
            (task_id, iso, idea_id),
        )
        updated = conn.execute("SELECT * FROM office_ideas WHERE id = ?", (idea_id,)).fetchone()
        task_row = conn.execute("SELECT * FROM panel_tasks WHERE id = ?", (task_id,)).fetchone()

    record_office_event(
        db_path,
        ticket_id=task_id,
        from_agent="painel",
        to_agent=owner,
        stage="ideia_aprovada",
        status="aguardando_revisao",
        summary=f"CEO aprovou ideia #{idea_id} ({title}) -> encomenda para {owner}",
        ticket_title=title,
        dedupe_key=f"idea-approved:{idea_id}",
        now=now,
    )
    from ..living_dispatch import enqueue_agent_wakeup

    enqueue_agent_wakeup(
        db_path,
        owner,
        task_id=task_id,
        source="ceo_idea",
        reason=title,
        payload={"ideaId": idea_id},
        idempotency_key=f"wake-idea:{idea_id}",
        now=now,
    )
    return {
        "idea": _row_to_idea(updated),
        "task": dict(task_row) if task_row is not None else {"id": task_id},
        "alreadyApproved": False,
    }


def dismiss_office_idea(db_path: Path, idea_id: int, reason: str = "") -> dict[str, Any]:
    """Descarta ideia e salva motivo opcional na memória da equipe como feedback do CEO."""
    now = time.time()
    iso = datetime.fromtimestamp(now, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    clean_reason = mask_secrets((reason or "").strip())[:500]
    with closing(ensure_team_tables(db_path)) as conn, conn:
        row = conn.execute("SELECT * FROM office_ideas WHERE id = ?", (idea_id,)).fetchone()
        if row is None:
            raise KeyError(f"Ideia #{idea_id} não encontrada.")
        conn.execute(
            """UPDATE office_ideas
               SET status = 'dismissed', decision_reason = ?, decided_at = ?
               WHERE id = ?""",
            (clean_reason, iso, idea_id),
        )
        updated = conn.execute("SELECT * FROM office_ideas WHERE id = ?", (idea_id,)).fetchone()

    if clean_reason:
        remember_fact(
            db_path,
            f"CEO descartou ideia '{updated['title']}': {clean_reason}",
            scope=str(updated["proposed_by"]),
            trust_level="ceo_verified",
            fact_key=f"idea_dismiss:{idea_id}",
            source="ceo_idea_dismiss",
            now=now,
        )
        try:
            record_durable_lesson(
                db_path,
                root_cause=f"Ideia '{updated['title']}' descartada pelo CEO: {clean_reason}",
                fix_applied="Ideia marcada como dismissed no Mural.",
                preventive_rule=f"Evitar propor ideias similares sem atender critério do CEO: {clean_reason[:200]}",
                source="ceo_idea_dismiss",
                dedupe_key=f"idea-dismiss:{idea_id}",
            )
        except ValueError:
            pass
    return {"idea": _row_to_idea(updated)}


def register_idea_routes(app: FastAPI, *, database: Path) -> None:
    """Registra endpoints do Mural de Ideias da Equipe."""

    @app.get("/api/office/ideas")
    async def get_office_ideas(status: str = "all"):
        ideas = await asyncio.to_thread(list_office_ideas, database, status=status)
        return {"ideas": ideas}

    @app.post("/api/office/ideas/{idea_id}/approve")
    async def approve_idea_endpoint(idea_id: int):
        try:
            return await asyncio.to_thread(approve_office_idea, database, idea_id)
        except KeyError as exc:
            raise ApiError(404, "IDEA_NOT_FOUND", str(exc)) from exc

    @app.post("/api/office/ideas/{idea_id}/dismiss")
    async def dismiss_idea_endpoint(idea_id: int, body: IdeaDismissRequest | None = None):
        reason = body.reason if body is not None else ""
        try:
            return await asyncio.to_thread(dismiss_office_idea, database, idea_id, reason)
        except KeyError as exc:
            raise ApiError(404, "IDEA_NOT_FOUND", str(exc)) from exc
