"""Testes cirúrgicos para SQLiteMemoryService no Runner, cooldown 5m da triagem em turbo e fila do revisor."""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest
from google.adk.apps import App
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.sessions import InMemorySessionService
from google.genai import types

from factory import agents
from factory.collaboration_hall import post_hall_message
from factory.db import initialize_db
from factory.governance_gate import list_quality_reviews
from factory.guardrails import LocalGuardrailPlugin
from factory.living_desk_runner import create_living_desk_runner
from factory.living_dispatch import AUTONOMOUS_COOLDOWN_SECONDS, run_desk_dispatch
from factory.living_team import run_living_team_round
from factory.memory import SQLiteMemoryService
from factory.office_control import set_office_control
from factory.team_roster import delegate_to_teammate
from factory.work_products import list_work_products, record_work_product


@pytest.mark.asyncio
async def test_living_desk_runner_wires_sqlite_memory_service_for_load_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LITELLM_API_KEY", raising=False)
    db = tmp_path / "factory.db"
    await initialize_db(db)

    mem_service = SQLiteMemoryService(db)
    await mem_service.upsert_compiled_note(
        app_name="living-team",
        user_id="office",
        session_id="seed-sess",
        event_id="ev-1",
        compiled_truth="SQLite WAL concurrency verified for Windows 11 workers.",
        url="https://example.org/sqlite-wal",
    )

    seen_tool_responses: list[dict] = []

    class _LoadMemoryLlm(BaseLlm):
        async def generate_content_async(self, llm_request, stream=False):
            tool_resps = [
                part.function_response
                for content in (llm_request.contents or [])
                for part in (content.parts or [])
                if part.function_response is not None
            ]
            if not tool_resps:
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[
                            types.Part(
                                function_call=types.FunctionCall(
                                    id="call-load-mem-1",
                                    name="load_memory",
                                    args={"query": "SQLite WAL"},
                                )
                            )
                        ],
                    )
                )
            else:
                seen_tool_responses.append(dict(tool_resps[-1].response or {}))
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[types.Part(text="Memória consultada com sucesso.")],
                    )
                )

    monkeypatch.setattr(agents, "create_model", lambda alias: _LoadMemoryLlm(model=alias))
    estudioso = agents.build_estudioso_agent()
    app = App(
        name="living-team",
        root_agent=estudioso,
        plugins=[LocalGuardrailPlugin(tmp_path, allowed_tools={"load_memory"})],
    )
    sessions = InMemorySessionService()
    await sessions.create_session(app_name="living-team", user_id="office", session_id="living-estudioso-test")
    runner = create_living_desk_runner(app, db, sessions)
    assert isinstance(runner.memory_service, SQLiteMemoryService)

    texts: list[str] = []
    msg = types.Content(role="user", parts=[types.Part.from_text(text="Consulte SQLite WAL na memória.")])
    async for ev in runner.run_async(
        user_id="office",
        session_id="living-estudioso-test",
        new_message=msg,
    ):
        for part in (getattr(getattr(ev, "content", None), "parts", None) or []):
            if getattr(part, "text", None):
                texts.append(part.text)

    assert any("Memória consultada com sucesso" in t for t in texts)
    assert len(seen_tool_responses) == 1
    assert "SQLite WAL concurrency verified" in str(seen_tool_responses[0])


@pytest.mark.asyncio
async def test_triage_autonomous_cooldown_enforced_for_5m_even_in_turbo(tmp_path: Path) -> None:
    db = tmp_path / "factory.db"
    await initialize_db(db)
    set_office_control(db, office_root=tmp_path, paused=False, cadence_mode="turbo", living_team_mode=True)

    now = time.time()
    triage_calls = 0

    async def _triage_spy(ctx: dict) -> dict:
        nonlocal triage_calls
        if ctx["agentName"] == "triagem":
            triage_calls += 1
            return {
                "outputText": "Fila consolidada com prioridades atualizadas.",
                "evidence": {"tool_calls": 1},
                "novelty": True,
                "productType": "autonomous_output",
                "title": "Entrega · Triagem",
                "summary": "Fila consolidada com prioridades atualizadas.",
            }
        return {"outputText": "Sem novidades", "evidence": {}, "novelty": False}

    # 1a execução autônoma roda mesmo se caller tentar passar cooldown_seconds < 300
    r1 = await run_desk_dispatch(
        db,
        tmp_path,
        tmp_path / "sandbox",
        "triagem",
        llm_executor=_triage_spy,
        cooldown_seconds=10.0,
        now=now,
    )
    assert r1["status"] == "ok"
    assert triage_calls == 1

    # 20s depois, mesmo em turbo / cooldown_seconds=10.0, triagem deve permanecer em cooldown de 5 min
    r2 = await run_desk_dispatch(
        db,
        tmp_path,
        tmp_path / "sandbox",
        "triagem",
        llm_executor=_triage_spy,
        cooldown_seconds=10.0,
        now=now + 20.0,
    )
    assert r2["status"] == "cooldown"
    assert r2["cooldownRemaining"] >= AUTONOMOUS_COOLDOWN_SECONDS - 25.0
    assert triage_calls == 1

    # Rodada completa da Equipe Viva em turbo também respeita o cooldown individual da triagem
    round_out = await run_living_team_round(db, office_root=tmp_path, llm_executor=_triage_spy)
    by_agent = {item["agent"]: item for item in round_out["executed"]}
    assert by_agent["triagem"]["status"] == "cooldown"
    assert triage_calls == 1

    # Tarefa real delegada fura o cooldown autônomo imediatamente
    delegated = delegate_to_teammate(
        db, "estudioso", "triagem", "Classificar bug urgente", "Priorizar correção.", now=now + 30.0
    )
    assert delegated["ok"] is True
    r3 = await run_desk_dispatch(
        db,
        tmp_path,
        tmp_path / "sandbox",
        "triagem",
        llm_executor=_triage_spy,
        cooldown_seconds=10.0,
        now=now + 35.0,
    )
    assert r3["status"] == "ok"
    assert triage_calls == 2

    # Após passar 301s do último turno autônomo, volta a rodar missão autônoma
    r4 = await run_desk_dispatch(
        db,
        tmp_path,
        tmp_path / "sandbox",
        "triagem",
        llm_executor=_triage_spy,
        cooldown_seconds=10.0,
        now=now + 301.0,
    )
    assert r4["status"] == "ok"
    assert triage_calls == 3


@pytest.mark.asyncio
async def test_revisor_consumes_pending_review_queue_and_transitions_hall_cards(tmp_path: Path) -> None:
    db = tmp_path / "factory.db"
    await initialize_db(db)
    set_office_control(db, office_root=tmp_path, paused=False, cadence_mode="turbo", living_team_mode=True)

    wp_ok = record_work_product(
        db,
        product_type="code_patch",
        agent_name="coder",
        title="Correção de lock WAL",
        summary="Adicionado timeout e teste determinístico para SQLite WAL.",
        files_changed=[],
        review_state="pending_review",
        ticket_id="t-good-1",
    )
    post_hall_message(
        db,
        card_key="t-good-1",
        agent_name="coder",
        summary="Aguardando revisão do Aegis.",
        ticket_id="t-good-1",
        title="Correção de lock WAL",
        stage="review",
        handoff={"goal": "Lock WAL", "currentResult": "Pronto", "doneWhen": "Aegis aprovar", "nextOwner": "revisor"},
        enforce_lock=False,
    )

    wp_empty = record_work_product(
        db,
        product_type="autonomous_output",
        agent_name="triagem",
        title="Entrega · Triagem",
        summary="Sem novidades",
        files_changed=[],
        review_state="pending_review",
        ticket_id="t-empty-2",
    )
    post_hall_message(
        db,
        card_key="t-empty-2",
        agent_name="triagem",
        summary="Triagem: Sem novidades",
        ticket_id="t-empty-2",
        title="Entrega · Triagem",
        stage="review",
        handoff={"goal": "Triagem", "currentResult": "Sem novidades", "doneWhen": "Revisão", "nextOwner": "revisor"},
        enforce_lock=False,
    )

    # Card órfão em stage='review' sem work_product correspondente
    post_hall_message(
        db,
        card_key="orphan-card-3",
        agent_name="pesquisador",
        summary="Dossiê com evidências verificadas para análise.",
        ticket_id="orphan-card-3",
        title="Dossiê pesquisado",
        stage="review",
        handoff={"goal": "Dossiê", "currentResult": "Evidências anexadas", "doneWhen": "Aegis", "nextOwner": "revisor"},
        enforce_lock=False,
    )

    # Executa revisor via dispatch padrão (sem precisar de LLM externo)
    res = await run_desk_dispatch(db, tmp_path, tmp_path / "sandbox", "revisor")
    assert res["status"] == "ok"
    assert res["workProduct"]["reviewState"] == "none"

    reviews = list_quality_reviews(db, limit=20)
    by_target = {r["targetId"]: r for r in reviews}
    assert by_target["t-good-1"]["reviewer"] == "aegis"
    assert by_target["t-good-1"]["status"] == "approved"
    assert by_target["t-empty-2"]["status"] == "rejected"
    assert by_target["orphan-card-3"]["status"] == "approved"

    wps = {w["id"]: w for w in list_work_products(db, limit=20)}
    assert wps[wp_ok["id"]]["reviewState"] == "approved"
    assert wps[wp_empty["id"]]["reviewState"] == "needs_changes"
    assert list_work_products(db, limit=20, review_state="pending_review") == []

    with closing(sqlite3.connect(db)) as conn:
        conn.row_factory = sqlite3.Row
        stages = {
            r["card_key"]: r["stage"]
            for r in conn.execute("SELECT card_key, stage FROM collaboration_hall_cards").fetchall()
        }
    assert stages["t-good-1"] == "done"
    assert stages["orphan-card-3"] == "done"
    assert stages["t-empty-2"] == "discussion"

    # Sem novos pending_review, próximo disparo entra em cooldown (zero loop de auto-revisão)
    res2 = await run_desk_dispatch(db, tmp_path, tmp_path / "sandbox", "revisor")
    assert res2["status"] == "cooldown"
