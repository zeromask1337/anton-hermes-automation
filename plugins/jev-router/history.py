"""Keep zero-LLM replies and button confirmations properly paired in the session transcript.

When `post_gateway_admission` returns `{"action": "handled", "reply": ...}`, the gateway skips
`admit_message`, so NEITHER the user message nor the assistant reply is written by core. We must
append both `(user, assistant)` to keep strict role alternation in `SessionDB`.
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


def record_turn(session_key: str, user_text: str, assistant_reply: str) -> bool:
    """Record a full (user, assistant) turn for a message handled before `admit_message`."""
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


def record_reply(session_key: str, reply: str, user_text: str = "") -> bool:
    """Back-compat wrapper around `record_turn`."""
    return record_turn(session_key, user_text, reply)
