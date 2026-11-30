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
from sqlalchemy.engine import URL

from .db import SQLITE_TIMEOUT
from .notifier import send_notification

APP_NAME = "factory"
APPROVAL_MESSAGE = "Aprove a execução da tarefa para continuar."
COMPLETED_OUTPUT = "completed"


@node(rerun_on_resume=False)
async def request_approval() -> AsyncIterator[RequestInput]:
    yield RequestInput(message=APPROVAL_MESSAGE)


def build_app(db_path: Path) -> App:
    @node(rerun_on_resume=True)
    async def approve_task(ctx: Context) -> AsyncIterator[Event]:
        dedupe_key = json.dumps(
            [ctx.session.user_id, ctx.session.id, ctx.invocation_id],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        await send_notification(db_path, dedupe_key=dedupe_key, message=APPROVAL_MESSAGE)
        approval = await ctx.run_node(request_approval, raise_on_wait=True)
        if isinstance(approval, dict) and approval.get("approved") is True:
            yield Event(output=COMPLETED_OUTPUT)

    return App(
        name=APP_NAME,
        root_agent=Workflow(name="approval_workflow", edges=[("START", approve_task)]),
        resumability_config=ResumabilityConfig(is_resumable=True),
    )


def open_session_service(db_path: Path) -> DatabaseSessionService:
    url = URL.create("sqlite+aiosqlite", database=str(db_path.resolve()))
    return DatabaseSessionService(db_url=url, connect_args={"timeout": SQLITE_TIMEOUT})
