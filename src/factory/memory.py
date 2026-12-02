"""Memória entre sessões, isolada por aplicação e usuário, com índice FTS5."""

import asyncio
import re
import sqlite3
from concurrent.futures import ProcessPoolExecutor
from collections.abc import Callable, Sequence
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

import aiosqlite
from google.adk.memory import BaseMemoryService
from google.adk.memory.base_memory_service import SearchMemoryResponse
from google.adk.memory.memory_entry import MemoryEntry
from google.adk.sessions import Session
from google.genai import types

from .db import SQLITE_TIMEOUT


_LOCAL_MODELS: dict[str, object] = {}
_UNAVAILABLE_LOCAL_MODELS: set[str] = set()


def _encode_local_embedding(model_name: str, text: str) -> list[float] | None:
    """Executa o modelo local dentro do worker, sem carregar pesos no processo web."""
    if model_name in _UNAVAILABLE_LOCAL_MODELS:
        return None
    model = _LOCAL_MODELS.get(model_name)
    if model is None:
        try:
            from sentence_transformers import SentenceTransformer

            model = SentenceTransformer(model_name, device="cpu", local_files_only=True)
        except (ImportError, OSError, RuntimeError):
            # O extra de vetores e os pesos são opcionais; FTS5 continua disponível.
            _UNAVAILABLE_LOCAL_MODELS.add(model_name)
            return None
        _LOCAL_MODELS[model_name] = model
    try:
        return model.encode(text).tolist()
    except (OSError, RuntimeError):
        _LOCAL_MODELS.pop(model_name, None)
        _UNAVAILABLE_LOCAL_MODELS.add(model_name)
        return None


class VectorBackend(Protocol):
    async def upsert(self, *, app_name: str, user_id: str, session_id: str,
                     event_id: str, text: str) -> None: ...

    async def search(self, *, app_name: str, user_id: str,
                     query: str) -> list[tuple[str, str]]: ...


_SCHEMA = """
CREATE TABLE IF NOT EXISTS factory_memories (
    id INTEGER PRIMARY KEY,
    app_name TEXT NOT NULL,
    user_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    author TEXT,
    timestamp TEXT,
    content_json TEXT NOT NULL,
    body TEXT NOT NULL,
    UNIQUE(app_name, user_id, session_id, event_id)
);
CREATE VIRTUAL TABLE IF NOT EXISTS factory_memories_fts
USING fts5(body, content='factory_memories', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS factory_memories_insert AFTER INSERT ON factory_memories BEGIN
    INSERT INTO factory_memories_fts(rowid, body) VALUES (new.id, new.body);
END;
CREATE TRIGGER IF NOT EXISTS factory_memories_delete AFTER DELETE ON factory_memories BEGIN
    INSERT INTO factory_memories_fts(factory_memories_fts, rowid, body)
    VALUES ('delete', old.id, old.body);
END;
CREATE TRIGGER IF NOT EXISTS factory_memories_update AFTER UPDATE ON factory_memories BEGIN
    INSERT INTO factory_memories_fts(factory_memories_fts, rowid, body)
    VALUES ('delete', old.id, old.body);
    INSERT INTO factory_memories_fts(rowid, body) VALUES (new.id, new.body);
END;
"""


class SQLiteMemoryService(BaseMemoryService):
    def __init__(self, db_path: Path, vector_backend: VectorBackend | None = None):
        self.db_path = Path(db_path)
        self.vector_backend = vector_backend

    async def _initialize(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.db_path, timeout=SQLITE_TIMEOUT) as db:
            async with db.execute("PRAGMA journal_mode=WAL") as cursor:
                if (await cursor.fetchone())[0].lower() != "wal":
                    raise RuntimeError("Não foi possível ativar WAL para a memória.")
            await db.executescript(_SCHEMA)
            await db.commit()

    async def add_session_to_memory(self, session: Session) -> None:
        await self._initialize()
        async with aiosqlite.connect(self.db_path, timeout=SQLITE_TIMEOUT) as db:
            for event in session.events:
                if not event.content or not event.content.parts:
                    continue
                parts = [part for part in event.content.parts if part.text and not part.thought]
                if not parts:
                    continue
                body = " ".join(part.text for part in parts)
                content = types.Content(role=event.content.role, parts=parts)
                timestamp = datetime.fromtimestamp(event.timestamp, timezone.utc).isoformat()
                await db.execute(
                    """INSERT INTO factory_memories
                       (app_name, user_id, session_id, event_id, author, timestamp, content_json, body)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(app_name, user_id, session_id, event_id) DO UPDATE SET
                         author=excluded.author, timestamp=excluded.timestamp,
                         content_json=excluded.content_json, body=excluded.body""",
                    (session.app_name, session.user_id, session.id, event.id, event.author,
                     timestamp, content.model_dump_json(), body),
                )
            await db.commit()
        if self.vector_backend is not None:
            for event in session.events:
                if event.content and event.content.parts:
                    body = " ".join(
                        part.text for part in event.content.parts if part.text and not part.thought
                    )
                    if body:
                        await self.vector_backend.upsert(
                            app_name=session.app_name, user_id=session.user_id,
                            session_id=session.id, event_id=event.id, text=body,
                        )

    async def search_memory(
        self, *, app_name: str, user_id: str, query: str
    ) -> SearchMemoryResponse:
        await self._initialize()
        tokens = re.findall(r"\w+", query, flags=re.UNICODE)
        expression = " OR ".join(f'"{word}"' for word in tokens)
        rows = []
        async with aiosqlite.connect(self.db_path, timeout=SQLITE_TIMEOUT) as db:
            if expression:
                async with db.execute(
                    """SELECT m.session_id, m.event_id, m.author, m.timestamp, m.content_json
                       FROM factory_memories_fts f
                       JOIN factory_memories m ON m.id = f.rowid
                       WHERE factory_memories_fts MATCH ? AND m.app_name = ? AND m.user_id = ?
                       ORDER BY bm25(factory_memories_fts) LIMIT 10""",
                    (expression, app_name, user_id),
                ) as cursor:
                    rows = await cursor.fetchall()
            if self.vector_backend is not None:
                matches = await self.vector_backend.search(
                    app_name=app_name, user_id=user_id, query=query
                )
                seen = {(row[0], row[1]) for row in rows}
                for session_id, event_id in matches:
                    if (session_id, event_id) in seen:
                        continue
                    async with db.execute(
                        """SELECT session_id, event_id, author, timestamp, content_json
                           FROM factory_memories WHERE app_name = ? AND user_id = ?
                           AND session_id = ? AND event_id = ?""",
                        (app_name, user_id, session_id, event_id),
                    ) as cursor:
                        row = await cursor.fetchone()
                    if row:
                        rows.append(row)
                        seen.add((session_id, event_id))
                    if len(rows) >= 10:
                        break
        return SearchMemoryResponse(memories=[
            MemoryEntry(id=event_id, author=author, timestamp=timestamp,
                        content=types.Content.model_validate_json(content_json))
            for _, event_id, author, timestamp, content_json in rows[:10]
        ])


class CPUEmbedder:
    """Executa embeddings CPU num processo dedicado e criado somente no primeiro uso."""

    def __init__(self, model: str = "all-MiniLM-L6-v2", *, max_workers: int = 1):
        if max_workers < 1:
            raise ValueError("O número de workers deve ser positivo.")
        self.model_name = model
        self.max_workers = max_workers
        self._executor: ProcessPoolExecutor | None = None

    def _get_executor(self) -> ProcessPoolExecutor:
        if self._executor is None:
            self._executor = ProcessPoolExecutor(max_workers=self.max_workers)
        return self._executor

    async def encode_async(self, text: str) -> Sequence[float] | None:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._get_executor(), _encode_local_embedding, self.model_name, text
        )

    def close(self) -> None:
        """Encerra o pool, se ele chegou a ser inicializado."""
        if self._executor is not None:
            self._executor.shutdown(wait=True, cancel_futures=True)
            self._executor = None

    async def aclose(self) -> None:
        """Fecha o pool sem bloquear o event loop que atende o painel."""
        await asyncio.to_thread(self.close)


class SQLiteVecBackend:
    """Camada opcional sqlite-vec; o embedder pode ser trocado por um determinístico."""

    def __init__(self, db_path: Path, embedder: Callable[[str], Sequence[float]] | None = None,
                 dimensions: int = 384):
        if dimensions < 1:
            raise ValueError("A dimensão do vetor deve ser positiva.")
        self.db_path = Path(db_path)
        self.embedder = embedder if embedder is not None else CPUEmbedder()
        self.dimensions = dimensions

    async def _encode(self, text: str) -> Sequence[float] | None:
        async_encoder = getattr(self.embedder, "encode_async", None)
        if async_encoder is not None:
            return await async_encoder(text)
        assert callable(self.embedder)
        return await asyncio.to_thread(self.embedder, text)

    def _connection(self) -> sqlite3.Connection:
        import sqlite_vec

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.db_path, timeout=SQLITE_TIMEOUT)
        try:
            db.enable_load_extension(True)
            sqlite_vec.load(db)
            db.enable_load_extension(False)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS factory_vector_keys (
                id INTEGER PRIMARY KEY, app_name TEXT NOT NULL, user_id TEXT NOT NULL,
                session_id TEXT NOT NULL, event_id TEXT NOT NULL,
                UNIQUE(app_name, user_id, session_id, event_id)
            )""")
            db.execute(f"""CREATE VIRTUAL TABLE IF NOT EXISTS factory_vectors
                USING vec0(embedding FLOAT[{self.dimensions}])""")
            return db
        except (sqlite3.Error, OSError):
            db.close()
            raise

    async def upsert(self, *, app_name: str, user_id: str, session_id: str,
                     event_id: str, text: str) -> None:
        vector = await self._encode(text)
        if vector is None:
            return
        await asyncio.to_thread(
            self._upsert, app_name, user_id, session_id, event_id, vector
        )

    def _upsert(self, app_name: str, user_id: str, session_id: str,
                event_id: str, vector: Sequence[float]) -> None:
        import sqlite_vec

        vector = list(vector)
        if len(vector) != self.dimensions:
            raise ValueError("Dimensão inesperada do embedding.")
        with closing(self._connection()) as db, db:
            db.execute("""INSERT OR IGNORE INTO factory_vector_keys
                (app_name,user_id,session_id,event_id) VALUES (?,?,?,?)""",
                (app_name, user_id, session_id, event_id))
            key = db.execute("""SELECT id FROM factory_vector_keys WHERE app_name=?
                AND user_id=? AND session_id=? AND event_id=?""",
                (app_name, user_id, session_id, event_id)).fetchone()[0]
            db.execute("DELETE FROM factory_vectors WHERE rowid=?", (key,))
            db.execute("INSERT INTO factory_vectors(rowid,embedding) VALUES (?,?)",
                       (key, sqlite_vec.serialize_float32(vector)))

    async def search(self, *, app_name: str, user_id: str,
                     query: str) -> list[tuple[str, str]]:
        vector = await self._encode(query)
        if vector is None:
            return []
        return await asyncio.to_thread(self._search, app_name, user_id, vector)

    def _search(self, app_name: str, user_id: str,
                vector: Sequence[float]) -> list[tuple[str, str]]:
        import sqlite_vec

        vector = list(vector)
        if len(vector) != self.dimensions:
            raise ValueError("Dimensão inesperada do embedding.")
        with closing(self._connection()) as db, db:
            count = db.execute("SELECT count(*) FROM factory_vector_keys").fetchone()[0]
            if not count:
                return []
            return db.execute(
                """SELECT k.session_id,k.event_id FROM factory_vectors v
                   JOIN factory_vector_keys k ON k.id=v.rowid
                   WHERE v.embedding MATCH ? AND k=? AND k.app_name=? AND k.user_id=?
                   ORDER BY v.distance LIMIT 10""",
                (sqlite_vec.serialize_float32(vector), count, app_name, user_id),
            ).fetchall()
