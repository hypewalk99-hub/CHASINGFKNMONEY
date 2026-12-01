"""Triagem, pesquisa e planejamento de código pelo LiteLLM."""

from pathlib import Path

from google.adk.agents import LlmAgent
from google.adk.skills import load_skill_from_dir
from google.adk.tools.skill_toolset import SkillDiscoveryMode, SkillToolset
from google.adk.tools import load_memory

from .llm import CODE_MODEL, FAST_MODEL, TRIAGE_MODEL, create_model
from .research import after_tool_callback
from .triage import build_triage_agent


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
    )


def build_agents() -> tuple[LlmAgent, LlmAgent, LlmAgent]:
    triagem_agent = build_triage_agent(model=create_model(TRIAGE_MODEL))
    research_dir = Path(__file__).resolve().parent / "skills" / "holding-research"
    pesquisador_agent = LlmAgent(
        name="pesquisador_agent",
        model=create_model(FAST_MODEL),
        instruction=(
            "Carregue a skill holding-research com load_skill. Use as informações "
            "da tarefa e da triagem para levantar hipóteses e lacunas."
        ),
        after_tool_callback=after_tool_callback,
        tools=[
            SkillToolset(
                skills=[load_skill_from_dir(research_dir)],
                discovery_mode=SkillDiscoveryMode.EAGER,
                tool_filter=["load_skill"],
            )
        ],
    )
    coder_free_agent = LlmAgent(
        name="coder_free_agent",
        model=create_model(CODE_MODEL),
        instruction=(
            "Proponha uma implementação e verificações para a tarefa aprovada "
            "com base na triagem e na pesquisa fornecidas. Se houver código executável, "
            "retorne somente JSON com path relativo e code. Caso contrário, responda em texto."
        ),
    )
    return triagem_agent, pesquisador_agent, coder_free_agent
