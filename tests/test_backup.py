"""Testes offline de snapshots locais e restauração de estado."""

import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

from factory.backup import create_backup, restore_backup


def _make_database(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE memories (note TEXT)")
        conn.execute("INSERT INTO memories VALUES (?)", (value,))
        conn.commit()


def _rows(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as conn:
        return [row[0] for row in conn.execute("SELECT note FROM memories ORDER BY rowid")]


def test_backup_reads_committed_active_wal_without_checkpointing(tmp_path):
    root = tmp_path / "factory % workspace"
    root.mkdir()
    db = root / "factory #1.db"
    wal = db.with_name(f"{db.name}-wal")
    with closing(sqlite3.connect(db)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE memories (note TEXT)")
        writer.execute("INSERT INTO memories VALUES ('committed in WAL')")
        writer.commit()
        writer.execute("INSERT INTO memories VALUES ('pending')")
        original_wal = wal.read_bytes()

        snapshot = create_backup(root, root / "backups")
        copied = snapshot / "data" / db.name

        assert _rows(copied) == ["committed in WAL"]
        with closing(sqlite3.connect(copied)) as copied_db:
            assert copied_db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert wal.read_bytes() == original_wal
        assert writer.in_transaction
        assert not copied.with_name(f"{copied.name}-wal").exists()
        assert not (snapshot / "data" / wal.name).exists()


def test_backup_scopes_local_files_and_requires_dotenv_opt_in(tmp_path):
    root = tmp_path / "factory"
    root.mkdir()
    keep = (
        "config/litellm_combos.yaml", "config/team/local.toml",
        "memory/observations.jsonl", "notifications.jsonl",
    )
    env_files = (".env", "config/.env.local")
    excluded = (
        "config/litellm_combos.example.yaml", "README.md", ".venv/hidden.db",
        "node_modules/hidden.db", "dist/hidden.db", ".git/hidden.db",
        "memory/__pycache__/hidden.db", "sandbox/hidden.db", "data/factory.db-wal",
        "backups/must-not-recurse.db",
    )
    for rel in keep + env_files + excluded:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture", encoding="utf-8")
    _make_database(root / "memory" / "extra.db", "history")

    snapshot = create_backup(root, root / "backups")
    manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
    assert set(manifest["files"]) == {*keep, "memory/extra.db"}
    assert _rows(snapshot / "data" / "memory" / "extra.db") == ["history"]

    with_env = create_backup(root, root / "backups", include_env=True)
    for rel in env_files:
        assert (with_env / "data" / rel).read_text(encoding="utf-8") == "fixture"
    restore_backup(with_env, tmp_path / "without-env", mode="merge")
    restore_backup(with_env, tmp_path / "with-env", mode="merge", include_env=True)
    for rel in env_files:
        assert not (tmp_path / "without-env" / rel).exists()
        assert (tmp_path / "with-env" / rel).exists()


def test_backup_retains_latest_snapshots_and_never_publishes_partial_copy(tmp_path):
    root = tmp_path / "factory"
    backup_dir = root / ".factory-locks" / "backups"
    _make_database(root / "factory.db", "memory")
    unrelated = backup_dir / "factory-backup-20000101T000000000000Z-111111111111"
    unrelated.mkdir(parents=True)
    (unrelated / "notes.txt").touch()
    snapshots = [create_backup(root, backup_dir, keep_last=2) for _ in range(4)]
    assert set(backup_dir.iterdir()) == {unrelated, *snapshots[-2:]}

    (root / "invalid.db").write_bytes(b"not a database")
    with pytest.raises(sqlite3.DatabaseError):
        create_backup(root, backup_dir, keep_last=1)
    assert set(backup_dir.iterdir()) == {unrelated, *snapshots[-2:]}


def test_restore_merge_preserves_existing_and_replace_restores_live_database(tmp_path):
    root = tmp_path / "factory"
    restored = tmp_path / "restored"
    _make_database(root / "factory.db", "snapshot")
    _make_database(restored / "factory.db", "new local data")
    _make_database(root / "memory" / "extra.db", "extra history")
    (root / "config").mkdir()
    (root / "config" / "runtime.yaml").write_text("snapshot", encoding="utf-8")
    (restored / "config").mkdir()
    (restored / "config" / "runtime.yaml").write_text("local", encoding="utf-8")
    snapshot = create_backup(root, tmp_path / "backups")

    restore_backup(snapshot, restored, mode="merge")
    assert _rows(restored / "factory.db") == ["new local data"]
    assert _rows(restored / "memory" / "extra.db") == ["extra history"]
    assert (restored / "config" / "runtime.yaml").read_text(encoding="utf-8") == "local"

    with closing(sqlite3.connect(restored / "factory.db")) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("INSERT INTO memories VALUES ('live WAL')")
        writer.commit()
        restore_backup(snapshot, restored, mode="replace")
        assert writer.execute("SELECT note FROM memories").fetchall() == [("snapshot",)]
    assert (restored / "config" / "runtime.yaml").read_text(encoding="utf-8") == "snapshot"


@pytest.mark.parametrize("content", [b"corrupt", b""])
def test_corrupt_snapshot_is_rejected_before_restoring_any_file(tmp_path, content):
    root = tmp_path / "factory"
    other = tmp_path / "restored"
    _make_database(root / "factory.db", "valid")
    _make_database(root / "memory" / "bad.db", "soon corrupted")
    _make_database(other / "factory.db", "current")
    snapshot = create_backup(root, tmp_path / "backups")
    (snapshot / "data" / "memory" / "bad.db").write_bytes(content)

    with pytest.raises(sqlite3.DatabaseError):
        restore_backup(snapshot, other, mode="replace")
    assert _rows(other / "factory.db") == ["current"]
    assert not (other / "memory").exists()


def test_external_database_requires_explicit_restore_destination(tmp_path):
    root = tmp_path / "factory"
    root.mkdir()
    external = tmp_path / "data" / "custom.db"
    _make_database(external, "external")
    external.with_name("unrelated.txt").write_text("skip", encoding="utf-8")
    snapshot = create_backup(root, tmp_path / "backups", db_path=external)

    with pytest.raises(ValueError, match="db_path"):
        restore_backup(snapshot, root, mode="merge")
    copied = tmp_path / "restore" / "custom.db"
    restore_backup(snapshot, root, mode="merge", db_path=copied)
    assert _rows(copied) == ["external"]
    assert set(copied.parent.iterdir()) == {copied}


def test_restore_rejects_protected_paths_in_modified_manifest(tmp_path):
    root = tmp_path / "factory"
    _make_database(root / "factory.db", "valid")
    snapshot = create_backup(root, tmp_path / "backups")
    manifest_path = snapshot / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"].append("../outside.db")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    other = tmp_path / "destination"
    with pytest.raises(ValueError, match="Caminho inválido"):
        restore_backup(snapshot, other, mode="replace")
    assert not other.exists()


def test_backup_excludes_tracked_configs_and_memory_documents(tmp_path):
    root = tmp_path / "factory"
    tracked = ("config/share.yaml", "memory/versioned.json")
    untracked = ("config/local.yaml", "memory/local.json")
    for relative in tracked + untracked:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "--", *tracked], check=True)

    snapshot = create_backup(root, tmp_path / "backups")
    manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["files"] == list(untracked)


@pytest.mark.asyncio
async def test_scheduler_daily_backup_and_io_failure_isolation(tmp_path, monkeypatch, caplog):
    from factory import scheduler

    backup_dir = tmp_path / "daily"
    db_path = tmp_path / "factory.db"
    runs = []

    async def recover(db):
        runs.append(db)
        return {"recovered": 1, "failed": 0}

    monkeypatch.setattr(scheduler, "recover_pending", recover)
    real_backup = scheduler.create_backup

    def unavailable(*args, **kwargs):
        raise PermissionError("Detalhe privado da falha de backup")

    monkeypatch.setattr(scheduler, "create_backup", unavailable)
    first = await scheduler.run_cycle(db_path, office_root=tmp_path, backup_dir=backup_dir)
    assert first["recovered"] == 1 and first["failed"] == 0
    assert "Backup diário falhou (PermissionError)" in caplog.text
    assert "Detalhe privado" not in caplog.text

    monkeypatch.setattr(scheduler, "create_backup", real_backup)
    await scheduler.run_cycle(db_path, office_root=tmp_path, backup_dir=backup_dir)
    published = list(backup_dir.glob("factory-backup-*"))
    assert len(published) == 1 and (published[0] / "manifest.json").is_file()

    monkeypatch.setattr(scheduler, "create_backup", lambda *args, **kwargs: pytest.fail("Backup diário duplicado"))
    await scheduler.run_cycle(db_path, office_root=tmp_path, backup_dir=backup_dir)
    assert runs == [db_path] * 3
