"""Eventos de segurança, Trust Score por especialista, scanner FixSafety e allowlist `always_allow`."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .agent_memory import normalize_memory_agent
from .db import SQLITE_TIMEOUT
from .llm import DEFAULT_LITELLM_BASE_URL
from .panel.common import _ensure_runtime_tables, _read_db, _tables
from .secrets_scanner import mask_secrets
from .security_sandbox import get_security_posture
from .ticket_inbox import OFFICE_DESK_ROLES

TRUST_EVENT_DELTAS: dict[str, tuple[str, float]] = {
    "auth.failure": ("auth_failures", -0.05),
    "injection.attempt": ("injection_attempts", -0.15),
    "rate_limit.hit": ("rate_limit_hits", -0.03),
    "secret.exposure": ("secret_exposures", -0.20),
    "blocked_action": ("blocked_actions", -0.08),
    "task.failure": ("failed_deliveries", -0.04),
    "delivery.rejected": ("failed_deliveries", -0.04),
    "task.success": ("approved_deliveries", 0.03),
    "delivery.approved": ("approved_deliveries", 0.03),
}

_TRUST_SCHEMA = """
CREATE TABLE IF NOT EXISTS office_security_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    event_type TEXT NOT NULL,
    agent_name TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT 'info' CHECK(severity IN ('info', 'warning', 'critical')),
    detail TEXT NOT NULL DEFAULT '',
    created_at_epoch REAL NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_security_events_created
    ON office_security_events(created_at_epoch DESC, id DESC);

CREATE TABLE IF NOT EXISTS agent_trust_scores (
    agent_name TEXT PRIMARY KEY,
    dedupe_key TEXT NOT NULL UNIQUE,
    trust_score REAL NOT NULL DEFAULT 1.0,
    auth_failures INTEGER NOT NULL DEFAULT 0,
    injection_attempts INTEGER NOT NULL DEFAULT 0,
    rate_limit_hits INTEGER NOT NULL DEFAULT 0,
    secret_exposures INTEGER NOT NULL DEFAULT 0,
    blocked_actions INTEGER NOT NULL DEFAULT 0,
    approved_deliveries INTEGER NOT NULL DEFAULT 0,
    failed_deliveries INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    updated_at_iso TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS office_exec_allowlist (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    dedupe_key TEXT NOT NULL UNIQUE,
    rules_json TEXT NOT NULL DEFAULT '{}',
    config_hash TEXT NOT NULL,
    updated_at REAL NOT NULL,
    updated_at_iso TEXT NOT NULL
);
"""


class AllowlistConflictError(RuntimeError):
    """Indica divergência de hash otimista ao salvar allowlist `always_allow`."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.status_code = 409


class UnsafeAllowlistPatternError(ValueError):
    """Indica padrão glob inválido ou que tenta escapar da pasta `sandbox/`."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.status_code = 400


def _iso_from_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _open_wal(db_path: Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _ensure_runtime_tables(path)
    conn = sqlite3.connect(path, timeout=max(float(SQLITE_TIMEOUT), 30.0))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(_TRUST_SCHEMA)
    return conn


def _recompute_trust(row: sqlite3.Row) -> float:
    score = 1.0
    score += int(row["auth_failures"] or 0) * -0.05
    score += int(row["injection_attempts"] or 0) * -0.15
    score += int(row["rate_limit_hits"] or 0) * -0.03
    score += int(row["secret_exposures"] or 0) * -0.20
    score += int(row["blocked_actions"] or 0) * -0.08
    score += int(row["failed_deliveries"] or 0) * -0.04
    score += int(row["approved_deliveries"] or 0) * 0.03
    return round(max(0.0, min(1.0, score)), 3)


def record_security_event(
    db_path: Path,
    event_type: str,
    *,
    agent_name: str = "",
    severity: str = "info",
    detail: str = "",
    dedupe_key: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Registra evento em `office_security_events` e recalcula `agent_trust_scores`."""
    ts = time.time() if now is None else float(now)
    iso = _iso_from_ts(ts)
    clean_type = mask_secrets((event_type or "security.note").strip())[:80]
    clean_agent = normalize_memory_agent(agent_name) if agent_name.strip() else ""
    safe_sev = severity if severity in {"info", "warning", "critical"} else "info"
    clean_detail = mask_secrets(" ".join((detail or "").split()))[:400]
    key = mask_secrets(dedupe_key.strip())[:120] if dedupe_key else f"sec:{clean_type}:{uuid.uuid4().hex[:12]}"

    trust_score: float | None = None
    with closing(_open_wal(db_path)) as conn, conn:
        existing = conn.execute(
            "SELECT id FROM office_security_events WHERE dedupe_key = ?",
            (key,),
        ).fetchone()
        if existing is None:
            cur = conn.execute(
                """INSERT INTO office_security_events
                   (dedupe_key, event_type, agent_name, severity, detail, created_at_epoch, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (key, clean_type, clean_agent, safe_sev, clean_detail, ts, iso),
            )
            ev_id = int(cur.lastrowid or 0)
            dedup = False
        else:
            ev_id = int(existing["id"])
            dedup = True

        if clean_agent and not dedup:
            conn.execute(
                """INSERT OR IGNORE INTO agent_trust_scores
                   (agent_name, dedupe_key, trust_score, updated_at, updated_at_iso)
                   VALUES (?, ?, 1.0, ?, ?)""",
                (clean_agent, f"trust:{clean_agent}", ts, iso),
            )
            spec = TRUST_EVENT_DELTAS.get(clean_type)
            if spec is not None:
                col_name = spec[0]
                conn.execute(
                    f"UPDATE agent_trust_scores SET {col_name} = {col_name} + 1, updated_at = ?, updated_at_iso = ? WHERE agent_name = ?",
                    (ts, iso, clean_agent),
                )
            row = conn.execute(
                "SELECT * FROM agent_trust_scores WHERE agent_name = ?",
                (clean_agent,),
            ).fetchone()
            assert row is not None
            trust_score = _recompute_trust(row)
            conn.execute(
                "UPDATE agent_trust_scores SET trust_score = ?, updated_at = ?, updated_at_iso = ? WHERE agent_name = ?",
                (trust_score, ts, iso, clean_agent),
            )
        elif clean_agent:
            row = conn.execute(
                "SELECT trust_score FROM agent_trust_scores WHERE agent_name = ?",
                (clean_agent,),
            ).fetchone()
            trust_score = float(row["trust_score"]) if row is not None else 1.0

    return {
        "id": ev_id,
        "deduplicated": dedup,
        "eventType": clean_type,
        "agentName": clean_agent or None,
        "severity": safe_sev,
        "trustScore": trust_score,
        "createdAt": iso,
    }


def get_agent_trust_scores(db_path: Path) -> dict[str, float]:
    """Lê Trust Score (`0.0..1.0`) de cada especialista sem criar banco inexistente."""
    scores: dict[str, float] = {agent: 1.0 for agent in OFFICE_DESK_ROLES}
    path = Path(db_path)
    if not path.is_file():
        return scores
    with _read_db(path) as conn:
        if "agent_trust_scores" not in _tables(conn):
            return scores
        for row in conn.execute("SELECT agent_name, trust_score FROM agent_trust_scores").fetchall():
            name = normalize_memory_agent(str(row["agent_name"]))
            scores[name] = round(max(0.0, min(1.0, float(row["trust_score"] or 1.0))), 3)
    return scores


def get_security_posture_summary(db_path: Path, *, now: float | None = None) -> dict[str, Any]:
    """Calcula `securityPostureScore` (`0..100`) e agrega incidentes + trust scores."""
    ts = time.time() if now is None else float(now)
    cutoff = ts - 86400.0
    trust_scores = get_agent_trust_scores(db_path)
    avg_trust = sum(trust_scores.values()) / max(1, len(trust_scores))

    total = critical = warning = recent = 0
    path = Path(db_path)
    if path.is_file():
        with _read_db(path) as conn:
            if "office_security_events" in _tables(conn):
                row = conn.execute(
                    """SELECT COUNT(*) AS total,
                              SUM(CASE WHEN severity = 'critical' THEN 1 ELSE 0 END) AS critical,
                              SUM(CASE WHEN severity = 'warning' THEN 1 ELSE 0 END) AS warning
                       FROM office_security_events"""
                ).fetchone()
                if row is not None:
                    total = int(row["total"] or 0)
                    critical = int(row["critical"] or 0)
                    warning = int(row["warning"] or 0)
                rec_row = conn.execute(
                    """SELECT COUNT(*) FROM office_security_events
                       WHERE severity IN ('warning', 'critical') AND created_at_epoch >= ?""",
                    (cutoff,),
                ).fetchone()
                recent = int(rec_row[0] or 0) if rec_row is not None else 0

    raw = 100.0 - (critical * 10.0) - (warning * 3.0) - (recent * 2.0)
    posture_score = int(round(max(0.0, min(100.0, raw * avg_trust))))
    return {
        "securityPostureScore": posture_score,
        "avgTrustScore": round(avg_trust, 3),
        "totalEvents": total,
        "criticalEvents": critical,
        "warningEvents": warning,
        "recentIncidents": recent,
        "trustScores": trust_scores,
    }


def _check_backup_freshness(db_path: Path, ts: float) -> dict[str, Any]:
    backup_dir = Path(db_path).resolve().parent / ".factory-locks" / "backups"
    files = (
        [p for p in backup_dir.iterdir() if p.is_file() and p.suffix.lower() in {".db", ".zip"}]
        if backup_dir.is_dir()
        else []
    )
    if not files:
        return {
            "id": "backup_freshness",
            "name": "Backup recente do banco",
            "status": "warn",
            "detail": "Nenhum backup encontrado em .factory-locks/backups.",
            "fixSafety": "safe",
        }
    latest = max(files, key=lambda p: p.stat().st_mtime)
    age_hours = max(0.0, (ts - latest.stat().st_mtime) / 3600.0)
    status = "pass" if age_hours < 24.0 else ("fail" if age_hours >= 168.0 else "warn")
    return {
        "id": "backup_freshness",
        "name": "Backup recente do banco",
        "status": status,
        "detail": f"Último backup ({latest.name}) tem {age_hours:.1f}h.",
        "fixSafety": "safe",
    }


def run_posture_scan(
    db_path: Path,
    *,
    root: Path | None = None,
    litellm_url: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Scanner leve de postura (`safe | requires-restart | requires-review`) no Windows 11."""
    ts = time.time() if now is None else float(now)
    checks: list[dict[str, Any]] = [_check_backup_freshness(db_path, ts)]

    target_url = (litellm_url or os.getenv("LITELLM_BASE_URL") or DEFAULT_LITELLM_BASE_URL).strip()
    host = (urlsplit(target_url).hostname or "").strip().lower()
    is_loopback = host in {"127.0.0.1", "localhost", "::1"}
    checks.append(
        {
            "id": "litellm_loopback_bind",
            "name": "LiteLLM restrito a loopback",
            "status": "pass" if is_loopback else "fail",
            "detail": f"Endpoint configurado: {mask_secrets(target_url)}",
            "fixSafety": "requires-restart",
        }
    )

    sandbox_posture = get_security_posture()
    monty_on = bool(sandbox_posture.get("montyAvailable"))
    checks.append(
        {
            "id": "monty_sandbox_ready",
            "name": "Sandbox Monty disponível",
            "status": "pass" if monty_on else "warn",
            "detail": str(sandbox_posture.get("summary") or "Sandbox verificado"),
            "fixSafety": "requires-review",
        }
    )

    summary = get_security_posture_summary(db_path, now=ts)
    fails = sum(1 for c in checks if c["status"] == "fail")
    warns = sum(1 for c in checks if c["status"] == "warn")
    overall = "at-risk" if fails > 0 else ("needs-attention" if warns > 0 else "hardened")
    return {
        "overall": overall,
        "securityPostureScore": summary["securityPostureScore"],
        "checks": checks,
        "checkedAt": _iso_from_ts(ts),
    }


def validate_sandbox_allowlist_pattern(pattern: str) -> str:
    """Garante padrão glob não vazio estritamente contido em `sandbox/`."""
    clean = " ".join((pattern or "").replace("\\", "/").split()).strip()
    if not clean:
        raise UnsafeAllowlistPatternError("Padrão `always_allow` vazio.")
    if len(clean) > 240:
        raise UnsafeAllowlistPatternError("Padrão `always_allow` excede 240 caracteres.")
    lowered = clean.lower()
    if any(tok in clean for tok in (";", "|", "&", "`", "$", ">", "<", "\n", "\r")):
        raise UnsafeAllowlistPatternError("Operadores de encadeamento/redirecionamento não são permitidos no padrão.")
    if ".." in clean or clean.startswith(("/", "\\")) or ":" in clean.split(" ")[0]:
        raise UnsafeAllowlistPatternError("Padrão tenta escapar do escopo `sandbox/`.")
    if "sandbox/" not in lowered:
        raise UnsafeAllowlistPatternError("Todo padrão `always_allow` precisa mirar explicitamente `sandbox/`.")
    return clean


def _compute_allowlist_hash(rules: dict[str, list[str]]) -> str:
    canonical = json.dumps(rules, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def get_exec_allowlist(db_path: Path) -> dict[str, Any]:
    """Lista padrões `always_allow` por especialista com hash SHA-256 otimista."""
    path = Path(db_path)
    rules: dict[str, list[str]] = {}
    if path.is_file():
        with _read_db(path) as conn:
            if "office_exec_allowlist" in _tables(conn):
                row = conn.execute("SELECT rules_json FROM office_exec_allowlist WHERE id = 1").fetchone()
                if row is not None:
                    try:
                        parsed = json.loads(str(row["rules_json"] or "{}"))
                        if isinstance(parsed, dict):
                            rules = {str(k): [str(p) for p in v] for k, v in parsed.items() if isinstance(v, list)}
                    except (TypeError, ValueError):
                        rules = {}
    return {"agents": rules, "hash": _compute_allowlist_hash(rules)}


def set_exec_allowlist(
    db_path: Path,
    agents: dict[str, list[str]],
    *,
    expected_hash: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Atualiza padrões glob `always_allow` com validação `sandbox/` e hash anti-conflito."""
    sanitized: dict[str, list[str]] = {}
    for raw_agent, patterns in sorted(agents.items()):
        canon = normalize_memory_agent(raw_agent)
        if not isinstance(patterns, list):
            raise UnsafeAllowlistPatternError(f"Lista inválida para '{canon}'.")
        sanitized[canon] = [validate_sandbox_allowlist_pattern(str(p)) for p in patterns]

    ts = time.time() if now is None else float(now)
    iso = _iso_from_ts(ts)
    new_hash = _compute_allowlist_hash(sanitized)
    rules_json = json.dumps(sanitized, sort_keys=True, ensure_ascii=False)

    with closing(_open_wal(db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        cur_row = conn.execute("SELECT config_hash FROM office_exec_allowlist WHERE id = 1").fetchone()
        current_hash = str(cur_row["config_hash"]) if cur_row is not None else _compute_allowlist_hash({})
        if expected_hash is not None and expected_hash != current_hash:
            raise AllowlistConflictError("Allowlist alterada concorrentemente; recarregue antes de salvar.")
        conn.execute(
            """INSERT INTO office_exec_allowlist (id, dedupe_key, rules_json, config_hash, updated_at, updated_at_iso)
               VALUES (1, 'exec_allowlist_singleton', ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                   rules_json = excluded.rules_json,
                   config_hash = excluded.config_hash,
                   updated_at = excluded.updated_at,
                   updated_at_iso = excluded.updated_at_iso""",
            (rules_json, new_hash, ts, iso),
        )
    record_security_event(
        db_path,
        "allowlist.updated",
        severity="info",
        detail=f"Allowlist sandbox/ atualizada ({sum(len(v) for v in sanitized.values())} padrões).",
        now=ts,
    )
    return {"agents": sanitized, "hash": new_hash, "updatedAt": iso}


def is_sandbox_command_allowed(db_path: Path, agent_name: str, command: str) -> bool:
    """Verifica se comando de sandbox casa com algum padrão glob `always_allow`."""
    canon = normalize_memory_agent(agent_name)
    norm_cmd = " ".join((command or "").replace("\\", "/").split()).strip().lower()
    if not norm_cmd or ".." in norm_cmd or "sandbox/" not in norm_cmd:
        return False
    if any(tok in norm_cmd for tok in (";", "|", "&", "`", "$", ">", "<")):
        return False
    allowlist = get_exec_allowlist(db_path)
    patterns = allowlist["agents"].get(canon, [])
    return any(fnmatchcase(norm_cmd, pat.lower()) for pat in patterns)
