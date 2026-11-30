"""Workflow dinâmico do ADK com aprovação humana local."""

import json
from collections.abc import AsyncIterator
from pathlib import Path

from google.adk.agents.context import Context
from google.adk.apps import App, ResumabilityConfig
from google.adk.events.event import Event
from google.adk.events.request_input import RequestInput
from google.adk.sessions import DatabaseSessionService
from google.adk.workflow import Workflow, node
from google.genai import types
from sqlalchemy.engine import URL

from .db import SQLITE_TIMEOUT, configure_session_engine, initialize_db
from .guardrails import LocalGuardrailPlugin
from .memory import SQLiteMemoryService
from .notifier import send_notification

APP_NAME = "factory"
WORKFLOW_NAME = "approval_workflow"
WITH_AGENTS_STATE_KEY = "factory_with_agents"
WITH_ESTUDIOSO_STATE_KEY = "factory_with_estudioso"
APPROVAL_MESSAGE = "Aprove a execução da tarefa para continuar."
COMPLETED_OUTPUT = "completed"
REJECTED_OUTPUT = "rejected"


@node(rerun_on_resume=False)
async def request_approval() -> AsyncIterator[RequestInput]:
    yield RequestInput(message=APPROVAL_MESSAGE)


def build_app(
    db_path: Path, *, app_name: str = APP_NAME, default_with_agents: bool = False,
    workspace: Path | None = None,
) -> App:
    @node(rerun_on_resume=True)
    async def approve_task(ctx: Context, node_input: types.Content) -> AsyncIterator[Event]:
        await initialize_db(db_path)
        dedupe_key = json.dumps(
            [ctx.session.user_id, ctx.session.id, ctx.invocation_id],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        await send_notification(db_path, dedupe_key=dedupe_key, message=APPROVAL_MESSAGE)
        approval = await ctx.run_node(request_approval, raise_on_wait=True)
        if isinstance(approval, dict) and approval.get("approved") is False:
            yield Event(output=REJECTED_OUTPUT)
            return
        if not isinstance(approval, dict) or approval.get("approved") is not True:
            return

        if ctx.state.get(WITH_AGENTS_STATE_KEY, default_with_agents):
            from .agents import build_agents

            triagem, pesquisador, coder = build_agents()
            task = "".join(part.text or "" for part in node_input.parts or [])
            memory = SQLiteMemoryService(db_path)
            recalled = await memory.search_memory(
                app_name=app_name, user_id=ctx.session.user_id, query=task
            )
            memories = "\n".join(
                part.text for item in recalled.memories
                for part in item.content.parts or [] if part.text
            )
            triage = await ctx.run_node(triagem, node_input=task)
            research_input = f"Tarefa\n{task}\n\nTriagem\n{triage}\n\nMemórias\n{memories}"
            research = await ctx.run_node(pesquisador, node_input=research_input)
            if ctx.state.get(WITH_ESTUDIOSO_STATE_KEY, False):
                from .agents import build_estudioso_agent

                estudioso = build_estudioso_agent()
                study = await ctx.run_node(
                    estudioso, node_input=f"{research_input}\n\nPesquisa\n{research}"
                )
                research = f"{research}\n\nEstudo\n{study}"
            await ctx.run_node(
                coder,
                node_input=f"{research_input}\n\nPesquisa\n{research}",
            )
            await memory.add_session_to_memory(ctx.session)
        yield Event(output=COMPLETED_OUTPUT)

    return App(
        name=app_name,
        root_agent=Workflow(name=WORKFLOW_NAME, edges=[("START", approve_task)]),
        plugins=[LocalGuardrailPlugin(workspace or Path.cwd())],
        resumability_config=ResumabilityConfig(is_resumable=True),
    )


def open_session_service(db_path: Path) -> DatabaseSessionService:
    url = URL.create("sqlite+aiosqlite", database=str(db_path.resolve()))
    service = DatabaseSessionService(db_url=url, connect_args={"timeout": SQLITE_TIMEOUT})
    configure_session_engine(service.db_engine)
    return service
