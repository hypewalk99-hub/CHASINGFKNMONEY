"""Suporte compartilhado, persistência e runtime da esteira relay."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import subprocess
import urllib.error
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import yaml
from google.adk.events.event import Event
from google.adk.sessions import Session
from google.genai import types
from pydantic import ValidationError

from ..artifact_graph import ContextRotMonitor
from ..benchmark_eval import LlmCaller, SKILL_TARGETS, _extract_json_object, parse_skill_document
from ..db import SQLITE_TIMEOUT
from ..estudioso import IterModelCall, SearchBackend, StudySource, TextFetcher, run_study_cycle
from ..external_study import ESTUDIOSO_USER_ID
from ..llm import FAST_MODEL
from ..memory import SQLiteMemoryService, canonicalize_url_for_dedup
from ..office_control import get_office_control, is_target_quarantined, normalize_target_key
from ..secrets_scanner import mask_secrets
from ..self_build import diagnose_office_opportunities, has_pending_approval_for_target, overlay_root
from ..state_gates import StateTransitionGuard
from ..telemetry_budget import record_agent_activity
from ..ticket_inbox import (
    finish_relay_ticket,
    handoff_ticket,
    has_ticket_dedupe_key,
    set_agent_desk_state,
)
from ..workflow import APP_NAME
from .sandbox_coder import _safe_module_slug

logger = logging.getLogger(__name__)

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
MAX_RELAY_TICKET_ATTEMPTS = 4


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
        candidate = Path(__file__).resolve().parents[3] / rel_path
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
        for base in (repo_path, Path(__file__).resolve().parents[3]):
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
                partner = str(row["target_partner"] or "coder")
                target_k = normalize_target_key(partner) or opp_key
                if is_target_quarantined(db_path, target_k) or has_pending_approval_for_target(db_path, target_k):
                    continue
                if not has_ticket_dedupe_key(db_path, opp_key):
                    title = str(row["concrete_change"] or row["hypothesis"])[:140]
                    return {
                        "dedupe_key": opp_key,
                        "source_kind": "radar_notes",
                        "source_id": str(row["id"]),
                        "target_key": target_k,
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
                topic = str(row["topic"] or "holding-coder")
                target_k = normalize_target_key(topic) or opp_key
                if is_target_quarantined(db_path, target_k) or has_pending_approval_for_target(db_path, target_k):
                    continue
                if not has_ticket_dedupe_key(db_path, opp_key):
                    title = str(row["title"] or row["source_id"])[:140]
                    return {
                        "dedupe_key": opp_key,
                        "source_kind": "study_notes",
                        "source_id": str(row["id"]),
                        "target_key": target_k,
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


@dataclass(slots=True)
class RelayRuntime:
    """Agrupa dependências, configuração e operações assíncronas de estado do ciclo relay."""

    repo: Path
    db: Path
    sandbox: Path
    office_soul: dict[str, Any]
    sandbox_targets_enabled: bool
    blocked_sandbox: tuple[str, ...]
    office_priorities: tuple[str, ...]
    max_pending_approvals: int
    llm: LlmCaller
    transition_guard: StateTransitionGuard
    step_pause_seconds: float
    lock_ttl_seconds: float
    max_ticket_attempts: int
    allow_live_study: bool
    caller: LlmCaller | None
    iter_model_call: IterModelCall | None
    iter_search_backend: SearchBackend | None
    iter_fetcher: TextFetcher | None
    study_sources: Sequence[StudySource] | None
    scout_skill: str
    triage_skill: str
    research_skill: str
    coder_skill: str
    reviewer_skill: str
    agent_factory_skill: str
    max_parallel_tickets: int = 1

    async def pause_step(self) -> None:
        if self.step_pause_seconds > 0:
            await asyncio.sleep(self.step_pause_seconds)

    async def desk_state(
        self,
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
                self.db,
                agent_name,
                status,
                ticket_id=ticket_id,
                ticket_title=ticket_title,
                stage=stage,
                summary=summary,
                model_alias=model_alias,
            )
            _mirror_activity(
                self.db,
                agent_name,
                status,
                model_alias=model_alias,
                summary=ticket_title or summary,
            )

        await asyncio.to_thread(_sync)

    async def publish_handoff(
        self,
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
                self.db,
                ticket_id,
                from_agent,
                to_agent,
                stage=stage,
                status=status,
                summary=summary,
                expected_locked_by=expected_locked_by,
                ticket_title=ticket_title,
                payload_update=payload_update,
                dedupe_key=dedupe_key,
                attempt=attempt,
                model_alias=model_alias,
                from_status=from_status,
            )
            _mirror_activity(self.db, from_agent, from_status, summary=ticket_title or summary)
            if to_agent in {"estudioso", "triagem", "pesquisador", "coder", "evolution", "revisor"}:
                _mirror_activity(
                    self.db,
                    to_agent,
                    status,
                    model_alias=model_alias,
                    summary=ticket_title or summary,
                )

        await asyncio.to_thread(_sync)

    async def finish_ticket(
        self,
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
            self.db,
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


def _parse_iter_model_response(
    prompt: str,
    raw: str,
    title: str,
    topic: str,
    seed_urls: list[str],
) -> dict[str, Any]:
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


async def _fetch_research_url(url: str, fallback_text: str) -> str:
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
        return f"<article>{fallback_text}</article>"


def _build_approval_payload(
    *,
    ticket_id: str,
    title: str,
    opp: Mapping[str, Any],
    candidate: Mapping[str, Any],
    review: Mapping[str, Any],
    research: Mapping[str, Any],
    commit_sha: str,
) -> dict[str, Any]:
    route = candidate["route"]
    if route in {"coder", "office_tool"}:
        file_list = [Path(candidate["module_file"]).name, Path(candidate["test_file"]).name]
        raw_target = str(candidate.get("module_name") or opp.get("target_key") or title)
        after_content = str(candidate.get("code") or "")
        test_snippet = str(candidate.get("test_code") or "").strip()
        if test_snippet:
            after_content = f"{after_content.rstrip()}\n\n# --- Testes ({Path(candidate['test_file']).name}) ---\n{test_snippet}"
        exec_summary = f"Implementação de ferramenta/código ({file_list[0]}) validada com testes automatizados."
    elif route in {"new_skill", "evolution"}:
        skill_slug = str(candidate.get("skill_name") or "")
        file_list = [f"src/factory/skills/{skill_slug}/SKILL.md"]
        raw_target = skill_slug or str(opp.get("target_key") or title)
        after_content = str(candidate.get("skill_content") or "")
        exec_summary = (
            f"Refinamento da habilidade '{skill_slug}' com ganho comprovado em avaliação cega."
            if route == "evolution"
            else f"Criação de nova habilidade '{skill_slug}' para o catálogo da equipe."
        )
    else:
        spec = candidate.get("agent_spec") or {}
        spec_name = str(spec.get("name") or "")
        file_list = [f"agents/{spec_name}/agent.py"]
        raw_target = spec_name or str(opp.get("target_key") or title)
        after_content = json.dumps(spec, ensure_ascii=False, indent=2) if spec else ""
        exec_summary = f"Proposta de novo especialista '{spec_name}': {spec.get('description') or title}"

    target_key = normalize_target_key(raw_target)
    before_content = mask_secrets(str(candidate.get("before_content") or ""))[:8000]
    after_content = mask_secrets(after_content)[:8000]
    pytest_detail = str(review.get("pytest_detail") or "")
    review_summary = str(review.get("summary") or "")
    score_before = candidate.get("baseline")
    score_after = candidate.get("candidate")
    risk_level = "baixo" if route in {"evolution", "new_skill"} else "medio"

    approval_payload: dict[str, Any] = {
        "ticketId": ticket_id,
        "title": title,
        "route": route,
        "targetKey": target_key,
        "sourceTaskId": str(opp.get("source_id") or "") if opp.get("source_kind") == "manual_task" else "",
        "riskLevel": risk_level,
        "executiveSummary": mask_secrets(exec_summary)[:400],
        "proofSummary": mask_secrets(f"{pytest_detail} — {review_summary}".strip(" —"))[:400],
        "scoreBefore": float(score_before) if isinstance(score_before, (int, float)) else None,
        "scoreAfter": float(score_after) if isinstance(score_after, (int, float)) else None,
        "beforeContent": before_content,
        "afterContent": after_content,
        "branch": candidate.get("branch", ""),
        "commit": commit_sha,
        "sandboxProject": candidate.get("project_dir", ""),
        "files": file_list,
        "pytestDetail": pytest_detail,
        "reviewSummary": review_summary,
        "securityGate": review.get("securityGate"),
        "evidenceUrl": opp.get("evidence_url", ""),
        "researchSources": research.get("sources", []),
    }
    if route in {"new_skill", "evolution"}:
        approval_payload["skillName"] = candidate.get("skill_name", "")
        approval_payload["skillDescription"] = candidate.get("description", "")
        approval_payload["skillContent"] = candidate.get("skill_content", "")
        approval_payload["compactContent"] = candidate.get("compact_content", "")
    elif route == "agent_proposal":
        approval_payload["agentSpec"] = candidate.get("agent_spec") or {}
    return approval_payload


def _build_triage_data(
    opp: Mapping[str, Any],
    parsed: Mapping[str, Any],
    title: str,
    *,
    dup_in_memory: bool,
    evolvable_skill: str | None,
) -> tuple[str, dict[str, Any]]:
    preferred_route = str(opp.get("preferred_route") or "").strip().lower()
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
    return verdict, triage_data


async def _record_relay_memory(db_path: Path, ticket_id: str, title: str, review_summary: str) -> None:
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
                    parts=[types.Part(text=f"[Relay Aprovado] {title}\n{review_summary}")],
                ),
            )
        ],
    )
    await SQLiteMemoryService(db_path).add_session_to_memory(mem_session)


async def _discover_opportunity(rt: RelayRuntime, manual_opp: dict[str, Any] | None) -> dict[str, Any] | None:
    if manual_opp is not None:
        return manual_opp
    ctrl = await asyncio.to_thread(get_office_control, rt.db, rt.repo)
    if ctrl["focusMode"] == "manual_only":
        return None
    opportunity = await asyncio.to_thread(_pick_db_opportunity, rt.db)
    if opportunity is None and rt.office_priorities:
        opportunity = await asyncio.to_thread(
            diagnose_office_opportunities, rt.repo, rt.db, priorities=rt.office_priorities,
        )
    if opportunity is None and rt.allow_live_study:
        try:
            await asyncio.wait_for(
                run_study_cycle(
                    rt.db, rt.sandbox, sources=rt.study_sources, max_items_per_cycle=1,
                    interval_seconds=0 if rt.study_sources is not None else 2700,
                ),
                timeout=25.0,
            )
        except _RELAY_ERRORS as err:
            logger.warning("Radar ao vivo falhou durante garimpo (%s).", type(err).__name__)
        opportunity = await asyncio.to_thread(_pick_db_opportunity, rt.db)
    if opportunity is None and rt.sandbox_targets_enabled:
        opportunity = await asyncio.to_thread(
            _pick_sandbox_opportunity, rt.db, rt.sandbox, blocked_projects=rt.blocked_sandbox,
        )
    return opportunity
