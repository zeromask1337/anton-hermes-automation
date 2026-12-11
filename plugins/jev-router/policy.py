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


def pending_draft(sender: str) -> Optional[str]:
    entry = _load_state().get(sender)
    if not isinstance(entry, dict) or time.time() - float(entry.get("ts", 0)) > DRAFT_TTL_SECS:
        return None
    text = entry.get("text")
    return text if isinstance(text, str) and text.strip() else None


def set_pending_draft(sender: str, text: Optional[str]) -> None:
    state = _load_state()
    if text and text.strip():
        state[sender] = {"text": text[:6000], "ts": time.time()}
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
    }
    _turns[session_id] = turn
    return turn


def end_turn(session_id: str) -> Optional[dict[str, Any]]:
    return _turns.pop(session_id, None)


def turn(session_id: str) -> dict[str, Any]:
    return _turns.setdefault(session_id, {
        "sender": "default", "route": "llm_chat", "injected": False,
        "approved": False, "reads": set(), "writes": 0,
    })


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
    return {
        "action": "approve",
        "message": f"Approve {op.label}? {_summary(args)}",
        "rule_key": f"jev-router:{op.label}",
    }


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
