"""Testes dos 5 itens pinçados do Letta: edição cirúrgica, history/undo, read_only, sleeptime e recall com tags."""

from __future__ import annotations

import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from factory.agent_memory import (
    build_agent_memory_tools,
    build_surgical_memory_tools,
    get_core_memory,
    get_core_memory_history,
    insert_core_memory_block,
    recall_agent_facts,
    remember_fact,
    render_core_memory_prompt,
    replace_core_memory_block,
    rethink_core_memory_block,
    run_sleeptime_consolidation,
    set_core_memory_block,
    undo_core_memory_block,
)
from factory.panel.chat_runtime import build_chat_specialist_app
from factory.panel_api import create_app

_HEADERS = {"X-Factory-Token": "tok-letta-gems"}


def _init_git_repo(tmp_path: Path) -> Path:
    root = tmp_path
    (root / "config").mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=root, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.name", "Factory Test"], cwd=root, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "test@localhost"], cwd=root, capture_output=True, check=True)
    (root / "README.md").write_text("# Test\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "add", "."], cwd=root, capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, capture_output=True, check=True)
    return root / "factory.db"


def test_surgical_memory_tools_and_guardrail_allowlist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LITELLM_API_KEY", "test-ci-key")
    db = tmp_path / "memory.db"
    set_core_memory_block(
        db,
        "coder",
        "aprendizados",
        "Regra 1: usar SQLite WAL.\nRegra 2: evitar BOM.\nRegra 3: evitar duplicata BOM.",
        caller_agent="coder",
        updated_by="coder",
    )

    # Compatibilidade: sem include_surgical mantém 2 ferramentas
    assert len(build_agent_memory_tools(db, "coder")) == 2
    all_tools = build_agent_memory_tools(db, "coder", include_surgical=True)
    assert len(all_tools) == 5
    mem_replace, mem_insert, mem_rethink = build_surgical_memory_tools(db, "coder")

    # Erro claro quando 0 ocorrências
    miss = mem_replace("aprendizados", "inexistente", "algo")
    assert miss["updated"] is False
    assert "não encontrado" in miss["error"]

    # Erro claro quando >1 ocorrências ("BOM")
    multi = mem_replace("aprendizados", "BOM", "UTF-8")
    assert multi["updated"] is False
    assert "2 vezes" in multi["error"]

    # Substituição única funciona
    ok = mem_replace("aprendizados", "Regra 1: usar SQLite WAL.", "Regra 1: usar SQLite WAL com busy_timeout=30000.")
    assert ok["updated"] is True
    assert "busy_timeout=30000" in ok["content"]

    # Insert anexa sem sobrescrever o bloco inteiro
    inserted = mem_insert("aprendizados", "Regra 4: rodar pytest antes de abrir PR.")
    assert inserted["updated"] is True
    assert "busy_timeout=30000" in inserted["content"]
    assert "Regra 4: rodar pytest antes de abrir PR." in inserted["content"]

    # Rethink reescreve integralmente respeitando char_limit
    rethought = mem_rethink("aprendizados", "Resumo enxuto: WAL + busy_timeout + UTF-8 sem BOM + pytest.")
    assert rethought["updated"] is True
    assert rethought["content"] == "Resumo enxuto: WAL + busy_timeout + UTF-8 sem BOM + pytest."

    # Allowlist do chat_runtime / LocalGuardrailPlugin inclui as 3 tools cirúrgicas
    app = build_chat_specialist_app(db, tmp_path, "coder")
    assert app is not None
    tool_names = {
        getattr(t, "name", None) or getattr(t, "__name__", None)
        for t in (getattr(app.root_agent, "tools", None) or [])
    }
    assert {"memory_replace", "memory_insert", "memory_rethink", "update_my_core_memory"} <= tool_names
    guardrail = app.plugins[0]
    assert {"memory_replace", "memory_insert", "memory_rethink"} <= guardrail.allowed_tools


def test_core_memory_history_and_undo_rest_endpoint(tmp_path: Path) -> None:
    db = _init_git_repo(tmp_path)
    baseline = {b["blockKey"]: b["content"] for b in get_core_memory(db, "coder")}["foco_ceo"]

    set_core_memory_block(db, "coder", "foco_ceo", "Foco v1: SQLite WAL.", updated_by="ceo", now=100.0)
    set_core_memory_block(db, "coder", "foco_ceo", "Foco v2: Testes primeiro.", updated_by="coder", caller_agent="coder", now=110.0)

    hist = get_core_memory_history(db, "coder", "foco_ceo")
    assert [h["sequenceNumber"] for h in hist] == [3, 2, 1]
    assert hist[0]["actorType"] == "agent"
    assert hist[1]["actorType"] == "ceo"
    assert hist[2]["value"] == baseline

    app = create_app(tmp_path, db_path=db, token="tok-letta-gems", allow_test_host=True, enable_background_relay=False)
    with TestClient(app) as client:
        # Exige token
        unauth = client.post("/api/office/agents/coder/memory/foco_ceo/undo")
        assert unauth.status_code == 401

        # Undo 1: v2 -> v1
        r1 = client.post("/api/office/agents/coder/memory/foco_ceo/undo", headers=_HEADERS)
        assert r1.status_code == 200
        b1 = {b["blockKey"]: b for b in r1.json()["coreBlocks"]}["foco_ceo"]
        assert b1["content"] == "Foco v1: SQLite WAL."
        assert b1["canUndo"] is True
        assert b1["historyCount"] == 1

        # Undo 2: v1 -> baseline
        r2 = client.post("/api/office/agents/coder/memory/foco_ceo/undo", headers=_HEADERS)
        assert r2.status_code == 200
        b2 = {b["blockKey"]: b for b in r2.json()["coreBlocks"]}["foco_ceo"]
        assert b2["content"] == baseline
        assert b2["canUndo"] is False
        assert b2["historyCount"] == 0

        # Undo 3: sem histórico retorna 400 claro
        r3 = client.post("/api/office/agents/coder/memory/foco_ceo/undo", headers=_HEADERS)
        assert r3.status_code == 400
        assert r3.json()["code"] == "NO_HISTORY_TO_UNDO"

        # Bloco equipe protegido contra undo
        r_eq = client.post("/api/office/agents/coder/memory/equipe/undo", headers=_HEADERS)
        assert r_eq.status_code == 403


def test_read_only_metadata_char_limit_and_prompt_description(tmp_path: Path) -> None:
    db = _init_git_repo(tmp_path)
    blocks = {b["blockKey"]: b for b in get_core_memory(db, "revisor")}
    assert blocks["equipe"]["readOnly"] is True
    assert blocks["equipe"]["description"]
    assert blocks["equipe"]["charLimit"] == 1200

    # Equipe é sempre read_only=True
    with pytest.raises(PermissionError):
        set_core_memory_block(db, "revisor", "equipe", "alterado", caller_agent="revisor")
    with pytest.raises(PermissionError):
        set_core_memory_block(db, "revisor", "equipe", read_only=False, updated_by="ceo")

    rendered = render_core_memory_prompt(db, "revisor")
    assert "- equipe:" in rendered
    assert "<description>" in rendered
    assert "read_only=true" in rendered

    # CEO alterna read_only e char_limit em foco_ceo via API
    app = create_app(tmp_path, db_path=db, token="tok-letta-gems", allow_test_host=True, enable_background_relay=False)
    with TestClient(app) as client:
        locked = client.put(
            "/api/office/agents/coder/memory",
            headers=_HEADERS,
            json={"blockKey": "foco_ceo", "content": "Não alterar foco sem OK.", "readOnly": True, "charLimit": 120},
        )
        assert locked.status_code == 200
        foco = {b["blockKey"]: b for b in locked.json()["coreBlocks"]}["foco_ceo"]
        assert foco["readOnly"] is True
        assert foco["charLimit"] == 120

        # Agente não consegue editar foco_ceo travado
        mem_replace, mem_insert, mem_rethink = build_surgical_memory_tools(db, "coder")
        assert mem_insert("foco_ceo", "Tentativa do agente")["updated"] is False
        assert mem_replace("foco_ceo", "OK", "perm")["updated"] is False
        assert mem_rethink("foco_ceo", "Novo")["updated"] is False

        # Destravando foco_ceo libera edição do agente e respeita char_limit=120
        unlocked = client.put(
            "/api/office/agents/coder/memory",
            headers=_HEADERS,
            json={"blockKey": "foco_ceo", "readOnly": False},
        )
        assert unlocked.status_code == 200
        too_long = mem_rethink("foco_ceo", "x" * 150)
        assert too_long["updated"] is False
        assert "120" in too_long["error"]
        ok_edit = mem_insert("foco_ceo", "Confirmado!")
        assert ok_edit["updated"] is True


def test_sleeptime_consolidation_cursor_dates_dedupe_and_noop(tmp_path: Path) -> None:
    db = tmp_path / "sleeptime.db"
    assert run_sleeptime_consolidation(db, "coder")["status"] == "noop"

    # Cria fatos e redundâncias em aprendizados com datas relativas ("hoje", "ontem")
    ts_dec03 = datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc).timestamp()
    set_core_memory_block(
        db,
        "coder",
        "aprendizados",
        "Sempre usar UTF-8 sem BOM.\nsempre usar utf-8 sem bom\nHoje notei ganho com WAL.",
        updated_by="coder",
        caller_agent="coder",
        now=ts_dec03,
    )
    f1 = remember_fact(
        db,
        "Ontem bloqueamos uso de CUDA neste host.",
        scope="coder",
        fact_key="cuda-note",
        now=ts_dec03,
    )

    res1 = run_sleeptime_consolidation(db, "coder", now=ts_dec03)
    assert res1["status"] == "updated"
    assert res1["updated"] is True
    assert res1["lastProcessedEntryId"] == f1["id"]

    aprendizados = {b["blockKey"]: b["content"] for b in get_core_memory(db, "coder")}["aprendizados"]
    assert "2026-12-03" in aprendizados
    assert "2026-12-02" in aprendizados
    assert "hoje" not in aprendizados.casefold()
    assert "ontem" not in aprendizados.casefold()
    # Duplicata "sempre usar utf-8 sem bom" foi enxugada
    assert aprendizados.casefold().count("utf-8 sem bom") == 1

    # Segunda execução imediata sem novidades sai em no-op
    res2 = run_sleeptime_consolidation(db, "coder", now=ts_dec03 + 60)
    assert res2["status"] == "noop"
    assert res2["updated"] is False
    assert res2["processedEntries"] == 0

    with closing(sqlite3.connect(db)) as conn:
        cursor_val = conn.execute(
            "SELECT last_processed_entry_id FROM agent_memory_sleeptime_state WHERE agent_name = 'coder'"
        ).fetchone()[0]
    assert cursor_val == f1["id"]


def test_recall_agent_facts_filters_by_tags_and_time_window(tmp_path: Path) -> None:
    db = tmp_path / "recall.db"
    t1 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc).timestamp()
    t2 = datetime(2026, 12, 2, 14, 30, tzinfo=timezone.utc).timestamp()
    t3 = datetime(2026, 12, 3, 9, 15, tzinfo=timezone.utc).timestamp()

    remember_fact(db, "Fato SQLite WAL", scope="coder", tags=["sqlite", "windows"], fact_key="f1", now=t1)
    remember_fact(db, "Fato SQLite + Perf", scope="coder", tags=["sqlite", "perf"], fact_key="f2", now=t2)
    remember_fact(db, "Fato Segurança", scope="holding", tags=["security"], fact_key="f3", now=t3)

    any_sqlite = recall_agent_facts(db, "coder", tags=["sqlite", "perf"], tag_match_mode="any")
    assert {f["factKey"] for f in any_sqlite} == {"f1", "f2"}

    all_sqlite_perf = recall_agent_facts(db, "coder", tags=["sqlite", "perf"], tag_match_mode="all")
    assert [f["factKey"] for f in all_sqlite_perf] == ["f2"]

    windowed = recall_agent_facts(
        db,
        "coder",
        start_datetime="2026-12-02T00:00:00Z",
        end_datetime="2026-12-02T23:59:59Z",
    )
    assert [f["factKey"] for f in windowed] == ["f2"]

    with pytest.raises(ValueError):
        recall_agent_facts(db, "coder", tags=["sqlite"], tag_match_mode="invalid")  # type: ignore[arg-type]
