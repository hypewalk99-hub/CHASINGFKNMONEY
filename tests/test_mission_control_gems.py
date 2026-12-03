"""Testes dos 4 itens de ouro pinçados do #6 builderz-labs/mission-control."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from factory.db import initialize_db
from factory.governance_gate import (
    AegisGateError,
    record_quality_review,
    verify_delivery_receipt,
)
from factory.office_control import (
    AllowlistConflictError,
    UnsafeAllowlistPatternError,
    get_exec_allowlist,
    is_sandbox_command_allowed,
    set_exec_allowlist,
)
from factory.panel.office_metrics import _office_snapshot
from factory.panel_api import create_app
from factory.security_gate import run_posture_scan
from factory.security_trust import get_security_posture_summary, record_security_event
from factory.work_products import (
    list_work_products,
    record_work_product,
    update_work_product_review_state,
)


def test_aegis_gate_blocks_done_and_approved_without_review_and_bounces_rejected(tmp_path: Path) -> None:
    """Exige parecer Aegis `approved` (HTTP 403 se pular) e devolve para `in_progress` se rejeitado."""
    db = tmp_path / "factory.db"
    asyncio.run(initialize_db(db))

    app = create_app(tmp_path, db_path=db, token="tok-aegis", allow_test_host=True, enable_background_relay=False)
    headers = {"X-Factory-Token": "tok-aegis", "Origin": "http://127.0.0.1:8080"}

    with TestClient(app) as client:
        created = client.post(
            "/api/tasks",
            headers=headers,
            json={"title": "Implementar auditoria", "description": "Validar portão Aegis", "priority": "high"},
        )
        assert created.status_code == 201, created.text
        task = created.json()
        task_id = task["id"]

        wp = record_work_product(
            db,
            product_type="code_patch",
            agent_name="coder",
            title="Implementar auditoria",
            summary="Código pronto aguardando portão Aegis",
            files_changed=["sandbox/app.py"],
            review_state="pending_review",
            ticket_id=task_id,
        )

        # Tentar concluir task ou aprovar entrega sem Aegis -> bloqueado com 403 / AegisGateError
        res_patch = client.patch(f"/api/tasks/{task_id}", headers=headers, json={"status": "done"})
        assert res_patch.status_code == 403
        assert res_patch.json()["code"] == "AEGIS_APPROVAL_REQUIRED"

        res_wp = client.post(
            f"/api/office/work-products/{wp['id']}/review",
            headers=headers,
            json={"reviewState": "approved"},
        )
        assert res_wp.status_code == 403
        assert res_wp.json()["code"] == "AEGIS_APPROVAL_REQUIRED"

        with pytest.raises(AegisGateError):
            update_work_product_review_state(db, product_id=wp["id"], review_state="approved")

        # Rejeição devolve a tarefa para in_progress gravando motivo
        rej = client.post(
            "/api/office/quality-review",
            headers=headers,
            json={
                "targetId": task_id,
                "ticketId": task_id,
                "reviewer": "aegis",
                "status": "rejected",
                "notes": "Faltou teste de borda",
            },
        )
        assert rej.status_code == 200
        bounced = client.get(f"/api/tasks/{task_id}").json()
        assert bounced["status"] == "in_progress"
        assert "Faltou teste de borda" in (bounced.get("resultSummary") or "")

        # Parecer Aegis approved libera aprovação da entrega e fechamento da task
        ok_qr = client.post(
            "/api/office/quality-review",
            headers=headers,
            json={
                "targetId": task_id,
                "ticketId": task_id,
                "reviewer": "aegis",
                "status": "approved",
                "notes": "Todos os testes aprovados",
            },
        )
        assert ok_qr.status_code == 200
        assert client.post(
            f"/api/office/work-products/{wp['id']}/review",
            headers=headers,
            json={"reviewState": "approved"},
        ).status_code == 200
        assert client.patch(f"/api/tasks/{task_id}", headers=headers, json={"status": "done"}).status_code == 200


def test_signed_sha256_receipt_detects_tampering(tmp_path: Path) -> None:
    """Recibo SHA-256 + HMAC verifica entrega íntegra e falha se payload for adulterado."""
    db = tmp_path / "factory.db"
    asyncio.run(initialize_db(db))

    wp = record_work_product(
        db,
        product_type="skill",
        agent_name="evolution",
        title="Skill validada",
        summary="Score subiu de 0.6 para 0.9",
        files_changed=["sandbox/skills/demo/SKILL.md"],
        review_state="pending_review",
        ticket_id="tk-rec-1",
    )
    assert wp["receiptVerified"] is True
    assert len(wp["payloadHash"]) == 64

    items = list_work_products(db, limit=10)
    assert len(items) == 1 and items[0]["receiptVerified"] is True

    # Verifica helper direto e detecção de adulteração no banco
    with closing(sqlite3.connect(db)) as conn:
        sig = conn.execute("SELECT receipt_signature FROM office_work_products WHERE id = ?", (wp["id"],)).fetchone()[0]
    assert verify_delivery_receipt(
        db,
        {
            "type": "skill",
            "agentName": "evolution",
            "ticketId": "tk-rec-1",
            "title": "Skill validada",
            "summary": "Score subiu de 0.6 para 0.9",
            "filesChanged": ["sandbox/skills/demo/SKILL.md"],
            "branchOrUrl": "",
        },
        wp["payloadHash"],
        sig,
    )

    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE office_work_products SET summary = 'Adulterado!' WHERE id = ?", (wp["id"],))
    tampered = list_work_products(db, limit=10)
    assert tampered[0]["receiptVerified"] is False


def test_security_events_and_dynamic_trust_score_in_snapshot(tmp_path: Path) -> None:
    """Eventos críticos reduzem Trust Score do agente, aprovações elevam, e snapshot expõe postura."""
    db = tmp_path / "factory.db"
    asyncio.run(initialize_db(db))

    r1 = record_security_event(
        db,
        "injection.attempt",
        agent_name="coder",
        severity="critical",
        detail="Prompt injection bloqueada no sandbox",
    )
    assert r1["trustScore"] == pytest.approx(0.85, abs=0.001)

    r2 = record_security_event(
        db,
        "delivery.approved",
        agent_name="coder",
        severity="info",
        detail="Entrega validada pelo CEO",
    )
    assert r2["trustScore"] == pytest.approx(0.88, abs=0.001)

    posture = get_security_posture_summary(db)
    assert 0 <= posture["securityPostureScore"] < 100
    assert posture["criticalEvents"] == 1

    snap = _office_snapshot(db)
    assert snap["metrics"]["securityPostureScore"] == posture["securityPostureScore"]
    coder_desk = next(d for d in snap["desks"] if d["agentName"] == "coder")
    assert coder_desk["trustScore"] == pytest.approx(0.88, abs=0.001)


def test_posture_scan_fix_safety_and_sandbox_allowlist_conflict_control(tmp_path: Path) -> None:
    """Valida classificação FixSafety e allowlist `always_allow` restrita a `sandbox/` com hash 409."""
    db = tmp_path / "factory.db"
    asyncio.run(initialize_db(db))

    backup_dir = tmp_path / ".factory-locks" / "backups"
    backup_dir.mkdir(parents=True)
    (backup_dir / "factory-latest.db").write_bytes(b"sqlite")

    scan_ok = run_posture_scan(db, root=tmp_path, litellm_url="http://127.0.0.1:4000/v1")
    by_id = {c["id"]: c for c in scan_ok["checks"]}
    assert by_id["backup_freshness"]["status"] == "pass"
    assert by_id["backup_freshness"]["fixSafety"] == "safe"
    assert by_id["litellm_loopback_bind"]["status"] == "pass"
    assert by_id["litellm_loopback_bind"]["fixSafety"] == "requires-restart"
    assert by_id["monty_sandbox_ready"]["fixSafety"] == "requires-review"

    scan_remote = run_posture_scan(db, root=tmp_path, litellm_url="http://192.168.1.50:4000/v1")
    remote_check = {c["id"]: c for c in scan_remote["checks"]}["litellm_loopback_bind"]
    assert remote_check["status"] == "fail"

    with pytest.raises(UnsafeAllowlistPatternError):
        set_exec_allowlist(db, {"coder": ["pytest ../secrets"]})
    with pytest.raises(UnsafeAllowlistPatternError):
        set_exec_allowlist(db, {"coder": ["rm -rf C:/Windows"]})

    initial = get_exec_allowlist(db)
    saved = set_exec_allowlist(
        db,
        {"coder": ["pytest sandbox/*", "python sandbox/*.py"]},
        expected_hash=initial["hash"],
    )
    assert is_sandbox_command_allowed(db, "coder", "pytest sandbox/test_app.py") is True
    assert is_sandbox_command_allowed(db, "coder", "pytest tests/test_core.py") is False

    with pytest.raises(AllowlistConflictError):
        set_exec_allowlist(db, {"coder": ["pytest sandbox/*"]}, expected_hash=initial["hash"])
    assert len(saved["hash"]) == 64
