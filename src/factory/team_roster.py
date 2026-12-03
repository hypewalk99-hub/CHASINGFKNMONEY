"""Diretório vivo da equipe, delegação anti-loop entre colegas e Mural de Ideias."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .agent_memory import AGENT_SKILL_WALLET, normalize_memory_agent
from .db import SQLITE_TIMEOUT
from .guardrails import _has_injection
from .panel.common import _ensure_runtime_tables
from .secrets_scanner import mask_secrets
from .ticket_inbox import _connect as _inbox_connect, set_agent_desk_state

IDEA_CATEGORIES: tuple[str, ...] = (
    "melhoria_escritorio",
    "novo_agente",
    "nova_ferramenta",
    "nova_skill",
)
IDEA_EFFORTS: tuple[str, ...] = ("baixo", "médio", "alto")
IDEA_RATE_LIMIT_SECONDS = 7200.0
DELEGATION_COOLDOWN_SECONDS = 1800.0

TEAM_ROSTER: dict[str, dict[str, Any]] = {
    "estudioso": {
        "name": "estudioso",
        "displayName": "Estudioso",
        "role": "Radar Web/YouTube e Descoberta",
        "specialty": "Garimpar fontes externas, tendências e oportunidades práticas de melhoria.",
        "skills": AGENT_SKILL_WALLET["estudioso"],
        "whenToTrigger": "Quando precisar descobrir novidades externas, referências ou tendências técnicas.",
        "autonomousMission": "Executar radar leve web/YouTube e propor ideias de alto retorno sem repetir temas.",
    },
    "triagem": {
        "name": "triagem",
        "displayName": "Triagem",
        "role": "Filtro Scout e Priorização",
        "specialty": "Limpar duplicatas, aplicar filtro PULAR/SALVAR e organizar a fila.",
        "skills": AGENT_SKILL_WALLET["triagem"],
        "whenToTrigger": "Quando houver excesso de demandas abertas ou dúvida de rota/prioridade.",
        "autonomousMission": "Consolidar a fila de encomendas, remover ruído e priorizar o que destrava valor.",
    },
    "pesquisador": {
        "name": "pesquisador",
        "displayName": "Pesquisador",
        "role": "Investigação Profunda com Evidências",
        "specialty": "Transformar hipóteses em especificações citáveis com fontes rastreáveis.",
        "skills": AGENT_SKILL_WALLET["pesquisador"],
        "whenToTrigger": "Quando um achado precisar de provas, URLs confiáveis ou benchmark antes de codar.",
        "autonomousMission": "Aprofundar achados do Estudioso e gerar dossiês objetivos na memória.",
    },
    "coder": {
        "name": "coder",
        "displayName": "Coder",
        "role": "Engenharia Python/Sandbox e Testes",
        "specialty": "Construir tools, scripts e correções Python 3.13 UTF-8 no sandbox isolado.",
        "skills": AGENT_SKILL_WALLET["coder"],
        "whenToTrigger": "Quando houver encomenda ou ideia aprovada pronta para implementação com pytest.",
        "autonomousMission": "Implementar encomendas/ideias aprovadas em sandbox isolado (Monty/jail + pytest).",
    },
    "evolution": {
        "name": "evolution",
        "displayName": "Evolution",
        "role": "Evolução Determinística de Skills",
        "specialty": "Otimizar skills abaixo de 97% usando holdout e skill_evolver em staging.",
        "skills": AGENT_SKILL_WALLET["evolution"],
        "whenToTrigger": "Quando uma skill do catálogo precisar ganhar precisão mensurável sem saturação.",
        "autonomousMission": "Avaliar skills < 97% via skill_evolver em staging/overlay sem tocar main.",
    },
    "revisor": {
        "name": "revisor",
        "displayName": "Revisor",
        "role": "Portão de Segurança e Auditoria Executiva",
        "specialty": "Auditar AST, SAST (Ruff/Bandit/segredos), pytest e preparar o Card do CEO.",
        "skills": AGENT_SKILL_WALLET["revisor"],
        "whenToTrigger": "Antes de enviar qualquer entrega ou mudança de código para o CEO.",
        "autonomousMission": "Auditar entregas pendentes com security_gate e consolidar provas objetivas.",
    },
}

TEAM_SCHEMA = """
CREATE TABLE IF NOT EXISTS office_ideas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    proposed_by TEXT NOT NULL,
    category TEXT NOT NULL CHECK(category IN ('melhoria_escritorio','novo_agente','nova_ferramenta','nova_skill')),
    title TEXT NOT NULL,
    benefit TEXT NOT NULL,
    effort TEXT NOT NULL DEFAULT 'médio',
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','dismissed')),
    task_id TEXT,
    decision_reason TEXT NOT NULL DEFAULT '',
    created_at_epoch REAL NOT NULL,
    created_at TEXT NOT NULL,
    decided_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_office_ideas_status_created
    ON office_ideas(status, created_at_epoch DESC);

CREATE TABLE IF NOT EXISTS office_delegations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    from_agent TEXT NOT NULL,
    to_agent TEXT NOT NULL,
    title TEXT NOT NULL,
    brief TEXT NOT NULL,
    task_id TEXT NOT NULL,
    created_at_epoch REAL NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_office_delegations_pair_time
    ON office_delegations(from_agent, to_agent, created_at_epoch DESC);
"""


def ensure_team_tables(db_path: Path) -> sqlite3.Connection:
    """Abre conexão SQLite WAL garantindo tabelas de delegação e Mural de Ideias."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _ensure_runtime_tables(path)
    conn = sqlite3.connect(path, timeout=max(float(SQLITE_TIMEOUT), 30.0))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(TEAM_SCHEMA)
    return conn


def _iso_from_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _norm_title_key(prefix: str, title: str) -> str:
    collapsed = " ".join((title or "").casefold().split())
    digest = hashlib.sha256(collapsed.encode("utf-8")).hexdigest()[:24]
    return f"{prefix}:{digest}"


def render_team_roster_block(agent_name: str) -> str:
    """Renderiza o diretório vivo da equipe para o bloco `equipe` da Memória Nuclear."""
    canon = normalize_memory_agent(agent_name)
    self_entry = TEAM_ROSTER[canon]
    peers = []
    for name, meta in TEAM_ROSTER.items():
        if name == canon:
            continue
        peers.append(f"{meta['displayName']} ({meta['role']} — acionar: {meta['whenToTrigger']})")
    return (
        f"Minha missão autônoma: {self_entry['autonomousMission']} "
        f"Colegas disponíveis via `delegate_to_teammate`: "
        + " | ".join(peers)
        + ". Para sugerir melhorias ao CEO sem interromper, use `propose_office_idea`."
    )


def record_office_event(
    db_path: Path,
    *,
    ticket_id: str,
    from_agent: str,
    to_agent: str,
    stage: str,
    status: str,
    summary: str,
    ticket_title: str = "",
    payload: dict[str, Any] | None = None,
    dedupe_key: str,
    now: float | None = None,
) -> None:
    """Registra evento na timeline `office_handoffs` sem exigir ticket bloqueado na fila."""
    ts = time.time() if now is None else float(now)
    iso = _iso_from_ts(ts)
    with closing(_inbox_connect(Path(db_path))) as conn, conn:
        conn.execute(
            """INSERT OR IGNORE INTO office_handoffs
               (dedupe_key, ticket_id, ticket_title, from_agent, to_agent, stage, status, summary, payload_json, attempt, created_at, created_at_iso)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)""",
            (
                dedupe_key,
                mask_secrets(ticket_id),
                mask_secrets(ticket_title),
                mask_secrets(from_agent),
                mask_secrets(to_agent),
                mask_secrets(stage),
                status,
                mask_secrets(summary),
                json.dumps(payload or {}, ensure_ascii=False),
                ts,
                iso,
            ),
        )


def delegate_to_teammate(
    db_path: Path,
    from_agent: str,
    target_agent: str,
    title: str,
    brief: str,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Delega tarefa real para um colega com deduplicação e bloqueio anti-loop."""
    src = normalize_memory_agent(from_agent)
    dst = normalize_memory_agent(target_agent)
    if src == dst:
        return {"ok": False, "reason": "self_delegation", "message": "Não é permitido delegar para si mesmo."}

    clean_title = mask_secrets(" ".join((title or "").split()))[:200]
    clean_brief = mask_secrets((brief or "").strip())[:2000]
    if not clean_title or not clean_brief:
        raise ValueError("title e brief são obrigatórios para delegação.")
    if _has_injection(clean_title) or _has_injection(clean_brief):
        raise ValueError("Delegação bloqueada por padrão suspeito de prompt injection.")

    ts = time.time() if now is None else float(now)
    iso = _iso_from_ts(ts)
    dedupe = _norm_title_key(f"del:{src}->{dst}", clean_title)

    with closing(ensure_team_tables(db_path)) as conn, conn:
        dup = conn.execute(
            "SELECT task_id FROM office_delegations WHERE dedupe_key = ?",
            (dedupe,),
        ).fetchone()
        if dup is not None:
            return {
                "ok": False,
                "reason": "duplicate_delegation",
                "taskId": str(dup["task_id"]),
                "message": "Delegação equivalente já registrada.",
            }

        reverse_recent = conn.execute(
            """SELECT id FROM office_delegations
               WHERE from_agent = ? AND to_agent = ? AND created_at_epoch >= ?
               LIMIT 1""",
            (dst, src, ts - DELEGATION_COOLDOWN_SECONDS),
        ).fetchone()
        if reverse_recent is not None:
            return {
                "ok": False,
                "reason": "loop_blocked",
                "message": f"Loop entre {src} e {dst} bloqueado na janela de cooldown.",
            }

        task_id = f"del-{uuid.uuid4().hex[:12]}"
        desc = f"[Delegado por {src}]\n{clean_brief}"
        conn.execute(
            """INSERT INTO panel_tasks
               (id, title, description, status, priority, assigned_agent, created_at, updated_at)
               VALUES (?, ?, ?, 'todo', 'medium', ?, ?, ?)""",
            (task_id, clean_title, desc, dst, iso, iso),
        )
        conn.execute(
            """INSERT INTO office_delegations
               (dedupe_key, from_agent, to_agent, title, brief, task_id, created_at_epoch, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (dedupe, src, dst, clean_title, clean_brief, task_id, ts, iso),
        )

    record_office_event(
        db_path,
        ticket_id=task_id,
        from_agent=src,
        to_agent=dst,
        stage="delegacao_equipe",
        status="aguardando_revisao",
        summary=f"{src} delegou para {dst}: {clean_title}",
        ticket_title=clean_title,
        payload={"source": "delegate_to_teammate", "brief": clean_brief[:300]},
        dedupe_key=f"handoff:{dedupe}",
        now=ts,
    )
    from .living_dispatch import enqueue_agent_wakeup

    enqueue_agent_wakeup(
        db_path,
        dst,
        task_id=task_id,
        source="delegation",
        reason=clean_title,
        payload={"fromAgent": src},
        idempotency_key=f"wake-del:{task_id}",
        now=ts,
    )
    return {
        "ok": True,
        "taskId": task_id,
        "fromAgent": src,
        "targetAgent": dst,
        "title": clean_title,
    }


def propose_office_idea(
    db_path: Path,
    proposed_by: str,
    category: str,
    title: str,
    benefit: str,
    effort: str = "médio",
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Registra proposta no Mural de Ideias com limite de 1 ideia/2h por agente e dedupe por título."""
    proposer = normalize_memory_agent(proposed_by)
    cat = (category or "").strip().casefold()
    if cat not in IDEA_CATEGORIES:
        raise ValueError(f"Categoria inválida ({cat!r}). Use: {', '.join(IDEA_CATEGORIES)}.")
    norm_effort = (effort or "médio").strip().casefold()
    if norm_effort not in {"baixo", "medio", "médio", "alto"}:
        norm_effort = "médio"
    if norm_effort == "medio":
        norm_effort = "médio"

    clean_title = mask_secrets(" ".join((title or "").split()))[:180]
    clean_benefit = mask_secrets(" ".join((benefit or "").split()))[:400]
    if not clean_title or not clean_benefit:
        raise ValueError("title e benefit são obrigatórios.")
    if _has_injection(clean_title) or _has_injection(clean_benefit):
        raise ValueError("Ideia bloqueada por padrão suspeito de prompt injection.")

    ts = time.time() if now is None else float(now)
    iso = _iso_from_ts(ts)
    dedupe = _norm_title_key("idea", clean_title)

    with closing(ensure_team_tables(db_path)) as conn, conn:
        dup = conn.execute("SELECT id, status FROM office_ideas WHERE dedupe_key = ?", (dedupe,)).fetchone()
        if dup is not None:
            return {
                "ok": False,
                "reason": "duplicate_title",
                "ideaId": int(dup["id"]),
                "message": "Já existe uma ideia com título equivalente no Mural.",
            }

        recent = conn.execute(
            """SELECT id, created_at_epoch FROM office_ideas
               WHERE proposed_by = ? AND created_at_epoch > ?
               ORDER BY created_at_epoch DESC LIMIT 1""",
            (proposer, ts - IDEA_RATE_LIMIT_SECONDS),
        ).fetchone()
        if recent is not None:
            wait_min = max(1, int((float(recent["created_at_epoch"]) + IDEA_RATE_LIMIT_SECONDS - ts) // 60))
            return {
                "ok": False,
                "reason": "rate_limit_2h",
                "retryAfterMinutes": wait_min,
                "message": f"Limite anti-spam: {proposer} já propôs uma ideia nas últimas 2h.",
            }

        cursor = conn.execute(
            """INSERT INTO office_ideas
               (dedupe_key, proposed_by, category, title, benefit, effort, status, created_at_epoch, created_at)
               VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
            (dedupe, proposer, cat, clean_title, clean_benefit, norm_effort, ts, iso),
        )
        idea_id = int(cursor.lastrowid)

    return {
        "ok": True,
        "ideaId": idea_id,
        "proposedBy": proposer,
        "category": cat,
        "title": clean_title,
        "benefit": clean_benefit,
        "effort": norm_effort,
        "status": "pending",
    }


def build_team_collaboration_tools(db_path: Path, agent_name: str) -> list[Callable]:
    """Cria as ferramentas seguras de delegação e Mural de Ideias para um especialista."""
    canon = normalize_memory_agent(agent_name)

    def tool_delegate_to_teammate(target_agent: str, title: str, brief: str) -> dict[str, Any]:
        """Delega tarefa objetiva para um colega do squad (`estudioso`, `triagem`, `pesquisador`, `coder`, `evolution`, `revisor`)."""
        return delegate_to_teammate(db_path, canon, target_agent, title, brief)

    tool_delegate_to_teammate.__name__ = "delegate_to_teammate"

    def tool_propose_office_idea(
        category: str,
        title: str,
        benefit: str,
        effort: str = "médio",
    ) -> dict[str, Any]:
        """Propõe melhoria no Mural de Ideias do CEO (`melhoria_escritorio`, `novo_agente`, `nova_ferramenta`, `nova_skill`)."""
        return propose_office_idea(db_path, canon, category, title, benefit, effort)

    tool_propose_office_idea.__name__ = "propose_office_idea"
    return [tool_delegate_to_teammate, tool_propose_office_idea]
