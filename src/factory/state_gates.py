"""Gates locais para congelar revisão, registrar transições e validar DoD."""

from __future__ import annotations

import json
import threading
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping

from filelock import FileLock

from .tools.git_evidence import GitEvidence, collect_git_evidence

_REVIEW_LOCK = threading.RLock()
_FROZEN: dict[Path, tuple[str, ...]] = {}


class ReviewFreeze(AbstractContextManager["ReviewFreeze"]):
    """Registra um worktree somente leitura enquanto uma revisão está ativa."""

    def __init__(self, worktree: Path, changed_files: tuple[str, ...] = ()) -> None:
        self.worktree = Path(worktree).resolve()
        self.changed_files = tuple(changed_files)
        self._entered = False

    def __enter__(self) -> "ReviewFreeze":
        with _REVIEW_LOCK:
            if self.worktree in _FROZEN:
                raise RuntimeError("O worktree já está em revisão.")
            _FROZEN[self.worktree] = self.changed_files
            self._entered = True
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        if self._entered:
            with _REVIEW_LOCK:
                _FROZEN.pop(self.worktree, None)
            self._entered = False
        return False


def review_scope(worktree: Path) -> tuple[str, ...] | None:
    """Retorna o escopo congelado; None indica que não há revisão ativa."""
    root = Path(worktree).resolve()
    with _REVIEW_LOCK:
        for frozen_root, files in _FROZEN.items():
            if root == frozen_root or root.is_relative_to(frozen_root):
                return files
    return None


def assert_write_allowed(path: Path) -> None:
    """Bloqueia uma escrita que pertença a um worktree sob revisão."""
    target = Path(path).resolve()
    scope = review_scope(target)
    if scope is not None:
        raise RuntimeError("Escrita bloqueada: worktree em ReviewFreeze.")


@contextmanager
def write_permit(path: Path):
    """Mantém o lock durante a escrita para impedir corrida com o início da revisão."""
    target = Path(path).resolve()
    with _REVIEW_LOCK:
        if review_scope(target) is not None:
            raise RuntimeError("Escrita bloqueada: worktree em ReviewFreeze.")
        yield


_TRANSITIONS = frozenset({
    ("queued", "triage"),
    ("triage", "research"),
    ("research", "coder"),
    ("coder", "reviewer"),
    ("reviewer", "tests"),
    ("reviewer", "coder"),
    ("tests", "reviewer"),
    ("tests", "coder"),
    ("tests", "done"),
    ("done", "merged"),
})


@dataclass(frozen=True, slots=True)
class TransitionResult:
    allowed: bool
    source: str
    target: str
    ticket_id: str
    reason: str


class StateTransitionGuard:
    """Matriz de transições com auditoria JSONL append-only."""

    def __init__(self, audit_path: Path) -> None:
        self.audit_path = Path(audit_path).resolve()

    def transition(
        self,
        ticket_id: str,
        source: str,
        target: str,
        *,
        gates: Mapping[str, Any] | None = None,
        repo_path: Path | None = None,
    ) -> TransitionResult:
        valid = (source.casefold(), target.casefold()) in _TRANSITIONS
        reason = "allowed_transition" if valid else "illegal_transition"
        if valid and target.casefold() in {"done", "merged"}:
            valid = gates is not None and repo_path is not None and verify_definition_of_done(
                gates, repo_path
            )
            reason = "definition_of_done_passed" if valid else "definition_of_done_pending"
        result = TransitionResult(valid, source, target, ticket_id, reason)
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({
            "timestamp": datetime.now(UTC).isoformat(),
            "ticket_id": ticket_id,
            "source": source,
            "target": target,
            "allowed": valid,
            "reason": reason,
        }, ensure_ascii=False, separators=(",", ":")) + "\n"
        with FileLock(str(self.audit_path) + ".lock"):
            with self.audit_path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(line)
                stream.flush()
        return result


def record_transition(
    ticket_id: str,
    source: str,
    target: str,
    audit_path: Path,
    *,
    gates: Mapping[str, Any] | None = None,
    repo_path: Path | None = None,
) -> bool:
    """Atalho tipado: registra toda tentativa e retorna se a transição foi aceita."""
    return StateTransitionGuard(audit_path).transition(
        ticket_id, source, target, gates=gates, repo_path=repo_path
    ).allowed


def verify_definition_of_done(
    gates: Mapping[str, Any], repo_path: Path, *, scan_roots: tuple[Path, ...] | None = None,
) -> bool:
    """Valida os quatro gates com evidência Git real e scanner de segredos."""
    if gates.get("git_evidence") != "DONE":
        return False
    if gates.get("tests") != "PASSED" or gates.get("review") != "APPROVED":
        return False
    if gates.get("secrets") != "DONE":
        return False
    try:
        evidence = collect_git_evidence(Path(repo_path))
    except (OSError, RuntimeError, ValueError):
        return False
    if not isinstance(evidence, GitEvidence) or not evidence.head_commit:
        return False
    from .secrets_scanner import scan_paths

    roots = scan_roots or (Path(repo_path),)
    try:
        return not scan_paths(roots)
    except OSError:
        return False
