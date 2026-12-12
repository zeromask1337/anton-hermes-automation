"""Pair zero-LLM replies and button confirmations in the session transcript.

When ``post_gateway_admission`` returns ``{"action": "handled", ...}`` the gateway skips
``admit_message``, so neither the user message nor the assistant reply is written by core.
Both rows are appended here to keep strict role alternation in ``SessionDB``.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

HERMES_HOME = Path(os.environ.get("HERMES_HOME", "/opt/data"))


def session_id_for(session_key: str) -> Optional[str]:
    if not session_key:
        return None
    try:
        data = json.loads((HERMES_HOME / "sessions" / "sessions.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    entry = data.get(session_key) if isinstance(data, dict) else None
    session_id = entry.get("session_id") if isinstance(entry, dict) else None
    return session_id if isinstance(session_id, str) and session_id else None


def recent_messages(session_key: str, limit: int = 6) -> list[str]:
    """The last ``limit`` user/assistant transcript messages, oldest first.

    Tool-result rows, zero-width-only rows, and anything untagged are skipped so Jev's
    ``recent_messages`` state stays conversational. Fail-open: a missing session, DB
    error, or odd row shape yields ``[]`` (routing then uses the message alone).
    """
    session_id = session_id_for(session_key)
    if not session_id or limit <= 0:
        return []
    try:
        from hermes_state import SessionDB

        db = SessionDB()
        try:
            rows = db.get_messages(session_id, limit=max(int(limit) * 3, 12), latest=True)
        finally:
            db.close()
    except Exception:
        logger.warning("jev-router: recent transcript read failed", exc_info=True)
        return []
    if not isinstance(rows, list):
        return []
    picked: list[str] = []
    for row in rows:
        if not isinstance(row, dict) or row.get("role") not in ("user", "assistant"):
            continue
        content = row.get("content")
        if not isinstance(content, str):
            continue
        text = content.strip().strip("\u200b\u200c\u200d\ufeff")
        if not text or text.startswith("<untrusted_tool_result"):
            continue
        picked.append(text)
    return picked[-limit:]


def record_turn(session_key: str, user_text: str, assistant_reply: str) -> bool:
    """Record a full (user, assistant) turn for a message handled before ``admit_message``."""
    session_id = session_id_for(session_key)
    if not session_id:
        logger.warning("jev-router: no session for key %s; turn not in transcript", session_key)
        return False
    try:
        from hermes_state import SessionDB

        db = SessionDB()
        try:
            if user_text and user_text.strip():
                db.append_message(session_id, role="user", content=user_text.strip())
            db.append_message(session_id, role="assistant", content=assistant_reply, finish_reason="stop")
        finally:
            db.close()
    except Exception:
        logger.warning("jev-router: transcript write failed", exc_info=True)
        return False
    return True
