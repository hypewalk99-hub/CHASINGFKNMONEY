"""Execução paralela supervisionada com nós dinâmicos do ADK."""

import asyncio
import hashlib
import json
import re
import sqlite3
import subprocess
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any

from google.adk.agents.context import Context
from google.adk.apps import App
from google.adk.events.event import Event
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.workflow import RetryConfig, Workflow, node
from google.genai import types
from openai import APIError
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .guardrails import LocalGuardrailPlugin
from .ticket_inbox import (
    checkout_ticket,
    complete_ticket,
    enqueue_ticket,
    release_ticket,
)


class SwarmTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
    payload: Any

    @field_validator("task_id")
    @classmethod
    def valid_windows_name(cls, value: str) -> str:
        reserved = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                    *(f"lpt{i}" for i in range(1, 10))}
        if value.casefold() in reserved:
            raise ValueError("Identificador reservado pelo Windows.")
        return value


class SwarmResult(BaseModel):
    results: dict[str, Any]
    success: bool
    failures: int
    circuit_open: bool


@dataclass(frozen=True, slots=True)
class PlannedTask:
    """Uma tarefa extraída de ``schemas/spec-driven/tasks.md``."""

    task_id: str
    parallel: bool
    story: str
    description: str
    file_path: str


_TASK_LINE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\[[ xX]\]\s*)?"
    r"(?P<task_id>[A-Za-z0-9][A-Za-z0-9_-]*)\s+"
    r"(?P<markers>(?:\[[^\]]+\]\s*)*)"
    r"(?P<body>.+?)\s*$"
)
_STORY_MARKER = re.compile(r"\[([^\]]+)\]")


def _normalized_task_path(value: str) -> str:
    """Normaliza separadores e maiúsculas sem aceitar caminhos fora do repo."""
    candidate = Path(value.replace("\\", "/"))
    windows = PureWindowsPath(value)
    if candidate.is_absolute() or windows.drive or windows.root or ".." in candidate.parts:
        raise ValueError("O caminho da tarefa deve ser relativo e permanecer no repositório.")
    normalized = Path(*[part for part in candidate.parts if part not in ("", ".")])
    if not normalized.parts:
        raise ValueError("A tarefa precisa indicar o caminho exato do arquivo.")
    return normalized.as_posix().casefold()


def _parse_task_line(line: str) -> PlannedTask | None:
    match = _TASK_LINE.match(line)
    if match is None:
        return None
    markers = _STORY_MARKER.findall(match.group("markers"))
    is_parallel = any(marker.casefold() == "p" for marker in markers)
    story = next((marker for marker in markers if marker.casefold() != "p"), "")
    body = match.group("body").strip()

    # O schema aceita `— caminho`, `- caminho` e caminho entre crases.
    path_match = re.search(r"(?:—|\s-\s)\s*(`[^`]+`|\S+)\s*$", body)
    if path_match is None:
        return None
    raw_path = path_match.group(1).strip("`")
    description = body[:path_match.start()].strip()
    if not description:
        return None
    _normalized_task_path(raw_path)
    return PlannedTask(
        task_id=match.group("task_id"),
        parallel=is_parallel,
        story=story,
        description=description,
        file_path=raw_path.replace("\\", "/"),
    )


def partition_parallel_tasks(tasks_markdown: str | Sequence[str]) -> list[list[PlannedTask]]:
    """Particiona tarefas em ondas com arquivos disjuntos.

    Linhas sequenciais (`[P]` ausente) encerram qualquer onda paralela em curso
    e ficam sozinhas. Uma linha `[P]` que sobreponha arquivos com a onda atual
    inicia a onda paralela seguinte, preservando a ordem original.
    Linhas fora do formato de tarefa são ignoradas.
    """
    lines = tasks_markdown.splitlines() if isinstance(tasks_markdown, str) else tasks_markdown
    batches: list[list[PlannedTask]] = []
    parallel_batch: list[PlannedTask] = []
    parallel_paths: set[str] = set()

    def flush_parallel() -> None:
        nonlocal parallel_batch, parallel_paths
        if parallel_batch:
            batches.append(parallel_batch)
            parallel_batch = []
            parallel_paths = set()

    for line in lines:
        task = _parse_task_line(line)
        if task is None:
            continue
        if not task.parallel:
            flush_parallel()
            batches.append([task])
            continue
        normalized_path = _normalized_task_path(task.file_path)
        if normalized_path in parallel_paths:
            flush_parallel()
        parallel_batch.append(task)
        parallel_paths.add(normalized_path)
    flush_parallel()
    return batches


@dataclass(slots=True)
class _RepairState:
    attempts: int = 0
    previous_error: str | None = None
    previous_diff: str | None = None
    consecutive_empty_diffs: int = 0
    stalled: bool = False
    stop_reason: str | None = None


class RepairBudgetTracker:
    """Orçamento determinístico de tentativas de reparo por nó."""

    def __init__(self, node_repair_budget: int = 2):
        if type(node_repair_budget) is not int or node_repair_budget < 1:
            raise ValueError("node_repair_budget deve ser um inteiro positivo.")
        self.node_repair_budget = node_repair_budget
        self._states: dict[str, _RepairState] = {}

    def record_attempt(self, node_name: str, error_signature: str, diff: str) -> bool:
        """Registra uma falha e informa se o nó pode tentar reparar novamente.

        Retorna ``False`` imediatamente ao detectar a repetição da assinatura
        de erro ou duas tentativas consecutivas sem diff; também respeita o
        orçamento total do nó.
        """
        if not node_name or not isinstance(node_name, str):
            raise ValueError("node_name deve ser um identificador não vazio.")
        if not isinstance(error_signature, str) or not isinstance(diff, str):
            raise TypeError("error_signature e diff precisam ser texto.")
        state = self._states.setdefault(node_name, _RepairState())
        signature = " ".join(error_signature.casefold().split())
        state.attempts += 1
        state.consecutive_empty_diffs = state.consecutive_empty_diffs + 1 if not diff.strip() else 0

        normalized_diff = diff.strip()
        if (state.previous_error is not None and signature == state.previous_error
                and normalized_diff == state.previous_diff):
            state.stalled = True
            state.stop_reason = "repeated_error_signature"
        elif state.consecutive_empty_diffs >= 2:
            state.stalled = True
            state.stop_reason = "consecutive_empty_diffs"
        state.previous_error = signature
        state.previous_diff = normalized_diff

        if state.stalled:
            return False
        if state.attempts >= self.node_repair_budget:
            state.stop_reason = "repair_budget_exhausted"
            return False
        return True

    def should_retry(self, node_name: str, error_signature: str, diff: str) -> bool:
        """Alias explícito para uso em loops de reparo."""
        return self.record_attempt(node_name, error_signature, diff)

    def attempts_for(self, node_name: str) -> int:
        return self._states.get(node_name, _RepairState()).attempts

    def is_stalled(self, node_name: str) -> bool:
        return self._states.get(node_name, _RepairState()).stalled

    def stop_reason(self, node_name: str) -> str | None:
        return self._states.get(node_name, _RepairState()).stop_reason


def _directory_state(directory: Path) -> dict[str, str]:
    state = {}
    for path in sorted(directory.rglob("*")):
        if path.is_file() and not path.is_symlink() and not path.is_junction():
            state[path.relative_to(directory).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return state


def _state_diff(before: dict[str, str], after: dict[str, str]) -> str:
    return "\n".join(
        f"{name}:{after.get(name, '<removed>')}"
        for name in sorted(before.keys() | after.keys())
        if before.get(name) != after.get(name)
    )


Worker = Callable[[SwarmTask, Path], Awaitable[Any]]
Verifier = Callable[[SwarmTask, Any, Path], Awaitable[bool]]
_EXPECTED_FAILURES = (
    OSError, RuntimeError, ValueError, TypeError, AssertionError,
    sqlite3.Error, subprocess.SubprocessError, APIError,
)


@dataclass
class _RunState:
    directory: Path
    semaphore: asyncio.Semaphore
    lock: asyncio.Lock
    breaker: asyncio.Event
    ticket_db: Path
    ticket_ids: dict[str, str]
    ticket_agents: dict[str, str]
    repair_tracker: RepairBudgetTracker
    failures: int = 0


def build_swarm(
    tasks: Sequence[SwarmTask], sandbox: Path, worker: Worker, verifier: Verifier, *,
    max_workers: int = 3, max_failures: int = 3, max_attempts: int = 2,
    node_repair_budget: int = 2,
) -> App:
    """Monta o workflow sem acessar modelos ou iniciar trabalhos."""
    if any(type(limit) is not int or limit < 1 for limit in
           (max_workers, max_failures, max_attempts, node_repair_budget)):
        raise ValueError("Os limites precisam ser inteiros positivos.")
    items = [SwarmTask.model_validate(task) for task in tasks]
    if not items or len({item.task_id.casefold() for item in items}) != len(items):
        raise ValueError("A lista deve conter subtarefas com IDs únicos.")
    # Inputs must survive ADK event persistence and replay.
    json.dumps([item.model_dump(mode="json") for item in items])
    requested_root = Path(sandbox)
    if requested_root.is_symlink() or requested_root.is_junction():
        raise ValueError("A raiz do sandbox não pode ser um link.")
    root = requested_root.resolve()
    if root.name.casefold() != "sandbox":
        raise ValueError("As subtarefas devem permanecer em sandbox.")
    root.mkdir(parents=True, exist_ok=True)
    swarm_dir = root / "swarm"
    if swarm_dir.is_symlink() or swarm_dir.is_junction():
        raise ValueError("O diretório do swarm não pode ser um link.")
    swarm_dir.mkdir(exist_ok=True)
    execution_dir = swarm_dir / uuid.uuid4().hex
    execution_dir.mkdir()
    states: dict[str, _RunState] = {}
    by_id = {item.task_id: item for item in items}

    @node(name="swarm_worker", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def execute_task(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
        state = states[ctx.invocation_id]
        task = by_id[node_input["task_id"]]
        directory = state.directory / task.task_id
        directory.mkdir(parents=True)
        for _ in range(min(max_attempts, node_repair_budget)):
            if state.breaker.is_set():
                break
            before = _directory_state(directory)
            try:
                result = await worker(task, directory)
                json.dumps(result, ensure_ascii=False)
                return {"task_id": task.task_id, "ok": True, "result": result}
            except _EXPECTED_FAILURES as error:
                diff = _state_diff(before, _directory_state(directory))
                retry = state.repair_tracker.record_attempt(
                    task.task_id, f"{type(error).__name__}: {error}", diff
                )
                async with state.lock:
                    if not state.breaker.is_set():
                        state.failures += 1
                    if state.failures >= max_failures:
                        state.breaker.set()
                if not retry:
                    break
        return {"task_id": task.task_id, "ok": False}

    @node(name="swarm_verify", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def verify_results(ctx: Context, node_input: list[dict[str, Any]]) -> dict[str, Any]:
        state = states[ctx.invocation_id]
        approved = {}
        for outcome in node_input:
            task = by_id[outcome["task_id"]]
            ticket_id = state.ticket_ids[task.task_id]
            agent_name = state.ticket_agents[task.task_id]
            if not outcome["ok"]:
                await asyncio.to_thread(release_ticket, state.ticket_db, ticket_id, agent_name)
                continue
            try:
                accepted = await verifier(
                    task, outcome["result"], state.directory / task.task_id
                )
            except _EXPECTED_FAILURES:
                accepted = False
            if accepted is True:
                approved[task.task_id] = outcome["result"]
                await asyncio.to_thread(complete_ticket, state.ticket_db, ticket_id, agent_name)
            else:
                await asyncio.to_thread(release_ticket, state.ticket_db, ticket_id, agent_name)
                async with state.lock:
                    if not state.breaker.is_set():
                        state.failures += 1
                    if state.failures >= max_failures:
                        state.breaker.set()
                if state.breaker.is_set():
                    break
        result = SwarmResult(
            results=approved,
            success=len(approved) == len(items) and not state.breaker.is_set(),
            failures=state.failures,
            circuit_open=state.breaker.is_set(),
        )
        return result.model_dump(mode="json")

    @node(name="swarm_orchestrator", rerun_on_resume=True, retry_config=RetryConfig(max_attempts=1))
    async def orchestrate(ctx: Context):
        if ctx.invocation_id in states:
            raise RuntimeError("A invocação já está em execução.")
        state = _RunState(
            directory=execution_dir / uuid.uuid4().hex,
            semaphore=asyncio.Semaphore(max_workers),
            lock=asyncio.Lock(),
            breaker=asyncio.Event(),
            ticket_db=swarm_dir / "tickets.db",
            ticket_ids={},
            ticket_agents={},
            repair_tracker=RepairBudgetTracker(node_repair_budget),
        )
        state.directory.mkdir()
        states[ctx.invocation_id] = state
        for task in items:
            ticket_id = f"{ctx.invocation_id}-{task.task_id}"
            agent_name = f"swarm-{ctx.invocation_id}-{task.task_id}"
            await asyncio.to_thread(
                enqueue_ticket,
                state.ticket_db,
                task.model_dump(mode="json"),
                ticket_id=ticket_id,
                dedupe_key=ticket_id,
            )
            state.ticket_ids[task.task_id] = ticket_id
            state.ticket_agents[task.task_id] = agent_name
        pending: list[asyncio.Task] = []
        outcomes: dict[str, dict[str, Any]] = {}

        async def dispatch(task: SwarmTask) -> None:
            async with state.semaphore:
                if state.breaker.is_set():
                    return
                ticket_id = state.ticket_ids[task.task_id]
                agent_name = state.ticket_agents[task.task_id]
                ticket = await asyncio.to_thread(
                    checkout_ticket, state.ticket_db, ticket_id, agent_name
                )
                if ticket is None:
                    return
                try:
                    outcome = await ctx.run_node(execute_task, node_input={"task_id": task.task_id})
                except asyncio.CancelledError:
                    await asyncio.to_thread(
                        release_ticket, state.ticket_db, ticket_id, agent_name
                    )
                    raise
                outcomes[task.task_id] = outcome
                if state.breaker.is_set():
                    current = asyncio.current_task()
                    for running in pending:
                        if running is not current and not running.done():
                            running.cancel()

        try:
            async with asyncio.TaskGroup() as group:
                for item in items:
                    pending.append(group.create_task(dispatch(item)))

            ordered = [outcomes[item.task_id] for item in items if item.task_id in outcomes]
            result = await ctx.run_node(verify_results, node_input=ordered)
            yield Event(output=result)
        finally:
            for task in items:
                await asyncio.to_thread(
                    release_ticket,
                    state.ticket_db,
                    state.ticket_ids[task.task_id],
                    state.ticket_agents[task.task_id],
                )
            states.pop(ctx.invocation_id, None)

    return App(
        name="factory_swarm",
        root_agent=Workflow(name="swarm_workflow", edges=[("START", orchestrate)]),
        plugins=[LocalGuardrailPlugin(root)],
    )


async def run_swarm(
    tasks: Sequence[SwarmTask], sandbox: Path, worker: Worker, verifier: Verifier, *,
    max_workers: int = 3, max_failures: int = 3, max_attempts: int = 2,
    node_repair_budget: int = 2,
    publish: Callable[[SwarmResult], Awaitable[None]] | None = None,
) -> SwarmResult:
    app = build_swarm(
        tasks, sandbox, worker, verifier, max_workers=max_workers,
        max_failures=max_failures, max_attempts=max_attempts,
        node_repair_budget=node_repair_budget,
    )
    sessions = InMemorySessionService()
    session = await sessions.create_session(app_name=app.name, user_id="factory")
    result = None
    async with Runner(app=app, session_service=sessions) as runner:
        async for event in runner.run_async(
            user_id="factory", session_id=session.id,
            new_message=types.Content(role="user", parts=[types.Part(text="Executar subtarefas")]),
        ):
            if isinstance(event.output, dict) and "circuit_open" in event.output:
                result = SwarmResult.model_validate(event.output)
    if result is None:
        raise RuntimeError("O workflow terminou sem o resultado do verificador.")
    if result.success and publish is not None:
        await publish(result)
    return result
