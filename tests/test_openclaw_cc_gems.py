"""Testes dos 4 itens de ouro pinçados do openclaw-control-center."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from factory.collaboration_hall import (
    HALL_SPEAKER_ORDER,
    HallExecutionLockError,
    acquire_hall_lock,
    list_hall_feed,
    post_hall_message,
    release_hall_lock,
    resolve_next_hall_speaker,
)
from factory.context_pressure import classify_context_pressure, compute_desks_context_pressure
from factory.db import initialize_db
from factory.living_dispatch import enqueue_agent_wakeup
from factory.office_control import (
    compute_idle_backoff_delay,
    get_office_control,
    reset_idle_backoff,
    step_idle_backoff,
)
from factory.panel.common import _ensure_runtime_tables, _open_wal
from factory.panel.office_metrics import _office_snapshot
from factory.panel_api import create_app
from factory.task_watchdog import inspect_stalled_runs, scan_stalled_runs_and_heal
from factory.telemetry_budget import _USAGE_SCHEMA
from factory.ticket_inbox import set_agent_desk_state


def test_context_pressure_thresholds_and_snapshot_exposure(tmp_path: Path) -> None:
    """Classifica pressão ok/warn(>=70%)/critical(>=90%) por mesa e alerta no snapshot."""
    ok = classify_context_pressure(10_000, 2_000, 100_000)
    warn = classify_context_pressure(60_000, 12_000, 100_000)
    crit = classify_context_pressure(85_000, 10_000, 100_000)

    assert ok["thresholdState"] == "ok" and ok["paceLabel"] == "Estável"
    assert warn["thresholdState"] == "warn" and warn["paceLabel"] == "Subindo"
    assert crit["thresholdState"] == "critical" and crit["paceLabel"] == "Queima rápida"

    db_path = tmp_path / "factory.db"
    asyncio.run(initialize_db(db_path))
    now = 1_750_000_000.0
    recorded = datetime.fromtimestamp(now - 60.0, tz=timezone.utc).isoformat()
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(_USAGE_SCHEMA)
        conn.execute(
            """INSERT INTO model_usage
               (dedupe_key, recorded_at, routine_id, alias, route, input_tokens, output_tokens, cost_usd, cooldown_until)
               VALUES (?, ?, 'coder', 'holding-code-free', 'openrouter/qwen', 100000, 20000, 0.0, '')""",
            ("u-coder-1", recorded),
        )
        conn.execute(
            """INSERT INTO model_usage
               (dedupe_key, recorded_at, routine_id, alias, route, input_tokens, output_tokens, cost_usd, cooldown_until)
               VALUES (?, ?, 'triagem', 'holding-triage-free', 'gemma3:4b', 22000, 3000, 0.0, '')""",
            ("u-triagem-1", recorded),
        )

    per_desk, summary = compute_desks_context_pressure(
        db_path,
        [
            {"agentName": "coder", "modelAlias": "holding-code-free"},
            {"agentName": "triagem", "modelAlias": "holding-triage-free"},
            {"agentName": "estudioso", "modelAlias": "holding-fast-free"},
        ],
        now=now,
    )
    assert per_desk["coder"]["thresholdState"] == "critical"
    assert per_desk["coder"]["paceLabel"] == "Queima rápida"
    assert per_desk["triagem"]["thresholdState"] == "warn"
    assert per_desk["triagem"]["paceLabel"] == "Subindo"
    assert per_desk["estudioso"]["thresholdState"] == "ok"
    assert summary["alertActive"] is True
    assert summary["criticalCount"] == 1
    assert summary["warnCount"] == 1

    snapshot = _office_snapshot(db_path)
    assert "contextPressure" in snapshot["metrics"]
    coder_desk = next(d for d in snapshot["desks"] if d["agentName"] == "coder")
    assert "contextPressure" in coder_desk


def test_collaboration_hall_turn_order_execution_lock_and_api(tmp_path: Path) -> None:
    """Garante política de fala ordenada, trava exclusiva de 1 dono e GET /api/office/hall."""
    db_path = tmp_path / "factory.db"
    asyncio.run(initialize_db(db_path))

    assert HALL_SPEAKER_ORDER == ("estudioso", "pesquisador", "triagem", "coder", "revisor")
    card_key = "ticket-hall-42"

    m1 = post_hall_message(
        db_path,
        card_key,
        "estudioso",
        "Identifiquei gargalo na coleta de radar",
        ticket_id=card_key,
        title="Melhorar radar semanal",
        stage="discussion",
        handoff={
            "goal": "Acelerar radar semanal",
            "currentResult": "3 fontes mapeadas",
            "doneWhen": "Checklist validado com testes",
            "blockers": ["nenhum"],
            "nextOwner": "pesquisador",
        },
    )
    assert m1["nextSpeaker"] == "pesquisador"
    assert resolve_next_hall_speaker(db_path, card_key) == "pesquisador"

    lock = acquire_hall_lock(db_path, card_key, "coder", title="Melhorar radar semanal")
    assert lock["lockedBy"] == "coder"

    with pytest.raises(HallExecutionLockError):
        acquire_hall_lock(db_path, card_key, "estudioso")

    with pytest.raises(HallExecutionLockError):
        post_hall_message(
            db_path,
            card_key,
            "revisor",
            "Tentando escrever no card travado durante execução",
            stage="execution",
        )

    post_hall_message(
        db_path,
        card_key,
        "coder",
        "Implementei módulo e rodei pytest",
        stage="execution",
        handoff={
            "goal": "Acelerar radar semanal",
            "currentResult": "Implementado e testado",
            "doneWhen": "Aprovação do revisor",
            "blockers": [],
            "nextOwner": "revisor",
        },
    )
    rel = release_hall_lock(db_path, card_key, agent_name="coder", next_stage="review")
    assert rel["released"] is True and rel["stage"] == "review"

    feed = list_hall_feed(db_path, card_key=card_key)
    assert len(feed["messages"]) == 2
    assert feed["activeLocks"] == []

    app = create_app(tmp_path, db_path=db_path, token="test-token", allow_test_host=True, enable_background_relay=False)
    with TestClient(app) as client:
        resp = client.get("/api/office/hall", headers={"Authorization": "Bearer test-token"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["speakerOrder"] == list(HALL_SPEAKER_ORDER)
    assert len(body["cards"]) == 1
    assert body["messages"][0]["handoff"]["nextOwner"] == "revisor"


def test_stalled_runs_detection_and_auto_heal(tmp_path: Path) -> None:
    """Detecta sessão/lock travado combinando evidenceAgeMs + lockAgeMs e auto-cura com auditoria."""
    db_path = tmp_path / "factory.db"
    asyncio.run(initialize_db(db_path))

    old_ts = 1_750_000_000.0
    old_iso = datetime.fromtimestamp(old_ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    _ensure_runtime_tables(db_path)
    with closing(_open_wal(db_path)) as conn, conn:
        conn.execute(
            """INSERT INTO panel_tasks
               (id, title, description, status, priority, assigned_agent, locked_by, locked_at, created_at, updated_at)
               VALUES ('task-stall-1', 'Tarefa travada', 'desc', 'in_progress', 'high', 'coder', 'run-dead-1', ?, ?, ?)""",
            (old_iso, old_iso, old_iso),
        )
    set_agent_desk_state(db_path, "coder", "trabalhando", ticket_id="task-stall-1", stage="code", now=old_ts)
    acquire_hall_lock(db_path, "card-stall-1", "coder", now=old_ts)

    now = old_ts + 400.0  # > lock_max_age_seconds (300s)
    before = inspect_stalled_runs(db_path, evidence_max_age_seconds=1800.0, lock_max_age_seconds=300.0, now=now)
    assert before["status"] == "stalled"
    assert before["stalledCount"] == 3
    assert all(r["lockAgeMs"] >= 400_000 for r in before["runs"])

    heal = scan_stalled_runs_and_heal(db_path, evidence_max_age_seconds=1800.0, lock_max_age_seconds=300.0, now=now)
    assert heal["status"] == "healed"
    assert heal["healedCount"] == 3

    after = inspect_stalled_runs(db_path, evidence_max_age_seconds=1800.0, lock_max_age_seconds=300.0, now=now)
    assert after["status"] == "healthy"
    assert after["stalledCount"] == 0
    assert after["healedTodayCount"] == 3


def test_exponential_idle_backoff_and_ceo_reset(tmp_path: Path) -> None:
    """Aplica backoff exponencial em ociosidade e zera imediatamente quando há atividade ou CEO."""
    assert compute_idle_backoff_delay(10.0, 0, 300.0) == 10.0
    assert compute_idle_backoff_delay(10.0, 1, 300.0) == 20.0
    assert compute_idle_backoff_delay(10.0, 2, 300.0) == 40.0
    assert compute_idle_backoff_delay(10.0, 4, 300.0) == 160.0
    assert compute_idle_backoff_delay(10.0, 9, 120.0) == 120.0

    db_path = tmp_path / "factory.db"
    asyncio.run(initialize_db(db_path))

    s1 = step_idle_backoff(db_path, had_activity=False, base_delay=15.0, max_delay=300.0)
    s2 = step_idle_backoff(db_path, had_activity=False, base_delay=15.0, max_delay=300.0)
    s3 = step_idle_backoff(db_path, had_activity=False, base_delay=15.0, max_delay=300.0)
    assert s1["idleStreak"] == 1 and s1["nextDelaySeconds"] == 30.0
    assert s2["idleStreak"] == 2 and s2["nextDelaySeconds"] == 60.0
    assert s3["idleStreak"] == 3 and s3["nextDelaySeconds"] == 120.0

    # Enfileirar wakeup / interação do CEO zera o idleStreak
    enqueue_agent_wakeup(db_path, "coder", task_id="ceo-order-1", reason="Nova ordem do CEO")
    ctrl = get_office_control(db_path)
    assert ctrl["idleStreak"] == 0

    step_idle_backoff(db_path, had_activity=False, base_delay=15.0, max_delay=300.0)
    assert get_office_control(db_path)["idleStreak"] == 1
    reset_idle_backoff(db_path)
    assert get_office_control(db_path)["idleStreak"] == 0
