"""Snapshots locais de estado da fábrica e restauração explícita por arquivo."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

_EXCLUDED_DIRS = {
    ".venv", "node_modules", "dist", ".git", "__pycache__", "sandbox",
    ".pytest_cache", ".factory-locks",
}
_DATABASE_SUFFIXES = {".db", ".sqlite", ".sqlite3"}
_CONFIG_SUFFIXES = {".yaml", ".yml", ".json", ".toml", ".ini", ".cfg", ".conf"}
_SNAPSHOT_NAME = re.compile(r"factory-backup-\d{8}T\d{12}Z-[0-9a-f]{12}")
_STAGING_PREFIX = ".factory-backup-"
_EXTERNAL_DB = "external.sqlite3"
_MANIFEST = "manifest.json"
_SQLITE_TIMEOUT = 30.0


def _excluded_dir(name: str) -> bool:
    return (
        name.casefold() in _EXCLUDED_DIRS
        or name.startswith(_STAGING_PREFIX)
        or bool(_SNAPSHOT_NAME.fullmatch(name))
    )


def _file_kind(relative: Path, include_env: bool) -> Literal["sqlite", "file"] | None:
    if any(_excluded_dir(part) for part in relative.parts[:-1]):
        return None
    name = relative.name.casefold()
    if name == ".env" or name.startswith(".env."):
        return "file" if include_env else None
    if name.endswith(("-wal", "-shm", "-journal")):
        return None
    if relative.suffix.casefold() in _DATABASE_SUFFIXES:
        return "sqlite"
    scope = relative.parts[0].casefold()
    if scope in {"memory", ".memory"} or name == "notifications.jsonl":
        return "file"
    if (
        (scope == "config" or name.startswith("litellm_combos."))
        and relative.suffix.casefold() in _CONFIG_SUFFIXES
        and not {"example", "sample", "template"}.intersection(name.split("."))
    ):
        return "file"
    return None


def _raise_walk_error(error: OSError) -> None:
    raise error


def _tracked_files(root: Path) -> set[str]:
    git_entry = root / ".git"
    if not git_entry.is_file() and not (git_entry / "HEAD").is_file():
        return set()
    try:
        tracked = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"],
            capture_output=True, check=True, timeout=30,
        )
    except subprocess.SubprocessError as error:
        raise OSError("Falha ao identificar arquivos versionados para o backup.") from error
    return {os.path.normcase(name) for name in os.fsdecode(tracked.stdout).split("\0") if name}


def _local_files(root: Path, backup_dir: Path, include_env: bool):
    tracked = _tracked_files(root)
    for directory, folders, files in root.walk(on_error=_raise_walk_error):
        folders[:] = sorted(
            name for name in folders
            if not _excluded_dir(name)
            and (directory / name) != backup_dir
            and not (directory / name).is_junction()
        )
        for name in sorted(files):
            source = directory / name
            relative = source.relative_to(root)
            kind = _file_kind(relative, include_env)
            if kind == "file" and os.path.normcase(relative.as_posix()) in tracked:
                continue
            if kind and not source.is_symlink() and source.is_file():
                yield relative, kind


def _sqlite_uri(path: Path, mode: Literal["ro", "rw"]) -> str:
    return f"{path.as_uri()}?mode={mode}"


def _integrity_check(connection: sqlite3.Connection, name: str) -> None:
    if (
        connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
        or connection.execute("PRAGMA page_count").fetchone() == (0,)
    ):
        raise sqlite3.DatabaseError(f"Integridade SQLite inválida em {name}.")


def _copy_database(source: Path, destination: Path, *, existing: bool = False) -> None:
    target = _sqlite_uri(destination, "rw") if existing else str(destination)
    deadline = time.monotonic() + _SQLITE_TIMEOUT

    def check_deadline(status: int, _remaining: int, _total: int) -> None:
        if status != sqlite3.SQLITE_DONE and time.monotonic() >= deadline:
            raise TimeoutError(f"Tempo esgotado ao copiar o banco {source.name}.")

    with (
        closing(sqlite3.connect(_sqlite_uri(source, "ro"), uri=True, timeout=_SQLITE_TIMEOUT)) as src,
        closing(sqlite3.connect(target, uri=existing, timeout=_SQLITE_TIMEOUT)) as dst,
    ):
        src.backup(dst, pages=256, progress=check_deadline, sleep=0.1)
        if not existing:
            dst.execute("PRAGMA journal_mode=DELETE").fetchone()
            _integrity_check(dst, destination.name)


def _managed_snapshot(path: Path) -> bool:
    if not _SNAPSHOT_NAME.fullmatch(path.name):
        return False
    if not path.is_dir() or path.is_symlink() or path.is_junction():
        return False
    manifest = path / _MANIFEST
    if manifest.is_symlink() or not manifest.is_file():
        return False
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (FileNotFoundError, UnicodeError, json.JSONDecodeError):
        return False
    return isinstance(data, dict) and data.get("version") == 1


def create_backup(
    root: Path,
    backup_dir: Path,
    *,
    db_path: Path | None = None,
    keep_last: int = 7,
    include_env: bool = False,
) -> Path:
    """Publica um snapshot completo por renomeação no mesmo volume.

    Cada banco usa uma leitura SQLite consistente, incluindo commits presentes no WAL.
    A retenção conta apenas snapshots gerados pelo módulo no diretório escolhido.
    """
    if type(keep_last) is not int or keep_last < 1:
        raise ValueError("keep_last deve ser um inteiro positivo.")
    root = Path(root).resolve(strict=True)
    backup_dir = Path(backup_dir).resolve()
    if not root.is_dir() or backup_dir == root:
        raise ValueError("A raiz e o diretório de backups devem ser diretórios distintos.")

    primary = Path(os.path.abspath(db_path)) if db_path is not None else None
    external = primary is not None and not primary.is_relative_to(root)
    if primary is not None:
        if not primary.is_file():
            raise FileNotFoundError(primary)
        if primary.resolve() != primary:
            raise ValueError("O caminho do banco informado não pode atravessar links.")
        if (
            (backup_dir.is_relative_to(root) and primary.is_relative_to(backup_dir))
            or (not external and _file_kind(primary.relative_to(root), include_env=False) != "sqlite")
        ):
            raise ValueError("O banco informado está fora do escopo do snapshot.")

    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=_STAGING_PREFIX, dir=backup_dir))
    try:
        relative_files = []
        for relative, kind in _local_files(root, backup_dir, include_env):
            target = staging / "data" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if kind == "sqlite":
                _copy_database(root / relative, target)
            else:
                shutil.copyfile(root / relative, target)
            relative_files.append(relative.as_posix())
        if external:
            _copy_database(primary, staging / _EXTERNAL_DB)
        now = datetime.now(timezone.utc)
        manifest = {
            "version": 1,
            "created_at": now.isoformat(),
            "files": sorted(relative_files),
            "external_database": external,
        }
        (staging / _MANIFEST).write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        snapshot = backup_dir / f"factory-backup-{now:%Y%m%dT%H%M%S%fZ}-{uuid.uuid4().hex[:12]}"
        staging.rename(snapshot)
    finally:
        if staging.exists():
            shutil.rmtree(staging)

    snapshots = sorted((path for path in backup_dir.iterdir() if _managed_snapshot(path)), reverse=True)
    for expired in snapshots[keep_last:]:
        try:
            shutil.rmtree(expired)
        except FileNotFoundError:
            if expired.exists():
                raise
    return snapshot


def _relative_path(value: object) -> Path:
    if not isinstance(value, str):
        raise ValueError("Caminho inválido no manifesto do snapshot.")
    parts = value.split("/")
    if any(
        not part or part in {".", ".."} or part.endswith((".", " "))
        or any(character in '<>:"\\|?*' or ord(character) < 32 for character in part)
        for part in parts
    ):
        raise ValueError("Caminho inválido no manifesto do snapshot.")
    is_reserved = getattr(os.path, "isreserved", None)
    if is_reserved is not None and any(is_reserved(part) for part in parts):
        raise ValueError("Nome reservado no manifesto do snapshot.")
    return Path(*parts)


def _regular_file(path: Path) -> bool:
    return path.resolve() == path and path.is_file()


def _restore_file(source: Path, target: Path, mode: Literal["merge", "replace"], is_db: bool) -> None:
    if mode == "merge" and target.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    if mode == "replace" and is_db and target.exists():
        _copy_database(source, target, existing=True)
        return

    with tempfile.TemporaryDirectory(prefix=".factory-restore-", dir=target.parent) as directory:
        staged = Path(directory) / target.name
        if is_db:
            _copy_database(source, staged)
        else:
            shutil.copyfile(source, staged)
        if mode == "merge":
            try:
                os.link(staged, target)
            except FileExistsError:
                return
        else:
            staged.replace(target)


def restore_backup(
    snapshot: Path,
    root: Path,
    *,
    mode: Literal["merge", "replace"],
    db_path: Path | None = None,
    include_env: bool = False,
) -> None:
    """Valida os bancos e restaura ausentes em merge ou sobrescreve em replace.

    O replace de um banco existente usa a transação de destino do SQLite.
    Arquivos ausentes e arquivos de configuração são restaurados individualmente.
    Para substituir vários arquivos como unidade operacional, pause os serviços da fábrica.
    """
    if mode not in {"merge", "replace"}:
        raise ValueError("Modo de restauração inválido.")
    snapshot = Path(snapshot).resolve(strict=True)
    root = Path(root).resolve()
    manifest_path = snapshot / _MANIFEST
    if not _regular_file(manifest_path):
        raise ValueError("Manifesto do snapshot ausente ou inválido.")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (
        not isinstance(manifest, dict) or manifest.get("version") != 1
        or not isinstance(manifest.get("files"), list)
        or type(manifest.get("external_database")) is not bool
    ):
        raise ValueError("Manifesto do snapshot inválido.")

    entries = []
    targets: set[str] = set()
    for value in manifest["files"]:
        relative = _relative_path(value)
        kind = _file_kind(relative, include_env=True)
        if kind is None:
            raise ValueError("Arquivo fora do escopo no manifesto do snapshot.")
        if _file_kind(relative, include_env) is not None:
            entries.append((snapshot / "data" / relative, root / relative, kind == "sqlite"))
    if manifest["external_database"]:
        if db_path is None:
            raise ValueError("Informe db_path para restaurar o banco externo.")
        entries.append((snapshot / _EXTERNAL_DB, Path(os.path.abspath(db_path)), True))

    for source, target, is_db in entries:
        target_key = str(target).casefold()
        if (
            target_key in targets
            or target.is_relative_to(snapshot)
            or target.resolve() != target
            or not _regular_file(source)
            or target.exists() and not target.is_file()
        ):
            raise ValueError("Caminho de origem ou destino inválido para restauração.")
        targets.add(target_key)
        if is_db:
            if mode == "replace" and target.exists() and target.stat().st_nlink > 1:
                raise ValueError("O banco de destino possui links físicos.")
            with closing(sqlite3.connect(_sqlite_uri(source, "ro"), uri=True)) as conn:
                _integrity_check(conn, source.name)

    for source, target, is_db in entries:
        _restore_file(source, target, mode, is_db)
