import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from xml.etree import ElementTree

import pytest
from google.adk.models import lite_llm
from sqlalchemy import event

from factory.llm import create_model
from factory.workflow import open_session_service


ROOT = Path(__file__).resolve().parents[1]
TRIAGE = "holding-triage-free"
RESEARCH = "holding-fast-free"
CODE = "holding-code-free"
MOCK_KEY = "only-for-local-test"
USER_ID = "operador"

LOOPBACK_GUARD = """\
import logging
import os
import socket
import sys
from threading import local

address = ("127.0.0.1", int(os.environ["FACTORY_TEST_PROXY_PORT"]))
state = local()
socketpair = socket.socketpair


def local_socketpair(*args, **kwargs):
    # Windows asyncio can use an ephemeral TCP listener for its wakeups.
    state.creating_pair = True
    try:
        return socketpair(*args, **kwargs)
    finally:
        state.creating_pair = False


def reject_network(event, args):
    if getattr(state, "creating_pair", False):
        return
    if event == "socket.connect" and args[1] == address:
        print("Mock proxy connection", file=sys.stderr)
        return
    if event == "socket.getaddrinfo":
        host, port, *_ = args
        if host in ("127.0.0.1", b"127.0.0.1") and str(port) == str(address[1]):
            return
    if event in {
        "socket.connect", "socket.getaddrinfo", "socket.gethostbyname",
        "socket.gethostbyname_ex", "socket.gethostbyaddr", "socket.sendto",
    }:
        print(f"Unexpected network access: {event}", file=sys.stderr)
        raise AssertionError(f"Unexpected network access: {event}")


socket.socketpair = local_socketpair
sys.addaudithook(reject_network)
# Enable the SDK's INFO logs to verify they stay out of the CLI's JSON.
logging.getLogger("LiteLLM").setLevel(logging.INFO)
print("Loopback guard active", file=sys.stderr)
"""


@dataclass(frozen=True)
class ModelRequest:
    path: str
    authorization: str | None
    body: dict


@dataclass(frozen=True)
class MockProxy:
    port: int
    requests: list[ModelRequest]
    coder_waiting: threading.Event
    release_coder: threading.Event


@pytest.fixture
def local_proxy():
    requests = []
    coder_waiting = threading.Event()
    release_coder = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(ModelRequest(self.path, self.headers.get("Authorization"), body))
            model = body["model"]

            if model == CODE and not coder_waiting.is_set():
                # Keep the coder request in flight until its Python process is killed.
                coder_waiting.set()
                release_coder.wait(timeout=60)
                return

            message = {"role": "assistant", "content": f"Resultado de {model}"}
            finish_reason = "stop"
            if model == RESEARCH and not any(
                message["role"] == "tool" for message in body["messages"]
            ):
                message["content"] = None
                message["tool_calls"] = [
                    {
                        "id": "call_read_skill",
                        "type": "function",
                        "function": {
                            "name": "load_skill",
                            "arguments": json.dumps({"skill_name": "holding-research"}),
                        },
                    }
                ]
                finish_reason = "tool_calls"

            response = {
                "id": f"chatcmpl-local-{len(requests)}",
                "object": "chat.completion",
                "created": 1,
                "model": model,
                "choices": [
                    {"index": 0, "message": message, "finish_reason": finish_reason}
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            }
            payload = json.dumps(response).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield MockProxy(server.server_port, requests, coder_waiting, release_coder)
        finally:
            release_coder.set()
            server.shutdown()
            thread.join()


def _child_options(tmp_path, port):
    (tmp_path / "sitecustomize.py").write_text(LOOPBACK_GUARD, encoding="utf-8")
    env = {
        name: os.environ[name]
        for name in ("PATH", "SYSTEMROOT", "WINDIR", "LD_LIBRARY_PATH")
        if name in os.environ
    }
    env.update(
        CLOUDSDK_CONFIG=str(tmp_path),
        FACTORY_TEST_PROXY_PORT=str(port),
        LITELLM_API_KEY=MOCK_KEY,
        LITELLM_BASE_URL=f"http://127.0.0.1:{port}/v1",
        PYTHONPATH=os.pathsep.join((str(tmp_path), str(ROOT / "src"))),
        PYTHONUTF8="1",
    )
    return {"cwd": tmp_path, "encoding": "utf-8", "env": env}


def _check_network(stderr):
    assert "Loopback guard active" in stderr, stderr
    assert "Unexpected network access" not in stderr, stderr


def _run_cli(command, options):
    process = subprocess.run(
        command, capture_output=True, timeout=60, check=False, **options
    )
    assert process.returncode == 0, (process.stdout, process.stderr)
    _check_network(process.stderr)
    return process


def _runner_command(db_path, command, session_id, *args):
    return [
        sys.executable,
        "-m",
        "factory.runner",
        command,
        "--db",
        str(db_path),
        "--user-id",
        USER_ID,
        "--session-id",
        session_id,
        *args,
    ]


def _kill_process_tree(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        # No Windows, .venv\Scripts\python.exe lança um python.exe filho;
        # encerrar a árvore evita processo órfão segurando locks do SQLite WAL.
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(process.pid)],
            capture_output=True,
            check=False,
        )
    else:
        process.kill()


def _runs(db_path):
    for attempt in range(5):
        with closing(sqlite3.connect(db_path)) as connection:
            try:
                return connection.execute(
                    "SELECT session_id, invocation_id, status FROM task_runs ORDER BY session_id"
                ).fetchall()
            except sqlite3.OperationalError as err:
                # No Windows, logo após TerminateProcess o NTFS pode levar alguns ms
                # para liberar a seção mapeada do -shm (SQLITE_IOERR_TRUNCATE).
                if getattr(err, "sqlite_errorname", None) != "SQLITE_IOERR_TRUNCATE" or attempt == 4:
                    raise
                time.sleep(0.2)


def test_model_factory_defaults_to_local_proxy(monkeypatch):
    monkeypatch.delenv("LITELLM_BASE_URL", raising=False)
    monkeypatch.setenv("LITELLM_API_KEY", MOCK_KEY)
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    monkeypatch.setenv("LITELLM_OFFLINE_MODE", "true")
    monkeypatch.setattr(lite_llm, "LiteLlm", lambda **kwargs: kwargs)

    for alias in (TRIAGE, RESEARCH, CODE, "holding-media-free"):
        config = create_model(alias)
        assert config["model"] == f"openai/{alias}"
        assert config["api_base"] == "http://127.0.0.1:4000/v1"
        assert config["api_key"] == MOCK_KEY


@pytest.mark.asyncio
async def test_adk_session_connection_pragmas(tmp_path):
    statements = []
    pragmas = (("journal_mode", "wal"), ("synchronous", 1), ("busy_timeout", 30000))

    def record_statement(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    async with open_session_service(tmp_path / "sessão ADK.db") as service:
        event.listen(service.db_engine.sync_engine, "before_cursor_execute", record_statement)
        async with service.db_engine.connect() as connection:
            for name, value in pragmas:
                result = await connection.exec_driver_sql(f"PRAGMA {name}")
                assert result.scalar_one() == value

    assert "BEGIN IMMEDIATE" in statements


def test_winsw_manifest():
    factory_manifest = ROOT / "deploy" / "winsw" / "chasingfknmoney-factory.xml"
    proxy_manifest = ROOT / "deploy" / "winsw" / "litellm-proxy.xml"
    factory_service = ElementTree.parse(factory_manifest).getroot()
    proxy_service = ElementTree.parse(proxy_manifest).getroot()

    assert factory_service.tag == "service"
    assert factory_service.find("./env[@name='PYTHONUTF8']").get("value") == "1"
    assert "litellm-proxy" in [node.text for node in factory_service.findall("./depend")]
    factory_args = factory_service.findtext("./arguments")
    assert "uvicorn" in factory_args
    assert "factory.panel_api:app" in factory_args
    assert "--host 127.0.0.1" in factory_args
    assert "--port 8080" in factory_args
    assert factory_service.find("./log").get("mode").startswith("roll")

    assert proxy_service.tag == "service"
    assert proxy_service.findtext("./id") == "litellm-proxy"
    assert proxy_service.find("./env[@name='PYTHONUTF8']").get("value") == "1"
    proxy_args = proxy_service.findtext("./arguments")
    assert "--host 127.0.0.1" in proxy_args
    assert "--port 4000" in proxy_args


def test_supervisor_recovers_workflow_through_local_proxy(tmp_path, local_proxy):
    db_path = tmp_path / "execução dos agentes.db"
    options = _child_options(tmp_path, local_proxy.port)
    approvals = {}
    for session_id in ("aprovada", "pendente"):
        result = _run_cli(
            _runner_command(
                db_path, "start", session_id, "--with-agents", "--task", "Pesquisar módulo local"
            ),
            options,
        )
        paused = json.loads(result.stdout)
        assert paused["status"] == "paused"
        assert paused["call_name"] == "adk_request_input"
        assert "Mock proxy connection" not in result.stderr
        approvals[session_id] = paused["invocation_id"]
    assert local_proxy.requests == []
    notifications = db_path.with_name("notifications.jsonl")
    initial_notices = notifications.read_bytes()
    assert len(initial_notices.splitlines()) == 2

    supervise = [
        sys.executable,
        "-m",
        "factory.supervisor",
        "--db",
        str(db_path),
        "--workers",
        "1",
        "--once",
    ]
    resume = _runner_command(db_path, "resume", "aprovada", "--approve")
    with subprocess.Popen(
        resume, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options
    ) as interrupted:
        try:
            reached_coder = local_proxy.coder_waiting.wait(timeout=45)
            if reached_coder:
                call_count = len(local_proxy.requests)
                active_pass = _run_cli(supervise, options)
                assert json.loads(active_pass.stdout) == {"recovered": 0, "failed": 0}
                assert len(local_proxy.requests) == call_count
        finally:
            _kill_process_tree(interrupted)
            try:
                stdout, stderr = interrupted.communicate(timeout=10)
            finally:
                local_proxy.release_coder.set()
    assert reached_coder, (stdout, stderr)
    assert interrupted.returncode != 0
    _check_network(stderr)
    assert _runs(db_path) == [
        ("aprovada", approvals["aprovada"], "paused"),
        ("pendente", approvals["pendente"], "paused"),
    ]
    assert [request.body["model"] for request in local_proxy.requests] == [
        TRIAGE, RESEARCH, RESEARCH, CODE,
    ]

    boot = _run_cli(supervise, options)
    assert json.loads(boot.stdout) == {"recovered": 1, "failed": 0}
    assert "LiteLLM" in boot.stderr
    assert _runs(db_path) == [
        ("aprovada", approvals["aprovada"], "completed"),
        ("pendente", approvals["pendente"], "paused"),
    ]
    replay = _run_cli(supervise, options)
    assert json.loads(replay.stdout) == {"recovered": 0, "failed": 0}

    requests = local_proxy.requests
    assert [request.body["model"] for request in requests] == [
        TRIAGE, RESEARCH, RESEARCH, CODE, CODE,
    ]
    for request in requests:
        assert request.path == "/v1/chat/completions"
        assert request.authorization == f"Bearer {MOCK_KEY}"
        assert not request.body.get("stream")
    triage_messages = json.dumps(requests[0].body["messages"], ensure_ascii=False)
    assert "Pesquisar módulo local" in triage_messages

    research_tools = requests[1].body["tools"]
    assert "load_skill" in [tool["function"]["name"] for tool in research_tools]
    skill_message, = (
        msg for msg in requests[2].body["messages"] if msg["role"] == "tool"
    )
    loaded_skill = json.loads(skill_message["content"])
    skill_md = ROOT / "src" / "factory" / "skills" / "holding-research" / "SKILL.md"
    instructions = skill_md.read_text(encoding="utf-8").split("---", maxsplit=2)[2]
    assert loaded_skill["skill_name"] == "holding-research"
    assert loaded_skill["instructions"].strip() == instructions.strip()
    assert "adk_additional_tools" not in loaded_skill["frontmatter"]["metadata"]
    assert notifications.read_bytes() == initial_notices
