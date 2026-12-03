"""Rotas e consultas do catálogo de skills e da memória SQLite FTS."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Query

from ..benchmark_eval import parse_skill_document
from ..secrets_scanner import mask_secrets
from .common import ApiError, _agent_name, _iso_time, _read_db, _tables
from .workspace import _workspace_path

_SKILL_ROOTS = {
    "agents": Path(".agents/skills"),
    "factory": Path("src/factory/skills"),
}
_MEMORY_FILE = re.compile(r"notes/([1-9][0-9]{0,18})\.md")


def _catalog_path(root: Path, relative: Path) -> Path | None:
    try:
        return _workspace_path(root, relative.as_posix())
    except ApiError as error:
        if error.status_code in {400, 403, 404}:
            return None
        raise


def _skill_item(root: Path, source: str, relative: Path, metadata: dict) -> dict:
    name = metadata.get("name")
    description = metadata.get("description")
    has_references = metadata.get("hasReferences")
    if not isinstance(has_references, bool):
        references = _catalog_path(root, relative.parent / "references")
        has_references = references is not None and references.is_dir()
    return {
        "name": name if isinstance(name, str) and name.strip() else relative.parent.name,
        "source": source,
        "path": relative.as_posix(),
        "description": description if isinstance(description, str) else "",
        "hasReferences": has_references,
    }


def _indexed_agent_skills(root: Path, relative: Path) -> list[dict] | None:
    index = _catalog_path(root, relative / "index.json")
    if index is None or not index.is_file():
        return None
    try:
        data = json.loads(index.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    entries = data.get("skills") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        return None
    items = []
    for metadata in entries:
        if not isinstance(metadata, dict):
            continue
        path = metadata.get("path")
        name = metadata.get("name")
        if not isinstance(path, str):
            if not isinstance(name, str) or not name:
                continue
            path = f"{name}/SKILL.md"
        entry = Path(path.replace("\\", "/"))
        if not entry.is_relative_to(relative):
            entry = relative / entry
        if not entry.is_relative_to(relative):
            continue
        parts = entry.relative_to(relative).parts
        if len(parts) != 2 or parts[0].startswith(".") or parts[1] != "SKILL.md":
            continue
        skill = _catalog_path(root, entry)
        if skill is not None and skill.is_file():
            if not isinstance(metadata.get("description"), str):
                try:
                    _, frontmatter, _ = parse_skill_document(skill)
                except UnicodeDecodeError:
                    continue
                metadata = {**frontmatter, **metadata}
            items.append(_skill_item(root, "agents", entry, metadata))
    return items


def _list_skills(root: Path, source: str | None = None) -> list[dict]:
    items = []
    factory_by_name: dict[str, dict] = {}
    for origin, relative in _SKILL_ROOTS.items():
        if source is not None and source != origin:
            continue
        if origin == "agents":
            indexed = _indexed_agent_skills(root, relative)
            if indexed is not None:
                items.extend(indexed)
                continue
        folder = _catalog_path(root, relative)
        if folder is None or not folder.is_dir():
            continue
        for entry in folder.iterdir():
            if entry.name.startswith("."):
                continue
            skill_path = relative / entry.name / "SKILL.md"
            skill = _catalog_path(root, skill_path)
            if skill is not None and skill.is_file():
                try:
                    _, metadata, _ = parse_skill_document(skill)
                except UnicodeDecodeError:
                    continue
                built = _skill_item(root, origin, skill_path, metadata)
                if origin == "factory":
                    factory_by_name[built["name"].casefold()] = built
                else:
                    items.append(built)
    if source in {None, "factory"}:
        ov_rel = Path("sandbox/self_build_overlay/skills")
        ov_folder = _catalog_path(root, ov_rel)
        if ov_folder is not None and ov_folder.is_dir():
            for entry in ov_folder.iterdir():
                if entry.name.startswith("."):
                    continue
                skill_path = ov_rel / entry.name / "SKILL.md"
                skill = _catalog_path(root, skill_path)
                if skill is not None and skill.is_file():
                    try:
                        _, metadata, _ = parse_skill_document(skill)
                    except UnicodeDecodeError:
                        continue
                    built = _skill_item(root, "factory", skill_path, metadata)
                    factory_by_name[built["name"].casefold()] = built
        items.extend(factory_by_name.values())
    return sorted(items, key=lambda item: (item["name"].casefold(), item["source"], item["path"]))


def _skill_files(root: Path, skill_dir: Path) -> list[str]:
    files = []
    for folder, subdirs, filenames in skill_dir.walk():
        subdirs[:] = [
            name
            for name in subdirs
            if _catalog_path(root, (folder / name).relative_to(root)) is not None
        ]
        for name in filenames:
            path = folder / name
            safe_file = _catalog_path(root, path.relative_to(root))
            if safe_file is not None and safe_file.is_file():
                files.append(path.relative_to(skill_dir).as_posix())
    return sorted(files)


@contextmanager
def _memory_database(db_path: Path) -> Iterator[sqlite3.Connection | None]:
    if not db_path.is_file():
        yield None
        return
    with _read_db(db_path) as db:
        db.execute("BEGIN")
        yield db if "factory_memories" in _tables(db) else None


def _memory_count(db_path: Path) -> int:
    with _memory_database(db_path) as db:
        return db.execute("SELECT count(*) FROM factory_memories").fetchone()[0] if db else 0


def _memory_row_agent(author: str | None) -> str:
    return _agent_name(author) if author else "unknown"


def _memory_entry(row: sqlite3.Row) -> dict:
    return {
        "id": str(row["id"]),
        "filepath": f"notes/{row['id']}.md",
        "summary": " ".join(mask_secrets(row["body"]).split())[:240],
        "updatedAt": _iso_time(row["timestamp"]),
    }


def _search_memory(db_path: Path, q: str | None, limit: int) -> tuple[list[sqlite3.Row], int]:
    words = re.findall(r"\w+", q or "")
    if q and q.strip() and not words:
        return [], 0
    with _memory_database(db_path) as db:
        if db is None:
            return [], 0
        table = "FROM factory_memories m"
        order = "m.timestamp DESC, m.id DESC"
        args = ()
        if words:
            table += " JOIN factory_memories_fts ON factory_memories_fts.rowid = m.id"
            table += " WHERE factory_memories_fts MATCH ?"
            args = (" OR ".join(f'"{word}"' for word in words),)
            order = "bm25(factory_memories_fts), " + order
        total = db.execute(f"SELECT count(*) {table}", args).fetchone()[0]
        rows = db.execute(
            f"SELECT m.id, m.author, m.timestamp, m.body {table} ORDER BY {order} LIMIT ?",
            (*args, limit),
        ).fetchall()
        return rows, total


def _agent_memories(db_path: Path, name: str) -> list[sqlite3.Row]:
    with _memory_database(db_path) as db:
        if db is None:
            return []
        db.create_function("panel_agent_name", 1, _memory_row_agent, deterministic=True)
        return db.execute(
            "SELECT id, timestamp, body FROM factory_memories WHERE panel_agent_name(author)=?"
            " ORDER BY timestamp DESC, id DESC",
            (name,),
        ).fetchall()


def _read_memory(db_path: Path, filepath: str) -> sqlite3.Row:
    if re.search(r"[\x00-\x1f\\:]", filepath) or any(
        segment in {"", ".", ".."} for segment in filepath.split("/")
    ):
        raise ApiError(400, "INVALID_PATH", "Invalid memory path")
    match = _MEMORY_FILE.fullmatch(filepath)
    if match is not None and (note_id := int(match[1])) <= 2**63 - 1:
        with _memory_database(db_path) as db:
            if db is not None:
                row = db.execute(
                    "SELECT author, timestamp, body FROM factory_memories WHERE id=?",
                    (note_id,),
                ).fetchone()
                if row is not None:
                    return row
    raise ApiError(404, "MEMORY_NOT_FOUND", "Memory entry not found")


def register_catalog_routes(app: FastAPI, root: Path, db_path: Path) -> None:
    @app.get("/api/skills")
    def skills(source: Literal["factory", "agents"] | None = None) -> dict:
        return {"skills": _list_skills(root, source)}

    @app.get("/api/skills/{name}")
    def skill(name: str) -> dict:
        for item in _list_skills(root):
            if item["name"] != name:
                continue
            path = _catalog_path(root, Path(item["path"]))
            if path is not None and path.is_file():
                try:
                    content, _, _ = parse_skill_document(path)
                except UnicodeDecodeError:
                    continue
                return {
                    "name": item["name"],
                    "source": item["source"],
                    "path": item["path"],
                    "description": item["description"],
                    "content": content,
                    "files": _skill_files(root, path.parent),
                }
        raise ApiError(404, "SKILL_NOT_FOUND", "Skill not found")

    @app.get("/api/memory")
    def memory(q: str | None = None, limit: int = Query(default=50, ge=1, le=200)) -> dict:
        rows, total = _search_memory(db_path, q, limit)
        return {
            "entries": [
                {**_memory_entry(row), "agentName": mask_secrets(_memory_row_agent(row["author"]))}
                for row in rows
            ],
            "total": total,
        }

    @app.get("/api/memory/agents/{name}")
    def agent_memory(name: str) -> dict:
        name = _agent_name(name)
        return {
            "agentName": mask_secrets(name),
            "entries": [_memory_entry(row) for row in _agent_memories(db_path, name)],
        }

    @app.get("/api/memory/{filepath:path}")
    def memory_file(filepath: str) -> dict:
        row = _read_memory(db_path, filepath)
        return {
            "filepath": filepath,
            "agentName": mask_secrets(_memory_row_agent(row["author"])),
            "content": mask_secrets(row["body"]),
            "updatedAt": _iso_time(row["timestamp"]),
        }
