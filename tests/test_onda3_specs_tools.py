"""Testes dos utilitários enxutos e do grafo de artefatos da Onda 3."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from factory.artifact_graph import (
    BUG_ARTIFACT_ORDER,
    FEATURE_ARTIFACT_ORDER,
    ContextRotMonitor,
    artifact_order,
    build_task_brief,
    fresh_context_options,
    missing_artifacts,
    parse_delta_spec,
    validate_artifact_graph,
)
from factory.tools.count_tokens import _fallback_count, _load_encoding, count_tokens
from factory.tools.git_evidence import GitEvidence, collect_git_evidence
from factory.tools.shard_tool import shard_file, shard_markdown


def test_feature_and_bug_graph_order_and_missing_artifacts():
    assert artifact_order() == FEATURE_ARTIFACT_ORDER == ("proposal", "spec", "design", "tasks")
    assert artifact_order(flow="bug") == BUG_ARTIFACT_ORDER == ("assess", "fix", "test")

    missing = missing_artifacts({"proposal": "proposal.md", "spec": None})
    assert missing == ("spec", "design", "tasks")
    result = validate_artifact_graph({"proposal": "proposal.md", "spec": "spec.md"})
    assert not result.valid
    assert result.order == FEATURE_ARTIFACT_ORDER
    assert result.missing == ("design", "tasks")

    bug = validate_artifact_graph(
        {"assess": "assess.md", "fix": "fix.md", "test": "test.md"}, flow="bug"
    )
    assert bug.valid and bug.missing == ()


def test_delta_spec_parses_added_modified_and_removed_sections():
    delta = parse_delta_spec(
        "# Delta\n\n"
        "## ADDED Requirements\n\n"
        "### Requirement: Buscar registros por status\n"
        "O usuário pode filtrar os registros pelo status atual.\n\n"
        "#### Scenario: Retornar apenas registros compatíveis\n"
        "- Given existem registros abertos\n"
        "- When o usuário filtra pelo status aberto\n"
        "- Then somente registros abertos são retornados\n\n"
        "## MODIFIED Requirements\n\n"
        "- O painel retorna o status consolidado.\n"
        "- A ordenação padrão prioriza atualizações recentes.\n\n"
        "## REMOVED Requirements\n\n"
        "- Endpoint legado de busca.\n"
    )
    assert len(delta.added) == 1
    assert "Requirement: Buscar registros por status" in delta.added[0]
    assert "Scenario: Retornar apenas registros compatíveis" in delta.added[0]
    assert "Then somente registros abertos são retornados" in delta.added[0]
    assert len(delta.modified) == 2
    assert any("status consolidado" in item for item in delta.modified)
    assert any("ordenação padrão" in item for item in delta.modified)
    assert any("Endpoint legado" in item for item in delta.removed)


def test_short_bug_flow_and_task_brief_are_scoped():
    assert artifact_order(flow="bug") == ("assess", "fix", "test")
    brief = build_task_brief(
        task_id="task-2",
        title="Persistir evidência",
        files=["src/factory/evidence.py"],
        acceptance_criteria=["Preservar branch e HEAD", "Usar timeout de subprocesso"],
        scope="Implementar coleta sem executar comandos externos arbitrários.",
    )
    assert "task-2" in brief and "Persistir evidência" in brief
    assert "src/factory/evidence.py" in brief
    assert "Preservar branch e HEAD" in brief
    assert "Implementar coleta sem executar comandos externos arbitrários." in brief
    assert "scheduler.py" not in brief


def test_fresh_context_forces_none_and_context_rot_signals_threshold():
    options = fresh_context_options(include_contents="all", max_llm_calls=2)
    assert options["include_contents"] == "none"
    assert options["max_llm_calls"] == 2

    monitor = ContextRotMonitor("gemma3:4b", threshold_tokens=10, ratio=1.0)
    signal = monitor.evaluate("texto " * 100)
    assert signal.estimated_tokens > 10
    assert signal.threshold_tokens == 10
    assert signal.exceeded is True


def test_markdown_sharding_preserves_heading_sections_and_writes_addressable_manifest(tmp_path):
    markdown = (
        "# Playbook\n\nIntrodução curta.\n\n"
        "## Parte A\n\n" + "texto A " * 30 + "\n\n"
        "### Subparte A1\n\n" + "texto B " * 30 + "\n\n"
        "## Parte C\n\n" + "texto C " * 30
    )
    manifest = shard_markdown(markdown, max_chars=180, source="playbook.md")
    assert len(manifest.shards) >= 3
    assert [shard.number for shard in manifest.shards] == list(range(1, len(manifest.shards) + 1))
    contents = "\n".join(shard.content for shard in manifest.shards)
    assert "".join(shard.content for shard in manifest.shards) == markdown
    for heading in ("## Parte A", "### Subparte A1", "## Parte C"):
        assert heading in contents
    assert manifest.get(manifest.shards[0].shard_id) == manifest.shards[0]
    assert "content" not in manifest.to_dict()["shards"][0]

    source = tmp_path / "playbook.md"
    source.write_text(markdown, encoding="utf-8", newline="\n")
    output = tmp_path / "shards"
    written = shard_file(source, output, max_chars=180)
    assert written == manifest
    assert (output / "manifest.json").is_file()
    for shard in manifest.shards:
        assert (output / shard.file_name).is_file()


def test_token_counter_has_deterministic_offline_fallback(monkeypatch):
    calls = {"model": 0, "encoding": 0}

    def no_model(_name):
        calls["model"] += 1
        raise KeyError("unknown model")

    def unavailable_encoding(_name):
        calls["encoding"] += 1
        raise OSError("no local BPE file")

    fake_tiktoken = ModuleType("tiktoken")
    fake_tiktoken.__path__ = []
    fake_tiktoken.encoding_for_model = no_model
    fake_tiktoken.get_encoding = unavailable_encoding
    fake_load = ModuleType("tiktoken.load")
    fake_load.read_file = lambda _path: b""
    fake_tiktoken.load = fake_load
    monkeypatch.setitem(sys.modules, "tiktoken", fake_tiktoken)
    monkeypatch.setitem(sys.modules, "tiktoken.load", fake_load)
    _load_encoding.cache_clear()
    text = "Fallback determinístico 你好, snake_case!"
    expected = _fallback_count(text)
    try:
        assert count_tokens(text) == expected
        assert count_tokens(text) == expected
        assert calls == {"model": 1, "encoding": 1}
    finally:
        _load_encoding.cache_clear()


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True,
        encoding="utf-8", timeout=10, shell=False,
    )
    return result.stdout.strip()


def test_git_evidence_reports_branch_head_status_and_diff_without_shell(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    file = repo / "README.md"
    file.write_text("linha inicial\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "base")
    file.write_text("linha alterada\n", encoding="utf-8", newline="\n")
    (repo / "novo.txt").write_text("novo\n", encoding="utf-8", newline="\n")

    evidence = collect_git_evidence(repo)
    assert isinstance(evidence, GitEvidence)
    assert evidence.branch
    assert re.fullmatch(r"[0-9a-f]{40}", evidence.head_commit)
    assert " M README.md" in evidence.status_short
    assert "?? novo.txt" in evidence.status_short
    assert set(evidence.changed_files) == {"README.md"}
    assert "README.md" in evidence.diff_stat
