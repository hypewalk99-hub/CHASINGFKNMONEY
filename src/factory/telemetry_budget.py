"""Telemetria leve (0-LLM) de atividade dos especialistas e controle de cota."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import sqlite3
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import asynccontextmanager, closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from .db import SQLITE_TIMEOUT

SPECIALISTS: tuple[str, ...] = (
    "triagem",
    "pesquisador",
    "estudioso",
    "coder",
    "revisor",
    "agent-factory",
    "scheduler",
)

DEFAULT_MAX_CALLS_PER_MISSION = 20
logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_activity (
    agent_name TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK(status IN ('idle', 'working', 'waiting_approval', 'rate_limited', 'error')),
    model_alias TEXT NOT NULL DEFAULT '',
    task_summary TEXT NOT NULL DEFAULT '',
    free_calls INTEGER NOT NULL DEFAULT 0,
    ollama_calls INTEGER NOT NULL DEFAULT 0,
    paid_calls INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
"""

_USAGE_SCHEMA = """CREATE TABLE IF NOT EXISTS model_usage (
    dedupe_key TEXT NOT NULL UNIQUE,
    recorded_at TEXT NOT NULL,
    routine_id TEXT NOT NULL,
    alias TEXT NOT NULL,
    route TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cost_usd REAL NOT NULL,
    cooldown_until TEXT NOT NULL
)"""


class BudgetExceededError(RuntimeError):
    """Freio de orçamento atingido antes de consumir cota adicional."""


def check_budget(calls_used: int, max_calls: int = DEFAULT_MAX_CALLS_PER_MISSION) -> None:
    if calls_used >= max_calls:
        raise BudgetExceededError(
            f"Limite de chamadas atingido ({calls_used}/{max_calls}); aprovação humana necessária."
        )


class CircuitOpenError(RuntimeError):
    """A chamada foi recusada porque o circuito do alias está aberto."""


@dataclass
class _AliasCircuit:
    state: str = "closed"
    failures: list[float] | None = None
    opened_at: float = 0.0
    probe_in_flight: bool = False


class AliasCircuitBreaker:
    """Circuit breaker em memória, isolado por alias do LiteLLM."""

    def __init__(self, failure_threshold: int = 20, window_seconds: float = 10.0,
                 cooldown_seconds: float = 30.0, *, clock=time.monotonic) -> None:
        if failure_threshold < 1 or window_seconds <= 0 or cooldown_seconds <= 0:
            raise ValueError("Parâmetros do circuit breaker devem ser positivos.")
        self.failure_threshold = failure_threshold
        self.window_seconds = window_seconds
        self.cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._lock = threading.RLock()
        self._circuits: dict[str, _AliasCircuit] = {}

    def _get(self, alias: str) -> _AliasCircuit:
        return self._circuits.setdefault(alias, _AliasCircuit(failures=[]))

    def _advance(self, circuit: _AliasCircuit, now: float) -> None:
        if circuit.state == "open" and now - circuit.opened_at >= self.cooldown_seconds:
            circuit.state = "half_open"
            circuit.probe_in_flight = False

    def before_call(self, alias: str) -> None:
        with self._lock:
            circuit = self._get(alias)
            now = self._clock()
            self._advance(circuit, now)
            if circuit.state == "open":
                raise CircuitOpenError(f"Circuito aberto para o alias {alias!r}.")
            if circuit.state == "half_open":
                if circuit.probe_in_flight:
                    raise CircuitOpenError(f"Sonda de recuperação já está em curso para {alias!r}.")
                circuit.probe_in_flight = True

    def record_success(self, alias: str) -> None:
        with self._lock:
            circuit = self._get(alias)
            if circuit.state == "half_open":
                circuit.state = "closed"
                circuit.probe_in_flight = False
                circuit.failures = []

    def record_failure(self, alias: str, error: object) -> None:
        status = _http_status(error)
        with self._lock:
            circuit = self._get(alias)
            now = self._clock()
            self._advance(circuit, now)
            if circuit.state == "half_open":
                circuit.state = "open"
                circuit.opened_at = now
                circuit.probe_in_flight = False
                return
            if status not in {429, 503}:
                return
            failures = circuit.failures if circuit.failures is not None else []
            cutoff = now - self.window_seconds
            failures[:] = [failed_at for failed_at in failures if failed_at > cutoff]
            failures.append(now)
            circuit.failures = failures
            if len(failures) >= self.failure_threshold:
                circuit.state = "open"
                circuit.opened_at = now
                circuit.probe_in_flight = False

    def state(self, alias: str) -> str:
        with self._lock:
            circuit = self._get(alias)
            self._advance(circuit, self._clock())
            return circuit.state

    def cooldown_active(self, alias: str) -> bool:
        return self.state(alias) == "open"

    def reset(self) -> None:
        with self._lock:
            self._circuits.clear()


def _http_status(error: object) -> int | None:
    status = getattr(error, "status_code", None)
    if status is None:
        status = getattr(error, "code", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


_alias_circuit_breaker = AliasCircuitBreaker()


def configure_alias_circuit_breaker(*, failure_threshold: int = 20,
                                    window_seconds: float = 10.0,
                                    cooldown_seconds: float = 30.0) -> AliasCircuitBreaker:
    """Configura e instala o breaker padrão; também útil para testes."""
    global _alias_circuit_breaker
    _alias_circuit_breaker = AliasCircuitBreaker(
        failure_threshold, window_seconds, cooldown_seconds
    )
    return _alias_circuit_breaker


def alias_circuit_state(alias: str) -> str:
    return _alias_circuit_breaker.state(alias)


def alias_cooldown_active(alias: str) -> bool:
    """Indica cooldown efetivo; após o prazo, a próxima chamada é half-open."""
    return _alias_circuit_breaker.cooldown_active(alias)


def _classify_tier(model_alias: str) -> str | None:
    parts = re.split(r"[^a-z0-9]+", model_alias.casefold())
    if "ollama" in parts:
        return "ollama"
    if "free" in parts:
        return "free"
    if "paid" in parts or "pro" in parts:
        return "paid"
    return None


def record_agent_activity(
    db_path: Path,
    agent_name: str,
    status: str,
    *,
    model_alias: str = "",
    task_summary: str = "",
    calls_delta: int = 0,
    requested_alias: str = "",
    cycle_event: str = "",
    usage: _Usage | None = None,
) -> None:
    """Atualiza o estado e contadores de cota de um especialista em SQLite WAL."""
    db_path = Path(db_path)
    if not db_path.parent.exists():
        return
    tier = _classify_tier(model_alias) or _classify_tier(requested_alias) or "free"
    free_inc = calls_delta if tier == "free" else 0
    ollama_inc = calls_delta if tier == "ollama" else 0
    paid_inc = calls_delta if tier == "paid" else 0
    now = datetime.now(timezone.utc).isoformat()
    summary = task_summary[:240]
    started_at = now if cycle_event == "start" else ""
    finished_at = now if cycle_event == "finish" else ""
    with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(_SCHEMA)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(agent_activity)")}
        for column in ("started_at", "finished_at"):
            if column not in columns:
                conn.execute(f"ALTER TABLE agent_activity ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        conn.execute(
            """INSERT INTO agent_activity
               (agent_name, status, model_alias, task_summary, free_calls, ollama_calls,
                paid_calls, updated_at, started_at, finished_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(agent_name) DO UPDATE SET
                   status=CASE WHEN ? = 'call' THEN agent_activity.status ELSE excluded.status END,
                   model_alias=CASE WHEN excluded.model_alias != '' OR excluded.started_at != ''
                       THEN excluded.model_alias ELSE agent_activity.model_alias END,
                   task_summary=CASE WHEN excluded.task_summary != '' THEN excluded.task_summary ELSE agent_activity.task_summary END,
                   free_calls=agent_activity.free_calls + excluded.free_calls,
                   ollama_calls=agent_activity.ollama_calls + excluded.ollama_calls,
                   paid_calls=agent_activity.paid_calls + excluded.paid_calls,
                   updated_at=excluded.updated_at,
                   started_at=COALESCE(NULLIF(excluded.started_at, ''), agent_activity.started_at),
                   finished_at=CASE WHEN excluded.started_at != '' THEN ''
                       ELSE COALESCE(NULLIF(excluded.finished_at, ''), agent_activity.finished_at) END""",
            (agent_name, status, model_alias[:160], summary, free_inc, ollama_inc,
             paid_inc, now, started_at, finished_at, cycle_event),
        )
        if usage is not None:
            _save_usage(conn, usage)


@dataclass
class _Cycle:
    db_path: Path
    agent_name: str
    summary: str
    failed: bool = False

    def record(self, status: str, **fields) -> None:
        try:
            record_agent_activity(self.db_path, self.agent_name, status, **fields)
        except sqlite3.Error as exc:
            logger.warning("Falha na telemetria de %s (%s).", self.agent_name, type(exc).__name__)


_active_cycle: ContextVar[_Cycle | None] = ContextVar("agent_activity_cycle", default=None)
_usage_scope: ContextVar[tuple[Path, str] | None] = ContextVar("model_usage_scope", default=None)


@asynccontextmanager
async def track_agent_cycle(db_path: Path, agent_name: str, summary: str):
    cycle = _Cycle(db_path, agent_name, summary)
    await asyncio.to_thread(cycle.record, "working", task_summary=summary, cycle_event="start")
    token = _active_cycle.set(cycle)
    completed = False
    try:
        yield cycle
        completed = True
    finally:
        _active_cycle.reset(token)
        status = "idle" if completed and not cycle.failed else "error"
        await asyncio.to_thread(cycle.record, status, task_summary=cycle.summary, cycle_event="finish")


@dataclass(frozen=True)
class _Usage:
    dedupe_key: str
    routine_id: str
    alias: str
    route: str
    recorded_at: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    cooldown_until: str


def _save_usage(conn: sqlite3.Connection, usage: _Usage) -> None:
    conn.execute(_USAGE_SCHEMA)
    conn.execute("CREATE INDEX IF NOT EXISTS model_usage_time ON model_usage(recorded_at)")
    conn.execute(
        """INSERT INTO model_usage
           (dedupe_key, routine_id, alias, route, recorded_at,
            input_tokens, output_tokens, cost_usd, cooldown_until)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(dedupe_key) DO NOTHING""",
        (usage.dedupe_key, usage.routine_id, usage.alias, usage.route, usage.recorded_at,
         usage.input_tokens, usage.output_tokens, usage.cost_usd, usage.cooldown_until),
    )


def _record_usage(db_path: Path, usage: _Usage) -> None:
    try:
        with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn, conn:
            conn.execute("PRAGMA journal_mode=WAL")
            _save_usage(conn, usage)
    except sqlite3.Error as exc:
        logger.warning("Falha na telemetria de uso (%s).", type(exc).__name__)


@contextmanager
def model_usage_scope(db_path: Path, routine_id: str) -> Iterator[None]:
    """Associa chamadas a uma sessão sem alterar o seu estado de atividade."""
    token = _usage_scope.set((db_path, routine_id))
    try:
        yield
    finally:
        _usage_scope.reset(token)


@contextmanager
def open_model_usage(db_path: Path) -> Iterator[sqlite3.Connection | None]:
    """Abre somente para leitura o histórico observado, quando disponível."""
    if not db_path.is_file():
        yield None
        return
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=SQLITE_TIMEOUT)) as conn:
        conn.row_factory = sqlite3.Row
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='model_usage'"
        ).fetchone()
        yield conn if exists else None


def _token_count(usage: object, name: str, alternate: str) -> int:
    if isinstance(usage, Mapping):
        value = usage.get(name, usage.get(alternate))
    else:
        value = getattr(usage, name, getattr(usage, alternate, None))
    return value if type(value) is int and 0 < value <= (2**31 - 1) else 0


def _proxy_cost(value: object) -> float:
    if not isinstance(value, (str, int, float)):
        return 0.0
    try:
        cost = float(value)
    except (ValueError, OverflowError):
        return 0.0
    return cost if math.isfinite(cost) and cost > 0 else 0.0


def _retry_until(error: object, now: datetime) -> str:
    response = getattr(error, "response", None)
    status = getattr(error, "status_code", getattr(error, "code", None))
    if status is None:
        status = getattr(response, "status_code", None)
    if status not in {429, 503}:
        return ""
    headers = getattr(response, "headers", None) or getattr(error, "headers", None)
    retry_after = headers.get("retry-after") if headers is not None else None
    if not isinstance(retry_after, str):
        return ""
    retry_after = retry_after.strip()
    if retry_after.isdecimal() and len(retry_after) <= 9:
        until = now + timedelta(seconds=int(retry_after))
    else:
        try:
            until = parsedate_to_datetime(retry_after).astimezone(timezone.utc)
        except (ValueError, OverflowError):
            return ""
    return until.isoformat() if until > now else ""


@dataclass
class _ModelCall:
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0

    def observe(
        self, model: object, headers: Mapping[str, str] | None = None, *, usage: object = None,
    ) -> None:
        self.input_tokens = _token_count(usage, "prompt_tokens", "input_tokens")
        self.output_tokens = _token_count(usage, "completion_tokens", "output_tokens")
        requested = self.model
        if isinstance(model, str) and model:
            self.model = model
        if not headers:
            return
        self.cost_usd = _proxy_cost(headers.get("x-litellm-response-cost"))
        group = headers.get("x-litellm-model-group", "")
        base = headers.get("x-litellm-model-api-base", "")
        if re.match(r"https?://(?:127\.0\.0\.1|localhost|\[::1\]):11434(?:/|$)", base, re.I):
            if _classify_tier(self.model) != "ollama":
                self.model = f"ollama/{self.model}"
        elif _classify_tier(group) and (self.model == requested or not _classify_tier(self.model)):
            self.model = group


def _finish_model_call(requested_alias: str, call: _ModelCall, error: object) -> None:
    cycle = _active_cycle.get()
    scope = _usage_scope.get()
    if cycle is None and scope is None:
        return
    now = datetime.now(timezone.utc)
    routine_id = scope[1] if scope is not None else cycle.agent_name
    usage = _Usage(
        uuid4().hex, routine_id, requested_alias, call.model, now.isoformat(),
        call.input_tokens, call.output_tokens, call.cost_usd, _retry_until(error, now),
    )
    if cycle is not None:
        cycle_usage = usage if scope is None or scope[0] == cycle.db_path else None
        cycle.record("working", model_alias=call.model, requested_alias=requested_alias,
                     calls_delta=1, cycle_event="call", usage=cycle_usage)
    if scope is not None and (cycle is None or scope[0] != cycle.db_path):
        _record_usage(scope[0], usage)


@contextmanager
def track_model_call(requested_alias: str) -> Iterator[_ModelCall]:
    """Conta uma tentativa ao proxy e usa a rota retornada quando identificável."""
    _alias_circuit_breaker.before_call(requested_alias)
    call = _ModelCall(requested_alias)
    try:
        yield call
    finally:
        error = sys.exception()
        if error is None:
            _alias_circuit_breaker.record_success(requested_alias)
        else:
            _alias_circuit_breaker.record_failure(requested_alias, error)
        _finish_model_call(requested_alias, call, error)


@asynccontextmanager
async def track_async_model_call(requested_alias: str):
    """Registra a chamada ADK sem bloquear o event loop com escrita SQLite."""
    _alias_circuit_breaker.before_call(requested_alias)
    call = _ModelCall(requested_alias)
    try:
        yield call
    finally:
        error = sys.exception()
        if error is None:
            _alias_circuit_breaker.record_success(requested_alias)
        else:
            _alias_circuit_breaker.record_failure(requested_alias, error)
        if _active_cycle.get() is not None or _usage_scope.get() is not None:
            await asyncio.to_thread(_finish_model_call, requested_alias, call,
                                    error)


def get_office_activity(db_path: Path) -> list[dict[str, Any]]:
    """Retorna o estado atual de todos os especialistas do escritório."""
    db_path = Path(db_path)
    by_name: dict[str, dict[str, Any]] = {}
    if db_path.exists():
        with closing(sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT)) as conn:
            has_activity = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_activity'"
            ).fetchone()
            if has_activity:
                conn.row_factory = sqlite3.Row
                for row in conn.execute("SELECT * FROM agent_activity"):
                    by_name[row["agent_name"]] = {"started_at": "", "finished_at": "", **dict(row)}
    result: list[dict[str, Any]] = []
    for name in SPECIALISTS:
        result.append(
            by_name.get(
                name,
                {
                    "agent_name": name,
                    "status": "idle",
                    "model_alias": "",
                    "task_summary": "",
                    "free_calls": 0,
                    "ollama_calls": 0,
                    "paid_calls": 0,
                    "updated_at": "",
                    "started_at": "",
                    "finished_at": "",
                },
            )
        )
    for name, item in by_name.items():
        if name not in SPECIALISTS:
            result.append(item)
    return result
