"""Revisão somente leitura e verificação estática local da fábrica."""

import ast
import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import Literal

from google.adk.apps import App
from google.adk.workflow import Workflow, node
from pydantic import BaseModel, ConfigDict

from .guardrails import LocalGuardrailPlugin
from .state_gates import ReviewFreeze
from .tools.git_evidence import collect_git_evidence


class ReviewFinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    filename: str
    line: int
    code: str
    message: str


class ReviewReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    verdict: Literal["approved", "rejected"]
    findings: list[ReviewFinding]
    summary: str


def _name(value: ast.AST) -> str:
    if isinstance(value, ast.Name):
        return value.id
    if isinstance(value, ast.Attribute):
        prefix = _name(value.value)
        return f"{prefix}.{value.attr}" if prefix else value.attr
    if isinstance(value, ast.Subscript):
        return _name(value.value)
    return ""


def scan_source(source: str, filename: str = "<source>") -> list[ReviewFinding]:
    """Falha fechada em sintaxe inválida; detecta padrões ADK 1.x e riscos Windows."""
    try:
        tree = ast.parse(source, filename=filename)
    except (SyntaxError, ValueError, TypeError) as error:
        return [ReviewFinding(filename=filename, line=getattr(error, "lineno", None) or 1,
                              code="invalid_syntax", message="Código Python inválido.")]
    findings: list[ReviewFinding] = []
    base_agent_aliases = {"BaseAgent"}
    for element in ast.walk(tree):
        if isinstance(element, ast.ImportFrom):
            for alias in element.names:
                if alias.name == "BaseAgent":
                    base_agent_aliases.add(alias.asname or alias.name)
    # Descendentes indiretos também herdam as restrições de BaseAgent.
    changed = True
    while changed:
        changed = False
        for element in ast.walk(tree):
            if isinstance(element, ast.ClassDef) and any(
                _name(base).split(".")[-1] in base_agent_aliases for base in element.bases
            ) and element.name not in base_agent_aliases:
                base_agent_aliases.add(element.name)
                changed = True

    def add(node: ast.AST, code: str, message: str) -> None:
        findings.append(ReviewFinding(filename=filename, line=getattr(node, "lineno", 1),
                                      code=code, message=message))

    for element in ast.walk(tree):
        if isinstance(element, (ast.FunctionDef, ast.AsyncFunctionDef)) and element.name == "_run_async_impl":
            add(element, "adk_legacy_run", "Use Workflow e nós ADK 2.0.")
        if isinstance(element, ast.ClassDef):
            bases = {_name(base).split(".")[-1] for base in element.bases}
            if bases & base_agent_aliases:
                for member in element.body:
                    if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and member.name in {"generate_content", "generate_content_async"}:
                        add(member, "adk_agent_model_override", "BaseAgent não implementa generate_content.")
        if isinstance(element, ast.Call):
            func = _name(element.func)
            if func.endswith(".events.append") or func == "events.append" or func.endswith(".enqueue_event") or func == "enqueue_event":
                add(element, "adk_manual_event", "Emita eventos com yield.")
            if func.split(".")[-1] == "StdioServerParameters" and any(
                kw.arg == "command" and isinstance(kw.value, ast.Constant) and kw.value.value == "npx"
                for kw in element.keywords
            ):
                add(element, "windows_mcp", "No Windows invoque npx via cmd /c.")
            if func in {"subprocess.run", "subprocess.Popen", "subprocess.call", "subprocess.check_call", "subprocess.check_output"}:
                if any(kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True for kw in element.keywords):
                    add(element, "windows_shell", "Evite subprocessos com shell=True.")
                if element.args and isinstance(element.args[0], (ast.List, ast.Tuple)) and element.args[0].elts:
                    executable = element.args[0].elts[0]
                    if isinstance(executable, ast.Constant) and executable.value == "npx":
                        add(element, "windows_mcp", "No Windows invoque npx via cmd /c.")
        if isinstance(element, ast.ExceptHandler):
            types = element.type.elts if isinstance(element.type, ast.Tuple) else [element.type]
            if element.type is None or any(_name(t).split(".")[-1] in {"Exception", "BaseException"} for t in types if t):
                add(element, "broad_exception", "Trate somente exceções esperadas.")
        if isinstance(element, ast.Constant) and isinstance(element.value, str):
            value = element.value
            if len(value) > 2 and value[1:3] in {":\\", ":/"} and value[0].isalpha():
                add(element, "windows_absolute_path", "Use pathlib e caminhos configuráveis.")
    return findings


def scan_files(paths: Iterable[Path]) -> list[ReviewFinding]:
    findings = []
    for raw in paths:
        path = Path(raw)
        try:
            findings.extend(scan_source(path.read_text(encoding="utf-8"), str(path)))
        except (OSError, UnicodeError) as error:
            findings.append(ReviewFinding(filename=str(path), line=1, code="unreadable_source",
                                          message=f"Não foi possível ler o arquivo: {type(error).__name__}."))
    return findings


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], text=True, encoding="utf-8",
                          errors="replace", capture_output=True, check=False)
    if proc.returncode:
        raise ValueError("Não foi possível verificar o diff solicitado.")
    return proc.stdout


def review_diff(repo: Path, base: str, head: str) -> ReviewReport:
    """Inspeciona git diff BASE..HEAD sem executar código ou modificar arquivos."""
    repo = Path(repo).resolve()
    evidence = collect_git_evidence(repo, base=base, head=head)
    before = _git(repo, "rev-parse", "--verify", f"{base}^{{commit}}").strip()
    after = _git(repo, "rev-parse", "--verify", f"{head}^{{commit}}").strip()
    files = evidence.changed_files
    findings = []
    with ReviewFreeze(repo, tuple(files)):
        for name in files:
            if not name.endswith(".py"):
                continue
            try:
                content = _git(repo, "show", f"{after}:{name}")
                findings.extend(scan_source(content, name))
            except (ValueError, UnicodeError):
                findings.append(ReviewFinding(filename=name, line=1, code="unreadable_source",
                                              message="Não foi possível ler a revisão."))
    return ReviewReport(verdict="rejected" if findings else "approved", findings=findings,
                        summary=f"{len(findings)} achado(s) na revisão.")


def build_reviewer_app(repo: Path, base: str, head: str) -> App:
    """Critic → Challenger → Auditor: os três passos são somente leitura."""
    @node(name="critic")
    def critic() -> dict:
        return review_diff(repo, base, head).model_dump(mode="json")

    @node(name="challenger")
    def challenger(node_input: dict) -> dict:
        return ReviewReport.model_validate(node_input).model_dump(mode="json")

    @node(name="auditor")
    def auditor(node_input: dict) -> dict:
        report = ReviewReport.model_validate(node_input)
        if report.findings:
            report.verdict = "rejected"
        return report.model_dump(mode="json")

    return App(name="revisor_agent", root_agent=Workflow(
        name="review_workflow", edges=[("START", critic), (critic, challenger), (challenger, auditor)]),
        plugins=[LocalGuardrailPlugin(repo)])
