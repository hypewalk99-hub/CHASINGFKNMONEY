"""Testes para schema Pydantic de heartbeats e harness CLI `run_evals`."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from factory.heartbeat_schema import HeartbeatsConfig, load_heartbeats_config


ROOT = Path(__file__).resolve().parents[1]


def test_real_heartbeats_yaml_validates_six_entries():
    config = load_heartbeats_config(ROOT / "config" / "heartbeats.yaml")
    assert isinstance(config, HeartbeatsConfig)
    assert len(config.heartbeats) == 6
    names = [hb.name for hb in config.heartbeats]
    assert "backup-diario" in names
    assert "estudioso-radar" in names
    assert "triage-inbox" in names
    assert "approval-resume" in names


@pytest.mark.parametrize(
    "payload",
    [
        # interval sem schedule
        {"heartbeats": [{"name": "hb1", "trigger": "interval", "agentName": "triage"}]},
        # nomes duplicados
        {
            "heartbeats": [
                {"name": "dup", "trigger": "manual", "agentName": "triage"},
                {"name": "dup", "trigger": "manual", "agentName": "coder"},
            ]
        },
        # maxTurns <= 0
        {"heartbeats": [{"name": "hb2", "trigger": "manual", "agentName": "triage", "maxTurns": 0}]},
        # timeoutSeconds fora do intervalo (5..3600)
        {"heartbeats": [{"name": "hb3", "trigger": "manual", "agentName": "triage", "timeoutSeconds": 3}]},
        {"heartbeats": [{"name": "hb4", "trigger": "manual", "agentName": "triage", "timeoutSeconds": 3601}]},
        # trigger desconhecido
        {"heartbeats": [{"name": "hb5", "trigger": "cron", "agentName": "triage"}]},
    ],
)
def test_invalid_heartbeats_configs_are_rejected(tmp_path: Path, payload: dict):
    with pytest.raises(ValidationError):
        HeartbeatsConfig.model_validate(payload)


def test_run_evals_smoke_dry_run_outputs_valid_json(tmp_path: Path):
    report_path = tmp_path / "eval_report.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "factory.tools.run_evals",
            "--harness",
            "smoke",
            "--dry-run",
            "--output",
            str(report_path),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    raw = report_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    data = json.loads(raw.decode("utf-8"))
    assert data["status"] == "ok"
    assert data["harness"] == "smoke"
    assert data["dry_run"] is True
    assert data["failed"] == 0
    assert data["passed"] > 0
    assert len(data["combos"]) >= 4
    assert "generated_at" in data
