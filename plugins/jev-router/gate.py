"""Unified write firewall and disk-backed confirmation state.

Every Bitrix24 write and email send passes one gate:
1. Prompt-injected turns are blocked.
2. Creates require a same-entity read in the turn (a duplicate check or an agent read).
3. Unconfirmed writes are held, persisted to ``$HERMES_HOME/jev/state.json`` for one sender,
   and presented as a Telegram confirmation card or a text question.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

STATE_DIR = Path(os.environ.get("HERMES_HOME", "/opt/data")) / "jev"
STATE_FILE = STATE_DIR / "state.json"
AUDIT_FILE = STATE_DIR / "audit.jsonl"
PENDING_TTL_SECS = 1800

READ_ACTIONS = {
    "list", "get", "fields", "search", "current", "summary", "count", "counters", "status", "info",
    "history", "members", "messages", "recent", "view", "getlist", "find", "check", "health",
    "profile", "dialogs", "sessions", "lookup", "stages", "read", "download", "available",
}
READ_METHOD_PREFIXES = (
    "get", "list", "fields", "search", "count", "current", "status", "check", "summary", "info",
    "find", "view", "history",
)
READ_ACTION_RE = re.compile(
    r"^(get|list|search|count|fields|status|info|history|current|recent|view|find|check)"
    r"|_(list|get|search|fields|count|status|info|history)$"
)
CREATE_ACTIONS = {"add", "create"}
NO_ARG_READS = {"bx24_health", "bx24_crm_summary"}
EMAIL_SEND = re.compile(r"\bhimalaya\b[^|;&\n]*\b(send|reply|forward)\b")

ENTITY_KEY_MAP = {
    "bx24_tasks": "entity:tasks",
    "tasks.task": "entity:tasks",
    "task.item": "entity:tasks",
    "bx24_crm_deals": "entity:deals",
    "crm.deal": "entity:deals",
    "bx24_crm_leads": "entity:leads",
    "crm.lead": "entity:leads",
    "bx24_crm_contacts": "entity:contacts",
    "crm.contact": "entity:contacts",
    "bx24_crm_companies": "entity:companies",
    "crm.company": "entity:companies",
    "bx24_projects": "entity:projects",
    "sonet_group": "entity:projects",
    "bx24_users": "entity:users",
    "bx24_hr": "entity:users",
    "user": "entity:users",
    "bx24_calendar": "entity:calendar",
    "calendar.event": "entity:calendar",
}

_turns: dict[str, dict[str, Any]] = {}


@dataclass(frozen=True)
class Op:
    kind: str  # "read" | "write"
    label: str
    key: str  # unified entity dedup key
    create: bool = False


def _entity_key(raw: str) -> str:
    return ENTITY_KEY_MAP.get(raw, raw)


def classify(tool: str, args: Any) -> Optional[Op]:
    args = args if isinstance(args, dict) else {}
    raw = str(tool or "")
    name = raw.rsplit("__", 1)[-1] if raw.startswith("mcp__") else raw

    if name == "terminal":
        command = str(args.get("command") or "")
        return Op("write", "email send", "email") if EMAIL_SEND.search(command) else None

    if name == "bx24_call":
        method = str(args.get("method") or "").strip()
        if not method:
            return Op("write", "bx24_call", "bx24_call")
        prefix, _, last = method.rpartition(".")
        if not prefix:
            prefix, last = method, method
        kind = "read" if last.lower().startswith(READ_METHOD_PREFIXES) else "write"
        return Op(kind, method, _entity_key(prefix), create=last.lower().startswith(("add", "create")))

    if name.startswith("bx24_"):
        action = str(args.get("action") or "").strip().lower()
        key = _entity_key(name)
        if not action:
            kind = "read" if name in NO_ARG_READS else "write"
            return Op(kind, name, key)
        kind = "read" if (action in READ_ACTIONS or READ_ACTION_RE.search(action)) else "write"
        is_create = action in CREATE_ACTIONS or action.endswith(("_add", "_create"))
        return Op(kind, f"{name[len('bx24_'):]}.{action}", key, create=is_create)

    return None


def _outcome(result: Any) -> str:
    text = str(result or "")
    if text.lower().startswith("blocked") or "BLOCKED" in text:
        return "blocked"
    if '"error"' in text:
        return "error"
    return "ok"


def audit(entry: dict[str, Any]) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with AUDIT_FILE.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"ts": int(time.time()), **entry}, ensure_ascii=False) + "\n")
    except OSError:
        logger.warning("jev-router: audit write failed", exc_info=True)


def _load_state() -> dict[str, Any]:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(state: dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=STATE_DIR, prefix="state-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(state, handle, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def _expired(entry: dict[str, Any]) -> bool:
    try:
        return time.time() - float(entry.get("ts", 0)) > PENDING_TTL_SECS
    except (TypeError, ValueError):
        return True


def save_pending(sender: str, card_id: str, text: str, op: dict[str, Any], session_key: str) -> None:
    state = _load_state()
    state[str(sender)] = {
        "card_id": str(card_id),
        "text": str(text)[:6000],
        "op": op if isinstance(op, dict) else {},
        "session_key": str(session_key or ""),
        "ts": time.time(),
    }
    try:
        _save_state(state)
    except OSError:
        logger.warning("jev-router: pending state write failed", exc_info=True)


def get_pending(sender: str) -> Optional[dict[str, Any]]:
    """The sender's single pending confirmation, or ``None`` when absent or expired."""
    entry = _load_state().get(str(sender))
    if not isinstance(entry, dict):
        return None
    if _expired(entry):
        clear_pending(sender)
        return None
    return entry


def claim_by_card(card_id: str, sender: str) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Atomically claim a card from disk. Returns ``(card, None)`` or ``(None, reason)``."""
    state = _load_state()
    for key, entry in list(state.items()):
        if not isinstance(entry, dict) or str(entry.get("card_id")) != str(card_id):
            continue
        if _expired(entry):
            state.pop(key, None)
            try:
                _save_state(state)
            except OSError:
                logger.warning("jev-router: pending state write failed", exc_info=True)
            return None, "missing"
        if str(key) != str(sender):
            return None, "wrong_user"
        state.pop(key, None)
        try:
            _save_state(state)
        except OSError:
            logger.warning("jev-router: pending state write failed", exc_info=True)
        return {**entry, "sender": str(key)}, None
    return None, "missing"


def clear_pending(sender: str) -> None:
    state = _load_state()
    if str(sender) not in state:
        return
    state.pop(str(sender), None)
    try:
        _save_state(state)
    except OSError:
        logger.warning("jev-router: pending state write failed", exc_info=True)


def start_turn(session_id: str, sender: str, route: str, injected: bool) -> dict[str, Any]:
    current = {
        "sender": str(sender),
        "route": route,
        "injected": injected,
        "approved": False,
        "reads": set(),
        "writes": 0,
        "blocked": None,
    }
    _turns[session_id] = current
    return current


def end_turn(session_id: str) -> Optional[dict[str, Any]]:
    return _turns.pop(session_id, None)


def turn(session_id: str) -> dict[str, Any]:
    return _turns.setdefault(session_id, {
        "sender": "default", "route": "chat", "injected": False,
        "approved": False, "reads": set(), "writes": 0, "blocked": None,
    })


def blocked_write(session_id: str) -> Optional[dict[str, Any]]:
    return _turns.get(session_id, {}).get("blocked")


def gate(tool: str, args: Any, session_id: str) -> Optional[dict[str, Any]]:
    op = classify(tool, args)
    if op is None or op.kind == "read":
        return None
    current = turn(session_id)
    if current["injected"]:
        audit({"session": session_id, "op": op.label, "outcome": "blocked", "reason": "injection"})
        return {
            "action": "block",
            "message": "Blocked: the latest message tried to instruct the assistant. No writes this turn.",
        }
    if current["approved"]:
        return None
    if op.create and op.key not in current["reads"]:
        audit({"session": session_id, "op": op.label, "outcome": "blocked", "reason": "no_dedup_read"})
        return {
            "action": "block",
            "message": "Blocked: run a duplicate check first (read the same entity by title in this turn).",
        }
    current["blocked"] = {
        "tool": tool,
        "args": args if isinstance(args, dict) else {},
        "label": op.label,
        "create": op.create,
    }
    audit({"session": session_id, "op": op.label, "outcome": "held", "reason": "needs_confirmation"})
    return {
        "action": "block",
        "message": (
            f"Not executed yet: {op.label} is held for the user's confirmation. "
            "Do not call it again in this turn. Finish your reply now."
        ),
    }


ENTITY_RU = {
    "bx24_tasks": "задачу", "bx24_crm_deals": "сделку", "bx24_crm_leads": "лид",
    "bx24_crm_contacts": "контакт", "bx24_crm_companies": "компанию", "bx24_crm_invoices": "счёт",
    "bx24_crm_quotes": "коммерческое предложение", "bx24_crm_activities": "дело CRM",
    "bx24_crm_products": "товар", "bx24_projects": "проект", "bx24_users": "сотрудника",
    "bx24_hr": "сотрудника", "bx24_departments": "отдел", "bx24_im": "сообщение",
    "bx24_im_chat": "чат", "bx24_disk": "файл", "bx24_calendar": "событие календаря",
    "bx24_lists": "элемент списка", "bx24_workflows": "бизнес-процесс", "bx24_mail": "письмо",
    "bx24_smart_processes": "элемент смарт-процесса", "bx24_openlines": "открытую линию",
    "tasks.task": "задачу", "crm.deal": "сделку", "crm.lead": "лид", "crm.contact": "контакт",
    "crm.company": "компанию", "crm.item": "счёт", "user": "сотрудника", "sonet_group": "проект",
    "task.commentitem": "комментарий", "im.message": "сообщение", "disk.file": "файл",
    "calendar.event": "событие календаря",
}
VERB_RU = {
    "add": "Создать", "create": "Создать", "delete": "Удалить", "update": "Изменить",
    "send": "Отправить", "complete": "Завершить", "start": "Начать", "delegate": "Делегировать",
    "terminate": "Остановить", "kill": "Остановить", "invite": "Пригласить", "dismiss": "Уволить",
}


def _details(args: dict[str, Any]) -> str:
    payload = args.get("params") if isinstance(args.get("params"), dict) else args
    fields = payload.get("fields") if isinstance(payload.get("fields"), dict) else payload
    parts: list[str] = []
    for key in ("TITLE", "NAME", "SUBJECT", "title", "name"):
        value = fields.get(key)
        if value:
            parts.append(f"«{value}»")
            break
    for key in ("RESPONSIBLE_ID", "DEADLINE", "GROUP_ID", "STAGE_ID", "OPPORTUNITY", "ID", "id", "taskId", "CHAT_ID"):
        value = fields.get(key) if key in fields else payload.get(key)
        if value not in (None, ""):
            parts.append(f"{key}: {value}")
    return ", ".join(parts)


def confirmation_text(op: dict[str, Any], with_buttons: bool = False) -> str:
    """Clean Russian description; omit the text-approval hint when inline buttons are attached."""
    tool = str(op.get("tool") or "")
    label = str(op.get("label") or "")
    if label == "email send":
        head = "Отправить письмо"
    else:
        name = tool.rsplit("__", 1)[-1]
        prefix, _, action = label.rpartition(".")
        verb_key = action.lower().rsplit("_", 1)[-1] if action else ""
        entity = ENTITY_RU.get(prefix if name == "bx24_call" else name) or f"объект {prefix or name}"
        head = f"{VERB_RU.get(verb_key, VERB_RU.get(action.lower(), 'Выполнить'))} {entity}"
    details = _details(op.get("args") or {})
    if details:
        head = f"{head} {details}"
    if with_buttons:
        return f"Подтвердите действие: {head}."
    return f"Подтвердите действие: {head}.\nОтветьте «да», чтобы выполнить, или «нет», чтобы отменить."


def record(tool: str, args: Any, session_id: str, result: Any) -> None:
    op = classify(tool, args)
    if op is None:
        return
    current = turn(session_id)
    if op.kind == "read":
        current["reads"].add(op.key)
        return
    current["writes"] += 1
    audit({
        "session": session_id,
        "op": op.label,
        "approved_draft": current["approved"],
        "outcome": _outcome(result),
    })
