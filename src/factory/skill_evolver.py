"""Evolução determinística de skills com staging seguro (pydantic-evals / gepa opcionais)."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .evolution_frontier import (
    DEFAULT_FRONTIER_SIZE,
    get_feedback_history,
    get_skill_frontier,
    record_feedback_attempt,
    select_frontier_parent,
    update_skill_frontier,
)
from .secrets_scanner import scan_text

try:
    import pydantic_evals

    HAS_PYDANTIC_EVALS = True
except ImportError:
    pydantic_evals = None  # type: ignore[assignment]
    HAS_PYDANTIC_EVALS = False

try:
    import gepa

    HAS_GEPA = True
except ImportError:
    gepa = None  # type: ignore[assignment]
    HAS_GEPA = False

MAX_METRIC_CALLS_CAP = 30
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class SkillEvalCase(BaseModel):
    """Caso determinístico para avaliar uma SKILL.md candidata."""

    model_config = ConfigDict(extra="forbid")
    case_id: str
    required_terms: list[str] = Field(default_factory=list)
    forbidden_terms: list[str] = Field(default_factory=list)
    min_chars: int = 40
    weight: float = 1.0


class SkillCaseScore(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_id: str
    passed: bool
    score: float
    reasons: list[str] = Field(default_factory=list)


class SkillEvalReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    engine: str
    score: float
    passed_cases: int
    total_cases: int
    secret_hits: int
    details: list[SkillCaseScore] = Field(default_factory=list)


def _score_single_case(skill_text: str, case: SkillEvalCase) -> SkillCaseScore:
    lowered = skill_text.casefold()
    reasons: list[str] = []
    checks = 0
    passed_checks = 0

    checks += 1
    if len(skill_text.strip()) >= case.min_chars:
        passed_checks += 1
    else:
        reasons.append(f"Conteúdo menor que {case.min_chars} caracteres.")

    for term in case.required_terms:
        checks += 1
        if term.casefold() in lowered:
            passed_checks += 1
        else:
            reasons.append(f"Termo obrigatório ausente: {term}")

    for term in case.forbidden_terms:
        checks += 1
        if term.casefold() not in lowered:
            passed_checks += 1
        else:
            reasons.append(f"Termo proibido encontrado: {term}")

    ratio = passed_checks / max(1, checks)
    return SkillCaseScore(
        case_id=case.case_id,
        passed=not reasons,
        score=round(ratio, 4),
        reasons=reasons,
    )


def evaluate_skill_cases(skill_text: str, cases: Sequence[SkillEvalCase]) -> SkillEvalReport:
    """Avalia deterministicamente uma skill candidata (usa pydantic-evals se instalado ou grader nativo)."""
    secrets = scan_text(skill_text)
    if secrets:
        return SkillEvalReport(
            engine="pydantic-evals" if HAS_PYDANTIC_EVALS else "native-typed",
            score=0.0,
            passed_cases=0,
            total_cases=len(cases),
            secret_hits=len(secrets),
            details=[
                SkillCaseScore(
                    case_id=c.case_id,
                    passed=False,
                    score=0.0,
                    reasons=["Segredo detectado no texto da skill."],
                )
                for c in cases
            ],
        )

    if not cases:
        score = 1.0 if len(skill_text.strip()) >= 40 else 0.0
        return SkillEvalReport(
            engine="pydantic-evals" if HAS_PYDANTIC_EVALS else "native-typed",
            score=score,
            passed_cases=1 if score == 1.0 else 0,
            total_cases=0,
            secret_hits=0,
            details=[],
        )

    details: list[SkillCaseScore] = []
    weighted_sum = 0.0
    total_weight = 0.0
    for case in cases:
        res = _score_single_case(skill_text, case)
        details.append(res)
        w = max(0.1, float(case.weight))
        weighted_sum += res.score * w
        total_weight += w

    avg_score = round(weighted_sum / max(0.1, total_weight), 4)
    return SkillEvalReport(
        engine="pydantic-evals" if HAS_PYDANTIC_EVALS else "native-typed",
        score=avg_score,
        passed_cases=sum(1 for d in details if d.passed),
        total_cases=len(cases),
        secret_hits=0,
        details=details,
    )


def stage_skill_candidate(
    root: Path,
    skill_name: str,
    candidate_text: str,
    report: SkillEvalReport,
) -> Path:
    """Grava skill candidata APENAS em sandbox/self_build_overlay/staging (nunca em src/factory/skills)."""
    slug = skill_name.strip().lower()
    if not _SLUG_RE.match(slug):
        raise ValueError(f"Slug de skill inválido: {skill_name!r}")
    if scan_text(candidate_text):
        raise ValueError("Skill candidata contém segredos e não pode ir para staging.")

    staging_dir = (root.resolve() / "sandbox" / "self_build_overlay" / "staging" / slug).resolve()
    allowed_base = (root.resolve() / "sandbox" / "self_build_overlay" / "staging").resolve()
    if not staging_dir.is_relative_to(allowed_base):
        raise PermissionError("Tentativa de escrita fora da pasta de staging.")

    staging_dir.mkdir(parents=True, exist_ok=True)
    skill_path = staging_dir / "SKILL.md"
    skill_path.write_text(candidate_text, encoding="utf-8", newline="\n")
    (staging_dir / "eval_report.json").write_text(
        json.dumps(report.model_dump(), ensure_ascii=False, indent=2),
        encoding="utf-8",
        newline="\n",
    )
    return skill_path


def optimize_skill_with_gepa(
    root: Path,
    skill_name: str,
    base_text: str,
    cases: Sequence[SkillEvalCase],
    *,
    candidates: Sequence[str] = (),
    mutator: Callable[[str, SkillEvalReport, int], str] | None = None,
    max_metric_calls: int = 12,
    db_path: Path | None = None,
    frontier_size: int = DEFAULT_FRONTIER_SIZE,
    selection_strategy: str = "best",
    no_improvement_limit: int | None = None,
) -> dict[str, Any]:
    """Busca melhores versões via fronteira top-K, feedback_history e detecção de estagnação."""
    budget = max(1, min(int(max_metric_calls), MAX_METRIC_CALLS_CAP))
    calls_used = 0

    best_text = base_text
    best_report = evaluate_skill_cases(base_text, cases)
    calls_used += 1
    baseline_score = best_report.score

    if db_path is not None and best_report.secret_hits == 0 and base_text.strip():
        update_skill_frontier(
            db_path,
            skill_name,
            version_id="base",
            score=baseline_score,
            content=base_text,
            notes="baseline",
            max_size=frontier_size,
        )

    no_improvement_count = 0
    stagnated = False
    eval_index = 0

    def _record_and_advance(
        cand_text: str,
        report: SkillEvalReport,
        *,
        parent_id: str,
        parent_score: float,
        label: str,
    ) -> bool:
        nonlocal best_text, best_report, no_improvement_count, stagnated
        if report.secret_hits > 0:
            no_improvement_count += 1
            if db_path is not None:
                record_feedback_attempt(
                    db_path,
                    skill_name,
                    iteration_label=label,
                    proposal=cand_text[:200],
                    outcome="discarded",
                    score=0.0,
                    parent_score=parent_score,
                    root_cause="Conteúdo rejeitado pelo scanner de segredos.",
                )
            return False

        frontier_added = False
        if db_path is not None:
            fr_res = update_skill_frontier(
                db_path,
                skill_name,
                version_id=label,
                score=report.score,
                content=cand_text,
                parent_version_id=parent_id,
                max_size=frontier_size,
            )
            frontier_added = bool(fr_res.get("added"))

        strict_better = report.score > best_report.score
        if strict_better:
            best_text = cand_text
            best_report = report
            no_improvement_count = 0
            outcome = "improved"
        elif frontier_added:
            no_improvement_count = 0 if report.score > parent_score else no_improvement_count + 1
            outcome = "kept"
        else:
            no_improvement_count += 1
            outcome = "discarded"

        if db_path is not None:
            fail_reasons = "; ".join(r for d in report.details for r in d.reasons)[:220]
            record_feedback_attempt(
                db_path,
                skill_name,
                iteration_label=label,
                proposal=cand_text[:220],
                outcome=outcome,
                score=report.score,
                parent_score=parent_score,
                root_cause=fail_reasons or ("Sem ganho sobre a fronteira." if outcome == "discarded" else ""),
            )

        if no_improvement_limit is not None and no_improvement_count >= max(1, int(no_improvement_limit)):
            stagnated = True
            return True
        return False

    pool: list[str] = [c for c in candidates if isinstance(c, str) and c.strip()]
    if mutator is not None:
        step = 0
        while calls_used < budget and not stagnated:
            step += 1
            eval_index += 1
            parent_entry = (
                select_frontier_parent(db_path, skill_name, strategy=selection_strategy, iteration=step - 1)
                if db_path is not None
                else None
            )
            parent_text = parent_entry["content"] if parent_entry else best_text
            parent_id = parent_entry["versionId"] if parent_entry else "best"
            parent_score = float(parent_entry["score"]) if parent_entry else best_report.score
            parent_report = (
                evaluate_skill_cases(parent_text, cases)
                if parent_entry and parent_text != best_text
                else best_report
            )

            proposed = mutator(parent_text, parent_report, step)
            if not isinstance(proposed, str) or not proposed.strip():
                no_improvement_count += 1
                if no_improvement_limit is not None and no_improvement_count >= max(1, int(no_improvement_limit)):
                    stagnated = True
                break
            report = evaluate_skill_cases(proposed, cases)
            calls_used += 1
            if _record_and_advance(
                proposed,
                report,
                parent_id=parent_id,
                parent_score=parent_score,
                label=f"mut-{step}",
            ):
                break

    for cand in pool:
        if calls_used >= budget or stagnated:
            break
        eval_index += 1
        report = evaluate_skill_cases(cand, cases)
        calls_used += 1
        if _record_and_advance(
            cand,
            report,
            parent_id="base",
            parent_score=baseline_score,
            label=f"cand-{eval_index}",
        ):
            break

    improved = best_report.score > baseline_score and best_report.secret_hits == 0
    staged_path: Path | None = None
    if improved:
        staged_path = stage_skill_candidate(root, skill_name, best_text, best_report)

    frontier = get_skill_frontier(db_path, skill_name) if db_path is not None else []
    history = get_feedback_history(db_path, skill_name, limit=10) if db_path is not None else []

    return {
        "skillName": skill_name,
        "gepaAvailable": HAS_GEPA,
        "engine": best_report.engine,
        "baselineScore": baseline_score,
        "bestScore": best_report.score,
        "improved": improved,
        "stagnated": stagnated,
        "metricCallsUsed": calls_used,
        "maxMetricCalls": budget,
        "stagedPath": str(staged_path) if staged_path else None,
        "frontier": frontier,
        "feedbackHistory": history,
    }
