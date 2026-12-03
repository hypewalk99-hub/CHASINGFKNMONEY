"""Implementações assíncronas das 9 etapas da esteira relay."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ..agent_memory import render_core_memory_prompt
from ..artifact_graph import build_task_brief
from ..benchmark_eval import SKILL_TARGETS, _extract_json_object
from ..db import initialize_db
from ..estudioso import run_iter_research
from ..evolution import run_evolution
from ..external_study import ESTUDIOSO_USER_ID
from ..jobs.holding_lab_job import SKILL_ORDER, build_skill_job
from ..llm import CODE_MODEL, FAST_MODEL, TRIAGE_MODEL
from ..memory import SQLiteMemoryService
from ..nightly_challenger import record_durable_lesson
from ..reviewer import review_diff
from ..runner import run_task
from ..secrets_scanner import scan_text
from ..security_gate import run_security_gate
from ..self_build import (
    consult_promoted_specialists,
    count_pending_approvals,
    dequeue_manual_panel_task,
    effective_skill_content_and_hash,
    normalize_skill_slug,
    overlay_root,
    search_external_knowledge,
    stage_agent_proposal,
    stage_new_skill,
    update_manual_panel_task_state,
)
from ..ticket_inbox import (
    checkout_single_active,
    enqueue_and_checkout_active,
    list_active_tickets,
    reclaim_stale_locks,
)
from ..workflow import APP_NAME
from .sandbox_coder import (
    _commit_sandbox_files,
    _ensure_sandbox_project,
    _git_sandbox,
    _parse_coder_bundle,
    _verify_sandbox_candidate_sync,
    _write_and_verify_sandbox,
)
from .support import (
    _RELAY_ERRORS,
    RelayRuntime,
    _build_approval_payload,
    _build_triage_data,
    _discover_opportunity,
    _fetch_research_url,
    _load_local_research_context,
    _mirror_activity,
    _monitor_prompt,
    _parse_iter_model_response,
    _record_panel_approval_sync,
    _record_relay_memory,
    _skill_needs_evolution,
    _url_already_delivered_in_relay,
)

logger = logging.getLogger(__name__)


async def _handoff_estudioso_to_triage(
    rt: RelayRuntime,
    ticket_id: str,
    title: str,
    desk_summary: str,
    handoff_summary: str,
) -> None:
    try:
        await rt.desk_state(
            "estudioso", "trabalhando", ticket_id=ticket_id, ticket_title=title,
            stage="estudioso", summary=desk_summary, model_alias=FAST_MODEL,
        )
        await rt.pause_step()
        await rt.publish_handoff(
            ticket_id, "estudioso", "triagem", stage="triagem", status="trabalhando",
            summary=handoff_summary, expected_locked_by="estudioso", ticket_title=title,
            dedupe_key=f"{ticket_id}:1:estudioso:triagem",
            model_alias=TRIAGE_MODEL, from_status="livre",
        )
    except _RELAY_ERRORS as err:
        await rt.finish_ticket(
            ticket_id, "estudioso", final_agent="arquivo", final_status="livre",
            stage="erro_controlado",
            summary=f"Falha no encaminhamento ({type(err).__name__}); fila liberada.",
            ticket_title=title, dedupe_key=f"{ticket_id}:err:estudioso:{type(err).__name__}",
        )
        raise


async def run_estudioso_stage(rt: RelayRuntime) -> dict[str, Any]:
    await initialize_db(rt.db)
    await asyncio.to_thread(reclaim_stale_locks, rt.db, ttl_seconds=rt.lock_ttl_seconds)
    active_list = await asyncio.to_thread(list_active_tickets, rt.db)
    if len(active_list) >= rt.max_parallel_tickets:
        return {"status": "busy", "ticket_id": active_list[0].id}

    queued = await asyncio.to_thread(
        checkout_single_active,
        rt.db,
        "estudioso",
        ttl_seconds=rt.lock_ttl_seconds,
        max_parallel=rt.max_parallel_tickets,
    )
    if queued is not None:
        payload = queued.payload if isinstance(queued.payload, dict) else {"title": str(queued.payload)}
        title = str(payload.get("title") or queued.id)
        if queued.attempts > rt.max_ticket_attempts:
            try:
                await asyncio.to_thread(
                    record_durable_lesson, rt.db,
                    root_cause=f"Ticket {queued.id} ({title}) atingiu {queued.attempts} tentativas sem concluir.",
                    fix_applied="Aposentado pelo disjuntor de tentativas máximas para liberar a esteira.",
                    preventive_rule="Limitar reexecuções automáticas de tickets presos a MAX_RELAY_TICKET_ATTEMPTS.",
                    source="relay_circuit_breaker", dedupe_key=f"relay-max-attempts:{queued.id}",
                )
            except ValueError:
                pass
            await rt.finish_ticket(
                queued.id, "estudioso", final_agent="arquivo", final_status="livre",
                stage="erro_controlado", summary=f"Encerrado após {queued.attempts} tentativas sem conclusão.",
                ticket_title=title, dedupe_key=f"{queued.id}:err:max_attempts",
            )
            await rt.desk_state("estudioso", "livre", stage="erro_controlado", summary=title)
            return {"status": "rejected", "ticket_id": queued.id, "reason": "max_attempts_exceeded"}
        await _handoff_estudioso_to_triage(
            rt, queued.id, title,
            f"Retomando oportunidade da fila: {title}",
            f"Oportunidade encaminhada para triagem scout: {title}",
        )
        return {"status": "ready", "ticket_id": queued.id, "opportunity": payload}

    manual_opp = await asyncio.to_thread(dequeue_manual_panel_task, rt.db)
    if manual_opp is None:
        pending_count = await asyncio.to_thread(count_pending_approvals, rt.db)
        if pending_count >= rt.max_pending_approvals:
            await rt.desk_state(
                "estudioso", "livre", stage="estudioso",
                summary=f"Fila de aprovação atingiu o limite ({pending_count}/{rt.max_pending_approvals}); aguardando decisão humana.",
            )
            return {
                "status": "awaiting_human_queue",
                "reason": "max_pending_approvals",
                "pending_approvals": pending_count,
            }

    await rt.desk_state(
        "estudioso", "trabalhando", stage="estudioso",
        summary="Auto-analisando a fábrica, fila manual e radar de evolução.",
        model_alias=FAST_MODEL,
    )

    opportunity = await _discover_opportunity(rt, manual_opp)
    if opportunity is None:
        await rt.desk_state("estudioso", "livre", stage="estudioso", summary="Nenhuma oportunidade nova disponível.")
        return {"status": "idle", "reason": "no_opportunity"}

    ticket_id = f"t-{hashlib.sha256(opportunity['dedupe_key'].encode('utf-8')).hexdigest()[:12]}"
    ticket, locked = await asyncio.to_thread(
        enqueue_and_checkout_active, rt.db, opportunity, "estudioso",
        ticket_id=ticket_id, dedupe_key=opportunity["dedupe_key"],
        ttl_seconds=rt.lock_ttl_seconds, max_parallel=rt.max_parallel_tickets,
    )
    if ticket is None or not locked:
        await rt.desk_state("estudioso", "livre", stage="estudioso", summary="Outro ticket já está ativo.")
        return {"status": "busy", "ticket_id": ticket.id if ticket else ""}

    title = str(opportunity.get("title") or ticket.id)
    await _handoff_estudioso_to_triage(
        rt, ticket.id, title,
        f"Oportunidade garimpada: {title}",
        f"Bastão passado para Triagem (scout): {title}",
    )
    return {"status": "ready", "ticket_id": ticket.id, "opportunity": opportunity}


async def run_triage_stage(rt: RelayRuntime, node_input: dict[str, Any]) -> dict[str, Any]:
    ticket_id = node_input["ticket_id"]
    opp = node_input["opportunity"]
    title = str(opp.get("title") or ticket_id)
    evidence_url = str(opp.get("evidence_url") or "")
    dup_in_memory = bool(
        evidence_url and await asyncio.to_thread(_url_already_delivered_in_relay, rt.db, evidence_url)
    )
    recalled = await SQLiteMemoryService(rt.db).search_memory(
        app_name=APP_NAME, user_id=ESTUDIOSO_USER_ID, query=title,
    )
    hints = [
        part.text[:220]
        for entry in recalled.memories[:3]
        for part in (entry.content.parts or [])
        if part.text
    ]
    evolvable_skill, baseline = await asyncio.to_thread(_skill_needs_evolution, rt.db)
    if evolvable_skill is None and opp.get("skill_name") in SKILL_TARGETS:
        evolvable_skill = str(opp["skill_name"])
    core_mem = await asyncio.to_thread(render_core_memory_prompt, rt.db, "triagem")
    prompt = (
        "Retorne APENAS um JSON com: `verdict` ('SALVAR' | 'PULAR' | 'SÓ REFERÊNCIA'), "
        "`route` ('coder' | 'office_tool' | 'evolution' | 'new_skill' | 'agent_proposal'), "
        "`objective` (str), `module_name` (snake_case str), "
        "`out_of_scope` (list[str]), `constraints` (list[str]), "
        "`acceptance_criteria` (list[str]), `risks` (list[str]), `reason` (str).\n"
        f"{core_mem}\n"
        f"Prioridades self_build: {list(rt.office_priorities)}\n"
        f"Regra Scout: {rt.scout_skill[:900]}\n"
        f"Oportunidade: {json.dumps(opp, ensure_ascii=False)}\n"
        f"Já implementado no relay anteriormente: {dup_in_memory}\n"
        f"Skill candidata para evolution (<0.97 ou auto-auditoria): {evolvable_skill} (baseline={baseline})\n"
        f"Memórias relacionadas: {json.dumps(hints, ensure_ascii=False)}"
    )
    _monitor_prompt(TRIAGE_MODEL, prompt)
    raw = await asyncio.to_thread(rt.llm, TRIAGE_MODEL, rt.triage_skill, prompt)
    parsed = _extract_json_object(raw) or {}
    verdict, triage_data = _build_triage_data(
        opp, parsed, title, dup_in_memory=dup_in_memory, evolvable_skill=evolvable_skill,
    )
    await rt.pause_step()
    if verdict == "PULAR":
        await rt.finish_ticket(
            ticket_id, "triagem", final_agent="arquivo", final_status="livre",
            stage="triagem_pular", summary=f"Scout descartou (PULAR): {triage_data['reason']}",
            ticket_title=title, payload_update={"triage": triage_data},
            dedupe_key=f"{ticket_id}:2:triagem:pular",
        )
        await asyncio.to_thread(_mirror_activity, rt.db, "triagem", "livre", summary=f"PULAR: {title}")
        return {"proceed": False, "triage": triage_data}

    await rt.publish_handoff(
        ticket_id, "triagem", "pesquisador", stage="pesquisador", status="trabalhando",
        summary=f"Scout={verdict} -> Pesquisador (IterResearch) para rota {triage_data['route']}.",
        expected_locked_by="triagem", ticket_title=title,
        payload_update={"triage": triage_data},
        dedupe_key=f"{ticket_id}:2:triagem:pesquisador",
        model_alias=FAST_MODEL, from_status="livre",
    )
    return {"proceed": True, "triage": triage_data}


async def _handoff_to_reviewer(
    rt: RelayRuntime,
    ticket_id: str,
    from_agent: str,
    title: str,
    summary: str,
    dedupe_key: str,
    *,
    attempt: int = 0,
) -> None:
    await rt.pause_step()
    await rt.publish_handoff(
        ticket_id, from_agent, "revisor", stage="revisor", status="trabalhando",
        summary=summary, expected_locked_by=from_agent, ticket_title=title,
        attempt=attempt, dedupe_key=dedupe_key,
        model_alias=FAST_MODEL, from_status="aguardando_revisao",
    )


async def run_research_stage(rt: RelayRuntime, node_input: dict[str, Any]) -> dict[str, Any]:
    ticket_id = node_input["ticket_id"]
    opp = node_input["opportunity"]
    triage = node_input["triage"]
    title = str(opp.get("title") or ticket_id)
    topic = str(triage.get("objective") or title)[:220]
    seed_urls = [u for u in (opp.get("seed_urls") or []) if isinstance(u, str) and u.startswith(("http://", "https://"))]

    async def _relay_iter_model(alias: str, prompt: str) -> dict[str, Any]:
        if rt.iter_model_call is not None:
            return await rt.iter_model_call(alias, prompt)
        raw = await asyncio.to_thread(rt.llm, alias, rt.research_skill, prompt)
        return _parse_iter_model_response(prompt, raw, title, topic, seed_urls)

    async def _active_search(query_str: str, limit_count: int) -> list[str]:
        if not rt.allow_live_study:
            return []
        return await search_external_knowledge(query_str, limit_count, db_path=rt.db)

    async def _safe_fetch(url: str) -> str:
        if rt.iter_fetcher is not None:
            return await rt.iter_fetcher(url)
        return await _fetch_research_url(url, str(opp.get("problem", title)))

    if not seed_urls and rt.allow_live_study and opp.get("search_query"):
        seed_urls = await _active_search(str(opp["search_query"]), 2)

    has_custom_research = any(
        cb is not None for cb in (rt.iter_model_call, rt.iter_search_backend, rt.iter_fetcher)
    )
    all_known, cached_sources, local_synthesis = await asyncio.to_thread(
        _load_local_research_context, rt.db, title=title,
        problem=str(opp.get("problem") or title), seed_urls=seed_urls,
    )
    recalled = await SQLiteMemoryService(rt.db).search_memory(
        app_name=APP_NAME, user_id=ESTUDIOSO_USER_ID, query=title,
    )
    mem_hints = [
        part.text[:200]
        for entry in recalled.memories[:2]
        for part in (entry.content.parts or [])
        if part.text
    ]
    specialist_hints = await asyncio.to_thread(consult_promoted_specialists, rt.repo, rt.db, topic)
    if not has_custom_research and all_known:
        hint_suffix = f"\nMemórias relacionadas: {'; '.join(mem_hints)}" if mem_hints else ""
        spec_suffix = f"\nEspecialistas internos: {'; '.join(specialist_hints)}" if specialist_hints else ""
        research_data = {
            "synthesis": f"{local_synthesis}{hint_suffix}{spec_suffix}"[:1500],
            "sources": cached_sources,
            "specialists_consulted": specialist_hints,
            "rounds_completed": 0,
            "facts_count": len(cached_sources) + len(mem_hints) + len(specialist_hints),
        }
    else:
        try:
            iter_result = await run_iter_research(
                rt.db, topic, seed_urls=seed_urls, breadth=2, depth=2, max_parallel_fetches=2,
                model_call=_relay_iter_model, search_backend=rt.iter_search_backend or _active_search,
                fetcher=_safe_fetch,
            )
            synthesis = iter_result.synthesis
            lowered = (synthesis or "").lower()
            if not synthesis or "descartado na triagem scout" in lowered or "não há fatos verificados" in lowered:
                synthesis = local_synthesis
            if specialist_hints:
                synthesis = f"{synthesis}\nEspecialistas internos: {'; '.join(specialist_hints)}"
            research_data = {
                "synthesis": synthesis[:1500],
                "sources": list(iter_result.sources or cached_sources),
                "specialists_consulted": specialist_hints,
                "rounds_completed": iter_result.rounds_completed,
                "facts_count": len(iter_result.distilled_facts) + len(specialist_hints),
            }
        except _RELAY_ERRORS as err:
            logger.warning("IterResearch usou resumo contextual após falha (%s).", type(err).__name__)
            research_data = {
                "synthesis": local_synthesis[:1200],
                "sources": cached_sources,
                "specialists_consulted": specialist_hints,
                "rounds_completed": 0,
                "facts_count": len(specialist_hints),
            }

    chosen_route = str(triage.get("route") or "coder")
    target_exec = chosen_route if chosen_route in {"evolution", "new_skill", "agent_proposal", "office_tool"} else "coder"
    desk_owner = "evolution" if target_exec == "evolution" else "coder"
    target_alias = FAST_MODEL if target_exec in {"evolution", "agent_proposal"} else CODE_MODEL
    await rt.pause_step()
    await rt.publish_handoff(
        ticket_id, "pesquisador", desk_owner, stage=target_exec, status="trabalhando",
        summary=f"IterResearch concluído ({research_data['facts_count']} fatos) -> {target_exec}.",
        expected_locked_by="pesquisador", ticket_title=title,
        payload_update={"research": research_data},
        dedupe_key=f"{ticket_id}:3:pesquisador:{target_exec}",
        model_alias=target_alias, from_status="livre",
    )
    return {"target_exec": target_exec, "research": research_data}


async def run_coder_stage(rt: RelayRuntime, node_input: dict[str, Any]) -> dict[str, Any]:
    ticket_id = node_input["ticket_id"]
    opp = node_input["opportunity"]
    triage = node_input["triage"]
    research = node_input["research"]
    attempt = int(node_input["attempt"])
    feedback = str(node_input.get("feedback") or "")
    previous_code = str(node_input.get("previous_code") or "")
    title = str(opp.get("title") or ticket_id)
    default_module = str(triage.get("module_name") or "relay_solution")

    project_dir = await asyncio.to_thread(_ensure_sandbox_project, rt.sandbox, ticket_id, title)
    branch = await asyncio.to_thread(_git_sandbox, project_dir, "branch", "--show-current")

    feedback_block = ""
    if feedback:
        feedback_block = (
            f"\nCÓDIGO ANTERIOR QUE FALHOU NA REVISÃO:\n```python\n{previous_code}\n```\n"
            f"CORRIJA CIRURGICAMENTE ESTES BLOQUEIOS:\n{feedback}\n"
        )
    task_brief = build_task_brief(
        task_id=ticket_id, title=title,
        scope=str(triage.get("objective") or opp.get("problem") or title),
        files=[f"{default_module}.py", f"test_{default_module}.py"],
        acceptance_criteria=list(triage.get("acceptance_criteria") or ["pytest EXIT 0"]),
    )
    prompt = (
        "Retorne APENAS um JSON válido com as chaves `module_name` (str snake_case), "
        "`code` (str com módulo Python 3.13 autocontido usando stdlib/SQLite WAL quando aplicável) "
        "e `test_code` (str com testes pytest usando tmp_path que importam o módulo diretamente, ex: "
        f"`from {default_module} import ...`).\n"
        "Mantenha `code` objetivo (até ~90 linhas) e 2-4 testes curtos em `test_code` para evitar truncamento do JSON.\n"
        "Regras rígidas: nunca use `except Exception:`, `except BaseException:`, `except:`, "
        "`SequentialAgent`, `session.events.append`, `cuda` ou tabelas SQLite iniciadas por `sqlite_`.\n"
        f"{task_brief}\n"
        f"Pesquisa: {str(research.get('synthesis') or '')[:1200]}\n"
        f"{feedback_block}"
    )
    _monitor_prompt(CODE_MODEL, prompt)
    raw = await asyncio.to_thread(rt.llm, CODE_MODEL, rt.coder_skill, prompt)
    module_name, code, test_code = _parse_coder_bundle(raw, default_module)
    if module_name != default_module and module_name not in test_code and default_module in test_code:
        module_name = default_module

    module_file, test_file, pytest_ok, pytest_detail = await asyncio.to_thread(
        _write_and_verify_sandbox, project_dir, module_name, code, test_code,
    )
    await _handoff_to_reviewer(
        rt, ticket_id, "coder", title,
        f"Coder tent. {attempt + 1} enviou {module_file.name} para revisão ({pytest_detail}).",
        f"{ticket_id}:4:coder:{attempt}:revisor", attempt=attempt,
    )
    effective_route = "office_tool" if triage.get("route") == "office_tool" else "coder"
    before_content = ""
    for base in (overlay_root(rt.repo) / "tools", rt.repo / "src" / "factory" / "tools"):
        candidate_prev = base / f"{module_name}.py"
        if candidate_prev.is_file():
            before_content = candidate_prev.read_text(encoding="utf-8", errors="replace")
            break
    return {
        "route": effective_route,
        "project_dir": str(project_dir),
        "branch": branch,
        "module_name": module_name,
        "module_file": str(module_file),
        "test_file": str(test_file),
        "code": code,
        "test_code": test_code,
        "before_content": before_content,
        "pytest_ok": pytest_ok,
        "pytest_detail": pytest_detail,
    }


async def run_new_skill_stage(rt: RelayRuntime, node_input: dict[str, Any]) -> dict[str, Any]:
    ticket_id = node_input["ticket_id"]
    opp = node_input["opportunity"]
    triage = node_input["triage"]
    research = node_input["research"]
    attempt = int(node_input["attempt"])
    feedback = str(node_input.get("feedback") or "")
    title = str(opp.get("title") or ticket_id)
    desired_slug = normalize_skill_slug(
        str(triage.get("skill_name") or opp.get("proposed_skill_name") or triage.get("module_name") or "office-custom-skill")
    )
    project_dir = await asyncio.to_thread(_ensure_sandbox_project, rt.sandbox, ticket_id, title)
    feedback_block = f"\nCORRIJA ESTES BLOQUEIOS ANTERIORES:\n{feedback}\n" if feedback else ""
    prompt = (
        "Retorne APENAS um JSON válido com as chaves `skill_name` (kebab-case), "
        "`description` (str até 200 chars), `body` (markdown conciso com 3-5 regras operacionais práticas, "
        "100..2000 chars, sem bypass/segredos) e `compact_body` (resumo em 3 linhas para fallback 4B).\n"
        f"Skill alvo: {desired_slug}\n"
        f"Objetivo: {triage.get('objective') or opp.get('problem') or title}\n"
        f"Pesquisa: {str(research.get('synthesis') or '')[:1000]}\n"
        f"{feedback_block}"
    )
    _monitor_prompt(CODE_MODEL, prompt)
    raw = await asyncio.to_thread(rt.llm, CODE_MODEL, rt.coder_skill, prompt)
    parsed = _extract_json_object(raw) or {}
    try:
        staged = await asyncio.to_thread(
            stage_new_skill, project_dir, rt.repo,
            skill_name=str(parsed.get("skill_name") or desired_slug),
            description=str(parsed.get("description") or opp.get("proposed_skill_description") or title),
            body=str(parsed.get("body") or ""),
            compact_body=str(parsed.get("compact_body") or ""),
        )
    except ValueError as err:
        staged = {
            "route": "new_skill",
            "skill_name": desired_slug,
            "description": str(opp.get("proposed_skill_description") or title),
            "skill_file": "",
            "compact_file": "",
            "skill_content": "",
            "compact_content": "",
            "pytest_ok": False,
            "pytest_detail": f"Validação de skill falhou: {err}",
        }
    await _handoff_to_reviewer(
        rt, ticket_id, "coder", title,
        f"Nova skill {staged['skill_name']} enviada para revisão ({staged['pytest_detail']}).",
        f"{ticket_id}:4:new_skill:{attempt}:revisor", attempt=attempt,
    )
    return {**staged, "project_dir": str(project_dir)}


async def run_agent_proposal_stage(rt: RelayRuntime, node_input: dict[str, Any]) -> dict[str, Any]:
    ticket_id = node_input["ticket_id"]
    opp = node_input["opportunity"]
    triage = node_input["triage"]
    research = node_input["research"]
    attempt = int(node_input["attempt"])
    feedback = str(node_input.get("feedback") or "")
    title = str(opp.get("title") or ticket_id)
    desired_name = str(triage.get("proposed_agent_name") or opp.get("proposed_agent_name") or triage.get("module_name") or "especialista_holding")
    desired_alias = str(triage.get("proposed_agent_alias") or opp.get("proposed_agent_alias") or FAST_MODEL)
    project_dir = await asyncio.to_thread(_ensure_sandbox_project, rt.sandbox, ticket_id, title)
    feedback_block = f"\nCORRIJA ESTES BLOQUEIOS ANTERIORES:\n{feedback}\n" if feedback else ""
    prompt = (
        "Retorne APENAS um JSON válido com as chaves `name` (snake_case a-z0-9_), "
        "`model_alias` ('holding-triage-free' | 'holding-fast-free' | 'holding-code-free' | 'holding-media-free'), "
        "`description` (1 frase clara do papel do especialista) e `instruction` (regras objetivas, entradas/saídas "
        "e limites estritos respeitando guardrails, sem mencionar comandos fast_path isolados como pytest puro).\n"
        f"Especialista sugerido: {desired_name} (alias={desired_alias})\n"
        f"Objetivo: {triage.get('objective') or opp.get('problem') or title}\n"
        f"Pesquisa: {str(research.get('synthesis') or '')[:1000]}\n"
        f"{feedback_block}"
    )
    _monitor_prompt(FAST_MODEL, prompt)
    raw = await asyncio.to_thread(rt.llm, FAST_MODEL, rt.agent_factory_skill, prompt)
    parsed = _extract_json_object(raw) or {}
    try:
        staged = await asyncio.to_thread(
            stage_agent_proposal, project_dir, rt.repo, rt.db,
            name=str(parsed.get("name") or desired_name),
            model_alias=str(parsed.get("model_alias") or desired_alias),
            description=str(parsed.get("description") or opp.get("proposed_agent_description") or title),
            instruction=str(parsed.get("instruction") or opp.get("proposed_agent_instruction") or ""),
        )
    except ValueError as err:
        staged = {
            "route": "agent_proposal",
            "agent_spec": {},
            "generated_dir": "",
            "pytest_ok": False,
            "pytest_detail": f"Validação AgentSpec falhou: {err}",
        }
    await _handoff_to_reviewer(
        rt, ticket_id, "coder", title,
        f"Proposta de especialista enviada para revisão ({staged['pytest_detail']}).",
        f"{ticket_id}:4:agent_proposal:{attempt}:revisor", attempt=attempt,
    )
    return {**staged, "project_dir": str(project_dir)}


async def run_evolution_stage(rt: RelayRuntime, node_input: dict[str, Any]) -> dict[str, Any]:
    ticket_id = node_input["ticket_id"]
    opp = node_input["opportunity"]
    triage = node_input["triage"]
    title = str(opp.get("title") or ticket_id)
    raw_skill = str(triage.get("skill_name") or SKILL_ORDER[0])
    skill_name = raw_skill if raw_skill in SKILL_TARGETS else SKILL_ORDER[0]
    structured_client = None
    if rt.caller is not None:
        caller_fn = rt.caller

        def _caller_structured(schema: Any, prompt_text: str) -> Any:
            raw_json = caller_fn(FAST_MODEL, "Retorne apenas JSON válido.", prompt_text)
            obj = _extract_json_object(raw_json)
            return schema.model_validate(obj if obj is not None else json.loads(raw_json))

        structured_client = _caller_structured
    before_content, _ = await asyncio.to_thread(effective_skill_content_and_hash, rt.repo, skill_name)
    job = build_skill_job(
        skill_name, rt.repo, db_path=rt.db,
        structured_client=structured_client, benchmark_caller=rt.caller, max_attempts=1,
    )
    evo = await asyncio.to_thread(
        run_evolution, job.repo_path, job.skill_path, job.executor, job.analyst, job.mutator, job.holdout,
        max_attempts=1, min_delta=0.03, max_growth=0.25, min_overlap=0.80, db_path=rt.db,
        apply_overlay=True, saturation_threshold=0.97,
    )
    if evo.saturated:
        return {
            "route": "evolution",
            "skill_name": skill_name,
            "before_content": before_content,
            "skill_content": "",
            "saturated": True,
            "accepted": False,
            "branch": None,
            "baseline": evo.baseline,
            "candidate": evo.baseline,
            "pytest_ok": False,
            "pytest_detail": f"saturada ({evo.baseline:.3f} >= 0.97)",
        }
    evolved_content = ""
    if evo.accepted and evo.branch:
        try:
            evolved_content = await asyncio.to_thread(
                _git_sandbox, rt.repo, "show", f"{evo.branch}:{job.skill_path.as_posix()}",
            )
        except RuntimeError:
            evolved_content = ""
    await _handoff_to_reviewer(
        rt, ticket_id, "evolution", title,
        f"Evolution avaliou {skill_name} (accepted={evo.accepted}, branch={evo.branch}).",
        f"{ticket_id}:4:evolution:revisor",
    )
    return {
        "route": "evolution",
        "skill_name": skill_name,
        "before_content": before_content,
        "skill_content": evolved_content,
        "saturated": False,
        "accepted": evo.accepted,
        "branch": evo.branch,
        "baseline": evo.baseline,
        "candidate": evo.candidate,
        "pytest_ok": evo.accepted,
        "pytest_detail": f"holdout {evo.baseline:.3f} -> {evo.candidate}",
    }


async def _llm_review(
    rt: RelayRuntime,
    prompt: str,
    *,
    invalid_fallback: dict[str, Any],
    extra_blocking: Sequence[str],
    gate_ok: bool,
    pytest_ok: bool,
    pytest_detail: str,
    ok_summary: str,
) -> dict[str, Any]:
    _monitor_prompt(FAST_MODEL, prompt)
    raw = await asyncio.to_thread(rt.llm, FAST_MODEL, rt.reviewer_skill, prompt)
    rev = _extract_json_object(raw) or dict(invalid_fallback)
    blocking = [str(x) for x in (rev.get("blocking_findings") or []) if str(x).strip()]
    blocking.extend(extra_blocking)
    approved = bool(rev.get("approved") is True and gate_ok)
    return {
        "approved": approved,
        "blocking_findings": blocking,
        "requires_pytest": True,
        "pytest_ok": pytest_ok,
        "pytest_detail": pytest_detail,
        "summary": str(rev.get("summary") or (ok_summary if approved else "; ".join(blocking[:2]))),
    }


async def run_reviewer_stage(rt: RelayRuntime, node_input: dict[str, Any]) -> dict[str, Any]:
    candidate = node_input["candidate"]
    route = candidate["route"]
    if route == "evolution":
        branch = candidate.get("branch")
        if not candidate.get("accepted") or not branch:
            return {
                "approved": False,
                "blocking_findings": ["Evolution não atingiu ganho mínimo no holdout."],
                "requires_pytest": True,
                "summary": "Evolution sem ganho verificável.",
            }
        report = await asyncio.to_thread(review_diff, rt.repo, "HEAD", branch)
        return {
            "approved": report.verdict == "approved",
            "blocking_findings": [f"{f.filename}:{f.line} {f.code}: {f.message}" for f in report.findings],
            "requires_pytest": True,
            "pytest_ok": True,
            "pytest_detail": candidate.get("pytest_detail", ""),
            "summary": report.summary,
        }

    if route in {"new_skill", "agent_proposal"}:
        pytest_ok = bool(candidate.get("pytest_ok"))
        pytest_detail = str(candidate.get("pytest_detail") or "")
        is_skill = route == "new_skill"
        doc_text = str(candidate.get("skill_content") or "") if is_skill else json.dumps(
            candidate.get("agent_spec") or {}, ensure_ascii=False, indent=2,
        )
        has_payload = bool(doc_text.strip()) if is_skill else bool(candidate.get("agent_spec"))
        secret_hits = scan_text(doc_text)
        extra: list[str] = []
        if secret_hits:
            extra.append("Segredo detectado na SKILL.md." if is_skill else "Segredo detectado no AgentSpec.")
        if not pytest_ok or (not is_skill and not has_payload):
            extra.append(f"{'pytest' if is_skill else 'pytest/spec'}: {pytest_detail}")
        header = (
            f"Resultado pytest: ok={pytest_ok} ({pytest_detail})\nSegredos: {len(secret_hits)}\n"
            f"Nova SKILL.md ({candidate.get('skill_name')}):\n```markdown\n{doc_text[:2400]}\n```"
            if is_skill
            else f"Resultado smoke pytest: ok={pytest_ok} ({pytest_detail})\nSegredos: {len(secret_hits)}\n"
            f"AgentSpec proposto:\n```json\n{doc_text[:2400]}\n```"
        )
        prompt = (
            "Retorne APENAS um JSON com: `approved` (bool), `blocking_findings` (list[str]), "
            "`requires_pytest` (bool), `summary` (str).\n" + header
        )
        return await _llm_review(
            rt, prompt,
            invalid_fallback={"approved": False, "blocking_findings": ["JSON inválido."], "summary": "JSON inválido."},
            extra_blocking=extra, gate_ok=bool(pytest_ok and not secret_hits and has_payload),
            pytest_ok=pytest_ok, pytest_detail=pytest_detail,
            ok_summary="Nova skill aprovada." if is_skill else "Especialista aprovado.",
        )

    project_dir = Path(candidate["project_dir"])
    module_file = Path(candidate["module_file"])
    test_file = Path(candidate["test_file"])
    code = str(candidate["code"])
    test_code = str(candidate["test_code"])

    ast_violations, scan_findings, secret_findings, pytest_ok, pytest_detail = await asyncio.to_thread(
        _verify_sandbox_candidate_sync, project_dir, module_file, test_file, code, test_code,
    )
    gate_report = await asyncio.to_thread(
        run_security_gate, [module_file, test_file], target_dir=project_dir,
    )

    extra = [f"AST: {v}" for v in ast_violations]
    extra.extend(f"Scanner: {f_msg}" for f_msg in scan_findings)
    extra.extend(gate_report.get("blockingFindings") or [])
    if secret_findings:
        extra.append("Segredo detectado no código candidato.")
    if not pytest_ok:
        extra.append(f"pytest: {pytest_detail}")
    prompt = (
        "Retorne APENAS um JSON com: `approved` (bool), `blocking_findings` (list[str]), "
        "`requires_pytest` (bool), `summary` (str).\n"
        f"AST check: {ast_violations}\n"
        f"Scanner local: {scan_findings}\n"
        f"Portão SAST: {gate_report.get('summary')}\n"
        f"Segredos: {len(secret_findings)}\n"
        f"Resultado pytest: ok={pytest_ok} ({pytest_detail})\n"
        f"Arquivo {module_file.name}:\n```python\n{code}\n```\n"
        f"Testes {test_file.name}:\n```python\n{test_code[:1800]}\n```"
    )
    review_result = await _llm_review(
        rt, prompt,
        invalid_fallback={
            "approved": False, "blocking_findings": ["Revisor não retornou JSON válido."],
            "requires_pytest": True, "summary": "JSON inválido do revisor.",
        },
        extra_blocking=extra,
        gate_ok=bool(
            not ast_violations
            and not scan_findings
            and not secret_findings
            and pytest_ok
            and gate_report.get("status") != "blocked"
        ),
        pytest_ok=pytest_ok, pytest_detail=pytest_detail, ok_summary="Aprovado pelo Revisor.",
    )
    review_result["securityGate"] = gate_report
    return review_result


async def run_approval_stage(rt: RelayRuntime, node_input: dict[str, Any]) -> dict[str, Any]:
    ticket_id = node_input["ticket_id"]
    opp = node_input["opportunity"]
    candidate = node_input["candidate"]
    review = node_input["review"]
    research = node_input["research"]
    title = str(opp.get("title") or ticket_id)

    dod_ok = True
    commit_sha = ""
    if candidate["route"] in {"coder", "office_tool"}:
        project_dir = Path(candidate["project_dir"])
        rel_files = [Path(candidate["module_file"]).name, Path(candidate["test_file"]).name]
        commit_sha = await asyncio.to_thread(_commit_sandbox_files, project_dir, rel_files, ticket_id)
        dod_ok = rt.transition_guard.transition(
            ticket_id, "tests", "done",
            gates={
                "git_evidence": "DONE", "tests": "PASSED" if review.get("pytest_ok") else "",
                "review": "APPROVED" if review.get("approved") else "", "secrets": "DONE",
            },
            repo_path=project_dir,
        ).allowed
    if not dod_ok:
        raise RuntimeError("DoD falhou na fronteira de aprovação.")

    approval_session_id = f"relay-{ticket_id}"
    approval_summary = f"[Esteira] {title} — {review.get('summary') or 'Aprovado pelo Revisor'}"
    task_run = await run_task(rt.db, "local", approval_session_id, "start", with_agents=False, task=approval_summary)
    if task_run is None:
        raise RuntimeError("Não foi possível criar sessão RequestInput para aprovação.")
    approval_payload = _build_approval_payload(
        ticket_id=ticket_id, title=title, opp=opp, candidate=candidate,
        review=review, research=research, commit_sha=commit_sha,
    )

    approval_id = await asyncio.to_thread(
        _record_panel_approval_sync, rt.db,
        user_id=task_run.user_id, session_id=task_run.session_id,
        invocation_id=task_run.invocation_id, call_id=task_run.call_id,
        call_name=task_run.call_name, agent_name="revisor",
        summary=approval_summary, payload=approval_payload,
    )
    await _record_relay_memory(rt.db, ticket_id, title, str(review.get("summary", "")))
    if opp.get("source_kind") == "manual_task" and opp.get("source_id"):
        await asyncio.to_thread(
            update_manual_panel_task_state, rt.db, str(opp["source_id"]),
            status="in_progress", locked_by="painel", summary=f"Aguardando aprovação: {title}",
        )
    await rt.pause_step()
    await rt.finish_ticket(
        ticket_id, "revisor", final_agent="painel", final_status="aguardando_aprovacao",
        stage="aprovacoes_pendentes",
        summary=f"Enviado para Aprovações Pendentes ({approval_id[:8]}): {title}",
        ticket_title=title, payload_update={"approval_id": approval_id, "commit": commit_sha},
        dedupe_key=f"{ticket_id}:99:revisor:painel",
    )
    for desk, st, msg in (("coder", "livre", title), ("evolution", "livre", title), ("revisor", "aguardando_aprovacao", approval_summary)):
        await asyncio.to_thread(_mirror_activity, rt.db, desk, st, summary=msg)
    return {"approval_id": approval_id, "session_id": approval_session_id, "commit": commit_sha}
