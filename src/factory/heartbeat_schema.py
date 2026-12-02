"""Schema Pydantic v2 para validação estrita de `config/heartbeats.yaml`."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

HeartbeatTrigger = Literal["interval", "new_task", "mention", "manual", "approval_decision"]
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class HeartbeatDefinition(BaseModel):
    """Definição validada de um gatilho operacional da fábrica."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    name: str = Field(min_length=1, max_length=64)
    trigger: HeartbeatTrigger
    schedule: str | None = None
    agentName: str = Field(
        min_length=1,
        max_length=64,
        validation_alias=AliasChoices("agentName", "agent_name"),
    )
    enabled: bool = True
    maxTurns: int = Field(
        default=1,
        ge=1,
        le=50,
        validation_alias=AliasChoices("maxTurns", "max_turns"),
    )
    timeoutSeconds: int = Field(
        default=60,
        ge=5,
        le=3600,
        validation_alias=AliasChoices("timeoutSeconds", "timeout_seconds"),
    )

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or not _SLUG_RE.fullmatch(cleaned):
            raise ValueError("name deve ser um slug não-vazio (a-z, 0-9, -, _).")
        return cleaned

    @field_validator("agentName")
    @classmethod
    def _validate_agent_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("agentName não pode ser vazio.")
        return cleaned

    @field_validator("schedule")
    @classmethod
    def _normalize_schedule(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @model_validator(mode="after")
    def _require_interval_schedule(self) -> HeartbeatDefinition:
        if self.trigger == "interval" and not self.schedule:
            raise ValueError("schedule é obrigatório quando trigger == 'interval'.")
        return self


class HeartbeatsConfig(BaseModel):
    """Conjunto validado de heartbeats com unicidade de nomes."""

    model_config = ConfigDict(extra="forbid")

    heartbeats: list[HeartbeatDefinition] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_names(self) -> HeartbeatsConfig:
        seen: set[str] = set()
        for item in self.heartbeats:
            if item.name in seen:
                raise ValueError(f"Nome de heartbeat duplicado: {item.name!r}")
            seen.add(item.name)
        return self


def load_heartbeats_config(path: Path) -> HeartbeatsConfig:
    """Lê e valida `heartbeats.yaml` em UTF-8 sem BOM."""
    target = Path(path)
    raw_bytes = target.read_bytes()
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        raise ValueError(f"Arquivo com BOM UTF-8 não permitido: {target}")
    data = yaml.safe_load(raw_bytes.decode("utf-8"))
    if data is None:
        return HeartbeatsConfig(heartbeats=[])
    if isinstance(data, list):
        return HeartbeatsConfig(heartbeats=data)
    if isinstance(data, dict):
        return HeartbeatsConfig.model_validate(data)
    raise ValueError("heartbeats.yaml deve conter um objeto {heartbeats: [...]} ou lista.")
