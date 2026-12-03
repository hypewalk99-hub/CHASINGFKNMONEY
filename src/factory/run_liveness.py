"""Classificador `run-liveness` anti-embromação inspirado no Paperclip."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

_PLANNING_ONLY_RE = re.compile(
    r"(?im)"
    r"(?:\b(?:vou|irei|pretendo|planejo|pr[oó]ximo passo|em seguida vou|"
    r"posso investigar|preciso verificar|vamos checar|a seguir vou)\b)"
    r"|(?:^\s*(?:pr[oó]ximos?\s+passos?|next steps?|plano|plan)\s*:)"
    r"|(?:\b(?:i(?:'ll| will|'m going to| need to)|let me|my next step is|the next step is)\s+"
    r"(?:first\s+)?(?:inspect|check|review|look|investigate|analy[sz]e|open|read|"
    r"start|begin|work on|implement|fix|test|update|create|add)\b)"
)
_BLOCKED_RE = re.compile(
    r"(?i)\b(?:bloquead[oa]|não consigo prosseguir|nao consigo prosseguir|"
    r"aguardando aprovação|aguardando aprovacao|sem acesso|falta credencial|"
    r"waiting on|blocked by|blocked on|approval required|cannot proceed|unable to proceed)\b"
)
_NEGATED_BLOCKER_RE = re.compile(
    r"(?i)\b(?:sem bloqueio|sem bloqueios|desbloquead[oa]|not blocked|no blocker|no blockers|unblocked)\b"
)


def _count(val: Any) -> int:
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, (int, float)):
        return max(0, int(val))
    if isinstance(val, (list, tuple, set)):
        return len(val)
    return 0


def classify_run_liveness(
    output_text: str | None,
    evidence: Mapping[str, Any] | None = None,
    *,
    require_evidence: bool = False,
) -> dict[str, Any]:
    """Cruza o texto de saída com evidências reais criadas no turno.

    Se o modelo apenas descreveu intenções futuras (`planning_only`) sem produzir
    chamadas de tool, fatos, ideias, work products ou arquivos alterados, marca
    explicitamente como incompleto (`isComplete=False`) para evitar falsa entrega.
    """
    ev = dict(evidence or {})
    tool_calls = _count(ev.get("tool_calls", ev.get("toolCalls", 0)))
    facts_saved = _count(ev.get("facts_saved", ev.get("factsSaved", 0)))
    ideas_created = _count(ev.get("ideas_created", ev.get("ideasCreated", 0)))
    work_products_created = _count(ev.get("work_products_created", ev.get("workProductsCreated", 0)))
    files_changed = _count(ev.get("files_changed", ev.get("filesChanged", 0)))

    total_evidence = (
        tool_calls + facts_saved + ideas_created + work_products_created + files_changed
    )
    clean_text = " ".join(str(output_text or "").split())

    normalized_ev = {
        "toolCalls": tool_calls,
        "factsSaved": facts_saved,
        "ideasCreated": ideas_created,
        "workProductsCreated": work_products_created,
        "filesChanged": files_changed,
    }

    if total_evidence > 0:
        return {
            "state": "completed_with_evidence",
            "isComplete": True,
            "hasEvidence": True,
            "totalEvidence": total_evidence,
            "reason": f"Execução comprovada com {total_evidence} evidência(s) real(is).",
            "evidence": normalized_ev,
        }

    if clean_text and _BLOCKED_RE.search(clean_text) and not _NEGATED_BLOCKER_RE.search(clean_text):
        return {
            "state": "blocked",
            "isComplete": False,
            "hasEvidence": False,
            "totalEvidence": 0,
            "reason": "Execução interrompida por bloqueio externo ou falta de permissão/aprovação.",
            "evidence": normalized_ev,
        }

    if not clean_text or len(clean_text) < 8:
        return {
            "state": "empty_no_evidence",
            "isComplete": False,
            "hasEvidence": False,
            "totalEvidence": 0,
            "reason": "Resposta vazia ou curta demais sem evidências de execução.",
            "evidence": normalized_ev,
        }

    if _PLANNING_ONLY_RE.search(clean_text):
        return {
            "state": "planning_only",
            "isComplete": False,
            "hasEvidence": False,
            "totalEvidence": 0,
            "reason": "Resposta apenas descreveu planos futuros sem ações ou artefatos reais.",
            "evidence": normalized_ev,
        }

    if require_evidence:
        return {
            "state": "needs_evidence",
            "isComplete": False,
            "hasEvidence": False,
            "totalEvidence": 0,
            "reason": "Modo estrito exige ao menos 1 evidência verificável de ação.",
            "evidence": normalized_ev,
        }

    return {
        "state": "text_only",
        "isComplete": True,
        "hasEvidence": False,
        "totalEvidence": 0,
        "reason": "Resposta textual objetiva sem sinais de embromação.",
        "evidence": normalized_ev,
    }
