"""Entrada para `adk web agents`, com aprovação antes das chamadas aos agentes."""

import os
from pathlib import Path

from factory.telemetry import configure_phoenix
from factory.workflow import build_app

configure_phoenix()
database = Path(os.getenv("FACTORY_DB_PATH", "factory.db"))
app = build_app(database, app_name="factory_app", default_with_agents=True)
root_agent = app.root_agent
