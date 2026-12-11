"""Telegram inline confirmation cards.

Cards carry ``jev:<card_id>:yes`` / ``jev:<card_id>:no``. The pending entry lives on disk
(``gate``), so a callback after a restart still resolves, and a text «да»/«нет» claims the
same entry, invalidating the card.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Optional

from . import fastpath, gate, history

logger = logging.getLogger(__name__)

PREFIX = "jev:"
SILENT = "\u200b"  # invisible-only text is skipped by TelegramAdapter.send()

_gateway: Any = None
_loop: Any = None
_registered = False
_chats: dict[str, str] = {}
_sessions: dict[str, str] = {}
_timers: dict[str, Any] = {}
EXPIRED_LINE = "⏱ Время подтверждения истекло."
CANCEL_LINE = "❌ Отменено."


def capture(gateway: Any) -> None:
    """Remember the gateway and hook our callback handler into the Telegram app once."""
    global _gateway, _loop
    _gateway = gateway
    try:
        _loop = asyncio.get_running_loop()
    except RuntimeError:
        pass
    _register()


def remember_chat(sender: str, source: Any, session_key: str = "") -> None:
    if isinstance(source, dict) and source.get("chat_id"):
        _chats[str(sender)] = str(source["chat_id"])
    if session_key:
        _sessions[str(sender)] = session_key


def chat_for(sender: str) -> Optional[str]:
    return _chats.get(str(sender))


def session_for(sender: str) -> str:
    return _sessions.get(str(sender), f"agent:main:telegram:dm:{sender}")


def supported(op: dict[str, Any]) -> bool:
    """Only Bitrix writes run from a tap; terminal email sends keep the text confirmation."""
    return str(op.get("tool") or "").startswith("mcp__bitrix24__")


def _adapter() -> Any:
    for platform, adapter in (getattr(_gateway, "adapters", None) or {}).items():
        if str(getattr(platform, "value", platform)).lower() == "telegram":
            return adapter
    return None


def _register() -> None:
    global _registered
    if _registered:
        return
    app = getattr(_adapter(), "_app", None)
    table = getattr(app, "handlers", None)
    if not isinstance(table, dict):
        return
    try:
        from telegram.ext import CallbackQueryHandler

        table.setdefault(0, []).insert(0, CallbackQueryHandler(_on_callback, pattern=f"^{PREFIX}"))
        _registered = True
        logger.info("jev-router: confirmation buttons registered")
    except Exception:
        logger.warning("jev-router: could not register confirmation buttons", exc_info=True)


def _keyboard(card_id: str) -> Any:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Да", callback_data=f"{PREFIX}{card_id}:yes"),
        InlineKeyboardButton("❌ Нет", callback_data=f"{PREFIX}{card_id}:no"),
    ]])


def send(card_id: str, text: str, op: dict[str, Any], sender: str) -> bool:
    """Send the confirmation card. Returns False when the text fallback must be used."""
    adapter = _adapter()
    chat_id = chat_for(sender)
    if adapter is None or chat_id is None or _loop is None or not supported(op):
        return False
    try:
        reply_markup = _keyboard(card_id)
    except Exception:
        logger.warning("jev-router: could not build the confirmation keyboard", exc_info=True)
        return False
    coro = _send_then_expire(adapter, str(chat_id), card_id, text, reply_markup)
    try:
        asyncio.run_coroutine_threadsafe(coro, _loop)
    except Exception:
        logger.warning("jev-router: could not send the confirmation card", exc_info=True)
        return False
    return True


def cancel_timer(card_id: str) -> None:
    """Drop the auto-expire timer of a card resolved early by a tap or a text reply."""
    timer = _timers.pop(str(card_id), None)
    if timer is not None and not timer.done():
        timer.cancel()


async def _send_then_expire(adapter: Any, chat_id: str, card_id: str, text: str,
                            reply_markup: Any) -> None:
    """Send the card on the gateway loop, then arm its 10-second expiry timer."""
    try:
        msg = await adapter._send_control_message(
            chat_id, text, parse_mode=None, thread_id=None, metadata=None, reply_markup=reply_markup
        )
    except Exception:
        logger.warning("jev-router: could not send the confirmation card", exc_info=True)
        return
    if msg is None:
        return
    _timers[str(card_id)] = asyncio.create_task(_expire_later(adapter, chat_id, card_id, msg))


async def _expire_later(adapter: Any, chat_id: str, card_id: str, msg: Any) -> None:
    """After the TTL, strike still-pending cards from Telegram and the disk state."""
    try:
        await asyncio.sleep(gate.PENDING_TTL_SECS)
        card = gate.expire_card(card_id)
        if card is None:
            return
        op = card.get("op") if isinstance(card.get("op"), dict) else {}
        gate.audit({"session": card.get("sender"), "op": op.get("label"), "outcome": "expired"})
        message_id = getattr(msg, "message_id", None)
        if message_id is None:
            return
        try:
            await adapter._bot.edit_message_text(
                chat_id=getattr(msg, "chat_id", None) or chat_id,
                message_id=message_id,
                text=str(card.get("text") or "") + "\n\n" + EXPIRED_LINE,
                reply_markup=None,
            )
        except Exception:
            logger.warning("jev-router: could not mark the confirmation card as expired", exc_info=True)
    finally:
        if _timers.get(str(card_id)) is asyncio.current_task():
            _timers.pop(str(card_id), None)


def _result_line(payload: Optional[dict[str, Any]]) -> str:
    if payload is None:
        return "❌ Не выполнено: Bitrix24 вернул ошибку. Подробности в логе."
    return "✅ Выполнено."


async def _on_callback(update: Any, _context: Any) -> None:
    query = getattr(update, "callback_query", None)
    data = getattr(query, "data", "") or ""
    parts = data.split(":")
    if len(parts) != 3:
        return
    card, reason = gate.claim_by_card(parts[1], getattr(getattr(query, "from_user", None), "id", ""))
    if card is None:
        cancel_timer(parts[1])
        if reason == "wrong_user":
            await query.answer("Это не ваш запрос", show_alert=True)
        else:
            await query.answer("Уже обработано")
        return
    cancel_timer(parts[1])

    op = card.get("op") if isinstance(card.get("op"), dict) else {}
    text = str(card.get("text") or gate.confirmation_text(op, with_buttons=True))
    session_key = str(card.get("session_key") or session_for(str(card.get("sender") or "")))
    if parts[2] != "yes":
        gate.audit({"session": card.get("sender"), "op": op.get("label"), "outcome": "cancelled_by_button"})
        history.record_turn(session_key, "нет", CANCEL_LINE)
        await query.answer("❌ Отменено")
        await query.edit_message_text(text + "\n\n" + CANCEL_LINE, reply_markup=None)
        return

    await query.answer("Выполняю…")
    payload = await asyncio.get_running_loop().run_in_executor(None, fastpath.execute_confirmed, op)
    outcome_line = _result_line(payload)
    gate.audit({
        "session": card.get("sender"),
        "op": op.get("label"),
        "outcome": "approved_by_button",
        "result": json.dumps(payload, ensure_ascii=False, default=str)[:200] if payload else "error",
    })
    history.record_turn(session_key, "да", f"{text}\n{outcome_line}")
    await query.edit_message_text(text + "\n\n" + outcome_line, reply_markup=None)
