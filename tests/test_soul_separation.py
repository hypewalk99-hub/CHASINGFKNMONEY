"""Verifica separação estrita entre alma/skills externas (Codex/Antigravity) e fábrica 24/7."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from factory.bmad_loader import find_skills, skill_path
from factory.guardrails import LocalGuardrailPlugin
from factory.squad_workflow import _load_office_soul, _load_scout_body, run_relay_cycle
from factory.tools.count_tokens import count_file_tokens

REPO_ROOT = Path(__file__).resolve().parents[1]

EXTERNAL_BUILDER_SKILLS = {
    "dev-ai-slop-cleaner",
    "dev-trace",
    "dev-ultraqa",
    "dev-verify",
    "holding-cockpit",
}

FACTORY_RUNTIME_SKILLS = {
    "agent-factory",
    "auto-research",
    "harvest",
    "holding-coder",
    "holding-estudioso",
    "holding-research",
    "holding-reviewer",
    "holding-triage",
    "knowledge-consolidation",
    "memory-hygiene",
    "scout",
    "url-dump",
}


def test_external_agents_skills_contain_only_builder_skills():
    agents_dir = REPO_ROOT / ".agents" / "skills"
    dirs = {p.name for p in agents_dir.iterdir() if p.is_dir()}
    assert dirs == EXTERNAL_BUILDER_SKILLS
    assert not any(name.startswith("google-agents-cli-") for name in dirs)

    index_path = agents_dir / "index.json"
    assert not index_path.read_bytes().startswith(b"\xef\xbb\xbf")
    index_data = json.loads(index_path.read_text(encoding="utf-8"))
    indexed_names = {entry["name"] for entry in index_data["skills"]}
    assert indexed_names == EXTERNAL_BUILDER_SKILLS
    assert all(entry["source"] == "agents" for entry in index_data["skills"])


def test_factory_skills_are_self_contained_and_isolated_from_agents_dir():
    factory_dir = REPO_ROOT / "src" / "factory" / "skills"
    dirs = {p.name for p in factory_dir.iterdir() if p.is_dir()}
    assert dirs == FACTORY_RUNTIME_SKILLS

    index_path = factory_dir / "index.json"
    assert index_path.is_file()
    assert not index_path.read_bytes().startswith(b"\xef\xbb\xbf")
    assert count_file_tokens(index_path) <= 2500

    index_data = json.loads(index_path.read_text(encoding="utf-8"))
    indexed_names = {entry["name"] for entry in index_data["skills"]}
    assert indexed_names == FACTORY_RUNTIME_SKILLS
    assert all(entry["source"] == "factory" for entry in index_data["skills"])

    # bmad_loader padrão (sem index_path) carrega apenas skills da fábrica, nunca .agents/skills.
    all_factory = find_skills("", index_path=index_path, limit=25)
    assert {entry["name"] for entry in all_factory} == FACTORY_RUNTIME_SKILLS
    assert "dev-verify" not in {entry["name"] for entry in all_factory}
    assert skill_path("scout", index_path=index_path) == (factory_dir / "scout" / "SKILL.md").resolve()
    assert "SALVAR" in _load_scout_body(REPO_ROOT)


def test_office_soul_locks_self_build_mode_and_blocks_clips_studio():
    soul_path = REPO_ROOT / "config" / "office_soul.yaml"
    assert soul_path.is_file()
    assert not soul_path.read_bytes().startswith(b"\xef\xbb\xbf")
    soul = yaml.safe_load(soul_path.read_text(encoding="utf-8"))
    assert soul["mode"] == "self_build"
    assert soul["allow_sandbox_targets"] is False
    assert "clips-studio" in soul["blocked_sandbox_projects"]
    assert _load_office_soul(REPO_ROOT)["mode"] == "self_build"


@pytest.mark.asyncio
async def test_relay_skips_sandbox_clips_studio_in_self_build_mode(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("OFFICE_ALLOW_SANDBOX_TARGETS", raising=False)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "office_soul.yaml").write_text(
        "mode: self_build\nallow_sandbox_targets: false\nblocked_sandbox_projects:\n  - clips-studio\n",
        encoding="utf-8",
        newline="\n",
    )
    clips_src = tmp_path / "sandbox" / "clips-studio" / "src"
    clips_src.mkdir(parents=True)
    (clips_src / "contracts.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")

    result = await run_relay_cycle(
        repo_path=tmp_path,
        db_path=tmp_path / "factory.db",
        sandbox_root=tmp_path / "sandbox",
        step_pause_seconds=0.0,
        allow_live_study=False,
    )
    assert result["status"] == "idle"
    assert result["reason"] == "no_opportunity"


@pytest.mark.asyncio
async def test_guardrails_protect_factory_skills_and_office_soul(tmp_path: Path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "office_soul.yaml").write_text("mode: self_build\n", encoding="utf-8")
    (tmp_path / "src" / "factory" / "skills" / "scout").mkdir(parents=True)
    (tmp_path / "src" / "factory" / "skills" / "scout" / "SKILL.md").write_text("skill", encoding="utf-8")

    plugin = LocalGuardrailPlugin(tmp_path)
    for rel in ("config/office_soul.yaml", "src/factory/skills/scout/SKILL.md"):
        res = await plugin.before_tool_callback(
            tool=SimpleNamespace(name="write_file", description=""),
            tool_args={"path": rel, "content": "hacked"},
            tool_context=None,
        )
        assert res is not None and res["code"] == "INSTRUCTION_SURFACE_PROTECTED"
