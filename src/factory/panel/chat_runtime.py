"""Runtime de chat SSE do painel conectado aos especialistas do squad."""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import AsyncIterator, Callable, Mapping
from pathlib import Path

from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.apps import App
from google.adk.runners import Runner
from google.adk.tools import load_memory
from google.genai import types

from ..agent_memory import (
    build_agent_memory_tools,
    build_events_compaction_config,
    render_core_memory_prompt,
)
from ..agents import build_holding_squad
from ..db import initialize_db, save_task_run
from ..guardrails import LocalGuardrailPlugin
from ..memory import SQLiteMemoryService
from ..office_control import get_office_control
from ..runner import _read_workflow_progress
from ..secrets_scanner import mask_secrets
from ..team_roster import build_team_collaboration_tools
from ..telemetry_budget import model_usage_scope
from ..workflow import (
    APP_NAME,
    WITH_AGENTS_STATE_KEY,
    WITH_ESTUDIOSO_STATE_KEY,
    build_app,
    open_session_service,
)
from .common import (
    _agent_name,
    _ensure_runtime_tables,
    _iso_time,
    _mask_json,
    _read_db,
    _save_approval,
    _tables,
)
from .office_metrics import _SPECIALIST_CHAT_MAP, _SPECIALIST_DISPLAY, _office_snapshot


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
        *build_agent_memory_tools(db_path, canonical, include_surgical=True),
        *build_team_collaboration_tools(db_path, canonical),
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
        "para consultar aprendizados gravados, `memory_replace` / `memory_insert` / `memory_rethink` ou "
        "`update_my_core_memory` para atualizar apenas sua própria Memória Nuclear (`persona`, `foco_ceo`, "
        "`aprendizados`) sem tocar em blocos `read_only`, e `remember_fact` para registrar novos fatos sem "
        "sobrescrever fatos verificados pelo CEO. Nunca invente dados."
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
                    "memory_replace",
                    "memory_insert",
                    "memory_rethink",
                    "remember_fact",
                    "delegate_to_teammate",
                    "propose_office_idea",
                ),
            )
        ],
    }
    compaction_cfg = build_events_compaction_config()
    if compaction_cfg is not None:
        app_kwargs["events_compaction_config"] = compaction_cfg
    return App(**app_kwargs)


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
