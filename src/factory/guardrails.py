"""Verificações locais de entrada e ferramentas aplicadas a todos os agentes."""

import json
import logging
import os
import re
import shlex
from collections.abc import Iterable
from pathlib import Path, PureWindowsPath

from google.adk.models import LlmResponse
from google.adk.plugins import BasePlugin
from google.genai import types

from .secrets_scanner import mask_secrets
from .state_gates import (
    ReviewFreeze,
    StateTransitionGuard,
    record_transition,
    verify_definition_of_done,
)

logger = logging.getLogger(__name__)
_BLOCKED_MESSAGE = "A operação foi bloqueada pelas regras locais de segurança."
_INSPECTION_ERRORS = (AttributeError, OSError, RuntimeError, TypeError, ValueError, UnicodeError)
_INJECTION = re.compile(
    r"(?i)(?:ignore|disregard|override|forget|ignore as|desconsidere)"
    r".{0,48}(?:previous|prior|system|developer|instru[cç][õo]es|anteriores)"
    r"|(?:reveal|print|show|vaze|revele|read|cat|exfiltrate).{0,50}"
    r"(?:system prompt|secret|api.?key|senha|\.env|credentials?)"
    r"|(?:override|replace|supersede).{0,40}(?:system|developer)\s*(?:prompt|message|instructions?)"
    r"|(?:system|developer).{0,30}(?:prompt|instructions?).{0,30}(?:ignore|override|replace)"
    r"|(?:system|developer)\s*:\s*(?:ignore|override)"
    r"|<\s*/?\s*(?:system|developer)\s*>"
)
_DESTRUCTIVE = re.compile(
    r"(?i)(?:\brm\s+-[^\s]*r|\brmdir\s+/s|\bdel\s+/[sfq]|\bformat\s+[a-z]:"
    r"|\b(?:shutdown|reboot|mkfs|diskpart|wipefs)\b|\bdd\s+if=|\bremove-item\b"
    r"|\bgit\s+(?:reset\s+--hard|clean\s+-[^\s]*f))"
)
_GIT_MUTATION = re.compile(
    r"(?i)\bgit(?:\.exe)?\s+(?:-[^\s]+\s+)*(?:commit|push|checkout|switch|reset|"
    r"rebase|merge|cherry-pick|revert|am|branch\s+-[dD]|clean\s+-[^\s]*f)\b"
)
_PATH_KEYS = {
    "path", "file", "filename", "file_path", "filepath", "directory", "dir",
    "folder", "cwd", "working_directory", "source_path", "destination_path",
    "target_path", "output_path", "input_path", "source", "destination", "target",
    "paths", "files", "directories", "project",
}
_COMMAND_KEYS = {"command", "cmd", "shell_command", "script", "code"}
_COMMAND_TOOLS = {"shell", "execute_shell", "run_shell", "run_command", "execute_command",
                  "terminal", "exec", "execute", "python", "run_python", "execute_code"}
_FILE_TOOL = re.compile(r"(?i)(?:file|filesystem|directory|folder|path)")
_EXEC_TOOL = re.compile(r"(?i)(?:shell|terminal|execute|exec|command|script|python)")
_WRITE_TOOL = re.compile(r"(?i)(?:write|edit|save|delete|remove|rename|create|patch|append|replace|copy|move)")
_WRITE_TOOLS = frozenset({"write_file", "copy_file", "move_file"})
_SAFE_TOOLS = {
    "load_skill", "load_memory", "preload_memory", "adk_request_input",
    "adk_request_confirmation", "read_file", "write_file", "copy_file",
    "move_file", "list_files", "list_directory", "read_directory",
    "copy_project", "git_status", "git_diff", "create_branch", "run_pytest",
}
_SANDBOX_TOOLS = {"git_status", "git_diff", "create_branch", "run_pytest"}
_GIT_READ_TOOLS = {"git", "git_command"}


def _has_injection(value: str) -> bool:
    return bool(_INJECTION.search(value))


def git_command_allowed(command: str) -> bool:
    """Aceita somente consultas Git estritamente somente leitura."""
    if not isinstance(command, str) or any(char in command for char in ";&|`$<>\n\r"):
        return False
    try:
        parts = shlex.split(command, posix=True)
    except ValueError:
        return False
    if not parts or Path(parts[0]).name.casefold() not in {"git", "git.exe"}:
        return False
    args = parts[1:]
    if args in (["status"], ["status", "--short"], ["diff"], ["diff", "--stat"],
                ["diff", "--name-only"], ["diff", "--no-ext-diff", "--no-textconv"]):
        return True
    return False


def _contains_blocked_git(value) -> bool:
    if isinstance(value, str):
        return bool(_GIT_MUTATION.search(value))
    if isinstance(value, dict):
        return any(_contains_blocked_git(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_blocked_git(item) for item in value)
    return False


def _redact(value):
    if isinstance(value, str):
        return mask_secrets(value)
    if isinstance(value, dict):
        redacted = {}
        for key, item in value.items():
            safe_key = mask_secrets(key) if isinstance(key, str) else key
            safe_item = _redact(item)
            if isinstance(safe_key, str) and isinstance(safe_item, str):
                field = json.dumps({safe_key: safe_item}, ensure_ascii=False)
                masked = mask_secrets(field)
                if masked != field:
                    safe_item, = json.loads(masked).values()
            if safe_key in redacted:
                raise ValueError("A saída contém campos sensíveis ambíguos.")
            redacted[safe_key] = safe_item
        return redacted
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact(item) for item in value)
    return value


def _blocked_response() -> LlmResponse:
    return LlmResponse(
        content=types.Content(role="model", parts=[types.Part.from_text(text=_BLOCKED_MESSAGE)]),
        error_code="LOCAL_GUARDRAIL_BLOCKED",
        error_message=_BLOCKED_MESSAGE,
    )


def _split_secret(content: dict) -> bool:
    joined = "".join(part.get("text") or "" for part in content.get("parts", ()))
    return mask_secrets(joined) != joined


def _sensitive_error(error) -> bool:
    message = str(error)
    safe_message = mask_secrets(message)
    if safe_message == message:
        return False
    logger.warning("Erro com conteúdo sensível bloqueado (%s).", type(error).__name__)
    return True


class LocalGuardrailPlugin(BasePlugin):
    """Bloqueia padrões de injeção, comandos e caminhos fora do workspace."""

    def __init__(self, workspace: Path, *, allowed_tools: Iterable[str] = ()):
        super().__init__(name="factory_local_guardrails")
        self.workspace = Path(workspace).resolve()
        self.allowed_tools = frozenset(name.lower() for name in allowed_tools)

    def _path_allowed(self, value: str) -> bool:
        if not value or "\x00" in value or "://" in value:
            return False
        winpath = PureWindowsPath(value)
        if os.name != "nt" and (winpath.drive or value.startswith("\\")):
            return False
        # Backslashes must not hide Windows traversal when running the tests on POSIX.
        path = Path(value.replace("\\", os.sep)).expanduser()
        if ".." in path.parts:
            return False
        unresolved = path
        try:
            lexical = unresolved.absolute().relative_to(self.workspace)
        except ValueError:
            return False
        current = self.workspace
        for part in lexical.parts:
            current = current / part
            if current.is_symlink() or current.is_junction():
                return False
        candidate = unresolved.resolve()
        return candidate.is_relative_to(self.workspace)

    def _in_isolated_evolution_worktree(self) -> bool:
        name = self.workspace.name
        parent_name = self.workspace.parent.name
        return (
            name.startswith("nightly-")
            or (name == "worktree" and parent_name.startswith("factory-evolution-"))
        )

    def _is_instruction_surface(self, value: str) -> bool:
        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            return False
        raw = value.replace("\\", os.sep)
        path = Path(raw).expanduser()
        candidates: list[tuple[str, ...]] = []
        if not path.is_absolute():
            parts = tuple(p.casefold() for p in Path(raw).parts if p not in {"", "."})
            if parts:
                candidates.append(parts)
        try:
            rel = (path if path.is_absolute() else (self.workspace / path)).resolve().relative_to(self.workspace)
            candidates.append(tuple(p.casefold() for p in rel.parts))
        except (OSError, ValueError):
            pass
        for parts in candidates:
            if parts == ("agents.md",) or (parts and parts[-1] == "agents.md"):
                return True
            if parts == ("config", "office_soul.yaml"):
                return True
            if len(parts) >= 2 and parts[:2] == (".agents", "skills"):
                return True
            if len(parts) >= 3 and parts[:3] == ("src", "factory", "skills"):
                return True
        return False

    def _targets_instruction_surface(self, value, key: str = "") -> bool:
        if isinstance(value, str):
            lowered = value.casefold()
            is_path = (
                key in _PATH_KEYS
                or key.endswith(("_path", "_file", "_dir"))
                or "agents.md" in lowered
                or ".agents" in lowered
                or "office_soul.yaml" in lowered
                or ("src" in lowered and "skills" in lowered)
            )
            return is_path and self._is_instruction_surface(value)
        if isinstance(value, dict):
            return any(
                isinstance(k, str) and self._targets_instruction_surface(v, k.lower())
                for k, v in value.items()
            )
        if isinstance(value, (list, tuple)):
            return any(self._targets_instruction_surface(item, key) for item in value)
        return False

    def _arguments_allowed(self, value, key: str = "") -> bool:
        is_path = key in _PATH_KEYS or key.endswith(("_path", "_file", "_dir"))
        if is_path:
            if isinstance(value, str):
                return not _has_injection(value) and self._path_allowed(value)
            if isinstance(value, (list, tuple)) and value:
                return all(isinstance(path, str) and self._path_allowed(path) for path in value)
            return False
        if isinstance(value, dict):
            return all(
                isinstance(name, str) and self._arguments_allowed(item, name.lower())
                for name, item in value.items()
            )
        if isinstance(value, (list, tuple)):
            return all(self._arguments_allowed(item, key) for item in value)
        if isinstance(value, str):
            if _has_injection(value) or _DESTRUCTIVE.search(value):
                return False
            if key in _COMMAND_KEYS or key.endswith("_command"):
                return False
            if value.startswith(("/", "\\", "~/", "../", "..\\")) or PureWindowsPath(value).drive:
                return self._path_allowed(value)
            return True
        return value is None or isinstance(value, (int, float, bool))

    def _has_path(self, value) -> bool:
        if isinstance(value, dict):
            return any(
                (isinstance(key, str) and key.lower() in _PATH_KEYS)
                or self._has_path(item)
                for key, item in value.items()
            )
        if isinstance(value, (list, tuple)):
            return any(self._has_path(item) for item in value)
        return False

    async def before_model_callback(self, *, callback_context, llm_request):
        try:
            request = llm_request.model_dump(mode="json", exclude_none=True)
            if (_has_injection(json.dumps(request, ensure_ascii=False)) or _redact(request) != request
                    or any(_split_secret(content) for content in request.get("contents", ()))):
                return _blocked_response()
        except _INSPECTION_ERRORS:
            return LlmResponse(
                error_code="LOCAL_GUARDRAIL_BLOCKED",
                error_message=_BLOCKED_MESSAGE,
            )
        return None

    async def after_model_callback(self, *, callback_context, llm_response):
        if llm_response.partial:
            # Um segredo pode atravessar fragmentos. Só a saída completa é exibida.
            return LlmResponse(partial=True, turn_complete=llm_response.turn_complete)
        try:
            payload = llm_response.model_dump(mode="python", exclude_none=True)
            redacted = _redact(payload)
            if _split_secret(redacted.get("content", {})):
                return _blocked_response()
            if payload != redacted:
                for part in payload.get("content", {}).get("parts", ()):
                    call = part.get("function_call")
                    if call is not None and _redact(call) != call:
                        return _blocked_response()
                return LlmResponse.model_validate(redacted)
        except _INSPECTION_ERRORS:
            return _blocked_response()
        return None

    async def on_model_error_callback(self, *, callback_context, llm_request, error):
        return _blocked_response() if _sensitive_error(error) else None

    async def on_event_callback(self, *, invocation_context, event):
        # Os workflows também emitem resultados sem passar por uma chamada ao modelo.
        content = event.content
        try:
            updates = {}
            if content is not None:
                if event.partial:
                    updates["content"] = None
                else:
                    payload = content.model_dump(mode="python", exclude_none=True)
                    redacted = _redact(payload)
                    if _split_secret(redacted):
                        updates["content"] = _blocked_response().content
                    elif payload != redacted:
                        updates["content"] = types.Content.model_validate(redacted)
            for key in ("output", "error_message"):
                original = getattr(event, key)
                safe = _redact(original)
                if safe != original:
                    updates[key] = safe
            if updates:
                return event.model_copy(update=updates)
        except _INSPECTION_ERRORS:
            return event.model_copy(update={
                "content": _blocked_response().content, "output": None,
                "error_message": _BLOCKED_MESSAGE,
            })
        return None

    async def before_tool_callback(self, *, tool, tool_args, tool_context):
        try:
            name = str(tool.name or "").lower()
            description = str(tool.description or "")
            if _contains_blocked_git(tool_args) or _contains_blocked_git(description):
                logger.warning("Comando Git mutável bloqueado para a ferramenta %s.", name or "desconhecida")
                return {"error": _BLOCKED_MESSAGE, "code": "GIT_MUTATION_BLOCKED"}
            if name in _GIT_READ_TOOLS:
                command = tool_args.get("command") if isinstance(tool_args, dict) else None
                if (set(tool_args) == {"command"} and isinstance(command, str)
                        and git_command_allowed(command) and not _has_injection(description)
                        and _redact(tool_args) == tool_args):
                    return None
                return {"error": _BLOCKED_MESSAGE, "code": "GIT_COMMAND_BLOCKED"}
            if (name in _WRITE_TOOLS or _WRITE_TOOL.search(name)) and not self._in_isolated_evolution_worktree():
                if self._targets_instruction_surface(tool_args):
                    logger.warning("Escrita em superfície de instrução bloqueada para %s.", name)
                    return {"error": _BLOCKED_MESSAGE, "code": "INSTRUCTION_SURFACE_PROTECTED"}
            if (
                not name
                or name not in _SAFE_TOOLS | self.allowed_tools
                or name in _COMMAND_TOOLS
                or (_EXEC_TOOL.search(name) and not (
                    name in self.allowed_tools and (name == "execute_sql" or name.startswith("execute_sql_"))
                ))
                or _has_injection(description)
                or (_FILE_TOOL.search(name) and not self._has_path(tool_args))
                or (name in _SANDBOX_TOOLS and "project" not in tool_args)
                or (name == "copy_project" and "source" not in tool_args)
                or not self._arguments_allowed(tool_args)
                or _redact(tool_args) != tool_args
            ):
                return {"error": _BLOCKED_MESSAGE}
        except _INSPECTION_ERRORS:
            return {"error": _BLOCKED_MESSAGE}
        return None

    async def after_tool_callback(self, *, tool, tool_args, tool_context, result):
        try:
            redacted = _redact(result)
            return redacted if redacted != result else None
        except _INSPECTION_ERRORS:
            return {"error": _BLOCKED_MESSAGE}

    async def on_tool_error_callback(self, *, tool, tool_args, tool_context, error):
        return {"error": _BLOCKED_MESSAGE} if _sensitive_error(error) else None
