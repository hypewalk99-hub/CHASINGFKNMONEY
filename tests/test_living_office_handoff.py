"""Testes de ponta a ponta da esteira viva de revezamento e do Escritório no painel."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from factory.external_study import StudySource
from factory.panel_api import create_app


def _seed_radar_note(
    db: Path,
    *,
    dedupe_key: str,
    target_partner: str,
    hypothesis: str,
    concrete_change: str,
    evidence_url: str = "https://example.org/note",
) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS radar_notes (
                id INTEGER PRIMARY KEY,
                canonical_url TEXT NOT NULL UNIQUE,
                dedupe_key TEXT NOT NULL UNIQUE,
                content_hash TEXT NOT NULL UNIQUE,
                target_partner TEXT NOT NULL,
                hypothesis TEXT NOT NULL,
                concrete_change TEXT NOT NULL,
                expected_metric_gain TEXT NOT NULL,
                created_at TEXT NOT NULL
            )"""
        )
        conn.execute(
            """INSERT INTO radar_notes
               (canonical_url, dedupe_key, content_hash, target_partner, hypothesis,
                concrete_change, expected_metric_gain, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, '2026-12-02T00:00:00Z')""",
            (
                evidence_url,
                dedupe_key,
                f"hash-{dedupe_key}",
                target_partner,
                hypothesis,
                concrete_change,
                "+10% cobertura",
            ),
        )
from factory.scheduler import run_relay_once
from factory.squad_workflow import _skill_needs_evolution, run_relay_cycle
from factory.ticket_inbox import (
    enqueue_and_checkout_active,
    finish_relay_ticket,
    get_active_ticket,
    get_office_desks,
    get_relay_control,
    handoff_ticket,
    list_recent_handoffs,
    update_relay_control,
)


def _setup_workspace(root: Path) -> Path:
    sandbox = root / "sandbox"
    sandbox.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=root, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=root, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "tester@localhost"], cwd=root, capture_output=True, check=True)
    (root / "README.md").write_text("# Test Repo\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "add", "README.md"], cwd=root, capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, capture_output=True, check=True)
    return root / "factory.db"


def test_single_active_ticket_and_handoff_status_persistence(tmp_path: Path):
    db = tmp_path / "factory.db"
    first, acquired1 = enqueue_and_checkout_active(
        db,
        {"title": "Ticket 1"},
        "estudioso",
        ticket_id="t-1",
        dedupe_key="k-1",
        now=100.0,
    )
    assert acquired1 is True and first is not None

    second, acquired2 = enqueue_and_checkout_active(
        db,
        {"title": "Ticket 2"},
        "estudioso",
        ticket_id="t-2",
        dedupe_key="k-2",
        now=101.0,
    )
    assert acquired2 is False
    assert second is not None and second.id == "t-1"

    active = get_active_ticket(db)
    assert active is not None and active.id == "t-1"

    handoff_ticket(
        db,
        "t-1",
        "estudioso",
        "triagem",
        stage="triagem",
        status="trabalhando",
        summary="Passando para triagem",
        expected_locked_by="estudioso",
        ticket_title="Ticket 1",
        now=102.0,
    )
    desks = {d.agent_name: d for d in get_office_desks(db)}
    assert desks["estudioso"].status == "livre"
    assert desks["triagem"].status == "trabalhando"
    assert desks["triagem"].ticket_id == "t-1"

    finish_relay_ticket(
        db,
        "t-1",
        "triagem",
        final_agent="painel",
        final_status="aguardando_aprovacao",
        stage="aprovacoes_pendentes",
        summary="Enviado ao painel",
        ticket_title="Ticket 1",
        now=103.0,
    )
    assert get_active_ticket(db) is None
    history = list_recent_handoffs(db, limit=10)
    assert [h.status for h in history] == ["aguardando_aprovacao", "trabalhando"]


@pytest.mark.asyncio
async def test_relay_cycle_coder_two_returns_then_approves(tmp_path: Path):
    db = _setup_workspace(tmp_path)
    _seed_radar_note(
        db,
        dedupe_key="radar-1",
        target_partner="sandbox/bom_checker",
        hypothesis="Validar UTF-8 sem BOM reduz erros de encoding no Windows.",
        concrete_change="Validador UTF-8 sem BOM",
        evidence_url="https://example.org/utf8-no-bom",
    )

    coder_calls = 0
    reviewer_calls = 0

    def fake_caller(model: str, system: str, prompt: str) -> str:
        nonlocal coder_calls, reviewer_calls
        if "HOLDING_TRIAGE" in system or "Regra Scout:" in prompt:
            return json.dumps(
                {
                    "verdict": "SALVAR",
                    "route": "coder",
                    "objective": "Implementar detector de UTF-8 sem BOM com pytest.",
                    "module_name": "bom_checker",
                    "out_of_scope": ["main"],
                    "constraints": ["UTF-8 sem BOM"],
                    "acceptance_criteria": ["pytest EXIT 0"],
                    "risks": [],
                    "reason": "Oportunidade concreta no sandbox.",
                }
            )
        if "Implemente um único passo técnico" in prompt or "CORRIJA CIRURGICAMENTE" in prompt or "module_name" in prompt:
            coder_calls += 1
            if coder_calls == 1:
                bad_code = "def has_bom(raw: bytes) -> bool:\n    try:\n        return raw.startswith(b'\\xef\\xbb\\xbf')\n    except Exception:\n        return False\n"
                test_code = "from bom_checker import has_bom\n\ndef test_bom():\n    assert has_bom(b'\\xef\\xbb\\xbfabc') is True\n"
            elif coder_calls == 2:
                bad_code = "def has_bom(raw: bytes) -> bool:\n    return False\n"
                test_code = "from bom_checker import has_bom\n\ndef test_bom():\n    assert has_bom(b'\\xef\\xbb\\xbfabc') is True\n"
            else:
                bad_code = "def has_bom(raw: bytes) -> bool:\n    return raw.startswith(b'\\xef\\xbb\\xbf')\n"
                test_code = "from bom_checker import has_bom\n\ndef test_bom():\n    assert has_bom(b'\\xef\\xbb\\xbfabc') is True\n    assert has_bom(b'abc') is False\n"
            return json.dumps({"module_name": "bom_checker", "code": bad_code, "test_code": test_code})

        reviewer_calls += 1
        return json.dumps(
            {
                "approved": reviewer_calls >= 3,
                "blocking_findings": [] if reviewer_calls >= 3 else ["Ajuste requerido na revisão."],
                "requires_pytest": True,
                "summary": "Aprovado após 2 correções." if reviewer_calls >= 3 else "Reprovado.",
            }
        )

    async def fake_iter_model(alias: str, prompt: str) -> dict:
        if '"queries"' in prompt:
            return {"queries": ["utf8 bom python"], "verdict": "SALVAR"}
        if '"facts"' in prompt:
            return {
                "facts": [{"fact": "BOM UTF-8 é 0xEF 0xBB 0xBF.", "source_url": "https://example.org/utf8-no-bom"}],
                "followup_queries": [],
            }
        return {"summary": "Checar prefixo 0xEF 0xBB 0xBF.", "sources": ["https://example.org/utf8-no-bom"]}

    async def fake_search(_query: str, _limit: int) -> list[str]:
        return ["https://example.org/utf8-no-bom"]

    async def fake_fetch(url: str) -> str:
        return f"<article>Conteúdo verificado de {url}</article>"

    result = await run_relay_cycle(
        repo_path=tmp_path,
        db_path=db,
        sandbox_root=tmp_path / "sandbox",
        step_pause_seconds=0.0,
        allow_live_study=False,
        caller=fake_caller,
        iter_model_call=fake_iter_model,
        iter_search_backend=fake_search,
        iter_fetcher=fake_fetch,
    )

    assert result["status"] == "awaiting_approval"
    assert result["approved"] is True
    assert result["returns_used"] == 2
    assert coder_calls == 3 and reviewer_calls == 3
    assert get_active_ticket(db) is None

    handoffs = list_recent_handoffs(db, limit=20)
    statuses = [h.status for h in handoffs]
    assert "devolvido" in statuses
    assert statuses.count("devolvido") == 2
    assert statuses[0] == "aguardando_aprovacao"

    desks = {d.agent_name: d for d in get_office_desks(db)}
    assert desks["revisor"].status == "aguardando_aprovacao"
    assert desks["coder"].status == "livre"

    with closing(sqlite3.connect(db)) as conn:
        conn.row_factory = sqlite3.Row
        approval = conn.execute("SELECT * FROM panel_approvals WHERE id = ?", (result["approval_id"],)).fetchone()
        assert approval is not None and approval["status"] == "pending"

    token = "test-panel-token"
    with TestClient(
        create_app(
            workspace_root=tmp_path,
            db_path=db,
            token=token,
            allow_test_host=True,
            enable_background_relay=False,
        )
    ) as client:
        active_res = client.get("/api/agents/active").json()
        assert len(active_res["active"]) == 1
        assert set(active_res["active"][0]) == {
            "sessionId", "agentName", "status", "waitingForInput", "startedAt", "updatedAt"
        }
        assert len(active_res["desks"]) == 6
        assert any(d["agentName"] == "revisor" and d["status"] == "aguardando_aprovacao" for d in active_res["desks"])
        assert len(active_res["handoffs"]) >= 6
        assert active_res["activeTicket"] is None

        sse = client.get("/api/agents/active/stream?once=true")
        assert sse.status_code == 200
        assert '"type":"office_snapshot"' in sse.text

        unauth_cycle = client.post("/api/office/cycle", json={"force": True})
        assert unauth_cycle.status_code == 401

        auth_cycle = client.post("/api/office/cycle", headers={"X-Factory-Token": token}, json={"force": True})
        assert auth_cycle.status_code == 200
        assert auth_cycle.json()["status"] in {"queued", "busy"}

        decide = client.post(
            f"/api/approvals/{result['approval_id']}",
            headers={"X-Factory-Token": token},
            json={"decision": "approve", "comment": "Entrega limpa"},
        )
        assert decide.status_code == 200
        assert decide.json()["status"] == "approved"
        assert decide.json()["resumed"] is True

        after_desks = {d["agentName"]: d for d in client.get("/api/agents/active").json()["desks"]}
        assert after_desks["revisor"]["status"] == "livre"


@pytest.mark.asyncio
async def test_relay_cycle_stops_after_max_returns_and_frees_desks(tmp_path: Path):
    db = _setup_workspace(tmp_path)
    _seed_radar_note(
        db,
        dedupe_key="radar-fail",
        target_partner="sandbox/broken",
        hypothesis="Testar limite de 2 devoluções.",
        concrete_change="Modulo com sintaxe invalida",
        evidence_url="https://example.org/broken",
    )

    def broken_caller(model: str, system: str, prompt: str) -> str:
        if "Regra Scout:" in prompt:
            return json.dumps({"verdict": "SALVAR", "route": "coder", "module_name": "broken_mod", "objective": "Testar limite"})
        if "module_name" in prompt:
            return json.dumps({"module_name": "broken_mod", "code": "def f(:\n  pass\n", "test_code": "def test_x():\n  assert True\n"})
        return json.dumps({"approved": False, "blocking_findings": ["Erro de sintaxe."], "summary": "Inválido"})

    async def fake_iter(alias: str, prompt: str) -> dict:
        if '"queries"' in prompt:
            return {"queries": ["syntax"], "verdict": "SALVAR"}
        if '"facts"' in prompt:
            return {"facts": [], "followup_queries": []}
        return {"summary": "Resumo ok", "sources": []}

    async def empty_search(_q: str, _l: int) -> list[str]:
        return []

    async def dummy_fetch(_u: str) -> str:
        return "ok"

    result = await run_relay_cycle(
        repo_path=tmp_path,
        db_path=db,
        sandbox_root=tmp_path / "sandbox",
        step_pause_seconds=0.0,
        allow_live_study=False,
        caller=broken_caller,
        iter_model_call=fake_iter,
        iter_search_backend=empty_search,
        iter_fetcher=dummy_fetch,
        study_sources=[StudySource("local", "https://example.org/s", "doc", lambda: "text")],
    )

    assert result["status"] == "rejected"
    assert result["returns_used"] == 2
    assert get_active_ticket(db) is None
    assert all(d.status == "livre" for d in get_office_desks(db))


@pytest.mark.asyncio
async def test_relay_cooldown_and_empty_db_safety(tmp_path: Path):
    db = _setup_workspace(tmp_path)
    missing_db = tmp_path / "never_created.db"

    with TestClient(
        create_app(
            workspace_root=tmp_path,
            db_path=missing_db,
            allow_test_host=True,
            enable_background_relay=False,
        )
    ) as client:
        res = client.get("/api/agents/active")
        assert res.status_code == 200
        body = res.json()
        assert body["active"] == []
        assert len(body["desks"]) == 6
        assert body["handoffs"] == []
        assert not missing_db.exists()

    update_relay_control(db, next_allowed_at=9e12, last_status="awaiting_approval")
    res_cooldown = await run_relay_once(db, office_root=tmp_path, cooldown_seconds=30.0, force=False)
    assert res_cooldown["status"] == "cooldown"

    _seed_radar_note(
        db,
        dedupe_key="radar-skip",
        target_partner="coder",
        hypothesis="Ruído puro sem impacto prático.",
        concrete_change="Ruído puro",
        evidence_url="https://example.org/noise",
    )

    def skip_caller(_model: str, _system: str, prompt: str) -> str:
        if "Regra Scout:" in prompt:
            return json.dumps({"verdict": "PULAR", "route": "coder", "reason": "Sem valor prático."})
        return "{}"

    outcome = await run_relay_once(
        db,
        office_root=tmp_path,
        cooldown_seconds=15.0,
        step_pause_seconds=0.0,
        force=True,
        allow_live_study=False,
        caller=skip_caller,
    )
    assert outcome["status"] == "skipped"
    assert get_relay_control(db).cycles_completed >= 1
    assert all(d.status == "livre" for d in get_office_desks(db))


def test_skill_needs_evolution_ignores_historical_low_baseline(tmp_path: Path):
    db = _setup_workspace(tmp_path)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS lab_rounds (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                skill_name TEXT NOT NULL,
                holdout_baseline REAL NOT NULL,
                accepted INTEGER NOT NULL
            )"""
        )
        conn.execute(
            "INSERT INTO lab_rounds (skill_name, holdout_baseline, accepted) VALUES ('agent-factory', 0.65, 0)"
        )
        conn.execute(
            "INSERT INTO lab_rounds (skill_name, holdout_baseline, accepted) VALUES ('agent-factory', 1.0, 0)"
        )
    skill, baseline = _skill_needs_evolution(db)
    assert skill is None
    assert baseline == 1.0


@pytest.mark.asyncio
async def test_startup_recovery_reclaims_orphaned_locked_ticket(tmp_path: Path):
    import asyncio
    from factory.scheduler import run_factory_loop
    from factory.ticket_inbox import reclaim_stale_locks

    db = _setup_workspace(tmp_path)
    enqueue_and_checkout_active(
        db,
        {"title": "Ticket interrompido"},
        "pesquisador",
        ticket_id="t-orphan",
        dedupe_key="orphan-key",
        now=100.0,
    )
    handoff_ticket(
        db,
        "t-orphan",
        "pesquisador",
        "pesquisador",
        stage="pesquisador",
        status="trabalhando",
        summary="Interrompido no restart",
        now=100.0,
    )
    update_relay_control(db, last_status="running", next_allowed_at=9e12)

    stop_event = asyncio.Event()
    stop_event.set()
    await run_factory_loop(db, office_root=tmp_path, stop_event=stop_event)

    assert get_active_ticket(db) is None
    assert reclaim_stale_locks(db, ttl_seconds=0.0) == 0
    desks = {d.agent_name: d for d in get_office_desks(db)}
    assert desks["pesquisador"].status == "livre"
    assert get_relay_control(db).last_status == "recovered"


def test_parse_coder_bundle_salvages_truncated_json_and_literal_newlines():
    import ast
    from factory.squad_workflow import _parse_coder_bundle

    truncated = (
        '{\n'
        '  "module_name": "vision_guard",\n'
        '  "code": "def check_item(x: int) -> bool:\\n    return x > 0\\n",\n'
        '  "test_code": "from vision_guard import check_item\\n\\ndef test_ok():\\n    assert check_item(1) is True\\n\\ndef test_broken_tail():\\n    add_entry(db'
    )
    mod, code, tests = _parse_coder_bundle(truncated, "fallback_mod")
    assert mod == "vision_guard"
    ast.parse(code)
    ast.parse(tests)
    assert "def check_item" in code
    assert "def test_ok" in tests
    assert "test_broken_tail" not in tests

    literal_escaped = json.dumps(
        {
            "module_name": "esc_mod",
            "code": "def ok():\\n    return 42",
            "test_code": "from esc_mod import ok\\n\\ndef test_ok():\\n    assert ok() == 42",
        }
    )
    mod2, code2, tests2 = _parse_coder_bundle(literal_escaped, "fallback_mod")
    assert mod2 == "esc_mod"
    ast.parse(code2)
    ast.parse(tests2)
    assert "\\n" not in code2 and "def ok():\n    return 42" in code2


@pytest.mark.asyncio
async def test_relay_circuit_breaker_retires_poisoned_ticket_after_max_attempts(tmp_path: Path):
    from factory.ticket_inbox import enqueue_ticket

    db = _setup_workspace(tmp_path)
    enqueue_ticket(db, {"title": "Ticket preso em loop"}, ticket_id="t-poison", dedupe_key="poison-k")
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE swarm_tickets SET attempts = 2 WHERE id = 't-poison'")

    result = await run_relay_cycle(
        repo_path=tmp_path,
        db_path=db,
        sandbox_root=tmp_path / "sandbox",
        max_ticket_attempts=2,
        step_pause_seconds=0.0,
        allow_live_study=False,
    )
    assert result["status"] == "rejected"
    assert result["reason"] == "max_attempts_exceeded"
    assert get_active_ticket(db) is None
    assert all(d.status == "livre" for d in get_office_desks(db))


@pytest.mark.asyncio
async def test_secondary_factory_loop_does_not_steal_active_ticket_lock(tmp_path: Path):
    import asyncio
    from filelock import FileLock
    from factory.scheduler import run_factory_loop

    db = _setup_workspace(tmp_path)
    locks = db.parent / ".factory-locks"
    locks.mkdir(parents=True, exist_ok=True)
    enqueue_and_checkout_active(
        db,
        {"title": "Ticket ativo do worker principal"},
        "coder",
        ticket_id="t-primary",
        dedupe_key="primary-k",
        now=100.0,
    )

    stop_event = asyncio.Event()
    with FileLock(locks / "relay-loop.lock", timeout=0):
        await run_factory_loop(db, office_root=tmp_path, stop_event=stop_event)

    active = get_active_ticket(db)
    assert active is not None and active.id == "t-primary"


@pytest.mark.asyncio
async def test_research_node_skips_empty_iter_research_for_cached_radar_note(tmp_path: Path):
    db = _setup_workspace(tmp_path)
    url = "https://example.org/cached-doc"
    _seed_radar_note(
        db,
        dedupe_key="radar-cached",
        target_partner="sandbox/cached_helper",
        hypothesis="Usar cache local evita round-trip redundante.",
        concrete_change="Validador em cache local",
        evidence_url=url,
    )
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS url_fetch_cache (canonical_url TEXT PRIMARY KEY, source_kind TEXT NOT NULL, content_hash TEXT NOT NULL, clean_markdown TEXT NOT NULL, fetched_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO url_fetch_cache VALUES (?, 'web_markdown', 'h1', 'Conteudo em cache verificado.', '2026-12-02T00:00:00Z')",
            (url,),
        )

    calls: list[tuple[str, str]] = []

    def tracking_caller(model: str, system: str, prompt: str) -> str:
        calls.append((model, prompt[:80]))
        if "Regra Scout:" in prompt:
            return json.dumps({"verdict": "SALVAR", "route": "coder", "module_name": "cached_helper", "objective": "Criar helper"})
        if "module_name" in prompt:
            return json.dumps(
                {
                    "module_name": "cached_helper",
                    "code": "def clean_flag() -> bool:\n    return True\n",
                    "test_code": "from cached_helper import clean_flag\n\ndef test_ok():\n    assert clean_flag() is True\n",
                }
            )
        return json.dumps({"approved": True, "blocking_findings": [], "requires_pytest": True, "summary": "OK"})

    result = await run_relay_cycle(
        repo_path=tmp_path,
        db_path=db,
        sandbox_root=tmp_path / "sandbox",
        step_pause_seconds=0.0,
        allow_live_study=False,
        caller=tracking_caller,
    )
    assert result["status"] == "awaiting_approval"
    assert not any("Destile fatos" in p or "síntese final" in p or "Planeje até" in p for _, p in calls)



