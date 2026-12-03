"""Fronteira top-K de skills, feedback_history estruturado, proposer multi-falha e fallback de contexto."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .db import SQLITE_TIMEOUT
from .secrets_scanner import mask_secrets, scan_text

DEFAULT_FRONTIER_SIZE = 3
DEFAULT_TRACE_LIMITS: tuple[int, ...] = (60_000, 20_000, 5_000)
SELECTION_STRATEGIES: tuple[str, ...] = ("best", "round_robin")
FEEDBACK_OUTCOMES: tuple[str, ...] = ("improved", "kept", "discarded")

FRONTIER_SCHEMA = """
CREATE TABLE IF NOT EXISTS skill_evolution_frontier (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    skill_name TEXT NOT NULL,
    version_id TEXT NOT NULL,
    parent_version_id TEXT NOT NULL DEFAULT '',
    score REAL NOT NULL,
    content TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    created_at_iso TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_evo_frontier_skill_score
    ON skill_evolution_frontier(skill_name, score DESC, id DESC);

CREATE TABLE IF NOT EXISTS skill_feedback_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    skill_name TEXT NOT NULL,
    iteration_label TEXT NOT NULL,
    action TEXT NOT NULL DEFAULT 'edit',
    proposal TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK(outcome IN ('improved', 'kept', 'discarded')),
    score REAL NOT NULL,
    parent_score REAL NOT NULL,
    delta REAL NOT NULL,
    root_cause TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    created_at_iso TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_evo_feedback_skill
    ON skill_feedback_history(skill_name, id DESC);
"""


class SkillProposalDecision(BaseModel):
    """Decisão estruturada do Proposer entre editar skill existente ou criar nova."""

    model_config = ConfigDict(extra="forbid")
    action: Literal["edit", "create"]
    target_skill: str | None = None
    proposed_skill: str = Field(min_length=1)
    justification: str = Field(min_length=1)
    related_iterations: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_target(self) -> "SkillProposalDecision":
        if self.action == "edit" and not (self.target_skill and self.target_skill.strip()):
            raise ValueError("target_skill é obrigatório quando action='edit'.")
        return self


def _iso_from_epoch(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _open_wal(db_path: Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=max(float(SQLITE_TIMEOUT), 30.0))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(FRONTIER_SCHEMA)
    return conn


def _open_ro(db_path: Path) -> sqlite3.Connection | None:
    path = Path(db_path)
    if not path.is_file():
        return None
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=SQLITE_TIMEOUT)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _content_hash(content: str) -> str:
    return hashlib.sha256(" ".join((content or "").split()).encode("utf-8")).hexdigest()[:24]


def _serialize_frontier_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "skillName": str(row["skill_name"]),
        "versionId": str(row["version_id"]),
        "parentVersionId": str(row["parent_version_id"] or ""),
        "score": float(row["score"]),
        "content": str(row["content"]),
        "notes": mask_secrets(str(row["notes"] or "")),
        "createdAt": str(row["created_at_iso"]),
    }


def get_skill_frontier(db_path: Path, skill_name: str) -> list[dict[str, Any]]:
    """Lista membros atuais da fronteira top-K ordenados do maior score para o menor."""
    slug = (skill_name or "").strip().casefold()
    conn = _open_ro(db_path)
    if conn is None:
        return []
    with closing(conn):
        has = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='skill_evolution_frontier'"
        ).fetchone()
        if not has:
            return []
        rows = conn.execute(
            """SELECT * FROM skill_evolution_frontier
               WHERE skill_name = ?
               ORDER BY score DESC, id DESC""",
            (slug,),
        ).fetchall()
    return [_serialize_frontier_row(r) for r in rows]


def update_skill_frontier(
    db_path: Path,
    skill_name: str,
    *,
    version_id: str,
    score: float,
    content: str,
    parent_version_id: str = "",
    notes: str = "",
    max_size: int = DEFAULT_FRONTIER_SIZE,
    now: float | None = None,
) -> dict[str, Any]:
    """Insere versão candidata na fronteira top-K em SQLite WAL e poda apenas a pior se exceder K."""
    slug = (skill_name or "").strip().casefold()
    if not slug or not isinstance(content, str) or not content.strip():
        raise ValueError("skill_name e content válidos são obrigatórios para a fronteira.")
    if scan_text(content):
        raise ValueError("Conteúdo bloqueado por conter segredo.")
    k_limit = max(1, min(int(max_size or DEFAULT_FRONTIER_SIZE), 10))
    ts = time.time() if now is None else float(now)
    iso = _iso_from_epoch(ts)
    digest = _content_hash(content)
    dedupe_key = f"frontier:{slug}:{digest}"

    evicted: list[dict[str, Any]] = []
    added = False
    reason = ""

    with closing(_open_wal(db_path)) as conn, conn:
        dup = conn.execute(
            "SELECT id, score FROM skill_evolution_frontier WHERE dedupe_key = ?",
            (dedupe_key,),
        ).fetchone()
        if dup is not None:
            if float(score) > float(dup["score"]):
                conn.execute(
                    "UPDATE skill_evolution_frontier SET score = ?, notes = ? WHERE id = ?",
                    (float(score), mask_secrets(notes)[:300], int(dup["id"])),
                )
            rows = conn.execute(
                "SELECT * FROM skill_evolution_frontier WHERE skill_name = ? ORDER BY score DESC, id DESC",
                (slug,),
            ).fetchall()
            return {
                "added": False,
                "reason": "duplicate_content",
                "evicted": [],
                "frontier": [_serialize_frontier_row(r) for r in rows],
            }

        current = conn.execute(
            "SELECT * FROM skill_evolution_frontier WHERE skill_name = ? ORDER BY score DESC, id DESC",
            (slug,),
        ).fetchall()
        worst_score = float(current[-1]["score"]) if current else -1.0

        if len(current) < k_limit or float(score) > worst_score:
            conn.execute(
                """INSERT INTO skill_evolution_frontier
                   (dedupe_key, skill_name, version_id, parent_version_id, score, content, notes, created_at, created_at_iso)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    dedupe_key,
                    slug,
                    mask_secrets(version_id)[:80],
                    mask_secrets(parent_version_id)[:80],
                    float(score),
                    content,
                    mask_secrets(notes)[:300],
                    ts,
                    iso,
                ),
            )
            added = True
            overflow = conn.execute(
                """SELECT * FROM skill_evolution_frontier
                   WHERE skill_name = ?
                   ORDER BY score ASC, id ASC""",
                (slug,),
            ).fetchall()
            if len(overflow) > k_limit:
                to_drop = overflow[: len(overflow) - k_limit]
                for drop_row in to_drop:
                    conn.execute("DELETE FROM skill_evolution_frontier WHERE id = ?", (int(drop_row["id"]),))
                    evicted.append(_serialize_frontier_row(drop_row))
        else:
            reason = "score_below_frontier"

        final_rows = conn.execute(
            "SELECT * FROM skill_evolution_frontier WHERE skill_name = ? ORDER BY score DESC, id DESC",
            (slug,),
        ).fetchall()

    return {
        "added": added,
        "reason": reason,
        "evicted": evicted,
        "frontier": [_serialize_frontier_row(r) for r in final_rows],
    }


def select_frontier_parent(
    db_path: Path,
    skill_name: str,
    *,
    strategy: str = "best",
    iteration: int = 0,
) -> dict[str, Any] | None:
    """Seleciona pai da fronteira usando `best` ou `round_robin`."""
    if strategy not in SELECTION_STRATEGIES:
        raise ValueError(f"Estratégia inválida: {strategy!r}. Use: {', '.join(SELECTION_STRATEGIES)}.")
    frontier = get_skill_frontier(db_path, skill_name)
    if not frontier:
        return None
    if strategy == "round_robin":
        return frontier[int(iteration) % len(frontier)]
    return frontier[0]


def record_feedback_attempt(
    db_path: Path,
    skill_name: str,
    *,
    iteration_label: str,
    proposal: str,
    outcome: str,
    score: float,
    parent_score: float,
    root_cause: str = "",
    action: str = "edit",
    dedupe_key: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Registra resultado estruturado de uma tentativa no histórico de evolução."""
    if outcome not in FEEDBACK_OUTCOMES:
        raise ValueError(f"outcome inválido: {outcome!r}")
    slug = (skill_name or "").strip().casefold()
    ts = time.time() if now is None else float(now)
    iso = _iso_from_epoch(ts)
    delta = round(float(score) - float(parent_score), 6)
    clean_label = mask_secrets(iteration_label.strip())[:64]
    clean_prop = mask_secrets(" ".join((proposal or "").split()))[:320]
    clean_root = mask_secrets(" ".join((root_cause or "").split()))[:280]
    eff_key = dedupe_key or f"fb:{slug}:{clean_label}:{int(ts * 1000)}"

    with closing(_open_wal(db_path)) as conn, conn:
        conn.execute(
            """INSERT OR IGNORE INTO skill_feedback_history
               (dedupe_key, skill_name, iteration_label, action, proposal, outcome, score, parent_score, delta, root_cause, created_at, created_at_iso)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                eff_key,
                slug,
                clean_label,
                action[:20],
                clean_prop,
                outcome,
                float(score),
                float(parent_score),
                delta,
                clean_root,
                ts,
                iso,
            ),
        )
        row = conn.execute("SELECT * FROM skill_feedback_history WHERE dedupe_key = ?", (eff_key,)).fetchone()
    assert row is not None
    return {
        "id": int(row["id"]),
        "skillName": str(row["skill_name"]),
        "iteration": str(row["iteration_label"]),
        "action": str(row["action"]),
        "proposal": str(row["proposal"]),
        "outcome": str(row["outcome"]),
        "score": float(row["score"]),
        "parentScore": float(row["parent_score"]),
        "delta": float(row["delta"]),
        "rootCause": str(row["root_cause"]),
        "createdAt": str(row["created_at_iso"]),
    }


def get_feedback_history(db_path: Path, skill_name: str, *, limit: int = 10) -> list[dict[str, Any]]:
    """Recupera últimas tentativas (mais recentes primeiro) em modo somente leitura."""
    slug = (skill_name or "").strip().casefold()
    conn = _open_ro(db_path)
    if conn is None:
        return []
    with closing(conn):
        has = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='skill_feedback_history'"
        ).fetchone()
        if not has:
            return []
        rows = conn.execute(
            "SELECT * FROM skill_feedback_history WHERE skill_name = ? ORDER BY id DESC LIMIT ?",
            (slug, max(1, min(int(limit or 10), 50))),
        ).fetchall()
    return [
        {
            "id": int(r["id"]),
            "skillName": str(r["skill_name"]),
            "iteration": str(r["iteration_label"]),
            "action": str(r["action"]),
            "proposal": str(r["proposal"]),
            "outcome": str(r["outcome"]),
            "score": float(r["score"]),
            "parentScore": float(r["parent_score"]),
            "delta": float(r["delta"]),
            "rootCause": str(r["root_cause"]),
            "createdAt": str(r["created_at_iso"]),
        }
        for r in rows
    ]


def format_feedback_for_proposer(entries: Sequence[Mapping[str, Any]]) -> str:
    """Formata tentativas anteriores (incluindo DISCARDED) para o Proposer não repetir erros."""
    if not entries:
        return "Nenhuma tentativa anterior."
    lines: list[str] = []
    for item in entries:
        outcome = str(item.get("outcome") or "").upper()
        delta = float(item.get("delta") or 0.0)
        line = (
            f"- [{outcome}] {item.get('iteration', '?')} | score={float(item.get('score') or 0.0):.3f} "
            f"(delta={delta:+.3f}): {item.get('proposal', '')}"
        )
        root = str(item.get("rootCause") or "").strip()
        if root:
            line += f" | causa={root}"
        lines.append(line)
    return "\n".join(lines)


def sample_failures_round_robin(
    failures_by_category: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    categories_per_batch: int = 3,
    samples_per_category: int = 2,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Amostra falhas de múltiplas categorias em round-robin evitando overfitting em 1 caso."""
    cats = sorted(cat for cat, items in failures_by_category.items() if items)
    if not cats:
        return []
    cat_count = min(max(1, int(categories_per_batch)), len(cats))
    per_cat = max(1, int(samples_per_category))
    sampled: list[dict[str, Any]] = []
    for idx in range(cat_count):
        cat = cats[(int(offset) + idx) % len(cats)]
        pool = list(failures_by_category[cat])
        for s_idx in range(min(per_cat, len(pool))):
            item = dict(pool[s_idx])
            item.setdefault("category", cat)
            sampled.append(item)
    return sampled


def _truncate_trace(text: str, max_chars: int) -> str:
    clean = mask_secrets(str(text or ""))
    if len(clean) <= max_chars:
        return clean
    head = int(max_chars * 0.65)
    tail = max(0, max_chars - head - 25)
    return f"{clean[:head]}\n...[truncado ({len(clean)}->{max_chars})]...\n{clean[-tail:] if tail else ''}".strip()


def build_multi_failure_proposer_prompt(
    failures: Sequence[Mapping[str, Any]],
    existing_skills: Sequence[str],
    *,
    feedback_entries: Sequence[Mapping[str, Any]] = (),
    trace_char_limit: int = 60_000,
) -> str:
    """Constrói prompt multi-falha exigindo escolha explícita entre `edit` e `create`."""
    skills_txt = "\n".join(f"- {s}" for s in existing_skills) or "- Nenhuma"
    feedback_txt = format_feedback_for_proposer(feedback_entries)
    failure_blocks = []
    for idx, f in enumerate(failures, 1):
        trace = _truncate_trace(str(f.get("trace") or f.get("detail") or ""), trace_char_limit)
        failure_blocks.append(
            f"### Falha {idx} [Categoria: {f.get('category', 'geral')}]\n"
            f"Pergunta/Caso: {f.get('case_id') or f.get('question', '')}\n"
            f"Trace: {trace}\n"
            f"Esperado: {f.get('expected', '')} | Obtido: {f.get('actual', '')}"
        )
    return (
        "## Skills Existentes (verifique ANTES de propor uma nova)\n"
        f"{skills_txt}\n\n"
        "## Histórico Estruturado de Tentativas (evite repetir propostas DISCARDED)\n"
        f"{feedback_txt}\n\n"
        f"## Falhas Amostradas ({len(failures)})\n"
        + "\n\n".join(failure_blocks)
        + "\n\n## Contrato Obrigatório\n"
        "Retorne JSON com action ('edit' com target_skill existente OU 'create' se nenhuma skill cobrir), "
        "proposed_skill, justification e related_iterations."
    )


def mutate_with_fallback(
    mutate_fn: Callable[[list[dict[str, Any]], int], Any],
    failures: Sequence[Mapping[str, Any]],
    *,
    trace_limits: Sequence[int] = DEFAULT_TRACE_LIMITS,
    single_failure_fallback: bool = True,
) -> Any:
    """Executa mutação reduzindo contexto progressivamente (60k -> 20k -> 5k) antes de falhar."""
    base_items = [dict(f) for f in failures]
    if not base_items:
        raise ValueError("Nenhuma falha informada para mutação.")

    last_err: Exception | None = None
    for limit in trace_limits:
        truncated = [
            {
                **item,
                "trace": _truncate_trace(str(item.get("trace") or item.get("detail") or ""), int(limit)),
            }
            for item in base_items
        ]
        try:
            return mutate_fn(truncated, int(limit))
        except (ValueError, ValidationError, TimeoutError, json.JSONDecodeError, KeyError, RuntimeError) as err:
            last_err = err
            continue

    if single_failure_fallback and len(base_items) > 1:
        shortest = min(base_items, key=lambda x: len(str(x.get("trace") or x.get("detail") or "")))
        tightest = int(trace_limits[-1]) if trace_limits else 5_000
        compact = [
            {
                **shortest,
                "trace": _truncate_trace(str(shortest.get("trace") or shortest.get("detail") or ""), tightest),
            }
        ]
        return mutate_fn(compact, tightest)

    if last_err is not None:
        raise last_err
    raise RuntimeError("Falha desconhecida ao gerar mutação com fallback.")


def propose_skill_action(
    failures_by_category: Mapping[str, Sequence[Mapping[str, Any]]],
    existing_skills: Sequence[str],
    proposer_fn: Callable[[str], Mapping[str, Any] | SkillProposalDecision],
    *,
    db_path: Path | None = None,
    skill_scope: str | None = None,
    categories_per_batch: int = 3,
    samples_per_category: int = 2,
    offset: int = 0,
    trace_limits: Sequence[int] = DEFAULT_TRACE_LIMITS,
) -> SkillProposalDecision:
    """Executa Proposer multi-falha com round-robin, feedback_history e decisão explícita edit vs create."""
    sampled = sample_failures_round_robin(
        failures_by_category,
        categories_per_batch=categories_per_batch,
        samples_per_category=samples_per_category,
        offset=offset,
    )
    feedback_entries = (
        get_feedback_history(db_path, skill_scope, limit=8)
        if db_path is not None and skill_scope
        else []
    )
    existing_norm = {s.strip().casefold() for s in existing_skills if str(s).strip()}

    def _run_batch(batch: list[dict[str, Any]], char_limit: int) -> SkillProposalDecision:
        prompt = build_multi_failure_proposer_prompt(
            batch,
            existing_skills,
            feedback_entries=feedback_entries,
            trace_char_limit=char_limit,
        )
        raw = proposer_fn(prompt)
        decision = raw if isinstance(raw, SkillProposalDecision) else SkillProposalDecision.model_validate(raw)
        if decision.action == "edit":
            assert decision.target_skill is not None
            if decision.target_skill.strip().casefold() not in existing_norm:
                raise ValueError(
                    f"target_skill={decision.target_skill!r} não existe na carteira atual: {sorted(existing_norm)}"
                )
        return decision

    return mutate_with_fallback(_run_batch, sampled, trace_limits=trace_limits, single_failure_fallback=True)
