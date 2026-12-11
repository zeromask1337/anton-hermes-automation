"""Write gate and draft state for jev-router.

Writes (Bitrix24 create/update/delete/complete, email send) need approval: either the user approved
the pending draft in chat (Jev draft_decision=approve), or Hermes' native approval prompt answers yes.
Creates also need a read of the same entity earlier in the turn (duplicate check). Prompt-injection
flagged turns get no writes at all.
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
DRAFT_TTL_SECS = 1800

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

_turns: dict[str, dict[str, Any]] = {}


@dataclass(frozen=True)
class Op:
    kind: str  # "read" | "write"
    label: str
    key: str  # dedup grain: reads and creates on the same key
    create: bool = False


def classify(tool: str, args: Any) -> Optional[Op]:
    args = args if isinstance(args, dict) else {}
    name = tool.rsplit("__", 1)[-1] if tool.startswith("mcp__") else tool
    if name == "terminal":
        command = str(args.get("command") or "")
        return Op("write", "email send", "email") if EMAIL_SEND.search(command) else None

    if name == "bx24_call":
        method = str(args.get("method") or "").strip()
        if not method:
            return Op("write", "bx24_call", "bx24_call")
        prefix, _, last = method.rpartition(".")
        kind = "read" if last.lower().startswith(READ_METHOD_PREFIXES) else "write"
        return Op(kind, method, f"bx24_call:{prefix}", create=last.lower().startswith("add"))

    if name.startswith("bx24_"):
        action = str(args.get("action") or "").strip().lower()
        if not action:
            kind = "read" if name in NO_ARG_READS else "write"
            return Op(kind, name, name)
        kind = "read" if action in READ_ACTIONS or READ_ACTION_RE.search(action) else "write"
        return Op(kind, f"{name[len('bx24_'):]}.{action}", name, create=action in CREATE_ACTIONS)

    return None


def _summary(args: Any) -> str:
    if not isinstance(args, dict):
        return ""
    trimmed = {k: v for k, v in args.items() if k != "confirm"}
    return json.dumps(trimmed, ensure_ascii=False, default=str)[:300]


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
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(state: dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=STATE_DIR, prefix="state-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(state, handle, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def pending_op(sender: str) -> Optional[dict[str, Any]]:
    """The tool call waiting for the user's yes/no, stored with the confirmation text."""
    entry = _load_state().get(sender)
    if not isinstance(entry, dict) or time.time() - float(entry.get("ts", 0)) > DRAFT_TTL_SECS:
        return None
    op = entry.get("op")
    return op if isinstance(op, dict) and op.get("tool") else None


def pending_draft(sender: str) -> Optional[str]:
    entry = _load_state().get(sender)
    if not isinstance(entry, dict) or time.time() - float(entry.get("ts", 0)) > DRAFT_TTL_SECS:
        return None
    text = entry.get("text")
    return text if isinstance(text, str) and text.strip() else None


def set_pending_draft(sender: str, text: Optional[str], op: Optional[dict[str, Any]] = None) -> None:
    state = _load_state()
    if text and text.strip():
        state[sender] = {"text": text[:6000], "ts": time.time(), "op": op}
    else:
        state.pop(sender, None)
    try:
        _save_state(state)
    except OSError:
        logger.warning("jev-router: draft state write failed", exc_info=True)


def start_turn(session_id: str, sender: str, route: str, injected: bool) -> dict[str, Any]:
    turn = {
        "sender": sender,
        "route": route,
        "injected": injected,
        "approved": False,
        "reads": set(),
        "writes": 0,
        "blocked": None,
    }
    _turns[session_id] = turn
    return turn


def end_turn(session_id: str) -> Optional[dict[str, Any]]:
    return _turns.pop(session_id, None)


def turn(session_id: str) -> dict[str, Any]:
    return _turns.setdefault(session_id, {
        "sender": "default", "route": "llm_chat", "injected": False,
        "approved": False, "reads": set(), "writes": 0, "blocked": None,
    })


def blocked_write(session_id: str) -> Optional[dict[str, Any]]:
    return _turns.get(session_id, {}).get("blocked")


def mark_approved(session_id: str, op: Optional[dict[str, Any]]) -> None:
    """An approved create has already passed the duplicate check when it was first drafted."""
    if not op:
        return
    classified = classify(str(op.get("tool") or ""), op.get("args"))
    if classified is not None and classified.create:
        turn(session_id)["reads"].add(classified.key)


def gate(tool: str, args: Any, session_id: str) -> Optional[dict[str, Any]]:
    op = classify(tool, args)
    if op is None or op.kind == "read":
        return None
    current = turn(session_id)
    if current["injected"]:
        audit({"session": session_id, "op": op.label, "outcome": "blocked", "reason": "injection"})
        return {"action": "block",
                "message": "Blocked: the latest message tried to instruct the assistant. No writes this turn."}
    if op.create and op.key not in current["reads"]:
        audit({"session": session_id, "op": op.label, "outcome": "blocked", "reason": "no_dedup_read"})
        return {"action": "block",
                "message": "Blocked: run a duplicate check first (read the same entity by title in this turn)."}
    if current["approved"]:
        return None
    # No Hermes approval prompt: the write is held, and the plugin asks the user in its own words.
    current["blocked"] = {
        "tool": tool,
        "args": args if isinstance(args, dict) else {},
        "label": op.label,
        "create": op.create,
    }
    audit({"session": session_id, "op": op.label, "outcome": "held", "reason": "needs_confirmation"})
    return {
        "action": "block",
        "message": (f"Not executed: {op.label} needs the user's confirmation. Do not call it again in this "
                    "turn and do not say it was done. The system asks the user itself."),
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
    for key in ("TITLE", "NAME", "SUBJECT", "title"):
        value = fields.get(key)
        if value:
            parts.append(f"«{value}»")
            break
    for key in ("RESPONSIBLE_ID", "DEADLINE", "ID", "id", "taskId", "CHAT_ID"):
        value = fields.get(key) if key in fields else payload.get(key)
        if value not in (None, ""):
            parts.append(f"{key}: {value}")
    return ", ".join(parts)


def confirmation_text(blocked: dict[str, Any]) -> str:
    """The question the user sees instead of the tool-call approval prompt."""
    tool = str(blocked.get("tool") or "")
    label = str(blocked.get("label") or "")
    if label == "email send":
        head = "Отправить письмо"
    else:
        name = tool.rsplit("__", 1)[-1]
        prefix, _, action = label.rpartition(".")
        entity = ENTITY_RU.get(prefix if name == "bx24_call" else name) or f"объект {prefix or name}"
        head = f"{VERB_RU.get(action.lower(), 'Выполнить')} {entity}"
    details = _details(blocked.get("args") or {})
    if details:
        head = f"{head} {details}"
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
