"""Rotas e persistência de Multi-Salas da Holding e postura de blindagem."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import yaml
from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict

from ..security_sandbox import get_security_posture
from .common import ApiError, _open_wal, _read_db, _tables

_DEFAULT_ROOMS = [
    {
        "id": "fabrica-24-7",
        "name": "Fábrica 24/7",
        "description": "Operação principal autônoma da Holding.",
        "default_mode": "self_build",
        "target_path": "sandbox/",
    },
    {
        "id": "clips-studio",
        "name": "Clips Studio",
        "description": "Sala de produção de clipes (somente leitura até liberação do CEO).",
        "default_mode": "observacao",
        "target_path": "sandbox/clips-studio",
    },
    {
        "id": "dark-studio",
        "name": "Dark Studio",
        "description": "Sala de canais dark (somente leitura até liberação do CEO).",
        "default_mode": "observacao",
        "target_path": "sandbox/dark-studio",
    },
]


class RoomModeUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["observacao", "self_build", "pausada"]


def _ensure_rooms_table(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(_open_wal(db_path)) as conn, conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS office_rooms_state (
                room_id TEXT PRIMARY KEY,
                mode TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                updated_by TEXT NOT NULL DEFAULT 'ceo'
            )
            """
        )


def _load_rooms_catalog(root: Path) -> list[dict]:
    cfg_path = root / "config" / "rooms.yaml"
    if not cfg_path.is_file():
        return list(_DEFAULT_ROOMS)
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8-sig"))
    items = raw.get("rooms") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        return list(_DEFAULT_ROOMS)
    result = []
    for item in items:
        if isinstance(item, dict) and item.get("id"):
            result.append(
                {
                    "id": str(item["id"]),
                    "name": str(item.get("name") or item["id"]),
                    "description": str(item.get("description") or ""),
                    "default_mode": str(item.get("default_mode") or "observacao"),
                    "target_path": str(item.get("target_path") or "sandbox/"),
                }
            )
    return result or list(_DEFAULT_ROOMS)


def list_office_rooms(root: Path, db_path: Path) -> list[dict]:
    """Lista todas as salas da Holding combinando config/rooms.yaml e estado persistido."""
    catalog = _load_rooms_catalog(root)
    overrides: dict[str, dict] = {}
    if db_path.is_file():
        with _read_db(db_path) as conn:
            if "office_rooms_state" in _tables(conn):
                for row in conn.execute("SELECT room_id, mode, updated_at, updated_by FROM office_rooms_state"):
                    overrides[str(row["room_id"])] = {
                        "mode": str(row["mode"]),
                        "updatedAt": str(row["updated_at"]),
                        "updatedBy": str(row["updated_by"]),
                    }
    rooms = []
    for item in catalog:
        ov = overrides.get(item["id"], {})
        mode = ov.get("mode") or item["default_mode"]
        rooms.append(
            {
                "id": item["id"],
                "name": item["name"],
                "description": item["description"],
                "mode": mode,
                "readonly": mode == "observacao",
                "targetPath": item["target_path"],
                "updatedAt": ov.get("updatedAt"),
                "updatedBy": ov.get("updatedBy", "config"),
            }
        )
    return rooms


def set_office_room_mode(
    root: Path,
    db_path: Path,
    room_id: str,
    mode: str,
    *,
    updated_by: str = "ceo",
) -> dict:
    """Altera o modo de uma sala após validar existência e postura mínima de blindagem."""
    rooms = list_office_rooms(root, db_path)
    target = next((r for r in rooms if r["id"] == room_id), None)
    if target is None:
        raise KeyError(f"Sala não encontrada: {room_id}")

    if mode == "self_build":
        posture = get_security_posture()
        if not posture.get("montyAvailable") and not posture.get("mxcAvailable"):
            raise PermissionError(
                "Postura de blindagem insuficiente para liberar escrita (Monty e mxc indisponíveis)."
            )

    _ensure_rooms_table(db_path)
    now_iso = datetime.now(timezone.utc).isoformat()
    with closing(_open_wal(db_path)) as conn, conn:
        conn.execute(
            """
            INSERT INTO office_rooms_state(room_id, mode, updated_at, updated_by)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(room_id) DO UPDATE SET
                mode = excluded.mode,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (room_id, mode, now_iso, updated_by),
        )
    return next(r for r in list_office_rooms(root, db_path) if r["id"] == room_id)


def register_room_routes(app: FastAPI, *, root: Path, database: Path) -> None:
    """Registra endpoints de Multi-Salas e postura de blindagem."""

    @app.get("/api/office/rooms")
    async def office_rooms() -> dict:
        return {
            "rooms": list_office_rooms(root, database),
            "securityPosture": get_security_posture(),
        }

    @app.post("/api/office/rooms/{room_id}/mode")
    async def update_office_room_mode(room_id: str, body: RoomModeUpdate) -> dict:
        try:
            room = set_office_room_mode(root, database, room_id, body.mode)
        except KeyError as exc:
            raise ApiError(404, "not_found", str(exc)) from exc
        except PermissionError as exc:
            raise ApiError(409, "security_posture_blocked", str(exc)) from exc
        return {
            "room": room,
            "rooms": list_office_rooms(root, database),
            "securityPosture": get_security_posture(),
        }
