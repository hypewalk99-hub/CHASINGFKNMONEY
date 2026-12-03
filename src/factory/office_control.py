"""Persistência SQLite WAL de controle do escritório (pausa, foco e quarentena 24h)."""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from .db import SQLITE_TIMEOUT
from .secrets_scanner import mask_secrets
from .security_trust import (
    AllowlistConflictError,
    UnsafeAllowlistPatternError,
    get_exec_allowlist,
    is_sandbox_command_allowed,
    set_exec_allowlist,
)
from .ticket_inbox import get_relay_control, update_relay_control

FOCUS_MODES: tuple[str, ...] = ("balanced", "evolution", "tools", "manual_only")
CADENCE_MODES: tuple[str, ...] = ("economico", "normal", "turbo")
CADENCE_COOLDOWN_SECONDS: dict[str, float] = {
    "economico": 60.0,
    "normal": 30.0,
    "turbo": 10.0,
}
MAX_PARALLEL_TICKETS_CHOICES: tuple[int, ...] = (1, 2, 3)
DEFAULT_QUARANTINE_HOURS = 24.0
DEFAULT_QUARANTINE_THRESHOLD = 3

_CONTROL_SCHEMA = """
CREATE TABLE IF NOT EXISTS office_runtime_control (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    dedupe_key TEXT NOT NULL UNIQUE,
    paused INTEGER NOT NULL DEFAULT 0 CHECK (paused IN (0, 1)),
    focus_mode TEXT NOT NULL DEFAULT 'balanced' CHECK (focus_mode IN ('balanced', 'evolution', 'tools', 'manual_only')),
    cadence_mode TEXT NOT NULL DEFAULT 'normal' CHECK (cadence_mode IN ('economico', 'normal', 'turbo')),
    max_parallel_tickets INTEGER NOT NULL DEFAULT 1 CHECK (max_parallel_tickets IN (1, 2, 3)),
    living_team_mode INTEGER NOT NULL DEFAULT 0 CHECK (living_team_mode IN (0, 1)),
    idle_streak INTEGER NOT NULL DEFAULT 0,
    last_ceo_interaction_at REAL NOT NULL DEFAULT 0.0,
    pause_reason TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS office_quarantine (
    target_key TEXT PRIMARY KEY,
    dedupe_key TEXT NOT NULL UNIQUE,
    target_kind TEXT NOT NULL DEFAULT 'skill',
    target_label TEXT NOT NULL,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    reset_count INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    quarantined_until REAL NOT NULL DEFAULT 0.0,
    quarantined_until_iso TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_office_quarantine_until
    ON office_quarantine(quarantined_until DESC);
"""


def cadence_cooldown_seconds(cadence_mode: str | None) -> float:
    """Retorna a pausa entre rodadas (em segundos) para a marcha selecionada."""
    mode = (cadence_mode or "normal").strip()
    return CADENCE_COOLDOWN_SECONDS.get(mode, CADENCE_COOLDOWN_SECONDS["normal"])


def _iso_from_epoch(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _open_wal(db_path: Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=max(float(SQLITE_TIMEOUT), 30.0))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(_CONTROL_SCHEMA)
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(office_runtime_control)").fetchall()}
    if "cadence_mode" not in cols:
        conn.execute(
            "ALTER TABLE office_runtime_control ADD COLUMN cadence_mode TEXT NOT NULL DEFAULT 'normal'"
        )
    if "max_parallel_tickets" not in cols:
        conn.execute(
            "ALTER TABLE office_runtime_control ADD COLUMN max_parallel_tickets INTEGER NOT NULL DEFAULT 1"
        )
    if "living_team_mode" not in cols:
        conn.execute(
            "ALTER TABLE office_runtime_control ADD COLUMN living_team_mode INTEGER NOT NULL DEFAULT 0"
        )
    if "idle_streak" not in cols:
        conn.execute(
            "ALTER TABLE office_runtime_control ADD COLUMN idle_streak INTEGER NOT NULL DEFAULT 0"
        )
    if "last_ceo_interaction_at" not in cols:
        conn.execute(
            "ALTER TABLE office_runtime_control ADD COLUMN last_ceo_interaction_at REAL NOT NULL DEFAULT 0.0"
        )
    return conn


def compute_idle_backoff_delay(base_delay: float, idle_streak: int, max_delay: float) -> float:
    """Calcula espera exponencial limitada em ociosidade: min(maxDelay, baseDelay * 2**min(idleStreak, 4))."""
    base = max(0.5, float(base_delay))
    ceiling = max(base, float(max_delay))
    exponent = min(max(0, int(idle_streak)), 4)
    return min(ceiling, base * (2 ** exponent))


def _open_ro(db_path: Path) -> sqlite3.Connection | None:
    path = Path(db_path)
    if not path.is_file():
        return None
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=SQLITE_TIMEOUT)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _existing_tables(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }


def normalize_target_key(raw: str) -> str:
    """Normaliza nome/título de alvo ou skill para chave estável de deduplicação/quarentena."""
    text = (raw or "").strip()
    text = re.sub(r"^\[[^\]]+\]\s*", "", text)
    text = re.sub(r"^(?:refinar\s+skill|criar\s+skill\s+interna|propor\s+especialista|implementar\s+(?:src/factory/tools/)?|evoluir|melhorar|revisar|corrigir|skill|alvo)\s*[:\-]?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+com\s+lições\s+recentes$", "", text, flags=re.IGNORECASE)
    text = text.removesuffix(".py").removesuffix("/SKILL.md").removesuffix("SKILL.md")
    slug = re.sub(r"[^a-z0-9_-]+", "-", text.casefold()).strip("-_")
    return slug[:64]


def _load_soul_priorities(office_root: Path | None) -> dict[str, Any]:
    if office_root is None:
        return {}
    soul_file = Path(office_root).resolve() / "config" / "office_soul.yaml"
    if not soul_file.is_file():
        return {}
    try:
        loaded = yaml.safe_load(soul_file.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, UnicodeError, yaml.YAMLError):
        return {}


def resolve_effective_priorities(office_soul: Mapping[str, Any], focus_mode: str) -> tuple[str, ...]:
    """Resolve prioridades ativas da esteira conforme o foco escolhido pelo CEO."""
    mode = focus_mode if focus_mode in FOCUS_MODES else "balanced"
    if mode == "evolution":
        return ("evolution", "new_skill", "durable_memory")
    if mode == "tools":
        return ("office_tools", "agent_proposals", "new_skill")
    if mode == "manual_only":
        return ()
    raw = office_soul.get("priorities")
    if isinstance(raw, (list, tuple)):
        return tuple(str(x).strip() for x in raw if str(x).strip())
    return ()


def list_quarantined_targets(
    db_path: Path,
    *,
    include_expired: bool = False,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Lista alvos em quarentena sem criar banco inexistente."""
    conn = _open_ro(db_path)
    if conn is None:
        return []
    ts = time.time() if now is None else now
    with closing(conn):
        if "office_quarantine" not in _existing_tables(conn):
            return []
        if include_expired:
            rows = conn.execute(
                "SELECT * FROM office_quarantine ORDER BY quarantined_until DESC, target_key ASC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM office_quarantine WHERE quarantined_until > ? ORDER BY quarantined_until DESC, target_key ASC",
                (ts,),
            ).fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        until = float(row["quarantined_until"])
        remaining = max(0, int(round(until - ts))) if until > ts else 0
        items.append(
            {
                "targetKey": mask_secrets(row["target_key"]),
                "targetKind": mask_secrets(row["target_kind"]),
                "targetLabel": mask_secrets(row["target_label"]),
                "consecutiveFailures": int(row["consecutive_failures"]),
                "resetCount": int(row["reset_count"]),
                "reason": mask_secrets(row["reason"]),
                "quarantinedUntil": row["quarantined_until_iso"] or None,
                "remainingSeconds": remaining,
                "active": until > ts,
                "updatedAt": row["updated_at"],
            }
        )
    return items


def is_target_quarantined(db_path: Path, target_key: str, *, now: float | None = None) -> bool:
    """Verifica em modo somente leitura se o alvo está em quarentena ativa."""
    key = normalize_target_key(target_key)
    if not key:
        return False
    conn = _open_ro(db_path)
    if conn is None:
        return False
    ts = time.time() if now is None else now
    with closing(conn):
        if "office_quarantine" not in _existing_tables(conn):
            return False
        row = conn.execute(
            "SELECT quarantined_until FROM office_quarantine WHERE target_key = ?",
            (key,),
        ).fetchone()
    return row is not None and float(row["quarantined_until"]) > ts


def get_target_reset_count(db_path: Path, target_key: str) -> int:
    """Retorna quantas vezes a quarentena do alvo foi liberada manualmente."""
    key = normalize_target_key(target_key)
    if not key:
        return 0
    conn = _open_ro(db_path)
    if conn is None:
        return 0
    with closing(conn):
        if "office_quarantine" not in _existing_tables(conn):
            return 0
        row = conn.execute(
            "SELECT reset_count FROM office_quarantine WHERE target_key = ?",
            (key,),
        ).fetchone()
    return int(row["reset_count"]) if row is not None else 0


def get_office_control(
    db_path: Path,
    office_root: Path | None = None,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Lê estado de pausa, foco, marcha, paralelismo e quarentenas sem criar banco se ainda não existir."""
    soul = _load_soul_priorities(office_root)
    paused = False
    pause_reason = ""
    focus_mode = "balanced"
    cadence_mode = "normal"
    max_parallel = 1
    living_team_mode = False
    idle_streak = 0
    last_ceo_interaction_at = 0.0
    updated_at: str | None = None
    conn = _open_ro(db_path)
    if conn is not None:
        with closing(conn):
            if "office_runtime_control" in _existing_tables(conn):
                row = conn.execute("SELECT * FROM office_runtime_control WHERE id = 1").fetchone()
                if row is not None:
                    paused = bool(row["paused"])
                    pause_reason = mask_secrets(row["pause_reason"] or "")
                    focus_mode = row["focus_mode"] if row["focus_mode"] in FOCUS_MODES else "balanced"
                    row_keys = set(row.keys())
                    raw_cadence = row["cadence_mode"] if "cadence_mode" in row_keys else "normal"
                    cadence_mode = raw_cadence if raw_cadence in CADENCE_MODES else "normal"
                    raw_parallel = row["max_parallel_tickets"] if "max_parallel_tickets" in row_keys else 1
                    max_parallel = int(raw_parallel) if raw_parallel in MAX_PARALLEL_TICKETS_CHOICES else 1
                    living_team_mode = bool(row["living_team_mode"]) if "living_team_mode" in row_keys else False
                    idle_streak = max(0, int(row["idle_streak"])) if "idle_streak" in row_keys else 0
                    last_ceo_interaction_at = (
                        float(row["last_ceo_interaction_at"] or 0.0)
                        if "last_ceo_interaction_at" in row_keys
                        else 0.0
                    )
                    updated_at = row["updated_at"] or None
    return {
        "paused": paused,
        "pauseReason": pause_reason,
        "focusMode": focus_mode,
        "cadenceMode": cadence_mode,
        "cadenceSeconds": int(cadence_cooldown_seconds(cadence_mode)),
        "maxParallelTickets": max_parallel,
        "livingTeamMode": living_team_mode,
        "idleStreak": idle_streak,
        "lastCeoInteractionAt": last_ceo_interaction_at,
        "effectivePriorities": list(resolve_effective_priorities(soul, focus_mode)),
        "updatedAt": updated_at,
        "quarantines": list_quarantined_targets(db_path, now=now),
    }


def reset_idle_backoff(db_path: Path, *, now: float | None = None) -> dict[str, Any]:
    """Zera `idle_streak` quando surge tarefa ou interação do CEO."""
    ts = time.time() if now is None else float(now)
    iso = _iso_from_epoch(ts)
    with closing(_open_wal(db_path)) as conn, conn:
        conn.execute(
            """INSERT OR IGNORE INTO office_runtime_control
               (id, dedupe_key, paused, focus_mode, cadence_mode, max_parallel_tickets, living_team_mode, idle_streak, last_ceo_interaction_at, pause_reason, updated_at)
               VALUES (1, 'office_control_singleton', 0, 'balanced', 'normal', 1, 0, 0, ?, '', ?)""",
            (ts, iso),
        )
        conn.execute(
            """UPDATE office_runtime_control
               SET idle_streak = 0, last_ceo_interaction_at = ?, updated_at = ?
               WHERE id = 1""",
            (ts, iso),
        )
    return {"idleStreak": 0, "lastCeoInteractionAt": ts}


def step_idle_backoff(
    db_path: Path,
    *,
    had_activity: bool,
    base_delay: float,
    max_delay: float = 300.0,
    now: float | None = None,
) -> dict[str, Any]:
    """Atualiza `idle_streak` (zera em atividade, incrementa em ociosidade) e retorna próximo atraso."""
    ts = time.time() if now is None else float(now)
    iso = _iso_from_epoch(ts)
    with closing(_open_wal(db_path)) as conn, conn:
        conn.execute(
            """INSERT OR IGNORE INTO office_runtime_control
               (id, dedupe_key, paused, focus_mode, cadence_mode, max_parallel_tickets, living_team_mode, idle_streak, last_ceo_interaction_at, pause_reason, updated_at)
               VALUES (1, 'office_control_singleton', 0, 'balanced', 'normal', 1, 0, 0, 0.0, '', ?)""",
            (iso,),
        )
        row = conn.execute("SELECT idle_streak FROM office_runtime_control WHERE id = 1").fetchone()
        cur_streak = max(0, int(row["idle_streak"])) if row is not None else 0
        next_streak = 0 if had_activity else cur_streak + 1
        conn.execute(
            "UPDATE office_runtime_control SET idle_streak = ?, updated_at = ? WHERE id = 1",
            (next_streak, iso),
        )
    delay = compute_idle_backoff_delay(base_delay, next_streak, max_delay)
    return {"idleStreak": next_streak, "nextDelaySeconds": round(delay, 2), "hadActivity": had_activity}


def set_office_control(
    db_path: Path,
    *,
    office_root: Path | None = None,
    paused: bool | None = None,
    pause_reason: str | None = None,
    focus_mode: str | None = None,
    cadence_mode: str | None = None,
    max_parallel_tickets: int | None = None,
    living_team_mode: bool | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Atualiza estado persistido de pausa, foco, marcha, paralelismo e Modo Equipe Viva."""
    if focus_mode is not None and focus_mode not in FOCUS_MODES:
        raise ValueError(f"focus_mode inválido: {focus_mode!r}")
    if cadence_mode is not None and cadence_mode not in CADENCE_MODES:
        raise ValueError(f"cadence_mode inválido: {cadence_mode!r}")
    if max_parallel_tickets is not None and (
        type(max_parallel_tickets) is not int or max_parallel_tickets not in MAX_PARALLEL_TICKETS_CHOICES
    ):
        raise ValueError(f"max_parallel_tickets inválido: {max_parallel_tickets!r}")
    ts = time.time() if now is None else now
    iso = _iso_from_epoch(ts)
    with closing(_open_wal(db_path)) as conn, conn:
        conn.execute(
            """INSERT OR IGNORE INTO office_runtime_control
               (id, dedupe_key, paused, focus_mode, cadence_mode, max_parallel_tickets, living_team_mode, pause_reason, updated_at)
               VALUES (1, 'office_control_singleton', 0, 'balanced', 'normal', 1, 0, '', ?)""",
            (iso,),
        )
        row = conn.execute("SELECT * FROM office_runtime_control WHERE id = 1").fetchone()
        assert row is not None
        new_paused = int(bool(paused)) if paused is not None else int(row["paused"])
        new_focus = focus_mode if focus_mode is not None else str(row["focus_mode"])
        row_keys = set(row.keys())
        raw_cur_cadence = row["cadence_mode"] if "cadence_mode" in row_keys else "normal"
        new_cadence = cadence_mode if cadence_mode is not None else (
            raw_cur_cadence if raw_cur_cadence in CADENCE_MODES else "normal"
        )
        raw_cur_parallel = row["max_parallel_tickets"] if "max_parallel_tickets" in row_keys else 1
        new_parallel = (
            int(max_parallel_tickets)
            if max_parallel_tickets is not None
            else (int(raw_cur_parallel) if raw_cur_parallel in MAX_PARALLEL_TICKETS_CHOICES else 1)
        )
        raw_cur_living = int(row["living_team_mode"]) if "living_team_mode" in row_keys else 0
        new_living = int(bool(living_team_mode)) if living_team_mode is not None else raw_cur_living
        if pause_reason is not None:
            new_reason = mask_secrets(pause_reason)[:300]
        elif paused is False:
            new_reason = ""
        else:
            new_reason = str(row["pause_reason"])
        conn.execute(
            """UPDATE office_runtime_control
               SET paused = ?, focus_mode = ?, cadence_mode = ?, max_parallel_tickets = ?, living_team_mode = ?,
                   idle_streak = CASE WHEN ? = 1 THEN idle_streak ELSE 0 END,
                   last_ceo_interaction_at = ?,
                   pause_reason = ?, updated_at = ?
               WHERE id = 1""",
            (new_paused, new_focus, new_cadence, new_parallel, new_living, new_paused, ts, new_reason, iso),
        )

    if paused is True:
        update_relay_control(db_path, last_status="paused", now=ts)
    elif paused is False:
        current_relay = get_relay_control(db_path)
        update_relay_control(
            db_path,
            next_allowed_at=0.0,
            last_status="idle" if current_relay.last_status == "paused" else None,
            now=ts,
        )
    elif cadence_mode is not None and not new_paused:
        current_relay = get_relay_control(db_path)
        max_next = ts + cadence_cooldown_seconds(new_cadence)
        if current_relay.next_allowed_at > max_next:
            update_relay_control(db_path, next_allowed_at=max_next, now=ts)
    return get_office_control(db_path, office_root=office_root, now=ts)


def record_target_outcome(
    db_path: Path,
    target_key: str,
    *,
    target_label: str = "",
    target_kind: str = "skill",
    succeeded: bool,
    reason: str = "",
    quarantine_hours: float = DEFAULT_QUARANTINE_HOURS,
    threshold: int = DEFAULT_QUARANTINE_THRESHOLD,
    now: float | None = None,
) -> dict[str, Any]:
    """Registra sucesso ou falha do alvo e ativa quarentena automática após N falhas seguidas."""
    key = normalize_target_key(target_key)
    if not key:
        return {}
    ts = time.time() if now is None else now
    iso = _iso_from_epoch(ts)
    label = mask_secrets(target_label or key)[:200]
    safe_reason = mask_secrets(reason)[:300]
    with closing(_open_wal(db_path)) as conn, conn:
        existing = conn.execute(
            "SELECT consecutive_failures, reset_count FROM office_quarantine WHERE target_key = ?",
            (key,),
        ).fetchone()
        prev_failures = int(existing["consecutive_failures"]) if existing is not None else 0
        reset_count = int(existing["reset_count"]) if existing is not None else 0
        if succeeded:
            failures = 0
            until = 0.0
            until_iso = ""
        else:
            failures = prev_failures + 1
            if failures >= max(1, threshold):
                until = ts + max(0.1, float(quarantine_hours)) * 3600.0
                until_iso = _iso_from_epoch(until)
            else:
                until = 0.0
                until_iso = ""
        conn.execute(
            """INSERT INTO office_quarantine
               (target_key, dedupe_key, target_kind, target_label, consecutive_failures,
                reset_count, reason, quarantined_until, quarantined_until_iso, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(target_key) DO UPDATE SET
                   target_kind = excluded.target_kind,
                   target_label = excluded.target_label,
                   consecutive_failures = excluded.consecutive_failures,
                   reason = excluded.reason,
                   quarantined_until = excluded.quarantined_until,
                   quarantined_until_iso = excluded.quarantined_until_iso,
                   updated_at = excluded.updated_at""",
            (
                key,
                f"quarantine:{key}",
                (target_kind or "skill")[:40],
                label,
                failures,
                reset_count,
                safe_reason,
                until,
                until_iso,
                iso,
            ),
        )
    return {
        "targetKey": key,
        "targetKind": target_kind or "skill",
        "targetLabel": label,
        "consecutiveFailures": failures,
        "quarantined": until > ts,
        "quarantinedUntil": until_iso or None,
    }


def quarantine_target(
    db_path: Path,
    target_key: str,
    *,
    target_label: str = "",
    target_kind: str = "skill",
    hours: float = DEFAULT_QUARANTINE_HOURS,
    reason: str = "Quarentena manual pelo operador.",
    now: float | None = None,
) -> dict[str, Any]:
    """Coloca um alvo manualmente em quarentena por N horas (padrão 24h)."""
    key = normalize_target_key(target_key)
    if not key:
        raise ValueError("target_key inválido para quarentena.")
    ts = time.time() if now is None else now
    iso = _iso_from_epoch(ts)
    until = ts + max(0.1, float(hours)) * 3600.0
    until_iso = _iso_from_epoch(until)
    label = mask_secrets(target_label or key)[:200]
    safe_reason = mask_secrets(reason or "Quarentena manual pelo operador.")[:300]
    with closing(_open_wal(db_path)) as conn, conn:
        existing = conn.execute(
            "SELECT consecutive_failures, reset_count FROM office_quarantine WHERE target_key = ?",
            (key,),
        ).fetchone()
        failures = max(DEFAULT_QUARANTINE_THRESHOLD, int(existing["consecutive_failures"]) if existing else 0)
        reset_count = int(existing["reset_count"]) if existing else 0
        conn.execute(
            """INSERT INTO office_quarantine
               (target_key, dedupe_key, target_kind, target_label, consecutive_failures,
                reset_count, reason, quarantined_until, quarantined_until_iso, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(target_key) DO UPDATE SET
                   target_kind = excluded.target_kind,
                   target_label = excluded.target_label,
                   consecutive_failures = excluded.consecutive_failures,
                   reason = excluded.reason,
                   quarantined_until = excluded.quarantined_until,
                   quarantined_until_iso = excluded.quarantined_until_iso,
                   updated_at = excluded.updated_at""",
            (
                key,
                f"quarantine:{key}",
                (target_kind or "skill")[:40],
                label,
                failures,
                reset_count,
                safe_reason,
                until,
                until_iso,
                iso,
            ),
        )
    return {
        "targetKey": key,
        "targetKind": target_kind or "skill",
        "targetLabel": label,
        "quarantinedUntil": until_iso,
        "reason": safe_reason,
    }


def release_quarantine(
    db_path: Path,
    target_key: str,
    *,
    now: float | None = None,
) -> bool:
    """Libera um alvo da quarentena, zerando falhas e incrementando reset_count."""
    key = normalize_target_key(target_key)
    if not key or not Path(db_path).is_file():
        return False
    ts = time.time() if now is None else now
    iso = _iso_from_epoch(ts)
    with closing(_open_wal(db_path)) as conn, conn:
        changed = conn.execute(
            """UPDATE office_quarantine
               SET consecutive_failures = 0,
                   reset_count = reset_count + 1,
                   quarantined_until = 0.0,
                   quarantined_until_iso = '',
                   reason = 'Liberado manualmente pelo operador.',
                   updated_at = ?
               WHERE target_key = ?""",
            (iso, key),
        ).rowcount
    return changed > 0
