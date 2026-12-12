"""Disk-backed user presentation preferences + in-memory refinement and dedupe caches.

Prefs live in ``$HERMES_HOME/jev/prefs.json`` (atomic write via tempfile + os.replace,
the same pattern as ``gate.py``). The refinement spec and the short reply cache are
process-local and time-boxed; every read fails open so routing never blocks on disk.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

PREFS_DIR = Path(os.environ.get("HERMES_HOME", "/opt/data")) / "jev"
PREFS_FILE = PREFS_DIR / "prefs.json"

QUERY_TTL_SECS = 600
DEDUPE_TTL_SECS = 120

_lock = threading.Lock()
_queries: dict[str, tuple[float, dict[str, Any]]] = {}
_dedupe: dict[str, tuple[float, str, str]] = {}

_VERBOSITY = {"terse", "normal", "detailed"}
_FORMAT = {"table", "bullets"}
_LANGUAGE = {"ru", "en"}

_CONFIRMATIONS = {
    "terse": "✅ Запомнил: буду отвечать кратко.",
    "normal": "✅ Запомнил: буду отвечать в обычном объёме.",
    "detailed": "✅ Запомнил: буду отвечать подробно.",
    "table": "✅ Запомнил: буду оформлять ответы таблицей.",
    "bullets": "✅ Запомнил: буду оформлять ответы списком.",
    "ru": "✅ Запомнил: буду отвечать по-русски.",
    "en": "✅ Запомнил: буду отвечать по-английски.",
}

_DIRECTIVES = {
    "terse": "Отвечай максимально кратко, без воды.",
    "normal": "",
    "detailed": "Отвечай подробно, с пояснениями.",
    "table": "Оформляй ответ таблицей.",
    "bullets": "Оформляй ответ маркированным списком.",
    "ru": "Отвечай по-русски.",
    "en": "Отвечай по-английски.",
}

_SHAPES = {
    "short": "Ответ коротко, 1–3 предложения.",
    "bullets": "Ответ маркированным списком.",
    "steps": "Ответ нумерованными шагами.",
    "table": "Ответ в виде таблицы.",
    "file": "Приложи результат файлом.",
    "details": "Ответ подробно, с деталями.",
}


def _load() -> dict[str, Any]:
    try:
        data = json.loads(PREFS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(data: dict[str, Any]) -> None:
    PREFS_DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=PREFS_DIR, prefix="prefs-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)
        os.replace(tmp, PREFS_FILE)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def get_prefs(sender: str) -> dict[str, str]:
    """One sender's persistent prefs (empty dict when unset or the file is unreadable)."""
    entry = _load().get(sender)
    if not isinstance(entry, dict):
        return {}
    return {str(k): str(v) for k, v in entry.items() if isinstance(v, str)}


def set_pref(sender: str, change: str) -> str:
    """Apply one of ``terse|normal|detailed|table|bullets|ru|en`` and persist it."""
    key = (change or "").strip().lower()
    if key not in _CONFIRMATIONS:
        return "Не понял настройку. Доступно: кратко, подробно, таблица, список, русский, английский."

    if key in _VERBOSITY:
        field, value = "verbosity", key
    elif key in _FORMAT:
        field, value = "format", key
    else:
        field, value = "language", key

    with _lock:
        data = _load()
        entry = data.get(sender)
        prefs = dict(entry) if isinstance(entry, dict) else {}
        prefs[field] = value
        data[sender] = prefs
        try:
            _save(data)
        except OSError:
            logger.warning("jev-router: prefs write failed", exc_info=True)
            return "⚠️ Не смог сохранить настройку, попробуйте ещё раз."
    return _CONFIRMATIONS[key]


def directive(sender: str, shape: str = "") -> str:
    """Combine persistent prefs with this turn's ``shape`` into a 1–2 line directive.

    Returns an empty string when nothing special applies, so callers can inject it
    unconditionally into ``pre_llm_call``.
    """
    prefs = get_prefs(sender)
    lines: list[str] = []
    candidates = [
        _DIRECTIVES.get(prefs.get("language", ""), ""),
        _SHAPES.get((shape or "").strip().lower(), ""),
        _DIRECTIVES.get(prefs.get("verbosity", ""), ""),
        _DIRECTIVES.get(prefs.get("format", ""), ""),
    ]
    for text in candidates:
        if text and text not in lines:
            lines.append(text)
    return "\n".join(lines[:2])


def save_query(sender: str, spec: dict[str, Any]) -> None:
    """Remember the last query spec so a follow-up can be treated as a refinement."""
    if not sender or not isinstance(spec, dict):
        return
    with _lock:
        _queries[sender] = (time.time(), dict(spec))


def get_query(sender: str) -> Optional[dict[str, Any]]:
    """The remembered query spec within ``QUERY_TTL_SECS``, else ``None``."""
    with _lock:
        entry = _queries.get(sender)
        if not entry:
            return None
        ts, spec = entry
        if time.time() - ts > QUERY_TTL_SECS:
            _queries.pop(sender, None)
            return None
        return dict(spec)


def clear_query(sender: str) -> None:
    with _lock:
        _queries.pop(sender, None)


def _normalize(text: str) -> str:
    return " ".join((text or "").strip().lower().split())


def cache_reply(sender: str, text: str, reply: str) -> None:
    """Cache one reply per sender for a literal repeat within ``DEDUPE_TTL_SECS``."""
    normalized = _normalize(text)
    if not sender or not normalized or not reply:
        return
    with _lock:
        _dedupe[sender] = (time.time(), normalized, reply)


def get_cached_reply(sender: str, text: str) -> Optional[str]:
    """The cached reply when the same normalized text repeats inside the TTL."""
    normalized = _normalize(text)
    if not sender or not normalized:
        return None
    with _lock:
        entry = _dedupe.get(sender)
        if not entry:
            return None
        ts, cached_text, reply = entry
        if time.time() - ts > DEDUPE_TTL_SECS or cached_text != normalized:
            if time.time() - ts > DEDUPE_TTL_SECS:
                _dedupe.pop(sender, None)
            return None
        return reply
