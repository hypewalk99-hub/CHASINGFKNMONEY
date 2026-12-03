"""Testes do Pacote 1: anti-loop, quarentena 24h, overlay baseline, panel_tasks e volante do CEO."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from factory.evolution import Analysis, Mutation, run_evolution
from factory.nightly_challenger import record_durable_lesson
from factory.office_control import (
    get_office_control,
    is_target_quarantined,
    record_target_outcome,
    set_office_control,
)
from factory.panel_api import create_app
from factory.scheduler import run_relay_once
from factory.self_build import diagnose_office_opportunities
from factory.squad_workflow import _record_panel_approval_sync, run_relay_cycle


def _init_repo(root: Path, soul_yaml: str = "mode: self_build\npriorities:\n  - evolution\n") -> Path:
    (root / "sandbox").mkdir(parents=True, exist_ok=True)
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / ".gitignore").write_text(
        "*.db\n*.db-wal\n*.db-shm\nnotifications.jsonl\nsandbox/\n.factory-locks/\n",
        encoding="utf-8",
        newline="\n",
    )
    (root / "config" / "office_soul.yaml").write_text(soul_yaml, encoding="utf-8", newline="\n")
    skill_dir = root / "src" / "factory" / "skills" / "holding-research"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: holding-research\ndescription: Pesquisa base.\n---\n\nTexto base da pesquisa.\n",
        encoding="utf-8",
        newline="\n",
    )
    subprocess.run(["git", "init"], cwd=root, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=root, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "tester@localhost"], cwd=root, capture_output=True, check=True)
    subprocess.run(["git", "add", "."], cwd=root, capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, capture_output=True, check=True)
    return root / "factory.db"


def test_diagnose_dedupe_ignores_new_lessons_and_skips_pending_approvals(tmp_path: Path):
    db = _init_repo(tmp_path)
    first = diagnose_office_opportunities(tmp_path, db, priorities=["evolution"])
    assert first is not None and first["skill_name"] == "holding-research"
    key_before = first["dedupe_key"]

    # Inserir nova durable_lesson NÃO deve alterar a chave da mesma skill
    record_durable_lesson(
        db,
        root_cause="Falha simulada",
        fix_applied="Nenhuma",
        preventive_rule="Regra de teste",
        source="self_test",
        dedupe_key="lesson-stable-1",
    )
    second = diagnose_office_opportunities(tmp_path, db, priorities=["evolution"])
    assert second is not None and second["dedupe_key"] == key_before

    # Se já existir aprovação pendente para o alvo, ele deve ser pulado
    _record_panel_approval_sync(
        db,
        user_id="local",
        session_id="relay-t-1",
        invocation_id="inv-1",
        call_id="c-1",
        call_name="adk_request_input",
        agent_name="revisor",
        summary="Aprovação pendente holding-research",
        payload={"ticketId": "t-1", "route": "evolution", "skillName": "holding-research", "targetKey": "holding-research"},
    )
    third = diagnose_office_opportunities(tmp_path, db, priorities=["evolution"])
    assert third is None


def test_quarantine_3x_auto_blocks_and_api_release_unblocks(tmp_path: Path):
    db = _init_repo(tmp_path)
    for idx in range(2):
        res = record_target_outcome(
            db, "holding-research", target_label="holding-research", succeeded=False, reason=f"Falha {idx+1}"
        )
        assert res["quarantined"] is False
    assert not is_target_quarantined(db, "holding-research")

    res3 = record_target_outcome(
        db, "holding-research", target_label="holding-research", succeeded=False, reason="Falha 3"
    )
    assert res3["quarantined"] is True
    assert is_target_quarantined(db, "holding-research")
    assert diagnose_office_opportunities(tmp_path, db, priorities=["evolution"]) is None

    app = create_app(tmp_path, db_path=db, token="tok-q", allow_test_host=True, enable_background_relay=False)
    with TestClient(app) as client:
        headers = {"X-Factory-Token": "tok-q", "Origin": "http://localhost:8080"}
        ctrl = client.get("/api/office/control").json()
        assert len(ctrl["quarantines"]) == 1
        assert ctrl["quarantines"][0]["targetKey"] == "holding-research"

        released = client.delete("/api/office/quarantine/holding-research", headers=headers)
        assert released.status_code == 200
        assert released.json()["released"] is True
        assert not is_target_quarantined(db, "holding-research")


def test_evolution_applies_overlay_before_baseline_and_skips_saturated_skill(tmp_path: Path):
    db = _init_repo(tmp_path)
    skill = Path("src/factory/skills/holding-research/SKILL.md")
    ov = tmp_path / "sandbox" / "self_build_overlay" / "skills" / "holding-research" / "SKILL.md"
    ov.parent.mkdir(parents=True, exist_ok=True)
    ov.write_text(
        "---\nname: holding-research\ndescription: Pesquisa base.\n---\n\nTexto ja promovido no overlay.\n",
        encoding="utf-8",
        newline="\n",
    )

    def holdout(wt: Path) -> float:
        text = (wt / skill).read_text(encoding="utf-8")
        if "Texto evolucao final." in text:
            return 1.0
        if "Texto ja promovido no overlay." in text:
            return 0.98
        return 0.50

    # Com saturation_threshold=0.97, deve detectar baseline=0.98 do overlay e pular sem chamar mutator!
    sat = run_evolution(
        tmp_path,
        skill,
        lambda _wt: pytest.fail("Executor não deveria rodar quando já saturada."),
        lambda _out: pytest.fail("Analyst não deveria rodar."),
        lambda _an, _txt: pytest.fail("Mutator não deveria rodar."),
        holdout,
        max_attempts=1,
        apply_overlay=True,
        saturation_threshold=0.97,
    )
    assert sat.saturated is True
    assert sat.accepted is False
    assert sat.baseline == 0.98
    assert sat.attempts == 0

    # Sem saturation_threshold, o baseline continua sendo medido a partir do overlay (0.98) e branch final tem HEAD^ == HEAD
    evo_ok = run_evolution(
        tmp_path,
        skill,
        lambda _wt: {"ok": True},
        lambda _out: Analysis(summary="Refinar", improve=True),
        lambda _an, _txt: Mutation(old="Texto ja promovido no overlay.", new="Texto evolucao final."),
        holdout,
        max_attempts=1,
        min_delta=0.01,
        apply_overlay=True,
    )
    assert evo_ok.accepted is True
    assert evo_ok.baseline == 0.98
    assert evo_ok.candidate == 1.0
    assert evo_ok.branch is not None
    head_sha = subprocess.run(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    parent_sha = subprocess.run(["git", "-C", str(tmp_path), "rev-parse", f"{evo_ok.branch}^"], capture_output=True, text=True, check=True).stdout.strip()
    assert parent_sha == head_sha


@pytest.mark.asyncio
async def test_pause_focus_manual_only_and_panel_tasks_lifecycle(tmp_path: Path):
    db = _init_repo(tmp_path, "mode: self_build\npriorities:\n  - office_tools\n")

    # GET /api/office/control não deve criar banco inexistente
    app = create_app(tmp_path, db_path=db, token="tok-ceo", allow_test_host=True, enable_background_relay=False)
    with TestClient(app) as client:
        headers = {"X-Factory-Token": "tok-ceo", "Origin": "http://localhost:8080"}
        ctrl_empty = client.get("/api/office/control")
        assert ctrl_empty.status_code == 200
        assert ctrl_empty.json()["paused"] is False
        assert not db.exists()

        # Pausar fábrica bloqueia ciclo sem chamar LLM
        paused = client.post("/api/office/control", headers=headers, json={"paused": True, "pauseReason": "Pausa de teste"})
        assert paused.status_code == 200 and paused.json()["paused"] is True

        cycle_paused = client.post("/api/office/cycle", headers=headers, json={"force": True})
        assert cycle_paused.status_code == 200 and cycle_paused.json() == {"triggered": False, "status": "paused"}

        llm_calls = 0

        def counting_caller(model: str, system: str, prompt: str) -> str:
            nonlocal llm_calls
            llm_calls += 1
            if "Regra Scout:" in prompt:
                return json.dumps({"verdict": "SALVAR", "route": "office_tool", "module_name": "ceo_order_tool", "objective": "Criar tool pedida pelo CEO"})
            if "module_name" in prompt and "test_code" in prompt:
                return json.dumps({
                    "module_name": "ceo_order_tool",
                    "code": "def ping_ceo() -> str:\n    return 'ok'\n",
                    "test_code": "from ceo_order_tool import ping_ceo\n\ndef test_ping():\n    assert ping_ceo() == 'ok'\n",
                })
            return json.dumps({"approved": True, "blocking_findings": [], "requires_pytest": True, "summary": "Tool aprovada."})

        relay_paused = await run_relay_once(db, office_root=tmp_path, force=True, allow_live_study=False, caller=counting_caller)
        assert relay_paused["status"] == "paused"
        assert llm_calls == 0

        # Retomar em modo manual_only: sem task manual, volta idle com 0 chamadas LLM
        client.post("/api/office/control", headers=headers, json={"paused": False, "focusMode": "manual_only"})
        relay_idle = await run_relay_once(db, office_root=tmp_path, force=True, allow_live_study=False, caller=counting_caller)
        assert relay_idle["status"] == "idle"
        assert llm_calls == 0

        # Criar encomenda manual -> entra em execução -> aprovação -> done
        created_task = client.post("/api/tasks", headers=headers, json={"title": "Criar utilitário ping CEO", "priority": "high"}).json()
        assert created_task["status"] == "todo"

        cycle_out = await run_relay_cycle(
            repo_path=tmp_path,
            db_path=db,
            sandbox_root=tmp_path / "sandbox",
            step_pause_seconds=0.0,
            allow_live_study=False,
            caller=counting_caller,
        )
        assert cycle_out["status"] == "awaiting_approval"
        in_prog = client.get(f"/api/tasks/{created_task['id']}").json()
        assert in_prog["status"] == "in_progress"

        # Verifica payload enriquecido de aprovação
        pending = client.get("/api/approvals?status=pending").json()["approvals"][0]
        assert pending["payload"]["riskLevel"] == "medio"
        assert "ping_ceo" in pending["payload"]["afterContent"]
        assert pending["payload"]["sourceTaskId"] == created_task["id"]

        # Aprovar fecha a task como done
        decided = client.post(
            f"/api/approvals/{cycle_out['approval_id']}",
            headers=headers,
            json={"decision": "approve"},
        )
        assert decided.status_code == 200
        done_task = client.get(f"/api/tasks/{created_task['id']}").json()
        assert done_task["status"] == "done"
        assert "Aprovado pelo CEO" in (done_task.get("resultSummary") or "")

        # Segunda encomenda: rejeitada pelo CEO com comentário -> grava durable_lesson + bloqueia task + quarentena
        task2 = client.post("/api/tasks", headers=headers, json={"title": "Segunda encomenda CEO", "priority": "high"}).json()
        cycle2 = await run_relay_cycle(
            repo_path=tmp_path,
            db_path=db,
            sandbox_root=tmp_path / "sandbox",
            step_pause_seconds=0.0,
            allow_live_study=False,
            caller=counting_caller,
        )
        assert cycle2["status"] == "awaiting_approval"
        rej = client.post(
            f"/api/approvals/{cycle2['approval_id']}",
            headers=headers,
            json={"decision": "reject", "comment": "Formato de saída fora do padrão esperado.", "quarantineHours": 24},
        )
        assert rej.status_code == 200
        assert rej.json()["quarantine"]["targetKey"]
        blocked_task = client.get(f"/api/tasks/{task2['id']}").json()
        assert blocked_task["status"] == "blocked"
        with closing(sqlite3.connect(db)) as conn:
            lessons = conn.execute("SELECT source, preventive_rule FROM durable_lessons WHERE source='ceo_feedback'").fetchall()
        assert len(lessons) == 1
        assert "Formato de saída" in lessons[0][1]
