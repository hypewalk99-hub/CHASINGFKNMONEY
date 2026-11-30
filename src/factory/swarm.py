"""Execução paralela supervisionada com nós dinâmicos do ADK."""

import asyncio
import json
import sqlite3
import subprocess
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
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
    failures: int = 0


def build_swarm(
    tasks: Sequence[SwarmTask], sandbox: Path, worker: Worker, verifier: Verifier, *,
    max_workers: int = 3, max_failures: int = 3, max_attempts: int = 1,
) -> App:
    """Monta o workflow sem acessar modelos ou iniciar trabalhos."""
    if any(type(limit) is not int or limit < 1 for limit in (max_workers, max_failures, max_attempts)):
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
        for _ in range(max_attempts):
            if state.breaker.is_set():
                break
            try:
                result = await worker(task, directory)
                json.dumps(result, ensure_ascii=False)
                return {"task_id": task.task_id, "ok": True, "result": result}
            except _EXPECTED_FAILURES:
                async with state.lock:
                    if not state.breaker.is_set():
                        state.failures += 1
                    if state.failures >= max_failures:
                        state.breaker.set()
        return {"task_id": task.task_id, "ok": False}

    @node(name="swarm_verify", rerun_on_resume=False, retry_config=RetryConfig(max_attempts=1))
    async def verify_results(ctx: Context, node_input: list[dict[str, Any]]) -> dict[str, Any]:
        state = states[ctx.invocation_id]
        approved = {}
        for outcome in node_input:
            if not outcome["ok"]:
                continue
            task = by_id[outcome["task_id"]]
            try:
                accepted = await verifier(
                    task, outcome["result"], state.directory / task.task_id
                )
            except _EXPECTED_FAILURES:
                accepted = False
            if accepted is True:
                approved[task.task_id] = outcome["result"]
            else:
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
        )
        state.directory.mkdir()
        states[ctx.invocation_id] = state
        pending: list[asyncio.Task] = []
        outcomes: dict[str, dict[str, Any]] = {}

        async def dispatch(task: SwarmTask) -> None:
            async with state.semaphore:
                if state.breaker.is_set():
                    return
                outcome = await ctx.run_node(execute_task, node_input={"task_id": task.task_id})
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
            states.pop(ctx.invocation_id, None)

    return App(
        name="factory_swarm",
        root_agent=Workflow(name="swarm_workflow", edges=[("START", orchestrate)]),
        plugins=[LocalGuardrailPlugin(root)],
    )


async def run_swarm(
    tasks: Sequence[SwarmTask], sandbox: Path, worker: Worker, verifier: Verifier, *,
    max_workers: int = 3, max_failures: int = 3, max_attempts: int = 1,
    publish: Callable[[SwarmResult], Awaitable[None]] | None = None,
) -> SwarmResult:
    app = build_swarm(
        tasks, sandbox, worker, verifier, max_workers=max_workers,
        max_failures=max_failures, max_attempts=max_attempts,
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
