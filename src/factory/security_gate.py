"""Portão automático de segurança (SAST + segredos) antes de aprovações e PRs."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .secrets_scanner import scan_text
from .security_trust import run_posture_scan

__all__ = ["run_posture_scan", "run_security_gate"]


def _tool_bin(name: str) -> str | None:
    scripts_dir = Path(sys.executable).resolve().parent
    exe = f"{name}.exe" if os.name == "nt" else name
    candidate = scripts_dir / exe
    if candidate.is_file():
        return str(candidate)
    return shutil.which(name)


def _run_ruff(py_files: list[Path]) -> tuple[list[str], list[str]]:
    ruff_bin = _tool_bin("ruff")
    if not ruff_bin or not py_files:
        return [], []
    proc = subprocess.run(
        [ruff_bin, "check", "--output-format", "json", *(str(p) for p in py_files)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        check=False,
    )
    blocking: list[str] = []
    warnings: list[str] = []
    if not proc.stdout.strip():
        return blocking, warnings
    try:
        items = json.loads(proc.stdout)
    except ValueError:
        return blocking, warnings
    if not isinstance(items, list):
        return blocking, warnings
    for item in items:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "")
        msg = str(item.get("message") or "")
        fname = Path(str(item.get("filename") or "")).name
        loc = item.get("location") if isinstance(item.get("location"), dict) else {}
        line = loc.get("row", 1)
        text = f"ruff {code} ({fname}:{line}): {msg}"
        if code.startswith(("E9", "S")) or code == "F821":
            blocking.append(text)
        else:
            warnings.append(text)
    return blocking, warnings


def _run_bandit(py_files: list[Path]) -> tuple[list[str], list[str]]:
    bandit_bin = _tool_bin("bandit")
    if not bandit_bin or not py_files:
        return [], []
    proc = subprocess.run(
        [bandit_bin, "-q", "-f", "json", *(str(p) for p in py_files)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    blocking: list[str] = []
    warnings: list[str] = []
    if not proc.stdout.strip():
        return blocking, warnings
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return blocking, warnings
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list):
        return blocking, warnings
    for issue in results:
        if not isinstance(issue, dict):
            continue
        sev = str(issue.get("issue_severity") or "LOW").upper()
        test_id = str(issue.get("test_id") or "")
        fname = Path(str(issue.get("filename") or "")).name
        line = issue.get("line_number", 1)
        msg = str(issue.get("issue_text") or "")
        text = f"bandit {test_id} [{sev}] ({fname}:{line}): {msg}"
        if sev in {"HIGH", "CRITICAL"}:
            blocking.append(text)
        else:
            warnings.append(text)
    return blocking, warnings


def _run_gitleaks(target_dir: Path) -> list[str]:
    gl_bin = _tool_bin("gitleaks")
    if not gl_bin or not target_dir.is_dir():
        return []
    proc = subprocess.run(
        [gl_bin, "detect", "--no-git", "--source", str(target_dir), "--report-format", "json", "--report-path", "-"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        check=False,
    )
    if proc.returncode == 0:
        return []
    if proc.stdout.strip():
        try:
            leaks = json.loads(proc.stdout)
            if isinstance(leaks, list) and leaks:
                return [f"gitleaks: {len(leaks)} possível(is) segredo(s) detectado(s)."]
        except ValueError:
            pass
    return ["gitleaks detectou possível vazamento de credencial."]


def run_security_gate(
    files: Sequence[Path | str],
    *,
    target_dir: Path | None = None,
) -> dict[str, Any]:
    """Executa checagem estática determinística (secrets_scanner, ruff, bandit, gitleaks) nos arquivos."""
    resolved_files = [Path(f).resolve() for f in files if Path(f).is_file()]
    py_files = [p for p in resolved_files if p.suffix.casefold() == ".py"]

    tools_used = ["secrets_scanner"]
    blocking: list[str] = []
    warnings: list[str] = []

    for fpath in resolved_files:
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        hits = scan_text(text)
        if hits:
            blocking.append(f"secrets_scanner ({fpath.name}): {len(hits)} segredo(s) detectado(s).")

    if _tool_bin("ruff") and py_files:
        tools_used.append("ruff")
        r_block, r_warn = _run_ruff(py_files)
        blocking.extend(r_block)
        warnings.extend(r_warn)

    if _tool_bin("bandit") and py_files:
        tools_used.append("bandit")
        b_block, b_warn = _run_bandit(py_files)
        blocking.extend(b_block)
        warnings.extend(b_warn)

    scan_dir = target_dir.resolve() if target_dir is not None else (resolved_files[0].parent if resolved_files else None)
    if scan_dir is not None and _tool_bin("gitleaks"):
        tools_used.append("gitleaks")
        blocking.extend(_run_gitleaks(scan_dir))

    if blocking:
        status = "blocked"
        summary = f"Portão bloqueado: {len(blocking)} achado(s) crítico(s)."
    elif warnings:
        status = "warnings"
        summary = f"Segurança verificada com {len(warnings)} aviso(s) não bloqueante(s)."
    else:
        status = "passed"
        summary = f"Segurança verificada ({', '.join(tools_used)}): 0 bloqueios."

    return {
        "status": status,
        "checkedFiles": [p.name for p in resolved_files],
        "toolsUsed": tools_used,
        "blockingFindings": blocking,
        "warnings": warnings,
        "summary": summary,
    }
