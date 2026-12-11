"""Keep zero-LLM replies in the session transcript so the next agent turn sees them.

The gateway stores the user message at admission, but a post_gateway_admission reply is sent
without an agent turn, so no assistant row is written. Without it the transcript has two user
messages in a row and Hermes has to repair the alternation.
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
    try:
        data = json.loads((HERMES_HOME / "sessions" / "sessions.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    entry = data.get(session_key) if isinstance(data, dict) else None
    session_id = entry.get("session_id") if isinstance(entry, dict) else None
    return session_id if isinstance(session_id, str) and session_id else None


def record_reply(session_key: str, reply: str) -> bool:
    session_id = session_id_for(session_key)
    if not session_id:
        logger.warning("jev-router: no session for key %s; reply not in transcript", session_key)
        return False
    try:
        from hermes_state import SessionDB

        db = SessionDB()
        try:
            db.append_message(session_id, role="assistant", content=reply, finish_reason="stop")
        finally:
            db.close()
    except Exception:
        logger.warning("jev-router: transcript write failed", exc_info=True)
        return False
    return True
