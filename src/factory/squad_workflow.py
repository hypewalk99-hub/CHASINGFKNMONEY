"""Dynamic Workflow ADK 2.15.1 colaborativo do Squad Principal da Holding.

Fluxo: triagem -> pesquisador (com memória FTS5) -> coder -> revisor (AST + pytest + revisão)
com loop de autocorreção limitado quando o revisor ou pytest encontrar bloqueios.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from pathlib import Path, PureWindowsPath
from typing import Any

from google.adk.agents.context import Context
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.apps import App
from google.adk.events.event import Event
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService, Session
from google.adk.workflow import RetryConfig, Workflow, node
from google.genai import types

from .artifact_graph import build_task_brief
from .benchmark_eval import (
    LlmCaller,
    _check_agents_md_ast,
    _extract_code_block,
    _extract_json_object,
    _run_code_harness,
    default_llm_caller,
)
from .external_study import ESTUDIOSO_USER_ID
from .guardrails import LocalGuardrailPlugin
from .llm import CODE_MODEL, FAST_MODEL, TRIAGE_MODEL
from .memory import SQLiteMemoryService
from .relay import (
    MAX_RELAY_TICKET_ATTEMPTS,
    _ensure_panel_approvals_table,
    _ensure_sandbox_project,
    _load_office_soul,
    _load_scout_body,
    _load_skill_body,
    _mirror_activity,
    _monitor_prompt,
    _parse_coder_bundle,
    _record_panel_approval_sync,
    _run_sandbox_verification,
    _safe_module_slug,
    _skill_needs_evolution,
    build_relay_app,
    run_relay_cycle,
)
from .state_gates import StateTransitionGuard
from .workflow import APP_NAME

__all__ = [
    "MAX_RELAY_TICKET_ATTEMPTS",
    "_ensure_panel_approvals_table",
    "_ensure_sandbox_project",
    "_load_office_soul",
    "_load_scout_body",
    "_load_skill_body",
    "_mirror_activity",
    "_monitor_prompt",
    "_parse_coder_bundle",
    "_record_panel_approval_sync",
    "_run_sandbox_verification",
    "_safe_module_slug",
    "_skill_needs_evolution",
    "build_relay_app",
    "build_squad_app",
    "run_relay_cycle",
    "run_squad_mission",
]


def build_squad_app(
    *,
    repo_path: Path,
    db_path: Path,
    task_prompt: str,
    verification_test: str | None = None,
    max_revisions: int = 2,
    caller: LlmCaller | None = None,
) -> App:
    """Monta o Dynamic Workflow colaborativo dos 4 papéis + memória FTS5 do Estudioso."""
    if max_revisions < 1:
        raise ValueError("max_revisions deve ser >= 1.")
    repo = Path(repo_path).resolve()
    db = Path(db_path).resolve()
    llm = caller if caller is not None else default_llm_caller
    locks_dir = db.parent / ".factory-locks"
    locks_dir.mkdir(parents=True, exist_ok=True)
    transition_guard = StateTransitionGuard(locks_dir / "state-transitions.jsonl")
    mission_ticket = hashlib.sha256(task_prompt.encode("utf-8")).hexdigest()[:24]

    triage_skill = _load_skill_body(repo, "holding-triage")
    research_skill = _load_skill_body(repo, "holding-research")
    coder_skill = _load_skill_body(repo, "holding-coder")
    reviewer_skill = _load_skill_body(repo, "holding-reviewer")

    @node(name="squad_triage", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def triage_node() -> dict[str, Any]:
        prompt = (
            "Retorne APENAS um JSON com: `objective` (str), `out_of_scope` (list[str]), "
            "`constraints` (list[str]), `acceptance_criteria` (list[str]), "
            "`target_files` (list[str] com caminhos relativos exatos, sem inventar arquivos), "
            "`risks` (list[str]), `model_alias` (str).\n"
            f"Pedido: {task_prompt}"
        )
        _monitor_prompt(TRIAGE_MODEL, prompt)
        raw = await asyncio.to_thread(llm, TRIAGE_MODEL, triage_skill, prompt)
        return _extract_json_object(raw) or {"objective": task_prompt, "raw": raw[:400]}

    @node(name="squad_research", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def research_node(node_input: dict[str, Any]) -> dict[str, Any]:
        recalled_texts: list[str] = []
        if db.is_file():
            mem = await SQLiteMemoryService(db).search_memory(
                app_name=APP_NAME, user_id=ESTUDIOSO_USER_ID, query=task_prompt
            )
            recalled_texts = [
                part.text
                for entry in mem.memories[:4]
                for part in (entry.content.parts or [])
                if part.text
            ]
        prompt = (
            f"Tarefa: {task_prompt}\n"
            f"Triagem: {json.dumps(node_input, ensure_ascii=False)}\n"
            f"Memórias externas do Estudioso ({len(recalled_texts)}):\n"
            + ("\n---\n".join(recalled_texts) if recalled_texts else "(nenhuma memória prévia)")
            + "\nEntregue recomendações verificáveis, riscos e limites de escopo para o Coder."
        )
        _monitor_prompt(FAST_MODEL, prompt)
        notes = await asyncio.to_thread(llm, FAST_MODEL, research_skill, prompt)
        return {"memories_recalled": len(recalled_texts), "research_notes": notes}

    @node(name="squad_coder", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def coder_node(node_input: dict[str, Any]) -> str:
        feedback = node_input.get("feedback") or ""
        previous_code = node_input.get("previous_code") or ""
        if feedback and previous_code:
            feedback_block = (
                f"\nCÓDIGO ANTERIOR QUE FALHOU NA REVISÃO:\n```python\n{previous_code}\n```\n"
                f"CORRIJA CIRURGICAMENTE ESTES BLOQUEIOS:\n{feedback}\n"
            )
        elif feedback:
            feedback_block = f"\nCORRIJA ESTES BLOQUEIOS DA REVISÃO ANTERIOR:\n{feedback}\n"
        else:
            feedback_block = ""
        triage = node_input["triage"]
        title = str(triage.get("objective") or task_prompt[:160])
        proposed_files = triage.get("target_files") or triage.get("files") or ()
        if isinstance(proposed_files, str):
            proposed_files = (proposed_files,)
        if not isinstance(proposed_files, (list, tuple)):
            proposed_files = ()
        target_files = []
        for value in proposed_files:
            if not isinstance(value, str) or not value.strip():
                continue
            path = Path(value.strip().replace("\\", "/"))
            if (path.is_absolute() or PureWindowsPath(value).drive
                    or ".." in path.parts):
                continue
            target_files.append(path.as_posix())
        proposed_criteria = triage.get("acceptance_criteria") or ()
        if isinstance(proposed_criteria, str):
            proposed_criteria = (proposed_criteria,)
        if not isinstance(proposed_criteria, (list, tuple)):
            proposed_criteria = ()
        acceptance_criteria = [item.strip() for item in proposed_criteria
                               if isinstance(item, str) and item.strip()]
        task_brief = build_task_brief(
            task_id=str(triage.get("task_id") or "squad-coder"),
            title=title,
            scope=task_prompt,
            files=target_files,
            acceptance_criteria=acceptance_criteria,
        )
        prompt = (
            f"{task_brief}\n"
            f"Triagem: {json.dumps(triage, ensure_ascii=False)}\n"
            f"Pesquisa: {node_input['research']['research_notes'][:1400]}\n"
            f"{feedback_block}"
            "Retorne APENAS um bloco ```python ... ``` com a implementação completa e limpa."
        )
        _monitor_prompt(CODE_MODEL, prompt)
        raw = await asyncio.to_thread(llm, CODE_MODEL, coder_skill, prompt)
        return _extract_code_block(raw, "python")

    @node(name="squad_reviewer", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def reviewer_node(node_input: dict[str, Any]) -> dict[str, Any]:
        code = str(node_input["code"])
        ast_violations = _check_agents_md_ast(code)
        pytest_ok = True
        pytest_detail = "sem harness externo"
        if verification_test is not None:
            pytest_ok, pytest_detail = await asyncio.to_thread(
                _run_code_harness, code, verification_test
            )

        prompt = (
            "Retorne APENAS um JSON com: `approved` (bool), `blocking_findings` (list[str]), "
            "`requires_pytest` (bool).\n"
            f"AST check determinístico: {ast_violations}\n"
            f"Resultado pytest: ok={pytest_ok} ({pytest_detail})\n"
            f"Código candidato:\n```python\n{code}\n```"
        )
        _monitor_prompt(FAST_MODEL, prompt)
        raw = await asyncio.to_thread(llm, FAST_MODEL, reviewer_skill, prompt)
        review = _extract_json_object(raw) or {
            "approved": False,
            "blocking_findings": ["Revisor não retornou JSON válido."],
            "requires_pytest": True,
        }
        blocking = list(review.get("blocking_findings") or [])
        for v in ast_violations:
            blocking.append(f"AST: {v}")
        if not pytest_ok:
            blocking.append(f"pytest: {pytest_detail}")
        approved = bool(review.get("approved") is True and not ast_violations and pytest_ok)
        return {
            "approved": approved,
            "ast_violations": ast_violations,
            "pytest_ok": pytest_ok,
            "pytest_detail": pytest_detail,
            "blocking_findings": blocking,
        }

    @node(name="squad_orchestrator", rerun_on_resume=True, retry_config=RetryConfig(max_attempts=1))
    async def orchestrate(ctx: Context) -> AsyncIterator[Event]:
        transition_guard.transition(mission_ticket, "queued", "triage")
        triage = await ctx.run_node(triage_node)
        transition_guard.transition(mission_ticket, "triage", "research")
        research = await ctx.run_node(research_node, node_input=triage)
        feedback = ""
        code = ""
        review: dict[str, Any] = {"approved": False, "blocking_findings": []}
        attempts = 0
        for attempt in range(1, max_revisions + 1):
            attempts = attempt
            transition_guard.transition(
                mission_ticket, "research" if attempt == 1 else "tests", "coder"
            )
            code = await ctx.run_node(
                coder_node,
                node_input={
                    "triage": triage,
                    "research": research,
                    "feedback": feedback,
                    "previous_code": code,
                },
            )
            transition_guard.transition(mission_ticket, "coder", "reviewer")
            review = await ctx.run_node(reviewer_node, node_input={"code": code})
            transition_guard.transition(mission_ticket, "reviewer", "tests")
            if review["approved"]:
                break
            feedback = "\n".join(f"- {item}" for item in review["blocking_findings"])
        definition_of_done = False
        if review["approved"]:
            definition_of_done = transition_guard.transition(
                mission_ticket,
                "tests",
                "done",
                gates={
                    "git_evidence": "DONE",
                    "tests": "PASSED" if verification_test is not None and review["pytest_ok"] else "",
                    "review": "APPROVED" if review["approved"] else "",
                    "secrets": "DONE",
                },
                repo_path=repo,
            ).allowed
            if not definition_of_done:
                review["approved"] = False
                review["blocking_findings"].append(
                    "DoD bloqueado: evidência Git, testes, revisão ou scanner de segredos pendente."
                )

        if review["approved"] and db.parent.exists():
            mission_key = hashlib.sha256(
                f"squad|{task_prompt}|{len(code)}".encode("utf-8")
            ).hexdigest()[:24]
            summary_note = (
                f"[Missão Squad Aprovada | tentativas={attempts}] "
                f"Objetivo: {triage.get('objective', task_prompt[:140])}\n"
                f"Resultado: pytest_ok={review['pytest_ok']} ({review['pytest_detail']}), "
                f"ast_violations=0, linhas={len(code.splitlines())}."
            )
            mem_session = Session(
                id=f"squad-{mission_key}",
                app_name=APP_NAME,
                user_id=ESTUDIOSO_USER_ID,
                events=[
                    Event(
                        id=f"squad-{mission_key}",
                        invocation_id=f"inv-{mission_key}",
                        author="squad_orchestrator",
                        content=types.Content(
                            role="model", parts=[types.Part(text=summary_note)]
                        ),
                    )
                ],
            )
            await SQLiteMemoryService(db).add_session_to_memory(mem_session)

        yield Event(
            output={
                "approved": review["approved"],
                "definition_of_done": definition_of_done,
                "attempts": attempts,
                "memories_recalled": research["memories_recalled"],
                "triage_model_alias": triage.get("model_alias"),
                "ast_violations": review["ast_violations"],
                "pytest_ok": review["pytest_ok"],
                "pytest_detail": review["pytest_detail"],
                "blocking_findings": review["blocking_findings"],
                "code_lines": len(code.splitlines()),
            }
        )

    return App(
        name="holding_squad_app",
        root_agent=Workflow(name="holding_squad_workflow", edges=[("START", orchestrate)]),
        plugins=[LocalGuardrailPlugin(repo)],
    )


async def run_squad_mission(
    *,
    repo_path: Path,
    db_path: Path,
    task_prompt: str,
    verification_test: str | None = None,
    max_revisions: int = 2,
    caller: LlmCaller | None = None,
) -> dict[str, Any]:
    app = build_squad_app(
        repo_path=repo_path,
        db_path=db_path,
        task_prompt=task_prompt,
        verification_test=verification_test,
        max_revisions=max_revisions,
        caller=caller,
    )
    sessions = InMemorySessionService()
    session = await sessions.create_session(app_name=app.name, user_id="holding-squad")
    result: dict[str, Any] | None = None
    async with Runner(app=app, session_service=sessions) as runner:
        async for event in runner.run_async(
            user_id="holding-squad",
            session_id=session.id,
            new_message=types.Content(role="user", parts=[types.Part(text=task_prompt)]),
            run_config=RunConfig(streaming_mode=StreamingMode.NONE),
        ):
            if isinstance(event.output, dict) and "approved" in event.output:
                result = event.output
    if result is None:
        raise RuntimeError("Workflow do Squad terminou sem resultado.")
    return result
