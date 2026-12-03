"""Testes dos 4 itens pinçados do EvoSkill: fronteira top-K, proposer edit/create, fallback de contexto e feedback_history."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from factory.evolution import Analysis, Mutation, run_evolution
from factory.evolution_frontier import (
    SkillProposalDecision,
    format_feedback_for_proposer,
    get_feedback_history,
    get_skill_frontier,
    mutate_with_fallback,
    propose_skill_action,
    record_feedback_attempt,
    sample_failures_round_robin,
    select_frontier_parent,
    update_skill_frontier,
)
from factory.skill_evolver import SkillEvalCase, optimize_skill_with_gepa


def _init_skill_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    skill_dir = repo / "src" / "factory" / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True)
    skill = skill_dir / "SKILL.md"
    skill.write_text(
        "---\nname: demo-skill\ndescription: Skill demo\n---\n\nRegra base SQLite WAL.\n",
        encoding="utf-8",
        newline="\n",
    )
    for cmd in (
        ["git", "-C", str(repo), "init"],
        ["git", "-C", str(repo), "config", "user.name", "Factory Test"],
        ["git", "-C", str(repo), "config", "user.email", "test@localhost"],
        ["git", "-C", str(repo), "add", "."],
        ["git", "-C", str(repo), "commit", "-m", "init"],
    ):
        subprocess.run(cmd, check=True, capture_output=True)
    return repo, Path("src/factory/skills/demo-skill/SKILL.md")


def test_top_k_frontier_and_selection_strategies(tmp_path: Path) -> None:
    db = tmp_path / "frontier.db"
    assert get_skill_frontier(db, "demo-skill") == []
    assert not db.exists()

    # Insere 4 versões em top K=3 -> poda automaticamente a menor nota (0.40)
    update_skill_frontier(db, "demo-skill", version_id="v1", score=0.40, content="Conteudo v1", max_size=3, now=1.0)
    update_skill_frontier(db, "demo-skill", version_id="v2", score=0.65, content="Conteudo v2", max_size=3, now=2.0)
    update_skill_frontier(db, "demo-skill", version_id="v3", score=0.80, content="Conteudo v3", max_size=3, now=3.0)
    res4 = update_skill_frontier(db, "demo-skill", version_id="v4", score=0.72, content="Conteudo v4", max_size=3, now=4.0)

    assert res4["added"] is True
    assert [e["versionId"] for e in res4["evicted"]] == ["v1"]
    frontier = get_skill_frontier(db, "demo-skill")
    assert [f["versionId"] for f in frontier] == ["v3", "v4", "v2"]

    assert select_frontier_parent(db, "demo-skill", strategy="best")["versionId"] == "v3"
    rr = [select_frontier_parent(db, "demo-skill", strategy="round_robin", iteration=i)["versionId"] for i in range(3)]
    assert rr == ["v3", "v4", "v2"]

    with pytest.raises(ValueError):
        select_frontier_parent(db, "demo-skill", strategy="invalida")

    # Integração em optimize_skill_with_gepa rotacionando pais via round_robin
    cases = [SkillEvalCase(case_id="c1", required_terms=["wal", "pytest"], min_chars=20)]
    seen_parents: list[str] = []

    def _mutator(parent_text: str, _report, step: int) -> str:
        seen_parents.append(parent_text)
        return parent_text + (f" pytest passo-{step}" if step == 2 else f" nota-{step}")

    evo = optimize_skill_with_gepa(
        tmp_path,
        "gepa-demo",
        "Skill wal",
        cases,
        mutator=_mutator,
        max_metric_calls=4,
        db_path=db,
        frontier_size=3,
        selection_strategy="round_robin",
    )
    assert evo["improved"] is True
    assert evo["bestScore"] == 1.0
    assert len(evo["frontier"]) >= 2
    assert len(seen_parents) == 3


def test_multi_failure_proposer_round_robin_edit_vs_create(tmp_path: Path) -> None:
    db = tmp_path / "proposer.db"
    record_feedback_attempt(
        db,
        "holding-coder",
        iteration_label="iter-1",
        proposal="Criar skill separada de BOM",
        outcome="discarded",
        score=0.50,
        parent_score=0.60,
        root_cause="Já existe em holding-coder",
        now=100.0,
    )

    failures = {
        "sqlite": [{"case_id": "wal-1", "trace": "timeout", "expected": "busy_timeout", "actual": "erro"}],
        "windows": [{"case_id": "ps-1", "trace": "uso de &&", "expected": ";", "actual": "&&"}],
        "utf8": [{"case_id": "bom-1", "trace": "BOM detectado", "expected": "sem BOM", "actual": "BOM"}],
    }
    sampled = sample_failures_round_robin(failures, categories_per_batch=2, samples_per_category=1, offset=1)
    assert [s["category"] for s in sampled] == ["utf8", "windows"]

    captured_prompts: list[str] = []

    def _proposer_edit(prompt: str) -> dict:
        captured_prompts.append(prompt)
        return {
            "action": "edit",
            "target_skill": "holding-coder",
            "proposed_skill": "Reforçar checklist UTF-8 sem BOM e PS ;",
            "justification": "Iter-1 descartada tentou criar skill duplicada; melhor editar holding-coder.",
            "related_iterations": ["iter-1"],
        }

    decision_edit = propose_skill_action(
        failures,
        ["holding-coder", "holding-reviewer"],
        _proposer_edit,
        db_path=db,
        skill_scope="holding-coder",
    )
    assert isinstance(decision_edit, SkillProposalDecision)
    assert decision_edit.action == "edit"
    assert decision_edit.target_skill == "holding-coder"
    assert "[DISCARDED] iter-1" in captured_prompts[0]
    assert "- holding-coder" in captured_prompts[0]

    # Editando skill inexistente falha validação
    with pytest.raises(ValueError):
        propose_skill_action(
            failures,
            ["holding-coder"],
            lambda _p: {
                "action": "edit",
                "target_skill": "skill-fantasma",
                "proposed_skill": "Algo",
                "justification": "Motivo",
            },
        )

    # Create válido não exige target_skill
    created = propose_skill_action(
        failures,
        ["holding-coder"],
        lambda _p: {
            "action": "create",
            "target_skill": None,
            "proposed_skill": "Criar skill powershell-guard",
            "justification": "Nenhuma skill cobre sintaxe PS 5.1+ ainda.",
        },
    )
    assert created.action == "create"


def test_mutate_with_fallback_truncation_and_evolution_resilience(tmp_path: Path) -> None:
    observed_limits: list[int] = []
    huge_trace = "X" * 80_000

    def _flaky_mutate(batch: list[dict], limit: int) -> str:
        observed_limits.append(limit)
        if limit > 10_000:
            raise ValueError("context_length_exceeded")
        assert len(batch[0]["trace"]) <= 5_050
        return "mutacao-compacta-ok"

    res = mutate_with_fallback(
        _flaky_mutate,
        [{"category": "a", "trace": huge_trace}],
        trace_limits=(60_000, 20_000, 5_000),
    )
    assert res == "mutacao-compacta-ok"
    assert observed_limits == [60_000, 20_000, 5_000]

    # Fallback final para 1 única falha mais curta quando o batch completo falha mesmo em 5k
    seen_batch_sizes: list[int] = []

    def _batch_too_big(batch: list[dict], limit: int) -> str:
        seen_batch_sizes.append(len(batch))
        if len(batch) > 1:
            raise TimeoutError("batch_timeout")
        return f"single:{batch[0]['id']}"

    single = mutate_with_fallback(
        _batch_too_big,
        [{"id": "longa", "trace": "A" * 1000}, {"id": "curta", "trace": "ok"}],
        trace_limits=(60_000, 5_000),
    )
    assert single == "single:curta"
    assert seen_batch_sizes[-1] == 1

    # Integração em run_evolution com outcome gigante reduzido progressivamente
    repo, rel_skill = _init_skill_repo(tmp_path)
    seen_outcome_lens: list[int] = []

    def _analyst(outcome: str) -> Analysis:
        seen_outcome_lens.append(len(outcome))
        if len(outcome) > 25_000:
            raise ValueError("Prompt excedeu janela")
        return Analysis(summary="Ok compactado", improve=True)

    evo_res = run_evolution(
        repo,
        rel_skill,
        lambda _wt: "Z" * 70_000,
        _analyst,
        lambda _an, txt: Mutation(old="Regra base SQLite WAL.", new="Regra base SQLite WAL + PRAGMA."),
        lambda wt: 1.0 if "PRAGMA" in (wt / rel_skill).read_text(encoding="utf-8") else 0.5,
        max_attempts=1,
        trace_limits=(60_000, 20_000, 5_000),
    )
    assert evo_res.accepted is True
    assert seen_outcome_lens == [60_000, 20_000]


def test_feedback_history_and_stagnation_early_stop(tmp_path: Path) -> None:
    db = tmp_path / "stagnation.db"
    cases = [SkillEvalCase(case_id="c1", required_terms=["wal", "nao_existe"], min_chars=20)]

    eval_calls = 0

    def _stagnant_mutator(base: str, _rep, step: int) -> str:
        nonlocal eval_calls
        eval_calls += 1
        return base + f" ruido-{step}"

    gepa_res = optimize_skill_with_gepa(
        tmp_path,
        "stagnant-skill",
        "Skill wal inicial com tamanho suficiente para baseline.",
        cases,
        mutator=_stagnant_mutator,
        max_metric_calls=10,
        db_path=db,
        no_improvement_limit=2,
    )
    assert gepa_res["stagnated"] is True
    assert gepa_res["improved"] is False
    assert gepa_res["metricCallsUsed"] < 10
    assert eval_calls <= 2
    hist = get_feedback_history(db, "stagnant-skill")
    assert len(hist) >= 2
    assert all(h["outcome"] in {"kept", "discarded"} for h in hist)
    assert any(label in format_feedback_for_proposer(hist) for label in ("[KEPT]", "[DISCARDED]"))

    # run_evolution com estagnação e injeção automática de feedback_history no ciclo seguinte
    repo, rel_skill = _init_skill_repo(tmp_path)
    attempts_ran = 0

    def _failing_mutator(_an: Analysis, _txt: str) -> Mutation:
        nonlocal attempts_ran
        attempts_ran += 1
        return Mutation(old="Regra base SQLite WAL.", new=f"Regra base SQLite WAL tentativa {attempts_ran}.")

    res1 = run_evolution(
        repo,
        rel_skill,
        lambda _wt: {"err": "sem ganho"},
        lambda _out: Analysis(summary="Tentar", improve=True),
        _failing_mutator,
        lambda _wt: 0.5,
        max_attempts=5,
        min_delta=0.1,
        db_path=db,
        no_improvement_limit=2,
    )
    assert res1.accepted is False
    assert res1.stagnated is True
    assert res1.attempts == 2

    captured_notes: list[tuple[str, ...]] = []

    def _capturing_mutator(an: Analysis, _txt: str) -> Mutation:
        captured_notes.append(an.notes)
        return Mutation(old="Regra base SQLite WAL.", new="Regra base SQLite WAL + GANHO.")

    res2 = run_evolution(
        repo,
        rel_skill,
        lambda _wt: {"err": "segundo ciclo"},
        lambda _out: Analysis(summary="Com feedback", improve=True),
        _capturing_mutator,
        lambda wt: 1.0 if "GANHO" in (wt / rel_skill).read_text(encoding="utf-8") else 0.5,
        max_attempts=1,
        db_path=db,
    )
    assert res2.accepted is True
    assert any("feedback_history:" in note and "DISCARDED" in note for note in captured_notes[0])
