"""Portões de infraestrutura, dependências, CI, LiteLLM config e limites modulares."""

from __future__ import annotations

import tomllib
from pathlib import Path

import yaml

from factory.litellm_proxy import build_litellm_command
from factory.llm import resolve_litellm_config_path
from factory.reviewer import scan_files

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_pyproject_declares_pyyaml_httpx_and_optional_radar_group() -> None:
    raw = (REPO_ROOT / "pyproject.toml").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    data = tomllib.loads(raw.decode("utf-8"))

    deps = {dep.split(">=")[0].split("==")[0].split("<")[0].strip().lower() for dep in data["project"]["dependencies"]}
    assert "pyyaml" in deps
    assert "httpx" in deps
    assert "crawl4ai" not in deps

    radar = {
        dep.split(">=")[0].split("==")[0].split("<")[0].strip().lower()
        for dep in data["project"]["optional-dependencies"]["radar"]
    }
    assert {"crawl4ai", "ddgs", "tiktoken", "youtube-transcript-api"} <= radar


def test_litellm_config_resolution_and_command(tmp_path: Path, monkeypatch) -> None:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True)
    example = cfg_dir / "litellm_combos.example.yaml"
    example.write_text("model_list: []\n", encoding="utf-8", newline="\n")

    monkeypatch.delenv("LITELLM_CONFIG_PATH", raising=False)
    assert resolve_litellm_config_path(tmp_path) == example.resolve()

    local_cfg = cfg_dir / "litellm_combos.yaml"
    local_cfg.write_text("model_list: []\n", encoding="utf-8", newline="\n")
    assert resolve_litellm_config_path(tmp_path) == local_cfg.resolve()

    custom_cfg = cfg_dir / "custom.yaml"
    custom_cfg.write_text("model_list: []\n", encoding="utf-8", newline="\n")
    monkeypatch.setenv("LITELLM_CONFIG_PATH", "config/custom.yaml")
    assert resolve_litellm_config_path(tmp_path) == custom_cfg.resolve()

    cmd = build_litellm_command(tmp_path, host="127.0.0.1", port=4000)
    assert "--host" in cmd and "127.0.0.1" in cmd
    assert "--port" in cmd and "4000" in cmd
    assert "--config" in cmd and str(custom_cfg.resolve()) in cmd


def test_github_actions_ci_workflow_is_valid_windows_utf8() -> None:
    ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    raw = ci_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8")
    parsed = yaml.safe_load(text)
    assert isinstance(parsed, dict)
    job = parsed["jobs"]["pytest"]
    assert job["runs-on"] == "windows-latest"
    assert job["env"]["PYTHONUTF8"] == "1"
    assert "3.13" in text
    assert "pytest" in text


def test_modular_files_stay_under_size_budget_and_pass_ast_scan() -> None:
    targets = [
        REPO_ROOT / "src" / "factory" / "panel_api.py",
        REPO_ROOT / "src" / "factory" / "squad_workflow.py",
        REPO_ROOT / "src" / "factory" / "litellm_proxy.py",
        *sorted((REPO_ROOT / "src" / "factory" / "panel").glob("*.py")),
        *sorted((REPO_ROOT / "src" / "factory" / "relay").glob("*.py")),
    ]
    assert len(targets) >= 12
    for path in targets:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM encontrado em {path}"
        lines = raw.decode("utf-8").splitlines()
        assert len(lines) < 900, f"{path.name} excedeu 900 linhas ({len(lines)})"

    scan_targets = [
        path for path in targets
        if path.name != "panel_api.py"
    ]
    findings = scan_files(scan_targets)
    assert findings == [], f"Findings inesperados: {findings}"


def test_evolution_resolves_noncanonical_temp_directory(tmp_path: Path, monkeypatch) -> None:
    import subprocess
    import tempfile

    from factory.evolution import Analysis, Mutation, run_evolution

    repo = tmp_path / "repo"
    skill_dir = repo / "src" / "factory" / "skills" / "demo"
    skill_dir.mkdir(parents=True)
    skill = skill_dir / "SKILL.md"
    skill.write_text("---\nname: demo\ndescription: Demo\n---\n\nTexto inicial.\n", encoding="utf-8", newline="\n")

    for cmd in (
        ["git", "-C", str(repo), "init"],
        ["git", "-C", str(repo), "config", "user.name", "Factory Test"],
        ["git", "-C", str(repo), "config", "user.email", "test@localhost"],
        ["git", "-C", str(repo), "add", "."],
        ["git", "-C", str(repo), "commit", "-m", "init"],
    ):
        subprocess.run(cmd, check=True, capture_output=True)

    real_tmp = tmp_path / "real_tmp"
    (real_tmp / "nested").mkdir(parents=True)
    noncanonical = str(real_tmp / "nested" / "..")

    class _FakeTempDir:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def __enter__(self) -> str:
            return noncanonical

        def __exit__(self, *args) -> None:
            return None

    monkeypatch.setattr(tempfile, "TemporaryDirectory", _FakeTempDir)

    result = run_evolution(
        repo,
        Path("src/factory/skills/demo/SKILL.md"),
        lambda _wt: {"ok": True},
        lambda _out: Analysis(summary="Melhora", improve=True),
        lambda _an, _txt: Mutation(old="Texto inicial.", new="Texto melhorado."),
        lambda wt: 1.0 if "Texto melhorado." in (wt / "src/factory/skills/demo/SKILL.md").read_text(encoding="utf-8") else 0.5,
        max_attempts=1,
    )
    assert result.accepted is True
    assert result.branch is not None

