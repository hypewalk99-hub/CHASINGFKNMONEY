"""Entrada do radar independente no `adk web agents`."""

import os
from pathlib import Path

from factory.estudioso import build_study_app

app = build_study_app(
    Path(os.getenv("FACTORY_DB_PATH", "factory.db")),
    Path(os.getenv("FACTORY_SANDBOX", "sandbox")),
)
root_agent = app.root_agent
