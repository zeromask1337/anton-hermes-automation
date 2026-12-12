"""T3-style single dynamic status line and typing indicator.

Instead of streaming the full reasoning text, one editable Telegram message per turn shows
the latest meaningful reasoning line (``💭 …``) or a crisp tool label (``⚙️ …``). Every
Telegram call is throttled and dispatched onto the gateway loop: ``on_stream_delta`` and
``on_tool_start`` run on Hermes stream-hook worker threads, never on the loop.

The bubble is enabled by default; ``JEV_THINKING_STATUS=0`` disables the status line and the
typing indicator cleanly.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Iterator, Optional

from . import buttons

logger = logging.getLogger(__name__)

STATUS_KEY_PREFIX = "jev:thinking:"
MIN_EDIT_INTERVAL = 1.2
TOOL_EDIT_INTERVAL = 0.6
REASONING_BUFFER_LIMIT = 4000
TYPING_INTERVAL = 4.5
MAX_LINE = 90

_MD_MARKERS = re.compile(r"[*_`#>~]+")
_BULLET = re.compile(r"^\s*(?:[-•·▪◦]+|\d+[.)])\s+")
_FALSY = {"0", "false", "no", "off", "disable", "disabled"}


def _enabled() -> bool:
    return str(os.environ.get("JEV_THINKING_STATUS", "1")).strip().lower() not in _FALSY


@dataclass
class _State:
    sender: str = ""
    chat_id: Optional[str] = None
    thread_id: Optional[str] = None
    closed: bool = False
    reasoning: str = ""
    last_text: str = ""
    last_edit: float = 0.0
    pending: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)


_states: dict[str, _State] = {}
_states_lock = threading.Lock()


def _status_key(session_id: str) -> str:
    return f"{STATUS_KEY_PREFIX}{session_id}"


def _get_state(session_id: str) -> Optional[_State]:
    with _states_lock:
        return _states.get(str(session_id))


def _resolve_chat(state: _State) -> tuple[Optional[str], Optional[str]]:
    """Prefer the bound ids; re-read ``buttons`` when the binding was not known yet."""
    if state.chat_id is None and state.sender:
        chat_id, thread_id = buttons.chat_info(state.sender)
        if chat_id is not None:
            state.chat_id = str(chat_id)
        if thread_id is not None:
            state.thread_id = str(thread_id)
    return state.chat_id, state.thread_id


def bind_session(session_id: str, sender: str) -> None:
    """Associate a Hermes session with the sender's DM chat and topic."""
    if not _enabled() or not session_id or not sender:
        return
    chat_id, thread_id = buttons.chat_info(str(sender))
    with _states_lock:
        state = _states.get(str(session_id))
        if state is None:
            state = _states[str(session_id)] = _State()
        state.sender = str(sender)
        if chat_id is not None:
            state.chat_id = str(chat_id)
        if thread_id is not None:
            state.thread_id = str(thread_id)


def on_stream_start(session_id: str) -> None:
    """Open/reset the turn's status state so earlier reasoning never leaks in."""
    if not _enabled() or not session_id:
        return
    with _states_lock:
        state = _states.get(str(session_id))
        if state is None:
            state = _states[str(session_id)] = _State()
        state.closed = False
        state.reasoning = ""
        state.last_text = ""
        state.last_edit = 0.0
        state.pending = False


def _clean_line(raw: str) -> str:
    line = _MD_MARKERS.sub("", str(raw or ""))
    line = _BULLET.sub("", line)
    line = " ".join(line.split())
    return line.strip(" -:;•")


def _latest_line(text: str) -> str:
    """The latest meaningful line: markdown stripped, short lines skipped, clipped to 90."""
    for raw in reversed(str(text or "").splitlines()):
        line = _clean_line(raw)
        if len(line) >= 4:
            return line[:MAX_LINE].rstrip() + ("…" if len(line) > MAX_LINE else "")
    return ""


def _schedule(coro: Any, loop: Any = None) -> bool:
    """Run ``coro`` on the gateway loop from any thread; close it if that is impossible."""
    loop = loop if loop is not None else buttons.get_loop()
    if loop is None or loop.is_closed():
        coro.close()
        return False
    try:
        asyncio.run_coroutine_threadsafe(coro, loop)
        return True
    except Exception:
        coro.close()
        logger.debug("jev-router: could not schedule a status update", exc_info=True)
        return False


async def _delete_status(adapter: Any, chat_id: str, status_key: str,
                         message_id: Optional[str] = None) -> None:
    """Delete the status bubble and evict the adapter's cached id for this key."""
    ids = getattr(adapter, "_status_message_ids", None)
    key = (str(chat_id), str(status_key))
    target = message_id
    if target is None and isinstance(ids, dict):
        target = ids.get(key)
    try:
        if target is not None and hasattr(adapter, "delete_message"):
            await adapter.delete_message(str(chat_id), str(target))
    except Exception:
        logger.debug("jev-router: could not delete the status bubble", exc_info=True)
    finally:
        if isinstance(ids, dict):
            ids.pop(key, None)


async def _apply_status(state: _State, adapter: Any, chat_id: str, thread_id: Optional[str],
                        status_key: str, content: str) -> None:
    """Send or edit the single status message; tidy up if ``clear()`` won the race."""
    success = False
    message_id: Optional[str] = None
    try:
        metadata = {"thread_id": str(thread_id)} if thread_id else None
        result = await adapter.send_or_update_status(
            str(chat_id), status_key, content, metadata=metadata,
        )
        success = bool(getattr(result, "success", True))
        message_id = getattr(result, "message_id", None)
    except Exception:
        logger.debug("jev-router: status update failed", exc_info=True)
    finally:
        closed = state.closed
        if closed:
            # The turn ended while this edit was in flight: never leave a zombie bubble.
            await _delete_status(adapter, chat_id, status_key,
                                 str(message_id) if message_id is not None else None)
        with state.lock:
            state.pending = False
            if not success and not closed and message_id is None:
                state.last_text = ""  # allow the next delta/tool to retry


def _update(session_id: str, text: str, *, min_interval: float) -> None:
    """Throttle and dispatch one status-line update for this session."""
    state = _get_state(session_id)
    if state is None:
        return
    with state.lock:
        if state.closed or state.pending:
            return
        if text == state.last_text:
            return
        now = time.monotonic()
        if now - state.last_edit < min_interval:
            return
        chat_id, thread_id = _resolve_chat(state)
        adapter = buttons.get_adapter()
        loop = buttons.get_loop()
        if (adapter is None or loop is None or chat_id is None
                or not hasattr(adapter, "send_or_update_status")):
            return
        state.last_text = text
        state.last_edit = now
        state.pending = True
    status_key = _status_key(session_id)
    scheduled = _schedule(
        _apply_status(state, adapter, str(chat_id), thread_id, status_key, text), loop,
    )
    if not scheduled:
        with state.lock:
            state.pending = False
            state.last_text = ""


def on_stream_delta(session_id: str, delta: str, kind: str = "text") -> None:
    """Keep only reasoning deltas; show the latest meaningful line, throttled."""
    if kind != "reasoning" or not delta or not _enabled() or not session_id:
        return
    state = _get_state(session_id)
    if state is None:
        return
    with state.lock:
        if state.closed:
            return
        state.reasoning = (state.reasoning + str(delta))[-REASONING_BUFFER_LIMIT:]
        buffer = state.reasoning
    line = _latest_line(buffer)
    if not line:
        return
    _update(session_id, f"💭 {line}", min_interval=MIN_EDIT_INTERVAL)


def _short_name(tool_name: str) -> str:
    name = str(tool_name or "")
    return name.rsplit("__", 1)[-1] if name.startswith("mcp__") else name


def _tool_label(tool_name: str, args: Any = None) -> str:
    """One crisp Russian line for the running tool."""
    short = _short_name(tool_name)
    low = short.lower()
    if low.startswith("bx24_"):
        if "crm" in low:
            return "⚙️ Bitrix24: CRM…"
        if "calendar" in low:
            return "⚙️ Bitrix24: календарь…"
        if "task" in low:
            return "⚙️ Bitrix24: задачи…"
        if "hr" in low or "department" in low or "user" in low:
            return "⚙️ Bitrix24: сотрудники…"
        return "⚙️ Bitrix24…"
    if low == "terminal":
        command = ""
        if isinstance(args, dict):
            command = str(args.get("command") or "")
        elif isinstance(args, str):
            command = args
        if "himalaya" in command.lower():
            return "⚙️ Gmail…"
        return "⚙️ Выполняю команду…"
    short = " ".join(short.split())[:60] or "инструмент"
    return f"⚙️ {short}…"


def on_tool_start(session_id: str, tool_name: str, args: Any = None) -> None:
    """Reuse the same status message for the currently running tool."""
    if not _enabled() or not session_id:
        return
    if _get_state(session_id) is None:
        return
    _update(session_id, _tool_label(tool_name, args), min_interval=TOOL_EDIT_INTERVAL)


def clear(session_id: str) -> None:
    """Close the turn and delete the bubble, even when an edit is still in flight."""
    state = _get_state(session_id)
    if state is None:
        return
    with state.lock:
        state.closed = True
        state.reasoning = ""
        chat_id = state.chat_id
    adapter = buttons.get_adapter()
    loop = buttons.get_loop()
    if adapter is None or loop is None or chat_id is None:
        return
    _schedule(_delete_status(adapter, str(chat_id), _status_key(session_id)), loop)


async def _send_typing_safe(adapter: Any, chat_id: str, thread_id: Optional[str]) -> None:
    metadata = {"thread_id": str(thread_id)} if thread_id else None
    try:
        await adapter.send_typing(str(chat_id), metadata=metadata)
    except Exception:
        logger.debug("jev-router: typing indicator failed", exc_info=True)


def _typing_loop(chat_id: str, thread_id: Optional[str], stop: threading.Event) -> None:
    while not stop.is_set():
        adapter = buttons.get_adapter()
        loop = buttons.get_loop()
        if adapter is not None and loop is not None and hasattr(adapter, "send_typing"):
            _schedule(_send_typing_safe(adapter, chat_id, thread_id), loop)
        if stop.wait(TYPING_INTERVAL):
            break


@contextlib.contextmanager
def typing(sender: str) -> Iterator[None]:
    """Keep the Telegram typing indicator alive while a zero-LLM fastpath read runs."""
    if not _enabled():
        yield
        return
    chat_id, thread_id = buttons.chat_info(str(sender))
    if not chat_id or buttons.get_adapter() is None or buttons.get_loop() is None:
        yield
        return
    stop = threading.Event()
    worker = threading.Thread(
        target=_typing_loop, args=(str(chat_id), thread_id, stop),
        daemon=True, name="jev-typing",
    )
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join(timeout=1.0)


__all__ = [
    "bind_session", "on_stream_start", "on_stream_delta", "on_tool_start", "clear", "typing",
    "MIN_EDIT_INTERVAL", "TOOL_EDIT_INTERVAL", "REASONING_BUFFER_LIMIT", "TYPING_INTERVAL",
]
