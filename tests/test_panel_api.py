"""Testes do contrato local da API e das travas de workspace."""

import asyncio
import errno
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

import httpx
import pytest
from fastapi.testclient import TestClient
from google.adk.events import Event
from google.adk.sessions import Session
from google.genai import types

from factory import telemetry_budget
from factory.db import initialize_db
from factory.llm import CODE_MODEL, MEDIA_MODEL, TRIAGE_MODEL
from factory.memory import SQLiteMemoryService
from factory.panel_api import app, create_app
from factory.runner import run_task
from factory.telemetry_budget import model_usage_scope, record_agent_activity, track_model_call


_WORKSPACE_HEADERS = {"X-Factory-Token": "local-test-session", "Origin": "http://localhost:8080"}


@pytest.fixture
def workspace_client(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    app = create_app(
        workspace_root=root, db_path=tmp_path / "test.db",
        token=_WORKSPACE_HEADERS["X-Factory-Token"], allow_test_host=True,
    )
    with TestClient(app) as client:
        yield client, root


def _assert_workspace_error(response, status, code):
    assert response.status_code == status
    data = response.json()
    assert set(data) == {"detail", "code"}
    assert data["code"] == code
    assert isinstance(data["detail"], str) and data["detail"]


def test_workspace_file_and_folder_contract(workspace_client):
    client, root = workspace_client
    folder = client.post("/api/workspace/folder", headers=_WORKSPACE_HEADERS, json={"path": "docs"})
    assert folder.status_code == 201
    assert folder.json() == {"path": "docs", "created": True}

    name = "docs/notas.txt"
    created = client.post(
        "/api/workspace/file", headers=_WORKSPACE_HEADERS,
        json={"path": r"docs\notas.txt", "content": "\ufeffOlá!\r\n"},
    )
    old = "Olá!\r\n"
    assert created.status_code == 201
    assert created.json() == {"path": name, "size": len(old.encode()), "created": True}
    assert (root / name).read_bytes() == old.encode()

    read = client.get("/api/workspace/file", params={"path": name})
    assert read.status_code == 200
    assert read.json() == {"path": name, "content": old, "encoding": "utf-8", "size": len(old.encode())}

    updated = client.put(
        "/api/workspace/file", headers=_WORKSPACE_HEADERS, json={"path": name, "content": "Novo\n"},
    )
    assert updated.status_code == 200
    assert updated.json() == {"path": name, "size": 5, "updated": True}
    assert (root / name).read_bytes() == b"Novo\n"

    renamed = client.post(
        "/api/workspace/rename", headers=_WORKSPACE_HEADERS,
        json={"fromPath": name, "toPath": "docs/moved.txt"},
    )
    assert renamed.status_code == 200
    assert renamed.json() == {"fromPath": name, "toPath": "docs/moved.txt", "renamed": True}
    assert not (root / name).exists()
    assert (root / "docs/moved.txt").read_bytes() == b"Novo\n"

    tree = client.get("/api/workspace/tree", params={"path": "./docs"})
    assert tree.status_code == 200
    assert tree.json() == {"root": "docs", "items": [
        {"name": "moved.txt", "path": "docs/moved.txt", "type": "file", "size": 5, "protected": False},
    ]}

    for path in ("docs/moved.txt", "docs"):
        deleted = client.delete("/api/workspace/file", headers=_WORKSPACE_HEADERS, params={"path": path})
        assert deleted.status_code == 200
        assert deleted.json() == {"path": path, "deleted": True}
    assert not (root / "docs").exists()


def test_workspace_tree_reports_protection_and_hides_internal_and_secret_paths(workspace_client):
    client, root = workspace_client
    for name in (".git", ".venv", "__pycache__", ".pytest_cache", "node_modules"):
        (root / name).mkdir()
        (root / name / "hidden.txt").touch()
    (root / "docs").mkdir()
    (root / "docs/.env.local").write_text("fixture private", encoding="utf-8")
    (root / "AGENTS.md").write_text("rules", encoding="utf-8")
    (root / "factory.db-wal").write_bytes(b"")

    tree = client.get("/api/workspace/tree")
    assert tree.status_code == 200
    assert tree.json() == {"root": "", "items": [
        {"name": "docs", "path": "docs", "type": "directory", "protected": False, "children": []},
        {"name": "AGENTS.md", "path": "AGENTS.md", "type": "file", "size": 5, "protected": True},
        {"name": "factory.db-wal", "path": "factory.db-wal", "type": "file", "size": 0, "protected": True},
    ]}


@pytest.mark.parametrize(("path", "status", "code"), [
    ("../outside.txt", 403, "PATH_TRAVERSAL"),
    ("docs/../../outside.txt", 403, "PATH_TRAVERSAL"),
    (r"..\outside.txt", 403, "PATH_TRAVERSAL"),
    (r"C:\outside.txt", 403, "PATH_TRAVERSAL"),
    (r"C:outside.txt", 403, "PATH_TRAVERSAL"),
    (r"\\host\share\outside.txt", 403, "PATH_TRAVERSAL"),
    ("/outside.txt", 403, "PATH_TRAVERSAL"),
    ("docs/a\x00.txt", 400, "INVALID_PATH"),
    ("docs/file.txt:stream", 400, "INVALID_PATH"),
    ("docs/normal. ", 400, "INVALID_PATH"),
    ("docs/NUL.txt", 400, "INVALID_PATH"),
    ("docs/COM¹.txt", 400, "INVALID_PATH"),
    ("GUARDR~1.PY", 400, "INVALID_PATH"),
    ("docs/.ENV/../../outside.txt", 403, "PROTECTED_PATH"),
    (".git/../README.md", 403, "PROTECTED_PATH"),
    (".ENV. ", 403, "PROTECTED_PATH"),
])
def test_workspace_rejects_unsafe_paths(workspace_client, path, status, code):
    client, _ = workspace_client
    response = client.get("/api/workspace/file", params={"path": path})
    _assert_workspace_error(response, status, code)


@pytest.mark.parametrize("path", [".env", "docs/.env.local", ".git/config"])
def test_workspace_blocks_sensitive_read(workspace_client, path):
    client, root = workspace_client
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("fixture confidential", encoding="utf-8")
    response = client.get("/api/workspace/file", params={"path": path})
    _assert_workspace_error(response, 403, "PROTECTED_PATH")
    assert "confidential" not in response.text


@pytest.mark.parametrize("path", ["AGENTS.md", "src/factory/guardrails.py", "factory.db", "sub/db.db-shm"])
def test_workspace_blocks_all_mutations_on_protected_paths(workspace_client, path):
    client, root = workspace_client
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"original")
    body = {"path": path, "content": "replacement"}
    for response in (
        client.put("/api/workspace/file", headers=_WORKSPACE_HEADERS, json=body),
        client.post("/api/workspace/file", headers=_WORKSPACE_HEADERS, json=body),
        client.delete("/api/workspace/file", headers=_WORKSPACE_HEADERS, params={"path": path}),
        client.post("/api/workspace/folder", headers=_WORKSPACE_HEADERS, json={"path": path}),
        client.post("/api/workspace/rename", headers=_WORKSPACE_HEADERS,
                    json={"fromPath": path, "toPath": "safe.txt"}),
        client.post("/api/workspace/rename", headers=_WORKSPACE_HEADERS,
                    json={"fromPath": "safe.txt", "toPath": path}),
    ):
        _assert_workspace_error(response, 403, "PROTECTED_PATH")
    assert target.read_bytes() == b"original"


def test_workspace_protects_rename_descendants_at_both_locations(workspace_client):
    client, root = workspace_client
    (root / "src/factory").mkdir(parents=True)
    (root / "src/factory/guardrails.py").touch()
    (root / "docs/nested").mkdir(parents=True)
    (root / "docs/nested/.env").touch()
    (root / "incoming/factory").mkdir(parents=True)
    (root / "incoming/factory/guardrails.py").touch()

    for source, target in (("src", "moved"), ("docs", "moved"), ("incoming/factory", "src/factory")):
        if source == "incoming/factory":
            (root / "src/factory/guardrails.py").unlink()
            (root / "src/factory").rmdir()
        response = client.post(
            "/api/workspace/rename", headers=_WORKSPACE_HEADERS,
            json={"fromPath": source, "toPath": target},
        )
        _assert_workspace_error(response, 403, "PROTECTED_PATH")
        assert (root / source).is_dir()
        assert not (root / target).exists()


def test_workspace_blocks_symlink_even_if_lexically_normalized_away(workspace_client, tmp_path):
    client, root = workspace_client
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file.txt").write_text("outside content", encoding="utf-8")
    try:
        (root / "link").symlink_to(outside, target_is_directory=True)
    except (NotImplementedError, OSError):
        pytest.skip("Creation of symlinks requires local privileges")
    (root / "file.txt").write_text("inside content", encoding="utf-8")

    for name in ("link/file.txt", "link/../file.txt"):
        response = client.get("/api/workspace/file", params={"path": name})
        _assert_workspace_error(response, 403, "REPARSE_POINT_BLOCKED")
    tree = client.get("/api/workspace/tree")
    assert {item["name"] for item in tree.json()["items"]} == {"file.txt"}


@pytest.mark.parametrize("kind", ["junction", "attribute"])
def test_workspace_blocks_junction_and_reparse_attribute(workspace_client, monkeypatch, kind):
    client, root = workspace_client
    folder = root / "directory"
    folder.mkdir()
    (folder / "inside.txt").touch()
    if kind == "junction":
        original_isjunction = getattr(os.path, "isjunction", lambda _: False)
        monkeypatch.setattr(os.path, "isjunction", lambda path: path == folder or original_isjunction(path))
    else:
        original_lstat = Path.lstat

        def reparse_lstat(path):
            result = original_lstat(path)
            if path == folder:
                return SimpleNamespace(
                    st_mode=result.st_mode, st_nlink=result.st_nlink, st_file_attributes=0x400,
                )
            return result

        monkeypatch.setattr(Path, "lstat", reparse_lstat)

    response = client.get("/api/workspace/file", params={"path": "directory/inside.txt"})
    _assert_workspace_error(response, 403, "REPARSE_POINT_BLOCKED")


def test_workspace_expected_conflicts_and_missing_paths(workspace_client):
    client, root = workspace_client
    (root / "docs").mkdir()
    (root / "docs/a.txt").write_bytes(b"data")
    (root / "target.txt").write_bytes(b"target")

    assertions = [
        (client.get("/api/workspace/file", params={"path": "missing.txt"}), 404, "FILE_NOT_FOUND"),
        (client.put("/api/workspace/file", headers=_WORKSPACE_HEADERS,
                    json={"path": "missing.txt", "content": "new"}), 404, "FILE_NOT_FOUND"),
        (client.delete("/api/workspace/file", headers=_WORKSPACE_HEADERS, params={"path": "missing.txt"}),
         404, "FILE_NOT_FOUND"),
        (client.post("/api/workspace/rename", headers=_WORKSPACE_HEADERS,
                     json={"fromPath": "missing.txt", "toPath": "other.txt"}), 404, "FILE_NOT_FOUND"),
        (client.post("/api/workspace/file", headers=_WORKSPACE_HEADERS,
                     json={"path": "docs/a.txt", "content": "overwrite"}), 409, "FILE_ALREADY_EXISTS"),
        (client.post("/api/workspace/folder", headers=_WORKSPACE_HEADERS,
                     json={"path": "docs"}), 409, "FOLDER_ALREADY_EXISTS"),
        (client.delete("/api/workspace/file", headers=_WORKSPACE_HEADERS, params={"path": "docs"}),
         409, "DIRECTORY_NOT_EMPTY"),
        (client.post("/api/workspace/rename", headers=_WORKSPACE_HEADERS,
                     json={"fromPath": "docs/a.txt", "toPath": "target.txt"}), 409, "TARGET_ALREADY_EXISTS"),
        (client.post("/api/workspace/rename", headers=_WORKSPACE_HEADERS,
                     json={"fromPath": "docs", "toPath": "docs/inner"}), 400, "INVALID_PATH"),
    ]
    for response, status, code in assertions:
        _assert_workspace_error(response, status, code)
    assert (root / "docs/a.txt").read_bytes() == b"data"
    assert (root / "target.txt").read_bytes() == b"target"


@pytest.mark.parametrize("data", [b"\xff\xfe", b"first\x00second", b"GIF89a\x02"])
def test_workspace_rejects_binary_files(workspace_client, data):
    client, root = workspace_client
    (root / "binary.gif").write_bytes(data)
    response = client.get("/api/workspace/file", params={"path": "binary.gif"})
    _assert_workspace_error(response, 415, "UNSUPPORTED_MEDIA_TYPE")


def test_workspace_failed_replace_keeps_data_and_redacts_log(workspace_client, monkeypatch, caplog):
    client, root = workspace_client
    (root / "notes.txt").write_bytes(b"original")
    fixture_secret = "ghp_" + "X" * 36
    original_replace = Path.replace

    def fail_replace(path, target):
        if path.name.startswith(".factory-workspace-"):
            raise OSError(errno.EIO, fixture_secret)
        return original_replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_replace)
    response = client.put(
        "/api/workspace/file", headers=_WORKSPACE_HEADERS,
        json={"path": "notes.txt", "content": "modified"},
    )
    _assert_workspace_error(response, 500, "WORKSPACE_IO_ERROR")
    assert (root / "notes.txt").read_bytes() == b"original"
    assert set(path.name for path in root.iterdir()) == {"notes.txt"}
    assert fixture_secret not in response.text
    assert fixture_secret not in caplog.text


def _put_panel_skill(root: Path, folder: str, name: str, description: str) -> Path:
    skill = root / folder / name / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n# Skill {name}\n",
        encoding="utf-8",
        newline="\n",
    )
    return skill


def test_panel_skills_fallback_and_details(tmp_path):
    native = _put_panel_skill(tmp_path, "src/factory/skills", "holding-reviewer", "Revisão local")
    user = _put_panel_skill(tmp_path, ".agents/skills", "test-skill", "Roteiro em português")
    refs = user.parent / "references"
    refs.mkdir()
    (refs / "intro.md").write_text("Detalhes da referência.", encoding="utf-8")

    with TestClient(create_app(workspace_root=tmp_path, db_path=tmp_path / "factory.db",
                               allow_test_host=True)) as client:
        reply = client.get("/api/skills")
        assert reply.status_code == 200
        entries = [
            {
                "name": "holding-reviewer", "source": "factory",
                "path": native.relative_to(tmp_path).as_posix(),
                "description": "Revisão local", "hasReferences": False,
            },
            {
                "name": "test-skill", "source": "agents",
                "path": user.relative_to(tmp_path).as_posix(),
                "description": "Roteiro em português", "hasReferences": True,
            },
        ]
        assert reply.json() == {"skills": entries}
        assert client.get("/api/skills", params={"source": "factory"}).json() == {"skills": entries[:1]}
        assert client.get("/api/skills", params={"source": "agents"}).json() == {"skills": entries[1:]}

        detail = client.get("/api/skills/test-skill")
        assert detail.status_code == 200
        expected = {key: value for key, value in entries[1].items() if key != "hasReferences"}
        assert detail.json() == {
            **expected, "content": user.read_text(encoding="utf-8"),
            "files": ["SKILL.md", "references/intro.md"],
        }
        missing = client.get("/api/skills/missing")
        assert missing.status_code == 404
        assert missing.json() == {"detail": "Skill not found", "code": "SKILL_NOT_FOUND"}


def test_panel_uses_agents_skills_index(tmp_path):
    chosen = _put_panel_skill(tmp_path, ".agents/skills", "included", "Descrição do markdown")
    _put_panel_skill(tmp_path, ".agents/skills", "unlisted", "Ausente do índice")
    index = tmp_path / ".agents/skills/index.json"
    index.write_text(json.dumps({"skills": [
        {"name": "included", "description": "Descrição do índice", "path": "included/SKILL.md",
         "hasReferences": False},
        {"name": "escape", "description": "Caminho inválido", "path": "../../.env"},
    ]}), encoding="utf-8")
    (tmp_path / ".env").write_text("untouchable", encoding="utf-8")

    with TestClient(create_app(workspace_root=tmp_path, db_path=tmp_path / "factory.db",
                               allow_test_host=True)) as client:
        assert client.get("/api/skills", params={"source": "agents"}).json() == {"skills": [{
            "name": "included", "description": "Descrição do índice",
            "path": chosen.relative_to(tmp_path).as_posix(), "source": "agents", "hasReferences": False,
        }]}
        assert client.get("/api/skills/included").json()["content"] == chosen.read_text(encoding="utf-8")
        assert client.get("/api/skills/unlisted").status_code == 404
        assert client.get("/api/skills/escape").status_code == 404


def test_panel_memory_uses_live_fts_detail_and_agent_route_order(tmp_path):
    db_path = tmp_path / "factory.db"
    synthetic = "ghp_" + "".join("Qw2a"[(index * 3) % 4] for index in range(36))
    asyncio.run(SQLiteMemoryService(db_path).add_session_to_memory(Session(
        app_name="factory", user_id="tester", id="panel-session", events=[
            Event(author="estudioso_agent", id="note-one", timestamp=1_796_155_200,
                  content=types.Content(role="model", parts=[types.Part(text="Fênix no radar.")])),
            Event(author="estudioso_agent", id="note-two", timestamp=1_796_155_201,
                  content=types.Content(role="model", parts=[
                      types.Part(text=f"Pesquisa Fênix\nToken sintético {synthetic}"),
                  ])),
            Event(author="pesquisador_agent", id="note-three", timestamp=1_796_155_202,
                  content=types.Content(role="model", parts=[types.Part(text="SQLite WAL local")])),
        ],
    )))

    with TestClient(create_app(workspace_root=tmp_path, db_path=db_path, allow_test_host=True)) as client:
        listing = client.get("/api/memory")
        assert listing.status_code == 200
        payload = listing.json()
        assert set(payload) == {"entries", "total"} and payload["total"] == 3
        assert synthetic not in listing.text
        assert [entry["agentName"] for entry in payload["entries"]] == ["research", "estudioso", "estudioso"]
        first = payload["entries"][1]
        assert set(first) == {"id", "filepath", "agentName", "summary", "updatedAt"}
        assert first["filepath"] == f"notes/{first['id']}.md" and first["updatedAt"].endswith("Z")
        search = client.get("/api/memory", params={"q": 'fenix "%', "limit": 1})
        assert search.status_code == 200 and search.json()["total"] == 2
        assert len(search.json()["entries"]) == 1

        detail = client.get(f"/api/memory/{first['filepath']}")
        assert detail.status_code == 200
        assert detail.json() == {
            "filepath": first["filepath"], "agentName": "estudioso", "updatedAt": first["updatedAt"],
            "content": "Pesquisa Fênix\nToken sintético [REDACTED]",
        }
        agent = client.get("/api/memory/agents/estudioso")
        assert agent.status_code == 200
        assert agent.json() == {
            "agentName": "estudioso",
            "entries": [{key: value for key, value in entry.items() if key != "agentName"}
                        for entry in payload["entries"][1:]],
        }
        aliases = client.get("/api/memory/agents/pesquisador")
        assert aliases.json()["agentName"] == "research"
        assert len(aliases.json()["entries"]) == 1


def test_panel_memory_missing_and_invalid_paths(tmp_path):
    with TestClient(create_app(workspace_root=tmp_path, db_path=tmp_path / "factory.db",
                               allow_test_host=True)) as client:
        assert client.get("/api/memory").json() == {"entries": [], "total": 0}
        assert client.get("/api/memory/agents/estudioso").json() == {"agentName": "estudioso", "entries": []}
        missing = client.get("/api/memory/notes/123.md")
        assert missing.status_code == 404
        assert missing.json() == {"detail": "Memory entry not found", "code": "MEMORY_NOT_FOUND"}
        for path in ("notes/%2e%2e/AGENTS.md", "C%3A%5Cfactory.db", "notes/%00.md"):
            invalid = client.get(f"/api/memory/{path}")
            assert invalid.status_code == 400
            assert invalid.json() == {"detail": "Invalid memory path", "code": "INVALID_PATH"}
        limited = client.get("/api/memory", params={"limit": 201})
        assert limited.status_code >= 400
        assert set(limited.json()) == {"detail", "code"}


def test_usage_routes_use_observed_wal_metrics(tmp_path):
    db = tmp_path / "usage.db"
    with model_usage_scope(db, "media-session"):
        with track_model_call(MEDIA_MODEL) as call:
            call.observe("ollama_chat/gemma3:4b", {"x-litellm-response-cost": "0"},
                         usage={"prompt_tokens": 8, "completion_tokens": 6})
        with pytest.raises(HTTPError):
            with track_model_call(MEDIA_MODEL):
                raise HTTPError("http://127.0.0.1:4000", 429, "offline fixture", {"retry-after": "120"}, None)
    with model_usage_scope(db, "triage-session"):
        with track_model_call(TRIAGE_MODEL) as call:
            call.observe("gemini/flash", {"x-litellm-response-cost": "0.0025"},
                         usage={"prompt_tokens": 12, "completion_tokens": 14})
    now = datetime.now(timezone.utc)
    with TestClient(create_app(workspace_root=tmp_path, db_path=db, allow_test_host=True)) as client:
        summary = client.get("/api/costs?days=1")
        assert summary.status_code == 200
        assert summary.json() == {
            "periodDays": 1, "totalCostUsd": 0.0025, "totalTokens": 40, "totalRequests": 3,
            "byAlias": [
                {"alias": MEDIA_MODEL, "requests": 2, "inputTokens": 8, "outputTokens": 6,
                 "costUsd": 0.0, "cooldownActive": True},
                {"alias": TRIAGE_MODEL, "requests": 1, "inputTokens": 12, "outputTokens": 14,
                 "costUsd": 0.0025, "cooldownActive": False},
            ],
        }
        daily = client.get("/api/costs/daily")
        assert daily.status_code == 200
        assert daily.json() == {"days": [{"date": now.date().isoformat(), "requests": 3,
                                           "inputTokens": 20, "outputTokens": 20, "costUsd": 0.0025}]}
        shapes = client.get("/api/routines/image-costs")
        assert shapes.status_code == 200
        media = shapes.json()
        assert media["totalCalls"] == 2 and media["totalCostUsd"] == 0.0
        assert {item["alias"] for item in media["items"]} == {MEDIA_MODEL, "gemma3:4b"}
        assert all(item["routineId"] == "media-session" and item["calls"] == 1
                   and item["costUsd"] == 0.0 and item["lastRunAt"].endswith("Z") for item in media["items"])


def test_usage_routes_leave_missing_db_and_unattributed_legacy_metrics_untouched(tmp_path):
    db = tmp_path / "factory.db"
    with TestClient(create_app(workspace_root=tmp_path, db_path=db, allow_test_host=True)) as client:
        assert client.get("/api/costs").json() == {
            "periodDays": 30, "totalCostUsd": 0.0, "totalTokens": 0, "totalRequests": 0, "byAlias": [],
        }
        assert client.get("/api/costs/daily").json() == {"days": []}
        assert client.get("/api/routines/image-costs").json() == {
            "totalCostUsd": 0.0, "totalCalls": 0, "items": [],
        }
        assert not db.exists()
        telemetry_budget.record_agent_activity(db, "coder", "idle", model_alias=TRIAGE_MODEL, calls_delta=9)
        assert client.get("/api/costs").json()["totalRequests"] == 0
        invalid = client.get("/api/costs?days=0")
        assert invalid.status_code == 422 and set(invalid.json()) == {"detail", "code"}


def test_costs_include_live_alias_breaker_state_without_usage(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "factory.panel_api.alias_cooldown_active",
        lambda alias: alias == CODE_MODEL,
    )
    with TestClient(create_app(workspace_root=tmp_path, db_path=tmp_path / "factory.db",
                               allow_test_host=True)) as client:
        costs = client.get("/api/costs").json()
    assert costs["byAlias"] == [{
        "alias": CODE_MODEL, "requests": 0, "inputTokens": 0, "outputTokens": 0,
        "costUsd": 0.0, "cooldownActive": True,
    }]


def test_panel_module_exports_local_app_and_serves_auth_settings(tmp_path, monkeypatch):
    assert app.title == "Factory Panel API"
    monkeypatch.setenv("FACTORY_PANEL_TOKEN", "configured-local-token")
    with TestClient(create_app(workspace_root=tmp_path, port=8090), base_url="http://localhost:8090") as client:
        needs = client.get("/api/auth/needs-setup")
        assert needs.headers["content-type"] == "application/json; charset=utf-8"
        assert needs.json() == {"needsSetup": False, "mode": "local-single-user"}
        me = client.get("/api/auth/me")
        assert me.headers["cache-control"] == "no-store"
        assert me.json() == {"user": {"id": "local", "name": "Operador Local", "role": "owner"},
                             "sessionToken": "configured-local-token"}
        assert client.get("/api/settings/workspace").json() == {
            "workspaceRoot": tmp_path.resolve().as_posix(), "sandboxDir": "sandbox",
            "protectedPaths": [".env", ".env.*", ".git/", "src/factory/guardrails.py", "AGENTS.md", "*.db*"],
            "blockSymlinksAndJunctions": True,
        }
        _assert_workspace_error(client.get("/api/auth/me", headers={"Host": "localhost:8080"}),
                                403, "INVALID_HOST")
        _assert_workspace_error(client.get("/api/auth/me", headers={"Host": "testserver"}),
                                403, "INVALID_HOST")
    with TestClient(create_app(workspace_root=tmp_path, allow_test_host=True)) as client:
        assert client.get("/api/auth/me").status_code == 200
        assert client.get("/api/auth/me", headers={"Host": "127.0.0.1:8080"}).status_code == 200
    assert not (tmp_path / "factory.db").exists()


def test_panel_origin_vite_preflight_requires_opt_in(tmp_path, monkeypatch):
    monkeypatch.delenv("FACTORY_PANEL_VITE_DEV", raising=False)
    origin = "http://localhost:5173"
    path = "/api/workspace/file"
    auth = {"Origin": origin, "X-Factory-Token": "local-test-session"}
    preflight = {"Origin": origin, "Access-Control-Request-Method": "POST",
                 "Access-Control-Request-Headers": "content-type,x-factory-token"}
    args = {"workspace_root": tmp_path, "token": "local-test-session", "allow_test_host": True}
    with TestClient(create_app(**args)) as client:
        _assert_workspace_error(client.options(path, headers=preflight), 403, "INVALID_ORIGIN")
        _assert_workspace_error(client.post(path, headers=auth, json={"path": "note.md", "content": "ok"}),
                                403, "INVALID_ORIGIN")
    with TestClient(create_app(**args, allow_vite_dev=True)) as client:
        response = client.options(path, headers=preflight)
        assert response.status_code == 200 and response.headers["access-control-allow-origin"] == origin
        response = client.post(path, headers=auth, json={"path": "note.md", "content": "ok"})
        assert response.status_code == 201 and response.headers["access-control-allow-origin"] == origin
        no_token = client.put(path, headers={"Origin": origin}, json={"path": "note.md", "content": "blocked"})
        _assert_workspace_error(no_token, 401, "UNAUTHORIZED")
        assert no_token.headers["access-control-allow-origin"] == origin
        _assert_workspace_error(client.put(path, headers={"Referer": "http://invalid.test/no",
                                                          "X-Factory-Token": "local-test-session"},
                                            json={"path": "note.md", "content": "blocked"}),
                                403, "INVALID_ORIGIN")


def test_panel_overview_agents_and_real_request_input(tmp_path, monkeypatch):
    db = tmp_path / "factory.db"
    monkeypatch.delenv("PHOENIX_COLLECTOR_ENDPOINT", raising=False)
    monkeypatch.delenv("LITELLM_BASE_URL", raising=False)
    monkeypatch.delenv("LITELLM_CONFIG_PATH", raising=False)
    async def pause():
        await initialize_db(db)
        return await run_task(db, "local", "paused-1", "start")
    assert asyncio.run(pause()).status == "paused"
    record_agent_activity(db, "estudioso", "working")
    _put_panel_skill(tmp_path, "src/factory/skills", "holding-triage", "Triagem local")
    config = tmp_path / "config" / "litellm_combos.example.yaml"
    config.parent.mkdir()
    config.write_text("router_settings:\n  fallbacks:\n    - holding-triage-free: [holding-fast-free]\n",
                      encoding="utf-8")

    async def health(request):
        assert "Authorization" not in request.headers
        if request.url.port == 4000:
            assert request.url.path == "/health/liveliness"
            return httpx.Response(200)
        assert request.url.port == 11434 and request.url.path == "/api/tags"
        return httpx.Response(200, json={"models": [{"name": "gemma3:4b"}]})

    with TestClient(create_app(workspace_root=tmp_path, db_path=db, allow_test_host=True,
                               health_transport=httpx.MockTransport(health))) as client:
        overview = client.get("/api/overview").json()
        assert set(overview) == {"status", "uptimeSeconds", "services", "metrics", "recentSessions"}
        assert overview["status"] == "ok" and isinstance(overview["uptimeSeconds"], int)
        assert overview["services"]["litellm"] == {"status": "ok", "url": "http://127.0.0.1:4000",
                                                    "latencyMs": overview["services"]["litellm"]["latencyMs"]}
        assert overview["services"]["ollama"]["models"] == ["gemma3:4b"]
        assert overview["services"]["phoenix"] == {"status": "disabled", "url": None, "latencyMs": None}
        assert overview["metrics"] == {"activeAgents": 1, "pendingApprovals": 1, "totalSkills": 1,
                                       "memoryEntries": 0, "todayCostUsd": 0.0}
        recent, = overview["recentSessions"]
        assert {key: value for key, value in recent.items() if key != "updatedAt"} == {
            "sessionId": "paused-1", "userId": "local", "status": "paused"}
        assert recent["updatedAt"].endswith("Z")

        active, = client.get("/api/agents/active").json()["active"]
        assert set(active) == {"sessionId", "agentName", "status", "waitingForInput", "startedAt", "updatedAt"}
        assert active["sessionId"] == "paused-1" and active["waitingForInput"] is True
        assert active["startedAt"].endswith("Z") and active["updatedAt"] == recent["updatedAt"]
        agent = next(item for item in client.get("/api/agents").json()["agents"] if item["name"] == "triage")
        assert agent == {"name": "triage", "role": "Triagem e roteamento inicial", "modelAlias": TRIAGE_MODEL,
                         "status": "idle", "skillsCount": 1}
        assert client.get("/api/agents/triage").json() == {
            "name": "triage", "role": agent["role"], "modelAlias": TRIAGE_MODEL, "status": "idle",
            "fallbackAliases": ["holding-fast-free"], "skills": ["holding-triage"], "recentRuns": [],
        }
        _assert_workspace_error(client.get("/api/agents/not-found"), 404, "AGENT_NOT_FOUND")


def test_overview_health_timeout_is_fail_open(tmp_path, monkeypatch):
    monkeypatch.setenv("PHOENIX_COLLECTOR_ENDPOINT", "http://localhost:6006/v1/traces")

    async def health(request):
        if request.url.port == 4000:
            return httpx.Response(503)
        if request.url.port == 11434:
            raise httpx.ConnectError("offline", request=request)
        assert request.url.path == "/healthz"
        await asyncio.sleep(10)
        pytest.fail("A sonda deveria ser cancelada em menos de 1 segundo")

    with TestClient(create_app(workspace_root=tmp_path, allow_test_host=True,
                               health_transport=httpx.MockTransport(health))) as client:
        response = client.get("/api/overview")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "degraded"
        assert data["services"]["litellm"]["status"] == "degraded"
        assert data["services"]["ollama"] == {"status": "offline", "url": "http://127.0.0.1:11434",
                                               "latencyMs": None, "models": []}
        assert data["services"]["phoenix"] == {"status": "offline", "url": "http://localhost:6006", "latencyMs": None}


def test_module_serves_assets_and_spa_without_swallowing_api_errors(tmp_path):
    with TestClient(create_app(workspace_root=tmp_path, allow_test_host=True)) as client:
        for path in ("/", "/workspace/editor", "/assets/main.js"):
            _assert_workspace_error(client.get(path), 503, "FRONTEND_UNAVAILABLE")
        assert client.get("/api/auth/needs-setup").status_code == 200
        _assert_workspace_error(client.get("/api/does-not-exist"), 404, "NOT_FOUND")


def test_chat_stream_emits_injected_events_and_requires_panel_token(tmp_path):
    async def chat_runner(session_id, agent_name, message):
        assert (agent_name, message) == ("triage", "Olá")
        yield {"type": "tool_call", "id": "tool-1", "name": "lookup", "args": {"q": "x"}}
        yield {"type": "tool_result", "id": "tool-1", "name": "lookup", "output": "ok"}
        yield {"type": "message", "content": "Olá", "delta": "Olá"}
        yield {"type": "needs_approval", "approvalId": "approval-1", "sessionId": session_id,
               "agentName": agent_name, "toolName": "edit", "summary": "Confirmar?", "payload": {}}
        yield {"type": "done", "sessionId": session_id, "status": "paused"}

    app = create_app(workspace_root=tmp_path, db_path=tmp_path / "runtime.db", token="token",
                     allow_test_host=True, chat_runner=chat_runner)
    with TestClient(app) as client:
        unauthorized = client.post("/api/chat/stream", json={"agentName": "triage", "message": "Olá"})
        _assert_workspace_error(unauthorized, 401, "UNAUTHORIZED")
        response = client.post("/api/chat/stream", headers={**_WORKSPACE_HEADERS, "X-Factory-Token": "token"},
                               json={"sessionId": "sse-1", "agentName": "triage", "message": "Olá"})
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        events = [json.loads(frame.removeprefix("data: "))
                  for frame in response.text.strip().split("\n\n")]
        assert [event["type"] for event in events] == [
            "session", "tool_call", "tool_result", "message", "needs_approval", "done"]
        assert events[0] == {"type": "session", "sessionId": "sse-1", "agentName": "triage"}

    async def broken_runner(*args):
        raise KeyError("internal detail")
        yield {}

    broken = create_app(workspace_root=tmp_path, token="token", allow_test_host=True,
                        chat_runner=broken_runner)
    with TestClient(broken) as client:
        response = client.post("/api/chat/stream", headers={**_WORKSPACE_HEADERS, "X-Factory-Token": "token"},
                               json={"agentName": "triage", "message": "Olá"})
        assert json.loads(response.text.strip().split("\n\n")[-1].removeprefix("data: ")) == {
            "type": "error", "code": "CHAT_UNAVAILABLE", "detail": "Chat execution unavailable"}


def test_request_input_approval_persists_across_app_recreation_and_decision(tmp_path, monkeypatch):
    db = tmp_path / "factory.db"
    token_headers = {**_WORKSPACE_HEADERS, "X-Factory-Token": "local-test-session"}
    first = create_app(workspace_root=tmp_path, db_path=db, token="local-test-session", allow_test_host=True)
    with TestClient(first) as client:
        response = client.post("/api/chat/stream", headers=token_headers,
                               json={"sessionId": "persisted-approval", "agentName": "triage",
                                     "message": "Ação que exige aprovação"})
        assert response.status_code == 200
        events = [json.loads(frame.removeprefix("data: "))
                  for frame in response.text.strip().split("\n\n")]
        assert [event["type"] for event in events][-2:] == ["needs_approval", "done"]
        approval = events[-2]
        assert approval["sessionId"] == "persisted-approval"
        assert client.get("/api/approvals").json()["approvals"][0]["id"] == approval["approvalId"]
        assert client.get("/api/overview").json()["metrics"]["pendingApprovals"] == 1
        assert client.get("/api/agents/active").json()["active"][0]["waitingForInput"] is True

    restarted = create_app(workspace_root=tmp_path, db_path=db, token="local-test-session", allow_test_host=True)
    with TestClient(restarted) as client:
        stored = client.get("/api/approvals").json()["approvals"]
        assert len(stored) == 1 and stored[0]["id"] == approval["approvalId"]
        from factory import panel_api

        real_run_task = panel_api.run_task

        async def fail_resume(*args, **kwargs):
            raise RuntimeError("temporary runner failure")

        monkeypatch.setattr(panel_api, "run_task", fail_resume)
        failed = client.post(f"/api/approvals/{approval['approvalId']}", headers=token_headers,
                             json={"decision": "approve"})
        _assert_workspace_error(failed, 503, "APPROVAL_RESUME_FAILED")
        assert client.get("/api/approvals").json()["approvals"][0]["status"] == "pending"
        monkeypatch.setattr(panel_api, "run_task", real_run_task)
        result = client.post(f"/api/approvals/{approval['approvalId']}", headers=token_headers,
                             json={"decision": "approve", "comment": "Revisado"})
        assert result.status_code == 200
        assert result.json() == {"id": approval["approvalId"], "sessionId": "persisted-approval",
                                 "status": "approved", "resumed": True, "result": "approved"}
        assert client.get("/api/approvals").json()["approvals"] == []
        all_items = client.get("/api/approvals?status=all").json()["approvals"]
        assert all_items[0]["status"] == "approved" and all_items[0]["decidedAt"]
        duplicate = client.post(f"/api/approvals/{approval['approvalId']}", headers=token_headers,
                                json={"decision": "reject"})
        _assert_workspace_error(duplicate, 409, "APPROVAL_ALREADY_DECIDED")

        response = client.post("/api/chat/stream", headers=token_headers,
                               json={"sessionId": "rejected-approval", "agentName": "triage",
                                     "message": "Outra ação que exige aprovação"})
        rejected_stream = [json.loads(frame.removeprefix("data: "))
                           for frame in response.text.strip().split("\n\n")]
        rejected_approval = rejected_stream[-2]
        rejection = client.post(f"/api/approvals/{rejected_approval['approvalId']}", headers=token_headers,
                                json={"decision": "reject"})
        assert rejection.status_code == 200 and rejection.json()["status"] == "rejected"


def test_task_crud_and_heartbeat_read_trigger(tmp_path, monkeypatch):
    from factory import scheduler

    async def run_cycle(*args, **kwargs):
        return {"recovered": 0}

    monkeypatch.setattr(scheduler, "run_cycle", run_cycle)
    config = tmp_path / "config" / "heartbeats.yaml"
    config.parent.mkdir()
    config.write_text(
        "heartbeats:\n  - name: manual-check\n    trigger: manual\n    agentName: scheduler\n"
        "    enabled: true\n    maxTurns: 2\n    timeoutSeconds: 5\n",
        encoding="utf-8", newline="\n")
    app = create_app(workspace_root=tmp_path, db_path=tmp_path / "factory.db",
                     token="local-test-session", allow_test_host=True)
    with TestClient(app) as client:
        headers = {**_WORKSPACE_HEADERS, "X-Factory-Token": "local-test-session"}
        assert client.get("/api/tasks").json() == {"tasks": []}
        missing = client.get("/api/tasks/nope")
        _assert_workspace_error(missing, 404, "TASK_NOT_FOUND")
        created = client.post("/api/tasks", headers=headers,
                              json={"title": "Revisar fluxo", "description": "", "priority": "high",
                                    "assignedAgent": "reviewer"})
        assert created.status_code == 201
        task = created.json()
        assert task["status"] == "todo" and task["priority"] == "high"
        assert task["assignedAgent"] == "reviewer" and task["lockedBy"] is None
        assert client.get(f"/api/tasks/{task['id']}").json() == task
        updated = client.patch(f"/api/tasks/{task['id']}", headers=headers,
                               json={"status": "in_progress", "title": "Executar revisão"})
        assert updated.status_code == 200 and updated.json()["status"] == "in_progress"
        assert updated.json()["title"] == "Executar revisão"
        assert len(client.get("/api/tasks?status=in_progress").json()["tasks"]) == 1
        assert client.get("/api/heartbeats").json()["heartbeats"] == [{
            "name": "manual-check", "trigger": "manual", "schedule": None,
            "agentName": "scheduler", "enabled": True, "maxTurns": 2, "timeoutSeconds": 5,
            "lastRunAt": None, "lastStatus": None,
        }]
        triggered = client.post("/api/heartbeats/manual-check/trigger", headers=headers)
        assert triggered.status_code == 200
        assert triggered.json()["name"] == "manual-check" and triggered.json()["triggered"] is True
        assert triggered.json()["status"] in {"queued", "completed"}
        _assert_workspace_error(client.post("/api/heartbeats/missing/trigger", headers=headers),
                                404, "HEARTBEAT_NOT_FOUND")
        _assert_workspace_error(client.post("/api/auth/me"), 405, "METHOD_NOT_ALLOWED")
        dist = tmp_path / "web" / "dist"
        (dist / "assets").mkdir(parents=True)
        (dist / "index.html").write_text("<!doctype html><main>Painel</main>", encoding="utf-8")
        (dist / "assets" / "main.js").write_text("export const ready = true;", encoding="utf-8")
        for path in ("/", "/workspace/editor"):
            response = client.get(path)
            assert response.status_code == 200 and response.headers["content-type"].startswith("text/html")
            assert "<main>Painel</main>" in response.text
        assert client.get("/assets/main.js").text == "export const ready = true;"
        _assert_workspace_error(client.get("/assets/missing.js"), 404, "NOT_FOUND")
        _assert_workspace_error(client.get("/api/does-not-exist"), 404, "NOT_FOUND")
