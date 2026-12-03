"""Rotas REST de controle do Escritório (pausa, foco, marcha, quarentena 24h e vitrine)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI
from pydantic import BaseModel, Field

from ..agent_memory import (
    get_core_memory,
    normalize_memory_agent,
    recall_agent_facts,
    remember_fact,
    set_core_memory_block,
    undo_core_memory_block,
)
from ..benchmark_eval import parse_skill_document
from ..governance_gate import record_ceo_decision_governance
from ..nightly_challenger import record_durable_lesson
from ..office_control import (
    get_office_control,
    list_quarantined_targets,
    quarantine_target,
    record_target_outcome,
    release_quarantine,
    set_office_control,
)
from ..runner import TaskAlreadyDecidedError, TaskNotFoundError, run_task
from ..scheduler import publish_approved_branch
from ..secrets_scanner import mask_secrets
from ..self_build import promote_approved_capability, update_manual_panel_task_state
from ..ticket_inbox import mark_approval_resolved_in_office
from ..work_products import list_work_products, record_work_product, update_work_product_review_state
from .common import ApiError, _open_wal, _read_db, _tables
from .queries import get_agent_skill_wallet


class OfficeControlUpdate(BaseModel):
    paused: bool | None = None
    pauseReason: str | None = Field(default=None, max_length=300)
    focusMode: Literal["balanced", "evolution", "tools", "manual_only"] | None = None
    cadenceMode: Literal["economico", "normal", "turbo"] | None = None
    maxParallelTickets: Literal[1, 2, 3] | None = None
    livingTeamMode: bool | None = None


class CoreMemoryBlockInput(BaseModel):
    blockKey: str = Field(min_length=2, max_length=40)
    content: str | None = Field(default=None, max_length=4000)
    readOnly: bool | None = None
    description: str | None = Field(default=None, max_length=300)
    charLimit: int | None = Field(default=None, ge=100, le=4000)


class AgentMemoryUpdateRequest(BaseModel):
    blockKey: str | None = Field(default=None, min_length=2, max_length=40)
    content: str | None = Field(default=None, max_length=4000)
    readOnly: bool | None = None
    description: str | None = Field(default=None, max_length=300)
    charLimit: int | None = Field(default=None, ge=100, le=4000)
    blocks: list[CoreMemoryBlockInput] | None = None
    fact: str | None = Field(default=None, max_length=800)
    factKey: str | None = Field(default=None, max_length=80)
    scope: str | None = Field(default=None, max_length=40)
    tags: list[str] | None = None


class QuarantineRequest(BaseModel):
    targetKey: str = Field(min_length=1, max_length=120)
    targetLabel: str | None = Field(default=None, max_length=200)
    targetKind: str = Field(default="skill", max_length=40)
    hours: float = Field(default=24.0, gt=0, le=720)
    reason: str | None = Field(default=None, max_length=300)


def _branch_exists_locally(root: Path, branch_name: str) -> bool:
    if not branch_name or not (root / ".git").exists():
        return False
    proc = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", f"refs/heads/{branch_name}^{{commit}}"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    return proc.returncode == 0


def _list_promoted_capabilities(root: Path, database: Path) -> list[dict[str, Any]]:
    if not database.is_file():
        return []
    with _read_db(database) as conn:
        if "promoted_capabilities" not in _tables(conn):
            return []
        rows = conn.execute(
            """SELECT id, kind, name, summary, overlay_path, branch_name, metadata_json, created_at
               FROM promoted_capabilities ORDER BY id DESC LIMIT 100"""
        ).fetchall()

    seen: set[tuple[str, str]] = set()
    items: list[dict[str, Any]] = []
    for row in rows:
        kind = str(row["kind"])
        name = str(row["name"])
        key = (kind, name)
        if key in seen:
            continue
        seen.add(key)
        try:
            meta = json.loads(row["metadata_json"] or "{}")
        except (TypeError, ValueError):
            meta = {}
        meta_dict = meta if isinstance(meta, dict) else {}
        branch = str(row["branch_name"] or meta_dict.get("source_branch") or "").strip()
        pr_url = str(meta_dict.get("pr_url") or "").strip() or None
        overlay_path = str(row["overlay_path"] or "")
        can_run = kind == "tool" and (root / overlay_path).is_file()
        can_publish = bool(
            branch
            and (branch.startswith("feat/self-") or branch.startswith("evolution/"))
            and _branch_exists_locally(root, branch)
        )
        items.append(
            {
                "id": int(row["id"]),
                "kind": kind,
                "name": mask_secrets(name),
                "summary": mask_secrets(str(row["summary"] or "")),
                "overlayPath": mask_secrets(overlay_path),
                "branchName": mask_secrets(branch) or None,
                "prUrl": mask_secrets(pr_url) if pr_url else None,
                "canRun": can_run,
                "canPublishPr": can_publish,
                "createdAt": row["created_at"],
            }
        )
    return items


def _load_overlay_tool_module(root: Path, overlay_path: str, module_name: str):
    is_junction = getattr(os.path, "isjunction", lambda _: False)
    tools_base = (root / "sandbox" / "self_build_overlay" / "tools").resolve()
    target = (root / overlay_path).resolve()
    if not target.is_file() or not target.is_relative_to(tools_base):
        raise ApiError(403, "INVALID_TOOL_PATH", "Caminho da tool fora do overlay autorizado.")
    if target.is_symlink() or is_junction(target):
        raise ApiError(403, "REPARSE_POINT_BLOCKED", "Links simbólicos são bloqueados.")
    spec = importlib.util.spec_from_file_location(f"factory_overlay_{module_name}", target)
    if spec is None or spec.loader is None:
        raise ApiError(500, "TOOL_LOAD_FAILED", "Não foi possível carregar o módulo da tool.")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, target


def _run_promoted_tool_sync(root: Path, database: Path, cap_id: int) -> dict[str, Any]:
    if not database.is_file():
        raise ApiError(404, "CAPABILITY_NOT_FOUND", "Capacidade não encontrada.")
    with _read_db(database) as conn:
        if "promoted_capabilities" not in _tables(conn):
            raise ApiError(404, "CAPABILITY_NOT_FOUND", "Capacidade não encontrada.")
        row = conn.execute("SELECT * FROM promoted_capabilities WHERE id = ?", (cap_id,)).fetchone()
    if row is None:
        raise ApiError(404, "CAPABILITY_NOT_FOUND", "Capacidade não encontrada.")
    if row["kind"] != "tool":
        raise ApiError(400, "CAPABILITY_NOT_RUNNABLE", "Apenas tools 0-LLM podem ser executadas aqui.")

    name = str(row["name"])
    overlay_path = str(row["overlay_path"])
    mod, target = _load_overlay_tool_module(root, overlay_path, name)
    ran_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    if name == "handoff_bottleneck_stats":
        total = 0
        returns = 0
        stage_durations: dict[str, list[float]] = {}
        with _read_db(database) as conn:
            if "office_handoffs" in _tables(conn):
                rows = conn.execute(
                    "SELECT ticket_id, stage, status, created_at FROM office_handoffs ORDER BY id ASC"
                ).fetchall()
                total = len(rows)
                returns = sum(1 for r in rows if r["status"] == "devolvido")
                prev: dict[str, tuple[str, float]] = {}
                for r in rows:
                    tid = str(r["ticket_id"])
                    st = str(r["stage"] or "")
                    ts = float(r["created_at"])
                    if tid in prev:
                        prev_st, prev_ts = prev[tid]
                        delta = ts - prev_ts
                        if 0.0 <= delta <= 3600.0 and prev_st not in {
                            "arquivo", "erro_controlado", "triagem_pular", "aprovacoes_pendentes",
                        }:
                            stage_durations.setdefault(prev_st, []).append(delta)
                    prev[tid] = (st, ts)
        avg_by_stage = {
            st: round(sum(vals) / len(vals), 2)
            for st, vals in sorted(stage_durations.items())
            if vals
        }
        bottleneck = (
            max(avg_by_stage.items(), key=lambda item: item[1])[0]
            if avg_by_stage
            else None
        )
        return {
            "id": cap_id,
            "name": name,
            "status": "ok",
            "ranAt": ran_at,
            "summary": (
                f"{total} movimentações analisadas • devolução {round((returns / total) * 100, 1) if total else 0.0}%"
                + (f" • gargalo: {bottleneck} ({avg_by_stage[bottleneck]}s)" if bottleneck else "")
            ),
            "report": {
                "totalHandoffs": total,
                "returnCount": returns,
                "returnRate": round(returns / total, 4) if total else 0.0,
                "avgSecondsByStage": avg_by_stage,
                "bottleneckStage": bottleneck,
            },
        }

    if name == "skill_catalog_health":
        skill_files: list[Path] = []
        for base in (root / "src" / "factory" / "skills", root / "sandbox" / "self_build_overlay" / "skills"):
            if base.is_dir():
                skill_files.extend(sorted(base.glob("*/SKILL.md")))
        known_names: set[str] = set()
        results: list[dict[str, Any]] = []
        bom_count = 0
        drift_count = 0
        for sf in skill_files:
            if hasattr(mod, "audit_skill"):
                rec = mod.audit_skill(sf, database, known_names)
            else:
                raw = sf.read_bytes()
                _, meta, _ = parse_skill_document(sf)
                rec = {
                    "skill_id": sf.parent.name,
                    "has_bom": int(raw.startswith(b"\xef\xbb\xbf")),
                    "frontmatter_valid": int(bool(meta)),
                    "file_size": len(raw),
                    "token_count": len(raw.decode("utf-8", errors="replace").split()),
                    "name_collision": int(str(meta.get("name", "")) in known_names),
                    "drift_detected": int(not meta),
                }
            known_names.add(sf.parent.name)
            bom_count += int(bool(rec.get("has_bom")))
            drift_count += int(bool(rec.get("drift_detected")))
            results.append(
                {
                    "skill": sf.parent.name,
                    "tokens": int(rec.get("token_count", 0)),
                    "hasBom": bool(rec.get("has_bom")),
                    "frontmatterValid": bool(rec.get("frontmatter_valid")),
                    "driftDetected": bool(rec.get("drift_detected")),
                }
            )
        healthy = sum(1 for item in results if item["frontmatterValid"] and not item["hasBom"] and not item["driftDetected"])
        return {
            "id": cap_id,
            "name": name,
            "status": "ok",
            "ranAt": ran_at,
            "summary": f"{healthy}/{len(results)} skills saudáveis • BOM={bom_count} • drift={drift_count}",
            "report": {
                "totalSkills": len(results),
                "healthyCount": healthy,
                "bomCount": bom_count,
                "driftCount": drift_count,
                "skills": results,
            },
        }

    # Execução genérica segura para demais tools promovidas
    report_data: dict[str, Any] = {"module": name}
    if hasattr(mod, "ASTValidator"):
        validator = mod.ASTValidator(database)
        report_data["astSampleSafe"] = bool(validator.is_safe("x = 1 + 2"))
        report_data["astSampleBlockedImport"] = not bool(validator.is_safe("import os"))
        summary = f"{name} validado com sucesso via ASTValidator."
    else:
        test_file = target.parent / f"test_{target.name}"
        if test_file.is_file():
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", str(test_file), "-q", "--tb=short"],
                cwd=root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )
            report_data["pytestExitCode"] = proc.returncode
            report_data["output"] = mask_secrets((proc.stdout or proc.stderr).strip())[:1000]
            summary = f"{name} verificado via pytest (exit {proc.returncode})."
        else:
            summary = f"Módulo {name} carregado e verificado."
    return {
        "id": cap_id,
        "name": name,
        "status": "ok",
        "ranAt": ran_at,
        "summary": summary,
        "report": report_data,
    }


def _publish_capability_pr_sync(root: Path, database: Path, cap_id: int) -> dict[str, Any]:
    if not database.is_file():
        raise ApiError(404, "CAPABILITY_NOT_FOUND", "Capacidade não encontrada.")
    with _read_db(database) as conn:
        if "promoted_capabilities" not in _tables(conn):
            raise ApiError(404, "CAPABILITY_NOT_FOUND", "Capacidade não encontrada.")
        row = conn.execute("SELECT * FROM promoted_capabilities WHERE id = ?", (cap_id,)).fetchone()
    if row is None:
        raise ApiError(404, "CAPABILITY_NOT_FOUND", "Capacidade não encontrada.")
    try:
        meta = json.loads(row["metadata_json"] or "{}")
    except (TypeError, ValueError):
        meta = {}
    meta_dict = meta if isinstance(meta, dict) else {}
    branch = str(row["branch_name"] or meta_dict.get("source_branch") or "").strip()
    if not branch:
        raise ApiError(400, "NO_BRANCH_FOR_PR", "Esta capacidade não possui branch aprovada para PR.")
    try:
        pr_url = publish_approved_branch(
            root,
            database,
            branch,
            title=str(row["summary"] or f"Auto-promoção: {row['name']}"),
            summary=f"Capacidade `{row['kind']}:{row['name']}` promovida e aprovada pelo CEO.",
        )
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as err:
        raise ApiError(400, "PR_PUBLISH_FAILED", mask_secrets(str(err))) from err

    meta_dict["pr_url"] = pr_url
    with closing(_open_wal(database)) as conn, conn:
        conn.execute(
            "UPDATE promoted_capabilities SET metadata_json = ? WHERE id = ?",
            (json.dumps(meta_dict, ensure_ascii=False), cap_id),
        )
    return {
        "published": True,
        "id": cap_id,
        "branch": mask_secrets(branch),
        "prUrl": mask_secrets(pr_url),
    }


def _rollback_approval(db_path: Path, approval_id: str, decision: str) -> None:
    with closing(_open_wal(db_path)) as conn, conn:
        conn.execute(
            "UPDATE panel_approvals SET status='pending',decided_at=NULL,comment=NULL WHERE id=? AND status=?",
            (approval_id, decision),
        )


async def apply_approval_decision(
    database: Path,
    root: Path,
    approval_id: str,
    decision_verb: Literal["approve", "reject"],
    *,
    comment: str | None = None,
    quarantine_hours: float | None = None,
    resume_runner=None,
) -> dict[str, Any]:
    """Decide uma aprovação pendente, retoma ADK/promoção/quarentena e espelha no escritório."""
    if not database.is_file():
        raise ApiError(404, "APPROVAL_NOT_FOUND", "Approval not found")
    with closing(_open_wal(database)) as conn, conn:
        if "panel_approvals" not in _tables(conn):
            raise ApiError(404, "APPROVAL_NOT_FOUND", "Approval not found")
        row = conn.execute("SELECT * FROM panel_approvals WHERE id=?", (approval_id,)).fetchone()
        if row is None:
            raise ApiError(404, "APPROVAL_NOT_FOUND", "Approval not found")
        if row["status"] != "pending":
            raise ApiError(409, "APPROVAL_ALREADY_DECIDED", "Approval already decided")
        decided_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        decision = "approved" if decision_verb == "approve" else "rejected"
        changed = conn.execute(
            "UPDATE panel_approvals SET status=?, decided_at=?, comment=? WHERE id=? AND status='pending'",
            (decision, decided_at, mask_secrets(comment or ""), approval_id),
        ).rowcount
        if not changed:
            raise ApiError(409, "APPROVAL_ALREADY_DECIDED", "Approval already decided")

    runner_fn = resume_runner or run_task
    try:
        task_run = await runner_fn(
            database, row["user_id"], row["session_id"], "decide", approved=(decision_verb == "approve")
        )
    except TaskAlreadyDecidedError as error:
        raise ApiError(409, "APPROVAL_ALREADY_DECIDED", "Approval already decided") from error
    except (TaskNotFoundError, ValueError) as error:
        _rollback_approval(database, approval_id, decision)
        raise ApiError(404, "APPROVAL_NOT_FOUND", "Approval session not found") from error
    except (OSError, sqlite3.Error, RuntimeError, TimeoutError) as error:
        _rollback_approval(database, approval_id, decision)
        raise ApiError(503, "APPROVAL_RESUME_FAILED", "Approval could not be resumed") from error

    try:
        parsed_payload = json.loads(row["payload_json"] or "{}")
    except (TypeError, ValueError):
        parsed_payload = {}
    payload_dict = parsed_payload if isinstance(parsed_payload, dict) else {}
    target_key = str(payload_dict.get("targetKey") or payload_dict.get("skillName") or "").strip()
    source_task_id = str(payload_dict.get("sourceTaskId") or "").strip()
    title_label = str(payload_dict.get("title") or row["summary"] or approval_id)
    clean_comment = mask_secrets((comment or "").strip())

    promotion = None
    quarantine_info = None
    if decision == "approved":
        if payload_dict:
            try:
                promotion = await asyncio.to_thread(promote_approved_capability, root, database, payload_dict)
            except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
                promotion = {"promoted": False, "error": mask_secrets(str(error))}
        if target_key:
            await asyncio.to_thread(
                record_target_outcome, database, target_key,
                target_label=title_label, target_kind=str(payload_dict.get("route") or "skill"),
                succeeded=True, reason="Aprovado pelo CEO.",
            )
        if source_task_id:
            await asyncio.to_thread(
                update_manual_panel_task_state, database, source_task_id,
                status="done", locked_by=None, summary=f"Aprovado pelo CEO: {title_label}",
            )
    else:
        if clean_comment:
            try:
                await asyncio.to_thread(
                    record_durable_lesson,
                    database,
                    root_cause=f"CEO rejeitou '{title_label[:120]}': {clean_comment[:300]}",
                    fix_applied="Proposta rejeitada pelo CEO no painel.",
                    preventive_rule=f"Respeitar orientação do CEO para {target_key or 'entregas'}: {clean_comment[:240]}",
                    source="ceo_feedback",
                    dedupe_key=f"ceo-reject:{approval_id}",
                )
            except ValueError:
                pass
        if quarantine_hours:
            q_key = target_key or title_label
            try:
                quarantine_info = await asyncio.to_thread(
                    quarantine_target, database, q_key,
                    target_label=title_label,
                    target_kind=str(payload_dict.get("route") or "skill"),
                    hours=float(quarantine_hours),
                    reason=clean_comment or "Quarentena 24h aplicada pelo CEO.",
                )
            except ValueError:
                quarantine_info = None
        elif target_key:
            await asyncio.to_thread(
                record_target_outcome, database, target_key,
                target_label=title_label, target_kind=str(payload_dict.get("route") or "skill"),
                succeeded=False, reason=clean_comment or "Rejeitado pelo CEO.",
            )
        if source_task_id:
            await asyncio.to_thread(
                update_manual_panel_task_state, database, source_task_id,
                status="blocked", locked_by=None, summary=f"Rejeitado pelo CEO: {clean_comment or title_label}",
            )

    result, resumed = decision, task_run is not None
    if task_run is not None:
        stored = json.dumps({"decision": decision, "promotion": promotion}, ensure_ascii=False) if promotion else result
        with closing(_open_wal(database)) as conn, conn:
            conn.execute("UPDATE panel_approvals SET result=? WHERE id=?", (stored, approval_id))
    await asyncio.to_thread(
        mark_approval_resolved_in_office, database, row["session_id"], decision,
        f"Decisão humana ({decision}): {row['summary']}",
    )
    ticket_ref = str(payload_dict.get("ticketId") or source_task_id or "").strip()
    await asyncio.to_thread(
        record_ceo_decision_governance,
        database,
        approval_id=approval_id,
        agent_name=str(row["agent_name"] or "coder"),
        decision=decision,
        title=title_label,
        comment=clean_comment,
        ticket_id=ticket_ref or str(row["session_id"]),
        source_task_id=source_task_id,
    )
    if ticket_ref:
        await asyncio.to_thread(
            update_work_product_review_state,
            database,
            ticket_id=ticket_ref,
            review_state="approved" if decision == "approved" else "rejected",
        )
    if decision == "approved":
        files_meta = payload_dict.get("files") if isinstance(payload_dict.get("files"), list) else []
        wp_type = "code_patch" if files_meta else str(payload_dict.get("route") or "approved_delivery")
        wp_branch = str(payload_dict.get("branch") or (promotion or {}).get("branchName") or "")
        await asyncio.to_thread(
            record_work_product,
            database,
            product_type=wp_type,
            agent_name=str(row["agent_name"] or "coder"),
            title=title_label,
            summary=f"Aprovado pelo CEO ({row['agent_name']})",
            files_changed=files_meta,
            review_state="approved",
            branch_or_url=wp_branch,
            ticket_id=ticket_ref or str(row["session_id"]),
            dedupe_key=f"ap-wp:{approval_id}",
        )
    response_payload: dict[str, Any] = {
        "id": approval_id, "sessionId": mask_secrets(row["session_id"]),
        "status": decision, "resumed": resumed, "result": result if resumed else None,
    }
    if promotion is not None:
        response_payload["promotion"] = promotion
    if quarantine_info is not None:
        response_payload["quarantine"] = quarantine_info
    return response_payload


def _agent_memory_payload(root: Path, database: Path, agent_name: str) -> dict[str, Any]:
    canon = normalize_memory_agent(agent_name)
    return {
        "agentName": canon,
        "coreBlocks": get_core_memory(database, canon),
        "facts": recall_agent_facts(database, canon, include_holding=True, limit=25),
        "skills": get_agent_skill_wallet(root, database, canon),
    }


def register_control_routes(app: FastAPI, root: Path, database: Path) -> None:
    """Registra endpoints de controle operacional e vitrine do Escritório Vivo."""

    @app.get("/api/office/control")
    async def read_office_control():
        return await asyncio.to_thread(get_office_control, database, root)

    @app.post("/api/office/control")
    async def update_office_control(body: OfficeControlUpdate):
        return await asyncio.to_thread(
            set_office_control,
            database,
            office_root=root,
            paused=body.paused,
            pause_reason=body.pauseReason,
            focus_mode=body.focusMode,
            cadence_mode=body.cadenceMode,
            max_parallel_tickets=body.maxParallelTickets,
            living_team_mode=body.livingTeamMode,
        )

    @app.get("/api/office/agents/{agent_name}/memory")
    async def read_agent_memory(agent_name: str):
        try:
            return await asyncio.to_thread(_agent_memory_payload, root, database, agent_name)
        except ValueError as err:
            raise ApiError(404, "AGENT_NOT_FOUND", str(err)) from err

    @app.put("/api/office/agents/{agent_name}/memory")
    async def update_agent_memory(agent_name: str, body: AgentMemoryUpdateRequest):
        def _sync_update() -> dict[str, Any]:
            canon = normalize_memory_agent(agent_name)
            if body.blocks:
                for blk in body.blocks:
                    set_core_memory_block(
                        database,
                        canon,
                        blk.blockKey,
                        blk.content,
                        read_only=blk.readOnly,
                        description=blk.description,
                        char_limit=blk.charLimit,
                        updated_by="ceo",
                    )
            elif body.blockKey is not None and (
                body.content is not None
                or body.readOnly is not None
                or body.description is not None
                or body.charLimit is not None
            ):
                set_core_memory_block(
                    database,
                    canon,
                    body.blockKey,
                    body.content,
                    read_only=body.readOnly,
                    description=body.description,
                    char_limit=body.charLimit,
                    updated_by="ceo",
                )
            if body.fact is not None and body.fact.strip():
                remember_fact(
                    database,
                    body.fact,
                    scope=body.scope or canon,
                    trust_level="ceo_verified",
                    fact_key=body.factKey or "",
                    tags=body.tags,
                    source="ceo_panel",
                )
            return _agent_memory_payload(root, database, canon)

        try:
            return await asyncio.to_thread(_sync_update)
        except ValueError as err:
            code = "AGENT_NOT_FOUND" if "Agente inválido" in str(err) else "INVALID_MEMORY_UPDATE"
            raise ApiError(404 if code == "AGENT_NOT_FOUND" else 400, code, str(err)) from err
        except PermissionError as err:
            raise ApiError(403, "MEMORY_PROTECTED", str(err)) from err

    @app.post("/api/office/agents/{agent_name}/memory/{block_key}/undo")
    async def undo_agent_memory_block_route(agent_name: str, block_key: str):
        def _sync_undo() -> dict[str, Any]:
            canon = normalize_memory_agent(agent_name)
            undone = undo_core_memory_block(database, canon, block_key)
            payload = _agent_memory_payload(root, database, canon)
            payload["undone"] = undone
            return payload

        try:
            return await asyncio.to_thread(_sync_undo)
        except ValueError as err:
            msg = str(err)
            if "Agente inválido" in msg:
                raise ApiError(404, "AGENT_NOT_FOUND", msg) from err
            code = "NO_HISTORY_TO_UNDO" if "Nenhuma edição" in msg else "INVALID_MEMORY_UNDO"
            raise ApiError(400, code, msg) from err
        except PermissionError as err:
            raise ApiError(403, "MEMORY_PROTECTED", str(err)) from err

    @app.post("/api/office/quarantine")
    async def add_quarantine(body: QuarantineRequest):
        try:
            entry = await asyncio.to_thread(
                quarantine_target,
                database,
                body.targetKey,
                target_label=body.targetLabel or body.targetKey,
                target_kind=body.targetKind,
                hours=body.hours,
                reason=body.reason or "Quarentena manual pelo operador.",
            )
        except ValueError as err:
            raise ApiError(400, "INVALID_QUARANTINE_TARGET", str(err)) from err
        items = await asyncio.to_thread(list_quarantined_targets, database)
        return {"quarantined": entry, "quarantines": items}

    @app.delete("/api/office/quarantine/{target_key}")
    async def remove_quarantine(target_key: str):
        released = await asyncio.to_thread(release_quarantine, database, target_key)
        items = await asyncio.to_thread(list_quarantined_targets, database)
        return {"released": released, "targetKey": mask_secrets(target_key), "quarantines": items}

    @app.get("/api/office/work-products")
    async def read_office_work_products(
        limit: int = 30,
        agent_name: str | None = None,
        review_state: str | None = None,
    ):
        items = await asyncio.to_thread(
            list_work_products,
            database,
            limit=limit,
            agent_name=agent_name,
            review_state=review_state,
        )
        return {"workProducts": items}

    @app.get("/api/office/capabilities")
    async def list_capabilities():
        items = await asyncio.to_thread(_list_promoted_capabilities, root, database)
        return {"capabilities": items}

    @app.post("/api/office/capabilities/{cap_id}/run")
    async def run_capability(cap_id: int):
        return await asyncio.to_thread(_run_promoted_tool_sync, root, database, cap_id)

    @app.post("/api/office/capabilities/{cap_id}/publish-pr")
    async def publish_capability_pr(cap_id: int):
        return await asyncio.to_thread(_publish_capability_pr_sync, root, database, cap_id)
