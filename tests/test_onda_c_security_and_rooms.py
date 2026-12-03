"""Testes da Onda C: Blindagem Windows 11, Portão SAST, Evolução Real, LiteLLM e Multi-Salas."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from factory import security_sandbox
from factory.litellm_proxy import build_litellm_command, validate_litellm_host
from factory.panel_api import create_app
from factory.security_gate import run_security_gate
from factory.security_sandbox import (
    get_security_posture,
    run_in_folder_jail,
    run_isolated_python,
    validate_folder_jail_path,
)
from factory.skill_evolver import (
    SkillEvalCase,
    evaluate_skill_cases,
    optimize_skill_with_gepa,
)


def test_isolated_python_and_folder_jail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    res = run_isolated_python("x = 21 * 2\nprint(x)\nx")
    if security_sandbox.HAS_MONTY:
        assert res["ok"] is True
        assert res["mode"] == "monty"
        assert res["result"] == "42"
        assert "42" in res["stdout"]

        # Tentar abrir arquivo / importar os no Monty falha fechado
        blocked = run_isolated_python("open('secret.txt', 'w').write('x')")
        assert blocked["ok"] is False

        # Fail-closed quando pydantic-monty indisponível
        monkeypatch.setattr(security_sandbox, "HAS_MONTY", False)
        unavail = run_isolated_python("1 + 1")
        assert unavail["ok"] is False
        assert unavail["mode"] == "unavailable"
        monkeypatch.setattr(security_sandbox, "HAS_MONTY", True)
    else:
        assert res["ok"] is False
        assert res["mode"] == "unavailable"

    allowed = tmp_path / "room_work"
    allowed.mkdir()
    ok_file = allowed / "hello.txt"
    ok_file.write_text("ok", encoding="utf-8")

    assert validate_folder_jail_path("hello.txt", allowed) == ok_file.resolve()
    with pytest.raises(PermissionError):
        validate_folder_jail_path("../outside.txt", allowed)
    with pytest.raises(PermissionError):
        validate_folder_jail_path(".env.local", allowed)

    jail_res = run_in_folder_jail(
        [sys.executable, "-c", "print('jailed_ok')"],
        allowed,
    )
    assert jail_res["ok"] is True
    assert "jailed_ok" in jail_res["stdout"]
    assert jail_res["isolationMode"] in {"python_sandbox_only", "mxc_appcontainer"}

    with pytest.raises(PermissionError):
        run_in_folder_jail([sys.executable, "../escape.py"], allowed)

    posture = get_security_posture()
    assert posture["litellmLoopbackOnly"] is True
    assert posture["montyAvailable"] == security_sandbox.HAS_MONTY


def test_security_gate_blocks_secrets_and_passes_clean_code(tmp_path: Path) -> None:
    clean_file = tmp_path / "clean_mod.py"
    clean_file.write_text(
        '"""Módulo limpo."""\n\ndef add(a: int, b: int) -> int:\n    return a + b\n',
        encoding="utf-8",
    )
    clean_report = run_security_gate([clean_file], target_dir=tmp_path)
    assert clean_report["status"] in {"passed", "warnings"}
    assert clean_report["blockingFindings"] == []

    secret_file = tmp_path / "leak_mod.py"
    secret_file.write_text(
        'API_TOKEN = "' + "sk-proj-" + ("aB12" * 13) + '"\n',
        encoding="utf-8",
    )
    leak_report = run_security_gate([secret_file], target_dir=tmp_path)
    assert leak_report["status"] == "blocked"
    assert leak_report["blockingFindings"]


def test_skill_evolver_stages_only_in_sandbox_overlay(tmp_path: Path) -> None:
    cases = [
        SkillEvalCase(
            case_id="c1",
            required_terms=["UTF-8", "pytest"],
            forbidden_terms=["shell=True"],
            min_chars=30,
        )
    ]
    base = "# Skill\nSempre usar UTF-8 no projeto."
    report = evaluate_skill_cases(base, cases)
    assert report.score < 1.0

    better = "# Skill\nSempre usar UTF-8 sem BOM e validar com pytest antes de entregar."
    result = optimize_skill_with_gepa(
        tmp_path,
        "demo-skill",
        base,
        cases,
        candidates=[better],
        max_metric_calls=5,
    )
    assert result["improved"] is True
    assert result["bestScore"] == 1.0
    assert result["metricCallsUsed"] <= 5
    staged = Path(str(result["stagedPath"]))
    assert staged.is_file()
    assert "sandbox" in staged.parts and "staging" in staged.parts
    assert not (tmp_path / "src" / "factory" / "skills").exists()


def test_litellm_rejects_non_loopback_hosts(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "litellm_combos.yaml").write_text("model_list: []\n", encoding="utf-8")

    assert validate_litellm_host("127.0.0.1") == "127.0.0.1"
    assert validate_litellm_host("localhost") == "localhost"
    cmd = build_litellm_command(tmp_path, host="127.0.0.1", port=4000)
    assert "127.0.0.1" in cmd

    with pytest.raises(ValueError):
        validate_litellm_host("0.0.0.0")
    with pytest.raises(ValueError):
        build_litellm_command(tmp_path, host="192.168.1.50", port=4000)


def test_multi_rooms_endpoints_and_posture_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "rooms.yaml").write_text(
        """rooms:
  - id: fabrica-24-7
    name: Fábrica 24/7
    description: Principal
    default_mode: self_build
  - id: clips-studio
    name: Clips Studio
    description: Vídeos
    default_mode: observacao
  - id: dark-studio
    name: Dark Studio
    description: Dark
    default_mode: observacao
""",
        encoding="utf-8",
    )
    app = create_app(tmp_path, db_path="factory.db", token="tok-onda-c", allow_test_host=True, enable_background_relay=False)
    client = TestClient(app)
    headers = {"X-Factory-Token": "tok-onda-c"}

    res = client.get("/api/office/rooms")
    assert res.status_code == 200
    body = res.json()
    by_id = {r["id"]: r for r in body["rooms"]}
    assert by_id["fabrica-24-7"]["mode"] == "self_build"
    assert by_id["clips-studio"]["mode"] == "observacao"
    assert by_id["dark-studio"]["mode"] == "observacao"
    assert isinstance(body["securityPosture"]["montyAvailable"], bool)

    import factory.panel.rooms as rooms_mod

    monkeypatch.setattr(
        rooms_mod,
        "get_security_posture",
        lambda: {"montyAvailable": True, "mxcAvailable": False, "isolationMode": "python_sandbox_only"},
    )
    upd = client.post("/api/office/rooms/clips-studio/mode", json={"mode": "self_build"}, headers=headers)
    assert upd.status_code == 200
    assert upd.json()["room"]["mode"] == "self_build"

    # Se postura cair (sem Monty e sem mxc), bloqueia liberação de escrita
    monkeypatch.setattr(
        rooms_mod,
        "get_security_posture",
        lambda: {"montyAvailable": False, "mxcAvailable": False, "isolationMode": "python_sandbox_only"},
    )
    blocked = client.post("/api/office/rooms/dark-studio/mode", json={"mode": "self_build"}, headers=headers)
    assert blocked.status_code == 409
