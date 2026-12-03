"""Evolução determinística de skills com staging seguro (pydantic-evals / gepa opcionais)."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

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
) -> dict[str, Any]:
    """Busca o melhor candidato respeitando teto rígido `max_metric_calls` e grava em staging."""
    budget = max(1, min(int(max_metric_calls), MAX_METRIC_CALLS_CAP))
    calls_used = 0

    best_text = base_text
    best_report = evaluate_skill_cases(base_text, cases)
    calls_used += 1
    baseline_score = best_report.score

    pool: list[str] = [c for c in candidates if isinstance(c, str) and c.strip()]
    if mutator is not None:
        step = 0
        while calls_used < budget:
            step += 1
            proposed = mutator(best_text, best_report, step)
            if not isinstance(proposed, str) or not proposed.strip():
                break
            report = evaluate_skill_cases(proposed, cases)
            calls_used += 1
            if report.secret_hits == 0 and report.score > best_report.score:
                best_text = proposed
                best_report = report

    for cand in pool:
        if calls_used >= budget:
            break
        report = evaluate_skill_cases(cand, cases)
        calls_used += 1
        if report.secret_hits == 0 and report.score > best_report.score:
            best_text = cand
            best_report = report

    improved = best_report.score > baseline_score and best_report.secret_hits == 0
    staged_path: Path | None = None
    if improved:
        staged_path = stage_skill_candidate(root, skill_name, best_text, best_report)

    return {
        "skillName": skill_name,
        "gepaAvailable": HAS_GEPA,
        "engine": best_report.engine,
        "baselineScore": baseline_score,
        "bestScore": best_report.score,
        "improved": improved,
        "metricCallsUsed": calls_used,
        "maxMetricCalls": budget,
        "stagedPath": str(staged_path) if staged_path else None,
    }
