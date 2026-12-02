"""Workflow dinâmico do ADK com aprovação humana local."""

import json
import logging
import os
import re
from collections.abc import AsyncIterator
from pathlib import Path

from google.adk.agents.context import Context
from google.adk.apps import App, ResumabilityConfig
from google.adk.apps._configs import EventsCompactionConfig
from google.adk.events.event import Event
from google.adk.events.request_input import RequestInput
from google.adk.sessions import DatabaseSessionService
from google.adk.workflow import Workflow, node
from google.genai import types
from sqlalchemy.engine import URL

from .artifact_graph import ContextRotMonitor, fresh_context_options
from .db import SQLITE_TIMEOUT, configure_session_engine, initialize_db
from .compaction import DeterministicSummarizer
from .memory import SQLiteMemoryService
from .notifier import send_notification
from .triage import SchemaSafeGuardrailPlugin
from .llm import CODE_MODEL

APP_NAME = "factory"
WORKFLOW_NAME = "approval_workflow"
WITH_AGENTS_STATE_KEY = "factory_with_agents"
WITH_ESTUDIOSO_STATE_KEY = "factory_with_estudioso"
APPROVAL_MESSAGE = "Aprove a execução da tarefa para continuar."
COMPLETED_OUTPUT = "completed"
REJECTED_OUTPUT = "rejected"
logger = logging.getLogger(__name__)


@node(rerun_on_resume=False)
async def request_approval() -> AsyncIterator[RequestInput]:
    yield RequestInput(message=APPROVAL_MESSAGE)


def build_app(
    db_path: Path, *, app_name: str = APP_NAME, default_with_agents: bool = False,
    workspace: Path | None = None, coder_workspace: Path | None = None,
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
            from .triage import fast_path

            task = "".join(part.text or "" for part in node_input.parts or [])
            context_signal = ContextRotMonitor(CODE_MODEL).evaluate(task)
            if context_signal.exceeded:
                logger.warning(
                    "Tarefa excede o limiar de contexto estimado (%s tokens; sinal em %s).",
                    context_signal.estimated_tokens,
                    context_signal.threshold_tokens,
                )
            direct = fast_path(task)
            if direct is not None:
                yield Event(output=COMPLETED_OUTPUT, route=direct.route,
                            state={"inference_call_count": 0},
                            content=types.Content(role="model", parts=[types.Part(
                                text=f"Solicitação roteada para {direct.route}; a ação ainda precisa ser executada.")]))
                return
            triagem, pesquisador, coder = build_agents()
            fresh_options = fresh_context_options()
            for agent in (triagem, pesquisador, coder):
                if hasattr(agent, "include_contents"):
                    agent.include_contents = fresh_options["include_contents"]
            memory = SQLiteMemoryService(db_path)
            recalled = await memory.search_memory(
                app_name=app_name, user_id=ctx.session.user_id, query=task
            )
            memories = "\n".join(
                part.text for item in recalled.memories
                for part in item.content.parts or [] if part.text
            )

            async def cached_search(query: str, branch: int, round_index: int) -> list[dict]:
                result = await memory.search_memory(
                    app_name=app_name, user_id=ctx.session.user_id, query=query
                )
                evidence = []
                for item in result.memories:
                    for part in item.content.parts or []:
                        text = part.text or ""
                        for url in re.findall(r"https?://[^\s<>\"']+", text):
                            evidence.append({"url": url.rstrip(".,;:)"), "text": text})
                return evidence

            from .research import build_deep_search_app

            triage = await ctx.run_node(triagem, node_input=task)
            deep_search = build_deep_search_app(
                cached_search, db_path, app_name=app_name,
                user_id=ctx.session.user_id, session_id=ctx.session.id,
            )
            grounded = await ctx.run_node(deep_search.root_agent, node_input=task)
            research_input = (f"Tarefa\n{task}\n\nTriagem\n{triage}\n\nMemórias\n{memories}"
                              f"\n\nEvidências verificadas\n{grounded}")
            research = await ctx.run_node(pesquisador, node_input=research_input)
            if ctx.state.get(WITH_ESTUDIOSO_STATE_KEY, False):
                from .agents import build_estudioso_agent

                estudioso = build_estudioso_agent()
                study = await ctx.run_node(
                    estudioso, node_input=f"{research_input}\n\nPesquisa\n{research}"
                )
                research = f"{research}\n\nEstudo\n{study}"
            coding = await ctx.run_node(
                coder,
                node_input=f"{research_input}\n\nPesquisa\n{research}",
            )
            from .coder import build_live_coder_app, parse_model_proposal

            proposal = parse_model_proposal(coding)
            if proposal is not None:
                configured = coder_workspace or os.getenv("FACTORY_CODER_WORKSPACE")
                office = Path(workspace or Path.cwd()).resolve()
                sandbox = office / "sandbox"
                target = Path(configured) if configured else None
                if target is not None and not target.is_absolute():
                    target = office / target
                if (target is None or sandbox.is_symlink() or sandbox.is_junction()
                        or not target.is_dir() or not target.resolve().is_relative_to(sandbox.resolve())
                        or target.resolve() == sandbox.resolve()):
                    yield Event(output=REJECTED_OUTPUT, content=types.Content(
                        role="model", parts=[types.Part(text="Configure um projeto existente dentro de sandbox para verificar o código.")]))
                    return
                coder_app = build_live_coder_app(target, initial=proposal)
                verification = await ctx.run_node(
                    coder_app.root_agent,
                    node_input=types.Content(role="user", parts=[types.Part(text=task)]),
                    raise_on_wait=True,
                )
                if not isinstance(verification, dict) or verification.get("status") != "verified":
                    yield Event(output=REJECTED_OUTPUT)
                    return
            await memory.add_session_to_memory(ctx.session)
        yield Event(output=COMPLETED_OUTPUT)

    return App(
        name=app_name,
        root_agent=Workflow(name=WORKFLOW_NAME, edges=[("START", approve_task)]),
        plugins=[SchemaSafeGuardrailPlugin(workspace or Path.cwd())],
        resumability_config=ResumabilityConfig(is_resumable=True),
        events_compaction_config=EventsCompactionConfig(
            token_threshold=16000, event_retention_size=5, summarizer=DeterministicSummarizer(),
        ),
    )


def open_session_service(db_path: Path) -> DatabaseSessionService:
    url = URL.create("sqlite+aiosqlite", database=str(db_path.resolve()))
    service = DatabaseSessionService(db_url=url, connect_args={"timeout": SQLITE_TIMEOUT})
    configure_session_engine(service.db_engine)
    return service
