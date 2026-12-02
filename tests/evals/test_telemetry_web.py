"""Verificações offline da telemetria e da entrada descoberta pelo ADK Web."""

import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from google.adk.cli.fast_api import get_fast_api_app
from urllib.parse import quote

from factory.telemetry import configure_phoenix

ROOT = Path(__file__).resolve().parents[2]


def test_phoenix_is_disabled_without_endpoint(monkeypatch):
    monkeypatch.delenv("PHOENIX_COLLECTOR_ENDPOINT", raising=False)
    assert configure_phoenix() is False


def test_phoenix_exports_to_explicit_local_endpoint(tmp_path):
    received = []

    class Collector(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            received.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Collector) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            env = {
                key: os.environ[key]
                for key in ("PATH", "SYSTEMROOT", "WINDIR", "LD_LIBRARY_PATH")
                if key in os.environ
            }
            env.update(
                PHOENIX_COLLECTOR_ENDPOINT=f"http://127.0.0.1:{server.server_port}",
                PYTHONPATH=str(ROOT / "src"),
                PYTHONUTF8="1",
            )
            program = (
                "from factory.telemetry import configure_phoenix\n"
                "from opentelemetry import trace\n"
                "assert configure_phoenix() and configure_phoenix()\n"
                "with trace.get_tracer('factory-eval').start_as_current_span('offline-test'):\n"
                "    pass\n"
                "assert trace.get_tracer_provider().force_flush(timeout_millis=5000)\n"
            )
            process = subprocess.run(
                [sys.executable, "-c", program],
                cwd=tmp_path,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
                check=False,
            )
            assert process.returncode == 0, process.stderr
            assert len(received) == 1
            assert received[0][0] == "/v1/traces"
            assert b"offline-test" in received[0][1]
        finally:
            server.shutdown()
            thread.join()


def test_adk_web_loads_app_and_pauses_before_calling_agents(tmp_path, monkeypatch):
    monkeypatch.delenv("LITELLM_API_KEY", raising=False)
    monkeypatch.delenv("PHOENIX_COLLECTOR_ENDPOINT", raising=False)
    database = tmp_path / "web sessão.db"
    monkeypatch.setenv("FACTORY_DB_PATH", str(database))
    # URL absoluta com barras normais: o ADK não deve tratar o caminho como relativo ao cwd.
    session_uri = f"sqlite:///{quote(database.as_posix(), safe='/:')}"

    app = get_fast_api_app(
        agents_dir=str(ROOT / "agents"),
        session_service_uri=session_uri,
        web=True,
        use_local_storage=False,
    )
    with TestClient(app) as client:
        assert "factory_app" in client.get("/list-apps").json()
        created = client.post("/apps/factory_app/users/local/sessions", json={})
        assert created.status_code == 200
        result = client.post(
            "/run",
            json={
                "app_name": "factory_app",
                "user_id": "local",
                "session_id": created.json()["id"],
                "new_message": {"role": "user", "parts": [{"text": "Planejar a tarefa"}]},
            },
        )
        assert result.status_code == 200
        calls = [
            part["functionCall"]["name"]
            for event in result.json()
            for part in event.get("content", {}).get("parts", [])
            if "functionCall" in part
        ]
        assert calls == ["adk_request_input"]
    assert database.is_file()
    assert len((tmp_path / "notifications.jsonl").read_text(encoding="utf-8").splitlines()) == 1
