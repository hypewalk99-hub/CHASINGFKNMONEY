"""Rotas REST de controle do Escritório (pausa, foco da equipe e quarentena 24h)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Literal

from fastapi import FastAPI
from pydantic import BaseModel, Field

from ..office_control import (
    get_office_control,
    list_quarantined_targets,
    quarantine_target,
    release_quarantine,
    set_office_control,
)
from ..secrets_scanner import mask_secrets
from .common import ApiError


class OfficeControlUpdate(BaseModel):
    paused: bool | None = None
    pauseReason: str | None = Field(default=None, max_length=300)
    focusMode: Literal["balanced", "evolution", "tools", "manual_only"] | None = None


class QuarantineRequest(BaseModel):
    targetKey: str = Field(min_length=1, max_length=120)
    targetLabel: str | None = Field(default=None, max_length=200)
    targetKind: str = Field(default="skill", max_length=40)
    hours: float = Field(default=24.0, gt=0, le=720)
    reason: str | None = Field(default=None, max_length=300)


def register_control_routes(app: FastAPI, root: Path, database: Path) -> None:
    """Registra endpoints de controle operacional do Escritório Vivo."""

    @app.get("/api/office/control")
    async def read_office_control():
        return await asyncio.to_thread(get_office_control, database, root)

    @app.post("/api/office/control")
    async def update_office_control(body: OfficeControlUpdate):
        return await asyncio.to_thread(
            set_office_control,
            database,
            office_root=root,
            paused=body.paused,
            pause_reason=body.pauseReason,
            focus_mode=body.focusMode,
        )

    @app.post("/api/office/quarantine")
    async def add_quarantine(body: QuarantineRequest):
        try:
            entry = await asyncio.to_thread(
                quarantine_target,
                database,
                body.targetKey,
                target_label=body.targetLabel or body.targetKey,
                target_kind=body.targetKind,
                hours=body.hours,
                reason=body.reason or "Quarentena manual pelo operador.",
            )
        except ValueError as err:
            raise ApiError(400, "INVALID_QUARANTINE_TARGET", str(err)) from err
        items = await asyncio.to_thread(list_quarantined_targets, database)
        return {"quarantined": entry, "quarantines": items}

    @app.delete("/api/office/quarantine/{target_key}")
    async def remove_quarantine(target_key: str):
        released = await asyncio.to_thread(release_quarantine, database, target_key)
        items = await asyncio.to_thread(list_quarantined_targets, database)
        return {"released": released, "targetKey": mask_secrets(target_key), "quarantines": items}
