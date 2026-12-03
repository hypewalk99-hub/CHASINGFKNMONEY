"""Motor de auto-análise, busca ativa sanitizada e promoção composta em modo self_build."""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.parse
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import httpx

from .agent_factory import (
    AgentSpec,
    create_ir,
    decide_agent_proposal,
    detect_skill_collisions,
    generate_agent,
    list_agent_proposals,
    propose_agent_in_db,
)
from .benchmark_eval import parse_skill_document, validate_skill_integrity
from .db import SQLITE_TIMEOUT
from .estudioso import _unsafe, canonical_url
from .llm import CODE_MODEL, FAST_MODEL, MODEL_ALIASES, TRIAGE_MODEL
from .office_control import (
    get_target_reset_count,
    is_target_quarantined,
    normalize_target_key,
)
from .secrets_scanner import mask_secrets, scan_paths, scan_text
from .ticket_inbox import has_ticket_dedupe_key

logger = logging.getLogger(__name__)

DEFAULT_MAX_PENDING_APPROVALS = 5
_SKILL_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{2,47}$")
_TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,47}$")
_FORBIDDEN_PROMOTION_NAMES = frozenset({
    "guardrails",
    "guardrails.py",
    "panel_api",
    "panel_api.py",
    "agents.md",
    ".env",
    ".git",
})

_PROMOTED_SCHEMA = """
CREATE TABLE IF NOT EXISTS promoted_capabilities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK(kind IN ('skill', 'agent', 'tool', 'evolution')),
    name TEXT NOT NULL,
    summary TEXT NOT NULL,
    overlay_path TEXT NOT NULL,
    branch_name TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_promoted_capabilities_kind
    ON promoted_capabilities(kind, id DESC);
"""

_SEED_SKILL_BLUEPRINTS: tuple[tuple[str, str, str], ...] = (
    (
        "context-budget-guard",
        "Controle de orçamento de tokens e poda determinística de contexto antes de chamadas LLM.",
        "Evitar estouro de janela de contexto e degradação (context rot) em fluxos multi-nó do ADK.",
    ),
    (
        "structured-json-recovery",
        "Validação estrita de saídas JSON com reparo determinístico e fallback tipado Pydantic.",
        "Reduzir reprovações por JSON truncado ou malformado entre Triagem, Coder e Revisor.",
    ),
    (
        "sqlite-wal-concurrency",
        "Padrões seguros de SQLite WAL, busy_timeout, closing e idempotência no Windows 11.",
        "Prevenir WinError 32, locks órfãos e duplicação de efeitos colaterais em replays.",
    ),
)

_SEED_AGENT_BLUEPRINTS: tuple[tuple[str, str, str, str], ...] = (
    (
        "auditor_telemetria_custos",
        FAST_MODEL,
        "Analisa consumo de tokens, latência e cooldowns por alias para sugerir cortes de desperdício.",
        "Inspecione métricas de uso e proponha ajustes objetivos de roteamento, cache e orçamento sem alterar guardrails.",
    ),
    (
        "curador_benchmarks_holdout",
        FAST_MODEL,
        "Converte falhas reais e lições duráveis em novos cenários de verificação e critérios de aceite.",
        "Analise falhas recorrentes da esteira e formule critérios verificáveis, objetivos e anti-overfitting para elevar a régua do time.",
    ),
    (
        "arquiteto_ferramentas_zero_llm",
        CODE_MODEL,
        "Identifica tarefas repetitivas dos agentes que devem virar utilitários determinísticos Python 0-LLM.",
        "Priorize substituir passos repetitivos de parsing, auditoria e indexação por funções Python puras testadas com pytest.",
    ),
)

_SEED_TOOL_BLUEPRINTS: tuple[tuple[str, str, str], ...] = (
    (
        "lesson_pattern_digest",
        "Agrupa lições duráveis por causa raiz e frequência em CPU (0-LLM).",
        "Consolidar durable_lessons do SQLite WAL em ranking determinístico de gargalos.",
    ),
    (
        "skill_catalog_health",
        "Audita integridade de frontmatter, tamanho e ausência de BOM nas skills ativas.",
        "Detectar precocemente drift, colisão de nomes ou excesso de tokens em SKILL.md.",
    ),
    (
        "handoff_bottleneck_stats",
        "Calcula taxa de devolução e tempo médio por estágio em office_handoffs.",
        "Medir objetivamente qual mesa do escritório concentra mais retrabalho.",
    ),
)


def _open_wal(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=max(float(SQLITE_TIMEOUT), 30.0))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _is_reparse(path: Path) -> bool:
    is_junction = getattr(os.path, "isjunction", lambda _: False)
    return path.is_symlink() or bool(is_junction(path))


def overlay_root(repo_path: Path) -> Path:
    root = Path(repo_path).resolve()
    sandbox = root / "sandbox"
    if sandbox.exists() and _is_reparse(sandbox):
        raise ValueError("O diretório sandbox não pode ser symlink ou junction.")
    target = sandbox / "self_build_overlay"
    if target.exists() and _is_reparse(target):
        raise ValueError("self_build_overlay não pode ser symlink ou junction.")
    return target


def ensure_promoted_table(db_path: Path) -> None:
    with closing(_open_wal(db_path)) as conn, conn:
        conn.executescript(_PROMOTED_SCHEMA)


def configured_max_pending_approvals(office_soul: Mapping[str, Any] | None = None) -> int:
    env_raw = os.getenv("OFFICE_MAX_PENDING_APPROVALS", "").strip()
    if env_raw:
        try:
            parsed = int(env_raw)
            if parsed >= 1:
                return parsed
        except ValueError:
            pass
    if isinstance(office_soul, Mapping):
        raw = office_soul.get("max_pending_approvals")
        if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
            return raw
    return DEFAULT_MAX_PENDING_APPROVALS


def count_pending_approvals(db_path: Path) -> int:
    path = Path(db_path)
    if not path.is_file():
        return 0
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=SQLITE_TIMEOUT)) as conn:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='panel_approvals'"
        ).fetchone()
        if not has_table:
            return 0
        return int(conn.execute("SELECT count(*) FROM panel_approvals WHERE status='pending'").fetchone()[0])


def reject_pending_approvals(
    db_path: Path,
    *,
    comment: str = "Rejeitado em lote pelo operador para limpar a fila.",
) -> int:
    path = Path(db_path)
    if not path.is_file():
        return 0
    safe_comment = mask_secrets(comment or "")[:2000]
    decided_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    with closing(_open_wal(path)) as conn, conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "panel_approvals" not in tables:
            return 0
        pending_rows = conn.execute(
            "SELECT id, user_id, session_id, payload_json FROM panel_approvals WHERE status='pending'"
        ).fetchall()
        if not pending_rows:
            return 0
        rejected = conn.execute(
            """UPDATE panel_approvals
               SET status='rejected', decided_at=?, comment=?, result='rejected'
               WHERE status='pending'""",
            (decided_at, safe_comment),
        ).rowcount
        if "task_runs" in tables:
            conn.executemany(
                "UPDATE task_runs SET status='completed' WHERE user_id=? AND session_id=? AND status='paused'",
                [(row["user_id"], row["session_id"]) for row in pending_rows],
            )
        if "office_agent_states" in tables:
            now_ts = datetime.now(timezone.utc).timestamp()
            conn.execute(
                """UPDATE office_agent_states
                   SET status='livre', updated_at=?, updated_at_iso=?
                   WHERE status='aguardando_aprovacao'""",
                (now_ts, decided_at),
            )
        if "agent_activity" in tables:
            conn.execute(
                "UPDATE agent_activity SET status='idle' WHERE status='waiting_approval'"
            )
        if "panel_tasks" in tables:
            task_cols = {r[1] for r in conn.execute("PRAGMA table_info(panel_tasks)").fetchall()}
            if "result_summary" not in task_cols:
                conn.execute("ALTER TABLE panel_tasks ADD COLUMN result_summary TEXT")
            for row in pending_rows:
                try:
                    parsed = json.loads(row["payload_json"] or "{}")
                except (TypeError, ValueError):
                    parsed = {}
                source_task_id = str(parsed.get("sourceTaskId") or "").strip() if isinstance(parsed, dict) else ""
                if source_task_id:
                    conn.execute(
                        """UPDATE panel_tasks
                           SET status='blocked', locked_by=NULL, locked_at=NULL,
                               result_summary=?, updated_at=?
                           WHERE id=?""",
                        (f"Rejeitado em lote: {safe_comment}"[:500], decided_at, source_task_id),
                    )
    return int(rejected)


def update_manual_panel_task_state(
    db_path: Path,
    task_id: str,
    *,
    status: Literal["in_progress", "blocked", "done"],
    locked_by: str | None = None,
    summary: str = "",
) -> bool:
    """Atualiza status, trava e resumo de entrega de uma tarefa criada no Painel."""
    path = Path(db_path)
    if not task_id or not path.is_file():
        return False
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    safe_summary = mask_secrets(summary or "")[:500]
    with closing(_open_wal(path)) as conn, conn:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='panel_tasks'"
        ).fetchone()
        if not has_table:
            return False
        cols = {r[1] for r in conn.execute("PRAGMA table_info(panel_tasks)").fetchall()}
        if "result_summary" not in cols:
            conn.execute("ALTER TABLE panel_tasks ADD COLUMN result_summary TEXT")
        locked_at = now if locked_by else None
        changed = conn.execute(
            """UPDATE panel_tasks
               SET status=?, locked_by=?, locked_at=?, result_summary=?, updated_at=?
               WHERE id=?""",
            (status, mask_secrets(locked_by) if locked_by else None, locked_at, safe_summary, now, task_id),
        ).rowcount
    return changed > 0


def dequeue_manual_panel_task(db_path: Path) -> dict[str, Any] | None:
    """Converte a próxima task 'todo' criada pelo operador no Painel em oportunidade prioritária."""
    path = Path(db_path)
    if not path.is_file():
        return None
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=SQLITE_TIMEOUT)) as ro_conn:
        has_table = ro_conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='panel_tasks'"
        ).fetchone()
        if not has_table:
            return None
        has_todo = ro_conn.execute(
            "SELECT 1 FROM panel_tasks WHERE status='todo' LIMIT 1"
        ).fetchone()
        if not has_todo:
            return None

    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    with closing(_open_wal(path)) as conn, conn:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='panel_tasks'"
        ).fetchone()
        if not has_table:
            return None
        rows = conn.execute(
            """SELECT id, title, description, priority, assigned_agent
               FROM panel_tasks
               WHERE status='todo'
               ORDER BY CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END,
                        created_at ASC, id ASC
               LIMIT 10"""
        ).fetchall()
        for row in rows:
            opp_key = f"manual_task:{row['id']}"
            if has_ticket_dedupe_key(path, opp_key):
                continue
            changed = conn.execute(
                """UPDATE panel_tasks
                   SET status='in_progress', locked_by='estudioso', locked_at=?, updated_at=?
                   WHERE id=? AND status='todo'""",
                (now, now, row["id"]),
            ).rowcount
            if not changed:
                continue
            assigned = str(row["assigned_agent"] or "").strip().lower()
            preferred_route = "office_tool"
            if assigned in {"evolution", "skill"}:
                preferred_route = "evolution"
            elif assigned in {"agent-factory", "new_agent"}:
                preferred_route = "agent_proposal"
            elif assigned == "new_skill":
                preferred_route = "new_skill"
            slug = re.sub(r"[^a-z0-9_]+", "_", str(row["title"]).casefold()).strip("_")[:32] or "manual_tool"
            if slug[0].isdigit():
                slug = f"task_{slug}"
            return {
                "dedupe_key": opp_key,
                "source_kind": "manual_task",
                "source_id": str(row["id"]),
                "target_key": slug,
                "target_partner": assigned or "coder",
                "preferred_route": preferred_route,
                "title": str(row["title"])[:140],
                "problem": str(row["description"] or row["title"])[:1500],
                "evidence_url": "",
                "seed_urls": [],
                "module_name": slug,
            }
    return None


def list_active_skill_names(repo_path: Path) -> set[str]:
    names: set[str] = set()
    for base in (
        Path(repo_path).resolve() / "src" / "factory" / "skills",
        overlay_root(repo_path) / "skills",
    ):
        if not base.is_dir() or _is_reparse(base):
            continue
        for entry in base.iterdir():
            if entry.is_dir() and not entry.name.startswith(".") and (entry / "SKILL.md").is_file():
                names.add(entry.name)
    return names


def list_active_tool_stems(repo_path: Path) -> set[str]:
    stems: set[str] = set()
    for base in (
        Path(repo_path).resolve() / "src" / "factory" / "tools",
        overlay_root(repo_path) / "tools",
    ):
        if not base.is_dir() or _is_reparse(base):
            continue
        for py_file in base.glob("*.py"):
            if py_file.name != "__init__.py" and not py_file.name.startswith("test_"):
                stems.add(py_file.stem)
    return stems


def list_active_agent_names(repo_path: Path, db_path: Path) -> set[str]:
    names: set[str] = set()
    for base in (
        Path(repo_path).resolve() / "agents",
        overlay_root(repo_path) / "agents",
    ):
        if not base.is_dir() or _is_reparse(base):
            continue
        for entry in base.iterdir():
            if entry.is_dir() and not entry.name.startswith(".") and (entry / "agent.py").is_file():
                names.add(entry.name)
    if Path(db_path).is_file():
        for proposal in list_agent_proposals(db_path):
            if proposal.get("status") in {"pending", "approved"}:
                names.add(str(proposal["name"]))
    return names


def _office_diagnostics(db_path: Path) -> dict[str, Any]:
    info: dict[str, Any] = {
        "latest_lesson_id": 0,
        "lessons": [],
        "rejected_handoffs": [],
        "high_fail_alias": "",
        "priority_counts": {},
    }
    if not Path(db_path).is_file():
        return info
    with closing(sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True, timeout=SQLITE_TIMEOUT)) as conn:
        conn.row_factory = sqlite3.Row
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "durable_lessons" in tables:
            rows = conn.execute(
                "SELECT id, root_cause, preventive_rule FROM durable_lessons ORDER BY id DESC LIMIT 5"
            ).fetchall()
            if rows:
                info["latest_lesson_id"] = int(rows[0]["id"])
                info["lessons"] = [
                    f"{row['root_cause']} -> {row['preventive_rule']}" for row in rows
                ]
        if "office_handoffs" in tables:
            rows = conn.execute(
                """SELECT summary FROM office_handoffs
                   WHERE stage IN ('revisor_rejeitado', 'coder_devolvido', 'erro_controlado')
                   ORDER BY id DESC LIMIT 4"""
            ).fetchall()
            info["rejected_handoffs"] = [str(r["summary"]) for r in rows if r["summary"]]
        if "model_usage" in tables:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(model_usage)").fetchall()}
            if {"alias", "requests"}.issubset(cols) or "alias" in cols:
                row = conn.execute(
                    "SELECT alias, COUNT(*) AS c FROM model_usage GROUP BY alias ORDER BY c DESC LIMIT 1"
                ).fetchone()
                if row:
                    info["high_fail_alias"] = f"{row['alias']} ({row['c']} chamadas)"
        if "swarm_tickets" in tables:
            for (dk,) in conn.execute(
                "SELECT dedupe_key FROM swarm_tickets WHERE dedupe_key LIKE 'self:%'"
            ).fetchall():
                parts = str(dk).split(":")
                if len(parts) >= 2:
                    info["priority_counts"][parts[1]] = info["priority_counts"].get(parts[1], 0) + 1
    return info


def has_pending_approval_for_target(db_path: Path, target_key: str) -> bool:
    """Verifica em modo somente leitura se já existe aprovação pendente para o mesmo alvo."""
    key = normalize_target_key(target_key)
    path = Path(db_path)
    if not key or not path.is_file():
        return False
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=SQLITE_TIMEOUT)) as conn:
        conn.row_factory = sqlite3.Row
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='panel_approvals'"
        ).fetchone()
        if not has_table:
            return False
        rows = conn.execute(
            "SELECT summary, payload_json FROM panel_approvals WHERE status='pending'"
        ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        candidates: list[str] = [str(row["summary"] or "")]
        if isinstance(payload, dict):
            for field in ("targetKey", "skillName", "module_name", "title"):
                if payload.get(field):
                    candidates.append(str(payload[field]))
            agent_spec = payload.get("agentSpec")
            if isinstance(agent_spec, dict) and agent_spec.get("name"):
                candidates.append(str(agent_spec["name"]))
        if any(normalize_target_key(c) == key for c in candidates if c):
            return True
    return False


def effective_skill_content_and_hash(repo_path: Path, skill_name: str) -> tuple[str, str]:
    """Lê o conteúdo efetivo da skill (overlay promovido se existir, senão base do repo)."""
    repo = Path(repo_path).resolve()
    candidates = [
        overlay_root(repo) / "skills" / skill_name / "SKILL.md",
        repo / "src" / "factory" / "skills" / skill_name / "SKILL.md",
    ]
    for candidate in candidates:
        if candidate.is_file() and not _is_reparse(candidate):
            try:
                content = candidate.read_text(encoding="utf-8")
                digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]
                return content, digest
            except (OSError, UnicodeError):
                continue
    return "", "empty"


def is_skill_saturated_in_db(
    db_path: Path,
    repo_path: Path,
    skill_name: str,
    *,
    threshold: float = 0.97,
) -> bool:
    """Verifica se a skill já atingiu o teto de nota (>= 0.97) no overlay/histórico atual."""
    path = Path(db_path)
    if not path.is_file():
        return False
    _, current_hash = effective_skill_content_and_hash(repo_path, skill_name)
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=SQLITE_TIMEOUT)) as conn:
        conn.row_factory = sqlite3.Row
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "lab_rounds" in tables:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(lab_rounds)").fetchall()}
            if {"skill_name", "holdout_baseline"}.issubset(cols):
                row = conn.execute(
                    "SELECT holdout_baseline FROM lab_rounds WHERE skill_name=? ORDER BY id DESC LIMIT 1",
                    (skill_name,),
                ).fetchone()
                if row is not None and float(row["holdout_baseline"]) >= threshold:
                    return True
        if "promoted_capabilities" in tables:
            row = conn.execute(
                """SELECT metadata_json FROM promoted_capabilities
                   WHERE kind='evolution' AND name=? ORDER BY id DESC LIMIT 1""",
                (skill_name,),
            ).fetchone()
            if row is not None:
                try:
                    meta = json.loads(row["metadata_json"] or "{}")
                except (TypeError, ValueError):
                    meta = {}
                if isinstance(meta, dict):
                    cand = meta.get("candidate")
                    meta_hash = meta.get("skill_hash")
                    if isinstance(cand, (int, float)) and float(cand) >= threshold:
                        if not meta_hash or meta_hash == current_hash:
                            return True
    return False


def diagnose_office_opportunities(
    repo_path: Path,
    db_path: Path,
    *,
    priorities: Sequence[str] = (),
) -> dict[str, Any] | None:
    """Espelho interno: analisa lições, falhas e lacunas da própria fábrica para gerar evolução contínua."""
    normalized_priorities = [str(p).strip().lower() for p in priorities if str(p).strip()]
    if not normalized_priorities:
        return None

    repo = Path(repo_path).resolve()
    db = Path(db_path).resolve()
    diag = _office_diagnostics(db)
    counts: dict[str, int] = diag["priority_counts"]
    lessons_context = "; ".join(diag["lessons"][:2] or diag["rejected_handoffs"][:2])

    ordered = sorted(
        normalized_priorities,
        key=lambda item: (counts.get(item, 0), normalized_priorities.index(item)),
    )

    active_skills = list_active_skill_names(repo)
    active_tools = list_active_tool_stems(repo)
    active_agents = list_active_agent_names(repo, db)

    for priority in ordered:
        if priority == "evolution":
            from .jobs.holding_lab_job import SKILL_ORDER

            for skill_name in SKILL_ORDER:
                if skill_name not in active_skills:
                    continue
                if is_target_quarantined(db, skill_name) or has_pending_approval_for_target(db, skill_name):
                    continue
                if is_skill_saturated_in_db(db, repo, skill_name):
                    continue
                _, skill_hash = effective_skill_content_and_hash(repo, skill_name)
                reset_count = get_target_reset_count(db, skill_name)
                opp_key = (
                    f"self:evolution:{skill_name}:{skill_hash}"
                    if reset_count == 0
                    else f"self:evolution:{skill_name}:{skill_hash}:r{reset_count}"
                )
                if has_ticket_dedupe_key(db, opp_key):
                    continue
                return {
                    "dedupe_key": opp_key,
                    "source_kind": "self_audit",
                    "source_id": skill_name,
                    "target_key": skill_name,
                    "target_partner": skill_name,
                    "preferred_route": "evolution",
                    "skill_name": skill_name,
                    "title": f"[Auto-Evolução] Refinar skill {skill_name} com lições recentes",
                    "problem": (
                        f"Auto-análise da Holding identificou oportunidade de refinar `{skill_name}`. "
                        f"Evidências internas: {lessons_context or 'elevar precisão e concisão operacional.'}"
                    ),
                    "search_query": f"python agent skill best practices {skill_name}",
                    "evidence_url": "",
                    "seed_urls": [],
                    "module_name": f"evo_{skill_name.replace('-', '_')}",
                }

        elif priority in {"new_skill", "durable_memory"}:
            for slug, desc, goal in _SEED_SKILL_BLUEPRINTS:
                if slug in active_skills:
                    continue
                if is_target_quarantined(db, slug) or has_pending_approval_for_target(db, slug):
                    continue
                opp_key = f"self:new_skill:{slug}"
                if has_ticket_dedupe_key(db, opp_key):
                    continue
                return {
                    "dedupe_key": opp_key,
                    "source_kind": "self_audit",
                    "source_id": slug,
                    "target_key": slug,
                    "target_partner": "skills",
                    "preferred_route": "new_skill",
                    "proposed_skill_name": slug,
                    "proposed_skill_description": desc,
                    "title": f"[Nova Skill] Criar skill interna {slug}",
                    "problem": (
                        f"{goal} Descrição alvo: {desc} "
                        f"Lições internas consideradas: {lessons_context or 'catálogo base sem cobertura específica.'}"
                    ),
                    "search_query": f"llm agent {slug.replace('-', ' ')} python sqlite",
                    "evidence_url": "",
                    "seed_urls": [],
                    "module_name": slug.replace("-", "_"),
                }

        elif priority in {"agent_proposals", "new_agent"}:
            for agent_name, alias, desc, instr in _SEED_AGENT_BLUEPRINTS:
                if agent_name in active_agents:
                    continue
                if is_target_quarantined(db, agent_name) or has_pending_approval_for_target(db, agent_name):
                    continue
                opp_key = f"self:agent_proposals:{agent_name}"
                if has_ticket_dedupe_key(db, opp_key):
                    continue
                return {
                    "dedupe_key": opp_key,
                    "source_kind": "self_audit",
                    "source_id": agent_name,
                    "target_key": agent_name,
                    "target_partner": "agent-factory",
                    "preferred_route": "agent_proposal",
                    "proposed_agent_name": agent_name,
                    "proposed_agent_alias": alias,
                    "proposed_agent_description": desc,
                    "proposed_agent_instruction": instr,
                    "title": f"[Novo Agente] Propor especialista {agent_name}",
                    "problem": (
                        f"Lacuna organizacional detectada na auto-análise: falta especialista `{agent_name}` ({desc}). "
                        f"Contexto interno: {lessons_context or diag['high_fail_alias'] or 'expansão modular da Holding.'}"
                    ),
                    "search_query": f"autonomous agent {agent_name.replace('_', ' ')} evaluation telemetry",
                    "evidence_url": "",
                    "seed_urls": [],
                    "module_name": agent_name,
                }

        elif priority in {"office_tools", "new_tool"}:
            for tool_name, desc, goal in _SEED_TOOL_BLUEPRINTS:
                if tool_name in active_tools:
                    continue
                if is_target_quarantined(db, tool_name) or has_pending_approval_for_target(db, tool_name):
                    continue
                opp_key = f"self:office_tools:{tool_name}"
                if has_ticket_dedupe_key(db, opp_key):
                    continue
                return {
                    "dedupe_key": opp_key,
                    "source_kind": "self_audit",
                    "source_id": tool_name,
                    "target_key": tool_name,
                    "target_partner": "office_tools",
                    "preferred_route": "office_tool",
                    "title": f"[Nova Tool 0-LLM] Implementar src/factory/tools/{tool_name}.py",
                    "problem": (
                        f"{goal} Utilitário alvo: `{tool_name}` ({desc}). "
                        f"Deve ser 100% Python 3.13 stdlib/SQLite WAL determinístico com pytest isolado em tmp_path. "
                        f"Contexto interno: {lessons_context or 'automação 0-LLM do escritório.'}"
                    ),
                    "search_query": f"python sqlite3 wal {tool_name.replace('_', ' ')}",
                    "evidence_url": "",
                    "seed_urls": [],
                    "module_name": tool_name,
                }

    # Caso todos os blueprints iniciais já tenham sido criados, sintetiza nova skill/tool guiada pela última lição.
    if diag["latest_lesson_id"] > 0 and any(p in {"office_tools", "new_tool"} for p in ordered):
        dyn_tool = f"auto_guard_lesson_{diag['latest_lesson_id']}"
        opp_key = f"self:office_tools:{dyn_tool}"
        if (
            dyn_tool not in active_tools
            and not is_target_quarantined(db, dyn_tool)
            and not has_pending_approval_for_target(db, dyn_tool)
            and not has_ticket_dedupe_key(db, opp_key)
        ):
            return {
                "dedupe_key": opp_key,
                "source_kind": "self_audit",
                "source_id": dyn_tool,
                "target_key": dyn_tool,
                "target_partner": "office_tools",
                "preferred_route": "office_tool",
                "title": f"[Auto-Cura #{diag['latest_lesson_id']}] Utilitário preventivo {dyn_tool}",
                "problem": (
                    f"Converter a lição durável #{diag['latest_lesson_id']} em validador Python 0-LLM verificável: "
                    f"{lessons_context}"
                ),
                "search_query": "python ast static validation sqlite wal",
                "evidence_url": "",
                "seed_urls": [],
                "module_name": dyn_tool,
            }
    return None


async def search_external_knowledge(
    query: str,
    limit: int = 3,
    *,
    db_path: Path | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[str]:
    """Busca ativa sanitizada (GitHub + ArXiv) para destravar IterResearch sem chaves pagas."""
    cleaned_terms = re.findall(r"[a-zA-Z0-9_À-ÿ-]{2,}", query or "")
    if not cleaned_terms or limit < 1:
        return []
    compact_query = " ".join(cleaned_terms[:8])
    encoded_gh = urllib.parse.quote_plus(f"{compact_query} language:python")
    encoded_ax = urllib.parse.quote_plus(compact_query)
    urls: list[str] = []
    cached_snippets: list[tuple[str, str]] = []

    headers = {
        "User-Agent": "ChasingFknMoney-SelfBuild/1.0",
        "Accept": "application/json, application/atom+xml, text/xml;q=0.9",
    }
    async with httpx.AsyncClient(timeout=6.0, follow_redirects=False, headers=headers, transport=transport) as client:
        try:
            gh_resp = await client.get(
                f"https://api.github.com/search/repositories?q={encoded_gh}&sort=stars&per_page={min(limit, 5)}"
            )
            if gh_resp.is_success:
                payload = gh_resp.json()
                for item in (payload.get("items") or [])[:limit]:
                    if not isinstance(item, dict):
                        continue
                    raw_url = str(item.get("html_url") or "")
                    desc = str(item.get("description") or item.get("full_name") or "")
                    if not raw_url:
                        continue
                    safe_u = canonical_url(raw_url)
                    if not _unsafe(safe_u) and not _unsafe(desc) and safe_u not in urls:
                        urls.append(safe_u)
                        if desc:
                            cached_snippets.append((safe_u, f"Repositório {item.get('full_name')}: {desc}"))
        except (httpx.HTTPError, OSError, ValueError, KeyError):
            pass

        if len(urls) < limit:
            try:
                ax_resp = await client.get(
                    f"https://export.arxiv.org/api/query?search_query=all:{encoded_ax}&start=0&max_results={min(limit, 5)}"
                )
                if ax_resp.is_success:
                    root = ET.fromstring(ax_resp.text)
                    ns = "{http://www.w3.org/2005/Atom}"
                    for entry in root.findall(f"{ns}entry"):
                        id_el = entry.find(f"{ns}id")
                        title_el = entry.find(f"{ns}title")
                        summary_el = entry.find(f"{ns}summary")
                        if id_el is None or not id_el.text:
                            continue
                        safe_u = canonical_url(id_el.text.strip())
                        snippet = f"{(title_el.text or '').strip()}: {(summary_el.text or '').strip()}"[:900]
                        if not _unsafe(safe_u) and not _unsafe(snippet) and safe_u not in urls:
                            urls.append(safe_u)
                            if snippet.strip(": "):
                                cached_snippets.append((safe_u, snippet))
                        if len(urls) >= limit:
                            break
            except (httpx.HTTPError, OSError, ValueError, ET.ParseError):
                pass

    if db_path is not None and cached_snippets:
        try:
            now = datetime.now(timezone.utc).isoformat()
            with closing(_open_wal(db_path)) as conn, conn:
                conn.execute(
                    """CREATE TABLE IF NOT EXISTS url_fetch_cache (
                        canonical_url TEXT PRIMARY KEY,
                        source_kind TEXT NOT NULL,
                        content_hash TEXT NOT NULL,
                        clean_markdown TEXT NOT NULL,
                        fetched_at TEXT NOT NULL
                    )"""
                )
                for url_item, text_item in cached_snippets:
                    digest = hashlib.sha256(text_item.encode("utf-8")).hexdigest()
                    conn.execute(
                        "INSERT OR IGNORE INTO url_fetch_cache VALUES (?, 'active_search', ?, ?, ?)",
                        (url_item, digest, text_item, now),
                    )
        except sqlite3.Error:
            pass

    return urls[:limit]


def normalize_skill_slug(raw: str, fallback: str = "office-custom-skill") -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", (raw or "").strip().casefold()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)[:48].strip("-")
    if not slug or not slug[0].isalpha():
        slug = f"skill-{slug}" if slug else fallback
    if len(slug) < 3:
        slug = fallback
    return slug if _SKILL_NAME_RE.fullmatch(slug) else fallback


def stage_new_skill(
    staging_root: Path,
    repo_root: Path,
    *,
    skill_name: str,
    description: str,
    body: str,
    compact_body: str = "",
) -> dict[str, Any]:
    """Gera e valida uma nova skill em staging (integridade, colisão, segredos e pytest)."""
    slug = normalize_skill_slug(skill_name)
    if slug in _FORBIDDEN_PROMOTION_NAMES:
        raise ValueError(f"Nome de skill reservado: {slug}")
    collision_roots = [
        Path(repo_root).resolve() / "src" / "factory" / "skills",
        overlay_root(repo_root) / "skills",
    ]
    if detect_skill_collisions(slug, collision_roots):
        raise ValueError(f"A skill {slug!r} colide com uma skill já existente.")

    clean_desc = re.sub(r"\s+", " ", (description or "").strip())[:240] or f"Skill operacional {slug}."
    clean_body = (body or "").strip()
    if len(clean_body) < 60:
        clean_body = f"# {slug}\n\n1. {clean_desc}\n2. Valide entradas, preserve guardrails e comprove com pytest."
    clean_body = clean_body[:3800]
    clean_compact = (compact_body or "").strip()[:700] or (
        f"1. {clean_desc}\n2. Opere em UTF-8 sem BOM, SQLite WAL e valide com pytest EXIT 0."
    )

    skill_doc = (
        f"---\nname: {slug}\ndescription: {json.dumps(clean_desc, ensure_ascii=False)}\n---\n\n"
        f"{clean_body}\n"
    )
    compact_doc = (
        f"---\nname: {slug}\ndescription: {json.dumps(clean_desc[:120], ensure_ascii=False)}\n---\n\n"
        f"{clean_compact}\n"
    )
    if scan_text(skill_doc) or scan_text(compact_doc):
        raise ValueError("Segredo detectado no rascunho da nova skill.")

    target_dir = Path(staging_root).resolve() / "staged_skills" / slug
    if target_dir.exists():
        shutil.rmtree(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    skill_file = target_dir / "SKILL.md"
    compact_file = target_dir / "SKILL.compact.md"
    skill_file.write_text(skill_doc, encoding="utf-8", newline="\n")
    compact_file.write_text(compact_doc, encoding="utf-8", newline="\n")

    ok, _, detail = validate_skill_integrity(slug, skill_file)
    if not ok:
        raise ValueError(f"Nova skill reprovada na integridade: {detail}")

    test_file = target_dir / "test_staged_skill.py"
    test_file.write_text(
        "from pathlib import Path\n\n"
        "def test_skill_files_valid():\n"
        "    here = Path(__file__).parent\n"
        "    raw = (here / 'SKILL.md').read_bytes()\n"
        "    assert not raw.startswith(b'\\xef\\xbb\\xbf')\n"
        "    text = raw.decode('utf-8')\n"
        f"    assert 'name: {slug}' in text\n"
        "    assert 80 <= len(text) <= 4600\n"
        "    assert (here / 'SKILL.compact.md').is_file()\n",
        encoding="utf-8",
        newline="\n",
    )
    pytest_ok, pytest_detail = _run_isolated_pytest(target_dir, test_file.name, repo_root=repo_root)
    return {
        "route": "new_skill",
        "skill_name": slug,
        "description": clean_desc,
        "skill_file": str(skill_file),
        "compact_file": str(compact_file),
        "skill_content": skill_doc,
        "compact_content": compact_doc,
        "pytest_ok": pytest_ok,
        "pytest_detail": pytest_detail,
    }


def stage_agent_proposal(
    staging_root: Path,
    repo_root: Path,
    db_path: Path,
    *,
    name: str,
    model_alias: str,
    description: str,
    instruction: str,
) -> dict[str, Any]:
    """Valida AgentSpec/IR, gera especialista em staging e executa seu smoke test real com pytest."""
    clean_name = re.sub(r"[^a-z0-9_]+", "_", (name or "").strip().casefold()).strip("_")[:46]
    if not clean_name or not clean_name[0].isalpha():
        clean_name = f"esp_{clean_name}" if clean_name else "especialista_holding"
    clean_name = clean_name[:47]
    if clean_name in list_active_agent_names(repo_root, db_path):
        raise ValueError(f"Especialista {clean_name!r} já existe ou já possui proposta ativa.")

    alias = model_alias if model_alias in MODEL_ALIASES else FAST_MODEL
    spec = AgentSpec(
        name=clean_name,
        model_alias=alias,
        description=(description or f"Especialista autônomo {clean_name}")[:900],
        instruction=(instruction or "Analise evidências verificáveis e entregue recomendações objetivas.")[:4000],
    )
    create_ir(spec)
    if scan_text(spec.description) or scan_text(spec.instruction):
        raise ValueError("Segredo detectado na especificação do agente.")

    agents_stage = Path(staging_root).resolve() / "staged_agents"
    if agents_stage.exists():
        shutil.rmtree(agents_stage)
    agents_stage.mkdir(parents=True, exist_ok=True)
    generated_dir = generate_agent(spec, agents_stage)
    pytest_ok, pytest_detail = _run_isolated_pytest(
        generated_dir, "test_generated_agent.py", repo_root=repo_root
    )
    return {
        "route": "agent_proposal",
        "agent_spec": spec.model_dump(),
        "generated_dir": str(generated_dir),
        "pytest_ok": pytest_ok,
        "pytest_detail": pytest_detail,
    }


def _run_isolated_pytest(work_dir: Path, test_filename: str, *, repo_root: Path) -> tuple[bool, str]:
    env = {
        k: os.environ[k]
        for k in ("PATH", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "USERPROFILE")
        if k in os.environ
    }
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    src_root = Path(__file__).resolve().parents[1]
    repo_src = Path(repo_root).resolve() / "src"
    python_paths = [str(work_dir)]
    if repo_src.is_dir():
        python_paths.append(str(repo_src))
    python_paths.append(str(src_root))
    env["PYTHONPATH"] = os.pathsep.join(python_paths)

    with tempfile.TemporaryDirectory(prefix="selfbuild-pytest-") as tmp_base:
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
                test_filename,
            ],
            cwd=work_dir,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    if proc.returncode == 0:
        tail = (proc.stdout or "pytest EXIT 0").strip().splitlines()[-1]
        return True, f"pytest EXIT 0 ({tail})"
    lines = [ln.strip() for ln in (proc.stdout + "\n" + proc.stderr).splitlines() if ln.strip()]
    return False, " | ".join(lines[:5])[:500]


def consult_promoted_specialists(repo_path: Path, db_path: Path, topic: str, *, limit: int = 2) -> list[str]:
    """Retorna diretrizes concisas de especialistas já promovidos quando houver afinidade com o tema."""
    terms = {w.casefold() for w in re.findall(r"[a-zA-Z0-9_À-ÿ]{3,}", topic or "")}
    if not terms or not Path(db_path).is_file():
        return []
    candidates: list[tuple[int, str, str]] = []
    for prop in list_agent_proposals(db_path, status="approved"):
        name = str(prop.get("name") or "")
        desc = str(prop.get("description") or "")
        bag = {w.casefold() for w in re.findall(r"[a-zA-Z0-9_À-ÿ]{3,}", f"{name.replace('_', ' ')} {desc}")}
        overlap = len(terms & bag)
        if overlap > 0:
            candidates.append((overlap, name, desc))
    with closing(sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True, timeout=SQLITE_TIMEOUT)) as conn:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='promoted_capabilities'"
        ).fetchone()
        if has_table:
            for name, summary, meta_raw in conn.execute(
                "SELECT name, summary, metadata_json FROM promoted_capabilities WHERE kind='agent'"
            ).fetchall():
                bag = {w.casefold() for w in re.findall(r"[a-zA-Z0-9_À-ÿ]{3,}", f"{name} {summary}")}
                overlap = len(terms & bag)
                if overlap > 0 and not any(c[1] == name for c in candidates):
                    meta = json.loads(meta_raw or "{}")
                    instr = str(meta.get("instruction") or summary)[:240]
                    candidates.append((overlap, str(name), instr))
    candidates.sort(key=lambda item: (-item[0], item[1]))
    return [f"[Especialista {name}]: {desc[:240]}" for _, name, desc in candidates[:limit]]


def _rebuild_overlay_skill_index(ov_skills_dir: Path, repo_root: Path) -> None:
    ov_skills_dir.mkdir(parents=True, exist_ok=True)
    skills_list: list[dict[str, Any]] = []
    for entry in sorted(ov_skills_dir.iterdir(), key=lambda p: p.name):
        if not entry.is_dir() or entry.name.startswith(".") or _is_reparse(entry):
            continue
        skill_md = entry / "SKILL.md"
        if not skill_md.is_file() or _is_reparse(skill_md):
            continue
        _, meta, _ = parse_skill_document(skill_md)
        skills_list.append({
            "name": str(meta.get("name") or entry.name),
            "source": "factory",
            "path": skill_md.relative_to(repo_root).as_posix(),
            "description": str(meta.get("description") or ""),
            "hasReferences": (entry / "references").is_dir(),
            "hasCompact": (entry / "SKILL.compact.md").is_file(),
        })
    index_file = ov_skills_dir / "index.json"
    index_file.write_text(
        json.dumps({"skills": skills_list}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _create_isolated_git_branch(
    repo_root: Path,
    branch_name: str,
    files_to_write: Mapping[str, str],
    commit_message: str,
) -> str:
    """Cria branch feat/self-* via git worktree temporário sem tocar na working tree principal."""
    repo = Path(repo_root).resolve()
    if not (repo / ".git").exists():
        return ""
    for rel_path in files_to_write:
        norm_parts = [p.casefold() for p in Path(rel_path).parts]
        if any(p in _FORBIDDEN_PROMOTION_NAMES or p.startswith(".env") or ".db" in p for p in norm_parts):
            raise ValueError(f"Caminho protegido bloqueado na promoção Git: {rel_path}")
        if not rel_path.startswith(("src/factory/skills/", "src/factory/tools/", "tests/", "agents/")):
            raise ValueError(f"Escopo Git não autorizado para auto-promoção: {rel_path}")

    env = os.environ.copy()
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")

    def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=25,
            check=False,
        )

    head_proc = _run_git(repo, "rev-parse", "--verify", "HEAD^{commit}")
    if head_proc.returncode != 0:
        return ""

    tmp_parent = Path(tempfile.mkdtemp(prefix="selfbuild-wt-"))
    wt_dir = tmp_parent / "wt"
    try:
        added = _run_git(repo, "worktree", "add", "--detach", str(wt_dir), head_proc.stdout.strip())
        if added.returncode != 0:
            return ""
        switched = _run_git(wt_dir, "switch", "-C", branch_name)
        if switched.returncode != 0:
            return ""
        _run_git(wt_dir, "config", "user.name", "Factory Self-Build")
        _run_git(wt_dir, "config", "user.email", "factory@localhost")
        rel_list: list[str] = []
        for rel_path, content in files_to_write.items():
            dest = (wt_dir / rel_path).resolve()
            if not dest.is_relative_to(wt_dir.resolve()):
                raise ValueError("Escape de worktree bloqueado.")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8", newline="\n")
            rel_list.append(rel_path)
        _run_git(wt_dir, "add", "--", *rel_list)
        if _run_git(wt_dir, "status", "--porcelain").stdout.strip():
            committed = _run_git(wt_dir, "commit", "-m", commit_message)
            if committed.returncode != 0:
                return ""
        return branch_name
    finally:
        _run_git(repo, "worktree", "remove", "--force", str(wt_dir))
        _run_git(repo, "worktree", "prune")
        shutil.rmtree(tmp_parent, ignore_errors=True)


def promote_approved_capability(
    repo_root: Path,
    db_path: Path,
    payload: Mapping[str, Any],
    *,
    create_git_branch: bool = True,
) -> dict[str, Any] | None:
    """Promove imediatamente para o runtime overlay + registra em SQLite + cria branch feat/self-*."""
    if not isinstance(payload, Mapping):
        return None
    route = str(payload.get("route") or "").strip()
    ticket_id = str(payload.get("ticketId") or "").strip()
    if route not in {"new_skill", "agent_proposal", "office_tool", "evolution"} or not ticket_id:
        return None

    repo = Path(repo_root).resolve()
    db = Path(db_path).resolve()
    ov = overlay_root(repo)
    ensure_promoted_table(db)

    safe_ticket = re.sub(r"[^a-zA-Z0-9_-]+", "-", ticket_id).strip("-")[:36] or "item"
    branch_target = f"feat/self-{safe_ticket}"
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    files_for_branch: dict[str, str] = {}
    kind = ""
    cap_name = ""
    overlay_rel = ""
    meta: dict[str, Any] = {}

    if route == "new_skill":
        slug = normalize_skill_slug(str(payload.get("skillName") or ""))
        skill_content = str(payload.get("skillContent") or "")
        compact_content = str(payload.get("compactContent") or "")
        if not skill_content.strip() or scan_text(skill_content) or scan_text(compact_content):
            raise ValueError("Conteúdo de skill inválido ou inseguro para promoção.")
        dest_dir = ov / "skills" / slug
        dest_dir.mkdir(parents=True, exist_ok=True)
        skill_file = dest_dir / "SKILL.md"
        skill_file.write_text(skill_content, encoding="utf-8", newline="\n")
        if compact_content.strip():
            (dest_dir / "SKILL.compact.md").write_text(compact_content, encoding="utf-8", newline="\n")
        ok, _, detail = validate_skill_integrity(slug, skill_file)
        if not ok:
            shutil.rmtree(dest_dir, ignore_errors=True)
            raise ValueError(f"Promoção de skill bloqueada: {detail}")
        _rebuild_overlay_skill_index(ov / "skills", repo)
        kind = "skill"
        cap_name = slug
        overlay_rel = skill_file.relative_to(repo).as_posix()
        files_for_branch[f"src/factory/skills/{slug}/SKILL.md"] = skill_content
        if compact_content.strip():
            files_for_branch[f"src/factory/skills/{slug}/SKILL.compact.md"] = compact_content
        meta = {"description": str(payload.get("skillDescription") or "")}

    elif route == "evolution":
        slug = normalize_skill_slug(str(payload.get("skillName") or ""))
        evo_branch = str(payload.get("branch") or "").strip()
        skill_content = str(payload.get("skillContent") or "")
        if not skill_content and evo_branch and (repo / ".git").exists():
            proc = subprocess.run(
                ["git", "-C", str(repo), "show", f"{evo_branch}:src/factory/skills/{slug}/SKILL.md"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
            if proc.returncode == 0:
                skill_content = proc.stdout
        if not skill_content.strip() or scan_text(skill_content):
            return None
        dest_dir = ov / "skills" / slug
        dest_dir.mkdir(parents=True, exist_ok=True)
        skill_file = dest_dir / "SKILL.md"
        skill_file.write_text(skill_content, encoding="utf-8", newline="\n")
        ok, _, detail = validate_skill_integrity(slug, skill_file)
        if not ok:
            shutil.rmtree(dest_dir, ignore_errors=True)
            raise ValueError(f"Evolução de skill bloqueada: {detail}")
        _rebuild_overlay_skill_index(ov / "skills", repo)
        kind = "evolution"
        cap_name = slug
        overlay_rel = skill_file.relative_to(repo).as_posix()
        branch_target = evo_branch or branch_target
        skill_hash = hashlib.sha256(skill_content.encode("utf-8")).hexdigest()[:12]
        meta = {
            "source_branch": evo_branch,
            "candidate": payload.get("scoreAfter"),
            "skill_hash": skill_hash,
        }

    elif route == "agent_proposal":
        raw_spec = payload.get("agentSpec")
        if not isinstance(raw_spec, Mapping):
            raise ValueError("agentSpec ausente na promoção de especialista.")
        spec = AgentSpec.model_validate(dict(raw_spec))
        create_ir(spec)
        propose_agent_in_db(db, spec, source_url=str(payload.get("evidenceUrl") or ""))
        pending = [
            item for item in list_agent_proposals(db, status="pending")
            if item.get("name") == spec.name
        ]
        ov_agents = ov / "agents"
        ov_agents.mkdir(parents=True, exist_ok=True)
        if pending:
            decided = decide_agent_proposal(
                db, int(pending[0]["id"]), approved=True, output_root=ov_agents
            )
            agent_dir = Path(str(decided["output_dir"]))
        else:
            agent_dir = ov_agents / spec.name
            if not agent_dir.exists():
                agent_dir = generate_agent(spec, ov_agents)
        kind = "agent"
        cap_name = spec.name
        overlay_rel = agent_dir.relative_to(repo).as_posix()
        for fname in ("agent.py", "__init__.py", "SKILL.md", "test_generated_agent.py"):
            fpath = agent_dir / fname
            if fpath.is_file():
                files_for_branch[f"agents/{spec.name}/{fname}"] = fpath.read_text(encoding="utf-8")
        meta = {"model_alias": spec.model_alias, "instruction": spec.instruction[:600]}

    elif route == "office_tool":
        sandbox_proj = Path(str(payload.get("sandboxProject") or "")).resolve()
        sandbox_base = (repo / "sandbox").resolve()
        if not sandbox_proj.is_dir() or not sandbox_proj.is_relative_to(sandbox_base):
            raise ValueError("Projeto de origem fora do sandbox autorizado.")
        files = [str(f) for f in (payload.get("files") or []) if isinstance(f, str)]
        if len(files) < 2:
            raise ValueError("Tool exige módulo e arquivo de teste.")
        mod_file = (sandbox_proj / Path(files[0]).name).resolve()
        tst_file = (sandbox_proj / Path(files[1]).name).resolve()
        if not mod_file.is_file() or not tst_file.is_file():
            raise ValueError("Arquivos validados da tool não encontrados no sandbox.")
        if mod_file.stem.casefold() in _FORBIDDEN_PROMOTION_NAMES or not _TOOL_NAME_RE.fullmatch(mod_file.stem):
            raise ValueError(f"Nome de tool inválido para promoção: {mod_file.name}")
        if scan_paths((mod_file, tst_file)):
            raise ValueError("Segredo detectado na tool candidata.")
        mod_text = mod_file.read_text(encoding="utf-8")
        tst_text = tst_file.read_text(encoding="utf-8")
        ast.parse(mod_text)
        ast.parse(tst_text)

        ov_tools = ov / "tools"
        ov_tools.mkdir(parents=True, exist_ok=True)
        dest_mod = ov_tools / mod_file.name
        dest_tst = ov_tools / tst_file.name
        dest_mod.write_text(mod_text, encoding="utf-8", newline="\n")
        dest_tst.write_text(tst_text, encoding="utf-8", newline="\n")
        kind = "tool"
        cap_name = mod_file.stem
        overlay_rel = dest_mod.relative_to(repo).as_posix()
        files_for_branch[f"src/factory/tools/{mod_file.name}"] = mod_text
        files_for_branch[f"tests/test_auto_{mod_file.stem}.py"] = (
            tst_text.replace(f"from {mod_file.stem} import", f"from factory.tools.{mod_file.stem} import")
            .replace(f"import {mod_file.stem}", f"from factory.tools import {mod_file.stem}")
        )
        meta = {"test_file": dest_tst.relative_to(repo).as_posix()}

    created_branch = branch_target if route == "evolution" else ""
    if create_git_branch and files_for_branch and route != "evolution":
        created_branch = _create_isolated_git_branch(
            repo,
            branch_target,
            files_for_branch,
            f"feat(self-build): promote {kind} {cap_name} ({safe_ticket})",
        )

    dedupe_key = f"promoted:{kind}:{cap_name}:{safe_ticket}"
    summary = mask_secrets(str(payload.get("title") or f"{kind}:{cap_name}"))[:300]
    with closing(_open_wal(db)) as conn, conn:
        conn.execute(
            """INSERT OR REPLACE INTO promoted_capabilities
               (dedupe_key, kind, name, summary, overlay_path, branch_name, metadata_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                dedupe_key,
                kind,
                cap_name,
                summary,
                overlay_rel,
                created_branch,
                json.dumps(meta, ensure_ascii=False),
                now,
            ),
        )

    return {
        "promoted": True,
        "kind": kind,
        "name": cap_name,
        "overlayPath": overlay_rel,
        "branch": created_branch,
    }
