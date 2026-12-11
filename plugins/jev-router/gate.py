"""Unified write firewall and disk-backed confirmation state.

Every Bitrix24 write and email send passes one gate:
1. Prompt-injected turns are blocked.
2. Creates require a same-entity read in the turn (a duplicate check or an agent read).
3. Unconfirmed writes are held, persisted to ``$HERMES_HOME/jev/state.json`` for one sender,
   and presented as a Telegram confirmation card or a text question. A confirmation lives
   for ``PENDING_TTL_SECS`` seconds, then expires on its own.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

STATE_DIR = Path(os.environ.get("HERMES_HOME", "/opt/data")) / "jev"
STATE_FILE = STATE_DIR / "state.json"
AUDIT_FILE = STATE_DIR / "audit.jsonl"
PENDING_TTL_SECS = 10
PENDING_TTL = PENDING_TTL_SECS  # legacy alias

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


def expire_card(card_id: str) -> Optional[dict[str, Any]]:
    """Atomically drop a still-pending card and return its entry, or ``None`` when resolved."""
    state = _load_state()
    for key, entry in list(state.items()):
        if not isinstance(entry, dict) or str(entry.get("card_id")) != str(card_id):
            continue
        state.pop(key, None)
        try:
            _save_state(state)
        except OSError:
            logger.warning("jev-router: pending state write failed", exc_info=True)
            return None
        return {**entry, "sender": str(key)}
    return None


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
    "tasks": "задачу", "tasks.task": "задачу", "crm.deal": "сделку", "crm.lead": "лид",
    "crm.contact": "контакт",
    "crm.company": "компанию", "crm.item": "счёт", "user": "сотрудника", "sonet_group": "проект",
    "task.commentitem": "комментарий", "im.message": "сообщение", "disk.file": "файл",
    "calendar.event": "событие календаря",
}
VERB_RU = {
    "add": "Создать", "create": "Создать", "delete": "Удалить", "update": "Изменить",
    "send": "Отправить", "complete": "Завершить", "start": "Начать", "delegate": "Делегировать",
    "terminate": "Остановить", "kill": "Остановить", "invite": "Пригласить", "dismiss": "Уволить",
}


PREVIEW_NOUN = {
    "task": "Задача", "deal": "Сделка", "lead": "Лид", "contact": "Контакт",
    "company": "Компания", "invoice": "Счёт", "quote": "Коммерческое предложение",
    "project": "Проект", "employee": "Сотрудник", "calendar": "Событие",
    "activity": "Дело", "product": "Товар",
}
FIELD_RU = {
    "TITLE": "Название", "NAME": "Имя", "LAST_NAME": "Фамилия", "SUBJECT": "Тема",
    "RESPONSIBLE_ID": "Ответственный", "ASSIGNED_BY_ID": "Ответственный",
    "DEADLINE": "Срок", "STATUS": "Статус", "STAGE_ID": "Стадия",
    "OPPORTUNITY": "Сумма", "CURRENCY_ID": "Валюта", "DESCRIPTION": "Описание",
    "GROUP_ID": "Проект", "PRIORITY": "Приоритет", "ACCOMPLICES": "Соисполнители",
    "AUDITORS": "Наблюдатели", "COMMENTS": "Комментарий", "CLOSED": "Завершена",
}
DESTRUCTIVE_VERBS = {"delete", "dismiss", "terminate", "kill", "remove"}
UPDATE_VERBS = {"update", "change", "edit", "modify", "set"}
ID_ONLY_KEYS = {"ID", "TASKID", "ENTITYID", "ELEMENTID", "ACTION", "METHOD", "CONFIRM", "PARAMS", "FIELDS"}


def _flat(value: Any) -> str:
    if value is None or isinstance(value, (dict, list)):
        return ""
    return " ".join(str(value).split())


def _clip(value: Any, limit: int) -> str:
    text = " ".join(re.sub(r"<[^>]+>", " ", _flat(value)).split())
    if len(text) <= limit:
        return text
    return text[:limit].rstrip(" ,;:—-") + "…"


def _fields(op: dict[str, Any]) -> dict[str, Any]:
    args = op.get("args") if isinstance(op.get("args"), dict) else {}
    params = args.get("params") if isinstance(args.get("params"), dict) else args
    fields = params.get("fields") if isinstance(params.get("fields"), dict) else None
    return fields if fields is not None else params


def _deep_value(node: Any, keys: tuple[str, ...], depth: int = 0) -> str:
    if depth > 5:
        return ""
    if isinstance(node, str):
        try:
            return _deep_value(json.loads(node), keys, depth + 1)
        except ValueError:
            return ""
    if isinstance(node, dict):
        for key in keys:
            value = node.get(key)
            if value not in (None, "") and not isinstance(value, (dict, list)):
                return _flat(value)
        for value in node.values():
            found = _deep_value(value, keys, depth + 1)
            if found:
                return found
        return ""
    if isinstance(node, list):
        for value in node[:5]:
            found = _deep_value(value, keys, depth + 1)
            if found:
                return found
    return ""


def _deadline_text(value: Any) -> str:
    text = _flat(value)
    if not text:
        return ""
    try:
        return "до " + datetime.fromisoformat(text).strftime("%d.%m.%Y")
    except ValueError:
        return text


def _title_from_fields(fields: dict[str, Any]) -> str:
    for key in ("TITLE", "title", "SUBJECT", "subject", "NAME", "name"):
        value = _flat(fields.get(key))
        if not value:
            continue
        if key.lower() == "name":
            last = _flat(fields.get("LAST_NAME") or fields.get("lastName"))
            value = f"{value} {last}".strip()
        return _clip(value, 120)
    return ""


def _changes(fields: dict[str, Any], preview: dict[str, str]) -> list[str]:
    parts: list[str] = []
    for key, value in fields.items():
        upper = str(key).upper()
        if upper in ID_ONLY_KEYS:
            continue
        text = _flat(value)
        if not text:
            continue
        if upper == "DEADLINE":
            text = _deadline_text(value)
        elif upper in ("RESPONSIBLE_ID", "ASSIGNED_BY_ID"):
            text = _flat(preview.get("responsible")) or text
        label = FIELD_RU.get(upper, str(key))
        parts.append(f"{label}: {_clip(text, 80)}")
    return parts


def _verb_and_icon(op: dict[str, Any], label: str) -> tuple[str, str]:
    action = label.rpartition(".")[2].lower()
    verb = action.rsplit("_", 1)[-1] if action else ""
    if op.get("create") or verb in ("add", "create"):
        kind = "create"
    elif verb in DESTRUCTIVE_VERBS:
        kind = "delete"
    elif verb in UPDATE_VERBS or action.endswith(("_update", "_change")):
        kind = "update"
    else:
        kind = "other"
    icon = {"delete": "⚠️", "update": "✏️"}.get(kind, "📋")
    return kind, icon


def ttl_hint() -> str:
    """Short footer that tells the user the card is time-limited."""
    try:
        secs = float(PENDING_TTL_SECS)
    except (TypeError, ValueError):
        return ""
    human = str(int(secs)) if secs.is_integer() else f"{secs:g}"
    return f"⏱ {human} сек. на подтверждение"


def confirmation_text(op: dict[str, Any], *, preview: Optional[dict[str, str]] = None,
                       with_buttons: bool = False) -> str:
    """Rich Russian confirmation card; omit the text-approval hint when buttons are attached."""
    preview = preview if isinstance(preview, dict) else {}
    tool = str(op.get("tool") or "")
    label = str(op.get("label") or "")
    args = op.get("args") if isinstance(op.get("args"), dict) else {}
    fields = _fields(op)

    if label == "email send":
        head = "Отправить письмо"
    else:
        name = tool.rsplit("__", 1)[-1]
        prefix, _, action = label.rpartition(".")
        verb_key = action.lower().rsplit("_", 1)[-1] if action else ""
        entity = ENTITY_RU.get(prefix if name == "bx24_call" else name) or f"объект {prefix or name}"
        head = f"{VERB_RU.get(verb_key, VERB_RU.get(action.lower(), 'Выполнить'))} {entity}"

    kind, icon = _verb_and_icon(op, label)
    lines = [f"{icon} Подтвердите действие: {head}"]

    rid = _flat(preview.get("id")) or _deep_value(args, ("taskId", "id", "ID", "entityId"))
    ptitle = _clip(preview.get("title"), 120)
    noun = PREVIEW_NOUN.get(str(preview.get("kind") or ""), "Запись")
    if rid:
        lines.append(f"• {noun}: #{rid} — {ptitle}" if ptitle else f"• Запись: #{rid}")

    title = ptitle or _title_from_fields(fields)
    if kind == "create" and title:
        lines.append(f"• Название: {title}")
    elif title and not rid:
        lines.append(f"• Название: {title}")

    changed = _changes(fields, preview) if kind == "update" else []
    changed_keys = {str(key).upper() for key in fields} if kind == "update" else set()
    if changed:
        lines.append("• Изменяется: " + "; ".join(changed[:5]))

    responsible = (_flat(preview.get("responsible"))
                   or _deep_value(fields, ("RESPONSIBLE_ID", "responsibleId", "ASSIGNED_BY_ID")))
    if responsible and not ({"RESPONSIBLE_ID", "ASSIGNED_BY_ID"} & changed_keys):
        lines.append(f"• Ответственный: {responsible}")
    deadline = _flat(preview.get("deadline")) or _deadline_text(fields.get("DEADLINE"))
    if deadline and "DEADLINE" not in changed_keys:
        lines.append(f"• Срок: {deadline}")

    status = _clip(preview.get("status"), 80)
    if status:
        lines.append(f"• Статус: {status}")
    amount = _flat(preview.get("amount"))
    if not amount and kind == "create":
        opportunity = _flat(fields.get("OPPORTUNITY"))
        currency = _flat(fields.get("CURRENCY_ID"))
        amount = " ".join(part for part in (opportunity, currency) if part)
    if amount:
        lines.append(f"• Сумма: {amount}")
    when = _flat(preview.get("when"))
    if when:
        lines.append(f"• Когда: {when}")
    email = _flat(preview.get("email"))
    if email:
        lines.append(f"• Email: {email}")
    position = _flat(preview.get("position"))
    if position:
        lines.append(f"• Должность: {position}")
    description = _clip(preview.get("description"), 140)
    if not description and kind == "create":
        description = _clip(fields.get("DESCRIPTION"), 140)
    if description:
        lines.append(f"• Описание: {description}")

    text = "\n".join(lines)
    if len(text) > 3400:
        text = text[:3399] + "…"
    if with_buttons:
        hint = ttl_hint()
        return f"{text}\n{hint}" if hint else text
    return text + "\nОтветьте «да», чтобы выполнить, или «нет», чтобы отменить."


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
