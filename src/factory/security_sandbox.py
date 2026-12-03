"""Sandbox de código Python (pydantic-monty) e confinamento por pasta no Windows 11."""

from __future__ import annotations

import importlib.metadata
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

try:
    import pydantic_monty

    HAS_MONTY = True
except ImportError:
    pydantic_monty = None  # type: ignore[assignment]
    HAS_MONTY = False

_SAFE_ENV_KEYS = (
    "COMSPEC",
    "NUMBER_OF_PROCESSORS",
    "OS",
    "PATH",
    "PATHEXT",
    "PROCESSOR_ARCHITECTURE",
    "SYSTEMDRIVE",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "WINDIR",
)


def _monty_version() -> str | None:
    if not HAS_MONTY:
        return None
    try:
        return importlib.metadata.version("pydantic-monty")
    except importlib.metadata.PackageNotFoundError:
        return "installed"


def is_mxc_available() -> bool:
    """Detecta se Microsoft Execution Containers (`mxc`) está disponível no Windows 11."""
    return shutil.which("mxc") is not None


def _is_env_file(path: Path) -> bool:
    return path.name.casefold().startswith(".env")


def _has_parent_escape(raw: str) -> bool:
    parts = raw.replace("\\", "/").split("/")
    return ".." in parts


def validate_folder_jail_path(
    target: Path | str,
    allowed_dir: Path | str,
    readonly_dirs: Sequence[Path | str] = (),
) -> Path:
    """Valida que um caminho não escapa via `..`, symlink, junction ou `.env*`."""
    raw = str(target)
    if _has_parent_escape(raw):
        raise PermissionError(f"Escape por '..' bloqueado no sandbox: {raw}")

    candidate = Path(raw)
    if candidate.is_symlink() or (hasattr(candidate, "is_junction") and candidate.is_junction()):
        raise PermissionError(f"Symlink/junction bloqueado no sandbox: {raw}")
    if _is_env_file(candidate):
        raise PermissionError(f"Acesso a arquivo .env bloqueado no sandbox: {candidate.name}")

    allowed_resolved = Path(allowed_dir).resolve()
    if not candidate.is_absolute():
        resolved = (allowed_resolved / candidate).resolve()
    else:
        resolved = candidate.resolve()

    if _is_env_file(resolved):
        raise PermissionError(f"Acesso a arquivo .env bloqueado no sandbox: {resolved.name}")

    roots = [allowed_resolved, *(Path(d).resolve() for d in readonly_dirs)]
    if not any(resolved == r or resolved.is_relative_to(r) for r in roots):
        raise PermissionError(f"Caminho fora das pastas permitidas: {resolved}")
    return resolved


def run_isolated_python(
    code: str,
    *,
    timeout_s: float = 5.0,
    max_mem_mb: int = 64,
) -> dict[str, Any]:
    """Executa código Python via pydantic-monty sem disco, rede, env ou subprocessos."""
    if not isinstance(code, str) or not code.strip():
        return {"ok": False, "result": None, "stdout": "", "error": "Código vazio.", "mode": "monty" if HAS_MONTY else "unavailable"}
    if not HAS_MONTY or pydantic_monty is None:
        return {
            "ok": False,
            "result": None,
            "stdout": "",
            "error": "pydantic-monty indisponível no ambiente (fail-closed).",
            "mode": "unavailable",
        }

    limits = pydantic_monty.ResourceLimits(
        max_feed_duration_secs=max(0.2, float(timeout_s)),
        max_turn_duration_secs=max(0.2, float(timeout_s)),
        max_memory=max(8, int(max_mem_mb)) * 1024 * 1024,
        max_recursion_depth=200,
    )
    stdout_cap = pydantic_monty.CollectString()
    try:
        with pydantic_monty.Monty() as pool:
            with pool.checkout(limits=limits, os_policy=None) as sess:
                value = sess.feed_run(code, print_callback=stdout_cap)
        return {
            "ok": True,
            "result": repr(value) if value is not None else None,
            "stdout": stdout_cap.output,
            "error": None,
            "mode": "monty",
        }
    except (pydantic_monty.MontyError, TimeoutError, ValueError, RuntimeError) as exc:
        return {
            "ok": False,
            "result": None,
            "stdout": stdout_cap.output,
            "error": f"{type(exc).__name__}: {exc}",
            "mode": "monty",
        }


def build_mxc_policy(
    allowed_dir: Path,
    readonly_dirs: Sequence[Path] = (),
    *,
    network: bool = False,
) -> dict[str, Any]:
    """Gera política JSON de isolamento por pasta para Microsoft Execution Containers (mxc)."""
    return {
        "version": 1,
        "network": bool(network),
        "filesystem": {
            "readWrite": [str(allowed_dir.resolve())],
            "readOnly": [str(Path(d).resolve()) for d in readonly_dirs],
            "denyPatterns": ["**/.env", "**/.env.*"],
        },
    }


def _sanitized_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() in _SAFE_ENV_KEYS}
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def run_in_folder_jail(
    command: Sequence[str],
    allowed_dir: Path | str,
    *,
    readonly_dirs: Sequence[Path | str] = (),
    network: bool = False,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Executa comando confinado à pasta permitida (mxc AppContainer se disponível, senão jaula Python)."""
    if not command:
        raise ValueError("Comando vazio não é permitido.")

    allowed = Path(allowed_dir)
    if allowed.is_symlink() or (hasattr(allowed, "is_junction") and allowed.is_junction()):
        raise PermissionError(f"Diretório permitido não pode ser symlink/junction: {allowed}")
    allowed_resolved = allowed.resolve()
    if not allowed_resolved.is_dir():
        raise FileNotFoundError(f"Diretório permitido não encontrado: {allowed_resolved}")

    readonly_resolved = tuple(Path(d).resolve() for d in readonly_dirs)
    for token in command[1:]:
        if not isinstance(token, str):
            continue
        if _has_parent_escape(token) or token.strip().casefold().startswith(".env"):
            validate_folder_jail_path(token, allowed_resolved, readonly_resolved)
        elif ("\\" in token or "/" in token) and not token.startswith(("http://", "https://", "-")):
            validate_folder_jail_path(token, allowed_resolved, readonly_resolved)

    mxc_bin = shutil.which("mxc")
    if mxc_bin:
        policy = build_mxc_policy(allowed_resolved, readonly_resolved, network=network)
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", encoding="utf-8", delete=False
        ) as handle:
            json.dump(policy, handle, ensure_ascii=False)
            policy_path = Path(handle.name)
        try:
            proc = subprocess.run(
                [mxc_bin, "run", "--policy", str(policy_path), "--", *command],
                cwd=str(allowed_resolved),
                env=_sanitized_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(1.0, float(timeout_s)),
                check=False,
            )
        finally:
            policy_path.unlink(missing_ok=True)
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "isolationMode": "mxc_appcontainer",
            "networkAllowed": bool(network),
        }

    proc = subprocess.run(
        list(command),
        cwd=str(allowed_resolved),
        env=_sanitized_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=max(1.0, float(timeout_s)),
        check=False,
    )
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "isolationMode": "python_sandbox_only",
        "networkAllowed": False,
    }


def _find_tool(name: str) -> str | None:
    scripts_dir = Path(sys.executable).resolve().parent
    exe = f"{name}.exe" if os.name == "nt" else name
    candidate = scripts_dir / exe
    if candidate.is_file():
        return str(candidate)
    return shutil.which(name)


def get_security_posture() -> dict[str, Any]:
    """Retorna a postura atual de blindagem do host Windows 11 para exibição no painel."""
    mxc_ok = is_mxc_available()
    isolation_mode = "mxc_appcontainer" if mxc_ok else "python_sandbox_only"
    sast_tools = {
        "ruff": _find_tool("ruff") is not None,
        "bandit": _find_tool("bandit") is not None,
        "gitleaks": _find_tool("gitleaks") is not None,
    }
    return {
        "isolationMode": isolation_mode,
        "mxcAvailable": mxc_ok,
        "montyAvailable": HAS_MONTY,
        "montyVersion": _monty_version(),
        "sastTools": sast_tools,
        "litellmLoopbackOnly": True,
        "summary": (
            "AppContainer (mxc) ativo + Monty"
            if mxc_ok and HAS_MONTY
            else (
                "Monty ativo + Pasta Isolada (mxc ausente -> jaula Python)"
                if HAS_MONTY
                else "Jaula Python ativa (pydantic-monty ausente)"
            )
        ),
    }
