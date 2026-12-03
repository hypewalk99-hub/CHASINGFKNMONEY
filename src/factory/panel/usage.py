"""Rotas de custos de modelos, consumo diário e rotinas de mídia."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Query

from ..llm import CODE_MODEL, FAST_MODEL, MEDIA_MODEL, TRIAGE_MODEL
from ..secrets_scanner import mask_secrets
from ..telemetry_budget import alias_cooldown_active, open_model_usage


def _usage_dates(days: int) -> tuple[datetime, str, str]:
    now = datetime.now(timezone.utc)
    today = now.date()
    first = date.fromordinal(max(1, today.toordinal() - days + 1))
    tomorrow = date.fromordinal(today.toordinal() + 1)
    return now, first.isoformat(), tomorrow.isoformat()


def _today_cost(db_path: Path) -> float:
    _, first, tomorrow = _usage_dates(1)
    with open_model_usage(db_path) as conn:
        if conn is None:
            return 0.0
        return float(
            conn.execute(
                "SELECT TOTAL(cost_usd) FROM model_usage WHERE recorded_at >= ? AND recorded_at < ?",
                (first, tomorrow),
            ).fetchone()[0]
        )


def register_usage_routes(
    app: FastAPI,
    db_path: Path,
    *,
    cooldown_checker: Callable[[str], bool] = alias_cooldown_active,
) -> None:
    @app.get("/api/costs")
    def costs(days: int = Query(30, ge=1)) -> dict:
        now, first, tomorrow = _usage_dates(days)
        with open_model_usage(db_path) as conn:
            rows = (
                []
                if conn is None
                else conn.execute(
                    """
                SELECT alias, COUNT(*) AS requests, SUM(input_tokens) AS input_tokens,
                       SUM(output_tokens) AS output_tokens, TOTAL(cost_usd) AS cost_usd,
                       MAX(cooldown_until) AS cooldown_until
                FROM model_usage WHERE recorded_at >= ? AND recorded_at < ?
                GROUP BY alias ORDER BY alias
            """,
                    (first, tomorrow),
                ).fetchall()
            )
        by_alias = [
            {
                "alias": row["alias"],
                "requests": row["requests"],
                "inputTokens": row["input_tokens"],
                "outputTokens": row["output_tokens"],
                "costUsd": row["cost_usd"],
                "cooldownActive": (
                    row["cooldown_until"] > now.isoformat() or cooldown_checker(row["alias"])
                ),
            }
            for row in rows
        ]
        known_aliases = {item["alias"] for item in by_alias}
        by_alias.extend(
            {
                "alias": alias,
                "requests": 0,
                "inputTokens": 0,
                "outputTokens": 0,
                "costUsd": 0.0,
                "cooldownActive": True,
            }
            for alias in (TRIAGE_MODEL, FAST_MODEL, CODE_MODEL, MEDIA_MODEL)
            if alias not in known_aliases and cooldown_checker(alias)
        )
        by_alias.sort(key=lambda item: item["alias"])
        return {
            "periodDays": days,
            "totalCostUsd": sum((item["costUsd"] for item in by_alias), 0.0),
            "totalTokens": sum(item["inputTokens"] + item["outputTokens"] for item in by_alias),
            "totalRequests": sum(item["requests"] for item in by_alias),
            "byAlias": by_alias,
        }

    @app.get("/api/costs/daily")
    def daily_costs(days: int = Query(14, ge=1)) -> dict:
        _, first, tomorrow = _usage_dates(days)
        with open_model_usage(db_path) as conn:
            rows = (
                []
                if conn is None
                else conn.execute(
                    """
                SELECT substr(recorded_at, 1, 10) AS day, COUNT(*) AS requests,
                       SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens,
                       TOTAL(cost_usd) AS cost_usd
                FROM model_usage WHERE recorded_at >= ? AND recorded_at < ?
                GROUP BY day ORDER BY day
            """,
                    (first, tomorrow),
                ).fetchall()
            )
        return {
            "days": [
                {
                    "date": row["day"],
                    "requests": row["requests"],
                    "inputTokens": row["input_tokens"],
                    "outputTokens": row["output_tokens"],
                    "costUsd": row["cost_usd"],
                }
                for row in rows
            ]
        }

    @app.get("/api/routines/image-costs")
    def image_costs() -> dict:
        with open_model_usage(db_path) as conn:
            rows = (
                []
                if conn is None
                else conn.execute(
                    """
                SELECT routine_id, CASE
                    WHEN route LIKE '%gemma3:4b' THEN 'gemma3:4b'
                    WHEN route = 'holding-ollama-media-fallback' THEN route
                    ELSE alias END AS media_alias,
                    COUNT(*) AS calls, TOTAL(cost_usd) AS cost_usd, MAX(recorded_at) AS last_run_at
                FROM model_usage
                WHERE alias = ? OR route IN (?, 'holding-ollama-media-fallback')
                      OR route LIKE '%gemma3:4b'
                GROUP BY routine_id, media_alias ORDER BY last_run_at DESC, routine_id, media_alias
            """,
                    (MEDIA_MODEL, MEDIA_MODEL),
                ).fetchall()
            )
        items = [
            {
                "routineId": mask_secrets(row["routine_id"]),
                "alias": row["media_alias"],
                "calls": row["calls"],
                "costUsd": row["cost_usd"],
                "lastRunAt": row["last_run_at"].removesuffix("+00:00") + "Z",
            }
            for row in rows
        ]
        return {
            "totalCostUsd": sum((item["costUsd"] for item in items), 0.0),
            "totalCalls": sum(item["calls"] for item in items),
            "items": items,
        }
