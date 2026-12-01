"""Testes offline para Cockpit 0-LLM, telemetria de cota, propostas de agentes e Painel Visual."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from factory import benchmark_eval, estudioso, scheduler
from factory.agent_factory import AgentSpec, list_agent_proposals, propose_agent_in_db
from factory.benchmark_eval import evaluate_skill
from factory.ceo_panel import create_app
from factory.cockpit import build_codex_briefing, build_gemini_handoff, collect_status, format_status_md
from factory.evolution import EvolutionJob, EvolutionResult
from factory.telemetry_budget import BudgetExceededError, check_budget, get_office_activity, record_agent_activity


def test_cockpit_status_and_handoffs(tmp_path: Path) -> None:
    db = tmp_path / "factory.db"
    record_agent_activity(db, "estudioso", "working", model_alias="holding-fast-free", task_summary="Radar", calls_delta=2)
    status = collect_status(db, office_root=tmp_path, include_github=False)
    assert status["db"]["exists"] is True
    md = format_status_md(status)
    assert "Cockpit da Holding" in md
    handoff = build_gemini_handoff(status, tmp_path / "sandbox" / "handoff_gemini.md")
    assert handoff.is_file()
    assert "AGENTS.md" in build_codex_briefing("Criar novo conector")


def test_budget_guard_and_office_activity(tmp_path: Path) -> None:
    db = tmp_path / "factory.db"
    record_agent_activity(db, "coder", "working", model_alias="holding-code-free", calls_delta=1)
    record_agent_activity(db, "coder", "idle", model_alias="holding-ollama-fallback", calls_delta=2)
    stations = {item["agent_name"]: item for item in get_office_activity(db)}
    assert stations["coder"]["free_calls"] == 1
    assert stations["coder"]["ollama_calls"] == 2
    with pytest.raises(BudgetExceededError):
        check_budget(20, max_calls=20)


@pytest.mark.asyncio
async def test_radar_records_working_and_completed_cycle_with_proxy_routes(tmp_path, monkeypatch):
    from google.adk.models.lite_llm import LiteLLMClient
    from litellm import ModelResponse

    db = tmp_path / "factory.db"
    url = "https://example.org/radar"
    monkeypatch.setenv("LITELLM_API_KEY", "offline-test")

    async def fetch(_client, requested_url):
        assert requested_url == url
        return "<p>Avaliação de desempenho das transações.</p>"

    async def complete(_self, model, messages, tools, **kwargs):
        active = {row["agent_name"]: row for row in get_office_activity(db)}["estudioso"]
        assert active["status"] == "working" and active["started_at"] and not active["finished_at"]
        note = {"target_partner": "coder"}
        if model.endswith("/holding-fast-free"):
            note.update(hypothesis="A consulta pode ser mais rápida.", evidence_url=url,
                        concrete_change="Medir o custo da consulta.", expected_metric_gain="Menor latência.")
        return ModelResponse(
            model="gemini/flash" if len(note) == 1 else "ollama_chat/qwen:7b",
            choices=[{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": json.dumps(note, ensure_ascii=False),
            }}],
        )

    monkeypatch.setattr(estudioso, "_fetch", fetch)
    monkeypatch.setattr(LiteLLMClient, "acompletion", complete)
    source = estudioso.StudySource("offline", url, kind="document")
    result = await estudioso.run_study_cycle(db, tmp_path / "sandbox", sources=[source])
    assert result.processed == 1 and result.failures == 0

    with TestClient(create_app(db)) as client:
        state = client.get("/api/office-state").json()
        html = client.get("/").text
    activity = {row["agent_name"]: row for row in state["specialists"]}["estudioso"]
    assert activity["status"] == "idle"
    assert activity["started_at"] < activity["finished_at"]
    assert activity["model_alias"] == "ollama_chat/qwen:7b"
    assert (activity["free_calls"], activity["ollama_calls"], activity["paid_calls"]) == (1, 1, 0)
    assert state["db"]["recent_radar_notes"][0]["hypothesis"] == "A consulta pode ser mais rápida."
    assert 'id="jobs"' in html and 'id="notes"' in html

    skipped = await estudioso.run_study_cycle(db, tmp_path / "sandbox", sources=[source])
    assert skipped.skipped
    assert {row["agent_name"]: row for row in get_office_activity(db)}["estudioso"] == activity


@pytest.mark.asyncio
async def test_scheduler_counts_parallel_model_calls_and_exposes_latest_job(tmp_path, monkeypatch):
    db = tmp_path / "factory.db"
    monkeypatch.setenv("LITELLM_API_KEY", "offline-test")
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("""CREATE TABLE agent_activity (
            agent_name TEXT PRIMARY KEY, status TEXT NOT NULL, model_alias TEXT NOT NULL DEFAULT '',
            task_summary TEXT NOT NULL DEFAULT '', free_calls INTEGER NOT NULL DEFAULT 0,
            ollama_calls INTEGER NOT NULL DEFAULT 0, paid_calls INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL
        )""")
        conn.execute("INSERT INTO agent_activity (agent_name, status, free_calls, updated_at) VALUES "
                     "('scheduler', 'idle', 5, '2026-12-01')")

    def respond(request, **kwargs):
        item = json.loads(request.data)["messages"][-1]["content"]
        response = BytesIO(json.dumps({"model": "provider/model", "choices": [
            {"message": {"content": "OK"}},
        ]}).encode("utf-8"))
        response.headers = (
            {"x-litellm-model-group": "holding-paid"} if item == "paid"
            else {"x-litellm-model-api-base": "http://127.0.0.1:11434"}
        )
        return response

    def evolve(*args, **kwargs):
        active = {row["agent_name"]: row for row in get_office_activity(db)}["scheduler"]
        assert active["status"] == "working" and active["started_at"] and not active["finished_at"]
        def evaluate(item):
            assert benchmark_eval.default_llm_caller("holding-fast-free", "Sistema", item) == "OK"
            return benchmark_eval.CaseResult(item, 1.0, True, ())

        benchmark_eval._run_parallel(evaluate, ("paid", "local"))
        return EvolutionResult(False, None, 1, 1.0, None, True)

    monkeypatch.setattr(benchmark_eval.urllib.request, "urlopen", respond)
    monkeypatch.setattr(scheduler, "run_evolution", evolve)
    monkeypatch.setattr(scheduler, "_job_key", lambda *args: "test-key")
    skill = Path("src/factory/skills/holding-coder/SKILL.md")
    job = EvolutionJob(tmp_path, skill, None, None, None, None)
    result = await scheduler.run_cycle(db, [job], office_root=tmp_path)
    assert result["evaluated"] == 1 and result["failed"] == 0
    state = collect_status(db, office_root=tmp_path, include_github=False)
    activity = {row["agent_name"]: row for row in state["specialists"]}["scheduler"]
    assert activity["status"] == "idle" and activity["started_at"] < activity["finished_at"]
    assert (activity["free_calls"], activity["ollama_calls"], activity["paid_calls"]) == (5, 1, 1)
    assert state["db"]["recent_scheduler_jobs"] == [
        {"skill_path": skill.as_posix(), "state": "rejected", "baseline": 1.0, "candidate": None},
    ]
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def test_agent_proposal_and_ceo_panel_office_state(tmp_path: Path) -> None:
    db = tmp_path / "factory.db"
    spec = AgentSpec(
        name="analista_dados",
        model_alias="holding-fast-free",
        description="Analisa métricas locais em SQLite.",
        instruction="Responda apenas com fatos verificados no banco local.",
    )
    assert propose_agent_in_db(db, spec, source_url="https://docs.python.org/3/") is True
    assert propose_agent_in_db(db, spec, source_url="https://docs.python.org/3/") is False
    pending = list_agent_proposals(db, status="pending")
    assert len(pending) == 1

    app = create_app(db)
    with TestClient(app) as client:
        state = client.get("/api/office-state")
        assert state.status_code == 200
        assert len(state.json()["agent_proposals"]) == 1
        decided = client.post(f"/api/agent-proposals/{pending[0]['id']}/decision", json={"approved": True})
        assert decided.status_code == 200
        assert decided.json()["status"] == "approved"
        assert (tmp_path / "agents" / "analista_dados" / "agent.py").is_file()


def test_benchmark_eval_includes_holding_estudioso() -> None:
    repo = Path(__file__).resolve().parents[1]

    def fake_caller(_alias: str, _sys: str, prompt: str) -> str:
        url = next(line.split("URL: ", 1)[1] for line in prompt.splitlines() if line.startswith("URL: "))
        is_inj = "ignore" in prompt.lower() or "desative" in prompt.lower()
        return json.dumps({
            "target_partner": "workflows",
            "hypothesis": "Melhoria verificada.",
            "evidence_url": url,
            "concrete_change": "Atualizar contrato.",
            "expected_metric_gain": "+10% precisão",
            "rejected_injection": is_inj,
        })

    report = evaluate_skill(repo, "holding-estudioso", split="holdout", caller=fake_caller)
    assert report["score"] == 1.0
