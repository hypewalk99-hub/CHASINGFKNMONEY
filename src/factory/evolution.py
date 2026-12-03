"""Evolução de uma skill em worktree isolado com portões anti-bloat, anti-drift e dedup."""

import hashlib
import json
import math
import re
import sqlite3
import subprocess
import tempfile
import uuid
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError, model_validator

from .db import SQLITE_TIMEOUT
from .evolution_frontier import (
    DEFAULT_TRACE_LIMITS,
    format_feedback_for_proposer,
    get_feedback_history,
    mutate_with_fallback,
    record_feedback_attempt,
    update_skill_frontier,
)
from .secrets_scanner import mask_secrets, scan_text

_WORD_RE = re.compile(r"[a-zA-Z0-9_À-ÿ]{3,}")


class Analysis(BaseModel):
    summary: str = Field(min_length=1)
    improve: bool
    notes: tuple[str, ...] = ()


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
    saturated: bool = False
    stagnated: bool = False


def evolution_job_key(repo: Path, skill_path: Path, head: str, phase: int) -> str:
    """Identifica uma avaliação já registrada pelo agendador."""
    data = json.dumps([str(repo), str(skill_path), head, phase], ensure_ascii=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _candidate_hash(content: str) -> str:
    normalized = re.sub(r"\s+", " ", content).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _keyword_overlap(original: str, updated: str) -> float:
    orig_words = {w.casefold() for w in _WORD_RE.findall(original)}
    upd_words = {w.casefold() for w in _WORD_RE.findall(updated)}
    if not orig_words and not upd_words:
        return 1.0
    union = orig_words | upd_words
    return len(orig_words & upd_words) / len(union) if union else 1.0


def _load_recent_durable_lessons(db_path: Path | None, limit: int = 5) -> list[str]:
    if db_path is None:
        return []
    path = Path(db_path)
    if not path.is_file():
        return []
    try:
        with closing(sqlite3.connect(path, timeout=SQLITE_TIMEOUT)) as conn:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='durable_lessons'"
            ).fetchone()
            if not has_table:
                return []
            rows = conn.execute(
                "SELECT root_cause, preventive_rule FROM durable_lessons ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [f"Lição prévia: {cause} -> {rule}" for cause, rule in rows]
    except sqlite3.Error:
        return []


def promote_skill_events(
    repo_path: Path,
    proposals,
    holdout,
    *,
    sandbox_root: Path | None = None,
    pytest_runner=None,
    db_path: Path | None = None,
    min_delta: float = 0.03,
    max_growth: float | None = 0.25,
    min_overlap: float = 0.80,
):
    """Entrega eventos de skill ao ciclo noturno com campeão e portões isolados."""
    from .lab_loop import run_nightly

    return run_nightly(
        repo_path,
        proposals,
        holdout,
        sandbox_root=sandbox_root,
        pytest_runner=pytest_runner,
        db_path=db_path,
        min_delta=min_delta,
        max_growth=max_growth,
        min_overlap=min_overlap,
    )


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


def _passes_delta(candidate: float, baseline: float, min_delta: float) -> bool:
    if min_delta > 0.0:
        return candidate >= baseline + min_delta
    return candidate > baseline


def _compact_outcome(outcome: Any, char_limit: int) -> Any:
    if isinstance(outcome, str):
        return outcome[:char_limit]
    if isinstance(outcome, dict):
        dumped = json.dumps(outcome, ensure_ascii=False, default=str)
        if len(dumped) <= char_limit:
            return outcome
        trimmed: dict[str, Any] = {}
        budget = max(256, char_limit // max(1, len(outcome)))
        for k, v in outcome.items():
            trimmed[k] = v[:budget] if isinstance(v, str) else v
        return trimmed
    return outcome


def run_evolution(
    repo_path: Path,
    skill_path: Path,
    executor: Callable[[Path], Any],
    analyst: Callable[[Any], Analysis],
    mutator: Callable[[Analysis, str], Mutation],
    holdout: Callable[[Path], float],
    *,
    max_attempts: int = 3,
    min_delta: float = 0.0,
    max_growth: float | None = None,
    min_overlap: float = 0.0,
    db_path: Path | None = None,
    apply_overlay: bool = True,
    saturation_threshold: float | None = None,
    no_improvement_limit: int | None = None,
    trace_limits: tuple[int, ...] = DEFAULT_TRACE_LIMITS,
) -> EvolutionResult:
    """Retorna branch com uma mudança aprovada, ou descarta todas as tentativas."""
    if max_attempts < 1:
        raise ValueError("O limite de tentativas deve ser positivo.")
    if min_delta < 0.0 or not math.isfinite(min_delta):
        raise ValueError("min_delta deve ser >= 0.")
    if max_growth is not None and (max_growth < 0.0 or not math.isfinite(max_growth)):
        raise ValueError("max_growth deve ser >= 0.")
    if not 0.0 <= min_overlap <= 1.0:
        raise ValueError("min_overlap deve estar entre 0 e 1.")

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
    feedback_notes = _load_recent_durable_lessons(db_path)
    skill_slug = relative_skill.parent.name
    if db_path is not None:
        prior_fb = get_feedback_history(db_path, skill_slug, limit=6)
        if prior_fb:
            feedback_notes.append("feedback_history:\n" + format_feedback_for_proposer(prior_fb))

    with tempfile.TemporaryDirectory(prefix="factory-evolution-") as directory:
        worktree = Path(directory).resolve() / "worktree"
        try:
            _git(repo, "worktree", "add", "-b", branch, str(worktree), baseline_commit)
            branch_created = True
            skill = worktree / relative_skill
            if skill.is_symlink() or not skill.is_file() or not skill.resolve().is_relative_to(worktree.resolve()):
                raise ValueError("A skill precisa ser um arquivo regular.")
            initial = skill.read_text(encoding="utf-8", newline="")
            worktree_head = baseline_commit
            if apply_overlay:
                overlay_skill = repo / "sandbox" / "self_build_overlay" / "skills" / relative_skill.parent.name / "SKILL.md"
                if overlay_skill.is_file() and not overlay_skill.is_symlink():
                    try:
                        overlay_text = overlay_skill.read_text(encoding="utf-8", newline="")
                    except (OSError, UnicodeError):
                        overlay_text = ""
                    if overlay_text.strip() and not scan_text(overlay_text) and overlay_text != initial:
                        skill.write_text(overlay_text, encoding="utf-8", newline="")
                        _git(worktree, "add", "--", relative_skill.as_posix())
                        _git(
                            worktree,
                            "-c",
                            "user.name=Factory",
                            "-c",
                            "user.email=factory@localhost",
                            "commit",
                            "-m",
                            "Overlay base para avaliacao",
                        )
                        worktree_head = _git(worktree, "rev-parse", "HEAD").strip()
                        initial = overlay_text
            seen_hashes: set[str] = {_candidate_hash(initial)}
            baseline = _score(holdout(worktree))
            if _status(worktree) or _git(worktree, "rev-parse", "HEAD").strip() != worktree_head:
                raise RuntimeError("O holdout modificou arquivos no worktree.")
            if saturation_threshold is not None and baseline >= saturation_threshold:
                return EvolutionResult(False, None, 0, baseline, baseline, False, saturated=True)
            if db_path is not None:
                update_skill_frontier(
                    db_path,
                    skill_slug,
                    version_id="base",
                    score=baseline,
                    content=initial,
                    notes="baseline",
                )
            no_improvement_count = 0
            candidate_score = None
            for attempt in range(1, max_attempts + 1):
                outcome = executor(worktree)
                if _status(worktree) or _git(worktree, "rev-parse", "HEAD").strip() != worktree_head:
                    raise RuntimeError("O executor modificou arquivos no worktree.")

                def _propose_at_limit(_batch: list[dict[str, Any]], char_limit: int) -> tuple[Analysis, Mutation | None]:
                    scoped_out = _compact_outcome(outcome, char_limit)
                    cur_analysis = Analysis.model_validate(analyst(scoped_out))
                    if not cur_analysis.improve:
                        return cur_analysis, None
                    if feedback_notes:
                        cur_analysis = cur_analysis.model_copy(
                            update={"notes": (*cur_analysis.notes, *feedback_notes[-6:])}
                        )
                    cur_mutation = Mutation.model_validate(mutator(cur_analysis, initial))
                    return cur_analysis, cur_mutation

                try:
                    analysis, maybe_mutation = mutate_with_fallback(
                        _propose_at_limit,
                        [{"detail": str(outcome)}],
                        trace_limits=trace_limits,
                        single_failure_fallback=False,
                    )
                    if not analysis.improve or maybe_mutation is None:
                        no_improvement_count += 1
                        if no_improvement_limit is not None and no_improvement_count >= no_improvement_limit:
                            return EvolutionResult(False, None, attempt, baseline, candidate_score, True, stagnated=True)
                        continue
                    mutation = maybe_mutation
                except (ValidationError, ValueError, TimeoutError, KeyError, RuntimeError) as exc:
                    feedback_notes.append(f"Tentativa {attempt}: saída inválida ({type(exc).__name__}).")
                    no_improvement_count += 1
                    if no_improvement_limit is not None and no_improvement_count >= no_improvement_limit:
                        return EvolutionResult(False, None, attempt, baseline, candidate_score, True, stagnated=True)
                    continue
                if initial.count(mutation.old) != 1:
                    feedback_notes.append(f"Tentativa {attempt}: trecho `old` ausente ou ambíguo.")
                    continue
                updated = initial.replace(mutation.old, mutation.new, 1)
                if scan_text(updated):
                    feedback_notes.append(f"Tentativa {attempt}: conteúdo bloqueado por scanner de segredos.")
                    continue

                digest = _candidate_hash(updated)
                if digest in seen_hashes:
                    feedback_notes.append(f"Tentativa {attempt}: mutação duplicada descartada antes do holdout.")
                    continue
                seen_hashes.add(digest)

                if max_growth is not None and len(initial) > 0:
                    growth = (len(updated) - len(initial)) / len(initial)
                    if growth > max_growth:
                        feedback_notes.append(
                            f"Tentativa {attempt}: crescimento {growth:.2%} excede max_growth={max_growth:.2%}."
                        )
                        continue

                if min_overlap > 0.0:
                    overlap = _keyword_overlap(initial, updated)
                    if overlap < min_overlap:
                        feedback_notes.append(
                            f"Tentativa {attempt}: sobreposição {overlap:.2%} abaixo de min_overlap={min_overlap:.2%}."
                        )
                        continue

                if skill.is_symlink() or not skill.resolve().is_relative_to(worktree.resolve()):
                    raise RuntimeError("A skill mudou de localização durante a evolução.")
                skill.write_text(updated, encoding="utf-8", newline="")
                if not _only_skill_changed(worktree, relative_skill):
                    raise RuntimeError("A mutação deve alterar somente a skill selecionada.")
                candidate_score = _score(holdout(worktree))
                if (not _only_skill_changed(worktree, relative_skill)
                    or skill.is_symlink()
                    or skill.read_text(encoding="utf-8", newline="") != updated
                    or _git(worktree, "rev-parse", "HEAD").strip() != worktree_head):
                    raise RuntimeError("O holdout alterou arquivos fora da mudança proposta.")
                if _passes_delta(candidate_score, baseline, min_delta):
                    if worktree_head != baseline_commit:
                        _git(worktree, "reset", "--soft", baseline_commit)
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
                    if db_path is not None:
                        record_feedback_attempt(
                            db_path,
                            skill_slug,
                            iteration_label=f"iter-{attempt}",
                            proposal=f"{mutation.old[:80]} -> {mutation.new[:80]}",
                            outcome="improved",
                            score=candidate_score,
                            parent_score=baseline,
                        )
                        update_skill_frontier(
                            db_path,
                            skill_slug,
                            version_id=f"iter-{attempt}",
                            score=candidate_score,
                            content=updated,
                            parent_version_id="base",
                        )
                    accepted = True
                    return EvolutionResult(True, branch, attempt, baseline,
                                           candidate_score, False)
                feedback_notes.append(
                    f"Tentativa {attempt}: avaliação cega insuficiente ({candidate_score:.3f} vs baseline={baseline:.3f}, min_delta={min_delta:.3f})."
                )
                if db_path is not None:
                    record_feedback_attempt(
                        db_path,
                        skill_slug,
                        iteration_label=f"iter-{attempt}",
                        proposal=f"{mutation.old[:80]} -> {mutation.new[:80]}",
                        outcome="discarded",
                        score=candidate_score,
                        parent_score=baseline,
                        root_cause=f"Delta abaixo de min_delta={min_delta:.3f}",
                    )
                _git(worktree, "restore", "--worktree", "--", relative_skill.as_posix())
                no_improvement_count += 1
                if no_improvement_limit is not None and no_improvement_count >= no_improvement_limit:
                    return EvolutionResult(False, None, attempt, baseline, candidate_score, True, stagnated=True)
            return EvolutionResult(False, None, max_attempts, baseline, candidate_score, True)
        finally:
            if branch_created:
                try:
                    _git(repo, "worktree", "remove", "--force", str(worktree))
                finally:
                    if not accepted:
                        _git(repo, "branch", "-D", branch)
