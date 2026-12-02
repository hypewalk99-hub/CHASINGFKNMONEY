"""Operações locais de projeto confinadas à raiz de sandbox configurada."""

import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path, PureWindowsPath
from urllib.parse import urlsplit

from filelock import FileLock

from .state_gates import write_permit

_PROJECT_NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
_MCP_PACKAGES = {
    "bytebase/dbhub": "@bytebase/dbhub",
    "playwright-mcp": "@playwright/mcp",
    "mcp-searxng": "mcp-searxng",
    "github-mcp-server": None,
    "crawl4ai-mcp-server": None,
    "pydantic/monty": None,
}


def _secret_name(name: str) -> bool:
    return name.casefold().startswith(".env")


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _safe_git_env() -> dict[str, str]:
    env = os.environ.copy()
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    return env


def _readonly_dbhub_tool(tool, readonly_context=None) -> bool:
    """Permite descoberta de objetos também em configurações com várias fontes."""
    return tool.name == "search_objects" or tool.name.startswith("search_objects_")


class SandboxTools:
    """Guarda caminhos e operações dos projetos em um diretório sandbox."""

    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        if self.root.name.casefold() != "sandbox":
            raise ValueError("A raiz dos projetos deve ser um diretório sandbox.")
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, value: str | Path, *, allow_git: bool = False) -> Path:
        text = os.fspath(value)
        if not text or "\x00" in text:
            raise ValueError("Caminho inválido.")
        windows = PureWindowsPath(text)
        if os.name != "nt" and (windows.drive or text.startswith("\\")):
            raise ValueError("Caminho Windows fora do sandbox.")
        path = Path(text.replace("\\", os.sep)).expanduser()
        path = path if path.is_absolute() else self.root / path
        candidate = path.resolve()
        if not candidate.is_relative_to(self.root):
            raise ValueError("Caminho fora do sandbox.")
        if any(_secret_name(part) or (not allow_git and part.casefold() == ".git")
               for part in candidate.relative_to(self.root).parts):
            raise ValueError("Arquivo de ambiente ou metadado Git indisponível.")
        # Do not follow links, even if their current target is inside the root.
        relative = path.absolute().relative_to(self.root)
        current = self.root
        for part in relative.parts:
            current = current / part
            if _is_link(current):
                raise ValueError("Links não são permitidos em caminhos do sandbox.")
        if candidate.is_file() and candidate.stat().st_nlink > 1:
            raise ValueError("Arquivos com hard links não são permitidos no sandbox.")
        return candidate

    @staticmethod
    def _git(project: Path, *args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(project), "-c", f"core.hooksPath={os.devnull}",
             "-c", "core.fsmonitor=false", *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=_safe_git_env(), check=False, timeout=30,
        )
        if result.returncode:
            raise RuntimeError(f"Git falhou: {result.stderr.strip()}")
        return result.stdout

    def copy_project(self, source: Path, name: str) -> Path:
        """Copia uma árvore local sem segredos ou links e cria um snapshot Git."""
        if not _PROJECT_NAME.fullmatch(name):
            raise ValueError("Nome de projeto inválido.")
        original = Path(source).resolve(strict=True)
        if not original.is_dir() or self.root.is_relative_to(original):
            raise ValueError("Origem deve ser uma pasta distinta do sandbox.")
        target = self._path(name)
        with write_permit(target):
            return self._copy_project_locked(original, target, name)

    def _copy_project_locked(self, original: Path, target: Path, name: str) -> Path:
        """Copia e inicializa o projeto enquanto o destino está liberado para escrita."""

        def ignore(directory: str, names: list[str]) -> set[str]:
            base = Path(directory)
            return {
                entry for entry in names
                if _secret_name(entry) or entry.casefold() == ".git"
                or _is_link(base / entry)
            }

        with FileLock(self.root / ".factory-copy.lock"):
            if target.exists() or target.is_symlink():
                raise FileExistsError(f"O projeto {name!r} já existe.")
            with tempfile.TemporaryDirectory(prefix=".factory-copy-", dir=self.root) as temp:
                staged = Path(temp) / name
                shutil.copytree(original, staged, ignore=ignore)
                self._git(staged, "init", "-q")
                self._git(staged, "add", "-f", "--all")
                self._git(staged, "-c", "user.name=Factory", "-c",
                          "user.email=factory@localhost", "commit", "-q", "--allow-empty",
                          "-m", "Snapshot local do projeto")
                os.rename(staged, target)
        return target

    def read_file(self, path: str | Path) -> str:
        return self._path(path).read_text(encoding="utf-8")

    def write_file(self, path: str | Path, content: str) -> Path:
        target = self._path(path)
        with write_permit(target):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="\n")
        return target

    def _project(self, project: str | Path) -> Path:
        path = self._path(project)
        git_dir = path / ".git"
        if path == self.root or not path.is_dir() or _is_link(git_dir) or not git_dir.is_dir():
            raise ValueError("O projeto deve ser um repositório dentro do sandbox.")
        return path

    def git_status(self, project: str | Path) -> str:
        return self._git(self._project(project), "status", "--short")

    def git_diff(self, project: str | Path) -> str:
        return self._git(self._project(project), "diff", "--no-ext-diff", "--no-textconv")

    def create_branch(self, project: str | Path, name: str) -> str:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_/-]{0,127}", name) or ".." in name:
            raise ValueError("Nome de branch inválido.")
        path = self._project(project)
        self._git(path, "check-ref-format", "--branch", name)
        with write_permit(path):
            self._git(path, "switch", "--create", name)
        return name

    def run_pytest(self, project: str | Path, *, timeout: float = 60.0) -> subprocess.CompletedProcess:
        """Executa os testes do projeto com timeout e encerra sua árvore em falhas."""
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("O timeout precisa ser positivo e finito.")
        path = self._project(project)
        env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "TMP", "TEMP")
               if key in os.environ}
        env["PYTHONUTF8"] = "1"
        temporary = self._path(path / ".factory-test-tmp")
        temporary.mkdir(exist_ok=True)
        for key in ("TMPDIR", "TMP", "TEMP"):
            env[key] = str(temporary)
        command = [sys.executable, "-m", "pytest", "-q"]
        options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {
            "start_new_session": True
        }
        process = subprocess.Popen(
            command, cwd=path, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", **options,
        )
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)],
                               capture_output=True, check=False)
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.communicate()
            raise
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)

    def get_tools(self):
        """Expõe operações com assinaturas e resultados compatíveis com o ADK."""
        from google.adk.tools import FunctionTool

        def copy_project(source: str, name: str) -> dict:
            """Copia um projeto local para o sandbox, sem arquivos .env."""
            return {"path": str(self.copy_project(Path(source), name))}

        def read_file(path: str) -> dict:
            """Lê um arquivo de um projeto no sandbox."""
            return {"content": self.read_file(path)}

        def write_file(path: str, content: str) -> dict:
            """Grava um arquivo de um projeto no sandbox."""
            return {"path": str(self.write_file(path, content))}

        def git_status(project: str) -> dict:
            """Consulta o estado Git do projeto no sandbox."""
            return {"status": self.git_status(project)}

        def git_diff(project: str) -> dict:
            """Consulta as alterações Git do projeto no sandbox."""
            return {"diff": self.git_diff(project)}

        def create_branch(project: str, name: str) -> dict:
            """Cria uma branch no projeto do sandbox."""
            return {"branch": self.create_branch(project, name)}

        def run_pytest(project: str, timeout: float = 60.0) -> dict:
            """Executa pytest no projeto do sandbox com limite de tempo."""
            result = self.run_pytest(project, timeout=timeout)
            return {"returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr}

        return [FunctionTool(func) for func in (
            copy_project, read_file, write_file, git_status, git_diff, create_branch, run_pytest,
        )]


def build_mcp_toolset(
    server: str, *, url: str | None = None, readonly_config: Path | None = None,
):
    """Prepara um toolset sob demanda, sem iniciar processo nem conexão."""
    if server not in _MCP_PACKAGES:
        raise ValueError("Servidor MCP desconhecido.")
    from google.adk.tools.mcp_tool import McpToolset
    from google.adk.tools.mcp_tool.mcp_session_manager import (
        StdioConnectionParams, StreamableHTTPConnectionParams,
    )
    from mcp import StdioServerParameters

    if url:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("A URL MCP deve usar HTTP(S).")
        tool_filter = _readonly_dbhub_tool if server == "bytebase/dbhub" else None
        return McpToolset(
            connection_params=StreamableHTTPConnectionParams(url=url, timeout=30.0),
            tool_filter=tool_filter,
        )
    package = _MCP_PACKAGES[server]
    if package is None:
        raise ValueError("Este servidor requer uma URL StreamableHTTP.")
    args = ["/c", "npx", "-y", package]
    if server == "bytebase/dbhub":
        if readonly_config is None:
            raise ValueError("DBHub exige TOML com ferramentas somente leitura.")
        config_path = Path(readonly_config).resolve(strict=True)
        with config_path.open("rb") as file:
            config = tomllib.load(file)
        sources = config.get("sources", [])
        tools = config.get("tools", [])
        if not isinstance(sources, list) or not sources or not isinstance(tools, list):
            raise ValueError("O DBHub precisa de fontes e ferramentas explícitas.")
        source_ids = [source.get("id") for source in sources if isinstance(source, dict)]
        if (len(source_ids) != len(sources)
            or any(not isinstance(item, str) or not item for item in source_ids)
            or len(set(source_ids)) != len(source_ids)):
            raise ValueError("Cada fonte do DBHub precisa de um ID explícito.")
        always_readonly = {"search_objects", "explain_sql", "health_check"}
        for source_id in source_ids:
            source_tools = [tool for tool in tools if isinstance(tool, dict) and tool.get("source") == source_id]
            if not source_tools or any(
                not isinstance(tool.get("name"), str)
                or (tool["name"] not in always_readonly and tool.get("readonly") is not True)
                for tool in source_tools
            ):
                raise ValueError("Cada fonte do DBHub precisa de ferramentas somente leitura.")
        if any(not isinstance(tool, dict) or tool.get("source") not in source_ids for tool in tools):
            raise ValueError("Ferramenta do DBHub referencia uma fonte desconhecida.")
        args.extend(["--config", str(config_path)])
    params = StdioConnectionParams(
        server_params=StdioServerParameters(command="cmd", args=args), timeout=30.0
    )
    return McpToolset(connection_params=params)
