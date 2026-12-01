"""Triagem com roteamento estruturado e caminho determinístico sem LLM."""

import json
from typing import Literal

from google.adk.agents import LlmAgent
from google.adk.agents.context import Context
from google.adk.events import Event
from google.adk.models import LlmResponse
from google.adk.workflow import Workflow, node
from google.genai import types
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .llm import TRIAGE_MODEL, create_model
from .guardrails import LocalGuardrailPlugin


class TriageDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    route: Literal["pytest", "git_status", "healthcheck", "research"]
    summary: str = Field(min_length=1, max_length=1000)


class SchemaSafeGuardrailPlugin(LocalGuardrailPlugin):
    """Inspeciona schema Pydantic como JSON sem modificar a requisição do modelo."""

    async def before_model_callback(self, *, callback_context, llm_request):
        config = llm_request.config
        schema = config.response_schema if config else None
        if isinstance(schema, type) and issubclass(schema, BaseModel):
            config = config.model_copy(update={"response_schema": schema.model_json_schema()})
            llm_request = llm_request.model_copy(update={"config": config})
        return await super().before_model_callback(callback_context=callback_context,
                                                   llm_request=llm_request)


def fast_path(text: str) -> TriageDecision | None:
    """Reconhece somente comandos exatos, sem interpretar argumentos arbitrários."""
    command = " ".join(text.strip().lower().split())
    routes = {"pytest": "pytest", "python -m pytest": "pytest", "git status": "git_status",
              "healthcheck": "healthcheck", "health check": "healthcheck"}
    route = routes.get(command)
    return TriageDecision(route=route, summary=command) if route else None


def _text(content: types.Content | str | None) -> str:
    if isinstance(content, str):
        return content
    return "".join(part.text or "" for part in (content.parts or [])) if content else ""


def before_triage(callback_context):
    decision = fast_path(_text(callback_context.user_content))
    if decision is None:
        return None
    callback_context.state["inference_call_count"] = 0
    return types.Content(role="model", parts=[types.Part(text=decision.model_dump_json())])


def _closed_response(*, callback_context, llm_response):
    """Resposta textual herdada recebe rota conservadora quando o proxy não envia JSON."""
    if llm_response.error_code or not llm_response.content:
        return None
    text = _text(llm_response.content)
    try:
        TriageDecision.model_validate_json(text)
    except (ValidationError, ValueError):
        fallback = TriageDecision(route="research", summary=text.strip()[:1000] or "Requer análise.")
        return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=fallback.model_dump_json())]))
    return None


def build_triage_agent(model=None) -> LlmAgent:
    return LlmAgent(name="triagem_agent", model=model if model is not None else create_model(TRIAGE_MODEL),
                    instruction="Classifique a tarefa e retorne route e summary em JSON.",
                    include_contents="none", tools=[], output_schema=TriageDecision,
                    generate_content_config=types.GenerateContentConfig(temperature=0.0, max_output_tokens=256),
                    before_agent_callback=before_triage, after_model_callback=_closed_response)


def build_triage_workflow(model=None) -> Workflow:
    agent = build_triage_agent(model)

    @node(name="classify_route", rerun_on_resume=True)
    async def classify(ctx: Context, node_input: types.Content):
        result = await ctx.run_node(agent, node_input=node_input)
        if isinstance(result, str):
            result = json.loads(result)
        decision = TriageDecision.model_validate(result)
        yield Event(output=decision.model_dump(mode="json"), route=decision.route)

    return Workflow(name="triage_workflow", edges=[("START", classify)])
