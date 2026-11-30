"""Agendamento local de recuperação e propostas de evolução verificadas."""

import argparse
import asyncio
import hashlib
import importlib
import json
import logging
import math
import os
import subprocess
import sys
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from contextlib import redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiosqlite
from filelock import FileLock, Timeout

from .db import SQLITE_TIMEOUT, initialize_db
from .evolution import Analysis, EvolutionResult, Mutation, run_evolution
from .runner import RUN_ERRORS
from .supervisor import recover_pending

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EvolutionJob:
    repo_path: Path
    skill_path: Path
    executor: Callable[[Path], Any]
    analyst: Callable[[Any], Analysis]
    mutator: Callable[[Analysis, str], Mutation]
    holdout: Callable[[Path], float]
    phase: int = 1
    max_attempts: int = 3


Publisher = Callable[[EvolutionJob, EvolutionResult], Awaitable[str]]


def _git(repo: Path, *args: str) -> str:
    process = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False,
    )
    if process.returncode:
        raise RuntimeError(f"Git falhou: {process.stderr.strip()}")
    return process.stdout if "-z" in args else process.stdout.strip()


def _job_key(job: EvolutionJob, office_root: Path, sandbox_root: Path) -> str:
    repo = Path(job.repo_path).resolve()
    if job.phase == 1:
        if repo != office_root:
            raise ValueError("A Fase 1 só opera no repositório do escritório.")
    elif job.phase == 2:
        if repo == sandbox_root or not repo.is_relative_to(sandbox_root):
            raise ValueError("Alvos da Fase 2 devem estar dentro de sandbox/.")
    else:
        raise ValueError("A fase deve ser 1 ou 2.")
    head = _git(repo, "rev-parse", "--verify", "HEAD^{commit}")
    data = json.dumps([str(repo), str(job.skill_path), head, job.phase], ensure_ascii=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


async def _ledger(db_path: Path) -> None:
    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
        await db.execute("""CREATE TABLE IF NOT EXISTS scheduler_jobs (
            job_key TEXT PRIMARY KEY,
            state TEXT NOT NULL CHECK(state IN ('accepted', 'rejected', 'published')),
            branch TEXT,
            attempts INTEGER NOT NULL,
            baseline REAL NOT NULL,
            candidate REAL,
            proposal_url TEXT
        )""")
        await db.commit()


async def _get_job(db_path: Path, key: str) -> tuple | None:
    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
        async with db.execute(
            "SELECT state, branch, attempts, baseline, candidate FROM scheduler_jobs WHERE job_key=?",
            (key,),
        ) as cursor:
            return await cursor.fetchone()


async def _save_job(db_path: Path, key: str, result: EvolutionResult) -> None:
    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
        await db.execute(
            """INSERT OR IGNORE INTO scheduler_jobs
               (job_key, state, branch, attempts, baseline, candidate) VALUES (?, ?, ?, ?, ?, ?)""",
            (key, "accepted" if result.accepted else "rejected", result.branch,
             result.attempts, result.baseline, result.candidate),
        )
        await db.commit()


async def _mark_published(db_path: Path, key: str, url: str) -> None:
    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
        await db.execute(
            "UPDATE scheduler_jobs SET state='published', proposal_url=? WHERE job_key=? AND state='accepted'",
            (url, key),
        )
        await db.commit()


def _verify_proposal(job: EvolutionJob, result: EvolutionResult) -> None:
    if (
        not result.accepted
        or not result.branch
        or not result.branch.startswith("evolution/skill-")
        or result.candidate is None
        or not math.isfinite(result.baseline)
        or not math.isfinite(result.candidate)
        or result.candidate <= result.baseline
    ):
        raise ValueError("A proposta não passou pelo holdout.")
    repo = Path(job.repo_path).resolve()
    skill = Path(job.skill_path)
    if skill.is_absolute() or skill.name != "SKILL.md":
        raise ValueError("A proposta precisa alterar uma skill relativa ao repositório.")
    head = _git(repo, "rev-parse", "--verify", "HEAD^{commit}")
    parent = _git(repo, "rev-parse", "--verify", f"refs/heads/{result.branch}^{{commit}}^")
    changed = _git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", result.branch)
    if parent != head or changed.rstrip("\0") != skill.as_posix():
        raise ValueError("A branch da proposta foi alterada ou contém outras mudanças.")


async def run_cycle(
    db_path: Path,
    jobs: Sequence[EvolutionJob] = (),
    *,
    office_root: Path,
    sandbox_root: Path | None = None,
    publisher: Publisher | None = None,
) -> dict[str, int]:
    """Recupera sessões e avalia cada job uma vez por commit-base da skill."""
    db_path = Path(db_path).resolve()
    office = Path(office_root).resolve()
    sandbox = Path(sandbox_root).resolve() if sandbox_root else office / "sandbox"
    await initialize_db(db_path)
    locks = db_path.parent / ".factory-locks"
    locks.mkdir(exist_ok=True)
    summary = {"recovered": 0, "evaluated": 0, "published": 0, "skipped": 0, "failed": 0}
    try:
        with FileLock(locks / "scheduler.lock", timeout=0):
            recovery = await recover_pending(db_path)
            summary["recovered"] = recovery["recovered"]
            summary["failed"] = recovery["failed"]
            await _ledger(db_path)
            for job in jobs:
                try:
                    key = await asyncio.to_thread(_job_key, job, office, sandbox)
                    previous = await _get_job(db_path, key)
                    if previous is None:
                        result = await asyncio.to_thread(
                            run_evolution, job.repo_path, job.skill_path, job.executor,
                            job.analyst, job.mutator, job.holdout, max_attempts=job.max_attempts,
                        )
                        if key != await asyncio.to_thread(_job_key, job, office, sandbox):
                            raise RuntimeError("O commit-base mudou durante a avaliação.")
                        if result.accepted:
                            await asyncio.to_thread(_verify_proposal, job, result)
                        await _save_job(db_path, key, result)
                        summary["evaluated"] += 1
                        state = "accepted" if result.accepted else "rejected"
                    else:
                        state, branch, attempts, baseline, candidate = previous
                        result = EvolutionResult(state != "rejected", branch, attempts,
                                                 baseline, candidate, state == "rejected")
                        summary["skipped"] += 1
                    if state == "accepted" and publisher is not None:
                        await asyncio.to_thread(_verify_proposal, job, result)
                        url = await publisher(job, result)
                        if not url:
                            raise RuntimeError("O publicador não retornou a URL da proposta.")
                        await _mark_published(db_path, key, url)
                        summary["published"] += 1
                except RUN_ERRORS + (subprocess.SubprocessError, AssertionError, TypeError) as error:
                    logger.warning("Falha ao processar job de evolução (%s).", type(error).__name__)
                    summary["failed"] += 1
    except Timeout:
        summary["skipped"] += len(jobs)
    return summary


def _publish_github(job: EvolutionJob, result: EvolutionResult) -> str:
    _verify_proposal(job, result)
    repo = Path(job.repo_path).resolve()
    _git(repo, "fetch", "--no-tags", "origin", "main")
    base = _git(repo, "merge-base", "refs/remotes/origin/main", result.branch)
    changed = _git(repo, "diff", "--name-only", "-z", base, result.branch)
    if changed.rstrip("\0") != Path(job.skill_path).as_posix():
        raise ValueError("O PR conteria mudanças fora da skill avaliada.")
    _git(repo, "push", "-u", "origin", result.branch)
    existing = subprocess.run(
        ["gh", "pr", "list", "--head", result.branch, "--base", "main", "--state", "open",
         "--json", "url", "--jq", ".[0].url // empty"],
        cwd=repo, capture_output=True, text=True, encoding="utf-8", check=False,
    )
    if existing.returncode:
        raise RuntimeError(f"Não foi possível consultar o PR: {existing.stderr.strip()}")
    if existing.stdout.strip():
        return existing.stdout.strip()
    body = (f"Proposta para {job.skill_path.as_posix()}.\n\n"
            f"Holdout: baseline {result.baseline}, proposta {result.candidate}.\n")
    with tempfile.TemporaryDirectory(prefix="factory-pr-") as directory:
        body_file = Path(directory) / "body.md"
        body_file.write_text(body, encoding="utf-8")
        created = subprocess.run(
            ["gh", "pr", "create", "--base", "main", "--head", result.branch,
             "--title", f"Melhora a skill {job.skill_path.parent.name}", "--body-file", str(body_file)],
            cwd=repo, capture_output=True, text=True, encoding="utf-8", check=False,
        )
    if created.returncode:
        raise RuntimeError(f"Não foi possível abrir o PR: {created.stderr.strip()}")
    return created.stdout.strip()


async def publish_github(job: EvolutionJob, result: EvolutionResult) -> str:
    return await asyncio.to_thread(_publish_github, job, result)


def _load_job(reference: str) -> EvolutionJob:
    module_name, separator, factory_name = reference.partition(":")
    if not separator or not module_name or not factory_name:
        raise ValueError("Use --job modulo:funcao para carregar um job.")
    factory = getattr(importlib.import_module(module_name), factory_name)
    job = factory()
    if not isinstance(job, EvolutionJob):
        raise ValueError("A função configurada deve retornar EvolutionJob.")
    return job


async def _serve(args: argparse.Namespace) -> int:
    jobs = [_load_job(args.job)] if args.job else []
    while True:
        with redirect_stdout(sys.stderr):
            summary = await run_cycle(
                args.db, jobs, office_root=args.office, sandbox_root=args.sandbox,
                publisher=publish_github if args.publish else None,
            )
        if args.once:
            print(json.dumps(summary))
            return int(summary["failed"] > 0)
        if any(summary.values()):
            logger.info("Ciclo do agendador %s", summary)
        await asyncio.sleep(args.interval)


def main() -> None:
    parser = argparse.ArgumentParser(description="Agendador da fábrica com um worker.")
    parser.add_argument("--db", type=Path, default=Path("factory.db"))
    parser.add_argument("--office", type=Path, default=Path.cwd())
    parser.add_argument("--sandbox", type=Path)
    parser.add_argument(
        "--job", default=os.getenv("FACTORY_SCHEDULE_JOB"),
        help="Função modulo:funcao que retorna um EvolutionJob.",
    )
    parser.add_argument(
        "--publish", action="store_true",
        default=os.getenv("FACTORY_SCHEDULE_PUBLISH", "").lower() == "true",
        help="Publica propostas verificadas no GitHub.",
    )
    parser.add_argument("--interval", type=float, default=300)
    parser.add_argument("--workers", type=int, choices=[1], default=1)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("--interval deve ser um número positivo de segundos.")
    if args.publish and not args.job:
        parser.error("--publish exige --job.")
    logging.basicConfig(level=logging.INFO)
    try:
        result = asyncio.run(_serve(args))
    except KeyboardInterrupt:
        return
    raise SystemExit(result)


if __name__ == "__main__":
    main()
