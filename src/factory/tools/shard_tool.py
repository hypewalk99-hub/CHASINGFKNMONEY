"""Divide Markdown por headings em shards pequenos e endereçáveis."""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

_HEADING = re.compile(r"^(#{2,3})[ \t]+(.+?)\s*#*\s*$")
_NON_WORD = re.compile(r"[^\w-]+", flags=re.UNICODE)


def _slug(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value.casefold())
    ascii_text = normalized.encode("ascii", errors="ignore").decode("ascii")
    slug = _NON_WORD.sub("-", ascii_text).strip("-")
    return slug or "section"


@dataclass(frozen=True, slots=True)
class MarkdownShard:
    """Um fragmento Markdown junto da referência estável ao documento original."""

    number: int
    shard_id: str
    anchor: str
    heading: str
    start_line: int
    end_line: int
    content: str
    file_name: str

    @property
    def char_count(self) -> int:
        return len(self.content)


@dataclass(frozen=True, slots=True)
class ShardManifest:
    """Manifesto leve: referências e intervalos, sem repetir o conteúdo dos shards."""

    source: str
    shards: tuple[MarkdownShard, ...]
    total_chars: int

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "totalChars": self.total_chars,
            "shards": [
                {
                    "number": shard.number,
                    "id": shard.shard_id,
                    "anchor": shard.anchor,
                    "heading": shard.heading,
                    "startLine": shard.start_line,
                    "endLine": shard.end_line,
                    "chars": shard.char_count,
                    "file": shard.file_name,
                }
                for shard in self.shards
            ],
        }

    def write(self, output_dir: Path) -> Path:
        """Grava cada shard e o manifesto JSON usando UTF-8 e LF."""
        destination = Path(output_dir)
        destination.mkdir(parents=True, exist_ok=True)
        for shard in self.shards:
            (destination / shard.file_name).write_text(
                shard.content, encoding="utf-8", newline="\n"
            )
        manifest_path = destination / "manifest.json"
        manifest_path.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        return manifest_path

    def get(self, shard_id: str) -> MarkdownShard:
        for shard in self.shards:
            if shard.shard_id == shard_id or shard.anchor == shard_id:
                return shard
        raise KeyError(shard_id)


@dataclass(frozen=True, slots=True)
class _Section:
    heading: str
    anchor: str
    start_line: int
    lines: tuple[str, ...]


def _sections(markdown: str) -> list[_Section]:
    lines = markdown.splitlines(keepends=True)
    if not lines:
        return []
    sections: list[_Section] = []
    heading = "Introduction"
    anchor = "introduction"
    start = 1
    current: list[str] = []
    for line_number, line in enumerate(lines, 1):
        match = _HEADING.match(line.rstrip("\r\n"))
        if match:
            if current:
                sections.append(_Section(heading, anchor, start, tuple(current)))
            heading = match.group(2).strip()
            anchor = _slug(heading)
            start = line_number
            current = [line]
        else:
            current.append(line)
    if current:
        sections.append(_Section(heading, anchor, start, tuple(current)))
    return sections


def _split_long_section(section: _Section, max_chars: int) -> list[tuple[str, int, int, str]]:
    """Splits oversized sections at line boundaries, preserving all text."""
    source = "".join(section.lines)
    if len(source) <= max_chars:
        return [(section.anchor, section.start_line, section.start_line + len(section.lines) - 1, source)]

    raw: list[tuple[int, int, str]] = []
    current: list[str] = []
    current_chars = 0
    current_start = section.start_line
    for line_offset, line in enumerate(section.lines):
        line_number = section.start_line + line_offset
        if current and current_chars + len(line) > max_chars:
            raw.append((current_start, line_number - 1, "".join(current)))
            current = []
            current_chars = 0
            current_start = line_number
        if len(line) > max_chars:
            if current:
                raw.append((current_start, line_number - 1, "".join(current)))
                current = []
                current_chars = 0
            for offset in range(0, len(line), max_chars):
                raw.append((line_number, line_number, line[offset:offset + max_chars]))
            current_start = line_number + 1
            continue
        current.append(line)
        current_chars += len(line)
    if current:
        raw.append((current_start, section.start_line + len(section.lines) - 1, "".join(current)))
    return [
        (f"{section.anchor}-part-{number}", start, end, content)
        for number, (start, end, content) in enumerate(raw, 1)
    ]


def shard_markdown(
    markdown: str,
    *,
    max_chars: int = 8_000,
    source: str = "document.md",
) -> ShardManifest:
    """Agrupa seções `##`/`###` até o limite e fragmenta seções longas.

    A referência de cada shard combina seu número, heading e anchor. O texto
    anterior ao primeiro heading é preservado como seção `Introduction`.
    """
    if not isinstance(markdown, str):
        raise TypeError("markdown deve ser str.")
    if max_chars < 1:
        raise ValueError("max_chars deve ser positivo.")
    sections = _sections(markdown)
    raw_shards: list[tuple[str, str, int, int, str]] = []
    combined: list[str] = []
    combined_chars = 0
    combined_heading = ""
    combined_anchor = ""
    combined_start = 1
    combined_end = 0

    def flush() -> None:
        nonlocal combined, combined_chars, combined_heading, combined_anchor
        nonlocal combined_start, combined_end
        if not combined:
            return
        raw_shards.append((combined_heading, combined_anchor, combined_start,
                           combined_end, "".join(combined)))
        combined = []
        combined_chars = 0
        combined_heading = ""
        combined_anchor = ""

    for section in sections:
        pieces = _split_long_section(section, max_chars)
        for anchor, start_line, end_line, content in pieces:
            if combined and combined_chars + len(content) > max_chars:
                flush()
            if not combined:
                combined_heading = section.heading
                combined_anchor = anchor
                combined_start = start_line
            combined.append(content)
            combined_chars += len(content)
            combined_end = end_line
    flush()

    anchor_counts: dict[str, int] = {}
    shards: list[MarkdownShard] = []
    for number, (heading, base_anchor, start_line, end_line, content) in enumerate(raw_shards, 1):
        seen = anchor_counts.get(base_anchor, 0) + 1
        anchor_counts[base_anchor] = seen
        anchor = base_anchor if seen == 1 else f"{base_anchor}-{seen}"
        shard_id = f"shard-{number:04d}-{anchor}"
        shards.append(MarkdownShard(
            number=number,
            shard_id=shard_id,
            anchor=anchor,
            heading=heading,
            start_line=start_line,
            end_line=end_line,
            content=content,
            file_name=f"{number:04d}-{anchor}.md",
        ))
    return ShardManifest(source, tuple(shards), len(markdown))


def shard_file(path: Path, output_dir: Path | None = None, *, max_chars: int = 8_000) -> ShardManifest:
    """Lê um Markdown com Path e opcionalmente grava os shards e manifesto."""
    source = Path(path)
    manifest = shard_markdown(
        source.read_text(encoding="utf-8-sig"), max_chars=max_chars, source=source.name
    )
    if output_dir is not None:
        manifest.write(output_dir)
    return manifest
