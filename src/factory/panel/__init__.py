"""Pacote modular da API REST local do painel da fábrica."""

from __future__ import annotations

from .catalog import register_catalog_routes
from .common import (
    ApiError,
    ApprovalDecision,
    BatchRejectRequest,
    ChatRequest,
    OfficeCycleRequest,
    TaskCreate,
    TaskPatch,
)
from .usage import register_usage_routes
from .workspace import register_workspace_routes

__all__ = [
    "ApiError",
    "ApprovalDecision",
    "BatchRejectRequest",
    "ChatRequest",
    "OfficeCycleRequest",
    "TaskCreate",
    "TaskPatch",
    "register_catalog_routes",
    "register_usage_routes",
    "register_workspace_routes",
]
