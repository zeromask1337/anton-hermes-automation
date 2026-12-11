"""Inline Telegram buttons for write confirmations.

When a Bitrix24 write is held by `policy.gate`, the plugin sends a Telegram card with `[✅ Да]` and
`[❌ Нет]` buttons. Tapping `✅ Да` runs `direct.execute_confirmed(op)` (which supplies `confirm=True`
for destructive actions), updates the card in place, clears the pending state, and records the
outcome in `SessionDB`. If the user confirms by typing «да»/«нет» in chat instead, `clear_for`
invalidates the open card so it cannot be executed twice.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Any, Optional

from . import direct, history, policy

logger = logging.getLogger(__name__)

PREFIX = "jev:"
SILENT = "\u200b"  # invisible-only text is skipped by TelegramAdapter.send()

_gateway: Any = None
_loop: Any = None
_registered = False
_cards: dict[str, dict[str, Any]] = {}
_chats: dict[str, str] = {}
_sessions: dict[str, str] = {}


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


def clear_for(sender: str) -> None:
    """Drop any open confirmation cards for `sender` (e.g. when resolved via text reply)."""
    target = str(sender)
    for cid in [k for k, v in _cards.items() if v.get("sender") == target]:
        _cards.pop(cid, None)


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


def supported(op: dict[str, Any]) -> bool:
    """Only Bitrix writes run from a tap; terminal email sends keep the text confirmation."""
    return str(op.get("tool") or "").startswith("mcp__bitrix24__")


def _keyboard(card_id: str) -> Any:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Да", callback_data=f"{PREFIX}{card_id}:yes"),
        InlineKeyboardButton("❌ Нет", callback_data=f"{PREFIX}{card_id}:no"),
    ]])


def send(text: str, op: dict[str, Any], sender: str) -> bool:
    """Send the confirmation card with inline buttons. Returns False when falling back to text."""
    adapter = _adapter()
    chat_id = chat_for(sender)
    if adapter is None or chat_id is None or _loop is None or not supported(op):
        return False
    clear_for(sender)
    card_text = policy.confirmation_text(op, with_buttons=True)
    card_id = uuid.uuid4().hex[:8]
    _cards[card_id] = {
        "op": op,
        "sender": str(sender),
        "text": card_text,
        "session_key": session_for(sender),
    }
    coro = adapter._send_control_message(
        chat_id, card_text, parse_mode=None, thread_id=None, metadata=None, reply_markup=_keyboard(card_id)
    )
    try:
        asyncio.run_coroutine_threadsafe(coro, _loop)
    except Exception:
        _cards.pop(card_id, None)
        logger.warning("jev-router: could not send the confirmation card", exc_info=True)
        return False
    return True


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
    card = _cards.pop(parts[1], None)
    if card is None:
        await query.answer("Уже обработано")
        return
    if str(getattr(query.from_user, "id", "")) != card["sender"]:
        _cards[parts[1]] = card
        await query.answer("Это не ваш запрос", show_alert=True)
        return
    op = card["op"]
    session_key = card.get("session_key") or session_for(card["sender"])
    if parts[2] != "yes":
        policy.set_pending_draft(card["sender"], None)
        policy.audit({"session": card["sender"], "op": op.get("label"), "outcome": "cancelled_by_button"})
        history.record_turn(session_key, "нет", "Отменено.")
        await query.answer("Отменено")
        await query.edit_message_text(card["text"] + "\n\nОтменено.", reply_markup=None)
        return
    await query.answer("Выполняю…")
    payload = await asyncio.get_running_loop().run_in_executor(
        None, direct.execute_confirmed, op
    )
    policy.set_pending_draft(card["sender"], None)
    outcome_line = _result_line(payload)
    policy.audit({
        "session": card["sender"],
        "op": op.get("label"),
        "outcome": "approved_by_button",
        "result": json.dumps(payload, ensure_ascii=False, default=str)[:200] if payload else "error",
    })
    history.record_turn(session_key, "да", f"{card['text']}\n{outcome_line}")
    await query.edit_message_text(card["text"] + "\n\n" + outcome_line, reply_markup=None)
