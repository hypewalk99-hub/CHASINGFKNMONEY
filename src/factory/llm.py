"""Modelos acessados pelo proxy LiteLLM da fábrica."""

import os
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from google.adk.models.lite_llm import LiteLlm

DEFAULT_LITELLM_BASE_URL = "http://127.0.0.1:4000/v1"
TRIAGE_MODEL = "holding-triage-free"
FAST_MODEL = "holding-fast-free"
CODE_MODEL = "holding-code-free"
MEDIA_MODEL = "holding-media-free"
MODEL_ALIASES = (TRIAGE_MODEL, FAST_MODEL, CODE_MODEL, MEDIA_MODEL)
SMALL_OLLAMA_MODEL = "gemma3:4b"
_SMALL_OLLAMA_ALLOWED_MODES = frozenset({"triage", "summary", "safe_pause"})


def resolve_litellm_config_path(root: Path | None = None) -> Path:
    """Resolve o YAML do LiteLLM: LITELLM_CONFIG_PATH > config local > exemplo."""
    base = Path(root or Path.cwd()).resolve()
    configured = os.getenv("LITELLM_CONFIG_PATH", "").strip()
    if configured:
        candidate = Path(configured)
        return candidate if candidate.is_absolute() else (base / candidate)
    local_cfg = base / "config" / "litellm_combos.yaml"
    if local_cfg.is_file():
        return local_cfg
    return base / "config" / "litellm_combos.example.yaml"


class UnsafeOllamaFallbackError(RuntimeError):
    """O fallback pequeno não pode atender este modo de execução."""


def ollama_fallback_allowed(
    model_name: str,
    task_mode: str,
    *,
    destructive_tool_calling: bool = False,
) -> bool:
    """Permite gemma3:4b somente em triagem, resumo ou pausa segura."""
    normalized_model = model_name.casefold().rsplit("/", 1)[-1]
    if normalized_model != SMALL_OLLAMA_MODEL:
        return True
    return task_mode.casefold() in _SMALL_OLLAMA_ALLOWED_MODES and not destructive_tool_calling


def validate_selected_model(
    model_name: str,
    task_mode: str,
    *,
    destructive_tool_calling: bool = False,
) -> None:
    """Retém resposta do fallback inseguro antes que o ADK a processe."""
    if not ollama_fallback_allowed(
        model_name, task_mode, destructive_tool_calling=destructive_tool_calling
    ):
        raise UnsafeOllamaFallbackError(
            "gemma3:4b é permitido somente para triagem, resumo curto ou pausa segura."
        )


def create_model(
    alias: str,
    *,
    task_mode: str | None = None,
    destructive_tool_calling: bool = False,
) -> "LiteLlm":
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

    effective_mode = task_mode or {
        TRIAGE_MODEL: "triage",
        CODE_MODEL: "code_edit",
    }.get(alias, "general")

    class ActivityClient(LiteLLMClient):
        async def acompletion(self, model, messages, tools, **kwargs):
            async with track_async_model_call(alias) as call:
                response = await super().acompletion(model, messages, tools, **kwargs)
                selected_model = getattr(response, "model", None)
                if isinstance(selected_model, str):
                    validate_selected_model(
                        selected_model,
                        effective_mode,
                        destructive_tool_calling=destructive_tool_calling,
                    )
                call.observe(
                    selected_model, getattr(response, "_response_headers", None),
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
