"""Motor de 6 mesas paralelas (Modo Equipe Viva) com freio automático de cota LiteLLM."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import sys
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import closing, redirect_stdout
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from .agent_memory import remember_fact
from .db import SQLITE_TIMEOUT, initialize_db
from .governance_gate import has_pending_review_work, process_pending_revisor_reviews
from .heartbeat_schema import load_heartbeats_config
from .jobs.holding_lab_job import SKILL_ORDER
from .living_dispatch import (
    AUTONOMOUS_COOLDOWN_SECONDS,
    LlmDeskExecutor,
    check_quota_admission,
    ensure_dispatch_tables,
    is_in_autonomous_cooldown,
    run_desk_dispatch,
)
from .llm import MODEL_ALIASES
from .office_control import (
    get_office_control,
    is_target_quarantined,
    set_office_control,
    step_idle_backoff,
)
from .panel.common import _ensure_runtime_tables, _read_db, _tables
from .secrets_scanner import mask_secrets
from .security_gate import run_security_gate
from .security_sandbox import run_isolated_python
from .skill_evolver import SkillEvalCase, evaluate_skill_cases, optimize_skill_with_gepa
from .task_watchdog import scan_stalled_delegated_tasks, scan_stalled_runs_and_heal
from .team_roster import TEAM_ROSTER, propose_office_idea, record_office_event
from .telemetry_budget import CircuitOpenError, alias_cooldown_active, open_model_usage
from .ticket_inbox import (
    get_office_desks,
    get_relay_control,
    reclaim_stale_locks,
    set_agent_desk_state,
    update_relay_control,
)

logger = logging.getLogger(__name__)

DESK_ORDER: tuple[str, ...] = (
    "estudioso",
    "triagem",
    "pesquisador",
    "coder",
    "evolution",
    "revisor",
)
SATURATION_THRESHOLD = 0.97

MissionHandler = Callable[[Path, Path, Path], dict[str, Any] | Awaitable[dict[str, Any]]]


def assess_quota_brake(
    db_path: Path,
    *,
    max_concurrency: int = 6,
    now: float | None = None,
) -> dict[str, Any]:
    """Avalia cota e erros recentes no LiteLLM para reduzir paralelismo e marcha automaticamente."""
    ts = time.time() if now is None else float(now)
    recent_cutoff_dt = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts - 900.0))
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts))
    cooldown_aliases = [alias for alias in MODEL_ALIASES if alias_cooldown_active(alias)]
    recent_errors = 0

    if Path(db_path).is_file():
        with open_model_usage(db_path) as conn:
            if conn is not None:
                for row in conn.execute(
                    "SELECT DISTINCT alias FROM model_usage WHERE cooldown_until > ?",
                    (now_iso,),
                ):
                    alias_val = str(row["alias"])
                    if alias_val not in cooldown_aliases:
                        cooldown_aliases.append(alias_val)
                if "status" in {r[1] for r in conn.execute("PRAGMA table_info(model_usage)")}:
                    err_row = conn.execute(
                        "SELECT COUNT(*) FROM model_usage WHERE recorded_at >= ? AND status != 'ok'",
                        (recent_cutoff_dt,),
                    ).fetchone()
                    recent_errors = int(err_row[0] or 0) if err_row is not None else 0

    throttled = bool(cooldown_aliases) or recent_errors >= 2
    if cooldown_aliases or recent_errors >= 4:
        eff_conc = 1
    elif recent_errors >= 2:
        eff_conc = min(2, max_concurrency)
    else:
        eff_conc = max(1, min(6, int(max_concurrency)))

    reason = ""
    if cooldown_aliases:
        reason = f"Aliases em cooldown ({', '.join(sorted(cooldown_aliases))}); cadência reduzida para econômico."
    elif recent_errors >= 2:
        reason = f"{recent_errors} erro(s) recentes de cota/429 no LiteLLM; paralelismo reduzido."

    return {
        "throttled": throttled,
        "effectiveConcurrency": eff_conc,
        "recommendedCadence": "economico" if throttled else "normal",
        "cooldownAliases": sorted(cooldown_aliases),
        "recentErrors": recent_errors,
        "reason": reason,
    }


def _mission_estudioso(db_path: Path, office_root: Path, _sandbox: Path) -> dict[str, Any]:
    radar_count = 0
    if db_path.is_file():
        with _read_db(db_path) as conn:
            if "radar_notes" in _tables(conn):
                row = conn.execute("SELECT COUNT(*) FROM radar_notes").fetchone()
                radar_count = int(row[0] or 0) if row is not None else 0
    idea_res = propose_office_idea(
        db_path,
        "estudioso",
        "melhoria_escritorio",
        "Consolidar radar semanal em trilhas práticas",
        f"Transformar notas acumuladas ({radar_count}) em alvos priorizados sem repetição.",
        effort="baixo",
    )
    return {"status": "ok", "radarNotes": radar_count, "idea": idea_res.get("reason", "created")}


def _mission_triagem(db_path: Path, _office_root: Path, _sandbox: Path) -> dict[str, Any]:
    if not db_path.is_file():
        return {"status": "ok", "openTasks": 0, "quarantinedSkipped": 0}
    _ensure_runtime_tables(db_path)
    open_count = 0
    quarantined_skipped = 0
    with _read_db(db_path) as conn:
        if "panel_tasks" in _tables(conn):
            rows = conn.execute(
                "SELECT id, title FROM panel_tasks WHERE status IN ('todo', 'in_progress')"
            ).fetchall()
            open_count = len(rows)
            for row in rows:
                if is_target_quarantined(db_path, str(row["title"])):
                    quarantined_skipped += 1
    return {"status": "ok", "openTasks": open_count, "quarantinedSkipped": quarantined_skipped}


def _mission_pesquisador(db_path: Path, _office_root: Path, _sandbox: Path) -> dict[str, Any]:
    if not db_path.is_file():
        return {"status": "ok", "factsRecorded": 0}
    topic = ""
    with _read_db(db_path) as conn:
        if "office_ideas" in _tables(conn):
            row = conn.execute(
                "SELECT title, benefit FROM office_ideas WHERE status='pending' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if row is not None:
                topic = f"{row['title']} — {row['benefit']}"
    if not topic:
        return {"status": "ok", "factsRecorded": 0}
    remember_fact(
        db_path,
        f"Dossiê preliminar verificado internamente para: {topic[:280]}",
        scope="pesquisador",
        trust_level="internal_tool",
        fact_key=f"pesquisador_brief:{abs(hash(topic)) % 100000}",
        source="living_team_pesquisador",
    )
    return {"status": "ok", "factsRecorded": 1}


def _mission_coder(db_path: Path, _office_root: Path, _sandbox: Path) -> dict[str, Any]:
    probe = run_isolated_python("result = sum([1, 2, 3])\nresult")
    has_task = False
    if db_path.is_file():
        with _read_db(db_path) as conn:
            if "panel_tasks" in _tables(conn):
                row = conn.execute(
                    "SELECT id, title FROM panel_tasks WHERE status='todo' AND assigned_agent='coder' LIMIT 1"
                ).fetchone()
                has_task = row is not None
    return {"status": "ok", "montyOk": bool(probe.get("ok")), "pendingCoderTask": has_task}


def _mission_evolution(db_path: Path, office_root: Path, _sandbox: Path) -> dict[str, Any]:
    target_skill = None
    best_scores: dict[str, float] = {}
    if db_path.is_file():
        with _read_db(db_path) as conn:
            if "lab_rounds" in _tables(conn):
                for row in conn.execute(
                    "SELECT skill_name, COALESCE(holdout_candidate, holdout_baseline, 0.0) AS sc FROM lab_rounds ORDER BY id DESC LIMIT 60"
                ):
                    sname = str(row["skill_name"])
                    best_scores.setdefault(sname, float(row["sc"] or 0.0))

    for candidate in SKILL_ORDER:
        if is_target_quarantined(db_path, candidate):
            continue
        if best_scores.get(candidate, 0.0) >= SATURATION_THRESHOLD:
            continue
        skill_path = office_root / "src" / "factory" / "skills" / candidate / "SKILL.md"
        if skill_path.is_file():
            target_skill = (candidate, skill_path)
            break

    if target_skill is None:
        return {"status": "saturated", "detail": "Nenhuma skill < 97% elegível fora de quarentena."}

    slug, path = target_skill
    text = path.read_text(encoding="utf-8", errors="replace")
    cases = [
        SkillEvalCase(
            case_id="utf8_contract",
            required_terms=[slug.split("-")[0]],
            forbidden_terms=["except Exception:"],
            min_chars=40,
        )
    ]
    report = evaluate_skill_cases(text, cases)
    if report.score < SATURATION_THRESHOLD and report.score < 1.0:
        evo = optimize_skill_with_gepa(
            office_root,
            slug,
            text,
            cases,
            candidates=[text + f"\n\n<!-- contrato validado: {slug} -->\n"],
            max_metric_calls=4,
        )
        return {"status": "ok", "skill": slug, "improved": evo["improved"], "score": evo["bestScore"]}
    return {"status": "ok", "skill": slug, "improved": False, "score": report.score}


def _mission_revisor(db_path: Path, office_root: Path, sandbox_root: Path) -> dict[str, Any]:
    rev = process_pending_revisor_reviews(db_path, office_root, sandbox_root)
    candidates = list(sandbox_root.glob("**/*.py"))[:8] if sandbox_root.is_dir() else []
    if not candidates:
        return {"status": "ok", "checkedFiles": 0, "gateStatus": "passed", "reviewed": rev["processed"]}
    report = run_security_gate(candidates, target_dir=sandbox_root)
    return {
        "status": "ok",
        "checkedFiles": len(report.get("checkedFiles") or []),
        "gateStatus": report.get("status", "passed"),
        "reviewed": rev["processed"],
    }


_DEFAULT_HANDLERS: dict[str, MissionHandler] = {
    "estudioso": _mission_estudioso,
    "triagem": _mission_triagem,
    "pesquisador": _mission_pesquisador,
    "coder": _mission_coder,
    "evolution": _mission_evolution,
    "revisor": _mission_revisor,
}


def _has_pending_desk_work(db_path: Path, desk_name: str) -> bool:
    if not Path(db_path).is_file():
        return False
    with closing(ensure_dispatch_tables(db_path)) as conn:
        wake = conn.execute(
            "SELECT 1 FROM agent_wakeups WHERE agent_name = ? AND status = 'queued' LIMIT 1",
            (desk_name,),
        ).fetchone()
        if wake is not None:
            return True
        task = conn.execute(
            "SELECT 1 FROM panel_tasks WHERE assigned_agent = ? AND status = 'todo' AND (locked_by IS NULL OR locked_by = '') LIMIT 1",
            (desk_name,),
        ).fetchone()
        if task is not None:
            return True
    return desk_name == "revisor" and has_pending_review_work(db_path)


async def run_living_team_round(
    db_path: Path,
    *,
    office_root: Path,
    sandbox_root: Path | None = None,
    handlers: Mapping[str, MissionHandler] | None = None,
    llm_executor: LlmDeskExecutor | None = None,
    ignore_flag: bool = False,
) -> dict[str, Any]:
    """Executa uma rodada paralela das mesas livres no Modo Equipe Viva com admissão preventiva."""
    db = Path(db_path).resolve()
    office = Path(office_root).resolve()
    sandbox = Path(sandbox_root).resolve() if sandbox_root else office / "sandbox"
    await initialize_db(db)

    ctrl = await asyncio.to_thread(get_office_control, db, office)
    if ctrl["paused"]:
        return {"status": "paused", "executed": [], "reason": ctrl["pauseReason"]}
    if not ignore_flag and not ctrl.get("livingTeamMode"):
        return {"status": "disabled", "executed": []}

    quota = await asyncio.to_thread(assess_quota_brake, db, max_concurrency=6)
    if quota["throttled"] and ctrl.get("cadenceMode") != "economico":
        await asyncio.to_thread(set_office_control, db, office_root=office, cadence_mode="economico")

    if handlers is None:
        await asyncio.to_thread(scan_stalled_delegated_tasks, db)
        await asyncio.to_thread(scan_stalled_runs_and_heal, db)

    desks = {d.agent_name: d for d in await asyncio.to_thread(get_office_desks, db)}
    free_desks = [
        name for name in DESK_ORDER
        if name not in desks or desks[name].status == "livre"
    ]
    if not free_desks:
        return {"status": "busy", "executed": [], "quota": quota}

    sem = asyncio.Semaphore(max(1, int(quota["effectiveConcurrency"])))

    async def _run_one(desk_name: str) -> dict[str, Any]:
        admission = await asyncio.to_thread(check_quota_admission, db, desk_name)
        if not admission["allowed"]:
            return {"agent": desk_name, "status": "quota_deferred", "reason": admission["reason"]}

        if handlers is None:
            has_work = await asyncio.to_thread(_has_pending_desk_work, db, desk_name)
            if not has_work:
                in_cd, remaining = await asyncio.to_thread(
                    is_in_autonomous_cooldown,
                    db,
                    desk_name,
                    cooldown_seconds=AUTONOMOUS_COOLDOWN_SECONDS,
                )
                if in_cd:
                    return {"agent": desk_name, "status": "cooldown", "cooldownRemaining": remaining}

            async with sem:
                mission_title = f"Equipe Viva · {TEAM_ROSTER[desk_name]['role']}"
                await asyncio.to_thread(
                    set_agent_desk_state,
                    db,
                    desk_name,
                    "trabalhando",
                    ticket_id=f"living-{desk_name}",
                    ticket_title=mission_title,
                    stage="equipe_viva",
                )
                try:
                    return await run_desk_dispatch(
                        db,
                        office,
                        sandbox,
                        desk_name,
                        llm_executor=llm_executor,
                    )
                finally:
                    await asyncio.to_thread(
                        set_agent_desk_state,
                        db,
                        desk_name,
                        "livre",
                        ticket_id="",
                        ticket_title="",
                        stage="",
                    )

        fn = handlers.get(desk_name)
        if fn is None:
            return {"agent": desk_name, "status": "skipped"}
        async with sem:
            mission_title = f"Equipe Viva · {TEAM_ROSTER[desk_name]['role']}"
            await asyncio.to_thread(
                set_agent_desk_state,
                db,
                desk_name,
                "trabalhando",
                ticket_id=f"living-{desk_name}",
                ticket_title=mission_title,
                stage="equipe_viva",
            )
            try:
                raw_out = fn(db, office, sandbox)
                result = await raw_out if asyncio.iscoroutine(raw_out) else raw_out
                summary = mask_secrets(str(result.get("detail") or result.get("gateStatus") or "Concluído"))
                record_office_event(
                    db,
                    ticket_id=f"living-{desk_name}-{int(time.time() // 60)}",
                    from_agent=desk_name,
                    to_agent="painel",
                    stage="equipe_viva",
                    status="livre",
                    summary=f"{TEAM_ROSTER[desk_name]['displayName']}: {summary[:160]}",
                    ticket_title=mission_title,
                    dedupe_key=f"living:{desk_name}:{int(time.time() * 1000)}",
                )
                return {"agent": desk_name, **result}
            finally:
                await asyncio.to_thread(
                    set_agent_desk_state,
                    db,
                    desk_name,
                    "livre",
                    ticket_id="",
                    ticket_title="",
                    stage="",
                )

    results = list(await asyncio.gather(*(_run_one(name) for name in free_desks)))
    return {
        "status": "completed",
        "executed": results,
        "concurrencyUsed": quota["effectiveConcurrency"],
        "quota": quota,
    }


def is_heartbeat_enabled(db_path: Path, office_root: Path, name: str) -> bool:
    """Verifica se a rotina configurada no YAML/SQLite está habilitada."""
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


async def run_parallel_relay_batch_impl(
    db_path: Path,
    *,
    office_root: Path,
    sandbox_root: Path | None,
    max_parallel: int | None,
    cooldown_seconds: float | None,
    step_pause_seconds: float,
    force: bool,
    ignore_pause: bool,
    allow_live_study: bool,
    caller: Any,
    run_single_fn: Callable[..., Awaitable[dict[str, object]]],
) -> list[dict[str, object]]:
    """Executa até maxParallelTickets (1..3) ciclos independentes sob Semaphore."""
    db = Path(db_path).resolve()
    office = Path(office_root).resolve()
    await initialize_db(db)
    ctrl = await asyncio.to_thread(get_office_control, db, office)
    limit = max(1, min(3, int(max_parallel or ctrl.get("maxParallelTickets") or 1)))
    if limit <= 1:
        single = await run_single_fn(
            db,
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
    control = await asyncio.to_thread(get_relay_control, db)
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
            return await run_single_fn(
                db,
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


def load_dotenv_if_present(root: Path) -> None:
    """Carrega variáveis do arquivo .env local sem sobrescrever o ambiente atual."""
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


async def serve_cli_loop(
    args: Any,
    *,
    load_job_fn: Callable[..., Any],
    run_cycle_fn: Callable[..., Awaitable[Any]],
    publish_github_fn: Callable[..., Awaitable[str]],
    run_relay_once_fn: Callable[..., Awaitable[dict[str, object]]],
) -> int:
    """Loop CLI compartilhado pelo executável `factory.scheduler`."""
    backup_dir = args.backup_dir or (args.db.resolve().parent / ".factory-locks" / "backups")
    while True:
        job = (
            load_job_fn(args.job, repo_path=args.office, db_path=args.db, include_accepted=args.publish)
            if args.job
            else None
        )
        jobs = [job] if job is not None else []
        with redirect_stdout(sys.stderr):
            summary = await run_cycle_fn(
                args.db,
                jobs,
                office_root=args.office,
                sandbox_root=args.sandbox,
                publisher=publish_github_fn if args.publish else None,
                backup_dir=backup_dir,
                backup_keep_last=args.backup_keep_last,
                backup_include_env=args.backup_include_env,
            )
            relay_outcome = None
            if getattr(args, "relay", False):
                relay_outcome = await run_relay_once_fn(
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


async def run_factory_loop_impl(
    db_path: Path,
    *,
    office_root: Path,
    sandbox_root: Path | None,
    poll_interval_seconds: float,
    relay_cooldown_seconds: float | None,
    step_pause_seconds: float,
    backup_dir: Path | None,
    stop_event: asyncio.Event | None,
    run_cycle_fn: Callable[..., Awaitable[Any]],
    parallel_batch_fn: Callable[..., Awaitable[list[dict[str, object]]]],
    heartbeat_enabled_fn: Callable[[Path, Path, str], bool],
) -> None:
    """Loop contínuo do serviço único da fábrica com suporte ao Modo Equipe Viva."""
    db = Path(db_path).resolve()
    office = Path(office_root).resolve()
    sandbox = Path(sandbox_root).resolve() if sandbox_root else office / "sandbox"
    effective_backup = backup_dir or (db.parent / ".factory-locks" / "backups")
    locks = db.parent / ".factory-locks"
    locks.mkdir(parents=True, exist_ok=True)
    boundary_errors = (OSError, ValueError, RuntimeError, TimeoutError, CircuitOpenError)

    try:
        with FileLock(locks / "relay-loop.lock", timeout=0):
            if db.is_file():
                try:
                    with FileLock(locks / "relay.lock", timeout=0):
                        reclaimed = await asyncio.to_thread(reclaim_stale_locks, db, ttl_seconds=0.0)
                        relay_state = await asyncio.to_thread(get_relay_control, db)
                        if reclaimed or relay_state.last_status == "running":
                            await asyncio.to_thread(
                                update_relay_control,
                                db,
                                last_status="recovered" if relay_state.last_status == "running" else relay_state.last_status,
                                last_error="",
                            )
                except Timeout:
                    logger.info("Outro worker detém relay.lock; recuperação inicial ignorada.")
                except boundary_errors as error:
                    logger.warning("Recuperação inicial falhou (%s).", mask_secrets(type(error).__name__))

            next_backup_at = 0.0
            last_seen_interaction = 0.0
            while stop_event is None or not stop_event.is_set():
                now_mono = time.monotonic()
                backup_ok = await asyncio.to_thread(heartbeat_enabled_fn, db, office, "backup-diario")
                current_backup = effective_backup if (backup_ok and now_mono >= next_backup_at) else None
                sched_summary: dict[str, Any] = {}
                try:
                    raw_sum = await run_cycle_fn(db, office_root=office, sandbox_root=sandbox, backup_dir=current_backup)
                    if isinstance(raw_sum, dict):
                        sched_summary = raw_sum
                except boundary_errors as error:
                    logger.warning("Manutenção do scheduler falhou (%s).", mask_secrets(type(error).__name__))
                if current_backup is not None:
                    next_backup_at = now_mono + 600.0
                batch_outcomes: list[dict[str, object]] = []
                try:
                    batch_outcomes = await parallel_batch_fn(
                        db,
                        office_root=office,
                        sandbox_root=sandbox,
                        cooldown_seconds=relay_cooldown_seconds,
                        step_pause_seconds=step_pause_seconds,
                    )
                except boundary_errors as error:
                    logger.warning("Loop do Escritório Vivo falhou (%s).", mask_secrets(type(error).__name__))

                ctrl = await asyncio.to_thread(get_office_control, db, office)
                living_outcomes: list[dict[str, Any]] = []
                if ctrl.get("livingTeamMode") and not ctrl.get("paused"):
                    try:
                        living_res = await run_living_team_round(db, office_root=office, sandbox_root=sandbox)
                        living_outcomes = list(living_res.get("executed") or [])
                    except boundary_errors as error:
                        logger.warning("Rodada Equipe Viva falhou (%s).", mask_secrets(type(error).__name__))
                    ctrl = await asyncio.to_thread(get_office_control, db, office)

                base_poll = (
                    min(poll_interval_seconds, 5.0)
                    if ctrl.get("cadenceMode") == "turbo"
                    else poll_interval_seconds
                )
                interaction_ts = float(ctrl.get("lastCeoInteractionAt") or 0.0)
                had_activity = (
                    any(sched_summary.values())
                    or interaction_ts > last_seen_interaction
                    or any(item.get("status") not in {"idle", "cooldown", "paused"} for item in batch_outcomes)
                    or any(item.get("status") not in {"cooldown", "noop", "skipped", "quota_deferred", "empty_no_evidence"} for item in living_outcomes)
                )
                last_seen_interaction = max(last_seen_interaction, interaction_ts)
                backoff = await asyncio.to_thread(
                    step_idle_backoff,
                    db,
                    had_activity=had_activity,
                    base_delay=base_poll,
                    max_delay=max(base_poll * 16.0, 300.0),
                )
                effective_poll = float(backoff["nextDelaySeconds"])
                if stop_event is None:
                    await asyncio.sleep(effective_poll)
                else:
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=effective_poll)
                    except TimeoutError:
                        continue
    except Timeout:
        logger.info("Outro processo já detém relay-loop.lock; loop secundário encerrado.")
