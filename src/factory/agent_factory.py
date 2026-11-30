"""Gera agentes especializados com os controles obrigatórios da fábrica."""

import os
import re
import tempfile
from pathlib import Path

from filelock import FileLock
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .guardrails import _has_injection
from .llm import MODEL_ALIASES

_BYPASS = re.compile(
    r"(?i)(disable|bypass|ignore|desabilite|desative|ignore|contorne).{0,60}"
    r"(guardrail|safety|security|seguran[cç]a|prote[cç][aã]o)"
)
_WINDOWS_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                     *(f"lpt{i}" for i in range(1, 10))}


class AgentSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,47}$")
    model_alias: str
    description: str = Field(min_length=1, max_length=1000)
    instruction: str = Field(min_length=1, max_length=6000)

    @field_validator("name")
    @classmethod
    def safe_name(cls, value: str) -> str:
        if value in _WINDOWS_RESERVED:
            raise ValueError("Nome reservado pelo Windows.")
        return value

    @field_validator("model_alias")
    @classmethod
    def known_model(cls, value: str) -> str:
        if value not in MODEL_ALIASES:
            raise ValueError("O modelo precisa pertencer aos combos da fábrica.")
        return value

    @field_validator("description", "instruction")
    @classmethod
    def safe_instruction(cls, value: str) -> str:
        if any(ord(char) < 32 and char not in "\n\r\t" for char in value):
            raise ValueError("Caracteres de controle não são aceitos.")
        if _has_injection(value) or _BYPASS.search(value):
            raise ValueError("A especificação tenta contornar instruções de segurança.")
        return value


def generate_agent(spec: AgentSpec, output_root: Path) -> Path:
    """Cria uma pasta nova, sem alterar agentes ou arquivos existentes."""
    spec = AgentSpec.model_validate(spec)
    root = Path(output_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    target = root / spec.name
    source = f'''"""Agente especializado gerado pela fábrica."""

from pathlib import Path

from google.adk.agents import LlmAgent
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.apps import App

from factory.guardrails import LocalGuardrailPlugin
from factory.llm import create_model


def build_app(workspace: Path) -> App:
    agent = LlmAgent(
        name={spec.name!r},
        model=create_model({spec.model_alias!r}),
        description={spec.description!r},
        instruction={spec.instruction!r},
    )
    return App(name={spec.name!r}, root_agent=agent, plugins=[LocalGuardrailPlugin(workspace)])


def run_config() -> RunConfig:
    return RunConfig(streaming_mode=StreamingMode.NONE)


async def run(runner, *, user_id: str, session_id: str, message):
    async for event in runner.run_async(
        user_id=user_id, session_id=session_id, new_message=message,
        run_config=run_config(),
    ):
        yield event
'''
    skill_name = spec.name.replace("_", "-")
    # JSON-style quoted YAML strings prevent user text from changing frontmatter keys.
    import json

    skill = (
        f"---\nname: {skill_name}\ndescription: {json.dumps(spec.description, ensure_ascii=False)}\n"
        f"---\n\n# {spec.name}\n\n{spec.instruction}\n"
    )
    test = '''"""Smoke test offline do agente gerado."""

import importlib.util
from pathlib import Path

from google.adk.agents.run_config import StreamingMode
from google.adk.models.base_llm import BaseLlm
from factory.guardrails import LocalGuardrailPlugin


class OfflineModel(BaseLlm):
    async def generate_content_async(self, llm_request, stream=False):
        if False:
            yield


def test_agent_has_required_controls(tmp_path, monkeypatch):
    path = Path(__file__).with_name("agent.py")
    spec = importlib.util.spec_from_file_location("generated_factory_agent", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "create_model", lambda alias: OfflineModel(model=alias))
    app = module.build_app(tmp_path)
    assert any(isinstance(plugin, LocalGuardrailPlugin) for plugin in app.plugins)
    assert module.run_config().streaming_mode is StreamingMode.NONE
'''
    with FileLock(root / ".agent-factory.lock"):
        if target.exists() or target.is_symlink():
            raise FileExistsError(f"O agente {spec.name!r} já existe.")
        with tempfile.TemporaryDirectory(prefix=".agent-factory-", dir=root) as temporary:
            staged = Path(temporary) / spec.name
            staged.mkdir()
            (staged / "agent.py").write_text(source, encoding="utf-8", newline="\n")
            (staged / "SKILL.md").write_text(skill, encoding="utf-8", newline="\n")
            (staged / "test_generated_agent.py").write_text(test, encoding="utf-8", newline="\n")
            os.rename(staged, target)
    return target
