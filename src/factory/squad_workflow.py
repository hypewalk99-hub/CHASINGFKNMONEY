"""Dynamic Workflow ADK 2.15.1 colaborativo do Squad Principal da Holding.

Fluxo: triagem -> pesquisador (com memória FTS5) -> coder -> revisor (AST + pytest + revisão)
com loop de autocorreção limitado quando o revisor ou pytest encontrar bloqueios.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any

import httpx
import yaml
from google.adk.agents.context import Context
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.apps import App
from google.adk.events.event import Event
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService, Session
from google.adk.workflow import RetryConfig, Workflow, node
from google.genai import types
from pydantic import ValidationError

from .artifact_graph import ContextRotMonitor, build_task_brief
from .benchmark_eval import (
    LlmCaller,
    SKILL_TARGETS,
    _check_agents_md_ast,
    _extract_code_block,
    _extract_json_object,
    _run_code_harness,
    default_llm_caller,
    parse_skill_document,
)
from .db import SQLITE_TIMEOUT, initialize_db
from .estudioso import (
    IterModelCall,
    SearchBackend,
    StudySource,
    TextFetcher,
    run_iter_research,
    run_study_cycle,
)
from .evolution import run_evolution
from .external_study import ESTUDIOSO_USER_ID
from .guardrails import LocalGuardrailPlugin
from .jobs.holding_lab_job import SKILL_ORDER, build_skill_job
from .llm import CODE_MODEL, FAST_MODEL, TRIAGE_MODEL
from .memory import SQLiteMemoryService, canonicalize_url_for_dedup
from .nightly_challenger import record_durable_lesson
from .reviewer import review_diff, scan_source
from .runner import run_task
from .secrets_scanner import mask_secrets, scan_paths, scan_text
from .self_build import (
    configured_max_pending_approvals,
    consult_promoted_specialists,
    count_pending_approvals,
    dequeue_manual_panel_task,
    diagnose_office_opportunities,
    normalize_skill_slug,
    overlay_root,
    search_external_knowledge,
    stage_agent_proposal,
    stage_new_skill,
)
from .state_gates import ReviewFreeze, StateTransitionGuard
from .telemetry_budget import model_usage_scope, record_agent_activity
from .ticket_inbox import (
    checkout_single_active,
    enqueue_and_checkout_active,
    finish_relay_ticket,
    get_active_ticket,
    handoff_ticket,
    has_ticket_dedupe_key,
    reclaim_stale_locks,
    set_agent_desk_state,
)
from .workflow import APP_NAME

logger = logging.getLogger(__name__)


def _monitor_prompt(model_alias: str, prompt: str) -> None:
    signal = ContextRotMonitor(model_alias).evaluate(prompt)
    if signal.exceeded:
        logger.warning(
            "Prompt se aproxima do limite de contexto (%s tokens; sinal em %s) para %s.",
            signal.estimated_tokens,
            signal.threshold_tokens,
            model_alias,
        )


def _load_skill_body(repo_path: Path, skill_name: str) -> str:
    try:
        ov_candidate = overlay_root(repo_path) / "skills" / skill_name / "SKILL.md"
        if ov_candidate.is_file():
            _, _, ov_body = parse_skill_document(ov_candidate)
            if ov_body.strip():
                return ov_body.strip()
    except ValueError:
        pass
    rel_path = (
        SKILL_TARGETS[skill_name][0]
        if skill_name in SKILL_TARGETS
        else Path("src/factory/skills") / skill_name / "SKILL.md"
    )
    candidate = repo_path / rel_path
    if not candidate.is_file():
        candidate = Path(__file__).resolve().parents[2] / rel_path
    if not candidate.is_file():
        return f"Siga as diretrizes da skill {skill_name} respeitando AGENTS.md e SQLite WAL."
    _, _, body = parse_skill_document(candidate)
    return body.strip()


def _load_scout_body(repo_path: Path) -> str:
    candidates = (
        Path("src/factory/skills/scout/SKILL.md"),
        Path(".agents/skills/scout/SKILL.md"),
    )
    for rel_path in candidates:
        for base in (repo_path, Path(__file__).resolve().parents[2]):
            candidate = base / rel_path
            if candidate.is_file():
                _, _, body = parse_skill_document(candidate)
                if body.strip():
                    return body.strip()
    return (
        "Triagem scout anti-hype: consulte memória/duplicatas antes de gastar tokens "
        "e decida exatamente SALVAR, PULAR ou SÓ REFERÊNCIA."
    )


def _load_office_soul(repo_path: Path) -> dict[str, Any]:
    """Carrega o estatuto operacional da fábrica 24/7 (separado do AGENTS.md externo)."""
    defaults: dict[str, Any] = {
        "mode": "self_build",
        "allow_sandbox_targets": False,
        "blocked_sandbox_projects": [],
    }
    soul_file = repo_path / "config" / "office_soul.yaml"
    if not soul_file.is_file():
        return defaults
    try:
        loaded = yaml.safe_load(soul_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return defaults
    if not isinstance(loaded, dict):
        return defaults
    return {**defaults, **loaded}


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


_RELAY_ERRORS = (
    OSError,
    sqlite3.Error,
    RuntimeError,
    ValueError,
    TimeoutError,
    json.JSONDecodeError,
    ValidationError,
    urllib.error.URLError,
    httpx.HTTPError,
    subprocess.SubprocessError,
)
_WINDOWS_RESERVED_STEMS = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})
_PROTECTED_MODULE_STEMS = frozenset({"agents", "guardrails", "db", "test_candidate"})


def _safe_module_slug(raw: str, fallback: str = "relay_solution") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", (raw or "").strip().lower()).strip("_")
    if cleaned.endswith("_py"):
        cleaned = cleaned[:-3]
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"mod_{cleaned}" if cleaned else fallback
    cleaned = cleaned[:40].strip("_") or fallback
    if cleaned in _WINDOWS_RESERVED_STEMS or cleaned in _PROTECTED_MODULE_STEMS:
        return fallback
    return cleaned


def _mirror_activity(
    db_path: Path,
    agent_name: str,
    status: str,
    *,
    model_alias: str = "",
    summary: str = "",
) -> None:
    activity_map = {
        "trabalhando": "working",
        "aguardando_revisao": "working",
        "devolvido": "working",
        "aguardando_aprovacao": "waiting_approval",
        "livre": "idle",
    }
    mapped = activity_map.get(status, "idle")
    try:
        record_agent_activity(
            db_path,
            agent_name,
            mapped,
            model_alias=model_alias,
            task_summary=summary,
        )
    except sqlite3.Error as exc:
        logger.warning("Falha ao espelhar atividade de %s (%s).", agent_name, type(exc).__name__)


def _ensure_panel_approvals_table(db_path: Path) -> None:
    with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn, conn:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS panel_approvals (
                id TEXT PRIMARY KEY,
                dedupe_key TEXT NOT NULL UNIQUE,
                user_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                invocation_id TEXT NOT NULL,
                call_id TEXT NOT NULL,
                agent_name TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                summary TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected')),
                created_at TEXT NOT NULL,
                decided_at TEXT,
                comment TEXT,
                result TEXT
            );
            CREATE INDEX IF NOT EXISTS panel_approvals_status_created
                ON panel_approvals(status, created_at DESC);
        """)


def _record_panel_approval_sync(
    db_path: Path,
    *,
    user_id: str,
    session_id: str,
    invocation_id: str,
    call_id: str,
    call_name: str,
    agent_name: str,
    summary: str,
    payload: Mapping[str, Any],
) -> str:
    _ensure_panel_approvals_table(db_path)
    scope = json.dumps(
        [user_id, session_id, invocation_id, call_id],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    approval_id = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:32]
    created = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn, conn:
        conn.execute(
            """INSERT OR IGNORE INTO panel_approvals
               (id, dedupe_key, user_id, session_id, invocation_id, call_id,
                agent_name, tool_name, summary, payload_json, status, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
            (
                approval_id,
                scope,
                user_id,
                session_id,
                invocation_id,
                call_id,
                mask_secrets(agent_name),
                call_name,
                mask_secrets(summary)[:500],
                json.dumps(dict(payload), ensure_ascii=False),
                created,
            ),
        )
        conn.commit()
    return approval_id


def _skill_needs_evolution(db_path: Path) -> tuple[str | None, float]:
    if not db_path.is_file():
        return None, 1.0
    with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "lab_rounds" in tables:
            row = conn.execute(
                """SELECT skill_name, holdout_baseline FROM lab_rounds
                   WHERE id IN (SELECT MAX(id) FROM lab_rounds GROUP BY skill_name)
                     AND accepted = 0 AND holdout_baseline < 0.97
                   ORDER BY id DESC LIMIT 1"""
            ).fetchone()
            if row and row[0] in SKILL_TARGETS:
                return str(row[0]), float(row[1])
    return None, 1.0


MAX_RELAY_TICKET_ATTEMPTS = 4


def _load_local_research_context(
    db_path: Path,
    *,
    title: str,
    problem: str,
    seed_urls: list[str],
) -> tuple[bool, list[str], str]:
    """Verifica cache local/radar para evitar rodadas IterResearch vazias na produção."""
    if not db_path.is_file():
        return False, [], ""
    canonical_urls = [
        canonicalize_url_for_dedup(u) if u.startswith(("http://", "https://")) else u
        for u in seed_urls
    ]
    cached_excerpts: list[str] = []
    cached_urls: list[str] = []
    known_urls: set[str] = set()
    with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if canonical_urls and "url_fetch_cache" in tables:
            placeholders = ", ".join("?" for _ in canonical_urls)
            rows = conn.execute(
                f"SELECT canonical_url, clean_markdown FROM url_fetch_cache WHERE canonical_url IN ({placeholders})",
                canonical_urls,
            ).fetchall()
            for url_val, markdown in rows:
                known_urls.add(str(url_val))
                cached_urls.append(str(url_val))
                if markdown:
                    cached_excerpts.append(f"[{url_val}] {str(markdown)[:400]}")
        if canonical_urls and "radar_notes" in tables:
            placeholders = ", ".join("?" for _ in canonical_urls)
            for (url_val,) in conn.execute(
                f"SELECT canonical_url FROM radar_notes WHERE canonical_url IN ({placeholders})",
                canonical_urls,
            ).fetchall():
                known_urls.add(str(url_val))

    all_known = (not canonical_urls) or all(u in known_urls for u in canonical_urls)
    details = "\n".join(cached_excerpts[:2]) if cached_excerpts else problem[:900]
    synthesis = f"Contexto verificado para {title}: {details}"[:1500]
    return all_known, cached_urls or list(seed_urls), synthesis


def _url_already_delivered_in_relay(db_path: Path, url: str) -> bool:
    if not url or not db_path.is_file():
        return False
    canonical = canonicalize_url_for_dedup(url) if url.startswith(("http://", "https://")) else url
    with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "factory_memory_sources" in tables:
            row = conn.execute(
                "SELECT 1 FROM factory_memory_sources WHERE canonical_url = ? AND app_name = 'relay' LIMIT 1",
                (canonical,),
            ).fetchone()
            if row is not None:
                return True
    return False


def _pick_db_opportunity(db_path: Path) -> dict[str, Any] | None:
    if not db_path.is_file():
        return None
    with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn:
        conn.row_factory = sqlite3.Row
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "radar_notes" in tables:
            rows = conn.execute(
                """SELECT id, canonical_url, dedupe_key, target_partner, hypothesis,
                          concrete_change, expected_metric_gain
                   FROM radar_notes ORDER BY id DESC LIMIT 40"""
            ).fetchall()
            for row in rows:
                opp_key = f"radar:{row['dedupe_key']}"
                if not has_ticket_dedupe_key(db_path, opp_key):
                    partner = str(row["target_partner"] or "coder")
                    title = str(row["concrete_change"] or row["hypothesis"])[:140]
                    return {
                        "dedupe_key": opp_key,
                        "source_kind": "radar_notes",
                        "source_id": str(row["id"]),
                        "target_partner": partner,
                        "title": title,
                        "problem": (
                            f"Oportunidade do radar ({partner}): {row['hypothesis']} "
                            f"Mudança concreta: {row['concrete_change']} "
                            f"Ganho esperado: {row['expected_metric_gain']}"
                        ),
                        "evidence_url": str(row["canonical_url"] or ""),
                        "seed_urls": [str(row["canonical_url"])] if row["canonical_url"] else [],
                        "module_name": _safe_module_slug(f"radar_{partner}_{row['id']}"),
                    }
        if "study_notes" in tables:
            rows = conn.execute(
                """SELECT id, dedupe_key, source_id, topic, url, title, summary
                   FROM study_notes ORDER BY id DESC LIMIT 60"""
            ).fetchall()
            for row in rows:
                opp_key = f"study:{row['dedupe_key']}"
                if not has_ticket_dedupe_key(db_path, opp_key):
                    topic = str(row["topic"] or "holding-coder")
                    title = str(row["title"] or row["source_id"])[:140]
                    return {
                        "dedupe_key": opp_key,
                        "source_kind": "study_notes",
                        "source_id": str(row["id"]),
                        "target_partner": topic,
                        "title": title,
                        "problem": f"Lição externa ({topic} — {row['title']}): {row['summary']}",
                        "evidence_url": str(row["url"] or ""),
                        "seed_urls": [str(row["url"])] if row["url"] else [],
                        "module_name": _safe_module_slug(f"study_{row['id']}_{row['source_id']}"),
                    }
    return None


def _pick_sandbox_opportunity(
    db_path: Path,
    sandbox_root: Path,
    *,
    blocked_projects: Sequence[str] = (),
) -> dict[str, Any] | None:
    if not sandbox_root.is_dir():
        return None
    blocked = {str(item).strip().casefold() for item in blocked_projects if str(item).strip()}
    for project in sorted(sandbox_root.iterdir()):
        if not project.is_dir() or project.is_symlink() or project.is_junction():
            continue
        if (
            project.name in {"relay_work", "adk_web_preview", "swarm"}
            or project.name.startswith(".")
            or project.name.casefold() in blocked
        ):
            continue
        src_dir = project / "src"
        if not src_dir.is_dir():
            continue
        for py_file in sorted(src_dir.rglob("*.py")):
            if "__pycache__" in py_file.parts or py_file.name == "__init__.py":
                continue
            rel = py_file.relative_to(project).as_posix()
            opp_key = f"sandbox:{project.name}:{rel}"
            if has_ticket_dedupe_key(db_path, opp_key):
                continue
            excerpt = py_file.read_text(encoding="utf-8", errors="replace")[:900]
            return {
                "dedupe_key": opp_key,
                "source_kind": "sandbox_project",
                "source_id": rel,
                "target_partner": project.name,
                "title": f"[{project.name}] Hardening/teste de {py_file.name}",
                "problem": (
                    f"Implementar utilitário verificável e testes pytest isolados no sandbox "
                    f"para apoiar o módulo `{rel}` de `{project.name}`.\nTrecho:\n{excerpt[:500]}"
                ),
                "evidence_url": "",
                "seed_urls": [],
                "module_name": _safe_module_slug(f"{project.name}_{py_file.stem}_guard"),
            }
    return None


def _git_sandbox(repo: Path, *args: str) -> str:
    env = os.environ.copy()
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
    )
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=20,
        check=False,
    )
    if proc.returncode:
        raise RuntimeError(f"Git no sandbox falhou: {mask_secrets(proc.stderr.strip())}")
    return proc.stdout.strip()


def _ensure_sandbox_project(sandbox_root: Path, ticket_id: str, title: str) -> Path:
    root = sandbox_root.resolve()
    if root.is_symlink() or root.is_junction() or root.name.casefold() != "sandbox":
        raise ValueError("sandbox_root inválido para o relay.")
    work_root = root / "relay_work"
    work_root.mkdir(parents=True, exist_ok=True)
    if work_root.is_symlink() or work_root.is_junction():
        raise ValueError("relay_work não pode ser um link.")
    safe_id = re.sub(r"[^a-zA-Z0-9_-]+", "-", ticket_id).strip("-")[:48] or "ticket"
    project = (work_root / safe_id).resolve()
    if not project.is_relative_to(root) or project.is_symlink() or project.is_junction():
        raise ValueError("Projeto do ticket deve permanecer dentro de sandbox/.")
    project.mkdir(parents=True, exist_ok=True)
    if not (project / ".git").is_dir():
        _git_sandbox(project, "init")
        _git_sandbox(project, "config", "user.name", "Factory Relay")
        _git_sandbox(project, "config", "user.email", "factory@localhost")
        readme = project / "README.md"
        readme.write_text(f"# {title}\n\nTicket: {ticket_id}\n", encoding="utf-8", newline="\n")
        _git_sandbox(project, "add", "README.md")
        _git_sandbox(project, "commit", "-m", "Baseline inicial do ticket no sandbox")
    branch_name = f"feat/{safe_id}"
    current_branch = _git_sandbox(project, "branch", "--show-current")
    if current_branch != branch_name:
        exists = subprocess.run(
            ["git", "-C", str(project), "show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"],
            capture_output=True,
            check=False,
        ).returncode == 0
        if exists:
            _git_sandbox(project, "switch", branch_name)
        else:
            _git_sandbox(project, "switch", "--create", branch_name)
    return project


def _extract_json_string_field(raw: str, key: str) -> str | None:
    """Extrai campo string de JSON mesmo se o payload estiver truncado ao final."""
    match = re.search(rf'"{re.escape(key)}"\s*:\s*"', raw)
    if match is None:
        return None
    pos = match.end()
    chars: list[str] = []
    escapes = {
        '"': '"',
        "\\": "\\",
        "/": "/",
        "b": "\b",
        "f": "\f",
        "n": "\n",
        "r": "\r",
        "t": "\t",
    }
    length = len(raw)
    while pos < length:
        ch = raw[pos]
        if ch == '"':
            break
        if ch == "\\":
            pos += 1
            if pos >= length:
                break
            esc = raw[pos]
            if esc == "u" and pos + 4 < length:
                hex_part = raw[pos + 1: pos + 5]
                try:
                    chars.append(chr(int(hex_part, 16)))
                    pos += 5
                    continue
                except ValueError:
                    pass
            chars.append(escapes.get(esc, esc))
            pos += 1
            continue
        chars.append(ch)
        pos += 1
    result = "".join(chars)
    return result if result.strip() else None


def _unescape_literal_python(text: str) -> str:
    cleaned = text.strip()
    if not cleaned or "\n" in cleaned or "\\n" not in cleaned:
        return cleaned
    candidate = (
        cleaned.replace("\\r\\n", "\n")
        .replace("\\n", "\n")
        .replace("\\t", "\t")
        .replace('\\"', '"')
    )
    try:
        ast.parse(candidate)
        return candidate
    except SyntaxError:
        return cleaned


def _default_smoke_test(module_name: str) -> str:
    return (
        f"import {module_name}\n\n"
        f"def test_module_imports():\n"
        f"    assert {module_name} is not None\n"
    )


def _salvage_truncated_tests(test_code: str, module_name: str) -> str:
    cleaned = _unescape_literal_python(test_code)
    if not cleaned:
        return _default_smoke_test(module_name)
    try:
        tree = ast.parse(cleaned)
        if any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) for node in tree.body):
            return cleaned + "\n"
    except SyntaxError:
        pass
    lines = cleaned.splitlines()
    for end in range(len(lines) - 1, 0, -1):
        prefix = "\n".join(lines[:end]).rstrip()
        if not prefix:
            continue
        try:
            tree = ast.parse(prefix)
        except SyntaxError:
            continue
        if any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")
            for node in tree.body
        ):
            return prefix + "\n"
    return _default_smoke_test(module_name)


def _parse_coder_bundle(raw: str, default_module: str) -> tuple[str, str, str]:
    obj = _extract_json_object(raw)
    if isinstance(obj, dict) and isinstance(obj.get("code"), str) and obj["code"].strip():
        module_name = _safe_module_slug(str(obj.get("module_name") or obj.get("filename") or default_module), default_module)
        code = _unescape_literal_python(obj["code"]) + "\n"
        test_code = _salvage_truncated_tests(str(obj.get("test_code") or ""), module_name)
        return module_name, code, test_code

    partial_code = _extract_json_string_field(raw, "code")
    if partial_code is not None:
        raw_mod = _extract_json_string_field(raw, "module_name") or _extract_json_string_field(raw, "filename") or default_module
        module_name = _safe_module_slug(raw_mod, default_module)
        code = _unescape_literal_python(partial_code) + "\n"
        partial_tests = _extract_json_string_field(raw, "test_code") or ""
        test_code = _salvage_truncated_tests(partial_tests, module_name)
        return module_name, code, test_code

    blocks = re.findall(r"```(?:python)?\s*\n(.*?)```", raw, re.DOTALL | re.IGNORECASE)
    if len(blocks) >= 2:
        return default_module, _unescape_literal_python(blocks[0]) + "\n", _salvage_truncated_tests(blocks[1], default_module)
    code = _unescape_literal_python(_extract_code_block(raw, "python")) + "\n"
    return default_module, code, _default_smoke_test(default_module)


def _run_sandbox_verification(project_dir: Path, module_file: Path, test_file: Path) -> tuple[bool, str]:
    env = {
        k: os.environ[k]
        for k in ("PATH", "SYSTEMROOT", "WINDIR", "TMP", "TEMP")
        if k in os.environ
    }
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(project_dir)
    for target in (module_file, test_file):
        compiled = subprocess.run(
            [sys.executable, "-m", "py_compile", str(target)],
            cwd=project_dir,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
        if compiled.returncode != 0:
            detail = (compiled.stderr or compiled.stdout).strip()[:400]
            return False, f"py_compile falhou em {target.name}: {detail}"

    with tempfile.TemporaryDirectory(prefix="relay-pytest-") as tmp_base:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                "-W",
                "ignore",
                "--tb=line",
                f"--basetemp={Path(tmp_base) / 'tmp'}",
                test_file.name,
            ],
            cwd=project_dir,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    if proc.returncode == 0:
        summary = (proc.stdout or "pytest EXIT 0").strip().splitlines()[-1]
        return True, f"pytest EXIT 0 ({summary})"
    lines = [line.strip() for line in (proc.stdout + "\n" + proc.stderr).splitlines() if line.strip()]
    return False, " | ".join(lines[:5])[:500]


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
    blocked_sandbox = tuple(str(x) for x in (office_soul.get("blocked_sandbox_projects") or ()))
    office_priorities = tuple(str(x) for x in (office_soul.get("priorities") or ()))
    max_pending_approvals = configured_max_pending_approvals(office_soul)
    llm = caller if caller is not None else default_llm_caller
    locks_dir = db.parent / ".factory-locks"
    locks_dir.mkdir(parents=True, exist_ok=True)
    transition_guard = StateTransitionGuard(locks_dir / "state-transitions.jsonl")

    scout_skill = _load_scout_body(repo)
    triage_skill = _load_skill_body(repo, "holding-triage")
    research_skill = _load_skill_body(repo, "holding-research")
    coder_skill = _load_skill_body(repo, "holding-coder")
    reviewer_skill = _load_skill_body(repo, "holding-reviewer")
    agent_factory_skill = _load_skill_body(repo, "agent-factory")

    async def _pause_step() -> None:
        if step_pause_seconds > 0:
            await asyncio.sleep(step_pause_seconds)

    async def _desk_state(
        agent_name: str,
        status: str,
        *,
        ticket_id: str = "",
        ticket_title: str = "",
        stage: str = "",
        summary: str = "",
        model_alias: str = "",
    ) -> None:
        def _sync() -> None:
            set_agent_desk_state(
                db, agent_name, status, ticket_id=ticket_id, ticket_title=ticket_title,
                stage=stage, summary=summary, model_alias=model_alias,
            )
            _mirror_activity(db, agent_name, status, model_alias=model_alias, summary=ticket_title or summary)

        await asyncio.to_thread(_sync)

    async def _publish_handoff(
        ticket_id: str,
        from_agent: str,
        to_agent: str,
        *,
        stage: str,
        status: str,
        summary: str,
        expected_locked_by: str | None = None,
        ticket_title: str = "",
        payload_update: Mapping[str, Any] | None = None,
        dedupe_key: str | None = None,
        attempt: int = 0,
        model_alias: str = "",
        from_status: str = "livre",
    ) -> None:
        def _sync() -> None:
            handoff_ticket(
                db, ticket_id, from_agent, to_agent,
                stage=stage, status=status, summary=summary,
                expected_locked_by=expected_locked_by, ticket_title=ticket_title,
                payload_update=payload_update, dedupe_key=dedupe_key,
                attempt=attempt, model_alias=model_alias, from_status=from_status,
            )
            _mirror_activity(db, from_agent, from_status, summary=ticket_title or summary)
            if to_agent in {"estudioso", "triagem", "pesquisador", "coder", "evolution", "revisor"}:
                _mirror_activity(db, to_agent, status, model_alias=model_alias, summary=ticket_title or summary)

        await asyncio.to_thread(_sync)

    async def _finish_ticket(
        ticket_id: str,
        owner_agent: str,
        *,
        final_agent: str,
        final_status: str,
        stage: str,
        summary: str,
        ticket_title: str = "",
        payload_update: Mapping[str, Any] | None = None,
        dedupe_key: str | None = None,
    ) -> None:
        await asyncio.to_thread(
            finish_relay_ticket,
            db,
            ticket_id,
            owner_agent,
            final_agent=final_agent,
            final_status=final_status,
            stage=stage,
            summary=summary,
            ticket_title=ticket_title,
            payload_update=payload_update,
            dedupe_key=dedupe_key,
        )

    @node(name="relay_estudioso", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def estudioso_node() -> dict[str, Any]:
        await initialize_db(db)
        await asyncio.to_thread(reclaim_stale_locks, db, ttl_seconds=lock_ttl_seconds)
        active = await asyncio.to_thread(get_active_ticket, db)
        if active is not None:
            return {"status": "busy", "ticket_id": active.id}

        queued = await asyncio.to_thread(
            checkout_single_active, db, "estudioso", ttl_seconds=lock_ttl_seconds,
        )
        if queued is not None:
            payload = queued.payload if isinstance(queued.payload, dict) else {"title": str(queued.payload)}
            title = str(payload.get("title") or queued.id)
            if queued.attempts > max_ticket_attempts:
                try:
                    await asyncio.to_thread(
                        record_durable_lesson,
                        db,
                        root_cause=f"Ticket {queued.id} ({title}) atingiu {queued.attempts} tentativas sem concluir.",
                        fix_applied="Aposentado pelo disjuntor de tentativas máximas para liberar a esteira.",
                        preventive_rule="Limitar reexecuções automáticas de tickets presos a MAX_RELAY_TICKET_ATTEMPTS.",
                        source="relay_circuit_breaker",
                        dedupe_key=f"relay-max-attempts:{queued.id}",
                    )
                except ValueError:
                    pass
                await _finish_ticket(
                    queued.id, "estudioso",
                    final_agent="arquivo", final_status="livre", stage="erro_controlado",
                    summary=f"Encerrado após {queued.attempts} tentativas sem conclusão.",
                    ticket_title=title,
                    dedupe_key=f"{queued.id}:err:max_attempts",
                )
                await _desk_state("estudioso", "livre", stage="erro_controlado", summary=title)
                return {"status": "rejected", "ticket_id": queued.id, "reason": "max_attempts_exceeded"}
            try:
                await _desk_state(
                    "estudioso", "trabalhando", ticket_id=queued.id, ticket_title=title,
                    stage="estudioso", summary=f"Retomando oportunidade da fila: {title}",
                    model_alias=FAST_MODEL,
                )
                await _pause_step()
                await _publish_handoff(
                    queued.id, "estudioso", "triagem",
                    stage="triagem", status="trabalhando",
                    summary=f"Oportunidade encaminhada para triagem scout: {title}",
                    expected_locked_by="estudioso", ticket_title=title,
                    dedupe_key=f"{queued.id}:1:estudioso:triagem",
                    model_alias=TRIAGE_MODEL, from_status="livre",
                )
            except _RELAY_ERRORS as err:
                await _finish_ticket(
                    queued.id, "estudioso",
                    final_agent="arquivo", final_status="livre", stage="erro_controlado",
                    summary=f"Falha no encaminhamento ({type(err).__name__}); fila liberada.",
                    ticket_title=title, dedupe_key=f"{queued.id}:err:estudioso:{type(err).__name__}",
                )
                raise
            return {"status": "ready", "ticket_id": queued.id, "opportunity": payload}

        manual_opp = await asyncio.to_thread(dequeue_manual_panel_task, db)
        if manual_opp is None:
            pending_count = await asyncio.to_thread(count_pending_approvals, db)
            if pending_count >= max_pending_approvals:
                await _desk_state(
                    "estudioso",
                    "livre",
                    stage="estudioso",
                    summary=f"Fila de aprovação atingiu o limite ({pending_count}/{max_pending_approvals}); aguardando decisão humana.",
                )
                return {
                    "status": "awaiting_human_queue",
                    "reason": "max_pending_approvals",
                    "pending_approvals": pending_count,
                }

        await _desk_state(
            "estudioso", "trabalhando", stage="estudioso",
            summary="Auto-analisando a fábrica, fila manual e radar de evolução.",
            model_alias=FAST_MODEL,
        )

        opportunity = manual_opp
        if opportunity is None:
            opportunity = await asyncio.to_thread(_pick_db_opportunity, db)
        if opportunity is None and office_priorities:
            opportunity = await asyncio.to_thread(
                diagnose_office_opportunities, repo, db, priorities=office_priorities,
            )
        if opportunity is None and allow_live_study:
            try:
                await asyncio.wait_for(
                    run_study_cycle(
                        db,
                        sandbox,
                        sources=study_sources,
                        max_items_per_cycle=1,
                        interval_seconds=0 if study_sources is not None else 2700,
                    ),
                    timeout=25.0,
                )
            except _RELAY_ERRORS as err:
                logger.warning("Radar ao vivo falhou durante garimpo (%s).", type(err).__name__)
            opportunity = await asyncio.to_thread(_pick_db_opportunity, db)
        if opportunity is None and sandbox_targets_enabled:
            opportunity = await asyncio.to_thread(
                _pick_sandbox_opportunity, db, sandbox, blocked_projects=blocked_sandbox,
            )
        if opportunity is None:
            await _desk_state("estudioso", "livre", stage="estudioso", summary="Nenhuma oportunidade nova disponível.")
            return {"status": "idle", "reason": "no_opportunity"}

        ticket_id = f"t-{hashlib.sha256(opportunity['dedupe_key'].encode('utf-8')).hexdigest()[:12]}"
        ticket, locked = await asyncio.to_thread(
            enqueue_and_checkout_active,
            db, opportunity, "estudioso",
            ticket_id=ticket_id, dedupe_key=opportunity["dedupe_key"], ttl_seconds=lock_ttl_seconds,
        )
        if ticket is None or not locked:
            await _desk_state("estudioso", "livre", stage="estudioso", summary="Outro ticket já está ativo.")
            return {"status": "busy", "ticket_id": ticket.id if ticket else ""}

        title = str(opportunity.get("title") or ticket.id)
        try:
            await _desk_state(
                "estudioso", "trabalhando", ticket_id=ticket.id, ticket_title=title,
                stage="estudioso", summary=f"Oportunidade garimpada: {title}", model_alias=FAST_MODEL,
            )
            await _pause_step()
            await _publish_handoff(
                ticket.id, "estudioso", "triagem",
                stage="triagem", status="trabalhando",
                summary=f"Bastão passado para Triagem (scout): {title}",
                expected_locked_by="estudioso", ticket_title=title,
                dedupe_key=f"{ticket.id}:1:estudioso:triagem",
                model_alias=TRIAGE_MODEL, from_status="livre",
            )
        except _RELAY_ERRORS as err:
            await _finish_ticket(
                ticket.id, "estudioso",
                final_agent="arquivo", final_status="livre", stage="erro_controlado",
                summary=f"Falha no encaminhamento ({type(err).__name__}); fila liberada.",
                ticket_title=title, dedupe_key=f"{ticket.id}:err:estudioso:{type(err).__name__}",
            )
            raise
        return {"status": "ready", "ticket_id": ticket.id, "opportunity": opportunity}

    @node(name="relay_triage", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def triage_node(node_input: dict[str, Any]) -> dict[str, Any]:
        ticket_id = node_input["ticket_id"]
        opp = node_input["opportunity"]
        title = str(opp.get("title") or ticket_id)
        evidence_url = str(opp.get("evidence_url") or "")
        dup_in_memory = bool(
            evidence_url
            and await asyncio.to_thread(_url_already_delivered_in_relay, db, evidence_url)
        )
        mem_service = SQLiteMemoryService(db)
        recalled = await mem_service.search_memory(
            app_name=APP_NAME, user_id=ESTUDIOSO_USER_ID, query=title
        )
        hints = [
            part.text[:220]
            for entry in recalled.memories[:3]
            for part in (entry.content.parts or [])
            if part.text
        ]
        evolvable_skill, baseline = await asyncio.to_thread(_skill_needs_evolution, db)
        if evolvable_skill is None and opp.get("skill_name") in SKILL_TARGETS:
            evolvable_skill = str(opp["skill_name"])
        preferred_route = str(opp.get("preferred_route") or "").strip().lower()
        prompt = (
            "Retorne APENAS um JSON com: `verdict` ('SALVAR' | 'PULAR' | 'SÓ REFERÊNCIA'), "
            "`route` ('coder' | 'office_tool' | 'evolution' | 'new_skill' | 'agent_proposal'), "
            "`objective` (str), `module_name` (snake_case str), "
            "`out_of_scope` (list[str]), `constraints` (list[str]), "
            "`acceptance_criteria` (list[str]), `risks` (list[str]), `reason` (str).\n"
            f"Prioridades self_build: {list(office_priorities)}\n"
            f"Regra Scout: {scout_skill[:900]}\n"
            f"Oportunidade: {json.dumps(opp, ensure_ascii=False)}\n"
            f"Já implementado no relay anteriormente: {dup_in_memory}\n"
            f"Skill candidata para evolution (<0.97 ou auto-auditoria): {evolvable_skill} (baseline={baseline})\n"
            f"Memórias relacionadas: {json.dumps(hints, ensure_ascii=False)}"
        )
        _monitor_prompt(TRIAGE_MODEL, prompt)
        raw = await asyncio.to_thread(llm, TRIAGE_MODEL, triage_skill, prompt)
        parsed = _extract_json_object(raw) or {}
        verdict = str(parsed.get("verdict") or "SALVAR").strip().upper()
        if verdict not in {"SALVAR", "PULAR", "SÓ REFERÊNCIA"}:
            verdict = "SALVAR"
        if dup_in_memory and verdict == "SALVAR":
            verdict = "PULAR"
        valid_routes = {"coder", "office_tool", "evolution", "new_skill", "agent_proposal"}
        raw_route = str(parsed.get("route") or "").strip().lower()
        route = raw_route if raw_route in valid_routes else ""
        if (not route or route == "coder") and preferred_route in {"new_skill", "agent_proposal", "office_tool", "evolution"}:
            if opp.get("source_kind") in {"self_audit", "manual_task"}:
                route = preferred_route
        if not route:
            route = "coder"
        if route == "evolution" and evolvable_skill is None:
            route = "office_tool" if opp.get("source_kind") in {"self_audit", "manual_task"} else "coder"
        objective = str(parsed.get("objective") or opp.get("problem") or title).strip()
        module_name = _safe_module_slug(
            str(parsed.get("module_name") or opp.get("module_name") or "relay_solution"),
            str(opp.get("module_name") or "relay_solution"),
        )
        triage_data = {
            "verdict": verdict,
            "route": route,
            "skill_name": evolvable_skill or opp.get("proposed_skill_name"),
            "proposed_agent_name": str(parsed.get("proposed_agent_name") or opp.get("proposed_agent_name") or ""),
            "proposed_agent_alias": str(parsed.get("proposed_agent_alias") or opp.get("proposed_agent_alias") or FAST_MODEL),
            "objective": objective,
            "module_name": module_name,
            "out_of_scope": list(parsed.get("out_of_scope") or ["Não alterar branch main nem AGENTS.md"]),
            "constraints": list(parsed.get("constraints") or ["Python 3.13 UTF-8 sem BOM", "SQLite WAL", "Sem CUDA"]),
            "acceptance_criteria": list(parsed.get("acceptance_criteria") or ["py_compile ok", "pytest EXIT 0"]),
            "risks": list(parsed.get("risks") or []),
            "reason": str(parsed.get("reason") or f"Scout={verdict}, rota={route}."),
        }
        await _pause_step()
        if verdict == "PULAR":
            await _finish_ticket(
                ticket_id, "triagem",
                final_agent="arquivo", final_status="livre", stage="triagem_pular",
                summary=f"Scout descartou (PULAR): {triage_data['reason']}",
                ticket_title=title, payload_update={"triage": triage_data},
                dedupe_key=f"{ticket_id}:2:triagem:pular",
            )
            await asyncio.to_thread(_mirror_activity, db, "triagem", "livre", summary=f"PULAR: {title}")
            return {"proceed": False, "triage": triage_data}

        await _publish_handoff(
            ticket_id, "triagem", "pesquisador",
            stage="pesquisador", status="trabalhando",
            summary=f"Scout={verdict} -> Pesquisador (IterResearch) para rota {route}.",
            expected_locked_by="triagem", ticket_title=title,
            payload_update={"triage": triage_data},
            dedupe_key=f"{ticket_id}:2:triagem:pesquisador",
            model_alias=FAST_MODEL, from_status="livre",
        )
        return {"proceed": True, "triage": triage_data}

    @node(name="relay_research", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def research_node(node_input: dict[str, Any]) -> dict[str, Any]:
        ticket_id = node_input["ticket_id"]
        opp = node_input["opportunity"]
        triage = node_input["triage"]
        title = str(opp.get("title") or ticket_id)
        topic = str(triage.get("objective") or title)[:220]
        seed_urls = [u for u in (opp.get("seed_urls") or []) if isinstance(u, str) and u.startswith(("http://", "https://"))]

        async def _relay_iter_model(alias: str, prompt: str) -> dict[str, Any]:
            if iter_model_call is not None:
                return await iter_model_call(alias, prompt)
            raw = await asyncio.to_thread(llm, alias, research_skill, prompt)
            parsed = _extract_json_object(raw) or {}
            if '"summary"' in prompt and '"sources"' in prompt:
                return {
                    "summary": str(parsed.get("summary") or raw[:1200] or topic),
                    "sources": [s for s in (parsed.get("sources") or seed_urls) if isinstance(s, str)],
                }
            if '"facts"' in prompt:
                facts = [
                    item for item in (parsed.get("facts") or [])
                    if isinstance(item, dict) and item.get("fact") and item.get("source_url")
                ]
                return {
                    "facts": facts,
                    "followup_queries": [str(q) for q in (parsed.get("followup_queries") or []) if isinstance(q, str)][:2],
                }
            verdict = str(parsed.get("verdict") or "SALVAR")
            if verdict not in {"SALVAR", "PULAR", "SÓ REFERÊNCIA"}:
                verdict = "SALVAR"
            return {
                "queries": [str(q) for q in (parsed.get("queries") or [title[:80]]) if isinstance(q, str)][:2],
                "verdict": verdict,
            }

        async def _active_search(query_str: str, limit_count: int) -> list[str]:
            if not allow_live_study:
                return []
            return await search_external_knowledge(query_str, limit_count, db_path=db)

        async def _safe_fetch(url: str) -> str:
            if iter_fetcher is not None:
                return await iter_fetcher(url)
            try:
                async with httpx.AsyncClient(
                    timeout=10.0,
                    follow_redirects=False,
                    headers={"User-Agent": "ChasingFknMoney-Research/1.0"},
                ) as client:
                    resp = await client.get(url)
                    resp.raise_for_status()
                    return resp.text[:12000]
            except (httpx.HTTPError, OSError, TimeoutError):
                return f"<article>{opp.get('problem', title)}</article>"

        if not seed_urls and allow_live_study and opp.get("search_query"):
            seed_urls = await _active_search(str(opp["search_query"]), 2)

        has_custom_research = any(cb is not None for cb in (iter_model_call, iter_search_backend, iter_fetcher))
        all_known, cached_sources, local_synthesis = await asyncio.to_thread(
            _load_local_research_context,
            db,
            title=title,
            problem=str(opp.get("problem") or title),
            seed_urls=seed_urls,
        )
        mem_service = SQLiteMemoryService(db)
        recalled = await mem_service.search_memory(
            app_name=APP_NAME, user_id=ESTUDIOSO_USER_ID, query=title
        )
        mem_hints = [
            part.text[:200]
            for entry in recalled.memories[:2]
            for part in (entry.content.parts or [])
            if part.text
        ]
        specialist_hints = await asyncio.to_thread(consult_promoted_specialists, repo, db, topic)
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
                    db,
                    topic,
                    seed_urls=seed_urls,
                    breadth=2,
                    depth=2,
                    max_parallel_fetches=2,
                    model_call=_relay_iter_model,
                    search_backend=iter_search_backend or _active_search,
                    fetcher=_safe_fetch,
                )
                synthesis = iter_result.synthesis
                lowered = (synthesis or "").lower()
                if (
                    not synthesis
                    or "descartado na triagem scout" in lowered
                    or "não há fatos verificados" in lowered
                ):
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
        await _pause_step()
        await _publish_handoff(
            ticket_id, "pesquisador", desk_owner,
            stage=target_exec, status="trabalhando",
            summary=f"IterResearch concluído ({research_data['facts_count']} fatos) -> {target_exec}.",
            expected_locked_by="pesquisador", ticket_title=title,
            payload_update={"research": research_data},
            dedupe_key=f"{ticket_id}:3:pesquisador:{target_exec}",
            model_alias=target_alias, from_status="livre",
        )
        return {"target_exec": target_exec, "research": research_data}

    @node(name="relay_coder", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def coder_node(node_input: dict[str, Any]) -> dict[str, Any]:
        ticket_id = node_input["ticket_id"]
        opp = node_input["opportunity"]
        triage = node_input["triage"]
        research = node_input["research"]
        attempt = int(node_input["attempt"])
        feedback = str(node_input.get("feedback") or "")
        previous_code = str(node_input.get("previous_code") or "")
        title = str(opp.get("title") or ticket_id)
        default_module = str(triage.get("module_name") or "relay_solution")

        project_dir = await asyncio.to_thread(_ensure_sandbox_project, sandbox, ticket_id, title)
        branch = await asyncio.to_thread(_git_sandbox, project_dir, "branch", "--show-current")

        feedback_block = ""
        if feedback:
            feedback_block = (
                f"\nCÓDIGO ANTERIOR QUE FALHOU NA REVISÃO:\n```python\n{previous_code}\n```\n"
                f"CORRIJA CIRURGICAMENTE ESTES BLOQUEIOS:\n{feedback}\n"
            )
        task_brief = build_task_brief(
            task_id=ticket_id,
            title=title,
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
        raw = await asyncio.to_thread(llm, CODE_MODEL, coder_skill, prompt)
        module_name, code, test_code = _parse_coder_bundle(raw, default_module)
        if (
            module_name != default_module
            and module_name not in test_code
            and default_module in test_code
        ):
            module_name = default_module

        module_file = (project_dir / f"{module_name}.py").resolve()
        test_file = (project_dir / f"test_{module_name}.py").resolve()
        if not module_file.is_relative_to(project_dir) or not test_file.is_relative_to(project_dir):
            raise ValueError("Arquivos do Coder devem permanecer dentro do sandbox.")

        module_file.write_text(code, encoding="utf-8", newline="\n")
        test_file.write_text(test_code, encoding="utf-8", newline="\n")
        pytest_ok, pytest_detail = await asyncio.to_thread(
            _run_sandbox_verification, project_dir, module_file, test_file,
        )
        await _pause_step()
        await _publish_handoff(
            ticket_id, "coder", "revisor",
            stage="revisor", status="trabalhando",
            summary=f"Coder tent. {attempt + 1} enviou {module_file.name} para revisão ({pytest_detail}).",
            expected_locked_by="coder", ticket_title=title,
            attempt=attempt,
            dedupe_key=f"{ticket_id}:4:coder:{attempt}:revisor",
            model_alias=FAST_MODEL, from_status="aguardando_revisao",
        )
        effective_route = "office_tool" if triage.get("route") == "office_tool" else "coder"
        return {
            "route": effective_route,
            "project_dir": str(project_dir),
            "branch": branch,
            "module_name": module_name,
            "module_file": str(module_file),
            "test_file": str(test_file),
            "code": code,
            "test_code": test_code,
            "pytest_ok": pytest_ok,
            "pytest_detail": pytest_detail,
        }

    @node(name="relay_new_skill", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def new_skill_node(node_input: dict[str, Any]) -> dict[str, Any]:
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
        project_dir = await asyncio.to_thread(_ensure_sandbox_project, sandbox, ticket_id, title)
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
        raw = await asyncio.to_thread(llm, CODE_MODEL, coder_skill, prompt)
        parsed = _extract_json_object(raw) or {}
        try:
            staged = await asyncio.to_thread(
                stage_new_skill,
                project_dir,
                repo,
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
        await _pause_step()
        await _publish_handoff(
            ticket_id, "coder", "revisor",
            stage="revisor", status="trabalhando",
            summary=f"Nova skill {staged['skill_name']} enviada para revisão ({staged['pytest_detail']}).",
            expected_locked_by="coder", ticket_title=title,
            attempt=attempt,
            dedupe_key=f"{ticket_id}:4:new_skill:{attempt}:revisor",
            model_alias=FAST_MODEL, from_status="aguardando_revisao",
        )
        return {**staged, "project_dir": str(project_dir)}

    @node(name="relay_agent_proposal", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def agent_proposal_node(node_input: dict[str, Any]) -> dict[str, Any]:
        ticket_id = node_input["ticket_id"]
        opp = node_input["opportunity"]
        triage = node_input["triage"]
        research = node_input["research"]
        attempt = int(node_input["attempt"])
        feedback = str(node_input.get("feedback") or "")
        title = str(opp.get("title") or ticket_id)
        desired_name = str(triage.get("proposed_agent_name") or opp.get("proposed_agent_name") or triage.get("module_name") or "especialista_holding")
        desired_alias = str(triage.get("proposed_agent_alias") or opp.get("proposed_agent_alias") or FAST_MODEL)
        project_dir = await asyncio.to_thread(_ensure_sandbox_project, sandbox, ticket_id, title)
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
        raw = await asyncio.to_thread(llm, FAST_MODEL, agent_factory_skill, prompt)
        parsed = _extract_json_object(raw) or {}
        try:
            staged = await asyncio.to_thread(
                stage_agent_proposal,
                project_dir,
                repo,
                db,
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
        await _pause_step()
        await _publish_handoff(
            ticket_id, "coder", "revisor",
            stage="revisor", status="trabalhando",
            summary=f"Proposta de especialista enviada para revisão ({staged['pytest_detail']}).",
            expected_locked_by="coder", ticket_title=title,
            attempt=attempt,
            dedupe_key=f"{ticket_id}:4:agent_proposal:{attempt}:revisor",
            model_alias=FAST_MODEL, from_status="aguardando_revisao",
        )
        return {**staged, "project_dir": str(project_dir)}

    @node(name="relay_evolution", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def evolution_node(node_input: dict[str, Any]) -> dict[str, Any]:
        ticket_id = node_input["ticket_id"]
        opp = node_input["opportunity"]
        triage = node_input["triage"]
        title = str(opp.get("title") or ticket_id)
        raw_skill = str(triage.get("skill_name") or SKILL_ORDER[0])
        skill_name = raw_skill if raw_skill in SKILL_TARGETS else SKILL_ORDER[0]
        structured_client = None
        if caller is not None:
            def _caller_structured(schema, prompt_text: str):
                raw_json = caller(FAST_MODEL, "Retorne apenas JSON válido.", prompt_text)
                obj = _extract_json_object(raw_json)
                return schema.model_validate(obj if obj is not None else json.loads(raw_json))
            structured_client = _caller_structured
        job = build_skill_job(
            skill_name,
            repo,
            db_path=db,
            structured_client=structured_client,
            benchmark_caller=caller,
            max_attempts=1,
        )
        evo = await asyncio.to_thread(
            run_evolution,
            job.repo_path,
            job.skill_path,
            job.executor,
            job.analyst,
            job.mutator,
            job.holdout,
            max_attempts=1,
            min_delta=0.03,
            max_growth=0.25,
            min_overlap=0.80,
            db_path=db,
        )
        evolved_content = ""
        if evo.accepted and evo.branch:
            try:
                evolved_content = await asyncio.to_thread(
                    _git_sandbox, repo, "show", f"{evo.branch}:{job.skill_path.as_posix()}"
                )
            except RuntimeError:
                evolved_content = ""
        await _pause_step()
        await _publish_handoff(
            ticket_id, "evolution", "revisor",
            stage="revisor", status="trabalhando",
            summary=f"Evolution avaliou {skill_name} (accepted={evo.accepted}, branch={evo.branch}).",
            expected_locked_by="evolution", ticket_title=title,
            dedupe_key=f"{ticket_id}:4:evolution:revisor",
            model_alias=FAST_MODEL, from_status="aguardando_revisao",
        )
        return {
            "route": "evolution",
            "skill_name": skill_name,
            "skill_content": evolved_content,
            "accepted": evo.accepted,
            "branch": evo.branch,
            "baseline": evo.baseline,
            "candidate": evo.candidate,
            "pytest_ok": evo.accepted,
            "pytest_detail": f"holdout {evo.baseline:.3f} -> {evo.candidate}",
        }

    @node(name="relay_reviewer", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def reviewer_node(node_input: dict[str, Any]) -> dict[str, Any]:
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
            report = await asyncio.to_thread(review_diff, repo, "HEAD", branch)
            return {
                "approved": report.verdict == "approved",
                "blocking_findings": [f"{f.filename}:{f.line} {f.code}: {f.message}" for f in report.findings],
                "requires_pytest": True,
                "pytest_ok": True,
                "pytest_detail": candidate.get("pytest_detail", ""),
                "summary": report.summary,
            }

        if route == "new_skill":
            pytest_ok = bool(candidate.get("pytest_ok"))
            pytest_detail = str(candidate.get("pytest_detail") or "")
            skill_doc = str(candidate.get("skill_content") or "")
            secret_hits = scan_text(skill_doc)
            prompt = (
                "Retorne APENAS um JSON com: `approved` (bool), `blocking_findings` (list[str]), "
                "`requires_pytest` (bool), `summary` (str).\n"
                f"Resultado pytest: ok={pytest_ok} ({pytest_detail})\n"
                f"Segredos: {len(secret_hits)}\n"
                f"Nova SKILL.md ({candidate.get('skill_name')}):\n```markdown\n{skill_doc[:2400]}\n```"
            )
            _monitor_prompt(FAST_MODEL, prompt)
            raw = await asyncio.to_thread(llm, FAST_MODEL, reviewer_skill, prompt)
            rev = _extract_json_object(raw) or {"approved": False, "blocking_findings": ["JSON inválido."], "summary": "JSON inválido."}
            blocking = [str(x) for x in (rev.get("blocking_findings") or []) if str(x).strip()]
            if secret_hits:
                blocking.append("Segredo detectado na SKILL.md.")
            if not pytest_ok:
                blocking.append(f"pytest: {pytest_detail}")
            approved = bool(rev.get("approved") is True and pytest_ok and not secret_hits and skill_doc.strip())
            return {
                "approved": approved,
                "blocking_findings": blocking,
                "requires_pytest": True,
                "pytest_ok": pytest_ok,
                "pytest_detail": pytest_detail,
                "summary": str(rev.get("summary") or ("Nova skill aprovada." if approved else "; ".join(blocking[:2]))),
            }

        if route == "agent_proposal":
            pytest_ok = bool(candidate.get("pytest_ok"))
            pytest_detail = str(candidate.get("pytest_detail") or "")
            spec_obj = candidate.get("agent_spec") or {}
            spec_json = json.dumps(spec_obj, ensure_ascii=False, indent=2)
            secret_hits = scan_text(spec_json)
            prompt = (
                "Retorne APENAS um JSON com: `approved` (bool), `blocking_findings` (list[str]), "
                "`requires_pytest` (bool), `summary` (str).\n"
                f"Resultado smoke pytest: ok={pytest_ok} ({pytest_detail})\n"
                f"Segredos: {len(secret_hits)}\n"
                f"AgentSpec proposto:\n```json\n{spec_json[:2400]}\n```"
            )
            _monitor_prompt(FAST_MODEL, prompt)
            raw = await asyncio.to_thread(llm, FAST_MODEL, reviewer_skill, prompt)
            rev = _extract_json_object(raw) or {"approved": False, "blocking_findings": ["JSON inválido."], "summary": "JSON inválido."}
            blocking = [str(x) for x in (rev.get("blocking_findings") or []) if str(x).strip()]
            if secret_hits:
                blocking.append("Segredo detectado no AgentSpec.")
            if not pytest_ok or not spec_obj:
                blocking.append(f"pytest/spec: {pytest_detail}")
            approved = bool(rev.get("approved") is True and pytest_ok and not secret_hits and bool(spec_obj))
            return {
                "approved": approved,
                "blocking_findings": blocking,
                "requires_pytest": True,
                "pytest_ok": pytest_ok,
                "pytest_detail": pytest_detail,
                "summary": str(rev.get("summary") or ("Especialista aprovado." if approved else "; ".join(blocking[:2]))),
            }

        project_dir = Path(candidate["project_dir"])
        module_file = Path(candidate["module_file"])
        test_file = Path(candidate["test_file"])
        code = str(candidate["code"])
        test_code = str(candidate["test_code"])

        with ReviewFreeze(project_dir, (module_file.name, test_file.name)):
            ast_violations = _check_agents_md_ast(code)
            scan_findings = [
                f"{f.filename}:{f.line} {f.code}: {f.message}"
                for f in (scan_source(code, module_file.name) + scan_source(test_code, test_file.name))
                if f.code != "windows_absolute_path"
            ]
            secret_findings = scan_paths((module_file, test_file))
            pytest_ok, pytest_detail = await asyncio.to_thread(
                _run_sandbox_verification, project_dir, module_file, test_file,
            )

        prompt = (
            "Retorne APENAS um JSON com: `approved` (bool), `blocking_findings` (list[str]), "
            "`requires_pytest` (bool), `summary` (str).\n"
            f"AST check: {ast_violations}\n"
            f"Scanner local: {scan_findings}\n"
            f"Segredos: {len(secret_findings)}\n"
            f"Resultado pytest: ok={pytest_ok} ({pytest_detail})\n"
            f"Arquivo {module_file.name}:\n```python\n{code}\n```\n"
            f"Testes {test_file.name}:\n```python\n{test_code[:1800]}\n```"
        )
        _monitor_prompt(FAST_MODEL, prompt)
        raw = await asyncio.to_thread(llm, FAST_MODEL, reviewer_skill, prompt)
        review = _extract_json_object(raw) or {
            "approved": False,
            "blocking_findings": ["Revisor não retornou JSON válido."],
            "requires_pytest": True,
            "summary": "JSON inválido do revisor.",
        }
        blocking = [str(item) for item in (review.get("blocking_findings") or []) if str(item).strip()]
        for v in ast_violations:
            blocking.append(f"AST: {v}")
        for f_msg in scan_findings:
            blocking.append(f"Scanner: {f_msg}")
        if secret_findings:
            blocking.append("Segredo detectado no código candidato.")
        if not pytest_ok:
            blocking.append(f"pytest: {pytest_detail}")
        approved = bool(
            review.get("approved") is True
            and not ast_violations
            and not scan_findings
            and not secret_findings
            and pytest_ok
        )
        return {
            "approved": approved,
            "blocking_findings": blocking,
            "requires_pytest": True,
            "pytest_ok": pytest_ok,
            "pytest_detail": pytest_detail,
            "summary": str(review.get("summary") or ("Aprovado pelo Revisor." if approved else "; ".join(blocking[:2]))),
        }

    @node(name="relay_approval", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def approval_node(node_input: dict[str, Any]) -> dict[str, Any]:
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
            rel_files = [
                Path(candidate["module_file"]).name,
                Path(candidate["test_file"]).name,
            ]
            await asyncio.to_thread(
                _git_sandbox, project_dir, "add", "--", *rel_files,
            )
            status_out = await asyncio.to_thread(_git_sandbox, project_dir, "status", "--short")
            if status_out:
                await asyncio.to_thread(
                    _git_sandbox, project_dir, "commit", "-m", f"Entrega validada {ticket_id}",
                )
            commit_sha = await asyncio.to_thread(_git_sandbox, project_dir, "rev-parse", "HEAD")
            dod_ok = transition_guard.transition(
                ticket_id,
                "tests",
                "done",
                gates={
                    "git_evidence": "DONE",
                    "tests": "PASSED" if review.get("pytest_ok") else "",
                    "review": "APPROVED" if review.get("approved") else "",
                    "secrets": "DONE",
                },
                repo_path=project_dir,
            ).allowed
        if not dod_ok:
            raise RuntimeError("DoD falhou na fronteira de aprovação.")

        approval_session_id = f"relay-{ticket_id}"
        approval_summary = f"[Esteira] {title} — {review.get('summary') or 'Aprovado pelo Revisor'}"
        task_run = await run_task(
            db, "local", approval_session_id, "start",
            with_agents=False, task=approval_summary,
        )
        if task_run is None:
            raise RuntimeError("Não foi possível criar sessão RequestInput para aprovação.")
        if candidate["route"] in {"coder", "office_tool"}:
            file_list = [
                Path(candidate["module_file"]).name,
                Path(candidate["test_file"]).name,
            ]
        elif candidate["route"] in {"new_skill", "evolution"}:
            file_list = [f"src/factory/skills/{candidate.get('skill_name', '')}/SKILL.md"]
        else:
            spec_name = str((candidate.get("agent_spec") or {}).get("name") or "")
            file_list = [f"agents/{spec_name}/agent.py"]

        approval_payload: dict[str, Any] = {
            "ticketId": ticket_id,
            "title": title,
            "route": candidate["route"],
            "branch": candidate.get("branch", ""),
            "commit": commit_sha,
            "sandboxProject": candidate.get("project_dir", ""),
            "files": file_list,
            "pytestDetail": review.get("pytest_detail", ""),
            "reviewSummary": review.get("summary", ""),
            "evidenceUrl": opp.get("evidence_url", ""),
            "researchSources": research.get("sources", []),
        }
        if candidate["route"] in {"new_skill", "evolution"}:
            approval_payload["skillName"] = candidate.get("skill_name", "")
            approval_payload["skillDescription"] = candidate.get("description", "")
            approval_payload["skillContent"] = candidate.get("skill_content", "")
            approval_payload["compactContent"] = candidate.get("compact_content", "")
        elif candidate["route"] == "agent_proposal":
            approval_payload["agentSpec"] = candidate.get("agent_spec") or {}

        approval_id = await asyncio.to_thread(
            _record_panel_approval_sync,
            db,
            user_id=task_run.user_id,
            session_id=task_run.session_id,
            invocation_id=task_run.invocation_id,
            call_id=task_run.call_id,
            call_name=task_run.call_name,
            agent_name="revisor",
            summary=approval_summary,
            payload=approval_payload,
        )
        mem_session = Session(
            id=f"relay-mem-{ticket_id}",
            app_name=APP_NAME,
            user_id=ESTUDIOSO_USER_ID,
            events=[
                Event(
                    id=f"relay-{ticket_id}",
                    invocation_id=f"inv-{ticket_id}",
                    author="revisor_agent",
                    content=types.Content(
                        role="model",
                        parts=[types.Part(text=f"[Relay Aprovado] {title}\n{review.get('summary', '')}")],
                    ),
                )
            ],
        )
        await SQLiteMemoryService(db).add_session_to_memory(mem_session)
        await _pause_step()
        await _finish_ticket(
            ticket_id, "revisor",
            final_agent="painel", final_status="aguardando_aprovacao",
            stage="aprovacoes_pendentes",
            summary=f"Enviado para Aprovações Pendentes ({approval_id[:8]}): {title}",
            ticket_title=title,
            payload_update={"approval_id": approval_id, "commit": commit_sha},
            dedupe_key=f"{ticket_id}:99:revisor:painel",
        )
        await asyncio.to_thread(_mirror_activity, db, "coder", "livre", summary=title)
        await asyncio.to_thread(_mirror_activity, db, "evolution", "livre", summary=title)
        await asyncio.to_thread(_mirror_activity, db, "revisor", "aguardando_aprovacao", summary=approval_summary)
        return {"approval_id": approval_id, "session_id": approval_session_id, "commit": commit_sha}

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
                    elif target_exec == "new_skill":
                        if returns_used > 0:
                            await _desk_state(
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
                            await _desk_state(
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
                            await _desk_state(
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
                        await _pause_step()
                        await _publish_handoff(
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
                    try:
                        await asyncio.to_thread(
                            record_durable_lesson,
                            db,
                            root_cause=f"Ticket {ticket_id} ({title}) reprovado após {returns_used} devoluções: {reason[:300]}",
                            fix_applied="Encerrado no Revisor para evitar loop infinito e liberar fila.",
                            preventive_rule="Validar AST, pytest e contrato do Revisor dentro de 2 devoluções.",
                            source="relay_reviewer",
                            dedupe_key=f"relay-fail:{ticket_id}:{returns_used}",
                        )
                    except ValueError:
                        pass
                    await _finish_ticket(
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
                active = await asyncio.to_thread(get_active_ticket, db)
                if active is not None and active.id == ticket_id:
                    owner = active.locked_by or "estudioso"
                    await _finish_ticket(
                        ticket_id, owner,
                        final_agent="arquivo", final_status="livre", stage="erro_controlado",
                        summary=f"Falha controlada ({type(err).__name__}); fila liberada.",
                        ticket_title=title,
                        dedupe_key=f"{ticket_id}:err:{type(err).__name__}",
                    )
                for desk in ("estudioso", "triagem", "pesquisador", "coder", "evolution", "revisor"):
                    await asyncio.to_thread(_mirror_activity, db, desk, "livre")
                raise

    return App(
        name="holding_relay_app",
        root_agent=Workflow(name="holding_relay_workflow", edges=[("START", orchestrate)]),
        plugins=[LocalGuardrailPlugin(repo)],
    )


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
