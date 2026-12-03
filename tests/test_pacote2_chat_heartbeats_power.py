"""Testes do Pacote 2: Chat SSE real com especialistas, Heartbeats reais/controláveis, cadenceMode, métricas e WinSW."""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from google.adk.events import Event
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.sessions import Session
from google.genai import types

from factory import agents, cockpit, panel_api, scheduler
from factory.memory import SQLiteMemoryService
from factory.office_control import CADENCE_COOLDOWN_SECONDS, get_office_control, set_office_control
from factory.panel.queries import _default_chat_events, _office_snapshot
from factory.panel_api import create_app
from factory.self_build import ensure_promoted_table
from factory.ticket_inbox import get_relay_control, handoff_ticket, enqueue_and_checkout_active


_HEADERS = {"X-Factory-Token": "tok-p2", "Origin": "http://localhost:8080"}


def _init_git_repo(root: Path) -> Path:
    (root / "sandbox").mkdir(parents=True, exist_ok=True)
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / ".gitignore").write_text(
        "*.db\n*.db-wal\n*.db-shm\nsandbox/\n.factory-locks/\n",
        encoding="utf-8",
        newline="\n",
    )
    (root / "config" / "office_soul.yaml").write_text(
        "mode: self_build\npriorities:\n  - evolution\n",
        encoding="utf-8",
        newline="\n",
    )
    skill = root / "src" / "factory" / "skills" / "holding-research" / "SKILL.md"
    skill.parent.mkdir(parents=True, exist_ok=True)
    skill.write_text(
        "---\nname: holding-research\ndescription: Pesquisa base.\n---\n\nCorpo base.\n",
        encoding="utf-8",
        newline="\n",
    )
    subprocess.run(["git", "init"], cwd=root, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=root, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "tester@localhost"], cwd=root, capture_output=True, check=True)
    subprocess.run(["git", "add", "."], cwd=root, capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, capture_output=True, check=True)
    return root / "factory.db"


@pytest.mark.asyncio
async def test_chat_specialist_sse_alignment_and_readonly_tools(tmp_path: Path, monkeypatch):
    db = _init_git_repo(tmp_path)
    await SQLiteMemoryService(db).add_session_to_memory(
        Session(
            app_name="factory",
            user_id="holding-estudioso",
            id="mem-1",
            events=[
                Event(
                    author="estudioso_agent",
                    id="ev-1",
                    timestamp=time.time(),
                    content=types.Content(
                        role="model",
                        parts=[types.Part(text="Lição verificada sobre SQLite WAL e holdout.")],
                    ),
                )
            ],
        )
    )
    enqueue_and_checkout_active(
        db,
        {"title": "Investigar gargalo no revisor", "stage": "pesquisador"},
        "pesquisador",
        ticket_id="t-chat-1",
        dedupe_key="chat-test-1",
    )

    class EchoToolLlm(BaseLlm):
        async def generate_content_async(self, llm_request, stream=False):
            has_tool_resp = any(
                part.function_response is not None
                for content in (llm_request.contents or [])
                for part in (content.parts or [])
            )
            if not has_tool_resp:
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[
                            types.Part(
                                function_call=types.FunctionCall(
                                    id="call-office-1",
                                    name="read_office_status",
                                    args={},
                                )
                            )
                        ],
                    )
                )
            else:
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[types.Part(text="Resumo lido do escritório: ticket t-chat-1 ativo.")],
                    )
                )

    monkeypatch.setattr(agents, "create_model", lambda alias: EchoToolLlm(model=alias))
    squad = agents.build_holding_squad(include_evolution=True)
    assert set(squad.keys()) == {"estudioso", "triagem", "pesquisador", "coder", "evolution", "revisor"}

    events = [
        ev
        async for ev in _default_chat_events(
            db,
            tmp_path,
            "chat-sess-1",
            "pesquisador",
            "Qual o status atual do escritório?",
            squad_factory=lambda: squad,
        )
    ]
    types_seen = [ev["type"] for ev in events]
    assert types_seen == ["tool_call", "tool_result", "message", "done"]

    tc = events[0]
    assert tc["id"] == tc["callId"] == "call-office-1"
    assert tc["name"] == tc["toolName"] == "read_office_status"

    tr = events[1]
    assert tr["id"] == tr["callId"] == "call-office-1"
    assert tr["name"] == tr["toolName"] == "read_office_status"
    assert tr["result"]["activeTicket"]["id"] == "t-chat-1"
    assert isinstance(tr["output"], str) and "t-chat-1" in tr["output"]

    msg = events[2]
    assert msg["text"] == msg["content"] == "Resumo lido do escritório: ticket t-chat-1 ativo."
    assert msg["role"] == "model"
    assert events[3]["status"] == "completed"

    # Testa alias canônico 'triage' + 'evolution' + search_office_memory
    class MemoryToolLlm(BaseLlm):
        async def generate_content_async(self, llm_request, stream=False):
            has_tool_resp = any(
                part.function_response is not None
                for content in (llm_request.contents or [])
                for part in (content.parts or [])
            )
            if not has_tool_resp:
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[
                            types.Part(
                                function_call=types.FunctionCall(
                                    id="call-mem-1",
                                    name="search_office_memory",
                                    args={"query": "SQLite"},
                                )
                            )
                        ],
                    )
                )
            else:
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[types.Part(text="Memória consultada.")],
                    )
                )

    monkeypatch.setattr(agents, "create_model", lambda alias: MemoryToolLlm(model=alias))
    squad_mem = agents.build_holding_squad(include_evolution=True)
    evo_events = [
        ev
        async for ev in _default_chat_events(
            db,
            tmp_path,
            "chat-sess-evo",
            "evolution",
            "Tem lições sobre SQLite?",
            squad_factory=lambda: squad_mem,
        )
    ]
    assert [ev["type"] for ev in evo_events] == ["tool_call", "tool_result", "message", "done"]
    assert len(evo_events[1]["result"]["memories"]) >= 1
    assert evo_events[2]["text"] == "Memória consultada."


def test_heartbeats_real_actions_and_toggle_persistence(tmp_path: Path, monkeypatch):
    db = tmp_path / "factory.db"
    (tmp_path / "config").mkdir()
    (tmp_path / "sandbox").mkdir()
    (tmp_path / "config" / "heartbeats.yaml").write_text(
        """heartbeats:
  - name: backup-diario
    trigger: interval
    schedule: "86400s"
    agentName: scheduler
    enabled: true
    maxTurns: 3
    timeoutSeconds: 600
  - name: estudioso-radar
    trigger: interval
    schedule: "2700s"
    agentName: estudioso
    enabled: true
    maxTurns: 8
    timeoutSeconds: 1800
  - name: approval-resume
    trigger: approval_decision
    schedule: "após decisão"
    agentName: scheduler
    enabled: true
    maxTurns: 5
    timeoutSeconds: 600
  - name: pesquisa-manual
    trigger: manual
    schedule: "sob demanda"
    agentName: research
    enabled: true
    maxTurns: 10
    timeoutSeconds: 1200
""",
        encoding="utf-8",
        newline="\n",
    )

    calls: list[str] = []

    def fake_backup(root, backup_dir, **kwargs):
        calls.append("backup-diario")
        snap = backup_dir / "factory-backup-test"
        snap.mkdir(parents=True, exist_ok=True)
        return snap

    async def fake_study(db_path, sandbox, **kwargs):
        calls.append("estudioso-radar")
        return type("StudyRes", (), {"circuit_open": False})()

    async def fake_recover(db_path):
        calls.append("approval-resume")
        return {"recovered": 1, "failed": 0}

    async def fake_relay(db_path, **kwargs):
        calls.append("pesquisa-manual")
        return {"status": "idle"}

    monkeypatch.setattr(panel_api, "create_backup", fake_backup)
    monkeypatch.setattr(panel_api, "run_study_cycle", fake_study)
    monkeypatch.setattr(panel_api, "recover_pending", fake_recover)
    monkeypatch.setattr(panel_api, "run_relay_once", fake_relay)

    app = create_app(tmp_path, db_path=db, token="tok-p2", allow_test_host=True, enable_background_relay=False)
    with TestClient(app) as client:
        # Desligar rotina antes de rodar preserva lastRunAt=None e bloqueia trigger
        disabled = client.patch("/api/heartbeats/backup-diario", headers=_HEADERS, json={"enabled": False})
        assert disabled.status_code == 200
        assert disabled.json()["enabled"] is False
        assert disabled.json()["lastRunAt"] is None
        assert disabled.json()["lastStatus"] is None

        blocked = client.post("/api/heartbeats/backup-diario/trigger", headers=_HEADERS)
        assert blocked.status_code == 409
        assert blocked.json()["code"] == "HEARTBEAT_DISABLED"

        # Religar rotina e disparar todas as 4 rotinas reais
        enabled = client.patch("/api/heartbeats/backup-diario", headers=_HEADERS, json={"enabled": True})
        assert enabled.status_code == 200 and enabled.json()["enabled"] is True

        for hb_name in ("backup-diario", "estudioso-radar", "approval-resume", "pesquisa-manual"):
            res = client.post(f"/api/heartbeats/{hb_name}/trigger", headers=_HEADERS)
            assert res.status_code == 200
            assert res.json()["triggered"] is True

        # Aguardar tasks assíncronas concluírem
        deadline = time.monotonic() + 3.0
        while len(calls) < 4 and time.monotonic() < deadline:
            time.sleep(0.05)

        assert set(calls) == {"backup-diario", "estudioso-radar", "approval-resume", "pesquisa-manual"}
        rows = {item["name"]: item for item in client.get("/api/heartbeats").json()["heartbeats"]}
        for hb_name in ("backup-diario", "estudioso-radar", "approval-resume", "pesquisa-manual"):
            assert rows[hb_name]["lastRunAt"] is not None
            assert rows[hb_name]["lastStatus"] == "completed"


@pytest.mark.asyncio
async def test_cadence_mode_persists_and_controls_scheduler_and_metrics(tmp_path: Path):
    db = _init_git_repo(tmp_path)
    app = create_app(tmp_path, db_path=db, token="tok-p2", allow_test_host=True, enable_background_relay=False)

    # Sem banco, /api/agents/active retorna metrics vazias sem criar DB
    missing_db = tmp_path / "missing.db"
    empty_snap = _office_snapshot(missing_db, root=tmp_path)
    assert not missing_db.exists()
    assert empty_snap["metrics"]["powerStatus"] == "Quase parados"
    assert empty_snap["metrics"]["totalAgents"] == 6

    with TestClient(app) as client:
        for mode, expected_sec in CADENCE_COOLDOWN_SECONDS.items():
            updated = client.post("/api/office/control", headers=_HEADERS, json={"cadenceMode": mode})
            assert updated.status_code == 200
            assert updated.json()["cadenceMode"] == mode
            assert updated.json()["cadenceSeconds"] == int(expected_sec)

        # Configura marcha turbo (10s) e verifica que run_relay_once respeita next_allowed_at ~= +10s
        client.post("/api/office/control", headers=_HEADERS, json={"cadenceMode": "turbo", "focusMode": "manual_only"})
        before = time.time()
        outcome = await scheduler.run_relay_once(db, office_root=tmp_path, force=True, allow_live_study=False)
        assert outcome["status"] == "idle"
        relay = get_relay_control(db)
        assert 5.0 <= (relay.next_allowed_at - before) <= 15.0

        # Registra handoffs para calcular gargalo e entrega 24h
        t0 = time.time() - 120.0
        enqueue_and_checkout_active(db, {"title": "Entrega real"}, "estudioso", ticket_id="t-m1", dedupe_key="m1", now=t0)
        handoff_ticket(
            db, ticket_id="t-m1", from_agent="estudioso", to_agent="coder",
            stage="coder", status="trabalhando", summary="Passou para coder",
            expected_locked_by="estudioso", dedupe_key="m1:1", now=t0 + 10.0,
        )
        handoff_ticket(
            db, ticket_id="t-m1", from_agent="coder", to_agent="arquivo",
            stage="arquivo", status="livre", summary="Concluído com sucesso",
            expected_locked_by="coder", dedupe_key="m1:2", now=t0 + 55.0,
        )

        snap = client.get("/api/agents/active").json()
        assert snap["metrics"]["usefulDeliveries24h"] >= 1
        assert snap["metrics"]["bottleneckStage"]["stage"] == "coder"
        assert snap["metrics"]["bottleneckStage"]["avgSeconds"] == pytest.approx(45.0, abs=1.0)
        assert snap["metrics"]["activeAgentsToday"] >= 2


def test_capabilities_showcase_run_and_publish_pr(tmp_path: Path, monkeypatch):
    db = _init_git_repo(tmp_path)
    ensure_promoted_table(db)
    tools_dir = tmp_path / "sandbox" / "self_build_overlay" / "tools"
    tools_dir.mkdir(parents=True, exist_ok=True)
    (tools_dir / "handoff_bottleneck_stats.py").write_text(
        "def get_handoff_bottleneck_stats(db_path):\n    return {'return_rate': 0.0}\n",
        encoding="utf-8",
        newline="\n",
    )
    (tools_dir / "skill_catalog_health.py").write_text(
        "def audit_skill(sf, db, known):\n    return {'has_bom': 0, 'frontmatter_valid': 1, 'token_count': 10, 'drift_detected': 0}\n",
        encoding="utf-8",
        newline="\n",
    )

    with closing(scheduler.sqlite3.connect(db)) as conn, conn:
        conn.execute(
            """INSERT INTO promoted_capabilities
               (dedupe_key, kind, name, summary, overlay_path, branch_name, metadata_json, created_at)
               VALUES ('cap-1', 'tool', 'handoff_bottleneck_stats', 'Stats 0-LLM',
                       'sandbox/self_build_overlay/tools/handoff_bottleneck_stats.py',
                       'feat/self-demo-1', '{}', '2026-12-03T00:00:00Z')"""
        )
        conn.execute(
            """INSERT INTO promoted_capabilities
               (dedupe_key, kind, name, summary, overlay_path, branch_name, metadata_json, created_at)
               VALUES ('cap-2', 'skill', 'holding-research', 'Skill health',
                       'sandbox/self_build_overlay/tools/skill_catalog_health.py',
                       'evolution/skill-demo', '{}', '2026-12-03T00:00:00Z')"""
        )
    # Cria branches locais vazias a partir de HEAD para que _branch_exists_locally seja True
    subprocess.run(["git", "branch", "feat/self-demo-1"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "branch", "evolution/skill-demo"], cwd=tmp_path, check=True, capture_output=True)

    published_calls: list[str] = []

    def fake_publish(repo_path, db_path, branch_name, **kwargs):
        published_calls.append(branch_name)
        return "https://github.com/org/repo/pull/99"

    monkeypatch.setattr("factory.panel.control.publish_approved_branch", fake_publish)

    app = create_app(tmp_path, db_path=db, token="tok-p2", allow_test_host=True, enable_background_relay=False)
    with TestClient(app) as client:
        caps = client.get("/api/office/capabilities").json()["capabilities"]
        assert len(caps) == 2
        tool_cap = next(c for c in caps if c["name"] == "handoff_bottleneck_stats")
        assert tool_cap["canRun"] is True
        assert tool_cap["canPublishPr"] is True

        run_res = client.post(f"/api/office/capabilities/{tool_cap['id']}/run", headers=_HEADERS)
        assert run_res.status_code == 200
        assert run_res.json()["status"] == "ok"
        assert "totalHandoffs" in run_res.json()["report"]

        pr_res = client.post(f"/api/office/capabilities/{tool_cap['id']}/publish-pr", headers=_HEADERS)
        assert pr_res.status_code == 200
        assert pr_res.json()["prUrl"] == "https://github.com/org/repo/pull/99"
        assert published_calls == ["feat/self-demo-1"]

    # Testa que publish_approved_branch delega evolution/* para scheduler._publish_github
    evo_called: list[str] = []

    def fake_evo_publish(job, result):
        evo_called.append(f"{job.skill_path.as_posix()}:{result.branch}")
        return "https://github.com/org/repo/pull/100"

    monkeypatch.setattr(scheduler, "_publish_github", fake_evo_publish)
    url = scheduler.publish_approved_branch(tmp_path, db, "evolution/skill-demo")
    assert url == "https://github.com/org/repo/pull/100"
    assert evo_called == ["src/factory/skills/holding-research/SKILL.md:evolution/skill-demo"]


def test_winsw_errors_ignores_normal_uvicorn_info_lines(tmp_path: Path):
    logs_dir = tmp_path / "deploy" / "winsw"
    logs_dir.mkdir(parents=True)
    (logs_dir / "chasingfknmoney-factory.err.log").write_text(
        "\n".join([
            "INFO:     Started server process [5020]",
            "INFO:     Waiting for application startup.",
            "INFO:     Application startup complete.",
            "INFO:     Uvicorn running on http://127.0.0.1:8080 (Press CTRL+C to quit)",
        ]),
        encoding="utf-8",
    )
    (logs_dir / "real-failure.err.log").write_text(
        "INFO:     Starting\nERROR:    Database locked\n",
        encoding="utf-8",
    )
    errs = cockpit._winsw_errors(tmp_path)
    assert "chasingfknmoney-factory.err.log" not in errs
    assert errs == {"real-failure.err.log": "ERROR:    Database locked"}


def test_office_metrics_wait_wall_and_hourly_buckets(tmp_path: Path):
    from datetime import datetime, timezone
    from factory.panel.common import _ensure_runtime_tables, _open_wal
    from factory.panel.office_metrics import _office_metrics

    db = tmp_path / "factory.db"
    _ensure_runtime_tables(db)
    now_ts = time.time()
    # Garante duas aprovações sobrepostas no mesmo dia local: 10m atras e 5m atras -> waitWallMsTotal ~ 10m (nao 15m)
    local_mid = datetime.fromtimestamp(now_ts).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    start_a = max(local_mid + 5.0, now_ts - 600.0)
    start_b = max(local_mid + 5.0, now_ts - 300.0)
    iso_a = datetime.fromtimestamp(start_a, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    iso_b = datetime.fromtimestamp(start_b, tz=timezone.utc).isoformat().replace("+00:00", "Z")

    with closing(_open_wal(db)) as conn, conn:
        for idx, created in enumerate((iso_a, iso_b), start=1):
            conn.execute(
                """INSERT INTO panel_approvals
                   (id, dedupe_key, user_id, session_id, invocation_id, call_id, agent_name, tool_name, summary, payload_json, status, created_at)
                   VALUES (?, ?, 'local', ?, 'inv', 'call', 'revisor', 'req', 'Teste waitWall', '{}', 'pending', ?)""",
                (f"apr-{idx}", f"dk-{idx}", f"s-{idx}", created),
            )

    metrics = _office_metrics(db, root=tmp_path, now=now_ts)
    expected_ms = round((now_ts - start_a) * 1000.0)
    assert abs(metrics["waitWallMsToday"] - expected_ms) <= 1500
    assert len(metrics["hourlyActivity"]) == 24
    assert sum(b["waitingMinutes"] for b in metrics["hourlyActivity"]) > 0
