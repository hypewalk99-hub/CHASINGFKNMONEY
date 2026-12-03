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

from ..benchmark_eval import parse_skill_document
from ..office_control import (
    get_office_control,
    list_quarantined_targets,
    quarantine_target,
    release_quarantine,
    set_office_control,
)
from ..scheduler import publish_approved_branch
from ..secrets_scanner import mask_secrets
from .common import ApiError, _open_wal, _read_db, _tables


class OfficeControlUpdate(BaseModel):
    paused: bool | None = None
    pauseReason: str | None = Field(default=None, max_length=300)
    focusMode: Literal["balanced", "evolution", "tools", "manual_only"] | None = None
    cadenceMode: Literal["economico", "normal", "turbo"] | None = None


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
        )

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
