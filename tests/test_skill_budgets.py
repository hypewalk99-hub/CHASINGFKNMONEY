from __future__ import annotations

import asyncio
from pathlib import Path

from google.adk.agents.run_config import StreamingMode
from google.adk.models import BaseLlm, LlmResponse
from google.genai import types

from factory.agent_factory import AgentSpec, compile_ir, find_relevant_skills, load_factory_skill
from factory.agents import _skill_toolset
from factory.bmad_loader import (
    filter_compatible_mcp_tools,
    find_skills,
    render_skill,
)
from factory.tools.count_tokens import count_file_tokens, count_tokens
from google.adk.tools.skill_toolset import SkillDiscoveryMode


REPO_ROOT = Path(__file__).resolve().parents[1]


def _operational_skills() -> list[Path]:
    paths = sorted((REPO_ROOT / "src" / "factory" / "skills").rglob("SKILL.md"))
    for path in sorted((REPO_ROOT / ".agents" / "skills").rglob("SKILL.md")):
        name = path.parent.name
        if name.startswith("holding-") or name == "agent-factory" or name.startswith("dev-"):
            paths.append(path)
    return paths


def test_operational_skill_and_catalog_token_budgets():
    oversized = [(path, count_file_tokens(path)) for path in _operational_skills()
                 if count_file_tokens(path) > 1500]
    assert not oversized
    compact_files = [
        *REPO_ROOT.joinpath("src/factory/skills").rglob("*.compact.md"),
        *REPO_ROOT.joinpath(".agents/skills").rglob("*.compact.md"),
    ]
    assert all(count_file_tokens(path) <= 450 for path in compact_files)
    assert count_file_tokens(REPO_ROOT / ".agents/skills/index.json") <= 2500


def _write_skill(root: Path, name: str, body: str) -> Path:
    skill_dir = root / ".agents" / "skills" / name
    skill_dir.mkdir(parents=True)
    path = skill_dir / "SKILL.md"
    path.write_text(f"---\nname: {name}\ndescription: Skill para testes\n---\n\n{body}\n",
                    encoding="utf-8", newline="\n")
    return path


def test_find_skills_uses_missing_index_fallback_and_is_bounded(tmp_path):
    _write_skill(tmp_path, "demo-skill", "# Demo\nConteúdo específico.\n")
    index = tmp_path / ".agents" / "skills" / "index.json"
    results = find_skills("demo skill", index_path=index, limit=1)
    assert len(results) == 1
    assert results[0]["name"] == "demo-skill"
    assert results[0]["path"] == ".agents/skills/demo-skill/SKILL.md"
    assert find_skills("sem correspondência", index_path=index) == []


def test_render_skill_merges_only_allowed_customization_keys(tmp_path):
    skill = _write_skill(tmp_path, "demo-skill", "# Procedimento\nMantenha a evidência local.\n")
    customize = skill.parent / "customize.toml"
    customize.write_text(
        'persona = "Revisor objetivo"\nconstraints = ["Não mude escopo"]\n'
        'extra_rules = ["Cite arquivos"]\nmax_tokens = 200\nignored = "não renderizar"\n',
        encoding="utf-8", newline="\n",
    )
    rendered = render_skill("demo-skill", index_path=tmp_path / ".agents/skills/index.json")
    assert "Mantenha a evidência local." in rendered
    assert "Revisor objetivo" in rendered
    assert "Não mude escopo" in rendered
    assert "Cite arquivos" in rendered
    assert "não renderizar" not in rendered
    assert count_tokens(rendered) <= 200


def test_render_skill_compact_prefers_compact_file_and_enforces_budget(tmp_path):
    skill = _write_skill(tmp_path, "demo-skill", "Texto normal. " * 1500)
    (skill.parent / "demo-skill.compact.md").write_text(
        "Resumo compacto específico.\n", encoding="utf-8", newline="\n"
    )
    compact = render_skill("demo-skill", compact=True,
                           index_path=tmp_path / ".agents/skills/index.json")
    assert "Resumo compacto específico." in compact
    assert "Texto normal." not in compact
    assert count_tokens(compact) <= 450
    bounded = render_skill("demo-skill", compact=True, max_tokens=16,
                           index_path=tmp_path / ".agents/skills/index.json")
    assert count_tokens(bounded) <= 16


def test_render_skill_fallback_truncates_when_no_compact_variant_exists(tmp_path):
    _write_skill(tmp_path, "long-skill", "palavra " * 3000)
    rendered = render_skill("long-skill", compact=True,
                            index_path=tmp_path / ".agents/skills/index.json")
    assert rendered.startswith("palavra")
    assert count_tokens(rendered) <= 450


def test_filter_compatible_mcp_tools_rejects_invalid_or_unsupported_schemas():
    valid = {"name": "lookup", "inputSchema": {
        "type": "object", "properties": {"query": {"type": "string"}},
        "required": ["query"],
    }}
    invalid_type = {"name": "invalid_type", "inputSchema": {"type": ["object"]}}
    invalid_ref = {"name": "invalid_ref", "inputSchema": {
        "type": "object", "$ref": "#/definitions/Input",
    }}
    missing_schema = {"name": "missing"}
    unnamed = {"inputSchema": {"type": "object", "properties": {}}}
    assert filter_compatible_mcp_tools([valid, invalid_type, invalid_ref, missing_schema, unnamed]) == [valid]


class _OfflineModel(BaseLlm):
    async def generate_content_async(self, llm_request, stream=False):
        yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text="ok")]))


def test_agents_and_generated_agents_discover_skills_on_demand(tmp_path):
    toolset = _skill_toolset("holding-coder")
    assert toolset._discovery_mode is SkillDiscoveryMode.LAZY
    assert toolset.tool_filter == ["list_skills", "load_skill"]
    tools = asyncio.run(toolset.get_tools())
    assert {tool.name for tool in tools} == {"list_skills", "load_skill"}

    results = find_relevant_skills("holding coder")
    assert any(entry["name"] == "holding-coder" for entry in results)
    assert "# Codificação" in load_factory_skill("holding-coder")

    spec = AgentSpec(name="skill_helper", model_alias="holding-fast-free",
                     description="Busca orientação operacional local.",
                     instruction="Responda com base no pedido recebido.")
    app = compile_ir(spec, tmp_path, model_factory=lambda alias: _OfflineModel(model=alias))
    assert app.root_agent.model.model == "holding-fast-free"
    assert app.root_agent.edges
    invoke = app.root_agent.edges[0][1]._unwrapped_func
    compiled_agent = next(cell.cell_contents for cell in invoke.__closure__
                          if hasattr(cell.cell_contents, "tools"))
    assert {tool.__name__ for tool in compiled_agent.tools} == {
        "find_relevant_skills", "load_factory_skill",
    }
    assert compiled_agent.include_contents == "none"
