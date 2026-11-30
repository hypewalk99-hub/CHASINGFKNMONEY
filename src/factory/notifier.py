"""Notificações locais em JSON Lines, deduplicadas pelo SQLite."""

import json
import os
from pathlib import Path

import aiosqlite

from .db import SQLITE_TIMEOUT


def _append_notification(path: Path, dedupe_key: str, message: str) -> bool:
    record = {"dedupe_key": dedupe_key, "message": message}
    encoded_line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    with path.open("a+b") as notifications:
        # Um processo pode morrer depois da escrita e antes do commit no SQLite.
        # Reconheça a linha já gravada e descarte uma eventual escrita incompleta.
        notifications.seek(0)
        offset = 0
        for line in notifications:
            if not line.endswith(b"\n"):
                notifications.truncate(offset)
                break
            if json.loads(line)["dedupe_key"] == dedupe_key:
                os.fsync(notifications.fileno())
                return False
            offset += len(line)

        notifications.seek(0, os.SEEK_END)
        notifications.write(encoded_line)
        notifications.flush()
        os.fsync(notifications.fileno())
    return True


async def send_notification(db_path: Path, *, dedupe_key: str, message: str) -> bool:
    """Grava uma linha para a chave e informa se houve uma nova escrita."""
    async with aiosqlite.connect(db_path, timeout=SQLITE_TIMEOUT) as db:
        async with db.execute(
            "INSERT OR IGNORE INTO sent_notifications (dedupe_key) VALUES (?)",
            (dedupe_key,),
        ) as cursor:
            inserted = cursor.rowcount == 1

        written = False
        if inserted:
            written = _append_notification(
                db_path.with_name("notifications.jsonl"), dedupe_key, message
            )
        await db.commit()
    return written
