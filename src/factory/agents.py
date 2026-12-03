"""Triagem, pesquisa e planejamento de código pelo LiteLLM."""

from google.adk.agents import LlmAgent
from google.adk.skills import load_skill_from_dir
from google.adk.tools.skill_toolset import SkillDiscoveryMode, SkillToolset
from google.adk.tools import load_memory

from .artifact_graph import fresh_context_options
from .bmad_loader import skill_path
from .llm import CODE_MODEL, FAST_MODEL, TRIAGE_MODEL, create_model
from .research import after_tool_callback
from .triage import build_triage_agent


def _skill_toolset(skill_dir_name: str) -> SkillToolset:
    skill_dir = skill_path(skill_dir_name).parent
    return SkillToolset(
        skills=[load_skill_from_dir(skill_dir)],
        discovery_mode=SkillDiscoveryMode.LAZY,
        tool_filter=["list_skills", "load_skill"],
    )


def build_estudioso_agent() -> LlmAgent:
    """Agente consultável que pesquisa aprendizados na memória persistente."""
    return LlmAgent(
        name="estudioso_agent",
        model=create_model(FAST_MODEL),
        instruction=(
            "Pesquise aprendizados anteriores com load_memory e relacione-os à tarefa, "
            "distinguindo evidências de hipóteses."
        ),
        tools=[load_memory],
        **fresh_context_options(),
    )


def build_revisor_agent() -> LlmAgent:
    """Agente revisor da Holding equipado com a skill evoluída holding-reviewer."""
    return LlmAgent(
        name="revisor_agent",
        model=create_model(FAST_MODEL),
        instruction=(
            "Carregue a skill holding-reviewer com load_skill e audite alterações "
            "verificando AGENTS.md, ADK 2.15.1, SQLite WAL e Windows 11."
        ),
        tools=[_skill_toolset("holding-reviewer")],
        **fresh_context_options(),
    )


def build_evolution_agent() -> LlmAgent:
    """Agente especialista em evolução de skills e holdouts da Holding."""
    return LlmAgent(
        name="evolution_agent",
        model=create_model(FAST_MODEL),
        instruction=(
            "Você é o especialista Evolution da Holding. Analise evoluções de skills, "
            "resultados de holdout, regressões e ganhos reais em português objetivo, "
            "consultando o estado do escritório e a memória apenas em modo leitura."
        ),
        **fresh_context_options(),
    )


def build_holding_squad(*, include_evolution: bool = False) -> dict[str, LlmAgent]:
    """Monta os agentes principais da Holding com suas skills evoluídas via SkillToolset."""
    squad: dict[str, LlmAgent] = {
        "triagem": LlmAgent(
            name="triagem_agent",
            model=create_model(TRIAGE_MODEL),
            instruction=(
                "Carregue a skill holding-triage com load_skill e classifique a tarefa "
                "com objetivo, escopo, restrições, critérios de aceite e combo de modelo."
            ),
            tools=[_skill_toolset("holding-triage")],
            **fresh_context_options(),
        ),
        "pesquisador": LlmAgent(
            name="pesquisador_agent",
            model=create_model(FAST_MODEL),
            instruction=(
                "Carregue a skill holding-research com load_skill e levante evidências "
                "citadas, hipóteses, lacunas e limites de escopo."
            ),
            after_tool_callback=after_tool_callback,
            tools=[_skill_toolset("holding-research")],
            **fresh_context_options(),
        ),
        "estudioso": build_estudioso_agent(),
        "coder": LlmAgent(
            name="coder_free_agent",
            model=create_model(CODE_MODEL),
            instruction=(
                "Carregue a skill holding-coder com load_skill e implemente código Python 3.13 "
                "seguro para Windows 11, Google ADK 2.15.1, SQLite WAL e pytest."
            ),
            tools=[_skill_toolset("holding-coder")],
            **fresh_context_options(),
        ),
        "revisor": build_revisor_agent(),
    }
    if include_evolution:
        squad["evolution"] = build_evolution_agent()
    return squad


def build_agents() -> tuple[LlmAgent, LlmAgent, LlmAgent]:
    triagem_agent = build_triage_agent(model=create_model(TRIAGE_MODEL))
    pesquisador_agent = LlmAgent(
        name="pesquisador_agent",
        model=create_model(FAST_MODEL),
        instruction=(
            "Carregue a skill holding-research com load_skill. Use as informações "
            "da tarefa e da triagem para levantar hipóteses e lacunas."
        ),
        after_tool_callback=after_tool_callback,
        tools=[_skill_toolset("holding-research")],
        **fresh_context_options(),
    )
    coder_free_agent = LlmAgent(
        name="coder_free_agent",
        model=create_model(CODE_MODEL),
        instruction=(
            "Proponha uma implementação e verificações para a tarefa aprovada "
            "com base na triagem e na pesquisa fornecidas. Se houver código executável, "
            "retorne somente JSON com path relativo e code. Caso contrário, responda em texto."
        ),
        **fresh_context_options(),
    )
    return triagem_agent, pesquisador_agent, coder_free_agent
