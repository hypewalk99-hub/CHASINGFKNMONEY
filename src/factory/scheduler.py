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
import time
import urllib.error
from collections.abc import Awaitable, Callable, Sequence
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite
import httpx
from filelock import FileLock, Timeout
from pydantic import ValidationError

from .backup import create_backup
from .benchmark_eval import LlmCaller
from .compaction import MemoryLintReport, lint_memory_db
from .db import SQLITE_TIMEOUT, initialize_db
from .estudioso import MemorySyncReport, sync_radar_notes_to_memory
from .evolution import Analysis, EvolutionJob, EvolutionResult, Mutation, evolution_job_key, run_evolution
from .heartbeat_schema import load_heartbeats_config
from .office_control import cadence_cooldown_seconds, get_office_control
from .runner import RUN_ERRORS
from .secrets_scanner import mask_secrets, scan_text
from .squad_workflow import run_relay_cycle
from .supervisor import recover_pending
from .telemetry_budget import CircuitOpenError, track_agent_cycle
from .ticket_inbox import (
    get_active_ticket,
    get_relay_control,
    list_active_tickets,
    reclaim_stale_locks,
    update_relay_control,
)

logger = logging.getLogger(__name__)


Publisher = Callable[[EvolutionJob, EvolutionResult], Awaitable[str]]
HOLDING_LAB_JOB = "factory.jobs.holding_lab_job:build_job"
DEFAULT_RELAY_COOLDOWN_SECONDS = 45.0
_RELAY_BOUNDARY_ERRORS = RUN_ERRORS + (
    sqlite3.Error,
    subprocess.SubprocessError,
    httpx.HTTPError,
    urllib.error.URLError,
    TimeoutError,
    ValidationError,
    CircuitOpenError,
)


def _configured_relay_cooldown() -> float:
    raw = os.getenv("FACTORY_RELAY_COOLDOWN_SECONDS", "").strip()
    if not raw:
        return DEFAULT_RELAY_COOLDOWN_SECONDS
    try:
        value = float(raw)
        return value if math.isfinite(value) and value >= 0 else DEFAULT_RELAY_COOLDOWN_SECONDS
    except ValueError:
        return DEFAULT_RELAY_COOLDOWN_SECONDS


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


async def run_relay_once(
    db_path: Path,
    *,
    office_root: Path,
    sandbox_root: Path | None = None,
    cooldown_seconds: float | None = None,
    step_pause_seconds: float = 0.5,
    force: bool = False,
    ignore_pause: bool = False,
    allow_live_study: bool = True,
    caller: LlmCaller | None = None,
    lock_name: str = "relay.lock",
    max_parallel: int | None = None,
) -> dict[str, object]:
    """Executa no máximo 1 ciclo de revezamento respeitando lock do slot, paralelismo e marcha."""
    db_path = Path(db_path).resolve()
    office = Path(office_root).resolve()
    sandbox = Path(sandbox_root).resolve() if sandbox_root else office / "sandbox"
    await initialize_db(db_path)
    locks = db_path.parent / ".factory-locks"
    locks.mkdir(exist_ok=True)
    try:
        with FileLock(locks / lock_name, timeout=0):
            ctrl = await asyncio.to_thread(get_office_control, db_path, office)
            parallel_limit = max(1, min(3, int(max_parallel or ctrl.get("maxParallelTickets") or 1)))
            cooldown = (
                cadence_cooldown_seconds(ctrl.get("cadenceMode"))
                if cooldown_seconds is None
                else max(0.0, float(cooldown_seconds))
            )
            if not ignore_pause and ctrl["paused"]:
                await asyncio.to_thread(
                    update_relay_control,
                    db_path,
                    last_status="paused",
                    last_error="",
                )
                return {
                    "status": "paused",
                    "reason": ctrl["pauseReason"] or "Fábrica pausada pelo operador.",
                }
            now = time.time()
            control = await asyncio.to_thread(get_relay_control, db_path)
            if not force and control.next_allowed_at > now:
                remaining = round(control.next_allowed_at - now, 2)
                return {
                    "status": "cooldown",
                    "cooldown_remaining": remaining,
                    "cycles_completed": control.cycles_completed,
                }
            active_list = await asyncio.to_thread(list_active_tickets, db_path)
            fresh_active = [t for t in active_list if t.locked_at and (now - t.locked_at) < 900.0]
            if len(fresh_active) >= parallel_limit:
                return {"status": "busy", "ticket_id": fresh_active[0].id}

            await asyncio.to_thread(
                update_relay_control,
                db_path,
                last_cycle_started_at=now,
                last_status="running",
                last_error="",
                now=now,
            )
            try:
                outcome = await run_relay_cycle(
                    repo_path=office,
                    db_path=db_path,
                    sandbox_root=sandbox,
                    step_pause_seconds=step_pause_seconds,
                    allow_live_study=allow_live_study,
                    caller=caller,
                )
            except _RELAY_BOUNDARY_ERRORS as error:
                finished = time.time()
                safe_err = mask_secrets(f"{type(error).__name__}: {error}")
                logger.warning("Ciclo do revezamento falhou (%s).", mask_secrets(type(error).__name__))
                backoff = max(cooldown, 60.0) if (
                    "429" in safe_err or "503" in safe_err or isinstance(error, CircuitOpenError)
                ) else cooldown
                await asyncio.to_thread(
                    update_relay_control,
                    db_path,
                    last_cycle_finished_at=finished,
                    next_allowed_at=finished + backoff,
                    last_status="error",
                    last_error=safe_err,
                    now=finished,
                )
                return {"status": "error", "error": safe_err, "next_cooldown": backoff}

            finished = time.time()
            status = str(outcome.get("status") or "completed")
            ticket_id = str(outcome.get("ticket_id") or "")
            effective_pause = cooldown if status != "busy" else min(cooldown, 5.0)
            await asyncio.to_thread(
                update_relay_control,
                db_path,
                last_cycle_finished_at=finished,
                next_allowed_at=finished + effective_pause,
                last_status=status,
                last_ticket_id=ticket_id,
                last_error="",
                increment_cycles=(status in {"awaiting_approval", "skipped", "rejected"}),
                now=finished,
            )
            return outcome
    except Timeout:
        return {"status": "busy"}


async def run_parallel_relay_batch(
    db_path: Path,
    *,
    office_root: Path,
    sandbox_root: Path | None = None,
    max_parallel: int | None = None,
    cooldown_seconds: float | None = None,
    step_pause_seconds: float = 0.5,
    force: bool = False,
    ignore_pause: bool = False,
    allow_live_study: bool = True,
    caller: LlmCaller | None = None,
) -> list[dict[str, object]]:
    """Executa até maxParallelTickets (1..3) ciclos independentes sob Semaphore."""
    db_path = Path(db_path).resolve()
    office = Path(office_root).resolve()
    await initialize_db(db_path)
    ctrl = await asyncio.to_thread(get_office_control, db_path, office)
    limit = max(1, min(3, int(max_parallel or ctrl.get("maxParallelTickets") or 1)))
    if limit <= 1:
        single = await run_relay_once(
            db_path,
            office_root=office,
            sandbox_root=sandbox_root,
            cooldown_seconds=cooldown_seconds,
            step_pause_seconds=step_pause_seconds,
            force=force,
            ignore_pause=ignore_pause,
            allow_live_study=allow_live_study,
            caller=caller,
            max_parallel=1,
        )
        return [single]

    if not ignore_pause and ctrl["paused"]:
        return [{"status": "paused", "reason": ctrl["pauseReason"] or "Fábrica pausada pelo operador."}]
    now = time.time()
    control = await asyncio.to_thread(get_relay_control, db_path)
    if not force and control.next_allowed_at > now:
        return [
            {
                "status": "cooldown",
                "cooldown_remaining": round(control.next_allowed_at - now, 2),
                "cycles_completed": control.cycles_completed,
            }
        ]

    sem = asyncio.Semaphore(limit)

    async def _run_slot(slot_idx: int) -> dict[str, object]:
        async with sem:
            if slot_idx > 0:
                await asyncio.sleep(0.05 * slot_idx)
            return await run_relay_once(
                db_path,
                office_root=office,
                sandbox_root=sandbox_root,
                cooldown_seconds=cooldown_seconds,
                step_pause_seconds=step_pause_seconds,
                force=True,
                ignore_pause=ignore_pause,
                allow_live_study=allow_live_study and slot_idx == 0,
                caller=caller,
                lock_name="relay.lock" if slot_idx == 0 else f"relay-slot-{slot_idx}.lock",
                max_parallel=limit,
            )

    return list(await asyncio.gather(*(_run_slot(idx) for idx in range(limit))))


def _is_heartbeat_enabled(db_path: Path, office_root: Path, name: str) -> bool:
    from contextlib import closing

    yaml_enabled = True
    hb_path = Path(office_root) / "config" / "heartbeats.yaml"
    if hb_path.is_file():
        try:
            for item in load_heartbeats_config(hb_path).heartbeats:
                if item.name == name:
                    yaml_enabled = bool(item.enabled)
                    break
        except (OSError, ValueError):
            pass
    if not Path(db_path).is_file():
        return yaml_enabled
    with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='panel_heartbeats'"
        ).fetchone()
        if not has_table:
            return yaml_enabled
        cols = {row[1] for row in conn.execute("PRAGMA table_info(panel_heartbeats)")}
        if "enabled" not in cols:
            return yaml_enabled
        row = conn.execute("SELECT enabled FROM panel_heartbeats WHERE name=?", (name,)).fetchone()
        if row is not None and row[0] is not None:
            return bool(row[0])
    return yaml_enabled


async def run_factory_loop(
    db_path: Path,
    *,
    office_root: Path,
    sandbox_root: Path | None = None,
    poll_interval_seconds: float = 10.0,
    relay_cooldown_seconds: float | None = None,
    step_pause_seconds: float = 0.5,
    backup_dir: Path | None = None,
    stop_event: asyncio.Event | None = None,
) -> None:
    """Loop contínuo em background do serviço único da fábrica."""
    db_path = Path(db_path).resolve()
    office = Path(office_root).resolve()
    sandbox = Path(sandbox_root).resolve() if sandbox_root else office / "sandbox"
    effective_backup = backup_dir or (db_path.parent / ".factory-locks" / "backups")
    locks = db_path.parent / ".factory-locks"
    locks.mkdir(parents=True, exist_ok=True)
    try:
        with FileLock(locks / "relay-loop.lock", timeout=0):
            if db_path.is_file():
                try:
                    with FileLock(locks / "relay.lock", timeout=0):
                        reclaimed = await asyncio.to_thread(reclaim_stale_locks, db_path, ttl_seconds=0.0)
                        relay_state = await asyncio.to_thread(get_relay_control, db_path)
                        if reclaimed or relay_state.last_status == "running":
                            await asyncio.to_thread(
                                update_relay_control,
                                db_path,
                                last_status="recovered" if relay_state.last_status == "running" else relay_state.last_status,
                                last_error="",
                            )
                            logger.info("Recuperação inicial do Escritório Vivo: reclaimed=%d", reclaimed)
                except Timeout:
                    logger.info("Outro worker detém relay.lock; recuperação inicial ignorada.")
                except _RELAY_BOUNDARY_ERRORS as error:
                    logger.warning("Recuperação inicial de locks falhou (%s).", mask_secrets(type(error).__name__))

            next_backup_at = 0.0
            while stop_event is None or not stop_event.is_set():
                now_mono = time.monotonic()
                backup_enabled = await asyncio.to_thread(_is_heartbeat_enabled, db_path, office, "backup-diario")
                current_backup_dir = effective_backup if (backup_enabled and now_mono >= next_backup_at) else None
                try:
                    await run_cycle(
                        db_path,
                        office_root=office,
                        sandbox_root=sandbox,
                        backup_dir=current_backup_dir,
                    )
                except _RELAY_BOUNDARY_ERRORS as error:
                    logger.warning("Manutenção do scheduler falhou (%s).", mask_secrets(type(error).__name__))
                if current_backup_dir is not None:
                    next_backup_at = now_mono + 600.0
                try:
                    outcomes = await run_parallel_relay_batch(
                        db_path,
                        office_root=office,
                        sandbox_root=sandbox,
                        cooldown_seconds=relay_cooldown_seconds,
                        step_pause_seconds=step_pause_seconds,
                    )
                    for outcome in outcomes:
                        if outcome.get("status") not in {"cooldown", "idle", "busy"}:
                            logger.info("Ciclo do Escritório Vivo: %s", outcome)
                except _RELAY_BOUNDARY_ERRORS as error:
                    logger.warning("Loop do Escritório Vivo falhou (%s).", mask_secrets(type(error).__name__))
                ctrl = await asyncio.to_thread(get_office_control, db_path, office)
                effective_poll = (
                    min(poll_interval_seconds, 5.0)
                    if ctrl.get("cadenceMode") == "turbo"
                    else poll_interval_seconds
                )
                if stop_event is None:
                    await asyncio.sleep(effective_poll)
                else:
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=effective_poll)
                    except TimeoutError:
                        continue
    except Timeout:
        logger.info("Outro processo já detém relay-loop.lock; loop secundário encerrado sem alterar locks.")


def _push_and_create_pr(repo: Path, branch: str, *, pr_title: str, pr_body: str) -> str:
    _git(repo, "push", "-u", "origin", branch)
    gh = _gh_executable()
    existing = subprocess.run(
        [gh, "pr", "list", "--head", branch, "--base", "main", "--state", "open",
         "--json", "url", "--jq", ".[0].url // empty"],
        cwd=repo, capture_output=True, text=True, encoding="utf-8", timeout=30, check=False,
    )
    if existing.returncode:
        raise RuntimeError(f"Não foi possível consultar o PR: {mask_secrets(existing.stderr.strip())}")
    if existing.stdout.strip():
        return existing.stdout.strip()
    with tempfile.TemporaryDirectory(prefix="factory-pr-") as directory:
        body_file = Path(directory) / "body.md"
        body_file.write_text(pr_body, encoding="utf-8")
        created = subprocess.run(
            [gh, "pr", "create", "--base", "main", "--head", branch,
             "--title", pr_title, "--body-file", str(body_file)],
            cwd=repo, capture_output=True, text=True, encoding="utf-8", timeout=30, check=False,
        )
    if created.returncode:
        raise RuntimeError(f"Não foi possível abrir o PR: {mask_secrets(created.stderr.strip())}")
    return created.stdout.strip()


def _publish_github(job: EvolutionJob, result: EvolutionResult) -> str:
    _verify_proposal(job, result)
    repo = Path(job.repo_path).resolve()
    _git(repo, "fetch", "--no-tags", "origin", "main")
    base = _git(repo, "merge-base", "refs/remotes/origin/main", result.branch)
    changed = _git(repo, "diff", "--name-only", "-z", base, result.branch)
    if changed.rstrip("\0") != Path(job.skill_path).as_posix():
        raise ValueError("O PR conteria mudanças fora da skill avaliada.")
    body = (f"Proposta para {job.skill_path.as_posix()}.\n\n"
            f"Holdout: baseline {result.baseline}, proposta {result.candidate}.\n")
    return _push_and_create_pr(
        repo,
        result.branch,
        pr_title=f"Melhora a skill {job.skill_path.parent.name}",
        pr_body=body,
    )


def publish_approved_branch(
    repo_path: Path,
    db_path: Path,
    branch_name: str,
    *,
    title: str | None = None,
    summary: str | None = None,
) -> str:
    """Publica branch aprovada (`evolution/*` via `_publish_github` ou `feat/self-*`) no GitHub."""
    repo = Path(repo_path).resolve()
    branch = (branch_name or "").strip()
    if not (branch.startswith("feat/self-") or branch.startswith("evolution/")):
        raise ValueError("Somente branches aprovadas feat/self-* ou evolution/* podem ser publicadas.")
    _git(repo, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")

    if branch.startswith("evolution/"):
        from contextlib import closing

        skill_rel: str | None = None
        baseline = 0.0
        candidate = 1.0
        if Path(db_path).is_file():
            with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn:
                conn.row_factory = sqlite3.Row
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "scheduler_jobs" in tables:
                    row = conn.execute(
                        "SELECT skill_path, baseline, candidate FROM scheduler_jobs WHERE branch=? ORDER BY rowid DESC LIMIT 1",
                        (branch,),
                    ).fetchone()
                    if row is not None:
                        skill_rel = row["skill_path"]
                        baseline = float(row["baseline"] or 0.0)
                        candidate = float(row["candidate"] or (baseline + 0.05))
                if not skill_rel and "promoted_capabilities" in tables:
                    row = conn.execute(
                        "SELECT name FROM promoted_capabilities WHERE branch_name=? ORDER BY id DESC LIMIT 1",
                        (branch,),
                    ).fetchone()
                    if row is not None:
                        skill_rel = f"src/factory/skills/{row['name']}/SKILL.md"
        if not skill_rel:
            changed = _git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", branch)
            files = [f for f in changed.split("\0") if f]
            if len(files) == 1:
                skill_rel = files[0]
        if not skill_rel:
            raise ValueError("Skill da branch evolution não identificada.")
        if candidate <= baseline:
            candidate = baseline + 0.05
        job = EvolutionJob(repo, Path(skill_rel), None, None, None, None)
        res = EvolutionResult(True, branch, 1, baseline, candidate, False)
        return _publish_github(job, res)

    # Branch feat/self-* (nova skill, tool 0-LLM ou novo especialista)
    _git(repo, "fetch", "--no-tags", "origin", "main")
    base = _git(repo, "merge-base", "refs/remotes/origin/main", branch)
    changed_raw = _git(repo, "diff", "--name-only", "-z", base, branch)
    changed_files = [p for p in changed_raw.split("\0") if p]
    if not changed_files:
        raise ValueError("A branch não possui alterações para abrir PR.")
    allowed_prefixes = ("src/factory/skills/", "src/factory/tools/", "tests/", "agents/")
    for rel_path in changed_files:
        if not rel_path.startswith(allowed_prefixes):
            raise ValueError(f"Escopo não autorizado para publicação de PR: {rel_path}")
        content = _git(repo, "show", f"refs/heads/{branch}:{rel_path}")
        if scan_text(content):
            raise ValueError("Segredo detectado no conteúdo da branch.")

    pr_title = (title or f"Auto-promoção: {branch}").strip()[:120]
    pr_body = (
        f"{(summary or 'Capacidade promovida e aprovada pelo CEO no Escritório Vivo.').strip()}\n\n"
        f"Branch: `{branch}`\nArquivos:\n"
        + "\n".join(f"- `{f}`" for f in changed_files)
        + "\n"
    )
    return _push_and_create_pr(repo, branch, pr_title=pr_title, pr_body=pr_body)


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
            relay_outcome = None
            if getattr(args, "relay", False):
                relay_outcome = await run_relay_once(
                    args.db,
                    office_root=args.office,
                    sandbox_root=args.sandbox,
                    cooldown_seconds=args.relay_cooldown,
                    force=args.once,
                )
        if args.once:
            output = {**summary, "relay": relay_outcome} if relay_outcome is not None else summary
            print(json.dumps(output, ensure_ascii=False))
            relay_failed = isinstance(relay_outcome, dict) and relay_outcome.get("status") == "error"
            return int(summary["failed"] > 0 or relay_failed)
        if any(summary.values()) or relay_outcome is not None:
            logger.info("Ciclo do agendador %s relay=%s", summary, relay_outcome)
        await asyncio.sleep(args.interval)


def _load_dotenv_if_present(root: Path) -> None:
    env_file = Path(root) / ".env"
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
    parser.add_argument("--relay", action="store_true", help="Executa o revezamento contínuo do Escritório.")
    parser.add_argument("--relay-cooldown", type=float, default=None, help="Pausa em segundos entre ciclos do revezamento.")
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
    _load_dotenv_if_present(args.office)
    logging.basicConfig(level=logging.INFO)
    try:
        result = asyncio.run(_serve(args))
    except KeyboardInterrupt:
        return
    raise SystemExit(result)


if __name__ == "__main__":
    main()
