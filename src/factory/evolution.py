"""Evolução de uma skill em worktree isolado e avaliação holdout."""

import hashlib
import json
import math
import subprocess
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError, model_validator

from .secrets_scanner import mask_secrets, scan_text


class Analysis(BaseModel):
    summary: str = Field(min_length=1)
    improve: bool


class Mutation(BaseModel):
    old: str = Field(min_length=1)
    new: str

    @model_validator(mode="after")
    def changed(self):
        if self.old == self.new:
            raise ValueError("A mutação precisa alterar o conteúdo.")
        return self


@dataclass(frozen=True)
class EvolutionJob:
    repo_path: Path
    skill_path: Path
    executor: Callable[[Path], Any]
    analyst: Callable[[Any], Analysis]
    mutator: Callable[[Analysis, str], Mutation]
    holdout: Callable[[Path], float]
    phase: int = 1
    max_attempts: int = 3


@dataclass(frozen=True)
class EvolutionResult:
    accepted: bool
    branch: str | None
    attempts: int
    baseline: float
    candidate: float | None
    circuit_open: bool


def evolution_job_key(repo: Path, skill_path: Path, head: str, phase: int) -> str:
    """Identifica uma avaliação já registrada pelo agendador."""
    data = json.dumps([str(repo), str(skill_path), head, phase], ensure_ascii=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def promote_skill_events(repo_path: Path, proposals, holdout, *,
                         sandbox_root: Path | None = None, pytest_runner=None):
    """Entrega eventos de skill ao ciclo noturno com campeão e portões isolados."""
    from .lab_loop import run_nightly

    return run_nightly(repo_path, proposals, holdout, sandbox_root=sandbox_root,
                       pytest_runner=pytest_runner)


def _git(path: Path, *args: str) -> str:
    process = subprocess.run(
        ["git", "-C", str(path), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    if process.returncode:
        raise RuntimeError(f"Git falhou: {mask_secrets(process.stderr.strip())}")
    return process.stdout


def _score(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("O holdout deve retornar uma pontuação numérica.")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("O holdout deve retornar uma pontuação finita.")
    return number


def _status(worktree: Path) -> list[str]:
    output = _git(worktree, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    return [entry for entry in output.split("\0") if entry]


def _only_skill_changed(worktree: Path, skill: Path) -> bool:
    return _status(worktree) == [f" M {skill.as_posix()}"]


def run_evolution(
    repo_path: Path,
    skill_path: Path,
    executor: Callable[[Path], Any],
    analyst: Callable[[Any], Analysis],
    mutator: Callable[[Analysis, str], Mutation],
    holdout: Callable[[Path], float],
    *,
    max_attempts: int = 3,
) -> EvolutionResult:
    """Retorna branch com uma mudança aprovada, ou descarta todas as tentativas."""
    if max_attempts < 1:
        raise ValueError("O limite de tentativas deve ser positivo.")
    repo = Path(repo_path).resolve()
    relative_skill = Path(skill_path)
    if relative_skill.is_absolute() or relative_skill.name != "SKILL.md":
        raise ValueError("skill_path deve apontar a um SKILL.md relativo ao repositório.")
    if not (repo / relative_skill).resolve().is_relative_to(repo):
        raise ValueError("A skill deve estar dentro do repositório.")
    relative_skill = (repo / relative_skill).resolve().relative_to(repo)
    root = Path(_git(repo, "rev-parse", "--show-toplevel").strip()).resolve()
    if root != repo:
        raise ValueError("repo_path deve ser a raiz do repositório.")
    # Only a tracked skill in HEAD can be compared consistently in the isolated worktree.
    _git(repo, "cat-file", "-e", f"HEAD:{relative_skill.as_posix()}")
    baseline_commit = _git(repo, "rev-parse", "HEAD").strip()
    branch = f"evolution/skill-{uuid.uuid4().hex}"
    accepted = False
    branch_created = False
    with tempfile.TemporaryDirectory(prefix="factory-evolution-") as directory:
        worktree = Path(directory) / "worktree"
        try:
            _git(repo, "worktree", "add", "-b", branch, str(worktree), baseline_commit)
            branch_created = True
            skill = worktree / relative_skill
            if skill.is_symlink() or not skill.is_file() or not skill.resolve().is_relative_to(worktree):
                raise ValueError("A skill precisa ser um arquivo regular.")
            initial = skill.read_text(encoding="utf-8", newline="")
            baseline = _score(holdout(worktree))
            if _status(worktree) or _git(worktree, "rev-parse", "HEAD").strip() != baseline_commit:
                raise RuntimeError("O holdout modificou arquivos no worktree.")
            candidate_score = None
            for attempt in range(1, max_attempts + 1):
                outcome = executor(worktree)
                if _status(worktree) or _git(worktree, "rev-parse", "HEAD").strip() != baseline_commit:
                    raise RuntimeError("O executor modificou arquivos no worktree.")
                try:
                    analysis = Analysis.model_validate(analyst(outcome))
                    if not analysis.improve:
                        continue
                    mutation = Mutation.model_validate(mutator(analysis, initial))
                except ValidationError:
                    continue
                if initial.count(mutation.old) != 1:
                    continue
                updated = initial.replace(mutation.old, mutation.new, 1)
                if scan_text(updated):
                    continue
                if skill.is_symlink() or not skill.resolve().is_relative_to(worktree):
                    raise RuntimeError("A skill mudou de localização durante a evolução.")
                skill.write_text(updated, encoding="utf-8", newline="")
                if not _only_skill_changed(worktree, relative_skill):
                    raise RuntimeError("A mutação deve alterar somente a skill selecionada.")
                candidate_score = _score(holdout(worktree))
                if (not _only_skill_changed(worktree, relative_skill)
                    or skill.is_symlink()
                    or skill.read_text(encoding="utf-8", newline="") != updated
                    or _git(worktree, "rev-parse", "HEAD").strip() != baseline_commit):
                    raise RuntimeError("O holdout alterou arquivos fora da mudança proposta.")
                if candidate_score > baseline:
                    _git(worktree, "add", "--", relative_skill.as_posix())
                    if scan_text(_git(worktree, "show", f":{relative_skill.as_posix()}")):
                        raise ValueError("O conteúdo preparado para commit contém um segredo.")
                    _git(worktree, "-c", "user.name=Factory", "-c",
                         "user.email=factory@localhost", "commit", "-m",
                         "Proposta de melhoria da skill")
                    changed_files = _git(worktree, "diff-tree", "--no-commit-id", "--name-only",
                                         "-r", "-z", "HEAD").split("\0")
                    if (changed_files != [relative_skill.as_posix(), ""] or _status(worktree)
                        or _git(worktree, "rev-parse", "HEAD^").strip() != baseline_commit):
                        raise RuntimeError("A proposta contém alterações adicionais.")
                    accepted = True
                    return EvolutionResult(True, branch, attempt, baseline,
                                           candidate_score, False)
                _git(worktree, "restore", "--worktree", "--", relative_skill.as_posix())
            return EvolutionResult(False, None, max_attempts, baseline, candidate_score, True)
        finally:
            if branch_created:
                try:
                    _git(repo, "worktree", "remove", "--force", str(worktree))
                finally:
                    if not accepted:
                        _git(repo, "branch", "-D", branch)
