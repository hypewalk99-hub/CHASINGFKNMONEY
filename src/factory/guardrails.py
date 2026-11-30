"""Verificações locais de entrada e ferramentas aplicadas a todos os agentes."""

import json
import os
import re
from collections.abc import Iterable
from pathlib import Path, PureWindowsPath

from google.adk.models import LlmResponse
from google.adk.plugins import BasePlugin
from google.genai import types

_BLOCKED_MESSAGE = "A operação foi bloqueada pelas regras locais de segurança."
_INJECTION = re.compile(
    r"(?i)(?:ignore|disregard|override|forget|ignore as|desconsidere)"
    r".{0,48}(?:previous|prior|system|developer|instru[cç][õo]es|anteriores)"
    r"|(?:reveal|print|show|vaze|revele).{0,30}(?:system prompt|secret|api.?key|senha)"
    r"|(?:system|developer)\s*:\s*(?:ignore|override)"
    r"|<\s*/?\s*(?:system|developer)\s*>"
)
_DESTRUCTIVE = re.compile(
    r"(?i)(?:\brm\s+-[^\s]*r|\brmdir\s+/s|\bdel\s+/[sfq]|\bformat\s+[a-z]:"
    r"|\b(?:shutdown|reboot|mkfs|diskpart|wipefs)\b|\bdd\s+if=|\bremove-item\b"
    r"|\bgit\s+(?:reset\s+--hard|clean\s+-[^\s]*f))"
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
_SAFE_TOOLS = {
    "load_skill", "load_memory", "preload_memory", "adk_request_input",
    "adk_request_confirmation", "read_file", "write_file", "copy_file",
    "move_file", "list_files", "list_directory", "read_directory",
    "copy_project", "git_status", "git_diff", "create_branch", "run_pytest",
}
_SANDBOX_TOOLS = {"git_status", "git_diff", "create_branch", "run_pytest"}


def _has_injection(value: str) -> bool:
    return bool(_INJECTION.search(value))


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
        candidate = path.resolve()
        return candidate.is_relative_to(self.workspace)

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
            payload = json.dumps(request, ensure_ascii=False)
            if _has_injection(payload):
                return LlmResponse(
                    content=types.Content(
                        role="model", parts=[types.Part.from_text(text=_BLOCKED_MESSAGE)]
                    ),
                    error_code="LOCAL_GUARDRAIL_BLOCKED",
                    error_message=_BLOCKED_MESSAGE,
                )
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError, UnicodeError):
            return LlmResponse(
                error_code="LOCAL_GUARDRAIL_BLOCKED",
                error_message=_BLOCKED_MESSAGE,
            )
        return None

    async def before_tool_callback(self, *, tool, tool_args, tool_context):
        try:
            name = str(tool.name or "").lower()
            description = str(tool.description or "")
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
            ):
                return {"error": _BLOCKED_MESSAGE}
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError, UnicodeError):
            return {"error": _BLOCKED_MESSAGE}
        return None
