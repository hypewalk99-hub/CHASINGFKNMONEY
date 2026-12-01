"""Testes offline para Cockpit 0-LLM, telemetria de cota, propostas de agentes e Painel Visual."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from factory.agent_factory import AgentSpec, list_agent_proposals, propose_agent_in_db
from factory.benchmark_eval import evaluate_skill
from factory.ceo_panel import create_app
from factory.cockpit import build_codex_briefing, build_gemini_handoff, collect_status, format_status_md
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
