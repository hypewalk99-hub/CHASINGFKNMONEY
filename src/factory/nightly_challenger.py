"""Promoções noturnas verificadas, em uma branch e um worktree isolados."""

import argparse
import hashlib
import importlib
import json
import math
import os
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath

import yaml
from filelock import FileLock

from .guardrails import _has_injection
from .secrets_scanner import mask_secrets, scan_text

BRANCH = "auto/nightly-challenger"
MAX_PROMOTIONS = 6
MAX_FAILURES = 3


@dataclass(frozen=True)
class SkillProposal:
    skill_path: Path
    content: str


@dataclass(frozen=True)
class PromotionEvent:
    accepted: bool
    commit: str | None
    baseline: float | None
    candidate: float | None
    reason: str


@dataclass(frozen=True)
class NightlyResult:
    events: tuple[PromotionEvent, ...]
    promotions: int
    failures: int
    circuit_open: bool
    limit_reached: bool


def _git(repo: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False,
    )
    if check and result.returncode:
        raise RuntimeError(f"Git falhou: {mask_secrets(result.stderr.strip())}")
    return result.stdout


def _status(worktree: Path) -> list[str]:
    return [item for item in _git(worktree, "status", "--porcelain=v1", "-z",
                                   "--untracked-files=all").split("\0") if item]


def _skill_path(value: str | PurePath) -> Path:
    if not isinstance(value, (str, PurePath)):
        raise ValueError("A skill deve ter caminho relativo ao repositório.")
    raw = value.as_posix() if isinstance(value, PurePath) else value
    windows = PureWindowsPath(raw)
    if not raw or "\x00" in raw or "//" in raw or windows.drive or windows.root:
        raise ValueError("A skill deve ter caminho relativo ao repositório.")
    normalized = PurePosixPath(windows.as_posix())
    if normalized.is_absolute() or any(
        part in {"..", "."} or part.endswith((" ", ".")) or ":" in part
        or PureWindowsPath(part).drive or PureWindowsPath(part).root
        for part in normalized.parts
    ):
        raise ValueError("A skill deve ter caminho relativo ao repositório.")
    parts = [part.casefold() for part in normalized.parts]
    if (len(parts) < 2 or parts[-1] != "skill.md" or "sandbox" in parts
            or parts[:2] == ["tests", "holdout"]):
        raise ValueError("A proposta deve alterar apenas uma skill permitida.")
    return Path(*normalized.parts)


def _validate_skill(content: str) -> None:
    if not isinstance(content, str) or not content.strip() or content.startswith("\ufeff"):
        raise ValueError("A skill deve conter texto UTF-8 sem BOM.")
    content.encode("utf-8")
    if scan_text(content):
        raise ValueError("A proposta contém um segredo.")
    lines = content.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("A skill precisa de frontmatter YAML.")
    closing = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == "---"), None)
    if closing is None:
        raise ValueError("O frontmatter está incompleto.")
    try:
        metadata = yaml.safe_load("\n".join(lines[1:closing]))
    except yaml.YAMLError as error:
        raise ValueError("O frontmatter é inválido.") from error
    if (not isinstance(metadata, dict) or not isinstance(metadata.get("name"), str)
            or not metadata["name"].strip() or not isinstance(metadata.get("description"), str)
            or not metadata["description"].strip() or _has_injection(content)):
        raise ValueError("A skill não passou pela validação local.")


def _protected_snapshot(worktree: Path) -> dict[str, str]:
    result = {}
    for relative in (Path("AGENTS.md"), Path("src/factory/guardrails.py"), Path("src/factory/db.py"),
                     Path("tests/holdout")):
        path = worktree / relative
        if path.is_symlink() or path.is_junction():
            raise ValueError("Um caminho protegido é um link.")
        files = [path] if path.is_file() else sorted(p for p in path.rglob("*") if p.is_file()) if path.is_dir() else []
        for file in files:
            if file.is_symlink() or file.is_junction():
                raise ValueError("Um arquivo protegido é um link.")
            if "__pycache__" in file.parts or file.suffix == ".pyc":
                continue
            result[file.relative_to(worktree).as_posix()] = hashlib.sha256(file.read_bytes()).hexdigest()
    return result


def _check(worktree: Path, head: str, status: list[str], protected: dict[str, str]) -> None:
    if (_git(worktree, "symbolic-ref", "HEAD").strip() != f"refs/heads/{BRANCH}"
            or _git(worktree, "rev-parse", "HEAD").strip() != head
            or _status(worktree) != status or _protected_snapshot(worktree) != protected):
        raise RuntimeError("A validação modificou arquivos, branch ou testes protegidos.")


def _score(holdout: Callable[[Path], float], worktree: Path) -> float:
    value = holdout(worktree)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("Holdout deve retornar uma pontuação finita.")
    return float(value)


def _run_pytest(worktree: Path) -> bool:
    env = os.environ.copy()
    env.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    env["PYTHONPATH"] = str(worktree / "src") + os.pathsep + env.get("PYTHONPATH", "")
    try:
        result = subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=worktree,
                                env=env, capture_output=True, timeout=600, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _ast_passes(worktree: Path) -> bool:
    from .reviewer import scan_files

    tracked = _git(worktree, "ls-files", "-z", "--", "*.py").split("\0")
    paths = [worktree / item for item in tracked if item and not item.replace("\\", "/").startswith("tests/")]
    return not scan_files(paths)


def _report(sandbox: Path, event: PromotionEvent, skill: Path) -> None:
    report = sandbox / "relatorio_madrugada.md"
    if report.is_symlink() or report.is_junction():
        raise ValueError("O relatório não pode ser um link.")
    previous = report.read_text(encoding="utf-8") if report.exists() else "# Relatório da madrugada\n"
    line = (f"\n- `{event.commit}` — `{skill.as_posix()}`: "
            f"holdout {event.baseline} → {event.candidate}; pytest e AST aprovados.\n")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=sandbox,
                                         prefix=".relatorio-", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(previous + line)
        temporary.replace(report)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _passes_nightly_gates(
    *,
    baseline: float,
    candidate: float,
    original: str | None,
    proposed: str,
    min_delta: float,
    max_growth: float | None,
    min_overlap: float,
) -> str | None:
    if original is not None:
        if max_growth is not None and len(original) > 0:
            growth = (len(proposed) - len(original)) / len(original)
            if growth > max_growth:
                return "excesso de crescimento (bloat)"
        if min_overlap > 0.0:
            from .evolution import _keyword_overlap

            if _keyword_overlap(original, proposed) < min_overlap:
                return "perda de termos-chave (drift)"
    if min_delta > 0.0:
        if candidate < baseline + min_delta:
            return "ganho mínimo abaixo de min_delta"
    elif candidate <= baseline:
        return "holdout não superou o campeão"
    return None


def _record_nightly_failure(
    db_path: Path | None,
    skill_label: str,
    reason: str,
) -> None:
    if db_path is None:
        return
    safe_skill = mask_secrets(skill_label)
    safe_reason = mask_secrets(reason)
    if _has_injection(safe_skill) or _has_injection(safe_reason):
        return
    if "AST" in reason:
        rule = "Validar sintaxe AST e proibições do AGENTS.md antes de submeter proposta."
    elif "pytest" in reason:
        rule = "Executar suíte pytest completa e confirmar EXIT 0 antes da promoção."
    elif "bloat" in reason:
        rule = "Manter crescimento da skill dentro de max_growth (<= 25%)."
    elif "drift" in reason:
        rule = "Preservar termos-chave da skill original (min_overlap >= 80%)."
    else:
        rule = "Garantir melhoria real acima de min_delta na avaliação independente."
    try:
        record_durable_lesson(
            db_path,
            root_cause=f"Proposta em {safe_skill} reprovada no ciclo noturno: {safe_reason}",
            fix_applied="Proposta descartada e worktree restaurado antes do commit.",
            preventive_rule=rule,
            source="nightly_challenger",
        )
    except ValueError:
        return


def run_nightly(
    repo_path: Path, proposals: Iterable[SkillProposal], holdout: Callable[[Path], float], *,
    sandbox_root: Path | None = None, pytest_runner: Callable[[Path], bool] | None = None,
    db_path: Path | None = None,
    min_delta: float = 0.0,
    max_growth: float | None = None,
    min_overlap: float = 0.0,
) -> NightlyResult:
    """Promove imediatamente eventos aprovados; cada evento parte do campeão anterior.

    `pytest_runner` é ponto de injeção para testes; omitido, executa pytest real.
    O chamador é responsável pela independência e estabilidade do holdout.
    """
    repo = Path(repo_path).resolve()
    if Path(_git(repo, "rev-parse", "--show-toplevel").strip()).resolve() != repo:
        raise ValueError("repo_path deve ser a raiz de um repositório Git.")
    sandbox = Path(sandbox_root) if sandbox_root is not None else repo / "sandbox"
    if sandbox.is_symlink() or sandbox.is_junction() or sandbox.resolve() != (repo / "sandbox").resolve():
        raise ValueError("O worktree deve estar no sandbox do repositório.")
    sandbox.mkdir(parents=True, exist_ok=True)
    test = pytest_runner if pytest_runner is not None else _run_pytest
    outcomes: list[PromotionEvent] = []
    promotions = failures = consecutive = 0
    worktree = sandbox / f"nightly-{uuid.uuid4().hex}"
    with FileLock(str(sandbox / ".nightly.lock"), timeout=0):
        existing = subprocess.run(["git", "-C", str(repo), "show-ref", "--verify", "--quiet",
                                   f"refs/heads/{BRANCH}"], check=False).returncode == 0
        args = ["worktree", "add"]
        if not existing:
            args += ["-b", BRANCH]
        args += [str(worktree), BRANCH if existing else "HEAD"]
        _git(repo, *args)
        try:
            for proposal in proposals:
                if promotions >= MAX_PROMOTIONS or consecutive >= MAX_FAILURES:
                    break
                baseline = candidate = None
                skill = None
                path = None
                head = None
                protected = None
                original = None
                expected: list[str] = []
                applied = False
                try:
                    if not isinstance(proposal, SkillProposal):
                        raise ValueError("Evento de skill inválido.")
                    skill = _skill_path(proposal.skill_path)
                    _validate_skill(proposal.content)
                    path = worktree / skill
                    if (not path.resolve().is_relative_to(worktree.resolve()) or path.is_symlink()
                            or any(parent.is_symlink() or parent.is_junction()
                                   for parent in path.parents if parent != worktree and parent.is_relative_to(worktree))):
                        raise ValueError("A skill não pode sair do worktree nem usar links.")
                    head = _git(worktree, "rev-parse", "HEAD").strip()
                    protected = _protected_snapshot(worktree)
                    _check(worktree, head, [], protected)
                    baseline = _score(holdout, worktree)
                    _check(worktree, head, [], protected)
                    original = path.read_text(encoding="utf-8", newline="") if path.exists() else None
                    if original == proposal.content:
                        raise ValueError("A proposta não altera a skill.")
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(proposal.content, encoding="utf-8", newline="")
                    expected = [f" M {skill.as_posix()}" if original is not None else f"?? {skill.as_posix()}"]
                    applied = True
                    _check(worktree, head, expected, protected)
                    candidate = _score(holdout, worktree)
                    _check(worktree, head, expected, protected)
                    if path.is_symlink() or path.read_text(encoding="utf-8", newline="") != proposal.content:
                        raise RuntimeError("O holdout modificou a skill candidata.")
                    gate_failure = _passes_nightly_gates(
                        baseline=baseline,
                        candidate=candidate,
                        original=original,
                        proposed=proposal.content,
                        min_delta=min_delta,
                        max_growth=max_growth,
                        min_overlap=min_overlap,
                    )
                    if gate_failure is not None:
                        reason = gate_failure
                    elif not _ast_passes(worktree):
                        reason = "AST reprovou"
                    elif test(worktree) is not True:
                        reason = "pytest reprovou"
                    else:
                        reason = "aprovado"
                    _check(worktree, head, expected, protected)
                    if path.is_symlink() or path.read_text(encoding="utf-8", newline="") != proposal.content:
                        raise RuntimeError("A validação modificou a skill candidata.")
                    if reason != "aprovado":
                        raise ValueError(reason)
                    _git(worktree, "add", "--", skill.as_posix())
                    if _status(worktree) != [f"{'A' if original is None else 'M'}  {skill.as_posix()}"]:
                        raise RuntimeError("A proposta contém alterações adicionais.")
                    if scan_text(_git(worktree, "show", f":{skill.as_posix()}")):
                        _git(worktree, "restore", "--staged", "--", skill.as_posix())
                        raise ValueError("O conteúdo preparado para commit contém um segredo.")
                    _git(worktree, "-c", "user.name=Factory", "-c", "user.email=factory@localhost",
                         "commit", "-m", f"Evolui skill {skill.parent.name}")
                    commit = _git(worktree, "rev-parse", "HEAD").strip()
                    if (_git(worktree, "rev-parse", "HEAD^").strip() != head
                            or _git(worktree, "symbolic-ref", "HEAD").strip() != f"refs/heads/{BRANCH}"
                            or _status(worktree) or _protected_snapshot(worktree) != protected):
                        raise RuntimeError("O commit não preservou as restrições de promoção.")
                    event = PromotionEvent(True, commit, baseline, candidate, reason)
                    _report(sandbox, event, skill)
                    outcomes.append(event)
                    promotions += 1
                    consecutive = 0
                except (ValueError, UnicodeError) as error:
                    if head is not None and protected is not None:
                        _check(worktree, head, expected if applied else [], protected)
                        if applied:
                            if path.is_symlink() or path.read_text(encoding="utf-8", newline="") != proposal.content:
                                raise RuntimeError("A validação modificou a skill candidata.") from error
                            if original is None:
                                path.unlink()
                            else:
                                path.write_text(original, encoding="utf-8", newline="")
                            _check(worktree, head, [], protected)
                    _record_nightly_failure(
                        db_path,
                        skill.as_posix() if skill is not None else str(getattr(proposal, "skill_path", "unknown")),
                        str(error),
                    )
                    outcomes.append(PromotionEvent(False, None, baseline, candidate, str(error)))
                    failures += 1
                    consecutive += 1
        finally:
            _git(repo, "worktree", "remove", "--force", str(worktree))
    return NightlyResult(tuple(outcomes), promotions, failures,
                         consecutive >= MAX_FAILURES, promotions >= MAX_PROMOTIONS)


def main() -> None:
    """Recebe eventos JSON locais e um holdout explicitamente escolhido pelo operador."""
    parser = argparse.ArgumentParser(description="Promove eventos de skill no challenger noturno.")
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--events", type=Path, required=True,
                        help="JSON com lista de objetos skill_path e content.")
    parser.add_argument("--holdout", required=True, help="Função independente modulo:funcao.")
    args = parser.parse_args()
    module, separator, name = args.holdout.partition(":")
    if not separator or not module or not name:
        parser.error("--holdout deve ter o formato modulo:funcao.")
    evaluate = getattr(importlib.import_module(module), name)
    if not callable(evaluate):
        parser.error("--holdout deve identificar uma função.")
    payload = json.loads(args.events.read_text(encoding="utf-8"))
    if not isinstance(payload, list) or any(
        not isinstance(item, dict) or set(item) != {"skill_path", "content"}
        or not isinstance(item["skill_path"], str) or not isinstance(item["content"], str)
        for item in payload
    ):
        parser.error("--events deve conter uma lista de objetos skill_path e content.")
    proposals = (SkillProposal(Path(item["skill_path"]), item["content"]) for item in payload)
    result = run_nightly(args.repo, proposals, evaluate)
    print(json.dumps(asdict(result), ensure_ascii=False))
    raise SystemExit(int(result.failures > 0))


@dataclass(frozen=True)
class DurableLesson:
    """Lição durável extraída de correção de bug ou falha de teste."""

    dedupe_key: str
    root_cause: str
    fix_applied: str
    preventive_rule: str
    source: str = "nightly"
    created_at: str = ""


def record_durable_lesson(
    db_path: Path,
    *,
    root_cause: str,
    fix_applied: str,
    preventive_rule: str,
    source: str = "nightly",
    dedupe_key: str | None = None,
    app_name: str = "factory_app",
    user_id: str = "local",
) -> bool:
    """Grava lição durável com idempotência por `dedupe_key` e indexa na memória FTS5."""
    import sqlite3
    from contextlib import closing
    from datetime import datetime, timezone
    from google.genai import types
    from .db import SQLITE_TIMEOUT
    from .memory import _SCHEMA as _MEMORY_SCHEMA

    for field_val in (root_cause, fix_applied, preventive_rule):
        if not isinstance(field_val, str) or not field_val.strip():
            raise ValueError("root_cause, fix_applied e preventive_rule são obrigatórios.")
        if scan_text(field_val):
            raise ValueError("Lição durável contém segredo e foi bloqueada.")
        if _has_injection(field_val):
            raise ValueError("Lição durável bloqueada por guardrail de injeção.")

    key = dedupe_key or hashlib.sha256(
        f"{root_cause.strip().casefold()}|{fix_applied.strip().casefold()}|{preventive_rule.strip().casefold()}".encode("utf-8")
    ).hexdigest()
    created_at = datetime.now(timezone.utc).isoformat()
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(f"PRAGMA busy_timeout={int(SQLITE_TIMEOUT * 1000)}")
        conn.executescript(_MEMORY_SCHEMA)
        conn.execute(
            """CREATE TABLE IF NOT EXISTS durable_lessons (
                id INTEGER PRIMARY KEY,
                dedupe_key TEXT NOT NULL UNIQUE,
                root_cause TEXT NOT NULL,
                fix_applied TEXT NOT NULL,
                preventive_rule TEXT NOT NULL,
                source TEXT NOT NULL,
                created_at TEXT NOT NULL
            )"""
        )
        cur = conn.execute(
            """INSERT OR IGNORE INTO durable_lessons
               (dedupe_key, root_cause, fix_applied, preventive_rule, source, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (key, root_cause.strip(), fix_applied.strip(), preventive_rule.strip(), source, created_at),
        )
        inserted = cur.rowcount == 1
        if inserted:
            body = (
                f"[lesson:{source}] causa={root_cause.strip()} | "
                f"correcao={fix_applied.strip()} | regra={preventive_rule.strip()}"
            )
            content_json = types.Content(
                role="model",
                parts=[types.Part(text=body)],
            ).model_dump_json()
            conn.execute(
                """INSERT OR IGNORE INTO factory_memories
                   (app_name, user_id, session_id, event_id, author, timestamp, content_json, body)
                   VALUES (?, ?, 'durable-lessons', ?, 'nightly_challenger', ?, ?, ?)""",
                (app_name, user_id, f"lesson-{key[:24]}", created_at, content_json, body),
            )
    return inserted


if __name__ == "__main__":
    main()
