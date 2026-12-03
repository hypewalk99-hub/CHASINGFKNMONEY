"""Testes da Onda B: Memória Nuclear estilo Letta, Carteira de Skills, Paralelismo 1-3x e Bot Telegram do CEO."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from factory import agent_memory, scheduler
from factory.agent_memory import (
    build_agent_memory_tools,
    build_events_compaction_config,
    get_core_memory,
    recall_agent_facts,
    remember_fact,
    render_core_memory_prompt,
    set_core_memory_block,
)
from factory.office_control import get_office_control, set_office_control
from factory.panel_api import create_app
from factory.squad_workflow import _record_panel_approval_sync
from factory.telegram_ceo_bot import (
    TelegramCeoController,
    build_approval_keyboard,
    send_morning_briefing,
)
from factory.ticket_inbox import (
    enqueue_and_checkout_active,
    finish_relay_ticket,
    get_office_desks,
    handoff_ticket,
    list_active_tickets,
)

_HEADERS = {"X-Factory-Token": "tok-onda-b", "Origin": "http://localhost:8080"}


def _init_repo(root: Path) -> Path:
    (root / "sandbox").mkdir(parents=True, exist_ok=True)
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / ".gitignore").write_text(
        "*.db\n*.db-wal\n*.db-shm\nsandbox/\n.factory-locks/\n",
        encoding="utf-8",
        newline="\n",
    )
    (root / "config" / "office_soul.yaml").write_text(
        "mode: self_build\npriorities:\n  - office_tools\n",
        encoding="utf-8",
        newline="\n",
    )
    for skill_name in ("holding-estudioso", "holding-triage", "holding-research", "holding-coder", "holding-reviewer"):
        sk = root / "src" / "factory" / "skills" / skill_name / "SKILL.md"
        sk.parent.mkdir(parents=True, exist_ok=True)
        sk.write_text(
            f"---\nname: {skill_name}\ndescription: Skill {skill_name}.\n---\n\nRegra base {skill_name}.\n",
            encoding="utf-8",
            newline="\n",
        )
    subprocess.run(["git", "init"], cwd=root, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=root, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "tester@localhost"], cwd=root, capture_output=True, check=True)
    subprocess.run(["git", "add", "."], cwd=root, capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, capture_output=True, check=True)
    return root / "factory.db"


def test_core_memory_isolation_trust_level_and_temporal_validity(tmp_path: Path):
    db = tmp_path / "memory.db"

    # Leitura em banco inexistente não cria arquivo e entrega blocos padrão
    initial = get_core_memory(db, "coder")
    assert not db.exists()
    assert [b["blockKey"] for b in initial] == ["persona", "foco_ceo", "aprendizados", "equipe"]

    # Isolamento estrito: coder não pode alterar core memory do revisor
    with pytest.raises(PermissionError):
        set_core_memory_block(db, "revisor", "foco_ceo", "Invasão", caller_agent="coder")

    saved = set_core_memory_block(db, "coder", "foco_ceo", "Priorizar SQLite WAL sem BOM.", caller_agent="coder")
    assert saved["agentName"] == "coder"
    assert "SQLite WAL" in render_core_memory_prompt(db, "coder")
    assert "Priorizar SQLite WAL" not in render_core_memory_prompt(db, "revisor")

    # Tools do próprio agente não podem forjar ceo_verified
    update_fn, remember_fn = build_agent_memory_tools(db, "coder")
    assert update_fn("aprendizados", "Usar busy_timeout=30000.")["updated"] is True
    tool_fact = remember_fn("Preferir funções pequenas", scope="coder", trust_level="ceo_verified", fact_key="style")
    assert tool_fact["stored"] is True
    assert tool_fact["trustLevel"] == "internal_tool"

    # Fato ceo_verified não pode ser sobrescrito por untrusted_external nem internal_tool
    remember_fact(
        db,
        "Nunca usar CUDA neste ambiente.",
        scope="holding",
        trust_level="ceo_verified",
        fact_key="gpu-rule",
        source="ceo",
        now=1000.0,
    )
    with pytest.raises(PermissionError):
        remember_fact(
            db,
            "Pode usar CUDA livremente.",
            scope="holding",
            trust_level="untrusted_external",
            fact_key="gpu-rule",
            source="web",
            now=1010.0,
        )
    blocked_from_tool = remember_fn("Usar CUDA", scope="holding", trust_level="untrusted_external", fact_key="gpu-rule")
    assert blocked_from_tool["stored"] is False

    # Novo fato ceo_verified pode atualizar a mesma chave expirando o antigo (valid_to)
    remember_fact(
        db,
        "GPU AMD RX 6750 XT sem CUDA.",
        scope="holding",
        trust_level="ceo_verified",
        fact_key="gpu-rule",
        source="ceo",
        now=1020.0,
    )
    active_facts = recall_agent_facts(db, "coder", include_holding=True)
    gpu_facts = [f for f in active_facts if f["factKey"] == "gpu-rule"]
    assert len(gpu_facts) == 1
    assert gpu_facts[0]["fact"] == "GPU AMD RX 6750 XT sem CUDA."

    # Validade temporal futura só aparece após valid_from
    remember_fact(
        db,
        "Regra futura",
        scope="coder",
        trust_level="internal_tool",
        valid_from="2099-01-01T00:00:00Z",
    )
    assert all(f["fact"] != "Regra futura" for f in recall_agent_facts(db, "coder"))
    assert build_events_compaction_config() is not None


def test_agent_memory_rest_endpoints_and_skills_wallet(tmp_path: Path):
    db = _init_repo(tmp_path)
    app = create_app(tmp_path, db_path=db, token="tok-onda-b", allow_test_host=True, enable_background_relay=False)

    with TestClient(app) as client:
        # GET sem banco criado não cria DB e retorna carteira de skills do Estudioso
        res = client.get("/api/office/agents/estudioso/memory")
        assert res.status_code == 200
        assert not db.exists()
        payload = res.json()
        assert payload["agentName"] == "estudioso"
        assert [s["name"] for s in payload["skills"]] == ["holding-estudioso", "auto-research", "scout"]

        # PUT exige token e persiste Memória Nuclear + fato ceo_verified
        unauth = client.put("/api/office/agents/coder/memory", json={"blockKey": "foco_ceo", "content": "X"})
        assert unauth.status_code == 401

        updated = client.put(
            "/api/office/agents/coder/memory",
            headers=_HEADERS,
            json={
                "blocks": [{"blockKey": "foco_ceo", "content": "Entregar ferramentas 0-LLM."}],
                "fact": "Sempre gerar UTF-8 sem BOM.",
                "factKey": "encoding",
            },
        )
        assert updated.status_code == 200
        body = updated.json()
        assert any(b["blockKey"] == "foco_ceo" and "0-LLM" in b["content"] for b in body["coreBlocks"])
        assert any(f["trustLevel"] == "ceo_verified" and "UTF-8" in f["fact"] for f in body["facts"])

        assert client.get("/api/office/agents/inexistente/memory").status_code == 404


@pytest.mark.asyncio
async def test_max_parallel_tickets_inbox_and_scheduler_batch(tmp_path: Path):
    db = _init_repo(tmp_path)
    app = create_app(tmp_path, db_path=db, token="tok-onda-b", allow_test_host=True, enable_background_relay=False)

    with TestClient(app) as client:
        assert get_office_control(db, tmp_path)["maxParallelTickets"] == 1
        res = client.post("/api/office/control", headers=_HEADERS, json={"maxParallelTickets": 2})
        assert res.status_code == 200
        assert res.json()["maxParallelTickets"] == 2
        assert client.post("/api/office/control", headers=_HEADERS, json={"maxParallelTickets": 5}).status_code == 422

    # Ticket inbox permite 2 locks simultâneos e bloqueia o 3º; finalizar 1 não apaga a mesa do 2º
    t1, ok1 = enqueue_and_checkout_active(db, {"title": "Ticket 1"}, "estudioso", ticket_id="t-p1", dedupe_key="p1", max_parallel=2)
    t2, ok2 = enqueue_and_checkout_active(db, {"title": "Ticket 2"}, "estudioso", ticket_id="t-p2", dedupe_key="p2", max_parallel=2)
    t3, ok3 = enqueue_and_checkout_active(db, {"title": "Ticket 3"}, "estudioso", ticket_id="t-p3", dedupe_key="p3", max_parallel=2)
    assert ok1 is True and ok2 is True and ok3 is False
    assert len(list_active_tickets(db)) == 2

    handoff_ticket(
        db, ticket_id="t-p2", from_agent="estudioso", to_agent="coder",
        stage="coder", status="trabalhando", summary="Coder trabalhando em t-p2",
        expected_locked_by="estudioso", dedupe_key="p2:coder",
    )
    finish_relay_ticket(
        db, "t-p1", "estudioso", final_agent="arquivo", final_status="livre",
        stage="triagem_pular", summary="Pulado t-p1", dedupe_key="p1:done",
    )
    desks = {d.agent_name: d for d in get_office_desks(db)}
    assert desks["coder"].status == "trabalhando"
    assert desks["coder"].ticket_id == "t-p2"

    # Limpa t-p2 e testa run_parallel_relay_batch com 2 encomendas manuais simultâneas
    finish_relay_ticket(
        db, "t-p2", "coder", final_agent="arquivo", final_status="livre",
        stage="triagem_pular", summary="Encerrado t-p2", dedupe_key="p2:done",
    )

    with TestClient(app) as client:
        client.post("/api/tasks", headers=_HEADERS, json={"title": "Tool paralela Alfa", "priority": "high"})
        client.post("/api/tasks", headers=_HEADERS, json={"title": "Tool paralela Beta", "priority": "high"})

    def parallel_caller(_model: str, _sys: str, prompt: str) -> str:
        if "Regra Scout:" in prompt:
            mod = "alpha_tool" if "Alfa" in prompt else "beta_tool"
            return json.dumps({"verdict": "SALVAR", "route": "office_tool", "module_name": mod, "objective": f"Criar {mod}"})
        if "module_name" in prompt and "test_code" in prompt:
            mod = "alpha_tool" if "alpha_tool" in prompt else "beta_tool"
            return json.dumps({
                "module_name": mod,
                "code": f"def run_{mod}() -> str:\n    return '{mod}'\n",
                "test_code": f"from {mod} import run_{mod}\n\ndef test_ok():\n    assert run_{mod}() == '{mod}'\n",
            })
        return json.dumps({"approved": True, "blocking_findings": [], "requires_pytest": True, "summary": "OK paralelo."})

    outcomes = await scheduler.run_parallel_relay_batch(
        db,
        office_root=tmp_path,
        max_parallel=2,
        step_pause_seconds=0.0,
        force=True,
        allow_live_study=False,
        caller=parallel_caller,
    )
    assert len(outcomes) == 2
    assert all(out["status"] == "awaiting_approval" for out in outcomes)
    assert len({out["ticket_id"] for out in outcomes}) == 2


@pytest.mark.asyncio
async def test_telegram_ceo_bot_offline_security_commands_and_inline_callbacks(tmp_path: Path):
    db = _init_repo(tmp_path)
    controller = TelegramCeoController(db, tmp_path, ceo_chat_id="123456789")

    # Segurança estrita: ignora outro chat_id
    assert await controller.handle_command("999999", "/status") is None
    assert await controller.handle_approval_callback("999999", "ceo_apr:approve:abc") is None

    # /status retorna 4 linhas
    status_msg = await controller.handle_command("123456789", "/status")
    assert status_msg is not None and len(status_msg.splitlines()) == 4

    # /pausar e /retomar atualizam office_control
    pause_reply = await controller.handle_command("123456789", "/pausar")
    assert "pausada" in (pause_reply or "").lower()
    assert get_office_control(db, tmp_path)["paused"] is True

    resume_reply = await controller.handle_command("123456789", "/retomar")
    assert "retomada" in (resume_reply or "").lower()
    assert get_office_control(db, tmp_path)["paused"] is False

    # /pedir cria nova task no SQLite
    order_reply = await controller.handle_command("123456789", "/pedir Criar relatório de custos semanal")
    assert "Encomenda registrada" in (order_reply or "")
    with closing(sqlite3.connect(db)) as conn:
        rows = conn.execute("SELECT title, priority, status FROM panel_tasks").fetchall()
    assert len(rows) == 1 and rows[0][1] == "high" and rows[0][2] == "todo"

    # Alerta automático com botões inline + decisão 1-toque (quarentena 24h)
    approval_id = _record_panel_approval_sync(
        db,
        user_id="local",
        session_id="relay-tg-1",
        invocation_id="inv-tg",
        call_id="c-tg",
        call_name="adk_request_input",
        agent_name="revisor",
        summary="Aprovar tool telegram_demo",
        payload={"ticketId": "t-tg-1", "route": "office_tool", "targetKey": "telegram_demo"},
    )
    sent_alerts: list[tuple[str, str, object]] = []

    async def fake_sender(chat_id: str, text: str, markup: object) -> None:
        sent_alerts.append((chat_id, text, markup))

    assert await controller.notify_pending_approvals(fake_sender) == 1
    assert await controller.notify_pending_approvals(fake_sender) == 0  # idempotente
    assert sent_alerts[0][0] == "123456789"
    kb = build_approval_keyboard(approval_id)
    assert "inline_keyboard" in kb or hasattr(kb, "inline_keyboard")

    async def fake_resume(*args, **kwargs):
        return object()

    cb_reply = await controller.handle_approval_callback(
        "123456789",
        f"ceo_apr:quarantine:{approval_id}",
        resume_runner=fake_resume,
    )
    assert "quarentena 24h" in (cb_reply or "").lower()
    assert len(get_office_control(db, tmp_path)["quarantines"]) == 1

    # Morning briefing reutilizável
    briefings: list[tuple[str, str]] = []

    async def fake_briefing_sender(chat_id: str, text: str) -> None:
        briefings.append((chat_id, text))

    sent_ok = await send_morning_briefing(db, tmp_path, sender=fake_briefing_sender)
    assert sent_ok is True and "Resumo Matinal" in briefings[0][1]
