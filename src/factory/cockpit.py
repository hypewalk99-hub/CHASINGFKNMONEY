"""Cockpit 0-LLM da Holding: consolida estado local, WinSW, SQLite WAL e GitHub em 1 chamada."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

from .agent_factory import list_agent_proposals
from .db import SQLITE_TIMEOUT
from .telemetry_budget import get_office_activity

SERVICES = (
    "LiteLlmProxy",
    "ChasingFknMoneyFactory",
    "ChasingFknMoneyScheduler",
    "ChasingFknMoneyEstudioso",
    "ChasingFknMoneyPanel",
)


def _gh_executable() -> str:
    found = shutil.which("gh")
    if found:
        return found
    fallback = Path(r"C:\Program Files\GitHub CLI\gh.exe")
    return str(fallback) if fallback.is_file() else "gh"


def _run_ro(cmd: list[str], cwd: Path, *, timeout: float = 8.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return proc.returncode, (proc.stdout or proc.stderr).strip()
    except (OSError, subprocess.SubprocessError) as err:
        return 1, type(err).__name__


def _db_summary(db_path: Path) -> dict[str, Any]:
    if not db_path.exists():
        return {"exists": False, "recent_scheduler_jobs": [], "recent_radar_notes": []}

    out: dict[str, Any] = {
        "exists": True, "tables": {}, "recent_scheduler_jobs": [], "recent_radar_notes": [],
    }
    with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn:
        conn.row_factory = sqlite3.Row
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        for table in ("task_runs", "scheduler_jobs", "lab_rounds", "radar_notes", "radar_study_notes", "study_notes", "agent_proposals"):
            if table in tables:
                out["tables"][table] = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        if "scheduler_jobs" in tables:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(scheduler_jobs)")}
            skill = "skill_path" if "skill_path" in columns else "NULL AS skill_path"
            out["recent_scheduler_jobs"] = [
                dict(row) for row in conn.execute(
                    f"SELECT {skill}, state, baseline, candidate FROM scheduler_jobs ORDER BY rowid DESC LIMIT 5"
                )
            ]
        radar_table = "radar_notes" if "radar_notes" in tables else "radar_study_notes"
        if radar_table in tables:
            out["recent_radar_notes"] = [
                dict(row) for row in conn.execute(
                    f"""SELECT target_partner, substr(hypothesis, 1, 180) AS hypothesis, created_at
                        FROM {radar_table} ORDER BY created_at DESC, id DESC LIMIT 5"""
                )
            ]
    return out


def _winsw_errors(office_root: Path) -> dict[str, str]:
    logs_dir = office_root / "deploy" / "winsw"
    errors: dict[str, str] = {}
    if not logs_dir.is_dir():
        return errors
    for err_file in sorted(logs_dir.glob("*.err.log")):
        if err_file.stat().st_size > 0:
            lines = [
                line
                for line in err_file.read_text(encoding="utf-8", errors="replace").splitlines()
                if line.strip() and not re.match(r"^\s*INFO:", line)
            ]
            if lines:
                errors[err_file.name] = " | ".join(lines[-3:])
    return errors


def _open_roadmap_items(office_root: Path, limit: int = 5) -> list[str]:
    roadmap = office_root / "ROADMAP.md"
    if not roadmap.is_file():
        return []
    items: list[str] = []
    for line in roadmap.read_text(encoding="utf-8", errors="replace").splitlines():
        if re.match(r"^\s*-\s*\[\s\]\s+", line):
            items.append(line.strip())
            if len(items) >= limit:
                break
    return items


def collect_status(
    db_path: Path = Path("factory.db"),
    office_root: Path = Path.cwd(),
    *,
    include_github: bool = True,
) -> dict[str, Any]:
    """Coleta estado completo da Holding sem chamar nenhum modelo LLM."""
    office_root = Path(office_root).resolve()
    db_path = Path(db_path)
    if not db_path.is_absolute():
        db_path = office_root / db_path

    _, git_status = _run_ro(["git", "status", "-sb"], office_root)
    _, git_head = _run_ro(["git", "rev-parse", "--short", "HEAD"], office_root)

    prs: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    if include_github:
        gh = _gh_executable()
        rc_pr, out_pr = _run_ro(
            [gh, "pr", "list", "--state", "open", "--limit", "5", "--json", "number,title,headRefName,url"],
            office_root,
        )
        if rc_pr == 0 and out_pr.startswith("["):
            prs = json.loads(out_pr)
        rc_is, out_is = _run_ro(
            [gh, "issue", "list", "--state", "open", "--limit", "5", "--json", "number,title,url"],
            office_root,
        )
        if rc_is == 0 and out_is.startswith("["):
            issues = json.loads(out_is)

    return {
        "office_root": str(office_root),
        "git": {"status": git_status, "head": git_head},
        "db": _db_summary(db_path),
        "specialists": get_office_activity(db_path),
        "agent_proposals": list_agent_proposals(db_path, status="pending"),
        "winsw_errors": _winsw_errors(office_root),
        "github": {"open_prs": prs, "open_issues": issues},
        "roadmap_open": _open_roadmap_items(office_root),
    }


def format_status_md(status: dict[str, Any]) -> str:
    git_info = status.get("git", {})
    db_tables = status.get("db", {}).get("tables", {})
    gh = status.get("github", {})
    lines = [
        f"# Cockpit da Holding (`{git_info.get('head', '?')}`)",
        f"- **Git:** `{git_info.get('status', '').splitlines()[0] if git_info.get('status') else 'desconhecido'}`",
        f"- **SQLite (`factory.db`):** "
        + (", ".join(f"{k}={v}" for k, v in db_tables.items()) or "sem tabelas"),
        f"- **GitHub:** {len(gh.get('open_prs', []))} PR(s) aberto(s) | {len(gh.get('open_issues', []))} Issue(s) aberta(s)",
        f"- **Propostas de novos agentes pendentes:** {len(status.get('agent_proposals', []))}",
    ]
    if status.get("winsw_errors"):
        lines.append("- **Alertas WinSW (`.err.log`):** " + ", ".join(status["winsw_errors"].keys()))
    if status.get("roadmap_open"):
        lines.append("- **Próximo item `ROADMAP.md`:** " + status["roadmap_open"][0])
    return "\n".join(lines)


def build_gemini_handoff(status: dict[str, Any], output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    content = (
        format_status_md(status)
        + "\n\n## Erros recentes WinSW\n"
        + (json.dumps(status.get("winsw_errors", {}), ensure_ascii=False, indent=2) or "{}")
        + "\n"
    )
    output_path.write_text(content, encoding="utf-8", newline="\n")
    return output_path


def build_codex_briefing(task: str) -> str:
    return (
        f"## Tarefa para Codex Cloud\n\n{task.strip()}\n\n"
        "### Regras obrigatórias (`AGENTS.md`)\n"
        "- Trabalhar em branch `feat/*` e abrir PR para `main`.\n"
        "- Python 3.13 UTF-8 sem BOM, PowerShell `;`, zero CUDA.\n"
        "- Google ADK 2.15.1 (`Workflow`, `@node`, `ctx.run_node`, `yield`), SQLite WAL.\n"
        "- Prova obrigatória: `pytest -q --tb=short` com `EXIT 0`.\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Cockpit 0-LLM da Holding.")
    sub = parser.add_subparsers(dest="command", required=True)

    st = sub.add_parser("status", help="Resumo consolidado da Holding.")
    st.add_argument("--db", type=Path, default=Path("factory.db"))
    st.add_argument("--format", choices=("md", "json"), default="md")
    st.add_argument("--no-github", action="store_true")

    ho = sub.add_parser("handoff", help="Gera handoff enxuto para Gemini Web ou Codex.")
    ho.add_argument("--target", choices=("gemini", "codex"), required=True)
    ho.add_argument("--task", default="")
    ho.add_argument("--db", type=Path, default=Path("factory.db"))
    ho.add_argument("--create-issue", action="store_true")

    args = parser.parse_args()
    if args.command == "status":
        status = collect_status(args.db, include_github=not args.no_github)
        if args.format == "json":
            print(json.dumps(status, ensure_ascii=False, indent=2))
        else:
            print(format_status_md(status))
    elif args.command == "handoff":
        if args.target == "gemini":
            status = collect_status(args.db, include_github=True)
            path = build_gemini_handoff(status, Path("sandbox") / "handoff_gemini.md")
            print(json.dumps({"handoff_file": str(path)}))
        else:
            if not args.task.strip():
                parser.error("--task é obrigatório para --target codex.")
            brief = build_codex_briefing(args.task)
            if args.create_issue:
                gh = _gh_executable()
                rc, out = _run_ro(
                    [gh, "issue", "create", "--title", args.task.strip()[:80], "--body", brief],
                    Path.cwd(),
                    timeout=20.0,
                )
                if rc != 0:
                    print(json.dumps({"error": out}), file=sys.stderr)
                    raise SystemExit(1)
                print(json.dumps({"issue_url": out}))
            else:
                print(brief)


if __name__ == "__main__":
    main()
