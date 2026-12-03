"""Launcher do proxy LiteLLM com resolução dinâmica de configuração."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from .llm import resolve_litellm_config_path

ALLOWED_LITELLM_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def validate_litellm_host(host: str) -> str:
    """Garante bind estritamente loopback (hardening pós-CVEs 2026 do LiteLLM)."""
    normalized = host.strip().lower()
    if normalized not in ALLOWED_LITELLM_HOSTS:
        raise ValueError(
            f"Host inválido para LiteLLM Proxy ({host!r}); apenas loopback local é permitido."
        )
    return normalized


def build_litellm_command(
    root: Path | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 4000,
    config: str | None = None,
    extra_args: Sequence[str] = (),
) -> list[str]:
    """Monta a linha de comando do proxy LiteLLM preservando venv local."""
    safe_host = validate_litellm_host(host)
    base = Path(root or Path.cwd()).resolve()
    cfg_path = Path(config) if config else resolve_litellm_config_path(base)
    if not cfg_path.is_absolute():
        cfg_path = base / cfg_path

    scripts_dir = Path(sys.executable).resolve().parent
    exe_name = "litellm.exe" if os.name == "nt" else "litellm"
    litellm_bin = scripts_dir / exe_name
    prefix = [str(litellm_bin)] if litellm_bin.is_file() else [sys.executable, "-m", "litellm.proxy.proxy_cli"]
    return [*prefix, "--config", str(cfg_path), "--host", safe_host, "--port", str(port), *extra_args]


def main(argv: Sequence[str] | None = None) -> int:
    """Ponto de entrada CLI do serviço WinSW do LiteLLM Proxy."""
    parser = argparse.ArgumentParser(description="Inicia o LiteLLM Proxy local.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=4000)
    parser.add_argument("--config", default=None)
    args, extra = parser.parse_known_args(list(argv) if argv is not None else None)
    os.environ.setdefault("PYTHONUTF8", "1")
    cmd = build_litellm_command(host=args.host, port=args.port, config=args.config, extra_args=extra)
    return subprocess.run(cmd, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
