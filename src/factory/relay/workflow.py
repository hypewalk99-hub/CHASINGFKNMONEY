"""Workflow ADK 2.15.1 da esteira viva de revezamento."""

from __future__ import annotations

import asyncio
import hashlib
import os
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

from google.adk.agents.context import Context
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.apps import App
from google.adk.events.event import Event
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.workflow import RetryConfig, Workflow, node
from google.genai import types

from ..agent_memory import build_events_compaction_config
from ..benchmark_eval import LlmCaller, default_llm_caller
from ..estudioso import IterModelCall, SearchBackend, StudySource, TextFetcher
from ..guardrails import LocalGuardrailPlugin
from ..llm import CODE_MODEL, FAST_MODEL
from ..nightly_challenger import record_durable_lesson
from ..office_control import (
    get_office_control,
    normalize_target_key,
    record_target_outcome,
    resolve_effective_priorities,
)
from ..self_build import configured_max_pending_approvals, update_manual_panel_task_state
from ..state_gates import StateTransitionGuard
from ..telemetry_budget import model_usage_scope
from ..ticket_inbox import get_active_ticket, get_ticket
from .stages import (
    run_agent_proposal_stage,
    run_approval_stage,
    run_coder_stage,
    run_estudioso_stage,
    run_evolution_stage,
    run_new_skill_stage,
    run_research_stage,
    run_reviewer_stage,
    run_triage_stage,
)
from .support import (
    _RELAY_ERRORS,
    MAX_RELAY_TICKET_ATTEMPTS,
    RelayRuntime,
    _load_office_soul,
    _load_scout_body,
    _load_skill_body,
    _mirror_activity,
)


def build_relay_app(
    *,
    repo_path: Path,
    db_path: Path,
    sandbox_root: Path | None = None,
    max_returns: int = 2,
    max_ticket_attempts: int = MAX_RELAY_TICKET_ATTEMPTS,
    step_pause_seconds: float = 0.5,
    lock_ttl_seconds: float = 900.0,
    allow_live_study: bool = True,
    allow_sandbox_targets: bool | None = None,
    caller: LlmCaller | None = None,
    iter_model_call: IterModelCall | None = None,
    iter_search_backend: SearchBackend | None = None,
    iter_fetcher: TextFetcher | None = None,
    study_sources: Sequence[StudySource] | None = None,
) -> App:
    """Monta o Dynamic Workflow ADK 2.15.1 da esteira viva de revezamento."""
    if type(max_returns) is not int or max_returns < 1:
        raise ValueError("max_returns deve ser inteiro >= 1.")
    if type(max_ticket_attempts) is not int or max_ticket_attempts < 1:
        raise ValueError("max_ticket_attempts deve ser inteiro >= 1.")
    repo = Path(repo_path).resolve()
    db = Path(db_path).resolve()
    sandbox = Path(sandbox_root).resolve() if sandbox_root is not None else (repo / "sandbox")
    office_soul = _load_office_soul(repo)
    env_sandbox_opt_in = os.getenv("OFFICE_ALLOW_SANDBOX_TARGETS", "").strip().lower()
    if allow_sandbox_targets is not None:
        sandbox_targets_enabled = allow_sandbox_targets
    elif env_sandbox_opt_in in {"1", "true", "yes"}:
        sandbox_targets_enabled = True
    elif env_sandbox_opt_in in {"0", "false", "no"}:
        sandbox_targets_enabled = False
    else:
        sandbox_targets_enabled = bool(office_soul.get("allow_sandbox_targets", False))
    locks_dir = db.parent / ".factory-locks"
    locks_dir.mkdir(parents=True, exist_ok=True)
    office_ctrl = get_office_control(db, repo)
    effective_priorities = resolve_effective_priorities(office_soul, office_ctrl["focusMode"])
    rt = RelayRuntime(
        repo=repo,
        db=db,
        sandbox=sandbox,
        office_soul=office_soul,
        sandbox_targets_enabled=sandbox_targets_enabled,
        blocked_sandbox=tuple(str(x) for x in (office_soul.get("blocked_sandbox_projects") or ())),
        office_priorities=effective_priorities,
        max_pending_approvals=configured_max_pending_approvals(office_soul),
        llm=caller if caller is not None else default_llm_caller,
        transition_guard=StateTransitionGuard(locks_dir / "state-transitions.jsonl"),
        step_pause_seconds=step_pause_seconds,
        lock_ttl_seconds=lock_ttl_seconds,
        max_ticket_attempts=max_ticket_attempts,
        allow_live_study=allow_live_study,
        caller=caller,
        iter_model_call=iter_model_call,
        iter_search_backend=iter_search_backend,
        iter_fetcher=iter_fetcher,
        study_sources=study_sources,
        scout_skill=_load_scout_body(repo),
        triage_skill=_load_skill_body(repo, "holding-triage"),
        research_skill=_load_skill_body(repo, "holding-research"),
        coder_skill=_load_skill_body(repo, "holding-coder"),
        reviewer_skill=_load_skill_body(repo, "holding-reviewer"),
        agent_factory_skill=_load_skill_body(repo, "agent-factory"),
        max_parallel_tickets=max(1, min(3, int(office_ctrl.get("maxParallelTickets") or 1))),
    )

    @node(name="relay_estudioso", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def estudioso_node() -> dict[str, Any]:
        return await run_estudioso_stage(rt)

    @node(name="relay_triage", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def triage_node(node_input: dict[str, Any]) -> dict[str, Any]:
        return await run_triage_stage(rt, node_input)

    @node(name="relay_research", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def research_node(node_input: dict[str, Any]) -> dict[str, Any]:
        return await run_research_stage(rt, node_input)

    @node(name="relay_coder", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def coder_node(node_input: dict[str, Any]) -> dict[str, Any]:
        return await run_coder_stage(rt, node_input)

    @node(name="relay_new_skill", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def new_skill_node(node_input: dict[str, Any]) -> dict[str, Any]:
        return await run_new_skill_stage(rt, node_input)

    @node(name="relay_agent_proposal", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def agent_proposal_node(node_input: dict[str, Any]) -> dict[str, Any]:
        return await run_agent_proposal_stage(rt, node_input)

    @node(name="relay_evolution", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def evolution_node(node_input: dict[str, Any]) -> dict[str, Any]:
        return await run_evolution_stage(rt, node_input)

    @node(name="relay_reviewer", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def reviewer_node(node_input: dict[str, Any]) -> dict[str, Any]:
        return await run_reviewer_stage(rt, node_input)

    @node(name="relay_approval", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def approval_node(node_input: dict[str, Any]) -> dict[str, Any]:
        return await run_approval_stage(rt, node_input)

    @node(name="relay_orchestrator", rerun_on_resume=True, retry_config=RetryConfig(max_attempts=1))
    async def orchestrate(ctx: Context) -> AsyncIterator[Event]:
        step1 = await ctx.run_node(estudioso_node)
        if step1["status"] != "ready":
            payload_out: dict[str, Any] = {
                "status": step1["status"],
                "ticket_id": step1.get("ticket_id", ""),
                "approved": False,
            }
            if step1.get("reason"):
                payload_out["reason"] = step1["reason"]
            if "pending_approvals" in step1:
                payload_out["pending_approvals"] = step1["pending_approvals"]
            yield Event(output=payload_out)
            return

        ticket_id = step1["ticket_id"]
        opportunity = step1["opportunity"]
        title = str(opportunity.get("title") or ticket_id)
        with model_usage_scope(db, f"relay-{ticket_id}"):
            try:
                triage_out = await ctx.run_node(
                    triage_node,
                    node_input={"ticket_id": ticket_id, "opportunity": opportunity},
                )
                if not triage_out["proceed"]:
                    if opportunity.get("source_kind") == "manual_task" and opportunity.get("source_id"):
                        await asyncio.to_thread(
                            update_manual_panel_task_state, db, str(opportunity["source_id"]),
                            status="blocked", locked_by=None,
                            summary=f"Descartado na triagem: {triage_out['triage']['reason']}",
                        )
                    yield Event(output={
                        "status": "skipped",
                        "ticket_id": ticket_id,
                        "title": title,
                        "verdict": triage_out["triage"]["verdict"],
                        "approved": False,
                    })
                    return

                research_out = await ctx.run_node(
                    research_node,
                    node_input={
                        "ticket_id": ticket_id,
                        "opportunity": opportunity,
                        "triage": triage_out["triage"],
                    },
                )

                target_exec = research_out["target_exec"]
                returns_used = 0
                feedback = ""
                previous_code = ""
                candidate: dict[str, Any] = {}
                review: dict[str, Any] = {"approved": False, "blocking_findings": []}

                while True:
                    if target_exec == "evolution":
                        candidate = await ctx.run_node(
                            evolution_node,
                            node_input={
                                "ticket_id": ticket_id,
                                "opportunity": opportunity,
                                "triage": triage_out["triage"],
                            },
                        )
                        if candidate.get("saturated"):
                            sat_summary = f"Skill {candidate.get('skill_name')} já atingiu teto de qualidade ({candidate.get('baseline', 1.0):.0%}); pulada."
                            await rt.finish_ticket(
                                ticket_id, "evolution",
                                final_agent="arquivo", final_status="livre", stage="triagem_pular",
                                summary=sat_summary, ticket_title=title,
                                dedupe_key=f"{ticket_id}:97:evolution:saturated",
                            )
                            await asyncio.to_thread(_mirror_activity, db, "evolution", "livre", summary=sat_summary)
                            await asyncio.to_thread(_mirror_activity, db, "estudioso", "livre", summary=title)
                            if opportunity.get("source_kind") == "manual_task" and opportunity.get("source_id"):
                                await asyncio.to_thread(
                                    update_manual_panel_task_state, db, str(opportunity["source_id"]),
                                    status="done", locked_by=None, summary=sat_summary,
                                )
                            yield Event(output={
                                "status": "skipped",
                                "reason": "skill_saturated",
                                "ticket_id": ticket_id,
                                "title": title,
                                "approved": False,
                            })
                            return
                    elif target_exec == "new_skill":
                        if returns_used > 0:
                            await rt.desk_state(
                                "coder", "trabalhando", ticket_id=ticket_id, ticket_title=title,
                                stage="new_skill", summary=f"Ajustando nova skill ({returns_used}/{max_returns}).",
                                model_alias=CODE_MODEL,
                            )
                        candidate = await ctx.run_node(
                            new_skill_node,
                            node_input={
                                "ticket_id": ticket_id,
                                "opportunity": opportunity,
                                "triage": triage_out["triage"],
                                "research": research_out["research"],
                                "attempt": returns_used,
                                "feedback": feedback,
                            },
                        )
                    elif target_exec == "agent_proposal":
                        if returns_used > 0:
                            await rt.desk_state(
                                "coder", "trabalhando", ticket_id=ticket_id, ticket_title=title,
                                stage="agent_proposal", summary=f"Ajustando AgentSpec ({returns_used}/{max_returns}).",
                                model_alias=FAST_MODEL,
                            )
                        candidate = await ctx.run_node(
                            agent_proposal_node,
                            node_input={
                                "ticket_id": ticket_id,
                                "opportunity": opportunity,
                                "triage": triage_out["triage"],
                                "research": research_out["research"],
                                "attempt": returns_used,
                                "feedback": feedback,
                            },
                        )
                    else:
                        if returns_used > 0:
                            await rt.desk_state(
                                "coder", "trabalhando", ticket_id=ticket_id, ticket_title=title,
                                stage=target_exec, summary=f"Corrigindo devolução {returns_used}/{max_returns}.",
                                model_alias=CODE_MODEL,
                            )
                        candidate = await ctx.run_node(
                            coder_node,
                            node_input={
                                "ticket_id": ticket_id,
                                "opportunity": opportunity,
                                "triage": triage_out["triage"],
                                "research": research_out["research"],
                                "attempt": returns_used,
                                "feedback": feedback,
                                "previous_code": previous_code,
                            },
                        )
                        previous_code = str(candidate.get("code") or "")

                    review = await ctx.run_node(
                        reviewer_node,
                        node_input={"candidate": candidate},
                    )
                    if review["approved"]:
                        break

                    if target_exec in {"coder", "office_tool", "new_skill", "agent_proposal"} and returns_used < max_returns:
                        returns_used += 1
                        findings_text = "; ".join(review.get("blocking_findings") or ["Revisão solicitou ajustes."])
                        feedback = "\n".join(f"- {item}" for item in (review.get("blocking_findings") or []))
                        await rt.pause_step()
                        await rt.publish_handoff(
                            ticket_id, "revisor", "coder",
                            stage="coder_devolvido", status="devolvido",
                            summary=f"Devolvido ao Coder ({returns_used}/{max_returns}): {findings_text[:240]}",
                            expected_locked_by="revisor", ticket_title=title,
                            payload_update={"review_returns": returns_used},
                            attempt=returns_used,
                            dedupe_key=f"{ticket_id}:5:revisor:coder:{returns_used}",
                            model_alias=CODE_MODEL, from_status="livre",
                        )
                        continue

                    reason = "; ".join(review.get("blocking_findings") or ["Reprovado na revisão."])
                    target_key = normalize_target_key(
                        str(
                            opportunity.get("target_key")
                            or candidate.get("skill_name")
                            or candidate.get("module_name")
                            or triage_out["triage"].get("module_name")
                            or title
                        )
                    )
                    is_holdout_no_gain = (
                        target_exec == "evolution"
                        or "holdout" in reason.casefold()
                        or "ganho mínimo" in reason.casefold()
                    )
                    if not is_holdout_no_gain:
                        try:
                            reason_hash = hashlib.sha256(reason.encode("utf-8")).hexdigest()[:12]
                            await asyncio.to_thread(
                                record_durable_lesson,
                                db,
                                root_cause=f"Ticket {ticket_id} ({title}) reprovado após {returns_used} devoluções: {reason[:300]}",
                                fix_applied="Encerrado no Revisor para evitar loop infinito e liberar fila.",
                                preventive_rule="Validar AST, pytest e contrato do Revisor dentro de 2 devoluções.",
                                source="relay_reviewer",
                                dedupe_key=f"relay-fail:{target_key or ticket_id}:{reason_hash}",
                            )
                        except ValueError:
                            pass
                    if target_key:
                        await asyncio.to_thread(
                            record_target_outcome, db, target_key,
                            target_label=title, target_kind=target_exec, succeeded=False, reason=reason,
                        )
                    if opportunity.get("source_kind") == "manual_task" and opportunity.get("source_id"):
                        await asyncio.to_thread(
                            update_manual_panel_task_state, db, str(opportunity["source_id"]),
                            status="blocked", locked_by=None, summary=f"Reprovado na revisão: {reason[:240]}",
                        )
                    await rt.finish_ticket(
                        ticket_id, "revisor",
                        final_agent="arquivo", final_status="livre", stage="revisor_rejeitado",
                        summary=f"Reprovado após {returns_used} voltas: {reason[:240]}",
                        ticket_title=title,
                        dedupe_key=f"{ticket_id}:98:revisor:rejeitado",
                    )
                    await asyncio.to_thread(_mirror_activity, db, "revisor", "livre", summary=reason)
                    await asyncio.to_thread(_mirror_activity, db, "coder", "livre", summary=title)
                    yield Event(output={
                        "status": "rejected",
                        "ticket_id": ticket_id,
                        "title": title,
                        "returns_used": returns_used,
                        "blocking_findings": review.get("blocking_findings", []),
                        "approved": False,
                    })
                    return

                approval_out = await ctx.run_node(
                    approval_node,
                    node_input={
                        "ticket_id": ticket_id,
                        "opportunity": opportunity,
                        "candidate": candidate,
                        "review": review,
                        "research": research_out["research"],
                    },
                )
                yield Event(output={
                    "status": "awaiting_approval",
                    "ticket_id": ticket_id,
                    "title": title,
                    "route": candidate["route"],
                    "returns_used": returns_used,
                    "approval_id": approval_out["approval_id"],
                    "session_id": approval_out["session_id"],
                    "commit": approval_out["commit"],
                    "approved": True,
                })
            except _RELAY_ERRORS as err:
                active = await asyncio.to_thread(get_ticket, db, ticket_id)
                if active is not None and active.status == "locked":
                    owner = active.locked_by or "estudioso"
                    await rt.finish_ticket(
                        ticket_id, owner,
                        final_agent="arquivo", final_status="livre", stage="erro_controlado",
                        summary=f"Falha controlada ({type(err).__name__}); fila liberada.",
                        ticket_title=title,
                        dedupe_key=f"{ticket_id}:err:{type(err).__name__}",
                    )
                if rt.max_parallel_tickets == 1:
                    for desk in ("estudioso", "triagem", "pesquisador", "coder", "evolution", "revisor"):
                        await asyncio.to_thread(_mirror_activity, db, desk, "livre")
                if opportunity.get("source_kind") == "manual_task" and opportunity.get("source_id"):
                    await asyncio.to_thread(
                        update_manual_panel_task_state, db, str(opportunity["source_id"]),
                        status="blocked", locked_by=None, summary=f"Erro técnico na esteira: {type(err).__name__}",
                    )
                raise

    app_kwargs: dict[str, Any] = {
        "name": "holding_relay_app",
        "root_agent": Workflow(name="holding_relay_workflow", edges=[("START", orchestrate)]),
        "plugins": [LocalGuardrailPlugin(repo)],
    }
    compaction_cfg = build_events_compaction_config()
    if compaction_cfg is not None:
        app_kwargs["events_compaction_config"] = compaction_cfg
    return App(**app_kwargs)


async def run_relay_cycle(
    *,
    repo_path: Path,
    db_path: Path,
    sandbox_root: Path | None = None,
    max_returns: int = 2,
    max_ticket_attempts: int = MAX_RELAY_TICKET_ATTEMPTS,
    step_pause_seconds: float = 0.5,
    lock_ttl_seconds: float = 900.0,
    allow_live_study: bool = True,
    allow_sandbox_targets: bool | None = None,
    caller: LlmCaller | None = None,
    iter_model_call: IterModelCall | None = None,
    iter_search_backend: SearchBackend | None = None,
    iter_fetcher: TextFetcher | None = None,
    study_sources: Sequence[StudySource] | None = None,
) -> dict[str, Any]:
    """Executa 1 ciclo completo da esteira viva de revezamento até aprovação pendente ou conclusão."""
    app = build_relay_app(
        repo_path=repo_path,
        db_path=db_path,
        sandbox_root=sandbox_root,
        max_returns=max_returns,
        max_ticket_attempts=max_ticket_attempts,
        step_pause_seconds=step_pause_seconds,
        lock_ttl_seconds=lock_ttl_seconds,
        allow_live_study=allow_live_study,
        allow_sandbox_targets=allow_sandbox_targets,
        caller=caller,
        iter_model_call=iter_model_call,
        iter_search_backend=iter_search_backend,
        iter_fetcher=iter_fetcher,
        study_sources=study_sources,
    )
    sessions = InMemorySessionService()
    session = await sessions.create_session(app_name=app.name, user_id="holding-relay")
    result: dict[str, Any] | None = None
    async with Runner(app=app, session_service=sessions) as runner:
        async for event in runner.run_async(
            user_id="holding-relay",
            session_id=session.id,
            new_message=types.Content(role="user", parts=[types.Part(text="Executar ciclo da esteira")]),
            run_config=RunConfig(streaming_mode=StreamingMode.NONE),
        ):
            if isinstance(event.output, dict) and "status" in event.output:
                result = event.output
    if result is None:
        raise RuntimeError("Workflow do relay terminou sem resultado.")
    return result
