"""Rotas e travas de segurança para leitura e edição de arquivos no workspace."""

from __future__ import annotations

import errno
import logging
import ntpath
import os
import re
import shutil
import stat
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

from fastapi import FastAPI
from pydantic import BaseModel

from ..secrets_scanner import mask_secrets
from .common import ApiError

_WORKSPACE_IGNORED_DIRS = frozenset({".git", ".venv", "__pycache__", ".pytest_cache", "node_modules"})
_WORKSPACE_DEVICES = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])", re.I)
_WORKSPACE_SHORT_NAME = re.compile(r"~[0-9]+(?:[.]|$)")
_WORKSPACE_INVALID_CHAR = re.compile(r'[<>:"|?*\\\x00-\x1f\ud800-\udfff]')
_WORKSPACE_BINARY = re.compile(r"[\x00-\x08\x0e-\x1f\x7f]")


def _workspace_protected(parts: tuple[str, ...], *, write: bool) -> bool:
    names = tuple(part.rstrip(" .").casefold() for part in parts)
    if any(name in {".env", ".git"} or name.startswith(".env.") for name in names):
        return True
    return write and (
        names[:3] == ("src", "factory", "guardrails.py")
        or any(name == "agents.md" or ".db" in name for name in names)
    )


def _workspace_validate_name(part: str) -> None:
    stem = part.split(".", 1)[0].rstrip(" ")
    if (
        part.endswith((" ", "."))
        or _WORKSPACE_INVALID_CHAR.search(part)
        or _WORKSPACE_DEVICES.fullmatch(stem)
        or _WORKSPACE_SHORT_NAME.search(part)
    ):
        raise ApiError(400, "INVALID_PATH", "Invalid workspace path")


def _workspace_metadata(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None


def _workspace_is_reparse(path: Path, metadata: os.stat_result) -> bool:
    is_junction = getattr(os.path, "isjunction", lambda _: False)
    return (
        stat.S_ISLNK(metadata.st_mode)
        or path.is_symlink()
        or is_junction(path)
        or bool(
            getattr(metadata, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        )
    )


def _workspace_check_entry(path: Path) -> None:
    metadata = _workspace_metadata(path)
    if metadata is None:
        return
    if _workspace_is_reparse(path, metadata):
        raise ApiError(403, "REPARSE_POINT_BLOCKED", "Symlinks and reparse points are blocked")
    if stat.S_ISREG(metadata.st_mode) and metadata.st_nlink > 1:
        raise ApiError(403, "PROTECTED_PATH", "Hard-linked files are protected")


def _workspace_path(root: Path, raw: str, *, write: bool = False) -> Path:
    """Resolve a workspace path only after validating each lexical component."""
    if "\x00" in raw:
        raise ApiError(400, "INVALID_PATH", "Invalid workspace path")
    if raw.startswith(("/", "\\")) or ntpath.splitdrive(raw)[0]:
        raise ApiError(403, "PATH_TRAVERSAL", "Path must stay inside the workspace")
    _workspace_check_entry(root)
    root = root.resolve()
    parts: list[str] = []
    for part in raw.replace("\\", "/").split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            if not parts:
                raise ApiError(403, "PATH_TRAVERSAL", "Path must stay inside the workspace")
            parts.pop()
            continue
        parts.append(part)
        if _workspace_protected(tuple(parts), write=write):
            raise ApiError(403, "PROTECTED_PATH", "Workspace path is protected")
        _workspace_validate_name(part)
        _workspace_check_entry(root.joinpath(*parts))
    if write and not parts:
        raise ApiError(400, "INVALID_PATH", "The workspace root cannot be modified")

    candidate = root.joinpath(*parts).resolve()
    if not candidate.is_relative_to(root):
        raise ApiError(403, "PATH_TRAVERSAL", "Path must stay inside the workspace")
    if _workspace_protected(candidate.relative_to(root).parts, write=write):
        raise ApiError(403, "PROTECTED_PATH", "Workspace path is protected")
    return candidate


def _workspace_relative(root: Path, path: Path) -> str:
    relative = path.relative_to(root)
    return relative.as_posix() if relative.parts else ""


def _workspace_tree(root: Path, directory: Path) -> list[dict]:
    items = []
    for entry in directory.iterdir():
        parts = entry.relative_to(root).parts
        if _workspace_protected(parts, write=False):
            continue
        metadata = _workspace_metadata(entry)
        if metadata is None or _workspace_is_reparse(entry, metadata):
            continue
        is_directory = stat.S_ISDIR(metadata.st_mode)
        if is_directory and entry.name.casefold() in _WORKSPACE_IGNORED_DIRS:
            continue
        if not is_directory and not stat.S_ISREG(metadata.st_mode):
            continue
        try:
            _workspace_validate_name(entry.name)
        except ApiError:
            continue
        item = {
            "name": entry.name,
            "path": _workspace_relative(root, entry),
            "type": "directory" if is_directory else "file",
            "protected": _workspace_protected(parts, write=True)
            or (not is_directory and metadata.st_nlink > 1),
        }
        if is_directory:
            item["children"] = _workspace_tree(root, entry)
        else:
            item["size"] = metadata.st_size
        items.append(item)
    return sorted(
        items, key=lambda item: (item["type"] != "directory", item["name"].casefold(), item["name"])
    )


@contextmanager
def _workspace_io_errors():
    try:
        yield
    except (FileNotFoundError, NotADirectoryError):
        raise ApiError(404, "FILE_NOT_FOUND", "Workspace file or directory not found") from None
    except OSError as error:
        safe_error = mask_secrets(f"{type(error).__name__} ({error.errno})")
        logging.getLogger(__name__).warning("Workspace I/O operation failed: %s", safe_error)
        raise ApiError(500, "WORKSPACE_IO_ERROR", "Workspace I/O operation failed") from None


def _workspace_content_bytes(content: str) -> bytes:
    try:
        return content.lstrip("\ufeff").encode("utf-8")
    except UnicodeEncodeError:
        raise ApiError(400, "INVALID_CONTENT", "Content must be valid UTF-8 text") from None


def _workspace_atomic_write(target: Path, payload: bytes, *, create: bool) -> None:
    fd, temp = tempfile.mkstemp(prefix=".factory-workspace-", dir=target.parent)
    staged = Path(temp)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if create:
            if os.name == "nt":
                staged.rename(target)
            else:
                os.link(staged, target)
        else:
            _workspace_check_entry(target)
            shutil.copymode(target, staged)
            staged.replace(target)
    finally:
        staged.unlink(missing_ok=True)


def _workspace_validate_move(root: Path, source: Path, target: Path) -> None:
    pending = [source]
    while pending:
        directory = pending.pop()
        for entry in directory.iterdir():
            mapped = target / entry.relative_to(source)
            if (
                _workspace_protected(entry.relative_to(root).parts, write=True)
                or _workspace_protected(mapped.relative_to(root).parts, write=True)
            ):
                raise ApiError(403, "PROTECTED_PATH", "Directory contains a protected path")
            _workspace_validate_name(entry.name)
            _workspace_check_entry(entry)
            if entry.is_dir():
                pending.append(entry)


class _WorkspacePathBody(BaseModel):
    path: str


class _WorkspaceFileBody(_WorkspacePathBody):
    content: str


class _WorkspaceRenameBody(BaseModel):
    fromPath: str
    toPath: str


def register_workspace_routes(app: FastAPI, root: Path) -> None:
    root = root.resolve()
    lock = threading.Lock()

    @app.get("/api/workspace/tree")
    def get_workspace_tree(path: str = ""):
        with lock, _workspace_io_errors():
            directory = _workspace_path(root, path)
            if not directory.is_dir() or any(
                part.casefold() in _WORKSPACE_IGNORED_DIRS
                for part in directory.relative_to(root).parts
            ):
                raise ApiError(404, "FILE_NOT_FOUND", "Workspace directory not found")
            return {
                "root": _workspace_relative(root, directory),
                "items": _workspace_tree(root, directory),
            }

    @app.get("/api/workspace/file")
    def get_workspace_file(path: str):
        with lock, _workspace_io_errors():
            target = _workspace_path(root, path)
            if target == root:
                raise ApiError(400, "INVALID_PATH", "Invalid workspace path")
            if not target.is_file():
                raise ApiError(404, "FILE_NOT_FOUND", "Workspace file not found")
            payload = target.read_bytes()
            try:
                content = payload.decode("utf-8-sig")
            except UnicodeDecodeError:
                raise ApiError(
                    415, "UNSUPPORTED_MEDIA_TYPE", "Workspace file is not UTF-8 text"
                ) from None
            if _WORKSPACE_BINARY.search(content):
                raise ApiError(415, "UNSUPPORTED_MEDIA_TYPE", "Workspace file is not UTF-8 text")
            return {
                "path": _workspace_relative(root, target),
                "content": content,
                "encoding": "utf-8",
                "size": len(payload),
            }

    @app.put("/api/workspace/file")
    def update_workspace_file(body: _WorkspaceFileBody):
        with lock, _workspace_io_errors():
            target = _workspace_path(root, body.path, write=True)
            if not target.is_file():
                raise ApiError(404, "FILE_NOT_FOUND", "Workspace file not found")
            payload = _workspace_content_bytes(body.content)
            _workspace_atomic_write(target, payload, create=False)
            return {
                "path": _workspace_relative(root, target),
                "size": len(payload),
                "updated": True,
            }

    @app.post("/api/workspace/file", status_code=201)
    def create_workspace_file(body: _WorkspaceFileBody):
        with lock, _workspace_io_errors():
            target = _workspace_path(root, body.path, write=True)
            if target.exists():
                raise ApiError(409, "FILE_ALREADY_EXISTS", "Workspace file already exists")
            payload = _workspace_content_bytes(body.content)
            try:
                _workspace_atomic_write(target, payload, create=True)
            except FileExistsError:
                raise ApiError(
                    409, "FILE_ALREADY_EXISTS", "Workspace file already exists"
                ) from None
            return {
                "path": _workspace_relative(root, target),
                "size": len(payload),
                "created": True,
            }

    @app.delete("/api/workspace/file")
    def delete_workspace_file(path: str):
        with lock, _workspace_io_errors():
            target = _workspace_path(root, path, write=True)
            if target.is_dir():
                try:
                    target.rmdir()
                except OSError as error:
                    if (
                        error.errno not in {errno.ENOTEMPTY, errno.EEXIST}
                        and getattr(error, "winerror", None) != 145
                    ):
                        raise
                    raise ApiError(
                        409, "DIRECTORY_NOT_EMPTY", "Workspace directory is not empty"
                    ) from None
            elif target.is_file():
                target.unlink()
            else:
                raise ApiError(404, "FILE_NOT_FOUND", "Workspace file or directory not found")
            return {"path": _workspace_relative(root, target), "deleted": True}

    @app.post("/api/workspace/folder", status_code=201)
    def create_workspace_folder(body: _WorkspacePathBody):
        with lock, _workspace_io_errors():
            target = _workspace_path(root, body.path, write=True)
            try:
                target.mkdir()
            except FileExistsError:
                raise ApiError(
                    409, "FOLDER_ALREADY_EXISTS", "Workspace folder already exists"
                ) from None
            return {"path": _workspace_relative(root, target), "created": True}

    @app.post("/api/workspace/rename")
    def rename_workspace_path(body: _WorkspaceRenameBody):
        with lock, _workspace_io_errors():
            source = _workspace_path(root, body.fromPath, write=True)
            target = _workspace_path(root, body.toPath, write=True)
            if not (source.is_file() or source.is_dir()):
                raise ApiError(404, "FILE_NOT_FOUND", "Workspace file or directory not found")
            if target.exists():
                raise ApiError(409, "TARGET_ALREADY_EXISTS", "Workspace destination already exists")
            if source.is_dir():
                if target.is_relative_to(source):
                    raise ApiError(400, "INVALID_PATH", "Directory cannot be moved into itself")
                _workspace_validate_move(root, source, target)
            try:
                source.rename(target)
            except FileExistsError:
                raise ApiError(
                    409, "TARGET_ALREADY_EXISTS", "Workspace destination already exists"
                ) from None
            return {
                "fromPath": _workspace_relative(root, source),
                "toPath": _workspace_relative(root, target),
                "renamed": True,
            }
