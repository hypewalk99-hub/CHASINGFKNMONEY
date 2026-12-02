"""Executa e retoma o fluxo de aprovação pelo terminal."""

import argparse
import asyncio
import hashlib
import json
import os
import sys
from contextlib import redirect_stdout
from dataclasses import asdict, replace
from pathlib import Path
from typing import Literal

import aiosqlite
from filelock import FileLock, Timeout
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.runners import Runner
from google.adk.sessions import Session
from google.genai import types
from openai import APIError
from sqlalchemy.exc import SQLAlchemyError

from .db import TaskRun, get_task_run, initialize_db, retry_wal_open_read, save_task_run
from .memory import SQLiteMemoryService
from .telemetry import configure_phoenix
from .telemetry_budget import model_usage_scope
from .workflow import (
    APP_NAME,
    APPROVAL_MESSAGE,
    COMPLETED_OUTPUT,
    REJECTED_OUTPUT,
    WITH_AGENTS_STATE_KEY,
    WITH_ESTUDIOSO_STATE_KEY,
    WORKFLOW_NAME,
    build_app,
    open_session_service,
)

RUN_ERRORS = (OSError, ValueError, RuntimeError, aiosqlite.Error, SQLAlchemyError, APIError)
DEFAULT_TASK = "Iniciar tarefa"


class TaskNotFoundError(ValueError):
    """A sessão solicitada não contém uma pausa registrada."""


class TaskAlreadyDecidedError(ValueError):
    """A pausa já recebeu uma decisão humana."""


class TaskBusyError(RuntimeError):
    """Outro processo está executando esta sessão."""


def _read_workflow_progress(session: Session) -> TaskRun | None:
    task_run = None
    for event in session.events:
        if task_run is None and event.long_running_tool_ids:
            for call in event.get_function_calls():
                if call.name and call.id in event.long_running_tool_ids:
                    task_run = TaskRun(
                        user_id=session.user_id,
                        session_id=session.id,
                        invocation_id=event.invocation_id,
                        call_id=call.id,
                        call_name=call.name,
                        status="paused",
                    )
                    break
        if (
            task_run is not None
            and event.invocation_id == task_run.invocation_id
            and event.author == WORKFLOW_NAME
            and event.output in (COMPLETED_OUTPUT, REJECTED_OUTPUT)
        ):
            return replace(task_run, status="completed")
    return task_run


def _has_approval(session: Session, task_run: TaskRun) -> bool:
    return _read_decision(session, task_run) is True


def _read_decision(session: Session, task_run: TaskRun) -> bool | None:
    for event in session.events:
        if event.invocation_id != task_run.invocation_id or event.author != "user":
            continue
        for response in event.get_function_responses():
            if response.id == task_run.call_id and response.name == task_run.call_name:
                value = (response.response or {}).get("approved")
                if type(value) is not bool:
                    raise ValueError("A decisão humana persistida é inválida.")
                return value
    return None


def _approval_message(task_run: TaskRun, approved: bool = True) -> types.Content:
    return types.Content(
        role="user",
        parts=[
            types.Part(
                function_response=types.FunctionResponse(
                    id=task_run.call_id,
                    name=task_run.call_name,
                    response={"approved": approved},
                )
            )
        ],
    )


def _task_lock(db_path: Path, user_id: str, session_id: str) -> FileLock:
    lock_dir = db_path.parent / ".factory-locks"
    lock_dir.mkdir(exist_ok=True)
    scope = json.dumps([os.path.normcase(str(db_path.resolve())), user_id, session_id])
    name = hashlib.sha256(scope.encode("utf-8")).hexdigest()
    return FileLock(lock_dir / name, timeout=0)


async def run_task(
    db_path: Path,
    user_id: str,
    session_id: str,
    command: Literal["start", "resume", "recover", "decide"],
    *,
    with_agents: bool = False,
    with_estudioso: bool = False,
    task: str = DEFAULT_TASK,
    approved: bool | None = None,
) -> TaskRun | None:
    """Executa um comando sem disputar a sessão com outro processo."""
    if command == "decide" and type(approved) is not bool:
        raise ValueError("A decisão deve ser um booleano explícito.")
    try:
        with _task_lock(db_path, user_id, session_id):
            return await _run_task(
                db_path, user_id, session_id, command, with_agents=with_agents,
                with_estudioso=with_estudioso, task=task, approved=approved,
            )
    except Timeout as error:
        if command != "recover":
            raise TaskBusyError("A sessão já está em execução em outro processo.") from error
        return None


async def _run_task(
    db_path: Path,
    user_id: str,
    session_id: str,
    command: Literal["start", "resume", "recover", "decide"],
    *,
    with_agents: bool,
    with_estudioso: bool,
    task: str,
    approved: bool | None,
) -> TaskRun | None:
    async with open_session_service(db_path) as sessions:
        session_key = {"app_name": APP_NAME, "user_id": user_id, "session_id": session_id}
        session = await retry_wal_open_read(lambda: sessions.get_session(**session_key))
        if session is None:
            if command == "recover":
                return None
            if command == "decide":
                raise TaskNotFoundError("A sessão solicitada não foi encontrada.")
            if command == "resume":
                raise ValueError("Inicie a sessão com start antes de aprovar a tarefa.")
            session = await sessions.create_session(
                **session_key, state={
                    WITH_AGENTS_STATE_KEY: with_agents,
                    WITH_ESTUDIOSO_STATE_KEY: with_estudioso,
                }
            )

        task_run = await get_task_run(db_path, user_id, session_id)
        progress = _read_workflow_progress(session)
        if progress is not None and progress != task_run:
            task_run = await save_task_run(db_path, progress)

        if command == "decide":
            if task_run is None or task_run.call_name != "adk_request_input":
                raise TaskNotFoundError("A sessão não possui solicitação de aprovação.")
            if task_run.status != "paused" or _read_decision(session, task_run) is not None:
                raise TaskAlreadyDecidedError("Esta solicitação já recebeu uma decisão.")

        if task_run is not None and (
            command == "start" or task_run.status == "completed"
        ):
            if task_run.status == "completed":
                await SQLiteMemoryService(db_path).add_session_to_memory(session)
            return task_run

        if command == "start":
            invocation_id = session.events[0].invocation_id if session.events else None
            message = None
            if invocation_id is None:
                message = types.Content(
                    role="user", parts=[types.Part.from_text(text=task)]
                )
            expected_status = "paused"
        else:
            if task_run is None:
                if command == "recover":
                    return None
                raise ValueError("Execute start até a sessão aguardar aprovação.")
            decision = _read_decision(session, task_run)
            if command == "recover" and decision is None:
                return None
            invocation_id = task_run.invocation_id
            message = None if decision is not None else _approval_message(
                task_run, approved if command == "decide" else True
            )
            expected_status = "completed"

        memory = SQLiteMemoryService(db_path)
        async with Runner(
            app=build_app(db_path), session_service=sessions, memory_service=memory
        ) as runner:
            with model_usage_scope(db_path, session_id):
                async for _ in runner.run_async(
                    user_id=user_id,
                    session_id=session_id,
                    invocation_id=invocation_id,
                    new_message=message,
                    run_config=RunConfig(streaming_mode=StreamingMode.NONE),
                ):
                    pass

        session = await sessions.get_session(**session_key)
        progress = _read_workflow_progress(session) if session is not None else None
        if progress is None or progress.status != expected_status:
            raise RuntimeError(f"O workflow deveria terminar com o estado {expected_status}.")
        if expected_status == "completed":
            await memory.add_session_to_memory(session)
        return await save_task_run(db_path, progress)


async def _run_command(args: argparse.Namespace) -> TaskRun | None:
    db_path = args.db.resolve()
    await initialize_db(db_path)
    return await run_task(
        db_path, args.user_id, args.session_id, args.command,
        with_agents=args.with_agents, with_estudioso=args.with_estudioso, task=args.task,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Executa o workflow da fábrica.")
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start", help="Inicia e aguarda aprovação humana.")
    resume = commands.add_parser("resume", help="Retoma uma sessão após aprovação.")
    for command in (start, resume):
        command.add_argument("--db", type=Path, required=True, help="Arquivo SQLite.")
        command.add_argument("--user-id", required=True)
        command.add_argument("--session-id", required=True)
    start.add_argument("--with-agents", action="store_true", help="Usa os agentes após aprovação.")
    start.add_argument("--with-estudioso", action="store_true", help="Inclui o agente Estudioso.")
    start.add_argument("--task", default=DEFAULT_TASK, help="Descrição da tarefa.")
    resume.set_defaults(with_agents=False, with_estudioso=False, task=DEFAULT_TASK)
    resume.add_argument("--approve", action="store_true", required=True)

    args = parser.parse_args()
    if args.with_estudioso and not args.with_agents:
        parser.error("--with-estudioso exige --with-agents.")
    try:
        with redirect_stdout(sys.stderr):
            configure_phoenix()
            task_run = asyncio.run(_run_command(args))
    except RUN_ERRORS as error:
        parser.exit(1, f"{error}\n")

    if task_run is None:
        parser.exit(1, "O workflow não encontrou uma tarefa para executar.\n")
    result = asdict(task_run)
    if task_run.status == "paused":
        result["message"] = APPROVAL_MESSAGE
    else:
        async def read_decision() -> bool | None:
            async with open_session_service(args.db.resolve()) as sessions:
                session = await sessions.get_session(
                    app_name=APP_NAME, user_id=args.user_id, session_id=args.session_id
                )
                return _read_decision(session, task_run) if session is not None else None

        result["approved"] = asyncio.run(read_decision())
    print(json.dumps(result))


if __name__ == "__main__":
    main()
