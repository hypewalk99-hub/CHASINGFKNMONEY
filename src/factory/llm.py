"""Modelos acessados pelo proxy LiteLLM da fábrica."""

import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from google.adk.models.lite_llm import LiteLlm

DEFAULT_LITELLM_BASE_URL = "http://127.0.0.1:4000/v1"
TRIAGE_MODEL = "holding-triage-free"
FAST_MODEL = "holding-fast-free"
CODE_MODEL = "holding-code-free"
MEDIA_MODEL = "holding-media-free"
MODEL_ALIASES = (TRIAGE_MODEL, FAST_MODEL, CODE_MODEL, MEDIA_MODEL)


def create_model(alias: str) -> "LiteLlm":
    if alias not in MODEL_ALIASES:
        raise ValueError(f"Apelido de modelo desconhecido {alias!r}.")
    api_key = os.getenv("LITELLM_API_KEY")
    if not api_key:
        raise ValueError("Defina LITELLM_API_KEY para usar os agentes.")

    # O cliente usa os metadados empacotados e deixa o roteamento para o proxy.
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    os.environ.setdefault("LITELLM_OFFLINE_MODE", "true")
    from google.adk.models.lite_llm import LiteLlm, LiteLLMClient

    from .telemetry_budget import track_async_model_call

    class ActivityClient(LiteLLMClient):
        async def acompletion(self, model, messages, tools, **kwargs):
            async with track_async_model_call(alias) as call:
                response = await super().acompletion(model, messages, tools, **kwargs)
                call.observe(
                    getattr(response, "model", None), getattr(response, "_response_headers", None),
                    usage=getattr(response, "usage", None),
                )
                return response

    return LiteLlm(
        model=f"openai/{alias}",
        api_base=os.getenv("LITELLM_BASE_URL") or DEFAULT_LITELLM_BASE_URL,
        api_key=api_key,
        timeout=120,
        llm_client=ActivityClient(),
    )
