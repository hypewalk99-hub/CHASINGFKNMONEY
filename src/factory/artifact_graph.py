"""Regras leves para artefatos de especificação e contexto de tarefas."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .tools.count_tokens import count_tokens

FEATURE_ARTIFACT_ORDER = ("proposal", "spec", "design", "tasks")
BUG_ARTIFACT_ORDER = ("assess", "fix", "test")
_DELTA_HEADINGS = {"added": "added", "modified": "modified", "removed": "removed"}
_BULLET = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)")


@dataclass(frozen=True, slots=True)
class ArtifactValidation:
    """Resultado determinístico da validação de presença dos artefatos."""

    valid: bool
    order: tuple[str, ...]
    missing: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DeltaSpec:
    """Itens normalizados de uma especificação incremental."""

    added: tuple[str, ...]
    modified: tuple[str, ...]
    removed: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ContextRotSignal:
    """Estimativa de tokens e sinalização do limite compacto do modelo."""

    estimated_tokens: int
    threshold_tokens: int
    exceeded: bool


def artifact_order(flow: str = "feature") -> tuple[str, ...]:
    """Retorna a ordem obrigatória dos artefatos de uma feature ou bug curto."""
    normalized = flow.strip().casefold().replace("-", "_")
    if normalized in {"feature", "change", "openspec"}:
        return FEATURE_ARTIFACT_ORDER
    if normalized in {"bug", "bugfix", "short_bug", "shortbug"}:
        return BUG_ARTIFACT_ORDER
    raise ValueError(f"Fluxo de artefatos desconhecido: {flow!r}.")


def _present_names(
    artifacts: Mapping[str, str | Path | None] | Iterable[str],
) -> set[str]:
    if isinstance(artifacts, Mapping):
        return {
            str(name).casefold()
            for name, value in artifacts.items()
            if (
                value is not None
                and (not isinstance(value, str) or value.strip())
                and (not isinstance(value, Path) or value.exists())
            )
        }
    return {str(name).casefold() for name in artifacts}


def missing_artifacts(
    artifacts: Mapping[str, str | Path | None] | Iterable[str],
    *,
    flow: str = "feature",
) -> tuple[str, ...]:
    """Lista, na ordem do grafo, os artefatos que ainda não foram fornecidos."""
    present = _present_names(artifacts)
    return tuple(name for name in artifact_order(flow) if name.casefold() not in present)


def validate_artifact_graph(
    artifacts: Mapping[str, str | Path | None] | Iterable[str],
    *,
    flow: str = "feature",
) -> ArtifactValidation:
    """Valida que todos os nós requeridos pelo fluxo estejam presentes."""
    order = artifact_order(flow)
    missing = missing_artifacts(artifacts, flow=flow)
    return ArtifactValidation(valid=not missing, order=order, missing=missing)


def parse_delta_spec(text: str) -> DeltaSpec:
    """Extrai seções ADDED, MODIFIED e REMOVED de uma delta spec Markdown."""
    sections: dict[str, list[str]] = {name: [] for name in _DELTA_HEADINGS.values()}
    current: str | None = None
    paragraph: list[str] = []
    requirement: list[str] | None = None

    def flush_paragraph() -> None:
        if current is not None and paragraph:
            item = " ".join(part.strip() for part in paragraph if part.strip()).strip()
            if item:
                if requirement is None:
                    sections[current].append(item)
                else:
                    requirement.append(item)
        paragraph.clear()

    def finish_requirement() -> None:
        nonlocal requirement
        flush_paragraph()
        if current is not None and requirement:
            sections[current].append("\n".join(requirement))
        requirement = None

    for raw_line in text.splitlines():
        heading = re.match(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$", raw_line)
        if heading:
            depth = len(heading.group(1))
            raw_label = heading.group(2).strip()
            label = raw_label.casefold()
            section_label = re.sub(r"\s+(?:requirements?|behavior|behaviour)$", "", label)
            section_name = _DELTA_HEADINGS.get(section_label)
            if section_name is not None:
                finish_requirement()
                current = section_name
            elif current is not None and depth >= 3:
                flush_paragraph()
                if label.startswith("requirement:"):
                    finish_requirement()
                    requirement = [raw_label]
                elif requirement is not None:
                    requirement.append(raw_label)
                else:
                    requirement = [raw_label]
            elif depth <= 2:
                finish_requirement()
                current = None
            continue
        if not raw_line.strip():
            flush_paragraph()
            continue
        if current is None:
            continue
        bullet = _BULLET.match(raw_line)
        if bullet:
            flush_paragraph()
            item = raw_line[bullet.end():].strip()
            if item:
                if requirement is None:
                    sections[current].append(item)
                else:
                    requirement.append(item)
            continue
        line = _BULLET.sub("", raw_line).strip()
        if line:
            paragraph.append(line)
    finish_requirement()
    return DeltaSpec(
        added=tuple(sections["added"]),
        modified=tuple(sections["modified"]),
        removed=tuple(sections["removed"]),
    )


def build_task_brief(
    *,
    task_id: str,
    title: str,
    files: Sequence[str | Path],
    acceptance_criteria: Sequence[str],
    scope: str = "",
) -> str:
    """Gera um briefing restrito à tarefa atual, sem anexar conteúdo de arquivos."""
    exact_files = [Path(path).as_posix() if isinstance(path, Path) else str(path).strip()
                   for path in files]
    exact_files = [path for path in exact_files if path]
    criteria = [str(item).strip() for item in acceptance_criteria if str(item).strip()]
    lines = [f"# Tarefa {task_id.strip()}", "", title.strip()]
    if scope.strip():
        lines.extend(("", "Escopo", scope.strip()))
    lines.extend(("", "Arquivos exatos"))
    lines.extend(f"- `{path}`" for path in exact_files)
    lines.extend(("", "Critérios de aceite"))
    lines.extend(f"- {criterion}" for criterion in criteria)
    return "\n".join(lines).rstrip() + "\n"


def fresh_context_options(**agent_options: object) -> dict[str, object]:
    """Define um agente ADK sem reanexar o histórico de conteúdo anterior."""
    return {**agent_options, "include_contents": "none"}


def _model_context_limit(model_name: str) -> int:
    name = model_name.casefold()
    if "gemma3:4b" in name or re.search(r"(?:^|[^0-9])4b(?:$|[^0-9])", name):
        return 4096
    if re.search(r"(?:^|[^0-9])7b(?:$|[^0-9])", name):
        return 8192
    if any(term in name for term in ("gemini", "gpt-4", "claude")):
        return 32_000
    return 16_000


class ContextRotMonitor:
    """Sinaliza o limite informado ou uma parcela do contexto do modelo."""

    def __init__(
        self,
        model_name: str,
        threshold_tokens: int | None = None,
        *,
        ratio: float = 0.8,
    ) -> None:
        if not 0 < ratio <= 1:
            raise ValueError("A razão do monitor de contexto deve estar entre 0 e 1.")
        if threshold_tokens is not None and threshold_tokens < 1:
            raise ValueError("O limite de tokens deve ser positivo.")
        self.model_name = model_name
        self.threshold_tokens = (
            threshold_tokens
            if threshold_tokens is not None
            else max(1, math.floor(_model_context_limit(model_name) * ratio))
        )

    def evaluate(self, text: str) -> ContextRotSignal:
        estimated = count_tokens(text)
        return ContextRotSignal(
            estimated_tokens=estimated,
            threshold_tokens=self.threshold_tokens,
            exceeded=estimated > self.threshold_tokens,
        )
