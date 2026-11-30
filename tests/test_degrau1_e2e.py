import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from factory.db import initialize_db
from factory.notifier import send_notification
from factory.workflow import APP_NAME, open_session_service


SOURCE_DIR = Path(__file__).resolve().parents[1] / "src"
USER_ID = "operador"
SESSION_ID = "lote-1"
RUN_IDENTIFIERS = ("user_id", "session_id", "invocation_id", "call_id", "call_name")

OFFLINE_GUARD = """\
import socket
import sys
from threading import local

socketpair = socket.socketpair
state = local()
network_events = {
    "socket.connect",
    "socket.getaddrinfo",
    "socket.gethostbyname",
    "socket.gethostbyname_ex",
    "socket.gethostbyaddr",
    "socket.sendto",
}


def local_socketpair(*args, **kwargs):
    # Asyncio uses a socket pair for internal wakeups, including on Windows.
    state.creating_pair = True
    try:
        return socketpair(*args, **kwargs)
    finally:
        state.creating_pair = False


def reject_network(event, args):
    if event in network_events and not getattr(state, "creating_pair", False):
        message = f"Network access attempted: {event}"
        print(message, file=sys.stderr)
        raise AssertionError(message)


socket.socketpair = local_socketpair
sys.addaudithook(reject_network)
print("Offline guard active", file=sys.stderr)
"""


def _run_factory(command: str, db_path: Path, *args: str) -> dict:
    env = {
        key: os.environ[key]
        for key in ("PATH", "SYSTEMROOT", "WINDIR", "LD_LIBRARY_PATH")
        if key in os.environ
    }
    env.update(
        CLOUDSDK_CONFIG=str(db_path.parent),
        PYTHONPATH=os.pathsep.join((str(db_path.parent), str(SOURCE_DIR))),
        PYTHONUTF8="1",
    )
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "factory.runner",
            command,
            "--db",
            str(db_path),
            "--user-id",
            USER_ID,
            "--session-id",
            SESSION_ID,
            *args,
        ],
        cwd=db_path.parent,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert process.returncode == 0, f"stdout:\n{process.stdout}\nstderr:\n{process.stderr}"
    assert "Offline guard active" in process.stderr, process.stderr
    assert "Network access attempted" not in process.stderr, process.stderr
    return json.loads(process.stdout)


async def _invocation_events(db_path: Path, invocation_id: str):
    async with open_session_service(db_path) as service:
        session = await service.get_session(
            app_name=APP_NAME, user_id=USER_ID, session_id=SESSION_ID
        )
    assert session is not None
    return [event for event in session.events if event.invocation_id == invocation_id]


def _check_task_run(connection: sqlite3.Connection, run: dict) -> None:
    rows = connection.execute(
        "SELECT user_id, session_id, invocation_id, call_id, call_name, status FROM task_runs"
    ).fetchall()
    assert rows == [tuple(run[field] for field in (*RUN_IDENTIFIERS, "status"))]


def _read_notifications(db_path: Path) -> list[dict]:
    path = db_path.with_name("notifications.jsonl")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.mark.asyncio
async def test_resume_in_new_process(tmp_path):
    db_path = tmp_path / "execução de teste.db"
    (tmp_path / "sitecustomize.py").write_text(OFFLINE_GUARD, encoding="utf-8")

    paused = _run_factory("start", db_path)
    assert paused["status"] == "paused"
    assert (paused["user_id"], paused["session_id"]) == (USER_ID, SESSION_ID)
    assert paused["invocation_id"]
    assert paused["call_id"]
    call = (paused["call_id"], paused["call_name"])
    events = await _invocation_events(db_path, paused["invocation_id"])
    assert [
        (request.id, request.name)
        for event in events
        for request in event.get_function_calls()
    ] == [call]

    notices = _read_notifications(db_path)
    assert len(notices) == 1
    notice = notices[0]
    dedupe_key = notice["dedupe_key"]
    assert dedupe_key
    with closing(sqlite3.connect(db_path)) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        _check_task_run(connection, paused)
        assert connection.execute(
            "SELECT dedupe_key FROM sent_notifications"
        ).fetchall() == [(dedupe_key,)]
        # BEFORE INSERT sees the replay even when SQLite ignores the duplicate.
        connection.executescript("""
            CREATE TABLE notification_attempts (dedupe_key TEXT NOT NULL);
            CREATE TRIGGER track_notification_attempt
            BEFORE INSERT ON sent_notifications
            BEGIN
                INSERT INTO notification_attempts (dedupe_key) VALUES (NEW.dedupe_key);
            END;
        """)

    completed = _run_factory("resume", db_path, "--approve")
    assert completed["status"] == "completed"
    assert completed["approved"] is True
    for field in RUN_IDENTIFIERS:
        assert completed[field] == paused[field]

    events = await _invocation_events(db_path, completed["invocation_id"])
    assert sum(len(event.get_function_calls()) for event in events) == 1
    assert [
        (response.id, response.name, response.response)
        for event in events
        for response in event.get_function_responses()
    ] == [(*call, {"approved": True})]

    with closing(sqlite3.connect(db_path)) as connection:
        _check_task_run(connection, completed)
        assert connection.execute(
            "SELECT dedupe_key FROM notification_attempts"
        ).fetchall() == [(dedupe_key,)]
        assert connection.execute(
            "SELECT dedupe_key FROM sent_notifications"
        ).fetchall() == [(dedupe_key,)]
    assert _read_notifications(db_path) == [notice]


@pytest.mark.asyncio
async def test_concurrent_notifications_keep_one_record(tmp_path):
    db_path = tmp_path / "factory.db"
    await initialize_db(db_path)
    key = "aprovação"
    messages = ("Primeira tentativa", "Segunda tentativa")
    results = await asyncio.gather(
        *(send_notification(db_path, dedupe_key=key, message=message) for message in messages)
    )

    assert sorted(results) == [False, True]
    notices = _read_notifications(db_path)
    assert len(notices) == 1
    notice = notices[0]
    assert notice["dedupe_key"] == key
    assert notice["message"] == messages[results.index(True)]


@pytest.mark.asyncio
async def test_notification_can_retry_after_file_open_failure(tmp_path):
    db_path = tmp_path / "factory.db"
    await initialize_db(db_path)
    notification_path = db_path.with_name("notifications.jsonl")
    notification_path.mkdir()

    with pytest.raises(OSError):
        await send_notification(db_path, dedupe_key="gate", message="Aprovação pendente")

    notification_path.rmdir()
    assert await send_notification(db_path, dedupe_key="gate", message="Aprovação pendente")
    assert [notice["dedupe_key"] for notice in _read_notifications(db_path)] == ["gate"]


@pytest.mark.asyncio
@pytest.mark.parametrize("complete_line", [True, False], ids=["durable_line", "partial_line"])
async def test_notification_recovers_uncommitted_file_write(tmp_path, complete_line):
    db_path = tmp_path / "factory.db"
    await initialize_db(db_path)
    previous = {"dedupe_key": "previous", "message": "Aprovação anterior"}
    assert await send_notification(db_path, **previous)

    notice = {"dedupe_key": "gate", "message": "Aprovação pendente"}
    line = (json.dumps(notice, ensure_ascii=False) + "\n").encode("utf-8")
    with db_path.with_name("notifications.jsonl").open("ab") as notifications:
        notifications.write(line if complete_line else line[:-3])

    written = await send_notification(db_path, **notice)

    assert written is (not complete_line)
    assert _read_notifications(db_path) == [previous, notice]
    with closing(sqlite3.connect(db_path)) as connection:
        assert connection.execute(
            "SELECT dedupe_key FROM sent_notifications ORDER BY dedupe_key"
        ).fetchall() == [("gate",), ("previous",)]
