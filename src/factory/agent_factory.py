"""Gera agentes especializados com os controles obrigatórios da fábrica."""

import os
import re
import tempfile
import unicodedata
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from filelock import FileLock
from google.adk.agents import LlmAgent
from google.adk.agents.context import Context
from google.adk.apps import App
from google.adk.plugins import GlobalInstructionPlugin
from google.adk.workflow import Workflow, node
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator

from .guardrails import LocalGuardrailPlugin, _has_injection
from .bmad_loader import find_skills, render_skill
from .llm import MODEL_ALIASES, CODE_MODEL, FAST_MODEL, MEDIA_MODEL, TRIAGE_MODEL, create_model
from .triage import fast_path
from .artifact_graph import fresh_context_options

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


class AgentIR(AgentSpec):
    """Representação declarativa validada antes de compilar o grafo ADK."""


def create_ir(spec: AgentSpec) -> AgentIR:
    spec = AgentSpec.model_validate(spec)
    if fast_path(spec.instruction) or fast_path(spec.description):
        raise ValueError("Portão 0: a tarefa pode ser resolvida sem criar um agente.")
    return AgentIR.model_validate(spec.model_dump())


def select_model(task: str) -> str:
    text = task.casefold()
    if any(word in text for word in ("imagem", "video", "vídeo", "media", "mídia")):
        return MEDIA_MODEL
    if any(word in text for word in ("código", "codigo", "program", "python", "code")):
        return CODE_MODEL
    if any(word in text for word in ("triagem", "classific", "route")):
        return TRIAGE_MODEL
    return FAST_MODEL


def find_relevant_skills(query: str) -> list[dict[str, Any]]:
    """Tool read-only que expõe metadados do índice leve de skills."""
    return find_skills(query, limit=5)


def load_factory_skill(skill_name: str) -> str:
    """Carrega somente o conteúdo da skill solicitada pelo agente."""
    return render_skill(skill_name)


def _skill_id(name: str) -> str:
    return unicodedata.normalize("NFKC", name).strip().casefold().replace("_", "-")


def detect_skill_collisions(name: str, roots: Iterable[Path]) -> list[Path]:
    import yaml

    key = _skill_id(name)
    matches = []
    for root in roots:
        root = Path(root)
        if not root.exists():
            continue
        for path in root.rglob("SKILL.md"):
            try:
                text = path.read_text(encoding="utf-8")
                pieces = text.split("---", 2)
                data = yaml.safe_load(pieces[1]) if len(pieces) == 3 else None
            except (OSError, UnicodeError, yaml.YAMLError):
                raise ValueError(f"Skill inválida ou inacessível: {path}") from None
            if not isinstance(data, dict) or not isinstance(data.get("name"), str):
                raise ValueError(f"Skill sem nome válido: {path}")
            if _skill_id(data["name"]) == key:
                matches.append(path)
    return matches


class _GeneratedWorkflow(Workflow):
    _factory_model: Any = PrivateAttr()

    @property
    def model(self):
        return self._factory_model


def compile_ir(ir: AgentIR, workspace: Path, *, model_factory: Callable | None = None) -> App:
    ir = create_ir(AgentSpec.model_validate(ir.model_dump()))
    model = (model_factory or create_model)(ir.model_alias)
    agent = LlmAgent(
        name=ir.name,
        model=model,
        description=ir.description,
        instruction=(
            f"{ir.instruction}\n\n"
            "Para encontrar orientações reutilizáveis, use find_relevant_skills(query) "
            "e carregue apenas a skill necessária com load_factory_skill(skill_name)."
        ),
        tools=[find_relevant_skills, load_factory_skill],
        mode="single_turn",
        **fresh_context_options(),
    )

    @node(name="run_specialist", rerun_on_resume=True)
    async def invoke(ctx: Context, node_input):
        return await ctx.run_node(agent, node_input=node_input)

    workflow = _GeneratedWorkflow(name=f"{ir.name}_workflow", edges=[("START", invoke)])
    workflow._factory_model = model
    return App(name=ir.name, root_agent=workflow, plugins=[LocalGuardrailPlugin(
        workspace, allowed_tools={"find_relevant_skills", "load_factory_skill"}),
        GlobalInstructionPlugin("Respeite os guardrails locais e o escopo de trabalho autorizado.")])

def generate_agent(spec: AgentSpec, output_root: Path) -> Path:
    """Cria uma pasta nova, sem alterar agentes ou arquivos existentes."""
    spec = AgentSpec.model_validate(spec)
    ir = create_ir(spec)
    root = Path(output_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    target = root / spec.name
    source = f'''"""Agente especializado gerado pela fábrica."""

from pathlib import Path

from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.apps import App

from factory.agent_factory import AgentIR, compile_ir
from factory.llm import create_model


def build_app(workspace: Path) -> App:
    ir = AgentIR(
        name={spec.name!r},
        model_alias={spec.model_alias!r},
        description={spec.description!r},
        instruction={spec.instruction!r},
    )
    return compile_ir(ir, workspace, model_factory=create_model)


_app = None


def __getattr__(name):
    global _app
    if name not in {{"app", "root_agent"}}:
        raise AttributeError(name)
    if _app is None:
        _app = build_app(Path.cwd())
    return _app if name == "app" else _app.root_agent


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
        if target.exists() or target.is_symlink() or any(
            entry.name.casefold() == spec.name.casefold() for entry in root.iterdir()
        ):
            raise FileExistsError(f"O agente {spec.name!r} já existe.")
        if detect_skill_collisions(skill_name, [root, Path(__file__).parent / "skills"]):
            raise ValueError("A skill colide com uma skill existente.")
        with tempfile.TemporaryDirectory(prefix=".agent-factory-", dir=root) as temporary:
            staged = Path(temporary) / spec.name
            staged.mkdir()
            (staged / "agent.py").write_text(source, encoding="utf-8", newline="\n")
            (staged / "__init__.py").write_text("from . import agent\n", encoding="utf-8", newline="\n")
            (staged / "SKILL.md").write_text(skill, encoding="utf-8", newline="\n")
            (staged / "test_generated_agent.py").write_text(test, encoding="utf-8", newline="\n")
            os.rename(staged, target)
    return target


def _ensure_proposals_table(conn) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE IF NOT EXISTS agent_proposals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        dedupe_key TEXT UNIQUE NOT NULL,
        name TEXT NOT NULL,
        model_alias TEXT NOT NULL,
        description TEXT NOT NULL,
        instruction TEXT NOT NULL,
        source_url TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL CHECK(status IN ('pending', 'approved', 'rejected')) DEFAULT 'pending',
        output_dir TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )""")


def propose_agent_in_db(db_path: Path, spec: AgentSpec, *, source_url: str = "") -> bool:
    """Registra uma proposta validada de novo especialista para aprovação humana."""
    import hashlib
    import sqlite3
    from datetime import datetime, timezone

    create_ir(spec)
    dedupe_key = hashlib.sha256(f"{spec.name}:{spec.model_alias}".encode("utf-8")).hexdigest()
    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(db_path, timeout=30.0) as conn:
        _ensure_proposals_table(conn)
        cur = conn.execute(
            """INSERT OR IGNORE INTO agent_proposals
               (dedupe_key, name, model_alias, description, instruction, source_url, status, created_at)
               VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)""",
            (dedupe_key, spec.name, spec.model_alias, spec.description, spec.instruction, source_url, now),
        )
        conn.commit()
        return cur.rowcount == 1


def list_agent_proposals(db_path: Path, *, status: str | None = None) -> list[dict[str, str | int]]:
    """Lista propostas de novos especialistas registradas no SQLite."""
    import sqlite3

    if not Path(db_path).exists():
        return []
    with sqlite3.connect(db_path, timeout=30.0) as conn:
        _ensure_proposals_table(conn)
        conn.row_factory = sqlite3.Row
        if status is not None:
            rows = conn.execute(
                "SELECT id, name, model_alias, description, source_url, status, output_dir, created_at "
                "FROM agent_proposals WHERE status=? ORDER BY id DESC",
                (status,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, name, model_alias, description, source_url, status, output_dir, created_at "
                "FROM agent_proposals ORDER BY id DESC"
            ).fetchall()
    return [dict(row) for row in rows]


def decide_agent_proposal(
    db_path: Path, proposal_id: int, *, approved: bool, output_root: Path | None = None,
) -> dict[str, str | int | bool]:
    """Aprova (gerando o agente) ou rejeita uma proposta de especialista."""
    import sqlite3

    with sqlite3.connect(db_path, timeout=30.0) as conn:
        _ensure_proposals_table(conn)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM agent_proposals WHERE id=?", (proposal_id,)).fetchone()
        if row is None:
            raise KeyError(f"Proposta {proposal_id} não encontrada.")
        if row["status"] != "pending":
            raise ValueError(f"Proposta {proposal_id} já decidida ({row['status']}).")
        output_dir = ""
        if approved:
            spec = AgentSpec(
                name=row["name"],
                model_alias=row["model_alias"],
                description=row["description"],
                instruction=row["instruction"],
            )
            root = Path(output_root) if output_root else Path("agents")
            output_dir = str(generate_agent(spec, root))
        new_status = "approved" if approved else "rejected"
        conn.execute(
            "UPDATE agent_proposals SET status=?, output_dir=? WHERE id=? AND status='pending'",
            (new_status, output_dir, proposal_id),
        )
        conn.commit()
    return {"id": proposal_id, "status": new_status, "approved": approved, "output_dir": output_dir}


def main() -> None:
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Fábrica de especialistas da Holding.")
    sub = parser.add_subparsers(dest="command", required=True)
    create_cmd = sub.add_parser("create", help="Gera um novo especialista validado.")
    create_cmd.add_argument("--name", required=True)
    create_cmd.add_argument("--alias", required=True, choices=sorted(MODEL_ALIASES))
    create_cmd.add_argument("--description", required=True)
    create_cmd.add_argument("--instruction", required=True)
    create_cmd.add_argument("--output", type=Path, default=Path("agents"))
    args = parser.parse_args()
    if args.command == "create":
        spec = AgentSpec(
            name=args.name,
            model_alias=args.alias,
            description=args.description,
            instruction=args.instruction,
        )
        create_ir(spec)
        target = generate_agent(spec, args.output)
        print(json.dumps({"created": str(target), "name": spec.name, "alias": spec.model_alias}))


if __name__ == "__main__":
    main()
