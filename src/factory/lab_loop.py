"""Loop contínuo da Fase 1 em ADK 2.15.1 (Estudo Externo -> Evolução -> Auditoria WAL)."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import math
import os
import sqlite3
import sys
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite
from google.adk.agents.context import Context
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.apps import App
from google.adk.events.event import Event
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.workflow import RetryConfig, Workflow, node
from google.genai import types

from .benchmark_eval import LlmCaller
from .db import SQLITE_TIMEOUT, initialize_db, retry_wal_open_read
from .evolution import run_evolution
from .external_study import Distiller, Fetcher, run_external_study
from .guardrails import LocalGuardrailPlugin
from .jobs.holding_lab_job import (
    SKILL_ORDER,
    StructuredClient,
    build_skill_job,
    select_next_skill,
)
from .nightly_challenger import NightlyResult, PromotionEvent, SkillProposal, run_nightly
from .nightly_challenger import main as _nightly_main
from .runner import RUN_ERRORS
from .telemetry import configure_phoenix

logger = logging.getLogger(__name__)

_LAB_SCHEMA = """
CREATE TABLE IF NOT EXISTS lab_rounds (
    id INTEGER PRIMARY KEY,
    dedupe_key TEXT UNIQUE NOT NULL,
    skill_name TEXT NOT NULL,
    study_ingested INTEGER NOT NULL,
    study_skipped INTEGER NOT NULL,
    study_failed INTEGER NOT NULL,
    train_baseline REAL NOT NULL,
    holdout_baseline REAL NOT NULL,
    holdout_candidate REAL,
    accepted INTEGER NOT NULL,
    branch TEXT,
    attempts INTEGER NOT NULL,
    diagnosis_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


async def initialize_lab_db(db_path: Path) -> None:
    await initialize_db(db_path)

    async def _init() -> None:
        async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
            await db.executescript(_LAB_SCHEMA)
            await db.commit()

    await retry_wal_open_read(_init)


async def record_lab_round(db_path: Path, summary: dict[str, Any]) -> bool:
    await initialize_lab_db(db_path)
    dedupe_key = str(summary["dedupe_key"])
    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
        cur = await db.execute(
            """INSERT OR IGNORE INTO lab_rounds (
                   dedupe_key, skill_name, study_ingested, study_skipped, study_failed,
                   train_baseline, holdout_baseline, holdout_candidate,
                   accepted, branch, attempts, diagnosis_json, created_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                dedupe_key,
                str(summary["skill_name"]),
                int(summary["study"]["ingested"]),
                int(summary["study"]["skipped"]),
                int(summary["study"]["failed"]),
                float(summary["train_baseline"]),
                float(summary["holdout_baseline"]),
                summary["holdout_candidate"],
                int(bool(summary["accepted"])),
                summary["branch"],
                int(summary["attempts"]),
                json.dumps(summary["diagnosis"], ensure_ascii=False),
                str(summary["created_at"]),
            ),
        )
        inserted = cur.rowcount == 1
        await db.commit()
    return inserted


def build_lab_round_app(
    *,
    repo_path: Path,
    db_path: Path,
    skill_name: str,
    run_study: bool = True,
    max_attempts: int = 2,
    fetcher: Fetcher | None = None,
    distiller: Distiller | None = None,
    use_llm_distill: bool = True,
    structured_client: StructuredClient | None = None,
    benchmark_caller: LlmCaller | None = None,
) -> App:
    """Constrói Dynamic Workflow ADK 2.15.1 para 1 rodada do Laboratório da Fase 1."""
    repo = Path(repo_path).resolve()
    db = Path(db_path).resolve()

    @node(name="lab_external_study", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def study_node() -> dict[str, int]:
        if not run_study:
            return {"ingested": 0, "skipped": 0, "failed": 0}
        return await run_external_study(
            db,
            topic=skill_name,
            fetcher=fetcher,
            distiller=distiller,
            use_llm_distill=use_llm_distill,
        )

    @node(name="lab_evolve_skill", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def evolve_node() -> dict[str, Any]:
        job = build_skill_job(
            skill_name,
            repo,
            db_path=db,
            structured_client=structured_client,
            benchmark_caller=benchmark_caller,
            max_attempts=max_attempts,
        )
        captured_train: dict[str, Any] = {"train_score": 0.0, "cases": []}

        def capturing_executor(worktree: Path) -> dict[str, Any]:
            report = job.executor(worktree)
            if not captured_train["cases"]:
                captured_train["train_score"] = float(report.get("train_score", 0.0))
                captured_train["cases"] = list(report.get("cases") or [])
            return report

        evo = await asyncio.to_thread(
            run_evolution,
            job.repo_path,
            job.skill_path,
            capturing_executor,
            job.analyst,
            job.mutator,
            job.holdout,
            max_attempts=job.max_attempts,
            min_delta=0.03,
            max_growth=0.25,
            min_overlap=0.80,
            db_path=db,
        )
        return {
            "train_baseline": captured_train["train_score"],
            "train_cases": captured_train["cases"],
            "holdout_baseline": evo.baseline,
            "holdout_candidate": evo.candidate,
            "accepted": evo.accepted,
            "branch": evo.branch,
            "attempts": evo.attempts,
            "circuit_open": evo.circuit_open,
        }

    @node(name="lab_round_orchestrator", rerun_on_resume=True, retry_config=RetryConfig(max_attempts=1))
    async def orchestrate(ctx: Context) -> AsyncIterator[Event]:
        study_stats = await ctx.run_node(study_node)
        evo_stats = await ctx.run_node(evolve_node)
        now = datetime.now(timezone.utc).isoformat()
        round_token = uuid.uuid4().hex[:12]
        dedupe_key = hashlib.sha256(
            f"{skill_name}|{now}|{round_token}".encode("utf-8")
        ).hexdigest()[:24]
        summary = {
            "dedupe_key": dedupe_key,
            "skill_name": skill_name,
            "study": study_stats,
            "train_baseline": evo_stats["train_baseline"],
            "holdout_baseline": evo_stats["holdout_baseline"],
            "holdout_candidate": evo_stats["holdout_candidate"],
            "accepted": evo_stats["accepted"],
            "branch": evo_stats["branch"],
            "attempts": evo_stats["attempts"],
            "circuit_open": evo_stats["circuit_open"],
            "diagnosis": evo_stats["train_cases"],
            "created_at": now,
        }
        await record_lab_round(db, summary)
        yield Event(output=summary)

    return App(
        name="factory_lab_round",
        root_agent=Workflow(name="lab_round_workflow", edges=[("START", orchestrate)]),
        plugins=[LocalGuardrailPlugin(repo)],
    )


async def run_lab_round(
    *,
    repo_path: Path,
    db_path: Path,
    skill_name: str | None = None,
    run_study: bool = True,
    max_attempts: int = 2,
    fetcher: Fetcher | None = None,
    distiller: Distiller | None = None,
    use_llm_distill: bool = True,
    structured_client: StructuredClient | None = None,
    benchmark_caller: LlmCaller | None = None,
) -> dict[str, Any]:
    """Executa 1 rodada completa (Estudo Externo -> Benchmark/Evolução -> Auditoria WAL)."""
    db = Path(db_path).resolve()
    await initialize_lab_db(db)
    chosen = skill_name or select_next_skill(db)
    app = build_lab_round_app(
        repo_path=repo_path,
        db_path=db,
        skill_name=chosen,
        run_study=run_study,
        max_attempts=max_attempts,
        fetcher=fetcher,
        distiller=distiller,
        use_llm_distill=use_llm_distill,
        structured_client=structured_client,
        benchmark_caller=benchmark_caller,
    )
    sessions = InMemorySessionService()
    session = await sessions.create_session(app_name=app.name, user_id="holding-lab")
    result: dict[str, Any] | None = None
    async with Runner(app=app, session_service=sessions) as runner:
        async for event in runner.run_async(
            user_id="holding-lab",
            session_id=session.id,
            new_message=types.Content(role="user", parts=[types.Part(text=f"Rodada {chosen}")]),
            run_config=RunConfig(streaming_mode=StreamingMode.NONE),
        ):
            if isinstance(event.output, dict) and "dedupe_key" in event.output:
                result = event.output
    if result is None:
        raise RuntimeError("A rodada do laboratório terminou sem resumo estruturado.")
    return result


async def run_lab_rounds(
    *,
    repo_path: Path,
    db_path: Path,
    rounds: int = 1,
    skills: Sequence[str] | None = None,
    run_study: bool = True,
    max_attempts: int = 2,
) -> list[dict[str, Any]]:
    if rounds < 1:
        raise ValueError("rounds deve ser >= 1.")
    results: list[dict[str, Any]] = []
    for idx in range(rounds):
        chosen = skills[idx % len(skills)] if skills else None
        summary = await run_lab_round(
            repo_path=repo_path,
            db_path=db_path,
            skill_name=chosen,
            run_study=run_study,
            max_attempts=max_attempts,
        )
        results.append(summary)
    return results


def _load_dotenv_if_present(repo_path: Path) -> None:
    """Carrega .env local apenas para variáveis ausentes no ambiente (nunca loga valores)."""
    env_file = repo_path / ".env"
    if not env_file.is_file():
        return
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _study_lab_main() -> None:
    parser = argparse.ArgumentParser(description="Laboratório contínuo da Fase 1 da Holding.")
    parser.add_argument("--db", type=Path, default=Path("factory.db"))
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--skill", choices=SKILL_ORDER, help="Força uma skill específica.")
    parser.add_argument("--rounds", type=int, default=1, help="Número de rodadas (modo finito).")
    parser.add_argument("--max-attempts", type=int, default=2)
    parser.add_argument("--no-study", action="store_true", help="Pula a coleta externa.")
    parser.add_argument("--continuous", action="store_true", help="Roda em loop contínuo 24/7.")
    parser.add_argument("--interval", type=float, default=900.0, help="Intervalo entre rodadas (s).")
    args = parser.parse_args()
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("--interval precisa ser positivo e finito.")

    logging.basicConfig(level=logging.INFO)
    repo = args.repo.resolve()
    _load_dotenv_if_present(repo)
    configure_phoenix()

    async def _run() -> list[dict[str, Any]]:
        if not args.continuous:
            return await run_lab_rounds(
                repo_path=repo,
                db_path=args.db.resolve(),
                rounds=args.rounds,
                skills=[args.skill] if args.skill else None,
                run_study=not args.no_study,
                max_attempts=args.max_attempts,
            )
        while True:
            try:
                summary = await run_lab_round(
                    repo_path=repo,
                    db_path=args.db.resolve(),
                    skill_name=args.skill,
                    run_study=not args.no_study,
                    max_attempts=args.max_attempts,
                )
                logger.info(
                    "Rodada %s concluída: train=%.3f holdout=%.3f->%s accepted=%s branch=%s",
                    summary["skill_name"],
                    summary["train_baseline"],
                    summary["holdout_baseline"],
                    summary["holdout_candidate"],
                    summary["accepted"],
                    summary["branch"],
                )
            except RUN_ERRORS + (sqlite3.Error,) as err:
                logger.warning("Rodada falhou (%s); aguardando próximo ciclo.", type(err).__name__)
            await asyncio.sleep(args.interval)

    try:
        with redirect_stdout(sys.stderr):
            output = asyncio.run(_run())
    except KeyboardInterrupt:
        return
    print(json.dumps(output, ensure_ascii=False))


def main() -> None:
    # Ambos os comandos legados compartilham --repo; --events/--holdout
    # identificam a promoção noturna, preservando a CLI contínua da Fase 1.
    if any(arg in {"--events", "--holdout"} or arg.startswith(("--events=", "--holdout="))
           for arg in sys.argv[1:]):
        _nightly_main()
    else:
        _study_lab_main()


if __name__ == "__main__":
    main()
