"""Executa e retoma o fluxo de aprovação pelo terminal."""

import argparse
import asyncio
import json
from dataclasses import asdict, replace
from pathlib import Path

import aiosqlite
from google.adk.runners import Runner
from google.adk.sessions import Session
from google.genai import types
from sqlalchemy.exc import SQLAlchemyError

from .db import TaskRun, get_task_run, initialize_db, save_task_run
from .workflow import (
    APP_NAME,
    APPROVAL_MESSAGE,
    COMPLETED_OUTPUT,
    build_app,
    open_session_service,
)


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
            and event.output == COMPLETED_OUTPUT
        ):
            return replace(task_run, status="completed")
    return task_run


def _approval_message(session: Session, task_run: TaskRun) -> types.Content | None:
    # Se o ADK já persistiu a aprovação, retome só com o ID da execução.
    for event in session.events:
        if event.invocation_id != task_run.invocation_id:
            continue
        for response in event.get_function_responses():
            if (
                response.id == task_run.call_id
                and response.name == task_run.call_name
                and response.response == {"approved": True}
            ):
                return None

    return types.Content(
        role="user",
        parts=[
            types.Part(
                function_response=types.FunctionResponse(
                    id=task_run.call_id,
                    name=task_run.call_name,
                    response={"approved": True},
                )
            )
        ],
    )


async def _run_command(args: argparse.Namespace) -> TaskRun:
    db_path = args.db.resolve()
    await initialize_db(db_path)
    async with open_session_service(db_path) as sessions:
        session = await sessions.get_session(
            app_name=APP_NAME, user_id=args.user_id, session_id=args.session_id
        )
        if session is None:
            if args.command == "resume":
                raise ValueError("Inicie a sessão com start antes de aprovar a tarefa.")
            session = await sessions.create_session(
                app_name=APP_NAME, user_id=args.user_id, session_id=args.session_id
            )

        task_run = await get_task_run(db_path, args.user_id, args.session_id)
        progress = _read_workflow_progress(session)
        if progress is not None and progress != task_run:
            task_run = await save_task_run(db_path, progress)

        if task_run is not None and (
            args.command == "start" or task_run.status == "completed"
        ):
            return task_run

        if args.command == "resume":
            if task_run is None:
                raise ValueError("Execute start até a sessão aguardar aprovação.")
            invocation_id = task_run.invocation_id
            message = _approval_message(session, task_run)
            expected_status = "completed"
        else:
            invocation_id = session.events[0].invocation_id if session.events else None
            message = None
            if invocation_id is None:
                message = types.Content(
                    role="user", parts=[types.Part.from_text(text="Iniciar tarefa")]
                )
            expected_status = "paused"

        async with Runner(app=build_app(db_path), session_service=sessions) as runner:
            async for _ in runner.run_async(
                user_id=args.user_id,
                session_id=args.session_id,
                invocation_id=invocation_id,
                new_message=message,
            ):
                pass

        session = await sessions.get_session(
            app_name=APP_NAME, user_id=args.user_id, session_id=args.session_id
        )
        progress = _read_workflow_progress(session) if session is not None else None
        if progress is None or progress.status != expected_status:
            raise RuntimeError(f"O workflow deveria terminar com o estado {expected_status}.")
        return await save_task_run(db_path, progress)


def main() -> None:
    parser = argparse.ArgumentParser(description="Executa o núcleo offline da fábrica.")
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start", help="Inicia e aguarda aprovação humana.")
    resume = commands.add_parser("resume", help="Retoma uma sessão após aprovação.")
    for command in (start, resume):
        command.add_argument("--db", type=Path, required=True, help="Arquivo SQLite.")
        command.add_argument("--user-id", required=True)
        command.add_argument("--session-id", required=True)
    resume.add_argument("--approve", action="store_true", required=True)

    args = parser.parse_args()
    try:
        task_run = asyncio.run(_run_command(args))
    except (OSError, ValueError, RuntimeError, aiosqlite.Error, SQLAlchemyError) as error:
        parser.exit(1, f"{error}\n")

    result = asdict(task_run)
    if task_run.status == "paused":
        result["message"] = APPROVAL_MESSAGE
    else:
        result["approved"] = True
    print(json.dumps(result))


if __name__ == "__main__":
    main()
