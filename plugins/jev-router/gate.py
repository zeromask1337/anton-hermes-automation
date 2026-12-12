"""Unified write firewall and disk-backed confirmation state.

Every Bitrix24 write and Gmail mutation passes one gate:
1. Prompt-injected turns are blocked.
2. Creates require a same-entity read in the turn (a duplicate check or an agent read).
3. Unconfirmed writes are held, persisted to ``$HERMES_HOME/jev/state.json`` for one sender,
   and presented as a Telegram confirmation card or a text question. A confirmation lives
   for ``PENDING_TTL_SECS`` seconds, then expires on its own.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

STATE_DIR = Path(os.environ.get("HERMES_HOME", "/opt/data")) / "jev"
STATE_FILE = STATE_DIR / "state.json"
AUDIT_FILE = STATE_DIR / "audit.jsonl"
PENDING_TTL_SECS = 300
PENDING_TTL = PENDING_TTL_SECS  # legacy alias
MAX_PENDING_PER_SENDER = 5
EDIT_WAIT_TTL_SECS = 180
UNDO_TTL_SECS = 300
AMBIGUITY_TTL_SECS = 180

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
EMAIL_MUTATION = re.compile(r"\bhimalaya\b[^|;&\n]*?\b(move|delete|flag)\b")
EMAIL_HEADS = {
    "email move": "Переместить письмо",
    "email delete": "Удалить письмо",
    "email flag": "Изменить флаги письма",
}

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
        mutation = EMAIL_MUTATION.search(command)
        if mutation:
            return Op("write", f"email {mutation.group(1)}", "email")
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
    if "Not executed yet:" in text:
        return "held"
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


def _cards(raw: Any) -> list[dict[str, Any]]:
    """Normalize one sender's on-disk entry into a list of card dicts.

    Older ``state.json`` files store a single dict per sender; newer ones store up to
    ``MAX_PENDING_PER_SENDER`` cards, newest last.
    """
    if isinstance(raw, dict):
        return [raw]
    if isinstance(raw, list):
        return [card for card in raw if isinstance(card, dict)]
    return []


def _live(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [card for card in cards if not _expired(card)]


def _store(state: dict[str, Any], sender: str, cards: list[dict[str, Any]]) -> None:
    cards = cards[-MAX_PENDING_PER_SENDER:]
    if cards:
        state[sender] = cards
    else:
        state.pop(sender, None)


def _save_quiet(state: dict[str, Any]) -> bool:
    try:
        _save_state(state)
        return True
    except OSError:
        logger.warning("jev-router: pending state write failed", exc_info=True)
        return False


def save_pending(sender: str, card_id: str, text: str, op: dict[str, Any], session_key: str) -> None:
    """Append a card for ``sender`` (replacing the same ``card_id``), keeping the 5 newest."""
    state = _load_state()
    key = str(sender)
    cards = [card for card in _live(_cards(state.get(key)))
             if str(card.get("card_id")) != str(card_id)]
    cards.append({
        "card_id": str(card_id),
        "text": str(text)[:6000],
        "op": op if isinstance(op, dict) else {},
        "session_key": str(session_key or ""),
        "ts": time.time(),
    })
    _store(state, key, cards)
    _save_quiet(state)


def get_pending(sender: str) -> Optional[dict[str, Any]]:
    """The sender's most recent unexpired confirmation, or ``None``.

    Expired cards are pruned from the on-disk entry as a side effect.
    """
    state = _load_state()
    key = str(sender)
    if key not in state:
        return None
    cards = _cards(state.get(key))
    live = _live(cards)
    if len(live) != len(cards):
        _store(state, key, live)
        _save_quiet(state)
    return live[-1] if live else None


def claim_by_card(card_id: str, sender: str) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Atomically claim one card. Returns ``(card, None)`` or ``(None, reason)``."""
    state = _load_state()
    target = str(card_id)
    for key, raw in list(state.items()):
        cards = _cards(raw)
        for index, entry in enumerate(cards):
            if str(entry.get("card_id")) != target:
                continue
            if _expired(entry):
                cards.pop(index)
                _store(state, key, _live(cards))
                _save_quiet(state)
                return None, "missing"
            if str(key) != str(sender):
                return None, "wrong_user"
            cards.pop(index)
            _store(state, key, _live(cards))
            _save_quiet(state)
            return {**entry, "sender": str(key)}, None
    return None, "missing"


def expire_card(card_id: str) -> Optional[dict[str, Any]]:
    """Atomically drop one still-pending card and return its entry, or ``None`` when resolved."""
    state = _load_state()
    target = str(card_id)
    for key, raw in list(state.items()):
        cards = _cards(raw)
        for index, entry in enumerate(cards):
            if str(entry.get("card_id")) != target:
                continue
            cards.pop(index)
            _store(state, key, _live(cards))
            if not _save_quiet(state):
                return None
            return {**entry, "sender": str(key)}
    return None


def clear_pending(sender: str, card_id: Optional[str] = None) -> None:
    """Drop one card (``card_id`` given) or every pending card for ``sender``."""
    state = _load_state()
    key = str(sender)
    if key not in state:
        return
    if card_id is None:
        state.pop(key, None)
    else:
        cards = [card for card in _cards(state.get(key))
                 if str(card.get("card_id")) != str(card_id)]
        _store(state, key, cards)
    _save_quiet(state)


def start_turn(session_id: str, sender: str, route: str, injected: bool) -> dict[str, Any]:
    current = {
        "sender": str(sender),
        "route": route,
        "injected": injected,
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
        "reads": set(), "writes": 0, "blocked": None,
    })


def blocked_write(session_id: str) -> Optional[dict[str, Any]]:
    return _turns.get(session_id, {}).get("blocked")


def operation_fingerprint(tool: object, args: object) -> Optional[str]:
    """Ignore JSON key order, preserving command strings and list order exactly."""
    if not isinstance(tool, str) or not tool or not isinstance(args, dict):
        return None
    try:
        data = json.dumps([tool, args], sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return None
    return hashlib.sha256(data.encode()).hexdigest()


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
    if current.get("approved_fingerprint"):
        fingerprint = operation_fingerprint(tool, args)
        with _memory_lock:
            if fingerprint and current.get("approved_fingerprint") == fingerprint:
                current["executing_fingerprint"] = current.pop("approved_fingerprint")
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
    if label == "email delete":
        return "delete", "⚠️"
    if label == "email send" or label in EMAIL_HEADS:
        return "email", "✉️"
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
        secs = int(round(float(PENDING_TTL_SECS)))
    except (TypeError, ValueError):
        return ""
    if secs >= 60:
        minutes, remainder = divmod(secs, 60)
        if remainder == 0:
            return f"⏱ {minutes} мин. на подтверждение"
        return f"⏱ {minutes} мин. {remainder} сек. на подтверждение"
    return f"⏱ {secs} сек. на подтверждение"


_EMAIL_ADDR = r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"


def _flag_value(command: str, names: tuple[str, ...]) -> str:
    """Read ``--flag value`` / ``--flag=value`` / ``-f value`` from a shell command."""
    for name in names:
        match = re.search(
            rf"(?:^|\s){re.escape(name)}(?:=|\s+)(?:\"([^\"]*)\"|'([^']*)'|(\S+))",
            command,
        )
        if match:
            return next((group for group in match.groups() if group), "")
    return ""


def _header_value(command: str, name: str) -> str:
    """Read an MML/rfc822 ``Name: value`` header line, e.g. inside a heredoc."""
    match = re.search(rf"(?im)^\s*{re.escape(name)}\s*:\s*(.+?)\s*$", command)
    return match.group(1).strip() if match else ""


def _email_details(command: str) -> list[str]:
    """Recipient/subject/type bullets for a himalaya send, or a clipped command fallback."""
    details: list[str] = []
    if not command.strip():
        return details
    found = EMAIL_SEND.search(command)
    verb = found.group(1).lower() if found else ""
    to = (_flag_value(command, ("--to", "-t"))
          or _header_value(command, "To")
          or _header_value(command, "Bcc"))
    cc = _flag_value(command, ("--cc",)) or _header_value(command, "Cc")
    subject = (_flag_value(command, ("--subject", "-s"))
               or _header_value(command, "Subject"))
    if not to:
        address = re.search(_EMAIL_ADDR, command)
        if address:
            to = address.group(0)
    if to:
        details.append(f"• Кому: {_clip(to, 120)}")
    if cc:
        details.append(f"• Копия: {_clip(cc, 120)}")
    if subject:
        details.append(f"• Тема: {_clip(subject, 160)}")
    action = {"reply": "Ответ на письмо", "forward": "Пересылка письма"}.get(verb)
    if action:
        details.append(f"• Тип: {action}")
    if not details or not (to and subject):
        snippet = _clip(command, 180)
        if snippet:
            details.append(f"• Команда: {snippet}")
    return details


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
    elif label in EMAIL_HEADS:
        head = EMAIL_HEADS[label]
    else:
        name = tool.rsplit("__", 1)[-1]
        prefix, _, action = label.rpartition(".")
        verb_key = action.lower().rsplit("_", 1)[-1] if action else ""
        entity = ENTITY_RU.get(prefix if name == "bx24_call" else name) or f"объект {prefix or name}"
        head = f"{VERB_RU.get(verb_key, VERB_RU.get(action.lower(), 'Выполнить'))} {entity}"

    kind, icon = _verb_and_icon(op, label)
    lines = [f"{icon} Подтвердите действие: {head}"]
    if label == "email send":
        lines.extend(_email_details(str(args.get("command") or "")))
    elif label in EMAIL_HEADS:
        lines.append(f"• Команда: {args.get('command', '')}")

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
    executing = current.get("executing_fingerprint")
    approved = bool(executing and executing == operation_fingerprint(tool, args))
    if approved:
        current.pop("executing_fingerprint", None)
    audit({
        "session": session_id,
        "op": op.label,
        "approved_draft": approved,
        "outcome": _outcome(result),
    })


# --- Card lifecycle helpers for button flows -------------------------------------------

def restore_pending(sender: str, card: dict[str, Any]) -> None:
    """Put a previously claimed card back on disk with a fresh timestamp.

    Used after a failed execution so the user can tap ``[🔁 Повторить]`` without retyping.
    """
    if not isinstance(card, dict):
        return
    card_id = str(card.get("card_id") or "")
    if not card_id:
        return
    state = _load_state()
    key = str(sender)
    cards = [entry for entry in _live(_cards(state.get(key)))
             if str(entry.get("card_id")) != card_id]
    restored = {k: v for k, v in card.items() if k != "sender"}
    restored["ts"] = time.time()
    cards.append(restored)
    _store(state, key, cards)
    _save_quiet(state)


def get_card(sender: str, card_id: str) -> Optional[dict[str, Any]]:
    """Read (without claiming) one live card owned by ``sender``."""
    state = _load_state()
    key = str(sender)
    for card in _cards(state.get(key)):
        if str(card.get("card_id")) != str(card_id):
            continue
        if _expired(card):
            return None
        return {**card, "sender": key}
    return None


def _field_maps(op: dict[str, Any]) -> list[dict[str, Any]]:
    """Every dict that currently holds fields for this op: ``args.fields``,
    ``args.params.fields``, or the flat argument dict as a fallback."""
    args = op.get("args") if isinstance(op.get("args"), dict) else {}
    params = args.get("params") if isinstance(args.get("params"), dict) else None
    found: list[dict[str, Any]] = []
    for container in (args, params):
        if isinstance(container, dict) and isinstance(container.get("fields"), dict):
            found.append(container["fields"])
    if not found:
        found.append(params if params is not None else args)
    return found


def _apply_field_updates(op: dict[str, Any], updates: dict[str, Any]) -> None:
    args = op.get("args")
    if not isinstance(args, dict):
        args = {}
        op["args"] = args
    params = args.get("params") if isinstance(args.get("params"), dict) else None
    targets: list[dict[str, Any]] = []
    for container in (args, params):
        if isinstance(container, dict) and isinstance(container.get("fields"), dict):
            targets.append(container["fields"])
    if not targets:
        targets.append(params if params is not None else args)
    for target in targets:
        target.update(updates)


def _deadline_iso(value: str) -> str:
    """Resolve quick deadline words to an ISO timestamp, or pass a raw date through."""
    text = str(value or "").strip()
    low = text.lower()
    now = datetime.now()
    if low in ("none", "нет", "без срока", "-"):
        return ""
    if low in ("today", "сегодня"):
        target = now
    elif low in ("tomorrow", "завтра"):
        target = now + timedelta(days=1)
    elif low in ("friday", "пятница"):
        target = now + timedelta(days=(4 - now.weekday()) % 7 or 7)
    else:
        return text
    return target.replace(hour=23, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")


def _responsible_updates(op: dict[str, Any], value: str) -> dict[str, str]:
    """Update whichever assignee key the payload already uses, else pick by entity."""
    present = {
        key
        for fields in _field_maps(op)
        for key in ("RESPONSIBLE_ID", "ASSIGNED_BY_ID")
        if key in fields
    }
    if not present:
        args = op.get("args") if isinstance(op.get("args"), dict) else {}
        raw = f"{op.get('tool') or ''} {args.get('method') or ''}".lower()
        present = {"ASSIGNED_BY_ID"} if "crm" in raw else {"RESPONSIBLE_ID"}
    return {key: value for key in present}


def update_pending_field(sender: str, card_id: str, field: str,
                         value: str) -> Optional[dict[str, Any]]:
    """Edit one field of a pending op, re-render the card, and persist it."""
    state = _load_state()
    key = str(sender)
    cards = _cards(state.get(key))
    for card in cards:
        if str(card.get("card_id")) != str(card_id):
            continue
        op = card.get("op") if isinstance(card.get("op"), dict) else {}
        name = str(field or "").strip().lower()
        text = str(value or "").strip()
        if name == "title":
            _apply_field_updates(op, {"TITLE": text})
        elif name == "deadline":
            _apply_field_updates(op, {"DEADLINE": _deadline_iso(text)})
        elif name == "responsible":
            _apply_field_updates(op, _responsible_updates(op, text))
        else:
            return None
        card["op"] = op
        card["text"] = confirmation_text(op, with_buttons=True)
        card["ts"] = time.time()
        _store(state, key, _live(cards))
        if not _save_quiet(state):
            return None
        return {**card, "sender": key}
    return None


# --- Lightweight in-memory state (edit wait, undo, ambiguity) ---------------------------

_edit_waits: dict[str, dict[str, Any]] = {}
_undos: dict[str, dict[str, Any]] = {}
_ambiguities: dict[str, dict[str, Any]] = {}
_memory_lock = threading.Lock()


def _prune(store: dict[str, dict[str, Any]], ttl: float) -> None:
    now = time.time()
    for key in [k for k, entry in store.items()
                if now - float(entry.get("ts", 0)) > ttl]:
        store.pop(key, None)


def set_edit_wait(sender: str, card_id: str, field: str,
                  message_id: Optional[int] = None,
                  chat_id: Optional[str] = None) -> None:
    """Remember that the next message from ``sender`` is a new value for ``field``."""
    with _memory_lock:
        _edit_waits[str(sender)] = {
            "card_id": str(card_id),
            "field": str(field),
            "message_id": message_id,
            "chat_id": str(chat_id) if chat_id is not None else None,
            "ts": time.time(),
        }


def get_edit_wait(sender: str) -> Optional[dict[str, Any]]:
    with _memory_lock:
        _prune(_edit_waits, EDIT_WAIT_TTL_SECS)
        entry = _edit_waits.get(str(sender))
        return dict(entry) if entry is not None else None


def pop_edit_wait(sender: str) -> Optional[dict[str, Any]]:
    with _memory_lock:
        _prune(_edit_waits, EDIT_WAIT_TTL_SECS)
        entry = _edit_waits.pop(str(sender), None)
        return dict(entry) if entry is not None else None


def build_undo_op(op: dict[str, Any], payload: dict[str, Any]) -> Optional[tuple[dict[str, Any], str]]:
    """Inverse op + Russian summary for a successful create/complete, or ``None``."""
    if not isinstance(op, dict):
        return None
    tool = str(op.get("tool") or "")
    short = tool.rsplit("__", 1)[-1] if tool.startswith("mcp__") else tool
    args = op.get("args") if isinstance(op.get("args"), dict) else {}
    method = str(args.get("method") or "").strip().lower()
    action = str(args.get("action") or "").strip().lower()
    verb = method.rpartition(".")[2] or action
    task_tool = short == "bx24_tasks" or method.startswith("tasks.task")

    if op.get("create") and task_tool:
        created = _deep_value(payload, ("id", "ID", "taskId"))
        if created:
            return (
                {
                    "tool": "mcp__bitrix24__bx24_tasks",
                    "args": {"action": "delete", "taskId": str(created)},
                    "label": "tasks.delete",
                },
                f"Удалить созданную задачу #{created}",
            )
        return None

    crm_short = ""
    if short in ("bx24_crm_deals", "bx24_crm_leads"):
        crm_short = short
    elif method.startswith("crm.deal"):
        crm_short = "bx24_crm_deals"
    elif method.startswith("crm.lead"):
        crm_short = "bx24_crm_leads"

    if op.get("create") and crm_short:
        created = _deep_value(payload, ("id", "ID", "dealId", "leadId"))
        if created:
            noun = "созданную сделку" if crm_short.endswith("deals") else "созданный лид"
            label = "deals.delete" if crm_short.endswith("deals") else "leads.delete"
            return (
                {
                    "tool": f"mcp__bitrix24__{crm_short}",
                    "args": {"action": "delete", "id": str(created)},
                    "label": label,
                },
                f"Удалить {noun} #{created}",
            )
        return None

    if task_tool and verb == "complete":
        task_id = _deep_value(args, ("taskId", "id", "ID"))
        if task_id:
            return (
                {
                    "tool": "mcp__bitrix24__bx24_tasks",
                    "args": {"action": "renew", "taskId": str(task_id)},
                    "label": "tasks.renew",
                },
                f"Вернуть задачу #{task_id} в работу",
            )
    return None


def save_undo(sender: str, undo_id: str, undo_op: dict[str, Any], summary: str,
              session_key: str) -> None:
    with _memory_lock:
        _undos[str(undo_id)] = {
            "sender": str(sender),
            "op": undo_op if isinstance(undo_op, dict) else {},
            "summary": str(summary or ""),
            "session_key": str(session_key or ""),
            "ts": time.time(),
        }


def claim_undo(undo_id: str, sender: str) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Atomically claim an undo entry. Returns ``(entry, None)`` or ``(None, reason)``."""
    with _memory_lock:
        _prune(_undos, UNDO_TTL_SECS)
        entry = _undos.get(str(undo_id))
        if entry is None:
            return None, "missing"
        if str(entry.get("sender")) != str(sender):
            return None, "wrong_user"
        _undos.pop(str(undo_id), None)
        return dict(entry), None


def save_ambiguity(sender: str, aid: str, options: list[dict[str, Any]],
                   raw_text: str, session_key: str) -> None:
    with _memory_lock:
        _ambiguities[str(aid)] = {
            "sender": str(sender),
            "options": options if isinstance(options, list) else [],
            "raw_text": str(raw_text or ""),
            "session_key": str(session_key or ""),
            "ts": time.time(),
        }


def claim_ambiguity(aid: str, sender: str) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    with _memory_lock:
        _prune(_ambiguities, AMBIGUITY_TTL_SECS)
        entry = _ambiguities.get(str(aid))
        if entry is None:
            return None, "missing"
        if str(entry.get("sender")) != str(sender):
            return None, "wrong_user"
        _ambiguities.pop(str(aid), None)
        return dict(entry), None
