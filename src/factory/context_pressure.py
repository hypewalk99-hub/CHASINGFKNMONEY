"""Cálculo de pressão da janela de contexto por mesa a partir de `model_usage`."""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from .llm import (
    CODE_MODEL,
    FAST_MODEL,
    MEDIA_MODEL,
    SMALL_OLLAMA_MODEL,
    TRIAGE_MODEL,
    resolve_litellm_config_path,
)
from .secrets_scanner import mask_secrets
from .telemetry_budget import open_model_usage

DEFAULT_CONTEXT_WINDOWS: dict[str, int] = {
    TRIAGE_MODEL: 32_768,
    FAST_MODEL: 128_000,
    CODE_MODEL: 128_000,
    MEDIA_MODEL: 128_000,
    SMALL_OLLAMA_MODEL: 32_768,
    "gemini": 1_000_000,
    "qwen": 131_072,
    "llama": 131_072,
    "deepseek": 65_536,
    "default": 128_000,
}

WARN_RATIO = 0.70
CRITICAL_RATIO = 0.90


def load_model_context_catalog(root: Path | None = None) -> dict[str, int]:
    """Carrega janelas de contexto configuradas em `litellm_combos.yaml` + padrões."""
    catalog = dict(DEFAULT_CONTEXT_WINDOWS)
    if root is None:
        return catalog
    cfg_path = resolve_litellm_config_path(root)
    if not cfg_path.is_file():
        return catalog
    try:
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return catalog
    model_list = raw.get("model_list") if isinstance(raw, dict) else None
    if not isinstance(model_list, list):
        return catalog
    for entry in model_list:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("model_name") or "").strip().casefold()
        info = entry.get("model_info") if isinstance(entry.get("model_info"), dict) else {}
        limit = info.get("max_input_tokens") or info.get("context_window_tokens")
        if name and isinstance(limit, (int, float)) and int(limit) > 0:
            catalog[name] = int(limit)
    return catalog


def resolve_context_window(
    model_or_alias: str | None,
    *,
    catalog: Mapping[str, int] | None = None,
    root: Path | None = None,
) -> int:
    """Resolve o tamanho da janela de contexto para um alias/modelo."""
    table = catalog if catalog is not None else load_model_context_catalog(root)
    raw = str(model_or_alias or "").strip().casefold()
    if not raw:
        return int(table.get("default", 128_000))
    if raw in table:
        return int(table[raw])
    tail = raw.rsplit("/", 1)[-1]
    if tail in table:
        return int(table[tail])
    for key, value in table.items():
        if key != "default" and key in raw:
            return int(value)
    return int(table.get("default", 128_000))


def classify_context_pressure(
    tokens_in: int,
    tokens_out: int,
    context_window_tokens: int,
) -> dict[str, Any]:
    """Classifica ocupação de contexto em `ok` / `warn` (>=70%) / `critical` (>=90%)."""
    in_tok = max(0, int(tokens_in))
    out_tok = max(0, int(tokens_out))
    used = in_tok + out_tok
    limit = max(1, int(context_window_tokens))
    pct = round((used / limit) * 100.0, 1)
    if pct >= CRITICAL_RATIO * 100.0:
        state = "critical"
        pace = "Queima rápida"
    elif pct >= WARN_RATIO * 100.0:
        state = "warn"
        pace = "Subindo"
    else:
        state = "ok"
        pace = "Estável"
    return {
        "tokensIn": in_tok,
        "tokensOut": out_tok,
        "usedTokens": used,
        "contextWindowTokens": limit,
        "usagePercent": pct,
        "thresholdState": state,
        "paceLabel": pace,
    }


def _match_agent_routine(routine_id: str, agent_names: Iterable[str]) -> str | None:
    clean = routine_id.strip().casefold()
    if not clean:
        return None
    for agent in agent_names:
        low = agent.casefold()
        if clean == low or clean.startswith(f"{low}:") or clean.startswith(f"living:{low}") or clean.startswith(f"desk:{low}") or clean.startswith(f"chat:{low}"):
            return agent
    return None


def compute_desks_context_pressure(
    db_path: Path,
    desks: Iterable[Mapping[str, Any]],
    *,
    root: Path | None = None,
    now: float | None = None,
    window_seconds: float = 3600.0,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Agrega pressão de contexto recente por mesa sem criar banco."""
    desk_list = list(desks)
    catalog = load_model_context_catalog(root)
    agent_names = [str(d.get("agentName") or "") for d in desk_list if d.get("agentName")]
    ts = time.time() if now is None else float(now)
    cutoff_iso = datetime.fromtimestamp(max(0.0, ts - window_seconds), tz=timezone.utc).isoformat()

    usage_by_agent: dict[str, dict[str, Any]] = {}
    path = Path(db_path)
    if path.is_file():
        with open_model_usage(path) as conn:
            if conn is not None:
                rows = conn.execute(
                    """SELECT routine_id, alias, route, input_tokens, output_tokens, recorded_at
                       FROM model_usage
                       WHERE recorded_at >= ?
                       ORDER BY recorded_at DESC""",
                    (cutoff_iso,),
                ).fetchall()
                for row in rows:
                    matched = _match_agent_routine(str(row["routine_id"] or ""), agent_names)
                    if not matched:
                        continue
                    slot = usage_by_agent.setdefault(
                        matched,
                        {"tokensIn": 0, "tokensOut": 0, "model": str(row["route"] or row["alias"] or "")},
                    )
                    slot["tokensIn"] += int(row["input_tokens"] or 0)
                    slot["tokensOut"] += int(row["output_tokens"] or 0)
                    if not slot["model"]:
                        slot["model"] = str(row["route"] or row["alias"] or "")

    per_desk: dict[str, dict[str, Any]] = {}
    warn_count = 0
    critical_count = 0
    highest_percent = 0.0
    highest_agent: str | None = None

    for desk in desk_list:
        agent = str(desk.get("agentName") or "")
        if not agent:
            continue
        model_ref = str((usage_by_agent.get(agent) or {}).get("model") or desk.get("modelAlias") or FAST_MODEL)
        ctx_limit = resolve_context_window(model_ref, catalog=catalog)
        stats = usage_by_agent.get(agent) or {"tokensIn": 0, "tokensOut": 0}
        pressure = classify_context_pressure(stats["tokensIn"], stats["tokensOut"], ctx_limit)
        pressure["agentName"] = mask_secrets(agent)
        pressure["model"] = mask_secrets(model_ref)
        per_desk[agent] = pressure

        if pressure["thresholdState"] == "warn":
            warn_count += 1
        elif pressure["thresholdState"] == "critical":
            critical_count += 1
        if pressure["usagePercent"] >= highest_percent:
            highest_percent = float(pressure["usagePercent"])
            if pressure["usedTokens"] > 0 or highest_agent is None:
                highest_agent = agent

    summary = {
        "highestPercent": highest_percent,
        "highestAgent": mask_secrets(highest_agent) if highest_agent else None,
        "warnCount": warn_count,
        "criticalCount": critical_count,
        "alertActive": (warn_count + critical_count) > 0,
    }
    return per_desk, summary
