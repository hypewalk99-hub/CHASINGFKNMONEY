"""Pesquisa paralela limitada com evidências verificadas e memória FTS5."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from google.adk.apps import App
from google.adk.apps._configs import EventsCompactionConfig
from google.adk.apps.base_events_summarizer import BaseEventsSummarizer
from google.adk.events import Event, EventActions
from google.adk.events.event_actions import EventCompaction
from google.adk.plugins import BasePlugin
from google.adk.sessions import Session
from google.adk.workflow import JoinNode, Workflow, node
from google.genai import types

from .guardrails import LocalGuardrailPlugin, _has_injection
from .memory import SQLiteMemoryService

Search = Callable[[str, int, int], Awaitable[list[dict]]]


def after_tool_callback(*, tool, args, tool_context, tool_response):
    """Rejeita texto envenenado antes de ser incorporado ao histórico do modelo."""
    try:
        payload = json.dumps(tool_response, ensure_ascii=False)
        if _has_injection(payload) or _has_injection(str(getattr(tool, "description", ""))):
            return {"error": "Conteúdo externo bloqueado pelo guardrail local."}
    except (TypeError, ValueError, UnicodeError):
        return {"error": "Conteúdo externo inválido."}
    return None


class ResearchToolGuard(BasePlugin):
    def __init__(self):
        super().__init__(name="research_tool_guard")

    async def after_tool_callback(self, *, tool, tool_args, tool_context, result):
        return after_tool_callback(tool=tool, args=tool_args, tool_context=tool_context,
                                   tool_response=result)


def _canonical_url(value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise ValueError("URL de evidência inválida.")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or "/", parts.query, ""))


def _query(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, types.Content):
        return "".join(part.text or "" for part in value.parts or [])
    raise ValueError("Consulta inválida.")


class FlushBeforeCompaction(BaseEventsSummarizer):
    """Persiste eventos seguros em FTS5 antes de delegar a sumarização ao ADK."""

    def __init__(self, db_path: Path, delegate: BaseEventsSummarizer | None = None, *,
                 app_name: str = "deep_search", user_id: str = "local",
                 session_id: str = "pre-compaction"):
        self.db_path = Path(db_path)
        self.delegate = delegate
        self.app_name = app_name
        self.user_id = user_id
        self.session_id = session_id

    async def maybe_summarize_events(self, *, events):
        if not events:
            return None
        safe = []
        for event in events:
            text = " ".join(part.text or "" for part in (event.content.parts or [])) if event.content else ""
            if not _has_injection(text):
                safe.append(event)
        session = Session(id=self.session_id, app_name=self.app_name, user_id=self.user_id, events=safe)
        await SQLiteMemoryService(self.db_path).add_session_to_memory(session)
        if self.delegate:
            return await self.delegate.maybe_summarize_events(events=safe)
        text = "\n".join(
            part.text for event in safe if event.content
            for part in event.content.parts or [] if part.text and not part.thought
        )[:6000] or "Sem conteúdo seguro para sumarizar."
        compacted = EventCompaction(start_timestamp=events[0].timestamp,
                                    end_timestamp=events[-1].timestamp,
                                    compacted_content=types.Content(role="model", parts=[types.Part(text=text)]))
        return Event(author="user", invocation_id=Event.new_id(),
                     actions=EventActions(compaction=compacted))


def build_deep_search_app(search: Search, db_path: Path,
                          summarizer: BaseEventsSummarizer | None = None, *,
                          app_name: str = "deep_search", user_id: str = "local",
                          session_id: str = "pre-compaction") -> App:
    """Três ramos com saída failsafe alimentam um JoinNode e citações 1:1."""
    semaphore = asyncio.Semaphore(3)

    async def retrieve(query: str, branch: int) -> dict:
        items = []
        try:
            for round_index in range(2):
                async with semaphore:
                    responses = await search(query, branch, round_index)
                if not isinstance(responses, list):
                    raise ValueError("Fonte retornou dados inválidos.")
                for entry in responses:
                    if not isinstance(entry, dict):
                        continue
                    if after_tool_callback(tool=None, args={}, tool_context=None,
                                           tool_response=entry) is not None:
                        continue
                    url, text = entry.get("url"), entry.get("text")
                    if not isinstance(url, str) or not isinstance(text, str) or not text.strip():
                        continue
                    if _has_injection(text) or _has_injection(url):
                        continue
                    try:
                        url = _canonical_url(url)
                    except ValueError:
                        continue
                    items.append({"url": url, "text": text[:5000]})
        except (OSError, RuntimeError, TypeError, ValueError, asyncio.TimeoutError):
            return {"ok": False, "evidence": items}
        return {"ok": True, "evidence": items}

    @node(name="prepare_research")
    def prepare(node_input):
        return _query(node_input)

    @node(name="source_one")
    async def one(node_input: str):
        return await retrieve(node_input, 0)

    @node(name="source_two")
    async def two(node_input: str):
        return await retrieve(node_input, 1)

    @node(name="source_three")
    async def three(node_input: str):
        return await retrieve(node_input, 2)

    @node(name="grounded_report")
    def report(node_input: dict):
        evidence, seen = [], set()
        for branch in node_input.values():
            for item in branch.get("evidence", []):
                if item["url"] not in seen:
                    seen.add(item["url"])
                    evidence.append(item)
        return {"citations": [item["url"] for item in evidence], "evidence": evidence}

    join = JoinNode(name="research_join")
    workflow = Workflow(name="deep_search", max_concurrency=3, edges=[
        ("START", prepare), (prepare, (one, two, three)), ((one, two, three), join), (join, report),
    ])
    return App(name="pesquisador_agent", root_agent=workflow,
               plugins=[LocalGuardrailPlugin(Path.cwd()), ResearchToolGuard()], events_compaction_config=EventsCompactionConfig(
                   token_threshold=16000, event_retention_size=5,
                   summarizer=FlushBeforeCompaction(db_path, summarizer, app_name=app_name,
                                                    user_id=user_id, session_id=session_id)))
