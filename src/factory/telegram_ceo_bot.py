"""Bot Telegram opcional do CEO (aiogram 3) para controle remoto da fábrica."""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import secrets
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import SQLITE_TIMEOUT
from .office_control import get_office_control, set_office_control
from .panel.common import _ensure_runtime_tables, _open_wal, _read_db, _tables
from .panel.control import apply_approval_decision
from .panel.queries import _office_snapshot
from .secrets_scanner import mask_secrets

try:
    from aiogram import Bot, Dispatcher, F, Router
    from aiogram.filters import Command
    from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

    HAS_AIOGRAM = True
except ImportError:  # pragma: no cover - extra opcional [telegram]
    Bot = None  # type: ignore[assignment]
    Dispatcher = None  # type: ignore[assignment]
    F = None  # type: ignore[assignment]
    Router = None  # type: ignore[assignment]
    Command = None  # type: ignore[assignment]
    CallbackQuery = Any  # type: ignore[misc,assignment]
    InlineKeyboardButton = Any  # type: ignore[misc,assignment]
    InlineKeyboardMarkup = Any  # type: ignore[misc,assignment]
    Message = Any  # type: ignore[misc,assignment]
    HAS_AIOGRAM = False

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class TelegramCeoConfig:
    """Configuração carregada do ambiente para o Bot Telegram do CEO."""

    token: str
    ceo_chat_id: str
    poll_interval_seconds: float = 5.0


def load_telegram_config() -> TelegramCeoConfig | None:
    """Retorna a configuração do bot somente quando token e chat ID estiverem definidos."""
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (os.getenv("TELEGRAM_CEO_CHAT_ID") or "").strip()
    if not token or not chat_id:
        return None
    raw_interval = (os.getenv("TELEGRAM_POLL_INTERVAL_SECONDS") or "").strip()
    interval = 5.0
    if raw_interval:
        try:
            parsed = float(raw_interval)
            if parsed >= 1.0:
                interval = parsed
        except ValueError:
            pass
    return TelegramCeoConfig(token=token, ceo_chat_id=chat_id, poll_interval_seconds=interval)


def is_authorized_chat(chat_id: int | str | None, expected_chat_id: str) -> bool:
    """Aceita estritamente mensagens do TELEGRAM_CEO_CHAT_ID configurado."""
    if chat_id is None:
        return False
    supplied = str(chat_id).strip()
    expected = str(expected_chat_id).strip()
    if not supplied or not expected:
        return False
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def _ensure_notified_table(db_path: Path) -> None:
    with closing(_open_wal(db_path)) as conn, conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS telegram_notified_approvals (
                approval_id TEXT PRIMARY KEY,
                dedupe_key TEXT NOT NULL UNIQUE,
                notified_at TEXT NOT NULL
            )"""
        )


def _pending_approvals_unnotified(db_path: Path) -> list[dict[str, Any]]:
    if not Path(db_path).is_file():
        return []
    with _read_db(db_path) as conn:
        tables = _tables(conn)
        if "panel_approvals" not in tables:
            return []
        if "telegram_notified_approvals" in tables:
            rows = conn.execute(
                """SELECT a.id, a.agent_name, a.summary, a.created_at
                   FROM panel_approvals a
                   LEFT JOIN telegram_notified_approvals n ON n.approval_id = a.id
                   WHERE a.status = 'pending' AND n.approval_id IS NULL
                   ORDER BY a.created_at ASC, a.id ASC"""
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT id, agent_name, summary, created_at
                   FROM panel_approvals
                   WHERE status = 'pending'
                   ORDER BY created_at ASC, id ASC"""
            ).fetchall()
    return [
        {
            "id": str(row["id"]),
            "agentName": mask_secrets(str(row["agent_name"])),
            "summary": mask_secrets(str(row["summary"])),
            "createdAt": str(row["created_at"]),
        }
        for row in rows
    ]


def _mark_approval_notified(db_path: Path, approval_id: str) -> None:
    _ensure_notified_table(db_path)
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    with closing(_open_wal(db_path)) as conn, conn:
        conn.execute(
            """INSERT OR IGNORE INTO telegram_notified_approvals
               (approval_id, dedupe_key, notified_at) VALUES (?, ?, ?)""",
            (approval_id, f"tg-notify:{approval_id}", now_iso),
        )


def _pending_approval_count(db_path: Path) -> int:
    if not Path(db_path).is_file():
        return 0
    with _read_db(db_path) as conn:
        if "panel_approvals" not in _tables(conn):
            return 0
        return int(conn.execute("SELECT COUNT(*) FROM panel_approvals WHERE status='pending'").fetchone()[0])


def build_approval_keyboard(approval_id: str):
    """Monta os botões inline de 1 toque (Aprovar, Rejeitar, Quarentena 24h)."""
    buttons = [
        [
            {"text": "✅ Aprovar", "callback_data": f"ceo_apr:approve:{approval_id}"},
            {"text": "❌ Rejeitar", "callback_data": f"ceo_apr:reject:{approval_id}"},
        ],
        [
            {"text": "🧊 Quarentena 24h", "callback_data": f"ceo_apr:quarantine:{approval_id}"},
        ],
    ]
    if not HAS_AIOGRAM:
        return {"inline_keyboard": buttons}
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=btn["text"], callback_data=btn["callback_data"])
                for btn in row
            ]
            for row in buttons
        ]
    )


def format_status_text(db_path: Path, office_root: Path) -> str:
    """Gera resumo objetivo em 4 linhas para o comando /status do CEO."""
    ctrl = get_office_control(db_path, office_root)
    snap = _office_snapshot(db_path, root=office_root, handoff_limit=10)
    metrics = snap["metrics"]
    pending = _pending_approval_count(db_path)
    health_line = (
        f"Saúde: {'PAUSADA' if ctrl['paused'] else 'ON'} | "
        f"Marcha: {ctrl.get('cadenceMode', 'normal')} | "
        f"Paralelo: {ctrl.get('maxParallelTickets', 1)}x"
    )
    power_line = (
        f"Ritmo: {metrics['powerStatus']} ({metrics['activePercentLastHour']}% ativo na última hora)"
    )
    deliveries_line = (
        f"Entregas 24h: {metrics['usefulDeliveries24h']} | "
        f"Agentes hoje: {metrics['activeAgentsToday']}/{metrics['totalAgents']}"
    )
    pending_line = f"Pendências: {pending} decisão(ões) aguardando seu OK"
    return "\n".join((health_line, power_line, deliveries_line, pending_line))


def _create_ceo_order(db_path: Path, text: str) -> dict[str, Any]:
    _ensure_runtime_tables(db_path)
    clean = mask_secrets(text.strip())
    task_id = secrets.token_urlsafe(12)
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    with closing(_open_wal(db_path)) as conn, conn:
        conn.execute(
            """INSERT INTO panel_tasks
               (id, title, description, status, priority, assigned_agent, created_at, updated_at)
               VALUES (?, ?, ?, 'todo', 'high', NULL, ?, ?)""",
            (task_id, clean[:140], clean, now_iso, now_iso),
        )
    return {"id": task_id, "title": clean[:140], "status": "todo"}


class TelegramCeoController:
    """Controlador desacoplado de comandos e callbacks do CEO para aiogram e testes offline."""

    def __init__(self, db_path: Path, office_root: Path, ceo_chat_id: str) -> None:
        self.db_path = Path(db_path).resolve()
        self.office_root = Path(office_root).resolve()
        self.ceo_chat_id = str(ceo_chat_id).strip()

    def is_authorized(self, chat_id: int | str | None) -> bool:
        return is_authorized_chat(chat_id, self.ceo_chat_id)

    async def handle_command(self, chat_id: int | str | None, text: str) -> str | None:
        if not self.is_authorized(chat_id):
            return None
        raw = (text or "").strip()
        if not raw:
            return None
        cmd, _, arg = raw.partition(" ")
        cmd_norm = cmd.split("@", 1)[0].casefold()

        if cmd_norm == "/status":
            return await asyncio.to_thread(format_status_text, self.db_path, self.office_root)
        if cmd_norm == "/pausar":
            await asyncio.to_thread(
                set_office_control,
                self.db_path,
                office_root=self.office_root,
                paused=True,
                pause_reason="Pausada pelo CEO via Telegram.",
            )
            return "Fábrica pausada. Nenhuma nova rodada automática será iniciada até /retomar."
        if cmd_norm == "/retomar":
            await asyncio.to_thread(
                set_office_control,
                self.db_path,
                office_root=self.office_root,
                paused=False,
                pause_reason="",
            )
            return "Fábrica retomada! A equipe voltou a operar."
        if cmd_norm == "/pedir":
            order_text = arg.strip()
            if not order_text:
                return "Uso: /pedir <descrição da encomenda para a equipe>"
            created = await asyncio.to_thread(_create_ceo_order, self.db_path, order_text)
            return f"Encomenda registrada para a equipe: {created['title']} (id={created['id']})"
        return "Comandos disponíveis: /status, /pausar, /retomar, /pedir <texto>"

    async def handle_approval_callback(
        self,
        chat_id: int | str | None,
        callback_data: str,
        *,
        resume_runner=None,
    ) -> str | None:
        if not self.is_authorized(chat_id):
            return None
        parts = (callback_data or "").split(":", 2)
        if len(parts) != 3 or parts[0] != "ceo_apr":
            return "Ação inválida."
        action, approval_id = parts[1], parts[2]
        if action not in {"approve", "reject", "quarantine"} or not approval_id:
            return "Ação desconhecida."

        verb = "approve" if action == "approve" else "reject"
        quarantine_hours = 24.0 if action == "quarantine" else None
        comment = (
            "Aprovado pelo CEO via Telegram."
            if action == "approve"
            else ("Quarentena 24h aplicada pelo CEO via Telegram." if action == "quarantine" else "Rejeitado pelo CEO via Telegram.")
        )
        res = await apply_approval_decision(
            self.db_path,
            self.office_root,
            approval_id,
            verb,  # type: ignore[arg-type]
            comment=comment,
            quarantine_hours=quarantine_hours,
            resume_runner=resume_runner,
        )
        if action == "approve":
            return f"✅ Aprovado ({res['id']})."
        if action == "quarantine":
            return f"🧊 Rejeitado e colocado em quarentena 24h ({res['id']})."
        return f"❌ Rejeitado ({res['id']})."

    async def notify_pending_approvals(
        self,
        sender: Callable[[str, str, Any], Awaitable[None]],
    ) -> int:
        items = await asyncio.to_thread(_pending_approvals_unnotified, self.db_path)
        sent = 0
        for item in items:
            msg = (
                f"🔔 Nova decisão aguardando seu OK\n"
                f"Agente: {item['agentName']}\n"
                f"Resumo: {item['summary']}"
            )
            kb = build_approval_keyboard(item["id"])
            await sender(self.ceo_chat_id, msg, kb)
            await asyncio.to_thread(_mark_approval_notified, self.db_path, item["id"])
            sent += 1
        return sent


async def send_morning_briefing(
    db_path: Path,
    office_root: Path,
    *,
    sender: Callable[[str, str], Awaitable[None]] | None = None,
    config: TelegramCeoConfig | None = None,
) -> bool:
    """Envia o resumo matinal do Escritório Vivo para o CEO via Telegram."""
    cfg = config or load_telegram_config()
    if cfg is None and sender is None:
        return False
    status_text = await asyncio.to_thread(format_status_text, db_path, office_root)
    briefing = f"☀️ Resumo Matinal — Escritório Vivo\n{status_text}"
    if sender is not None:
        chat_target = cfg.ceo_chat_id if cfg is not None else ""
        await sender(chat_target, briefing)
        return True
    if not HAS_AIOGRAM or cfg is None:
        return False
    bot = Bot(token=cfg.token)
    try:
        await bot.send_message(chat_id=cfg.ceo_chat_id, text=briefing)
    finally:
        await bot.session.close()
    return True


def build_aiogram_router(controller: TelegramCeoController):
    """Constrói o Router do aiogram 3 com checagem estrita de TELEGRAM_CEO_CHAT_ID."""
    if not HAS_AIOGRAM:
        raise RuntimeError("aiogram>=3 não está instalado; instale com extra [telegram].")
    router = Router(name="ceo_bot")

    @router.message(Command("status", "pausar", "retomar", "pedir"))
    async def on_command(message: Message) -> None:
        chat_id = message.chat.id if message.chat else None
        if not controller.is_authorized(chat_id):
            return
        reply = await controller.handle_command(chat_id, message.text or "")
        if reply:
            await message.answer(reply)

    @router.callback_query(F.data.startswith("ceo_apr:"))
    async def on_approval_callback(query: CallbackQuery) -> None:
        chat_id = query.message.chat.id if (query.message and query.message.chat) else (
            query.from_user.id if query.from_user else None
        )
        if not controller.is_authorized(chat_id):
            return
        try:
            reply = await controller.handle_approval_callback(chat_id, query.data or "")
        except (OSError, sqlite3.Error, RuntimeError, ValueError) as err:
            reply = f"Falha ao decidir: {mask_secrets(str(err))}"
        await query.answer(reply or "OK")
        if query.message and reply:
            await query.message.answer(reply)

    return router


async def run_telegram_ceo_bot(
    db_path: Path,
    office_root: Path,
    *,
    config: TelegramCeoConfig | None = None,
    stop_event: asyncio.Event | None = None,
) -> None:
    """Inicia polling não-bloqueante e alerta de aprovações quando TELEGRAM_* estiverem configurados."""
    cfg = config or load_telegram_config()
    if cfg is None:
        return
    if not HAS_AIOGRAM:
        logger.warning("TELEGRAM_BOT_TOKEN configurado, mas extra opcional aiogram não está instalado.")
        return

    controller = TelegramCeoController(db_path, office_root, cfg.ceo_chat_id)
    bot = Bot(token=cfg.token)
    dp = Dispatcher()
    dp.include_router(build_aiogram_router(controller))

    async def _send_with_markup(chat_id: str, text: str, markup: Any) -> None:
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)

    async def _notifier_loop() -> None:
        while stop_event is None or not stop_event.is_set():
            try:
                await controller.notify_pending_approvals(_send_with_markup)
            except (OSError, sqlite3.Error, RuntimeError, ValueError) as err:
                logger.warning("Notificador Telegram falhou (%s).", mask_secrets(type(err).__name__))
            if stop_event is None:
                await asyncio.sleep(cfg.poll_interval_seconds)
            else:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=cfg.poll_interval_seconds)
                except TimeoutError:
                    continue

    notifier_task = asyncio.create_task(_notifier_loop(), name="telegram-ceo-notifier")
    try:
        await dp.start_polling(bot, handle_signals=False)
    except asyncio.CancelledError:
        raise
    finally:
        notifier_task.cancel()
        try:
            await asyncio.wait_for(asyncio.gather(notifier_task, return_exceptions=True), timeout=2.0)
        except TimeoutError:
            pass
        await bot.session.close()
