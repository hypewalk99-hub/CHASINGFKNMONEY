from __future__ import annotations

import asyncio
import pickle
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from factory import telemetry_budget
from factory import memory
from factory.llm import (
    SMALL_OLLAMA_MODEL,
    UnsafeOllamaFallbackError,
    ollama_fallback_allowed,
    validate_selected_model,
)
from factory.telemetry_budget import (
    AliasCircuitBreaker,
    CircuitOpenError,
    track_async_model_call,
    track_model_call,
)


class _HttpFailure(RuntimeError):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


def test_alias_circuit_isolated_and_recovers_after_cooldown(monkeypatch):
    now = [100.0]
    breaker = AliasCircuitBreaker(
        failure_threshold=20,
        window_seconds=10.0,
        cooldown_seconds=30.0,
        clock=lambda: now[0],
    )
    monkeypatch.setattr(telemetry_budget, "_alias_circuit_breaker", breaker)

    for _ in range(20):
        with pytest.raises(_HttpFailure):
            with track_model_call("alias-A"):
                raise _HttpFailure(503)

    assert breaker.state("alias-A") == "open"
    assert breaker.cooldown_active("alias-A") is True
    with pytest.raises(CircuitOpenError):
        with track_model_call("alias-A"):
            pytest.fail("o alias aberto não deve chamar o proxy")

    with track_model_call("alias-B"):
        pass
    assert breaker.state("alias-B") == "closed"

    now[0] += 30.0
    assert breaker.state("alias-A") == "half_open"
    assert breaker.cooldown_active("alias-A") is False
    with track_model_call("alias-A"):
        pass
    assert breaker.state("alias-A") == "closed"


def test_circuit_counts_only_rate_limit_and_service_unavailable(monkeypatch):
    breaker = AliasCircuitBreaker(failure_threshold=2, window_seconds=10, cooldown_seconds=5)
    monkeypatch.setattr(telemetry_budget, "_alias_circuit_breaker", breaker)

    for status in (400, 401, 429):
        with pytest.raises(_HttpFailure):
            with track_model_call("alias-A"):
                raise _HttpFailure(status)
    assert breaker.state("alias-A") == "closed"

    with pytest.raises(_HttpFailure):
        with track_model_call("alias-A"):
            raise _HttpFailure(503)
    assert breaker.state("alias-A") == "open"


def test_async_model_calls_share_alias_breaker(monkeypatch):
    breaker = AliasCircuitBreaker(failure_threshold=1, window_seconds=10, cooldown_seconds=5)
    monkeypatch.setattr(telemetry_budget, "_alias_circuit_breaker", breaker)

    async def invoke():
        with pytest.raises(_HttpFailure):
            async with track_async_model_call("async-alias"):
                raise _HttpFailure(429)

    asyncio.run(invoke())
    assert breaker.state("async-alias") == "open"


@pytest.mark.parametrize("mode", ["triage", "summary", "safe_pause"])
def test_gemma_small_fallback_allowed_only_for_safe_modes(mode):
    assert ollama_fallback_allowed(f"ollama_chat/{SMALL_OLLAMA_MODEL}", mode)


@pytest.mark.parametrize("mode", ["code_edit", "tool_calling", "general", "media"])
def test_gemma_small_fallback_rejected_for_unsafe_or_unknown_modes(mode):
    assert not ollama_fallback_allowed(SMALL_OLLAMA_MODEL, mode)


def test_gemma_small_fallback_never_runs_destructive_tool_calls():
    assert not ollama_fallback_allowed(
        SMALL_OLLAMA_MODEL,
        "summary",
        destructive_tool_calling=True,
    )


def test_external_model_response_stays_available_in_general_mode():
    validate_selected_model("gemini/gemini-3.5-flash-lite", "general")


def test_gemma_response_is_stopped_before_return_for_code_or_destructive_tools():
    with pytest.raises(UnsafeOllamaFallbackError):
        validate_selected_model("ollama_chat/gemma3:4b", "code_edit")
    with pytest.raises(UnsafeOllamaFallbackError):
        validate_selected_model(
            "ollama_chat/gemma3:4b",
            "summary",
            destructive_tool_calling=True,
        )


def test_other_ollama_models_keep_existing_fallback_eligibility():
    assert ollama_fallback_allowed("ollama_chat/qwen2.5:7b", "code_edit")


def _slow_embedding(_model: str, _text: str) -> list[float]:
    time.sleep(0.15)
    return [0.1, 0.2]


def test_embedding_worker_is_lazy_picklable_and_does_not_block_event_loop(monkeypatch):
    embedder = memory.CPUEmbedder()
    assert embedder._executor is None
    assert pickle.loads(pickle.dumps(memory._encode_local_embedding)) is memory._encode_local_embedding
    monkeypatch.setattr(memory, "ProcessPoolExecutor", ThreadPoolExecutor)
    monkeypatch.setattr(memory, "_encode_local_embedding", _slow_embedding)

    async def check_loop_progress():
        ticks = 0

        async def ticker():
            nonlocal ticks
            deadline = asyncio.get_running_loop().time() + 0.15
            while asyncio.get_running_loop().time() < deadline:
                ticks += 1
                await asyncio.sleep(0.005)

        result, _ = await asyncio.gather(embedder.encode_async("hello"), ticker())
        assert result == [0.1, 0.2]
        assert ticks > 1
        await embedder.aclose()

    asyncio.run(check_loop_progress())


def test_missing_embedding_model_falls_back_without_sqlite_vec(tmp_path, monkeypatch):
    monkeypatch.setattr(memory, "ProcessPoolExecutor", ThreadPoolExecutor)
    monkeypatch.setattr(memory, "_encode_local_embedding", lambda _model, _text: None)
    backend = memory.SQLiteVecBackend(tmp_path / "factory.db")

    async def check_fallback():
        await backend.upsert(app_name="factory", user_id="local", session_id="s1",
                             event_id="e1", text="texto")
        assert await backend.search(app_name="factory", user_id="local", query="texto") == []
        await backend.embedder.aclose()

    asyncio.run(check_fallback())
