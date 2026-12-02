"""Descoberta e renderização de skills sob demanda para os agentes da fábrica."""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .tools.count_tokens import count_tokens

_ALLOWED_CUSTOMIZE_KEYS = frozenset({"persona", "constraints", "extra_rules", "max_tokens"})
_DEFAULT_COMPACT_BUDGET = 450
_ROOT = Path(__file__).resolve().parents[2]
_OLLAMA_FALLBACK_ALIASES = frozenset({
    "holding-ollama-fallback",
    "holding-ollama-media-fallback",
})
_SMALL_LOCAL_MODEL = re.compile(r"(?<![a-z0-9])(?:7b|4b)(?![a-z0-9])")


def _normal(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")


def _uses_compact_ollama(value: str | None) -> bool:
    """Detecta os fallbacks locais pequenos sem confundir o alias gratuito pedido.

    O alias do combo (`holding-code-free`, por exemplo) não revela qual rota o
    proxy resolveu. A detecção acontece quando o chamador fornece o alias de
    fallback ou o nome do modelo efetivamente resolvido.
    """
    if not isinstance(value, str) or not value.strip():
        return False
    normalized = value.strip().casefold()
    if normalized in _OLLAMA_FALLBACK_ALIASES:
        return True
    return "ollama" in normalized and bool(_SMALL_LOCAL_MODEL.search(normalized))


def _root_for_index(index_path: Path | None) -> Path:
    if index_path is None:
        return _ROOT
    path = Path(index_path).resolve()
    if path.name == "index.json" and path.parent.name == "skills":
        if path.parent.parent.name == ".agents":
            return path.parent.parent.parent
        if path.parent.parent.name == "factory" and path.parent.parent.parent.name == "src":
            return path.parent.parent.parent.parent
    return path.parent


def _skill_roots(root: Path, index_path: Path | None = None) -> tuple[tuple[str, Path], ...]:
    if index_path is not None:
        catalog_dir = Path(index_path).resolve().parent
        if catalog_dir.name == "skills" and catalog_dir.parent.name == ".agents":
            return (("agents", catalog_dir),)
        if catalog_dir.is_dir():
            return (("factory", catalog_dir),)
    return (("factory", root / "src" / "factory" / "skills"),)


def _fallback_entries(root: Path, index_path: Path | None = None) -> list[dict[str, str | bool]]:
    entries: list[dict[str, str | bool]] = []
    for source, skill_root in _skill_roots(root, index_path):
        if not skill_root.is_dir():
            continue
        for skill_file in sorted(skill_root.glob("*/SKILL.md")):
            try:
                content = skill_file.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            name = skill_file.parent.name
            description = ""
            if content.startswith("---\n"):
                frontmatter = content.split("---", 2)
                if len(frontmatter) == 3:
                    for line in frontmatter[1].splitlines():
                        key, separator, value = line.partition(":")
                        if separator and key.strip() == "name" and value.strip():
                            name = value.strip().strip("\"'")
                        elif separator and key.strip() == "description":
                            description = value.strip().strip("\"'")
            entries.append({
                "name": name,
                "source": source,
                "path": skill_file.relative_to(root).as_posix(),
                "description": description,
                "hasReferences": (skill_file.parent / "references").is_dir(),
            })
    return entries


def _overlay_skill_entries(root: Path) -> list[dict[str, Any]]:
    overlay_dir = root / "sandbox" / "self_build_overlay" / "skills"
    if not overlay_dir.is_dir() or overlay_dir.is_symlink():
        return []
    entries: list[dict[str, Any]] = []
    for skill_file in sorted(overlay_dir.glob("*/SKILL.md")):
        if skill_file.is_symlink() or skill_file.parent.is_symlink():
            continue
        try:
            content = skill_file.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        name = skill_file.parent.name
        description = ""
        if content.startswith("---\n"):
            frontmatter = content.split("---", 2)
            if len(frontmatter) == 3:
                for line in frontmatter[1].splitlines():
                    key, separator, value = line.partition(":")
                    if separator and key.strip() == "name" and value.strip():
                        name = value.strip().strip("\"'")
                    elif separator and key.strip() == "description":
                        description = value.strip().strip("\"'")
        entries.append({
            "name": name,
            "source": "factory",
            "path": skill_file.relative_to(root).as_posix(),
            "description": description,
            "hasReferences": (skill_file.parent / "references").is_dir(),
            "hasCompact": (skill_file.parent / "SKILL.compact.md").is_file(),
        })
    return entries


def _entries(
    index_path: Path | None = None, *, workspace_root: Path | None = None,
) -> tuple[Path, list[dict[str, Any]]]:
    root = Path(workspace_root).resolve() if (index_path is None and workspace_root is not None) else _root_for_index(index_path)
    catalog = (Path(index_path).resolve() if index_path is not None
               else root / "src" / "factory" / "skills" / "index.json")
    if not catalog.is_file():
        base_entries: list[dict[str, Any]] = list(_fallback_entries(root, index_path))
    else:
        try:
            data = json.loads(catalog.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise ValueError("O índice de skills está inválido ou inacessível.") from error
        if not isinstance(data, dict) or not isinstance(data.get("skills"), list):
            raise ValueError("O índice de skills precisa conter uma lista 'skills'.")
        base_entries = []
        for entry in data["skills"]:
            if not isinstance(entry, dict):
                continue
            name, path = entry.get("name"), entry.get("path")
            if not isinstance(name, str) or not name.strip() or not isinstance(path, str):
                continue
            candidate = (root / path).resolve()
            if not candidate.is_relative_to(root.resolve()) or candidate.name != "SKILL.md":
                continue
            base_entries.append({**entry, "name": name.strip(), "path": path})

    if index_path is not None:
        return root, base_entries

    merged = {_normal(str(item["name"])): item for item in base_entries}
    for ov_item in _overlay_skill_entries(root):
        merged[_normal(str(ov_item["name"]))] = ov_item
    return root, list(merged.values())


def find_skills(
    query: str,
    index_path: Path | None = None,
    limit: int = 5,
    *,
    workspace_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Retorna os resultados mais relevantes do índice leve, sem carregar skill bodies."""
    if limit < 1:
        raise ValueError("limit precisa ser maior que zero.")
    _, entries = _entries(index_path, workspace_root=workspace_root)
    terms = {_normal(term) for term in query.split() if _normal(term)}
    ranked = []
    for entry in entries:
        name = str(entry["name"])
        description = str(entry.get("description", ""))
        normalized_name = _normal(name)
        normalized_description = _normal(description)
        if not terms:
            score = 0
        else:
            score = sum(4 if term == normalized_name else 2 if term in normalized_name else
                        1 if term in normalized_description else 0 for term in terms)
            if score == 0:
                continue
        ranked.append((score, normalized_name, entry))
    ranked.sort(key=lambda item: (-item[0], item[1], str(item[2].get("path", ""))))
    return [dict(entry) for _, _, entry in ranked[:limit]]


def skill_path(
    skill_name: str,
    *,
    index_path: Path | None = None,
    workspace_root: Path | None = None,
) -> Path:
    """Resolve o caminho de uma skill pelo índice ou pela descoberta de fallback."""
    root, entries = _entries(index_path, workspace_root=workspace_root)
    key = _normal(skill_name)
    for entry in entries:
        if _normal(str(entry["name"])) == key:
            path = (root / str(entry["path"])).resolve()
            if path.is_file():
                return path
    raise FileNotFoundError(f"Skill não encontrada: {skill_name}")


def _skill_body(path: Path) -> str:
    content = path.read_text(encoding="utf-8")
    if content.startswith("---\n"):
        frontmatter = content.split("---", 2)
        if len(frontmatter) == 3:
            return frontmatter[2].lstrip("\r\n")
    return content


def _customization(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as stream:
            data = tomllib.load(stream)
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ValueError("Arquivo customize.toml inválido ou inacessível.") from error
    if not isinstance(data, dict):
        raise ValueError("customize.toml precisa conter uma tabela TOML.")
    merged = {key: value for key, value in data.items() if key in _ALLOWED_CUSTOMIZE_KEYS}
    if "max_tokens" in merged and (type(merged["max_tokens"]) is not int or merged["max_tokens"] < 1):
        raise ValueError("customize.toml: max_tokens precisa ser inteiro positivo.")
    for key in ("persona", "constraints", "extra_rules"):
        value = merged.get(key)
        if isinstance(value, str):
            continue
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            continue
        if value is not None:
            raise ValueError(f"customize.toml: {key} precisa ser texto ou lista de textos.")
    return merged


def _render_customization(content: str, customize: Mapping[str, Any]) -> str:
    sections = []
    for key, title in (("persona", "Persona"), ("constraints", "Restrições"),
                       ("extra_rules", "Regras adicionais")):
        value = customize.get(key)
        if isinstance(value, str) and value.strip():
            sections.append(f"### {title}\n{value.strip()}")
        elif isinstance(value, list) and value:
            sections.append(f"### {title}\n" + "\n".join(f"- {item.strip()}" for item in value if item.strip()))
    if sections:
        content = content.rstrip() + "\n\n## Personalização local\n\n" + "\n\n".join(sections) + "\n"
    return content


def _truncate(content: str, budget: int, model: str) -> str:
    if count_tokens(content, model=model) <= budget:
        return content
    marker = "\n\n[Conteúdo reduzido para respeitar o orçamento de contexto.]"
    suffix = marker if count_tokens(marker, model=model) < budget else ""
    low, high = 0, len(content)
    best = suffix
    while low <= high:
        middle = (low + high) // 2
        candidate = content[:middle].rstrip() + suffix
        if count_tokens(candidate, model=model) <= budget:
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    return best


def render_skill(
    skill_name: str,
    *,
    compact: bool = False,
    customize_path: Path | None = None,
    index_path: Path | None = None,
    workspace_root: Path | None = None,
    max_tokens: int | None = None,
    model: str = "cl100k_base",
    model_alias: str | None = None,
    resolved_model: str | None = None,
) -> str:
    """Carrega uma skill individual e compõe apenas a personalização permitida."""
    compact = compact or any(
        _uses_compact_ollama(candidate)
        for candidate in (resolved_model, model_alias, model)
    )
    path = skill_path(skill_name, index_path=index_path, workspace_root=workspace_root)
    skill_dir = path.parent
    customize_file = Path(customize_path) if customize_path is not None else skill_dir / "customize.toml"
    customization = _customization(customize_file)
    if max_tokens is None:
        configured = customization.get("max_tokens")
        max_tokens = configured if isinstance(configured, int) else None
    if compact:
        compact_candidates = (skill_dir / f"{skill_name}.compact.md", skill_dir / "SKILL.compact.md")
        compact_file = next((candidate for candidate in compact_candidates if candidate.is_file()), None)
        content = _skill_body(compact_file) if compact_file else _skill_body(path)
        budget = _DEFAULT_COMPACT_BUDGET if max_tokens is None else min(max_tokens, _DEFAULT_COMPACT_BUDGET)
    else:
        content = _skill_body(path)
        budget = max_tokens
    content = _render_customization(content, customization)
    return _truncate(content, budget, model) if budget is not None else content


_SUPPORTED_SCHEMA_KEYS = frozenset({
    "type", "properties", "required", "description", "enum", "items", "format",
    "nullable", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
    "minLength", "maxLength", "minItems", "maxItems", "pattern", "default", "title",
})
_SCHEMA_TYPES = frozenset({"object", "array", "string", "number", "integer", "boolean"})


def _schema_compatible(schema: Any, *, depth: int = 0) -> bool:
    if depth > 12 or not isinstance(schema, Mapping):
        return False
    if set(schema) - _SUPPORTED_SCHEMA_KEYS:
        return False
    schema_type = schema.get("type")
    if not isinstance(schema_type, str) or schema_type not in _SCHEMA_TYPES:
        return False
    if "required" in schema and (
        not isinstance(schema["required"], list)
        or any(not isinstance(name, str) for name in schema["required"])
    ):
        return False
    if "enum" in schema and not isinstance(schema["enum"], list):
        return False
    if schema_type == "object":
        properties = schema.get("properties", {})
        return isinstance(properties, Mapping) and all(
            isinstance(name, str) and _schema_compatible(value, depth=depth + 1)
            for name, value in properties.items()
        ) and set(schema.get("required", [])) <= set(properties)
    if schema_type == "array":
        return "items" in schema and _schema_compatible(schema["items"], depth=depth + 1)
    return True


def filter_compatible_mcp_tools(tools: Sequence[Any]) -> list[Any]:
    """Filtra ferramentas MCP com nome/schema ausente, inválido ou fora do schema ADK."""
    compatible = []
    for tool in tools:
        if isinstance(tool, Mapping):
            name = tool.get("name")
            schema = tool.get("inputSchema", tool.get("input_schema"))
        else:
            name = getattr(tool, "name", None)
            schema = getattr(tool, "inputSchema", getattr(tool, "input_schema", None))
        if isinstance(name, str) and name.strip() and _schema_compatible(schema):
            compatible.append(tool)
    return compatible
