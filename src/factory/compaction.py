"""Compactação determinística de eventos e higienização semanal da memória."""

import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from google.adk.apps.base_events_summarizer import BaseEventsSummarizer
from google.adk.events import Event, EventActions
from google.adk.events.event_actions import EventCompaction
from google.genai import types

from .db import SQLITE_TIMEOUT
from .guardrails import _has_injection
from .memory import _SCHEMA as _MEMORY_SCHEMA


def mask_observation(
    text: str, *, max_chars: int = 800, head_chars: int = 350, tail_chars: int = 350
) -> str:
    """Preserva início e fim de blocos grandes para evitar que uma saída apague o histórico."""
    if len(text) <= max_chars:
        return text
    omitted = len(text) - head_chars - tail_chars
    if omitted <= 0:
        return text[:max_chars]
    return f"{text[:head_chars]}\n[masked: {omitted} chars]\n{text[-tail_chars:]}"


class DeterministicSummarizer(BaseEventsSummarizer):
    async def maybe_summarize_events(self, *, events):
        if not events:
            return None
        parts = []
        for event in events:
            for part in event.content.parts or [] if event.content else []:
                if part.text and not part.thought and not _has_injection(part.text):
                    parts.append(mask_observation(part.text))
        summary = "\n".join(parts)[-6000:] or "Sem conteúdo seguro para resumir."
        compacted = EventCompaction(
            start_timestamp=events[0].timestamp,
            end_timestamp=events[-1].timestamp,
            compacted_content=types.Content(role="model", parts=[types.Part(text=summary)]),
        )
        return Event(author="user", invocation_id=Event.new_id(),
                     actions=EventActions(compaction=compacted))


@dataclass(frozen=True)
class MemoryLintReport:
    """Resumo determinístico da varredura semanal da memória persistida."""

    scanned: int
    duplicates_removed: int
    orphans_removed: int
    contradictions_found: int
    contradictions_resolved: int
    details: tuple[str, ...] = ()


def normalize_memory_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def _polarity_signature(normalized: str) -> tuple[str, str] | None:
    """Extrai assinatura simples (sujeito, polaridade) para detectar contradições óbvias."""
    for positive, negative in (
        ("sempre ", "nunca "),
        ("permitido ", "proibido "),
        ("habilitado", "desabilitado"),
        ("enabled=true", "enabled=false"),
    ):
        if positive in normalized and negative not in normalized:
            return normalized.replace(positive, "<pol>"), "pos"
        if negative in normalized and positive not in normalized:
            return normalized.replace(negative, "<pol>"), "neg"
    return None


def lint_memory_db(db_path: Path, *, resolve_contradictions: bool = True) -> MemoryLintReport:
    """Remove duplicatas, limpa órfãos FTS5 e detecta/resolve contradições óbvias."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    duplicates_removed = 0
    orphans_removed = 0
    contradictions_found = 0
    contradictions_resolved = 0
    details: list[str] = []

    with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(f"PRAGMA busy_timeout={int(SQLITE_TIMEOUT * 1000)}")
        conn.executescript(_MEMORY_SCHEMA)

        rows = conn.execute(
            "SELECT id, app_name, user_id, body, timestamp FROM factory_memories ORDER BY id DESC"
        ).fetchall()
        scanned = len(rows)

        seen_bodies: dict[tuple[str, str, str], int] = {}
        duplicate_ids: list[int] = []
        kept_rows: list[tuple[int, str, str, str]] = []

        for row_id, app_name, user_id, body, _ts in rows:
            norm = normalize_memory_text(body or "")
            if not norm:
                orphans_removed += 1
                duplicate_ids.append(row_id)
                details.append(f"orphan_empty:id={row_id}")
                continue
            key = (app_name, user_id, norm)
            if key in seen_bodies:
                duplicates_removed += 1
                duplicate_ids.append(row_id)
                details.append(f"duplicate:id={row_id}->kept={seen_bodies[key]}")
            else:
                seen_bodies[key] = row_id
                kept_rows.append((row_id, app_name, user_id, norm))

        for row_id in duplicate_ids:
            conn.execute("DELETE FROM factory_memories WHERE id=?", (row_id,))

        # Limpa eventuais registros órfãos na tabela FTS5 cujo rowid não existe mais.
        orphan_fts = conn.execute(
            "SELECT rowid FROM factory_memories_fts "
            "WHERE rowid NOT IN (SELECT id FROM factory_memories)"
        ).fetchall()
        if orphan_fts:
            orphans_removed += len(orphan_fts)
            conn.execute("INSERT INTO factory_memories_fts(factory_memories_fts) VALUES('rebuild')")
            details.append(f"fts_rebuild:orphans={len(orphan_fts)}")

        # Detecta contradições óbvias entre entradas mantidas (mais recente primeiro).
        signatures: dict[tuple[str, str, str], tuple[int, str]] = {}
        for row_id, app_name, user_id, norm in kept_rows:
            sig = _polarity_signature(norm)
            if sig is None:
                continue
            subject, polarity = sig
            sig_key = (app_name, user_id, subject)
            if sig_key in signatures:
                newer_id, newer_pol = signatures[sig_key]
                if newer_pol != polarity:
                    contradictions_found += 1
                    details.append(f"contradiction:older={row_id},newer={newer_id}")
                    if resolve_contradictions:
                        conn.execute("DELETE FROM factory_memories WHERE id=?", (row_id,))
                        contradictions_resolved += 1
            else:
                signatures[sig_key] = (row_id, polarity)

    return MemoryLintReport(
        scanned=scanned,
        duplicates_removed=duplicates_removed,
        orphans_removed=orphans_removed,
        contradictions_found=contradictions_found,
        contradictions_resolved=contradictions_resolved,
        details=tuple(details),
    )
