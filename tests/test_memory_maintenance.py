"""Testes para Memory Sync, Memory Lint, lições duráveis, OpenSpec e catálogo de skills."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from factory.compaction import MemoryLintReport, lint_memory_db
from factory.db import SQLITE_TIMEOUT
from factory.estudioso import MemorySyncReport, sync_radar_notes_to_memory
from factory.memory import _SCHEMA as MEMORY_SCHEMA
from factory.nightly_challenger import record_durable_lesson
from factory.scheduler import run_memory_lint, run_memory_sync


ROOT = Path(__file__).resolve().parents[1]


def test_memory_sync_consolidates_radar_notes_idempotently(tmp_path: Path):
    db_path = tmp_path / "factory.db"
    with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """CREATE TABLE radar_notes (
                id INTEGER PRIMARY KEY,
                canonical_url TEXT NOT NULL UNIQUE,
                dedupe_key TEXT NOT NULL UNIQUE,
                content_hash TEXT NOT NULL UNIQUE,
                target_partner TEXT NOT NULL,
                hypothesis TEXT NOT NULL,
                concrete_change TEXT NOT NULL,
                expected_metric_gain TEXT NOT NULL,
                created_at TEXT NOT NULL
            )"""
        )
        conn.execute(
            """INSERT INTO radar_notes
               (canonical_url, dedupe_key, content_hash, target_partner, hypothesis,
                concrete_change, expected_metric_gain, created_at)
               VALUES ('https://example.com/1', 'k1', 'h1', 'workflows',
                       'Usar WAL em todas as leituras', 'Aplicar pragma', '+10%', '2026-12-01T00:00:00Z')"""
        )

    first = sync_radar_notes_to_memory(db_path)
    assert isinstance(first, MemorySyncReport)
    assert first.notes_scanned == 1
    assert first.synced == 1
    assert first.skipped == 0

    second = sync_radar_notes_to_memory(db_path)
    assert second.notes_scanned == 1
    assert second.synced == 0
    assert second.skipped == 1

    with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn:
        count = conn.execute("SELECT COUNT(*) FROM factory_memories").fetchone()[0]
    assert count == 1


def test_memory_lint_removes_duplicates_orphans_and_contradictions(tmp_path: Path):
    db_path = tmp_path / "factory.db"
    with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(MEMORY_SCHEMA)
        rows = [
            ("factory_app", "local", "s1", "e1", "coder", "2026-12-01T01:00:00Z", "{}", "Regra duplicada   WAL"),
            ("factory_app", "local", "s2", "e2", "coder", "2026-12-01T02:00:00Z", "{}", "regra duplicada wal"),
            ("factory_app", "local", "s3", "e3", "coder", "2026-12-01T03:00:00Z", "{}", "   "),
            ("factory_app", "local", "s4", "e4", "triage", "2026-12-01T04:00:00Z", "{}", "nunca usar cuda local"),
            ("factory_app", "local", "s5", "e5", "triage", "2026-12-01T05:00:00Z", "{}", "sempre usar cuda local"),
        ]
        for row in rows:
            conn.execute(
                """INSERT INTO factory_memories
                   (app_name, user_id, session_id, event_id, author, timestamp, content_json, body)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                row,
            )

    report = lint_memory_db(db_path)
    assert isinstance(report, MemoryLintReport)
    assert report.scanned == 5
    assert report.duplicates_removed == 1
    assert report.orphans_removed >= 1
    assert report.contradictions_found == 1
    assert report.contradictions_resolved == 1

    with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn:
        bodies = [r[0] for r in conn.execute("SELECT body FROM factory_memories ORDER BY id").fetchall()]
    assert len(bodies) == 2
    assert "sempre usar cuda local" in bodies


def test_record_durable_lesson_is_idempotent_and_indexed(tmp_path: Path):
    db_path = tmp_path / "factory.db"
    first = record_durable_lesson(
        db_path,
        root_cause="Conexão SQLite aberta durante remoção no Windows",
        fix_applied="Envolver sqlite3.connect em contextlib.closing",
        preventive_rule="Sempre fechar conexões antes de remover arquivos em tmp_path",
    )
    second = record_durable_lesson(
        db_path,
        root_cause="Conexão SQLite aberta durante remoção no Windows",
        fix_applied="Envolver sqlite3.connect em contextlib.closing",
        preventive_rule="Sempre fechar conexões antes de remover arquivos em tmp_path",
    )
    assert first is True
    assert second is False

    with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn:
        lessons_count = conn.execute("SELECT COUNT(*) FROM durable_lessons").fetchone()[0]
        fts_hits = conn.execute(
            "SELECT COUNT(*) FROM factory_memories_fts WHERE factory_memories_fts MATCH 'closing'"
        ).fetchone()[0]
    assert lessons_count == 1
    assert fts_hits == 1


def test_scheduler_memory_maintenance_hooks_respect_cadence(tmp_path: Path):
    db_path = tmp_path / "factory.db"
    assert run_memory_sync(db_path) is not None
    assert run_memory_sync(db_path) is None
    assert run_memory_sync(db_path, force=True) is not None

    assert run_memory_lint(db_path) is not None
    assert run_memory_lint(db_path) is None
    assert run_memory_lint(db_path, force=True) is not None


def test_openspec_templates_and_skills_index_valid_utf8_no_bom():
    spec_dir = ROOT / "schemas" / "spec-driven"
    expected_templates = ("proposal.md", "spec.md", "design.md", "tasks.md", "bugfix-lean.md")
    for name in expected_templates:
        path = spec_dir / name
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM encontrado em {path}"
        assert raw.decode("utf-8").strip()

    spec_text = (spec_dir / "spec.md").read_text(encoding="utf-8")
    for heading in ("## ADDED", "## MODIFIED", "## REMOVED"):
        assert heading in spec_text

    tasks_text = (spec_dir / "tasks.md").read_text(encoding="utf-8")
    assert "[ID]" in tasks_text and "[P?]" in tasks_text and "[Story]" in tasks_text

    index_path = ROOT / ".agents" / "skills" / "index.json"
    assert not index_path.read_bytes().startswith(b"\xef\xbb\xbf")
    index_data = json.loads(index_path.read_text(encoding="utf-8"))
    skills = index_data["skills"]
    names = {item["name"] for item in skills}
    for required in ("dev-ai-slop-cleaner", "dev-verify", "dev-ultraqa", "dev-trace", "holding-cockpit"):
        assert required in names
    for item in skills:
        assert {"name", "source", "path", "description", "hasReferences", "hasCompact"} <= set(item)
        assert (ROOT / item["path"]).is_file()
