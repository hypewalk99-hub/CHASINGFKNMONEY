"""Testes do Modo Equipe Viva: diretório de time, delegação anti-loop, Mural de Ideias, freio de cota e 6 mesas."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from factory.agent_memory import get_core_memory, recall_agent_facts, render_core_memory_prompt
from factory.living_team import assess_quota_brake, run_living_team_round
from factory.office_control import get_office_control, set_office_control
from factory.panel_api import create_app
from factory.team_roster import (
    AGENT_SKILL_WALLET,
    delegate_to_teammate,
    propose_office_idea,
)
from factory.telemetry_budget import _Usage, _record_usage


def test_core_memory_includes_team_roster_directory(tmp_path: Path) -> None:
    db = tmp_path / "factory.db"
    for agent_name in AGENT_SKILL_WALLET:
        blocks = {b["blockKey"]: b["content"] for b in get_core_memory(db, agent_name)}
        assert "equipe" in blocks
        assert "delegate_to_teammate" in blocks["equipe"]
        assert "propose_office_idea" in blocks["equipe"]
        rendered = render_core_memory_prompt(db, agent_name)
        assert "- equipe:" in rendered


def test_delegate_to_teammate_dedupe_and_anti_loop(tmp_path: Path) -> None:
    db = tmp_path / "factory.db"
    now = 1_700_000_000.0

    # Bloqueia auto-delegação
    self_res = delegate_to_teammate(db, "estudioso", "estudioso", "Titulo", "Brief", now=now)
    assert self_res["ok"] is False
    assert self_res["reason"] == "self_delegation"

    # Delegação válida cria tarefa em panel_tasks
    ok_res = delegate_to_teammate(
        db, "estudioso", "pesquisador", "Verificar nova fonte Playwright", "Coletar evidências.", now=now
    )
    assert ok_res["ok"] is True
    assert ok_res["taskId"].startswith("del-")

    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute("SELECT title, status, assigned_agent FROM panel_tasks WHERE id = ?", (ok_res["taskId"],)).fetchone()
    assert row == ("Verificar nova fonte Playwright", "todo", "pesquisador")

    # Deduplicação por título
    dup = delegate_to_teammate(
        db, "estudioso", "pesquisador", "Verificar  nova fonte  Playwright", "Outro brief.", now=now + 10
    )
    assert dup["ok"] is False
    assert dup["reason"] == "duplicate_delegation"

    # Bloqueio de ping-pong mútuo dentro do cooldown de 30m
    loop_res = delegate_to_teammate(
        db, "pesquisador", "estudioso", "Devolver investigação", "Ping-pong.", now=now + 60
    )
    assert loop_res["ok"] is False
    assert loop_res["reason"] == "loop_blocked"


def test_propose_office_idea_rate_limit_and_ceo_board_endpoints(tmp_path: Path) -> None:
    db = tmp_path / "factory.db"
    now = 1_700_000_000.0

    first = propose_office_idea(
        db,
        "coder",
        "nova_ferramenta",
        "Criar checker 0-LLM de rotas React",
        "Evita links quebrados no painel antes do build.",
        effort="baixo",
        now=now,
    )
    assert first["ok"] is True

    # Dedupe por título mesmo por outro agente
    dup = propose_office_idea(
        db,
        "revisor",
        "nova_ferramenta",
        "Criar checker 0-LLM de rotas React",
        "Mesmo objetivo.",
        effort="baixo",
        now=now + 30,
    )
    assert dup["ok"] is False
    assert dup["reason"] == "duplicate_title"

    # Limite anti-spam 2h do mesmo agente
    spam = propose_office_idea(
        db,
        "coder",
        "nova_skill",
        "Outra ideia imediata do Coder",
        "Ganho secundário.",
        effort="médio",
        now=now + 600,
    )
    assert spam["ok"] is False
    assert spam["reason"] == "rate_limit_2h"

    # Após 2h volta a poder propor
    second = propose_office_idea(
        db,
        "coder",
        "nova_skill",
        "Skill de auditoria CSS",
        "Evita regressão visual.",
        effort="médio",
        now=now + 7205,
    )
    assert second["ok"] is True

    app = create_app(tmp_path, db_path="factory.db", token="tok-team", allow_test_host=True, enable_background_relay=False)
    client = TestClient(app)
    headers = {"X-Factory-Token": "tok-team"}

    listed = client.get("/api/office/ideas")
    assert listed.status_code == 200
    assert len(listed.json()["ideas"]) == 2

    # Aprovar ideia #1 vira encomenda real em panel_tasks
    approved = client.post(f"/api/office/ideas/{first['ideaId']}/approve", headers=headers)
    assert approved.status_code == 200
    assert approved.json()["idea"]["status"] == "approved"
    task_id = approved.json()["idea"]["taskId"]
    assert task_id == f"idea-{first['ideaId']}"

    tasks_res = client.get("/api/tasks").json()["tasks"]
    assert any(t["id"] == task_id and t["assignedAgent"] == "coder" for t in tasks_res)

    # Descartar ideia #2 salva motivo na memória nuclear/fatos como ceo_verified
    dismissed = client.post(
        f"/api/office/ideas/{second['ideaId']}/dismiss",
        json={"reason": "Não precisamos mexer em CSS agora"},
        headers=headers,
    )
    assert dismissed.status_code == 200
    assert dismissed.json()["idea"]["status"] == "dismissed"
    facts = recall_agent_facts(db, "coder", include_holding=False, limit=10)
    assert any("Não precisamos mexer em CSS agora" in f["fact"] and f["trustLevel"] == "ceo_verified" for f in facts)


@pytest.mark.asyncio
async def test_living_team_parallel_execution_and_quota_brake(tmp_path: Path) -> None:
    db = tmp_path / "factory.db"
    set_office_control(db, office_root=tmp_path, paused=False, cadence_mode="turbo", living_team_mode=True)
    assert get_office_control(db, tmp_path)["livingTeamMode"] is True

    started_agents: list[str] = []

    async def _make_handler(name: str):
        started_agents.append(name)
        await asyncio.sleep(0.02)
        return {"status": "ok", "detail": f"Missão {name} ok"}

    handlers = {
        name: (lambda _db, _off, _sb, n=name: _make_handler(n))
        for name in AGENT_SKILL_WALLET
    }
    round_out = await run_living_team_round(db, office_root=tmp_path, handlers=handlers)
    assert round_out["status"] == "completed"
    assert round_out["concurrencyUsed"] == 6
    assert set(started_agents) == set(AGENT_SKILL_WALLET)

    # Simula erro/cooldown recente do LiteLLM -> freio de cota reduz concorrência e muda marcha para econômico
    future_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 600.0))
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time()))
    _record_usage(
        db,
        _Usage(
            dedupe_key="cooldown-test-1",
            routine_id="r1",
            alias="coder",
            route="llm",
            recorded_at=now_iso,
            input_tokens=10,
            output_tokens=10,
            cost_usd=0.0,
            cooldown_until=future_iso,
        ),
    )

    brake = assess_quota_brake(db)
    assert brake["throttled"] is True
    assert brake["effectiveConcurrency"] == 1
    assert brake["recommendedCadence"] == "economico"

    throttled_out = await run_living_team_round(db, office_root=tmp_path, handlers=handlers)
    assert throttled_out["concurrencyUsed"] == 1
    assert get_office_control(db, tmp_path)["cadenceMode"] == "economico"
