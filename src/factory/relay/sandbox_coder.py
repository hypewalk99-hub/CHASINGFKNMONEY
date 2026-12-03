"""Helpers de sandbox Git, parsing de bundles do Coder e verificação pytest."""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ..benchmark_eval import _check_agents_md_ast, _extract_code_block, _extract_json_object
from ..reviewer import scan_source
from ..secrets_scanner import mask_secrets, scan_paths
from ..state_gates import ReviewFreeze

_WINDOWS_RESERVED_STEMS = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})
_PROTECTED_MODULE_STEMS = frozenset({"agents", "guardrails", "db", "test_candidate"})


def _safe_module_slug(raw: str, fallback: str = "relay_solution") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", (raw or "").strip().lower()).strip("_")
    if cleaned.endswith("_py"):
        cleaned = cleaned[:-3]
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"mod_{cleaned}" if cleaned else fallback
    cleaned = cleaned[:40].strip("_") or fallback
    if cleaned in _WINDOWS_RESERVED_STEMS or cleaned in _PROTECTED_MODULE_STEMS:
        return fallback
    return cleaned


def _git_sandbox(repo: Path, *args: str) -> str:
    env = os.environ.copy()
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
    )
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=20,
        check=False,
    )
    if proc.returncode:
        raise RuntimeError(f"Git no sandbox falhou: {mask_secrets(proc.stderr.strip())}")
    return proc.stdout.strip()


def _ensure_sandbox_project(sandbox_root: Path, ticket_id: str, title: str) -> Path:
    root = sandbox_root.resolve()
    if root.is_symlink() or root.is_junction() or root.name.casefold() != "sandbox":
        raise ValueError("sandbox_root inválido para o relay.")
    work_root = root / "relay_work"
    work_root.mkdir(parents=True, exist_ok=True)
    if work_root.is_symlink() or work_root.is_junction():
        raise ValueError("relay_work não pode ser um link.")
    safe_id = re.sub(r"[^a-zA-Z0-9_-]+", "-", ticket_id).strip("-")[:48] or "ticket"
    project = (work_root / safe_id).resolve()
    if not project.is_relative_to(root) or project.is_symlink() or project.is_junction():
        raise ValueError("Projeto do ticket deve permanecer dentro de sandbox/.")
    project.mkdir(parents=True, exist_ok=True)
    if not (project / ".git").is_dir():
        _git_sandbox(project, "init")
        _git_sandbox(project, "config", "user.name", "Factory Relay")
        _git_sandbox(project, "config", "user.email", "factory@localhost")
        readme = project / "README.md"
        readme.write_text(f"# {title}\n\nTicket: {ticket_id}\n", encoding="utf-8", newline="\n")
        _git_sandbox(project, "add", "README.md")
        _git_sandbox(project, "commit", "-m", "Baseline inicial do ticket no sandbox")
    branch_name = f"feat/{safe_id}"
    current_branch = _git_sandbox(project, "branch", "--show-current")
    if current_branch != branch_name:
        exists = subprocess.run(
            ["git", "-C", str(project), "show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"],
            capture_output=True,
            check=False,
        ).returncode == 0
        if exists:
            _git_sandbox(project, "switch", branch_name)
        else:
            _git_sandbox(project, "switch", "--create", branch_name)
    return project


def _extract_json_string_field(raw: str, key: str) -> str | None:
    """Extrai campo string de JSON mesmo se o payload estiver truncado ao final."""
    match = re.search(rf'"{re.escape(key)}"\s*:\s*"', raw)
    if match is None:
        return None
    pos = match.end()
    chars: list[str] = []
    escapes = {
        '"': '"',
        "\\": "\\",
        "/": "/",
        "b": "\b",
        "f": "\f",
        "n": "\n",
        "r": "\r",
        "t": "\t",
    }
    length = len(raw)
    while pos < length:
        ch = raw[pos]
        if ch == '"':
            break
        if ch == "\\":
            pos += 1
            if pos >= length:
                break
            esc = raw[pos]
            if esc == "u" and pos + 4 < length:
                hex_part = raw[pos + 1: pos + 5]
                try:
                    chars.append(chr(int(hex_part, 16)))
                    pos += 5
                    continue
                except ValueError:
                    pass
            chars.append(escapes.get(esc, esc))
            pos += 1
            continue
        chars.append(ch)
        pos += 1
    result = "".join(chars)
    return result if result.strip() else None


def _unescape_literal_python(text: str) -> str:
    cleaned = text.strip()
    if not cleaned or "\n" in cleaned or "\\n" not in cleaned:
        return cleaned
    candidate = (
        cleaned.replace("\\r\\n", "\n")
        .replace("\\n", "\n")
        .replace("\\t", "\t")
        .replace('\\"', '"')
    )
    try:
        ast.parse(candidate)
        return candidate
    except SyntaxError:
        return cleaned


def _default_smoke_test(module_name: str) -> str:
    return (
        f"import {module_name}\n\n"
        f"def test_module_imports():\n"
        f"    assert {module_name} is not None\n"
    )


def _salvage_truncated_tests(test_code: str, module_name: str) -> str:
    cleaned = _unescape_literal_python(test_code)
    if not cleaned:
        return _default_smoke_test(module_name)
    try:
        tree = ast.parse(cleaned)
        if any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) for node in tree.body):
            return cleaned + "\n"
    except SyntaxError:
        pass
    lines = cleaned.splitlines()
    for end in range(len(lines) - 1, 0, -1):
        prefix = "\n".join(lines[:end]).rstrip()
        if not prefix:
            continue
        try:
            tree = ast.parse(prefix)
        except SyntaxError:
            continue
        if any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")
            for node in tree.body
        ):
            return prefix + "\n"
    return _default_smoke_test(module_name)


def _parse_coder_bundle(raw: str, default_module: str) -> tuple[str, str, str]:
    obj = _extract_json_object(raw)
    if isinstance(obj, dict) and isinstance(obj.get("code"), str) and obj["code"].strip():
        module_name = _safe_module_slug(str(obj.get("module_name") or obj.get("filename") or default_module), default_module)
        code = _unescape_literal_python(obj["code"]) + "\n"
        test_code = _salvage_truncated_tests(str(obj.get("test_code") or ""), module_name)
        return module_name, code, test_code

    partial_code = _extract_json_string_field(raw, "code")
    if partial_code is not None:
        raw_mod = _extract_json_string_field(raw, "module_name") or _extract_json_string_field(raw, "filename") or default_module
        module_name = _safe_module_slug(raw_mod, default_module)
        code = _unescape_literal_python(partial_code) + "\n"
        partial_tests = _extract_json_string_field(raw, "test_code") or ""
        test_code = _salvage_truncated_tests(partial_tests, module_name)
        return module_name, code, test_code

    blocks = re.findall(r"```(?:python)?\s*\n(.*?)```", raw, re.DOTALL | re.IGNORECASE)
    if len(blocks) >= 2:
        return default_module, _unescape_literal_python(blocks[0]) + "\n", _salvage_truncated_tests(blocks[1], default_module)
    code = _unescape_literal_python(_extract_code_block(raw, "python")) + "\n"
    return default_module, code, _default_smoke_test(default_module)


def _run_sandbox_verification(project_dir: Path, module_file: Path, test_file: Path) -> tuple[bool, str]:
    env = {
        k: os.environ[k]
        for k in ("PATH", "SYSTEMROOT", "WINDIR", "TMP", "TEMP")
        if k in os.environ
    }
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(project_dir)
    for target in (module_file, test_file):
        compiled = subprocess.run(
            [sys.executable, "-m", "py_compile", str(target)],
            cwd=project_dir,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
        if compiled.returncode != 0:
            detail = (compiled.stderr or compiled.stdout).strip()[:400]
            return False, f"py_compile falhou em {target.name}: {detail}"

    with tempfile.TemporaryDirectory(prefix="relay-pytest-") as tmp_base:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                "-W",
                "ignore",
                "--tb=line",
                f"--basetemp={Path(tmp_base) / 'tmp'}",
                test_file.name,
            ],
            cwd=project_dir,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    if proc.returncode == 0:
        summary = (proc.stdout or "pytest EXIT 0").strip().splitlines()[-1]
        return True, f"pytest EXIT 0 ({summary})"
    lines = [line.strip() for line in (proc.stdout + "\n" + proc.stderr).splitlines() if line.strip()]
    return False, " | ".join(lines[:5])[:500]


def _commit_sandbox_files(project_dir: Path, rel_files: Sequence[str], ticket_id: str) -> str:
    _git_sandbox(project_dir, "add", "--", *rel_files)
    status_out = _git_sandbox(project_dir, "status", "--short")
    if status_out:
        _git_sandbox(project_dir, "commit", "-m", f"Entrega validada {ticket_id}")
    return _git_sandbox(project_dir, "rev-parse", "HEAD")


def _verify_sandbox_candidate_sync(
    project_dir: Path,
    module_file: Path,
    test_file: Path,
    code: str,
    test_code: str,
) -> tuple[list[str], list[str], list[Any], bool, str]:
    with ReviewFreeze(project_dir, (module_file.name, test_file.name)):
        ast_violations = _check_agents_md_ast(code)
        scan_findings = [
            f"{f.filename}:{f.line} {f.code}: {f.message}"
            for f in (scan_source(code, module_file.name) + scan_source(test_code, test_file.name))
            if f.code != "windows_absolute_path"
        ]
        secret_findings = scan_paths((module_file, test_file))
        pytest_ok, pytest_detail = _run_sandbox_verification(project_dir, module_file, test_file)
    return ast_violations, scan_findings, secret_findings, pytest_ok, pytest_detail


def _write_and_verify_sandbox(
    project_dir: Path,
    module_name: str,
    code: str,
    test_code: str,
) -> tuple[Path, Path, bool, str]:
    module_file = (project_dir / f"{module_name}.py").resolve()
    test_file = (project_dir / f"test_{module_name}.py").resolve()
    if not module_file.is_relative_to(project_dir) or not test_file.is_relative_to(project_dir):
        raise ValueError("Arquivos do Coder devem permanecer dentro do sandbox.")
    module_file.write_text(code, encoding="utf-8", newline="\n")
    test_file.write_text(test_code, encoding="utf-8", newline="\n")
    pytest_ok, pytest_detail = _run_sandbox_verification(project_dir, module_file, test_file)
    return module_file, test_file, pytest_ok, pytest_detail
