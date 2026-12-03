"""Execução LLM real por mesa via LiteLLM (:4000) com fallback determinístico offline."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from google.adk.apps import App
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from .agent_memory import (
    build_agent_memory_tools,
    remember_fact,
    render_core_memory_prompt,
)
from .agents import build_holding_squad
from .governance_gate import process_pending_revisor_reviews
from .guardrails import LocalGuardrailPlugin
from .jobs.holding_lab_job import SKILL_ORDER
from .llm import DEFAULT_LITELLM_BASE_URL
from .memory import SQLiteMemoryService
from .office_control import is_target_quarantined
from .panel.common import _read_db, _tables
from .secrets_scanner import mask_secrets
from .security_gate import run_security_gate
from .security_sandbox import run_isolated_python
from .skill_evolver import SkillEvalCase, evaluate_skill_cases
from .team_roster import (
    TEAM_ROSTER,
    build_team_collaboration_tools,
    propose_office_idea,
)
from .telemetry_budget import CircuitOpenError, model_usage_scope

logger = logging.getLogger(__name__)
SATURATION_THRESHOLD = 0.97
_TRACKED_TOOL_NAMES = frozenset(
    {
        "remember_fact",
        "propose_office_idea",
        "delegate_to_teammate",
        "memory_insert",
        "memory_replace",
        "memory_rethink",
    }
)


def offline_desk_fallback(
    db_path: Path,
    office_root: Path,
    sandbox_root: Path,
    canon: str,
    claimed: dict[str, Any] | None,
) -> dict[str, Any]:
    """Fallback determinístico 0-LLM quando proxy/chave LiteLLM não está disponível."""
    if claimed is not None and claimed.get("kind") == "task":
        # Tarefa real delegada ou do CEO precisa de LLM/executor real; evita falso 'done'.
        return {
            "outputText": f"Vou executar '{claimed.get('taskTitle', '')}' assim que o proxy LiteLLM responder.",
            "evidence": {},
            "novelty": False,
            "productType": "task_delivery",
            "title": str(claimed.get("taskTitle") or ""),
            "summary": "",
            "filesChanged": [],
        }

    if canon == "estudioso":
        radar_count = 0
        if db_path.is_file():
            with _read_db(db_path) as conn:
                if "radar_notes" in _tables(conn):
                    row = conn.execute("SELECT COUNT(*) FROM radar_notes").fetchone()
                    radar_count = int(row[0] or 0) if row is not None else 0
        idea_res = propose_office_idea(
            db_path,
            "estudioso",
            "melhoria_escritorio",
            "Consolidar radar semanal em trilhas práticas",
            f"Transformar notas acumuladas ({radar_count}) em alvos priorizados sem repetição.",
            effort="baixo",
        )
        created = bool(idea_res.get("ok"))
        return {
            "outputText": "Ideia consolidada no Mural." if created else "Nenhuma novidade nova no radar.",
            "evidence": {"ideas_created": 1 if created else 0},
            "novelty": created,
            "productType": "office_idea",
            "title": "Consolidar radar semanal em trilhas práticas",
            "summary": f"Ideia proposta a partir de {radar_count} nota(s) de radar.",
            "filesChanged": [],
        }

    if canon == "pesquisador":
        topic = ""
        if db_path.is_file():
            with _read_db(db_path) as conn:
                if "office_ideas" in _tables(conn):
                    row = conn.execute(
                        "SELECT title, benefit FROM office_ideas WHERE status='pending' ORDER BY id DESC LIMIT 1"
                    ).fetchone()
                    if row is not None:
                        topic = f"{row['title']} — {row['benefit']}"
        if topic:
            fact_key = f"pesquisador_brief:{hashlib.sha256(topic.encode('utf-8')).hexdigest()[:12]}"
            remember_fact(
                db_path,
                f"Dossiê preliminar verificado para: {topic[:260]}",
                scope="pesquisador",
                trust_level="internal_tool",
                fact_key=fact_key,
                source="living_team_pesquisador",
            )
            return {
                "outputText": f"Dossiê registrado para {topic[:120]}.",
                "evidence": {"facts_saved": 1},
                "novelty": True,
                "productType": "research_dossier",
                "title": topic[:140],
                "summary": "Dossiê preliminar registrado na memória verificada.",
                "filesChanged": [],
            }
        return {"outputText": "Sem ideias pendentes novas.", "evidence": {}, "novelty": False}

    if canon == "coder":
        probe = run_isolated_python("result = sum([1, 2, 3])\nresult")
        return {
            "outputText": "Sandbox Monty pronto; nenhuma encomenda pendente." if probe.get("ok") else "",
            "evidence": {},
            "novelty": False,
        }

    if canon == "revisor":
        rev = process_pending_revisor_reviews(db_path, office_root, sandbox_root)
        candidates = list(sandbox_root.glob("**/*.py"))[:8] if sandbox_root.is_dir() else []
        if candidates:
            report = run_security_gate(candidates, target_dir=sandbox_root)
            status = str(report.get("status") or "passed")
            findings = list(report.get("blockingFindings") or [])
            if status == "blocked" and findings:
                return {
                    "outputText": f"Revisor bloqueou {len(candidates)} arquivo(s): {findings[0]}",
                    "evidence": {"tool_calls": 1 + rev["processed"], "files_changed": len(candidates)},
                    "novelty": True,
                    "productType": "audit_report",
                    "title": f"Auditoria Security Gate ({len(candidates)} arquivo(s))",
                    "summary": f"Achado bloqueante detectado: {str(findings[0])[:180]}",
                    "reviewState": "needs_changes",
                    "nextOwner": "coder",
                    "filesChanged": [
                        str(p.relative_to(office_root))
                        for p in candidates
                        if p.is_relative_to(office_root)
                    ],
                }
        if rev["processed"] > 0:
            summary = (
                f"Revisor Aegis processou {rev['processed']} item(ns): "
                f"{rev['approved']} aprovado(s), {rev['rejected']} devolvido(s), "
                f"{rev['cardsTransitioned']} card(s) atualizado(s)."
            )
            return {
                "outputText": summary,
                "evidence": {"tool_calls": rev["processed"]},
                "novelty": True,
                "productType": "audit_report",
                "title": "Revisão Aegis da fila pendente",
                "summary": summary,
                "reviewState": "none",
                "nextOwner": "revisor",
                "filesChanged": [],
            }
        return {"outputText": "Nenhuma revisão pendente ou novidade crítica no sandbox.", "evidence": {}, "novelty": False}

    if canon == "evolution":
        for candidate in SKILL_ORDER:
            if is_target_quarantined(db_path, candidate):
                continue
            skill_path = office_root / "src" / "factory" / "skills" / candidate / "SKILL.md"
            if skill_path.is_file():
                cases = [
                    SkillEvalCase(
                        case_id="utf8_contract",
                        required_terms=[candidate.split("-")[0]],
                        forbidden_terms=["except Exception:"],
                        min_chars=40,
                    )
                ]
                report = evaluate_skill_cases(skill_path.read_text(encoding="utf-8", errors="replace"), cases)
                if report.score < SATURATION_THRESHOLD:
                    return {
                        "outputText": f"Skill {candidate} avaliada com score {report.score:.2f}.",
                        "evidence": {},
                        "novelty": False,
                    }
        return {"outputText": "Skills avaliadas; nenhuma mutação necessária.", "evidence": {}, "novelty": False}

    return {"outputText": "Fila de triagem verificada sem novidades.", "evidence": {}, "novelty": False}


async def _proxy_reachable(base_url: str) -> bool:
    parsed = urlparse(base_url)
    root_url = f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else "http://127.0.0.1:4000"
    try:
        async with httpx.AsyncClient(timeout=1.5) as client:
            resp = await client.get(f"{root_url}/health/liveness")
            return resp.status_code < 500
    except (httpx.HTTPError, OSError, ValueError):
        return False


def create_living_desk_runner(
    app: App,
    db_path: Path,
    session_service: InMemorySessionService,
) -> Runner:
    """Instancia o Runner da Equipe Viva com `SQLiteMemoryService` conectado."""
    return Runner(
        app=app,
        session_service=session_service,
        memory_service=SQLiteMemoryService(db_path),
    )


async def default_llm_desk_executor(ctx: dict[str, Any]) -> dict[str, Any]:
    """Executa tarefa da mesa com LLM real via LiteLLM `:4000`, com fallback limpo offline."""
    db_path: Path = ctx["dbPath"]
    office_root: Path = ctx["officeRoot"]
    sandbox_root: Path = ctx["sandboxRoot"]
    canon: str = ctx["agentName"]
    claimed: dict[str, Any] | None = ctx.get("claimed")
    run_id: str = ctx["runId"]

    if canon == "revisor" and claimed is None:
        rev = await asyncio.to_thread(process_pending_revisor_reviews, db_path, office_root, sandbox_root)
        if rev["processed"] > 0:
            summary = (
                f"Revisor Aegis processou {rev['processed']} item(ns): "
                f"{rev['approved']} aprovado(s), {rev['rejected']} devolvido(s), "
                f"{rev['cardsTransitioned']} card(s) atualizado(s)."
            )
            return {
                "outputText": summary,
                "evidence": {"tool_calls": rev["processed"]},
                "novelty": True,
                "productType": "audit_report",
                "title": "Revisão Aegis da fila pendente",
                "summary": summary,
                "reviewState": "none",
                "nextOwner": "revisor",
                "filesChanged": [],
            }

    running_pytest = "PYTEST_CURRENT_TEST" in os.environ
    api_key = (os.getenv("LITELLM_API_KEY") or "").strip()
    base_url = (os.getenv("LITELLM_BASE_URL") or DEFAULT_LITELLM_BASE_URL).strip()
    if running_pytest or not api_key or not await _proxy_reachable(base_url):
        return await asyncio.to_thread(offline_desk_fallback, db_path, office_root, sandbox_root, canon, claimed)

    squad = build_holding_squad(include_evolution=True)
    base_agent = squad.get(canon)
    if base_agent is None:
        return await asyncio.to_thread(offline_desk_fallback, db_path, office_root, sandbox_root, canon, claimed)

    counts = {"tool_calls": 0, "facts_saved": 0, "ideas_created": 0, "work_products_created": 0}
    raw_tools = [
        *list(getattr(base_agent, "tools", None) or []),
        *build_agent_memory_tools(db_path, canon, include_surgical=True),
        *build_team_collaboration_tools(db_path, canon),
    ]
    counted_tools = []
    allowed = {
        "list_skills",
        "load_skill",
        "load_memory",
        "update_my_core_memory",
        "memory_replace",
        "memory_insert",
        "memory_rethink",
        "remember_fact",
        "delegate_to_teammate",
        "propose_office_idea",
    }
    for fn in raw_tools:
        if callable(fn) and getattr(fn, "__name__", None) in _TRACKED_TOOL_NAMES:
            name = fn.__name__

            def _wrapped(*args, _f=fn, _n=name, **kwargs):
                res = _f(*args, **kwargs)
                counts["tool_calls"] += 1
                if isinstance(res, dict):
                    if _n == "remember_fact" and res.get("stored"):
                        counts["facts_saved"] += 1
                    elif _n == "propose_office_idea" and res.get("ok"):
                        counts["ideas_created"] += 1
                return res

            _wrapped.__name__ = name
            _wrapped.__doc__ = fn.__doc__
            counted_tools.append(_wrapped)
        else:
            counted_tools.append(fn)

    roster = TEAM_ROSTER[canon]
    task_prompt = (
        f"Execute a tarefa atribuída:\nTítulo: {claimed['taskTitle']}\nDetalhes: {claimed['taskDescription']}"
        if claimed is not None
        else f"Sua missão autônoma: {roster['autonomousMission']}. "
        "Se identificar melhoria concreta para o escritório ou sistema, registre com `propose_office_idea` ou "
        "salve um fato útil com `remember_fact`. Se não houver novidade real, diga apenas 'Sem novidades'."
    )
    mem_prompt = await asyncio.to_thread(render_core_memory_prompt, db_path, canon)
    agent = base_agent.model_copy(
        update={
            "instruction": f"{base_agent.instruction}\n\n{mem_prompt}\n\nResponda de forma concisa em português.",
            "tools": counted_tools,
            "include_contents": "default",
        }
    )
    app = App(name="living-team", root_agent=agent, plugins=[LocalGuardrailPlugin(office_root, allowed_tools=allowed)])
    sessions = InMemorySessionService()
    session_id = f"living-{canon}-{run_id}"
    await sessions.create_session(app_name="living-team", user_id="office", session_id=session_id)
    runner = create_living_desk_runner(app, db_path, sessions)
    msg = types.Content(role="user", parts=[types.Part.from_text(text=task_prompt)])

    chunks: list[str] = []
    try:
        with model_usage_scope(db_path, f"living:{canon}:{run_id}"):
            async for ev in runner.run_async(user_id="office", session_id=session_id, new_message=msg):
                content = getattr(ev, "content", None)
                for part in (getattr(content, "parts", None) or []):
                    txt = getattr(part, "text", None)
                    if isinstance(txt, str) and txt.strip():
                        chunks.append(txt.strip())
                    fc = getattr(part, "function_call", None)
                    if fc is not None and getattr(fc, "name", None) not in _TRACKED_TOOL_NAMES:
                        counts["tool_calls"] += 1
    except (OSError, ValueError, RuntimeError, TimeoutError, CircuitOpenError) as err:
        logger.warning("Execução LLM da mesa %s falhou (%s); usando fallback seguro.", canon, type(err).__name__)
        return await asyncio.to_thread(offline_desk_fallback, db_path, office_root, sandbox_root, canon, claimed)

    output = "\n".join(chunks).strip()
    no_novelty_flag = "sem novidades" in output.casefold() and sum(counts.values()) == 0
    return {
        "outputText": output,
        "evidence": counts,
        "novelty": not no_novelty_flag,
        "productType": "task_delivery" if claimed is not None else "autonomous_output",
        "title": str(claimed["taskTitle"]) if claimed is not None else f"Entrega · {roster['displayName']}",
        "summary": mask_secrets(" ".join(output.split()))[:220],
        "filesChanged": [],
    }
