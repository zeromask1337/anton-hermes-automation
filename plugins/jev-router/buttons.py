"""Telegram inline confirmation cards.

Cards carry ``jev:<card_id>:yes`` / ``jev:<card_id>:no``. The pending entry lives on disk
(``gate``), so a callback after a restart still resolves, and a text «да»/«нет» claims the
same entry, invalidating the card.

Beyond the two-way confirmation, the card supports an inline ``✏️ Изменить`` field editor,
``[🔁 Повторить]`` after an execution error, ``[↩️ Отменить]`` for the last successful
create/complete, paged result cards, and an ambiguity picker.

The handler is wired through Hermes's late-plugin contract (``register_handler`` →
``ctx.register_platform_handler``): the gateway hoists our scoped ``CallbackQueryHandler``
above the core catch-all and re-wires it on every reconnect.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import uuid
from typing import Any, Optional

from . import fastpath, gate, history, jev

logger = logging.getLogger(__name__)

PREFIX = "jev:"
SILENT = "\u200b"  # invisible-only text is skipped by TelegramAdapter.send()
MAX_CALLBACK_BYTES = 64
EDIT_PROMPT = "✏️ Отправьте новое значение сообщением в чат…"
# On an overdue task list the toggle shows the list it will return to.
OVERDUE_RETURN_LABELS = {
    "all": "📋 Все задачи",
    "open": "📋 Открытые",
    "today": "📋 На сегодня",
    "this_week": "📋 На неделю",
    "completed": "📋 Завершённые",
    "mine": "📋 Мои задачи",
}

_gateway: Any = None
_adapter_ref: Any = None
_plugin_ctx: Any = None
_loop: Any = None
_chats: dict[str, str] = {}
_threads: dict[str, str] = {}
_sessions: dict[str, str] = {}
_timers: dict[str, Any] = {}
EXPIRED_LINE = "⏱ Время подтверждения истекло."
CANCEL_LINE = "❌ Отменено."
STALE_LINE = "Список устарел — запросите заново"


# --- Wire contract ---------------------------------------------------------------------

def register_handler(ctx: Any) -> None:
    """Hermes late-plugin contract: ask the Telegram adapter to wire our handler at connect."""
    global _plugin_ctx
    _plugin_ctx = ctx
    ctx.register_platform_handler("telegram", _wire_telegram_handler)


def _wire_telegram_handler(native: Any, adapter: Any) -> None:
    """``factory(native, adapter)`` invoked by the Telegram adapter on connect/reconnect."""
    global _adapter_ref
    _adapter_ref = adapter
    try:
        from telegram.ext import CallbackQueryHandler

        native.add_handler(CallbackQueryHandler(_on_callback, pattern=f"^{PREFIX}"))
        logger.info("jev-router: confirmation buttons registered")
    except Exception:
        logger.warning("jev-router: could not register confirmation buttons", exc_info=True)


def capture(gateway: Any) -> None:
    """Remember the gateway and running loop so cards and status updates can be scheduled."""
    global _gateway, _loop
    _gateway = gateway
    try:
        _loop = asyncio.get_running_loop()
    except RuntimeError:
        pass


def remember_chat(sender: str, source: Any, session_key: str = "") -> None:
    """Remember the DM chat and optional forum topic for this sender."""
    if isinstance(source, dict):
        if source.get("chat_id"):
            _chats[str(sender)] = str(source["chat_id"])
        thread_id = source.get("thread_id") or source.get("message_thread_id")
        if thread_id not in (None, ""):
            _threads[str(sender)] = str(thread_id)
    if session_key:
        _sessions[str(sender)] = session_key


def chat_for(sender: str) -> Optional[str]:
    return _chats.get(str(sender))


def chat_info(sender: str) -> tuple[Optional[str], Optional[str]]:
    """``(chat_id, thread_id)`` for this sender; either may be ``None``."""
    return _chats.get(str(sender)), _threads.get(str(sender))


def session_for(sender: str) -> str:
    return _sessions.get(str(sender), f"agent:main:telegram:dm:{sender}")


def get_adapter() -> Any:
    """The live Telegram adapter: from the wire contract, else looked up on the gateway."""
    if _adapter_ref is not None:
        return _adapter_ref
    for platform, adapter in (getattr(_gateway, "adapters", None) or {}).items():
        if str(getattr(platform, "value", platform)).lower() == "telegram":
            return adapter
    return None


def get_loop() -> Any:
    return _loop


def supported(op: dict[str, Any]) -> bool:
    """Bitrix writes and Gmail sends can run from a tap; everything else stays textual."""
    tool = str(op.get("tool") or "")
    if tool.startswith("mcp__bitrix24__"):
        return True
    if op.get("label") == "email send":
        return True
    if tool == "terminal":
        args = op.get("args") if isinstance(op.get("args"), dict) else {}
        command = str(args.get("command") or "")
        return bool(gate.EMAIL_SEND.search(command))
    return False


# --- Scheduling helpers ----------------------------------------------------------------

def _schedule(coro: Any, loop: Any = None) -> bool:
    """Run ``coro`` on the gateway loop from any thread; close it if that is impossible."""
    loop = loop if loop is not None else get_loop()
    if loop is None or loop.is_closed():
        coro.close()
        return False
    try:
        asyncio.run_coroutine_threadsafe(coro, loop)
        return True
    except Exception:
        coro.close()
        logger.warning("jev-router: could not schedule a card update", exc_info=True)
        return False


async def _send_control(adapter: Any, chat_id: str, thread_id: Optional[str], text: str,
                        reply_markup: Any) -> Any:
    try:
        return await adapter._send_control_message(
            chat_id, text, parse_mode=None, thread_id=thread_id, metadata=None,
            reply_markup=reply_markup,
        )
    except Exception:
        logger.warning("jev-router: could not send a card", exc_info=True)
        return None


async def _edit_card(adapter: Any, chat_id: str, message_id: int, text: str,
                     reply_markup: Any) -> None:
    try:
        await adapter._bot.edit_message_text(
            chat_id=chat_id, message_id=message_id, text=text, reply_markup=reply_markup,
        )
    except Exception:
        logger.warning("jev-router: could not refresh a card", exc_info=True)


async def _send_document(adapter: Any, chat_id: str, thread_id: Optional[str],
                         filename: str, content: bytes) -> bool:
    kwargs: dict[str, Any] = {}
    if thread_id not in (None, ""):
        try:
            kwargs["message_thread_id"] = int(thread_id)
        except (TypeError, ValueError):
            pass
    try:
        await adapter._bot.send_document(
            chat_id=chat_id, document=io.BytesIO(content), filename=filename, **kwargs,
        )
        return True
    except Exception:
        logger.warning("jev-router: could not send the export file", exc_info=True)
        return False


def update_card_message(chat_id: str, message_id: int, card_id: str, text: str,
                        op: dict[str, Any]) -> None:
    """Refresh a live confirmation card after a text-based field edit."""
    adapter = get_adapter()
    loop = get_loop()
    if adapter is None or loop is None or message_id is None or chat_id is None:
        return
    try:
        reply_markup = _keyboard(card_id, op)
    except Exception:
        logger.warning("jev-router: could not build the confirmation keyboard", exc_info=True)
        reply_markup = None
    _schedule(_edit_card(adapter, str(chat_id), int(message_id), text, reply_markup), loop)


# --- Keyboards -------------------------------------------------------------------------

def _cb(*parts: Any) -> str:
    """Build callback data under the ``jev:`` prefix and keep it within Telegram's 64 bytes."""
    data = PREFIX + ":".join(str(part) for part in parts)
    if len(data.encode("utf-8")) > MAX_CALLBACK_BYTES:
        logger.warning("jev-router: callback data exceeds %s bytes: %s", MAX_CALLBACK_BYTES, data)
    return data


def _editable(op: Optional[dict[str, Any]]) -> bool:
    """Only Bitrix creates/updates expose the field editor; deletes and sends do not."""
    op = op if isinstance(op, dict) else {}
    if not str(op.get("tool") or "").startswith("mcp__bitrix24__"):
        return False
    kind, _ = gate._verb_and_icon(op, str(op.get("label") or ""))
    return kind in ("create", "update")


def _keyboard(card_id: str, op: Optional[dict[str, Any]] = None) -> Any:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    rows = [[
        InlineKeyboardButton("✅ Да", callback_data=_cb(card_id, "yes")),
        InlineKeyboardButton("❌ Нет", callback_data=_cb(card_id, "no")),
    ]]
    if _editable(op):
        rows.append([
            InlineKeyboardButton("✏️ Изменить", callback_data=_cb(card_id, "edit")),
        ])
    return InlineKeyboardMarkup(rows)


def _field_keyboard(card_id: str) -> Any:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📝 Название", callback_data=_cb(card_id, "ef", "title")),
            InlineKeyboardButton("📅 Срок", callback_data=_cb(card_id, "ef", "deadline")),
        ],
        [
            InlineKeyboardButton("👤 Ответственный", callback_data=_cb(card_id, "ef", "responsible")),
            InlineKeyboardButton("↩️ Назад", callback_data=_cb(card_id, "ef", "back")),
        ],
    ])


def _deadline_keyboard(card_id: str) -> Any:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Сегодня", callback_data=_cb(card_id, "ev", "today")),
            InlineKeyboardButton("Завтра", callback_data=_cb(card_id, "ev", "tomorrow")),
        ],
        [
            InlineKeyboardButton("Пятница", callback_data=_cb(card_id, "ev", "friday")),
            InlineKeyboardButton("Без срока", callback_data=_cb(card_id, "ev", "none")),
        ],
        [InlineKeyboardButton("↩️ Назад", callback_data=_cb(card_id, "ef", "back"))],
    ])


def _retry_keyboard(card_id: str) -> Any:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🔁 Повторить", callback_data=_cb(card_id, "retry")),
        InlineKeyboardButton("❌ Отмена", callback_data=_cb(card_id, "no")),
    ]])


def _undo_keyboard(undo_id: str) -> Any:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup([[
        InlineKeyboardButton("↩️ Отменить", callback_data=_cb("undo", undo_id)),
    ]])


def _paged_keyboard(result: Any) -> Any:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    qid = str(getattr(result, "qid", "") or "")
    rows: list[list[Any]] = []
    nav: list[Any] = []
    if getattr(result, "has_prev", False):
        nav.append(InlineKeyboardButton("⬅️ Назад", callback_data=_cb("pg", qid, "prev")))
    if getattr(result, "has_more", False):
        nav.append(InlineKeyboardButton("➡️ Ещё", callback_data=_cb("pg", qid, "next")))
    overdue: Optional[Any] = None
    if str(getattr(result, "entity", "") or "") == "tasks":
        if str(getattr(result, "scope", "") or "") == "overdue":
            prev = str(getattr(result, "prev_scope", "") or "") or "all"
            label = OVERDUE_RETURN_LABELS.get(prev, OVERDUE_RETURN_LABELS["all"])
        else:
            label = "⏰ Просроченные"
        overdue = InlineKeyboardButton(label, callback_data=_cb("pg", qid, "overdue"))
    if nav and overdue is not None and len(nav) > 1:
        rows.append(nav)
        rows.append([overdue])
    elif nav or overdue is not None:
        first = nav + ([overdue] if overdue is not None else [])
        rows.append(first)
    second: list[Any] = []
    if getattr(result, "exportable", False):
        second.append(InlineKeyboardButton("📎 В файл", callback_data=_cb("pg", qid, "file")))
    second.append(InlineKeyboardButton("🔄 Обновить", callback_data=_cb("pg", qid, "refresh")))
    rows.append(second)
    return InlineKeyboardMarkup(rows)


def _ambiguity_keyboard(aid: str, options: list[dict[str, Any]]) -> Any:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    buttons = [
        InlineKeyboardButton(
            str((option or {}).get("label") or f"Вариант {index + 1}")[:60],
            callback_data=_cb("amb", aid, str(index)),
        )
        for index, option in enumerate(options)
    ]
    rows = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
    return InlineKeyboardMarkup(rows)


# --- Confirmation card -----------------------------------------------------------------

def send(card_id: str, text: str, op: dict[str, Any], sender: str) -> bool:
    """Send the confirmation card. Returns False when the text fallback must be used."""
    adapter = get_adapter()
    chat_id, thread_id = chat_info(sender)
    loop = get_loop()
    if adapter is None or chat_id is None or loop is None or not supported(op):
        return False
    try:
        reply_markup = _keyboard(card_id, op)
    except Exception:
        logger.warning("jev-router: could not build the confirmation keyboard", exc_info=True)
        return False
    coro = _send_then_expire(adapter, str(chat_id), thread_id, card_id, text, reply_markup)
    try:
        asyncio.run_coroutine_threadsafe(coro, loop)
    except Exception:
        coro.close()
        logger.warning("jev-router: could not send the confirmation card", exc_info=True)
        return False
    return True


def cancel_timer(card_id: str) -> None:
    """Drop the auto-expire timer of a card resolved early by a tap or a text reply."""
    timer = _timers.pop(str(card_id), None)
    if timer is not None and not timer.done():
        timer.cancel()


async def _send_then_expire(adapter: Any, chat_id: str, thread_id: Optional[str], card_id: str,
                            text: str, reply_markup: Any) -> None:
    """Send the card on the gateway loop (into the sender's topic), then arm its expiry timer."""
    msg = await _send_control(adapter, chat_id, thread_id, text, reply_markup)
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


# --- Result rendering ------------------------------------------------------------------

def _result_line(payload: Optional[dict[str, Any]], op: Optional[dict[str, Any]] = None) -> str:
    op = op if isinstance(op, dict) else {}
    if op.get("label") == "email send":
        if payload is None:
            return "❌ Не выполнено: ошибка отправки письма. Подробности в логе."
        return "✅ Письмо отправлено."
    if payload is None:
        return "❌ Не выполнено: Bitrix24 вернул ошибку. Подробности в логе."
    return "✅ Выполнено."


def _error_line(payload: Any = None, op: Optional[dict[str, Any]] = None) -> str:
    """Friendly error line, upgraded by ``jev.classify_error`` when that helper exists."""
    message = _result_line(None, op)
    classify = getattr(jev, "classify_error", None)
    if callable(classify):
        try:
            _error_class, friendly = classify(str(payload or ""))
            if str(friendly or "").strip():
                message = str(friendly).strip()
        except Exception:
            logger.debug("jev-router: classify_error failed", exc_info=True)
    return message


def _paged_text(result: Any) -> str:
    return str(getattr(result, "text", "") or "")[:4000]


# --- Senders ---------------------------------------------------------------------------

def send_paged_result(sender: str, result: Any) -> bool:
    """Send a paged read result with its pagination/export keyboard."""
    adapter = get_adapter()
    chat_id, thread_id = chat_info(sender)
    loop = get_loop()
    if adapter is None or chat_id is None or loop is None or result is None:
        return False
    try:
        reply_markup = _paged_keyboard(result)
    except Exception:
        logger.warning("jev-router: could not build the paged keyboard", exc_info=True)
        reply_markup = None
    return _schedule(
        _send_control(adapter, str(chat_id), thread_id, _paged_text(result), reply_markup), loop,
    )


def send_ambiguity(sender: str, prompt_text: str, options: list[dict[str, Any]],
                   raw_text: str, session_key: str) -> bool:
    """Send an ambiguity picker and remember the options behind short callback ids."""
    adapter = get_adapter()
    chat_id, thread_id = chat_info(sender)
    loop = get_loop()
    if adapter is None or chat_id is None or loop is None or not options:
        return False
    aid = uuid.uuid4().hex[:8]
    gate.save_ambiguity(sender, aid, options, raw_text, session_key)
    try:
        reply_markup = _ambiguity_keyboard(aid, options)
    except Exception:
        logger.warning("jev-router: could not build the ambiguity keyboard", exc_info=True)
        return False
    return _schedule(
        _send_control(adapter, str(chat_id), thread_id, str(prompt_text), reply_markup), loop,
    )


# --- Callback handling -----------------------------------------------------------------

def _sender(query: Any) -> str:
    return str(getattr(getattr(query, "from_user", None), "id", "") or "")


def _message(query: Any) -> Any:
    return getattr(query, "message", None)


async def _edit_query(query: Any, text: str, reply_markup: Any) -> None:
    try:
        await query.edit_message_text(text, reply_markup=reply_markup)
    except Exception:
        logger.warning("jev-router: could not refresh the confirmation card", exc_info=True)


async def _on_callback(update: Any, _context: Any) -> None:
    query = getattr(update, "callback_query", None)
    data = getattr(query, "data", "") or ""
    if not data.startswith(PREFIX):
        return
    parts = data[len(PREFIX):].split(":")
    if not parts or not parts[0]:
        return
    head = parts[0]
    if head == "undo":
        await _handle_undo(query, parts[1] if len(parts) > 1 else "")
        return
    if head == "pg":
        await _handle_paged(query, parts[1] if len(parts) > 1 else "",
                            parts[2] if len(parts) > 2 else "")
        return
    if head == "amb":
        await _handle_ambiguity(query, parts[1] if len(parts) > 1 else "",
                                parts[2] if len(parts) > 2 else "")
        return

    card_id = head
    action = parts[1] if len(parts) > 1 else ""
    if action in ("edit", "ef", "ev"):
        await _handle_edit(query, card_id, action, parts[2] if len(parts) > 2 else "")
        return
    if action not in ("yes", "no", "retry"):
        return
    await _handle_confirm(query, card_id, action)


async def _handle_edit(query: Any, card_id: str, action: str, value: str) -> None:
    sender = _sender(query)
    card = gate.get_card(sender, card_id)
    if card is None:
        await query.answer("⏱ Карточка устарела", show_alert=True)
        return
    op = card.get("op") if isinstance(card.get("op"), dict) else {}
    text = str(card.get("text") or gate.confirmation_text(op, with_buttons=True))

    if action == "edit":
        if not _editable(op):
            await query.answer("Это действие нельзя изменить")
            return
        await query.answer()
        await _edit_query(query, text, _field_keyboard(card_id))
        return

    if action == "ef":
        if value == "back":
            await query.answer()
            await _edit_query(query, text, _keyboard(card_id, op))
        elif value == "deadline":
            await query.answer()
            await _edit_query(query, text, _deadline_keyboard(card_id))
        elif value in ("title", "responsible"):
            message = _message(query)
            gate.set_edit_wait(
                sender, card_id, value,
                message_id=getattr(message, "message_id", None),
                chat_id=str(getattr(message, "chat_id", "")) or None,
            )
            await query.answer("✏️ Жду новое значение…")
            await _edit_query(query, text + "\n\n" + EDIT_PROMPT, None)
        else:
            await query.answer()
        return

    # action == "ev": a quick deadline value
    updated = gate.update_pending_field(sender, card_id, "deadline", value)
    if updated is None:
        await query.answer("⏱ Карточка устарела", show_alert=True)
        return
    new_op = updated.get("op") if isinstance(updated.get("op"), dict) else op
    gate.audit({"session": card.get("sender"), "op": new_op.get("label"), "outcome": "edited_by_button"})
    await query.answer("📅 Срок обновлён")
    await _edit_query(query, str(updated.get("text") or text), _keyboard(card_id, new_op))


async def _handle_confirm(query: Any, card_id: str, action: str) -> None:
    sender = _sender(query)
    card, reason = gate.claim_by_card(card_id, sender)
    if card is None:
        cancel_timer(card_id)
        if reason == "wrong_user":
            await query.answer("Это не ваш запрос", show_alert=True)
        else:
            await query.answer("Уже обработано")
        return
    cancel_timer(card_id)

    op = card.get("op") if isinstance(card.get("op"), dict) else {}
    text = str(card.get("text") or gate.confirmation_text(op, with_buttons=True))
    session_key = str(card.get("session_key") or session_for(str(card.get("sender") or "")))
    retry = action == "retry"

    if action == "no":
        gate.audit({"session": card.get("sender"), "op": op.get("label"), "outcome": "cancelled_by_button"})
        history.record_turn(session_key, "нет", CANCEL_LINE)
        await query.answer("❌ Отменено")
        await _edit_query(query, text + "\n\n" + CANCEL_LINE, None)
        return

    await query.answer("Повторяю…" if retry else "Выполняю…")
    payload = await asyncio.get_running_loop().run_in_executor(None, fastpath.execute_confirmed, op)

    if payload is None:
        gate.restore_pending(sender, card)
        outcome_line = _error_line(payload, op)
        gate.audit({
            "session": card.get("sender"),
            "op": op.get("label"),
            "outcome": "retried_error" if retry else "error",
            "result": "error",
        })
        history.record_turn(session_key, "ещё раз" if retry else "да", f"{text}\n{outcome_line}")
        await _edit_query(query, text + "\n\n" + outcome_line, _retry_keyboard(card_id))
        return

    undo = gate.build_undo_op(op, payload)
    reply_markup = None
    if undo is not None:
        undo_op, summary = undo
        undo_id = uuid.uuid4().hex[:8]
        gate.save_undo(sender, undo_id, undo_op, summary, session_key)
        reply_markup = _undo_keyboard(undo_id)

    outcome_line = _result_line(payload, op)
    gate.audit({
        "session": card.get("sender"),
        "op": op.get("label"),
        "outcome": "retried_by_button" if retry else "approved_by_button",
        "result": json.dumps(payload, ensure_ascii=False, default=str)[:200] if payload else "error",
    })
    history.record_turn(session_key, "ещё раз" if retry else "да", f"{text}\n{outcome_line}")
    await _edit_query(query, text + "\n\n" + outcome_line, reply_markup)


async def _handle_undo(query: Any, undo_id: str) -> None:
    sender = _sender(query)
    entry, reason = gate.claim_undo(undo_id, sender)
    if entry is None:
        await query.answer("Это не ваша отмена" if reason == "wrong_user" else "Уже отменено")
        return
    await query.answer("Отменяю…")
    undo_op = entry.get("op") if isinstance(entry.get("op"), dict) else {}
    payload = await asyncio.get_running_loop().run_in_executor(None, fastpath.execute_confirmed, undo_op)
    gate.audit({
        "session": entry.get("session_key"),
        "op": undo_op.get("label"),
        "outcome": "undone_by_button",
        "result": json.dumps(payload, ensure_ascii=False, default=str)[:200] if payload else "error",
    })
    base = str(getattr(_message(query), "text", "") or "")
    line = ("↩️ Действие отменено." if payload is not None
            else "❌ Не удалось отменить действие. Подробности в логе.")
    await _edit_query(query, (base + "\n\n" + line) if base else line, None)


async def _handle_paged(query: Any, qid: str, action: str) -> None:
    if not qid or action not in ("next", "prev", "overdue", "file", "refresh"):
        return
    try:
        from . import queries
    except Exception:
        await query.answer(STALE_LINE, show_alert=True)
        return
    if action != "file":
        await query.answer("⏳ Обновляю…")
    try:
        result, file_payload = await asyncio.get_running_loop().run_in_executor(
            None, queries.page_action, qid, action,
        )
    except Exception:
        logger.warning("jev-router: page_action failed", exc_info=True)
        result, file_payload = None, None

    if action == "file" and file_payload:
        filename, content = file_payload
        adapter = get_adapter()
        sender = _sender(query)
        chat_id, thread_id = chat_info(sender)
        if chat_id is None:
            chat_id = str(getattr(_message(query), "chat_id", "") or "") or None
        if adapter is not None and chat_id is not None:
            sent = await _send_document(adapter, str(chat_id), thread_id, str(filename), content)
            await query.answer("📎 Файл отправлен" if sent else "Не удалось отправить файл",
                               show_alert=not sent)
            return
        await query.answer("Не удалось отправить файл", show_alert=True)
        return

    if result is not None:
        await _edit_query(query, _paged_text(result), _paged_keyboard(result))
        return
    await query.answer(STALE_LINE, show_alert=True)


def _inject(prompt: str, sender: str) -> bool:
    """Hand a free-form request back to Hermes via the stored plugin context."""
    if _plugin_ctx is None or not hasattr(_plugin_ctx, "inject_message"):
        logger.warning("jev-router: no plugin ctx.inject_message available")
        return False
    chat_id, thread_id = chat_info(sender)
    origin: dict[str, Any] = {"platform": "telegram", "user_id": str(sender)}
    if chat_id:
        origin["chat_id"] = str(chat_id)
    if thread_id:
        origin["thread_id"] = str(thread_id)
    try:
        _plugin_ctx.inject_message(prompt, origin=origin)
    except TypeError:
        try:
            _plugin_ctx.inject_message(prompt)
        except Exception:
            logger.warning("jev-router: inject_message failed", exc_info=True)
            return False
    except Exception:
        logger.warning("jev-router: inject_message failed", exc_info=True)
        return False
    return True


async def _handle_ambiguity(query: Any, aid: str, index_text: str) -> None:
    sender = _sender(query)
    entry, reason = gate.claim_ambiguity(aid, sender)
    if entry is None:
        await query.answer("Это не ваш запрос" if reason == "wrong_user" else "Выбор устарел")
        return
    options = entry.get("options") if isinstance(entry.get("options"), list) else []
    try:
        index = int(index_text)
    except (TypeError, ValueError):
        index = -1
    if not 0 <= index < len(options):
        await query.answer("Выбор устарел")
        return
    option = options[index] if isinstance(options[index], dict) else {}
    raw_text = str(entry.get("raw_text") or "")
    await query.answer()

    if option.get("kind") == "query":
        await _edit_query(query, "⏳ Выполняю запрос…", None)
        try:
            from . import queries

            spec = option.get("spec") if isinstance(option.get("spec"), dict) else {}
            result = await asyncio.get_running_loop().run_in_executor(
                None, queries.execute, spec, raw_text,
            )
        except Exception:
            logger.warning("jev-router: ambiguity query failed", exc_info=True)
            result = None
        if result is not None:
            await _edit_query(query, _paged_text(result), _paged_keyboard(result))
        else:
            await _edit_query(query, "❌ Не удалось получить данные.", None)
        return

    await _edit_query(query, "⏳ Передаю запрос…", None)
    _inject(str(option.get("prompt") or raw_text), sender)
