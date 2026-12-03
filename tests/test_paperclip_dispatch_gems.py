"""Testes dos 5 itens pinçados do Paperclip: dispatch/coalescing, run-liveness, watchdog, work_products e quota admission."""

from __future__ import annotations

import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from factory.living_dispatch import (
    AUTONOMOUS_COOLDOWN_SECONDS,
    check_quota_admission,
    claim_agent_wakeup,
    complete_agent_wakeup,
    enqueue_agent_wakeup,
    run_desk_dispatch,
)
from factory.living_team import run_living_team_round
from factory.office_control import set_office_control
from factory.panel.common import _ensure_runtime_tables
from factory.panel_api import create_app
from factory.run_liveness import classify_run_liveness
from factory.task_watchdog import scan_stalled_delegated_tasks
from factory.team_roster import delegate_to_teammate
from factory.telemetry_budget import _Usage, _record_usage
from factory.work_products import list_work_products, record_work_product, update_work_product_review_state


def _init_git_repo(tmp_path: Path) -> Path:
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=tmp_path, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.name", "Factory Test"], cwd=tmp_path, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "test@localhost"], cwd=tmp_path, capture_output=True, check=True)
    (tmp_path / "README.md").write_text("# Test\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, capture_output=True, check=True)
    return tmp_path / "factory.db"


@pytest.mark.asyncio
async def test_wakeup_coalescing_atomic_checkout_and_calm_cooldown(tmp_path: Path) -> None:
    db = tmp_path / "dispatch.db"
    now = 1_700_000_000.0

    # Múltiplos avisos para a mesma mesa fazem coalescing em 1 único item na fila
    w1 = enqueue_agent_wakeup(db, "coder", task_id="t1", reason="Aviso 1", now=now)
    w2 = enqueue_agent_wakeup(db, "coder", task_id="t2", reason="Aviso 2", now=now + 1)
    w3 = enqueue_agent_wakeup(db, "coder", reason="Aviso 3", now=now + 2)
    assert w1["coalesced"] is False
    assert w2["coalesced"] is True
    assert w3["coalescedCount"] == 3

    _ensure_runtime_tables(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            """INSERT INTO panel_tasks (id, title, description, status, priority, assigned_agent, created_at, updated_at)
               VALUES ('t1', 'Implementar validador WAL', 'Detalhes', 'todo', 'high', 'coder', '2026-12-03T00:00:00Z', '2026-12-03T00:00:00Z')"""
        )

    # Checkout atômico por run_id bloqueia segundo worker concorrente
    claimed = claim_agent_wakeup(db, "coder", "run-atomic-1", now=now + 5)
    assert claimed is not None
    assert claimed["taskId"] == "t1"
    assert claimed["coalescedCount"] == 3
    assert claim_agent_wakeup(db, "coder", "run-atomic-2", now=now + 6) is None
    complete_agent_wakeup(db, "run-atomic-1", status="done", result_summary="Concluído", now=now + 10)

    # Revisor ocioso (sandbox vazio) NÃO grava "Revisor: blocked" e entra em cooldown de 5 min
    r1 = await run_desk_dispatch(db, tmp_path, tmp_path / "sandbox", "revisor", now=now + 20)
    assert r1["status"] == "noop"
    r2 = await run_desk_dispatch(db, tmp_path, tmp_path / "sandbox", "revisor", now=now + 40)
    assert r2["status"] == "cooldown"
    assert r2["cooldownRemaining"] >= AUTONOMOUS_COOLDOWN_SECONDS - 25

    with closing(sqlite3.connect(db)) as conn:
        has_handoffs = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='office_handoffs'"
        ).fetchone()
        handoffs = (
            [r[0] for r in conn.execute("SELECT summary FROM office_handoffs").fetchall()]
            if has_handoffs
            else []
        )
    assert all("blocked" not in h.lower() for h in handoffs)

    # Delegação real dispara execução via executor e grava entrega tipada
    del_res = delegate_to_teammate(db, "triagem", "coder", "Criar helper 0-LLM", "Implementar e testar.", now=now + 50)
    assert del_res["ok"] is True

    async def _fake_exec(ctx: dict) -> dict:
        return {
            "outputText": "Implementado helper 0-LLM com pytest verde.",
            "evidence": {"tool_calls": 2, "files_changed": 1},
            "novelty": True,
            "productType": "code_patch",
            "title": ctx["claimed"]["taskTitle"],
            "summary": "Helper implementado e validado.",
            "filesChanged": ["src/factory/tools/helper.py"],
        }

    exec_out = await run_desk_dispatch(db, tmp_path, tmp_path / "sandbox", "coder", llm_executor=_fake_exec, now=now + 60)
    assert exec_out["status"] == "ok"
    assert exec_out["workProduct"]["filesCount"] == 1
    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute("SELECT status FROM panel_tasks WHERE id = ?", (del_res["taskId"],)).fetchone()
    assert row == ("done",)


@pytest.mark.asyncio
async def test_run_liveness_classifier_prevents_planning_only_completion(tmp_path: Path) -> None:
    # Embromação sem evidência vira planning_only (isComplete=False)
    res_plan = classify_run_liveness("Vou inspecionar os logs e testar a correção no próximo passo.", {})
    assert res_plan["state"] == "planning_only"
    assert res_plan["isComplete"] is False

    # Bloqueio real vs negação
    res_blocked = classify_run_liveness("Não consigo prosseguir: aguardo aprovação do CEO.", {})
    assert res_blocked["state"] == "blocked"
    assert res_blocked["isComplete"] is False

    # Com evidência real torna-se completed_with_evidence
    res_ev = classify_run_liveness(
        "Vou validar o arquivo final.",
        {"tool_calls": 2, "files_changed": 1},
    )
    assert res_ev["state"] == "completed_with_evidence"
    assert res_ev["isComplete"] is True

    # Integração no dispatch: tarefa retornando só intenção destrava em vez de marcar done
    db = tmp_path / "liveness.db"
    del_res = delegate_to_teammate(db, "estudioso", "pesquisador", "Pesquisar benchmark", "Detalhar fontes.")
    assert del_res["ok"] is True

    async def _embromacao(_ctx: dict) -> dict:
        return {"outputText": "Pretendo verificar esse assunto em seguida.", "evidence": {}, "novelty": False}

    out = await run_desk_dispatch(db, tmp_path, tmp_path / "sandbox", "pesquisador", llm_executor=_embromacao)
    assert out["status"] == "planning_only"
    assert list_work_products(db) == []
    with closing(sqlite3.connect(db)) as conn:
        status, locked = conn.execute(
            "SELECT status, locked_by FROM panel_tasks WHERE id = ?",
            (del_res["taskId"],),
        ).fetchone()
    assert status == "todo"
    assert locked is None


def test_task_watchdog_recovers_once_via_stop_fingerprint(tmp_path: Path) -> None:
    db = tmp_path / "wd.db"
    now = 1_700_000_000.0
    del_res = delegate_to_teammate(db, "estudioso", "coder", "Tarefa delegada parada", "Implementar algo.", now=now)
    tid = del_res["taskId"]

    # Consome o wakeup inicial e deixa tarefa parada em in_progress como órfã
    claim_agent_wakeup(db, "coder", "run-stale-0", now=now + 5)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE agent_wakeups SET status = 'failed' WHERE run_id = 'run-stale-0'")

    # Dentro da janela de graça/stall -> liveSkipped
    early = scan_stalled_delegated_tasks(db, stall_seconds=300.0, grace_seconds=60.0, now=now + 40)
    assert early["recovered"] == []
    assert early["liveSkipped"] == 1

    # Após stall sem run ativo -> recupera exatamente 1x e destrava para todo
    rec1 = scan_stalled_delegated_tasks(db, stall_seconds=300.0, grace_seconds=60.0, now=now + 500)
    assert len(rec1["recovered"]) == 1
    assert rec1["recovered"][0]["taskId"] == tid
    fp = rec1["recovered"][0]["stopFingerprint"]

    # Enquanto wakeup estiver na fila -> não dispara spam
    while_queued = scan_stalled_delegated_tasks(db, stall_seconds=300.0, grace_seconds=60.0, now=now + 900)
    assert while_queued["recovered"] == []
    assert while_queued["liveSkipped"] == 1

    # Mesmo após falha do wakeup sem mudança no estado da tarefa -> stop_fingerprint evita repetição
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE agent_wakeups SET status = 'cancelled' WHERE task_id = ?", (tid,))
    same_fp = scan_stalled_delegated_tasks(db, stall_seconds=300.0, grace_seconds=60.0, now=now + 1400)
    assert same_fp["recovered"] == []
    assert same_fp["alreadyReviewed"] == 1
    with closing(sqlite3.connect(db)) as conn:
        saved_fp = conn.execute("SELECT stop_fingerprint FROM office_task_watchdogs WHERE task_id = ?", (tid,)).fetchone()[0]
    assert saved_fp == fp


def test_work_products_sqlite_wal_and_rest_endpoint(tmp_path: Path) -> None:
    db = _init_git_repo(tmp_path)
    assert list_work_products(db) == []
    assert not db.exists()

    fake_gh = "ghp_" + ("AbCdEfGhIj0123456789" * 2)[:36]
    wp = record_work_product(
        db,
        product_type="code_patch",
        agent_name="coder",
        title="Validador SQLite WAL",
        summary=f"Implementado com token {fake_gh} ocultado.",
        files_changed=["src/factory/val.py", "tests/test_val.py"],
        review_state="pending_review",
        branch_or_url="feat/validador-wal",
        ticket_id="t-wal-1",
        steps=4,
        duration_ms=120_000,
    )
    assert wp["filesCount"] == 2
    assert fake_gh not in wp["summary"]
    from factory.governance_gate import record_quality_review

    record_quality_review(db, "t-wal-1", reviewer="aegis", status="approved")
    assert update_work_product_review_state(db, ticket_id="t-wal-1", review_state="approved") == 1

    app = create_app(tmp_path, db_path=db, token="tok-paperclip", allow_test_host=True, enable_background_relay=False)
    with TestClient(app) as client:
        res = client.get("/api/office/work-products?limit=10")
        assert res.status_code == 200
        items = res.json()["workProducts"]
        assert len(items) == 1
        assert items[0]["type"] == "code_patch"
        assert items[0]["reviewState"] == "approved"
        assert items[0]["branchOrUrl"] == "feat/validador-wal"


@pytest.mark.asyncio
async def test_quota_admission_blocks_before_dispatch_when_cooldown_or_rate_high(tmp_path: Path) -> None:
    db = tmp_path / "quota.db"
    now = time.time()
    assert check_quota_admission(db, "coder", now=now)["allowed"] is True

    future_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 600.0))
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    _record_usage(
        db,
        _Usage(
            dedupe_key="quota-admit-cooldown",
            routine_id="r-quota",
            alias="holding-code-free",
            route="llm",
            recorded_at=now_iso,
            input_tokens=10,
            output_tokens=10,
            cost_usd=0.0,
            cooldown_until=future_iso,
        ),
    )

    admit = check_quota_admission(db, "coder", now=now + 5)
    assert admit["allowed"] is False
    assert "cooldown" in admit["reason"].lower()

    set_office_control(db, office_root=tmp_path, paused=False, cadence_mode="normal", living_team_mode=True)
    calls = 0

    async def _spy_executor(_ctx: dict) -> dict:
        nonlocal calls
        calls += 1
        return {"outputText": "Ok", "evidence": {"tool_calls": 1}, "novelty": True}

    round_out = await run_living_team_round(db, office_root=tmp_path, llm_executor=_spy_executor)
    assert round_out["status"] == "completed"
    assert calls == 0
    assert all(item["status"] == "quota_deferred" for item in round_out["executed"])
