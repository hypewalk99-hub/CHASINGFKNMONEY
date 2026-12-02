"""Agendamento local de recuperação e propostas de evolução verificadas."""

import argparse
import asyncio
import importlib
import json
import logging
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite
from filelock import FileLock, Timeout

from .backup import create_backup
from .compaction import MemoryLintReport, lint_memory_db
from .db import SQLITE_TIMEOUT, initialize_db
from .estudioso import MemorySyncReport, sync_radar_notes_to_memory
from .evolution import Analysis, EvolutionJob, EvolutionResult, Mutation, evolution_job_key, run_evolution
from .runner import RUN_ERRORS
from .secrets_scanner import mask_secrets, scan_text
from .supervisor import recover_pending
from .telemetry_budget import track_agent_cycle

logger = logging.getLogger(__name__)


Publisher = Callable[[EvolutionJob, EvolutionResult], Awaitable[str]]
HOLDING_LAB_JOB = "factory.jobs.holding_lab_job:build_job"


def _gh_executable() -> str:
    found = shutil.which("gh")
    if found:
        return found
    fallback = Path(r"C:\Program Files\GitHub CLI\gh.exe")
    return str(fallback) if fallback.is_file() else "gh"


def _git(repo: Path, *args: str) -> str:
    process = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=30, check=False,
    )
    if process.returncode:
        raise RuntimeError(f"Git falhou: {mask_secrets(process.stderr.strip())}")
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
    return evolution_job_key(repo, job.skill_path, head, job.phase)


async def _ledger(db_path: Path) -> None:
    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
        await db.execute("""CREATE TABLE IF NOT EXISTS scheduler_jobs (
            job_key TEXT PRIMARY KEY,
            state TEXT NOT NULL CHECK(state IN ('accepted', 'rejected', 'published')),
            branch TEXT,
            attempts INTEGER NOT NULL,
            baseline REAL NOT NULL,
            candidate REAL,
            proposal_url TEXT,
            skill_path TEXT
        )""")
        async with db.execute("PRAGMA table_info(scheduler_jobs)") as cursor:
            columns = {row[1] for row in await cursor.fetchall()}
        if "skill_path" not in columns:
            await db.execute("ALTER TABLE scheduler_jobs ADD COLUMN skill_path TEXT")
        await db.commit()


async def _get_job(db_path: Path, key: str) -> tuple | None:
    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
        async with db.execute(
            "SELECT state, branch, attempts, baseline, candidate FROM scheduler_jobs WHERE job_key=?",
            (key,),
        ) as cursor:
            return await cursor.fetchone()


async def _save_job(db_path: Path, key: str, result: EvolutionResult, skill_path: Path) -> None:
    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
        await db.execute(
            """INSERT OR IGNORE INTO scheduler_jobs
               (job_key, state, branch, attempts, baseline, candidate, skill_path)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (key, "accepted" if result.accepted else "rejected", result.branch,
             result.attempts, result.baseline, result.candidate, skill_path.as_posix()),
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
    if scan_text(_git(repo, "show", f"refs/heads/{result.branch}:{skill.as_posix()}")):
        raise ValueError("A proposta contém um segredo.")


def _daily_backup(
    office: Path, db_path: Path, backup_dir: Path, *, keep_last: int, include_env: bool,
) -> None:
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    # O nome só se torna visível após o manifesto e todos os arquivos serem publicados.
    if any(snapshot.is_dir() and not snapshot.is_symlink() and not snapshot.is_junction()
           and (snapshot / "manifest.json").is_file()
           for snapshot in backup_dir.glob(f"factory-backup-{day}T*")):
        return
    create_backup(office, backup_dir, db_path=db_path, keep_last=keep_last, include_env=include_env)


def _due_for_maintenance(db_path: Path, task_name: str, min_interval_seconds: int) -> bool:
    from contextlib import closing

    now = datetime.now(timezone.utc)
    with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn, conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS scheduler_maintenance (
                task_name TEXT PRIMARY KEY,
                last_run_at TEXT NOT NULL
            )"""
        )
        row = conn.execute(
            "SELECT last_run_at FROM scheduler_maintenance WHERE task_name=?",
            (task_name,),
        ).fetchone()
        if row is not None:
            try:
                last = datetime.fromisoformat(row[0])
                if (now - last).total_seconds() < min_interval_seconds:
                    return False
            except ValueError:
                pass
        conn.execute(
            """INSERT INTO scheduler_maintenance(task_name, last_run_at)
               VALUES (?, ?)
               ON CONFLICT(task_name) DO UPDATE SET last_run_at=excluded.last_run_at""",
            (task_name, now.isoformat()),
        )
    return True


def run_memory_sync(db_path: Path, *, force: bool = False) -> MemorySyncReport | None:
    """Gancho diário de Memory Sync (executa no máximo 1x a cada 24h, salvo force=True)."""
    if not force and not _due_for_maintenance(db_path, "memory_sync", 86400):
        return None
    return sync_radar_notes_to_memory(db_path)


def run_memory_lint(db_path: Path, *, force: bool = False) -> MemoryLintReport | None:
    """Gancho semanal de Memory Lint (executa no máximo 1x a cada 7 dias, salvo force=True)."""
    if not force and not _due_for_maintenance(db_path, "memory_lint", 7 * 86400):
        return None
    return lint_memory_db(db_path)


async def run_cycle(
    db_path: Path,
    jobs: Sequence[EvolutionJob] = (),
    *,
    office_root: Path,
    sandbox_root: Path | None = None,
    publisher: Publisher | None = None,
    backup_dir: Path | None = None,
    backup_keep_last: int = 7,
    backup_include_env: bool = False,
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
            async with track_agent_cycle(db_path, "scheduler", "Recuperação e avaliação de skills") as activity:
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
                            await _save_job(db_path, key, result, job.skill_path)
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
                activity.failed = summary["failed"] > 0
                activity.summary = (
                    f"{summary['recovered']} recuperadas, {summary['evaluated']} avaliadas, "
                    f"{summary['published']} publicadas, {summary['skipped']} ignoradas, {summary['failed']} falhas."
                )
            if backup_dir is not None:
                try:
                    await asyncio.to_thread(
                        _daily_backup, office, db_path, backup_dir,
                        keep_last=backup_keep_last, include_env=backup_include_env,
                    )
                except (OSError, sqlite3.Error, ValueError) as error:
                    logger.warning("Backup diário falhou (%s).", type(error).__name__)
            try:
                await asyncio.to_thread(run_memory_sync, db_path)
                await asyncio.to_thread(run_memory_lint, db_path)
            except (OSError, sqlite3.Error, ValueError) as error:
                logger.warning("Manutenção de memória falhou (%s).", type(error).__name__)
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
    gh = _gh_executable()
    existing = subprocess.run(
        [gh, "pr", "list", "--head", result.branch, "--base", "main", "--state", "open",
         "--json", "url", "--jq", ".[0].url // empty"],
        cwd=repo, capture_output=True, text=True, encoding="utf-8", timeout=30, check=False,
    )
    if existing.returncode:
        raise RuntimeError(f"Não foi possível consultar o PR: {mask_secrets(existing.stderr.strip())}")
    if existing.stdout.strip():
        return existing.stdout.strip()
    body = (f"Proposta para {job.skill_path.as_posix()}.\n\n"
            f"Holdout: baseline {result.baseline}, proposta {result.candidate}.\n")
    with tempfile.TemporaryDirectory(prefix="factory-pr-") as directory:
        body_file = Path(directory) / "body.md"
        body_file.write_text(body, encoding="utf-8")
        created = subprocess.run(
            [gh, "pr", "create", "--base", "main", "--head", result.branch,
             "--title", f"Melhora a skill {job.skill_path.parent.name}", "--body-file", str(body_file)],
            cwd=repo, capture_output=True, text=True, encoding="utf-8", timeout=30, check=False,
        )
    if created.returncode:
        raise RuntimeError(f"Não foi possível abrir o PR: {mask_secrets(created.stderr.strip())}")
    return created.stdout.strip()


async def publish_github(job: EvolutionJob, result: EvolutionResult) -> str:
    return await asyncio.to_thread(_publish_github, job, result)


def _load_job(
    reference: str, *, repo_path: Path | None = None, db_path: Path | None = None,
    include_accepted: bool = False,
) -> EvolutionJob | None:
    module_name, separator, factory_name = reference.partition(":")
    if not separator or not module_name or not factory_name:
        raise ValueError("Use --job modulo:funcao para carregar um job.")
    factory = getattr(importlib.import_module(module_name), factory_name)
    if reference == HOLDING_LAB_JOB and repo_path is not None and db_path is not None:
        job = factory(repo_path=repo_path, db_path=db_path, require_pending=True,
                      include_accepted=include_accepted)
        if job is None:
            return None
    else:
        job = factory()
    if not isinstance(job, EvolutionJob):
        raise ValueError("A função configurada deve retornar EvolutionJob.")
    return job


async def _serve(args: argparse.Namespace) -> int:
    backup_dir = args.backup_dir
    if backup_dir is None:
        backup_dir = args.db.resolve().parent / ".factory-locks" / "backups"
    while True:
        job = _load_job(args.job, repo_path=args.office, db_path=args.db,
                        include_accepted=args.publish) if args.job else None
        jobs = [job] if job is not None else []
        with redirect_stdout(sys.stderr):
            summary = await run_cycle(
                args.db, jobs, office_root=args.office, sandbox_root=args.sandbox,
                publisher=publish_github if args.publish else None,
                backup_dir=backup_dir,
                backup_keep_last=args.backup_keep_last,
                backup_include_env=args.backup_include_env,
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
    parser.add_argument("--backup-dir", type=Path, help="Destino local dos snapshots diários.")
    parser.add_argument("--backup-keep-last", type=int, default=7)
    parser.add_argument("--backup-include-env", action="store_true")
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
    if args.backup_keep_last < 1:
        parser.error("--backup-keep-last deve ser pelo menos 1.")
    logging.basicConfig(level=logging.INFO)
    try:
        result = asyncio.run(_serve(args))
    except KeyboardInterrupt:
        return
    raise SystemExit(result)


if __name__ == "__main__":
    main()
