"""Portão de qualidade Aegis obrigatório e recibos SHA-256/HMAC verificáveis."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import time
import uuid
from collections.abc import Mapping, Sequence
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, Query
from pydantic import BaseModel, Field

from .collaboration_hall import post_hall_message
from .db import SQLITE_TIMEOUT
from .panel.common import ApiError, _ensure_runtime_tables, _read_db, _tables
from .secrets_scanner import mask_secrets
from .security_gate import run_security_gate
from .security_trust import (
    AllowlistConflictError,
    UnsafeAllowlistPatternError,
    get_exec_allowlist,
    get_security_posture_summary,
    record_security_event,
    run_posture_scan,
    set_exec_allowlist,
)

GOVERNANCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS office_quality_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    target_id TEXT NOT NULL,
    ticket_id TEXT NOT NULL DEFAULT '',
    target_type TEXT NOT NULL DEFAULT 'delivery',
    reviewer TEXT NOT NULL DEFAULT 'aegis',
    status TEXT NOT NULL CHECK(status IN ('approved', 'rejected')),
    notes TEXT NOT NULL DEFAULT '',
    created_at_epoch REAL NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_quality_reviews_target
    ON office_quality_reviews(target_id, reviewer, id DESC);
CREATE INDEX IF NOT EXISTS idx_quality_reviews_ticket
    ON office_quality_reviews(ticket_id, reviewer, id DESC);

CREATE TABLE IF NOT EXISTS office_receipt_keys (
    key_id TEXT PRIMARY KEY,
    dedupe_key TEXT NOT NULL UNIQUE,
    hmac_secret TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


class AegisGateError(RuntimeError):
    """Bloqueia conclusão/aprovação quando o parecer obrigatório do Aegis está ausente."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.status_code = 403


class QualityReviewRequest(BaseModel):
    targetId: str = Field(min_length=1, max_length=160)
    ticketId: str = Field(default="", max_length=160)
    targetType: Literal["delivery", "task", "work_product"] = "delivery"
    reviewer: str = Field(default="aegis", min_length=1, max_length=60)
    status: Literal["approved", "rejected"]
    notes: str = Field(default="", max_length=1000)


class WorkProductReviewRequest(BaseModel):
    reviewState: Literal["approved", "rejected", "needs_changes", "pending_review"]


class AllowlistUpdateRequest(BaseModel):
    agents: dict[str, list[str]]
    hash: str | None = Field(default=None, max_length=128)


def _iso_from_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat().replace("+00:00", "Z")


def _open_wal(db_path: Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _ensure_runtime_tables(path)
    conn = sqlite3.connect(path, timeout=max(float(SQLITE_TIMEOUT), 30.0))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(GOVERNANCE_SCHEMA)
    return conn


def canonicalize_receipt_payload(payload: Mapping[str, Any]) -> str:
    """Serializa payload em JSON canônico ordenado para hash/assinatura determinística."""
    clean: dict[str, Any] = {}
    for k, v in sorted(payload.items()):
        if isinstance(v, str):
            clean[str(k)] = mask_secrets(v)
        else:
            clean[str(k)] = v
    return json.dumps(clean, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def get_or_create_receipt_secret(db_path: Path, *, key_id: str = "default") -> str:
    """Obtém ou cria chave HMAC local persistida apenas em SQLite WAL."""
    with closing(_open_wal(db_path)) as conn, conn:
        row = conn.execute(
            "SELECT hmac_secret FROM office_receipt_keys WHERE key_id = ?",
            (key_id,),
        ).fetchone()
        if row is not None and row["hmac_secret"]:
            return str(row["hmac_secret"])
        generated = secrets.token_hex(32)
        iso = _iso_from_ts(time.time())
        conn.execute(
            """INSERT OR IGNORE INTO office_receipt_keys (key_id, dedupe_key, hmac_secret, created_at)
               VALUES (?, ?, ?, ?)""",
            (key_id, f"rkey:{key_id}", generated, iso),
        )
        saved = conn.execute(
            "SELECT hmac_secret FROM office_receipt_keys WHERE key_id = ?",
            (key_id,),
        ).fetchone()
        assert saved is not None
        return str(saved["hmac_secret"])


def sign_delivery_receipt(db_path: Path, payload: Mapping[str, Any], *, key_id: str = "default") -> dict[str, str]:
    """Gera recibo com SHA-256 do payload canônico + assinatura HMAC-SHA256 local."""
    canonical = canonicalize_receipt_payload(payload)
    payload_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    secret = get_or_create_receipt_secret(db_path, key_id=key_id)
    sig = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    return {
        "payloadHash": payload_hash,
        "signature": sig,
        "algorithm": "HMAC-SHA256",
        "keyId": key_id,
    }


def verify_delivery_receipt(
    db_path: Path,
    payload: Mapping[str, Any],
    payload_hash: str | None,
    signature: str | None,
    *,
    key_id: str = "default",
) -> bool:
    """Verifica integridade do payload canônico contra SHA-256 + assinatura HMAC armazenada."""
    if not payload_hash or not signature:
        return False
    path = Path(db_path)
    if not path.is_file():
        return False
    canonical = canonicalize_receipt_payload(payload)
    expected_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if not hmac.compare_digest(expected_hash, str(payload_hash)):
        return False
    with _read_db(path) as conn:
        if "office_receipt_keys" not in _tables(conn):
            return False
        row = conn.execute(
            "SELECT hmac_secret FROM office_receipt_keys WHERE key_id = ?",
            (key_id,),
        ).fetchone()
    if row is None or not row["hmac_secret"]:
        return False
    expected_sig = hmac.new(
        str(row["hmac_secret"]).encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected_sig, str(signature))


def has_aegis_approval(
    db_path: Path,
    target_id: str,
    *,
    ticket_id: str = "",
    work_product_id: int | None = None,
) -> bool:
    """Verifica se o parecer mais recente do revisor `aegis` é `approved`."""
    path = Path(db_path)
    if not path.is_file():
        return False
    candidates = [str(x).strip() for x in (target_id, ticket_id) if str(x).strip()]
    if work_product_id is not None:
        candidates.append(f"wp:{int(work_product_id)}")
    if not candidates:
        return False

    placeholders = ",".join("?" for _ in candidates)
    with _read_db(path) as conn:
        if "office_quality_reviews" not in _tables(conn):
            return False
        row = conn.execute(
            f"""SELECT status FROM office_quality_reviews
                WHERE reviewer = 'aegis'
                  AND (target_id IN ({placeholders}) OR ticket_id IN ({placeholders}))
                ORDER BY created_at_epoch DESC, id DESC
                LIMIT 1""",
            (*candidates, *candidates),
        ).fetchone()
    return row is not None and str(row["status"]) == "approved"


def assert_aegis_gate_for_delivery(
    db_path: Path,
    target_id: str,
    *,
    ticket_id: str = "",
    work_product_id: int | None = None,
) -> None:
    """Exige parecer formal `approved` do portão Aegis antes de aprovar/concluir."""
    if has_aegis_approval(db_path, target_id, ticket_id=ticket_id, work_product_id=work_product_id):
        return
    raise AegisGateError(
        "Aprovação obrigatória do portão Aegis ausente para concluir ou aprovar esta entrega."
    )


def record_quality_review(
    db_path: Path,
    target_id: str,
    *,
    reviewer: str = "aegis",
    status: Literal["approved", "rejected"] = "approved",
    notes: str = "",
    target_type: str = "delivery",
    ticket_id: str = "",
    dedupe_key: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Grava parecer em `office_quality_reviews`; se rejeitado, devolve tarefa para `in_progress`."""
    if status not in {"approved", "rejected"}:
        raise ValueError(f"status inválido para quality review: {status!r}")
    ts = time.time() if now is None else float(now)
    iso = _iso_from_ts(ts)
    clean_target = mask_secrets(str(target_id).strip())[:160]
    clean_ticket = mask_secrets(str(ticket_id or "").strip())[:160]
    clean_reviewer = mask_secrets(str(reviewer or "aegis").strip().casefold())[:60] or "aegis"
    clean_notes = mask_secrets(" ".join((notes or "").split()))[:500]
    key = dedupe_key or f"qr:{clean_reviewer}:{clean_target}:{uuid.uuid4().hex[:10]}"

    with closing(_open_wal(db_path)) as conn, conn:
        cur = conn.execute(
            """INSERT OR IGNORE INTO office_quality_reviews
               (dedupe_key, target_id, ticket_id, target_type, reviewer, status, notes, created_at_epoch, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (key, clean_target, clean_ticket or clean_target, target_type[:40], clean_reviewer, status, clean_notes, ts, iso),
        )
        row_id = int(cur.lastrowid or 0)
        tables = _tables(conn)
        match_ids = tuple(dict.fromkeys([x for x in (clean_target, clean_ticket) if x]))
        if status == "rejected" and match_ids:
            ph = ",".join("?" for _ in match_ids)
            if "panel_tasks" in tables:
                reason = f"Reprovado no portão {clean_reviewer}: {clean_notes or 'ajustes necessários'}"[:500]
                cols = {r[1] for r in conn.execute("PRAGMA table_info(panel_tasks)").fetchall()}
                if "result_summary" in cols:
                    conn.execute(
                        f"UPDATE panel_tasks SET status = 'in_progress', locked_by = NULL, locked_at = NULL, result_summary = ?, updated_at = ? WHERE id IN ({ph})",
                        (reason, iso, *match_ids),
                    )
                else:
                    conn.execute(
                        f"UPDATE panel_tasks SET status = 'in_progress', locked_by = NULL, locked_at = NULL, updated_at = ? WHERE id IN ({ph})",
                        (iso, *match_ids),
                    )
            if "office_work_products" in tables:
                conn.execute(
                    f"UPDATE office_work_products SET review_state = 'needs_changes' WHERE ticket_id IN ({ph})",
                    match_ids,
                )

    return {
        "id": row_id,
        "targetId": clean_target,
        "ticketId": clean_ticket or clean_target,
        "reviewer": clean_reviewer,
        "status": status,
        "notes": clean_notes,
        "createdAt": iso,
    }


def list_quality_reviews(db_path: Path, *, target_id: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
    """Lista revisões do portão de qualidade sem criar banco inexistente."""
    path = Path(db_path)
    if not path.is_file():
        return []
    capped = max(1, min(100, int(limit)))
    with _read_db(path) as conn:
        if "office_quality_reviews" not in _tables(conn):
            return []
        if target_id:
            rows = conn.execute(
                "SELECT * FROM office_quality_reviews WHERE target_id = ? OR ticket_id = ? ORDER BY id DESC LIMIT ?",
                (target_id, target_id, capped),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM office_quality_reviews ORDER BY id DESC LIMIT ?",
                (capped,),
            ).fetchall()
    return [
        {
            "id": int(r["id"]),
            "targetId": mask_secrets(str(r["target_id"])),
            "ticketId": mask_secrets(str(r["ticket_id"])),
            "targetType": str(r["target_type"]),
            "reviewer": str(r["reviewer"]),
            "status": str(r["status"]),
            "notes": mask_secrets(str(r["notes"] or "")),
            "createdAt": str(r["created_at"]),
        }
        for r in rows
    ]


def record_ceo_decision_governance(
    db_path: Path,
    *,
    approval_id: str,
    agent_name: str,
    decision: str,
    title: str,
    comment: str = "",
    ticket_id: str = "",
    source_task_id: str = "",
) -> None:
    """Registra parecer Aegis + evento de confiança ao concluir decisão do CEO."""
    target = ticket_id or source_task_id or approval_id
    if decision == "approved":
        record_quality_review(
            db_path,
            target_id=target,
            ticket_id=ticket_id or source_task_id,
            reviewer="aegis",
            status="approved",
            notes=f"Aprovado no portão CEO/Aegis: {title}"[:400],
            dedupe_key=f"qr:aegis:{approval_id}",
        )
        record_security_event(
            db_path,
            "delivery.approved",
            agent_name=agent_name,
            severity="info",
            detail=f"Entrega aprovada: {title[:120]}",
            dedupe_key=f"sec-ap:{approval_id}",
        )
    else:
        record_security_event(
            db_path,
            "delivery.rejected",
            agent_name=agent_name,
            severity="warning",
            detail=f"Entrega rejeitada ({title[:80]}): {comment[:160]}",
            dedupe_key=f"sec-rej:{approval_id}",
        )


def register_governance_routes(app: FastAPI, root: Path, database: Path) -> None:
    """Registra rotas de quality gate Aegis, postura FixSafety e allowlist `always_allow`."""
    from .work_products import update_work_product_review_state

    @app.get("/api/office/quality-review")
    def get_quality_reviews(target_id: str | None = Query(default=None), limit: int = Query(default=20, ge=1, le=100)):
        return {"reviews": list_quality_reviews(database, target_id=target_id, limit=limit)}

    @app.post("/api/office/quality-review")
    def create_quality_review(body: QualityReviewRequest):
        return record_quality_review(
            database,
            body.targetId,
            reviewer=body.reviewer,
            status=body.status,
            notes=body.notes,
            target_type=body.targetType,
            ticket_id=body.ticketId,
        )

    @app.post("/api/office/work-products/{product_id}/review")
    def review_work_product(product_id: int, body: WorkProductReviewRequest):
        try:
            changed = update_work_product_review_state(
                database,
                product_id=product_id,
                review_state=body.reviewState,
            )
        except AegisGateError as exc:
            raise ApiError(403, "AEGIS_APPROVAL_REQUIRED", str(exc)) from exc
        if changed == 0:
            raise ApiError(404, "WORK_PRODUCT_NOT_FOUND", "Work product not found")
        return {"updated": changed, "productId": product_id, "reviewState": body.reviewState}

    @app.get("/api/office/posture")
    def office_posture():
        return {
            **run_posture_scan(database, root=root),
            "summary": get_security_posture_summary(database),
        }

    @app.get("/api/office/exec-allowlist")
    def office_exec_allowlist():
        return get_exec_allowlist(database)

    @app.put("/api/office/exec-allowlist")
    def update_office_exec_allowlist(body: AllowlistUpdateRequest):
        try:
            return set_exec_allowlist(database, body.agents, expected_hash=body.hash)
        except AllowlistConflictError as exc:
            raise ApiError(409, "ALLOWLIST_HASH_CONFLICT", str(exc)) from exc
        except UnsafeAllowlistPatternError as exc:
            raise ApiError(400, "UNSAFE_ALLOWLIST_PATTERN", str(exc)) from exc


def has_pending_review_work(db_path: Path) -> bool:
    """Indica se há work products em `pending_review` ou cards da sala em `review`."""
    path = Path(db_path)
    if not path.is_file():
        return False
    with _read_db(path) as conn:
        tables = _tables(conn)
        if "office_work_products" in tables:
            row = conn.execute(
                "SELECT 1 FROM office_work_products WHERE review_state = 'pending_review' LIMIT 1"
            ).fetchone()
            if row is not None:
                return True
        if "collaboration_hall_cards" in tables:
            row = conn.execute(
                """SELECT 1 FROM collaboration_hall_cards
                   WHERE stage = 'review' AND (locked_by IS NULL OR locked_by = '')
                   LIMIT 1"""
            ).fetchone()
            if row is not None:
                return True
    return False


def _resolve_safe_python_files(
    files_changed: Sequence[str],
    office_root: Path,
    sandbox_root: Path,
) -> list[Path]:
    root_resolved = Path(office_root).resolve()
    sandbox_resolved = Path(sandbox_root).resolve()
    resolved: list[Path] = []
    for raw in files_changed:
        text = str(raw or "").strip()
        if not text:
            continue
        candidate = Path(text)
        if not candidate.is_absolute():
            candidate = root_resolved / candidate
        try:
            real = candidate.resolve()
        except OSError:
            continue
        if real.suffix.casefold() != ".py" or not real.is_file():
            continue
        if real.is_relative_to(root_resolved) or real.is_relative_to(sandbox_resolved):
            resolved.append(real)
    return resolved


def _transition_review_card(
    db_path: Path,
    card_key: str,
    *,
    approved: bool,
    ticket_id: str,
    owner_agent: str,
    notes: str,
    dedupe_suffix: str,
    ts: float,
) -> bool:
    with _read_db(db_path) as conn:
        if "collaboration_hall_cards" not in _tables(conn):
            return False
        card = conn.execute(
            "SELECT card_key, stage FROM collaboration_hall_cards WHERE (card_key = ? OR ticket_id = ?) AND (locked_by IS NULL OR locked_by = '') LIMIT 1",
            (card_key, ticket_id or card_key),
        ).fetchone()
    if card is None or str(card["stage"]) != "review":
        return False
    target_key = str(card["card_key"])
    return_owner = owner_agent if owner_agent in {"coder", "pesquisador", "triagem", "estudioso", "evolution"} else "coder"
    post_hall_message(
        db_path,
        card_key=target_key,
        agent_name="revisor",
        summary=f"Aegis ({'aprovado' if approved else 'devolvido'}): {notes[:180]}",
        ticket_id=ticket_id or target_key,
        stage="done" if approved else "discussion",
        handoff={
            "goal": "Revisão obrigatória do portão Aegis",
            "currentResult": notes[:300],
            "doneWhen": "Aprovado pelo Revisor/Aegis" if approved else "Corrigir pendências apontadas pelo Revisor",
            "blockers": [] if approved else [notes[:160]],
            "nextOwner": "revisor" if approved else return_owner,
        },
        dedupe_key=f"hall-aegis:{dedupe_suffix}:{'ok' if approved else 'rej'}",
        enforce_lock=False,
        now=ts,
    )
    return True


def _evaluate_work_product(
    wp: Mapping[str, Any],
    office_root: Path,
    sandbox_root: Path,
) -> tuple[bool, str]:
    if wp.get("payloadHash") and not wp.get("receiptVerified"):
        return False, "Recibo SHA-256/HMAC inválido ou adulterado."
    summary = str(wp.get("summary") or "").strip()
    if len(summary) < 8 or summary.casefold() == "sem novidades":
        return False, "Entrega sem conteúdo substantivo para aprovação."
    py_files = _resolve_safe_python_files(wp.get("filesChanged") or [], office_root, sandbox_root)
    if py_files:
        report = run_security_gate(py_files, target_dir=None)
        if report.get("status") == "blocked":
            findings = list(report.get("blockingFindings") or ["Security Gate bloqueou entrega."])
            return False, str(findings[0])[:300]
    return True, f"Aprovado pelo Revisor/Aegis: {str(wp.get('title') or '')[:160]}".strip()


def process_pending_revisor_reviews(
    db_path: Path,
    office_root: Path,
    sandbox_root: Path,
    *,
    limit: int = 25,
    now: float | None = None,
) -> dict[str, Any]:
    """Consome `pending_review` e cards `review`, registrando pareceres Aegis e avançando/devolvendo cards."""
    from .work_products import list_work_products, update_work_product_review_state

    path = Path(db_path)
    if not path.is_file():
        return {"processed": 0, "approved": 0, "rejected": 0, "cardsTransitioned": 0}
    ts = time.time() if now is None else float(now)
    approved_count = 0
    rejected_count = 0
    cards_transitioned = 0

    pending_wps = list(reversed(list_work_products(path, limit=max(1, min(100, int(limit))), review_state="pending_review")))
    for wp in pending_wps:
        wp_id = int(wp["id"])
        ticket_id = str(wp.get("ticketId") or "").strip()
        agent_name = str(wp.get("agentName") or "coder").strip()
        ok, notes = _evaluate_work_product(wp, office_root, sandbox_root)
        status: Literal["approved", "rejected"] = "approved" if ok else "rejected"
        record_quality_review(
            path,
            target_id=ticket_id or f"wp:{wp_id}",
            ticket_id=ticket_id,
            target_type="work_product",
            reviewer="aegis",
            status=status,
            notes=notes,
            dedupe_key=f"qr:aegis:wp:{wp_id}",
            now=ts,
        )
        update_work_product_review_state(
            path,
            product_id=wp_id,
            review_state="approved" if ok else "needs_changes",
        )
        if ok:
            approved_count += 1
        else:
            rejected_count += 1
        card_ref = ticket_id or f"wp:{wp_id}"
        if _transition_review_card(
            path,
            card_ref,
            approved=ok,
            ticket_id=ticket_id,
            owner_agent=agent_name,
            notes=notes,
            dedupe_suffix=f"wp:{wp_id}",
            ts=ts,
        ):
            cards_transitioned += 1

    pending_cards: list[tuple[str, str, str, str, str, str, str]] = []
    with _read_db(path) as conn:
        tables = _tables(conn)
        review_cards = (
            conn.execute(
                """SELECT card_key, ticket_id, owner_agent, title
                   FROM collaboration_hall_cards
                   WHERE stage = 'review' AND (locked_by IS NULL OR locked_by = '')
                   ORDER BY updated_at ASC LIMIT ?""",
                (max(1, min(100, int(limit))),),
            ).fetchall()
            if "collaboration_hall_cards" in tables
            else []
        )
        for card in review_cards:
            ckey = str(card["card_key"])
            tid = str(card["ticket_id"] or "").strip()
            owner = str(card["owner_agent"] or "coder").strip()
            wp_row = (
                conn.execute(
                    "SELECT review_state, title FROM office_work_products WHERE ticket_id = ? ORDER BY id DESC LIMIT 1",
                    (tid or ckey,),
                ).fetchone()
                if "office_work_products" in tables
                else None
            )
            msg_row = (
                conn.execute(
                    "SELECT summary FROM collaboration_hall_messages WHERE card_key = ? ORDER BY id DESC LIMIT 1",
                    (ckey,),
                ).fetchone()
                if "collaboration_hall_messages" in tables
                else None
            )
            pending_cards.append(
                (
                    ckey,
                    tid,
                    owner,
                    str(card["title"] or "").strip(),
                    str(wp_row["review_state"]) if wp_row is not None else "",
                    str(wp_row["title"] or "") if wp_row is not None else "",
                    str(msg_row["summary"] or "").strip() if msg_row is not None else "",
                )
            )

    for ckey, tid, owner, card_title, wp_state, wp_title, msg_sum in pending_cards:
        if wp_state in {"approved", "rejected", "needs_changes"}:
            is_ok = wp_state == "approved"
            note = f"Sincronizado com parecer Aegis ({wp_state}): {wp_title[:120]}"
        else:
            effective_sum = msg_sum or card_title
            is_ok = bool(effective_sum) and len(effective_sum) >= 8 and "sem novidades" not in effective_sum.casefold()
            note = f"Parecer Aegis em card: {effective_sum[:160]}" if is_ok else "Card sem entrega substantiva; devolvido da revisão."
            record_quality_review(
                path,
                target_id=tid or ckey,
                ticket_id=tid or ckey,
                target_type="delivery",
                reviewer="aegis",
                status="approved" if is_ok else "rejected",
                notes=note,
                dedupe_key=f"qr:aegis:card:{ckey}",
                now=ts,
            )
            if is_ok:
                approved_count += 1
            else:
                rejected_count += 1
        if _transition_review_card(
            path,
            ckey,
            approved=is_ok,
            ticket_id=tid,
            owner_agent=owner,
            notes=note,
            dedupe_suffix=f"card:{ckey}:{int(ts * 1000)}",
            ts=ts,
        ):
            cards_transitioned += 1

    return {
        "processed": approved_count + rejected_count,
        "approved": approved_count,
        "rejected": rejected_count,
        "cardsTransitioned": cards_transitioned,
    }
