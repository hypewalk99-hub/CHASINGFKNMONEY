"""Coleta fatos de Git para gates locais sem executar comandos via shell."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path


class GitEvidenceError(RuntimeError):
    """Não foi possível coletar evidência Git do repositório informado."""


@dataclass(frozen=True, slots=True)
class GitEvidence:
    branch: str
    head_commit: str
    status_short: str
    changed_files: tuple[str, ...]
    diff_stat: str


def _git(repo: Path, *args: str, timeout: float) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=repo,
            capture_output=True,
            check=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise GitEvidenceError(f"Falha ao executar git {args[0]}.") from error
    return result.stdout.rstrip("\r\n")


def collect_git_evidence(
    repo_path: Path, *, timeout: float = 10.0, base: str | None = None, head: str | None = None,
) -> GitEvidence:
    """Retorna branch, HEAD, status e arquivos modificados no worktree ou entre refs."""
    repo = Path(repo_path).resolve()
    if not repo.is_dir():
        raise GitEvidenceError("O caminho do repositório não é uma pasta.")
    if timeout <= 0:
        raise ValueError("timeout deve ser positivo.")
    branch = _git(repo, "branch", "--show-current", timeout=timeout)
    head_commit = _git(repo, "rev-parse", "HEAD", timeout=timeout)
    status = _git(repo, "status", "--short", timeout=timeout)
    if (base is None) != (head is None):
        raise ValueError("base e head precisam ser informados juntos.")
    if base is None:
        names = _git(repo, "diff", "--name-only", "-z", timeout=timeout)
        stats = _git(repo, "diff", "--stat", timeout=timeout)
        changed_files = tuple(name for name in names.split("\0") if name)
    else:
        names = _git(repo, "diff", "--name-only", "--diff-filter=ACMR", "-z",
                     base, head, timeout=timeout)
        stats = _git(repo, "diff", "--stat", base, head, timeout=timeout)
        changed_files = tuple(name for name in names.split("\0") if name)
    return GitEvidence(
        branch=branch,
        head_commit=head_commit,
        status_short=status,
        changed_files=changed_files,
        diff_stat=stats,
    )
