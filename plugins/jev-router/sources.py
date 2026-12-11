"""Direct source search (zero LLM): Jev picks the source, code searches it and formats the result.

Mirrors the legacy demo orchestrator: keyword query with stop words dropped and words truncated to a
stem, one search per source, one plain-text section per source. Telegram has no archive here, so it
says so instead of guessing.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Optional

from . import direct

logger = logging.getLogger(__name__)

HERMES_HOME = Path(os.environ.get("HERMES_HOME", "/opt/data"))
MEETINGS_DIR = Path(os.environ.get("MEETINGS_DIR", "/opt/meetings"))
ACCOUNT = "gmail"
LIMIT = 10
MAX_FILE_BYTES = 2_000_000

STOPWORDS = {
    "найди", "покажи", "поищи", "скажи", "дай", "расскажи", "подскажи", "пожалуйста",
    "письма", "письмо", "письмах", "письме", "сообщения", "сообщение", "сообщениях",
    "телеграм", "телеграме", "телеграма", "почте", "почта", "почту", "почты",
    "встречах", "встречи", "встреча", "битриксе", "битрикс", "битрикса",
    "задача", "задачи", "задач", "дайджест", "сводку", "сводка", "отчет", "отчёт",
    "открытые", "открытых", "новые", "новых", "последние", "последних",
    "все", "всех", "весь", "меня", "мне", "нам", "надо", "нужно", "нужны", "нужен",
    "нужна", "есть", "было", "были", "это", "этот", "эта", "эти", "для", "как",
    "что", "кто", "где", "когда", "чем", "про", "при", "над", "под", "без",
    "или", "если", "чтобы", "тоже", "также", "очень", "самый", "ещё", "еще",
    "они", "она", "оно", "его", "её", "их", "мы", "вы", "ты", "я", "в", "во",
    "на", "по", "за", "из", "от", "до", "со", "с", "и", "а", "о", "об", "у",
    "к", "ко", "не", "ни", "же", "ли", "бы", "который", "которые", "этого", "этой",
}


def build_words(text: str) -> list[str]:
    picked: list[str] = []
    for token in re.findall(r"[a-zа-яё0-9-]+", text.lower()):
        clean = token.rstrip("-")
        if len(clean) < 4 or clean in STOPWORDS or clean in picked:
            continue
        picked.append(clean)
        if len(picked) >= 6:
            break
    return picked


def build_stems(text: str) -> list[str]:
    return [word[:7] for word in build_words(text)]


def mail_search(stems: list[str]) -> Optional[list[dict[str, Any]]]:
    if not stems:
        return []
    env = {**os.environ, "HOME": str(HERMES_HOME)}
    command = [
        "himalaya", "--json", "--account", ACCOUNT, "envelope", "search",
        " or ".join(stems), "--page-size", str(LIMIT),
    ]
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=60, env=env)
    except (OSError, subprocess.SubprocessError):
        logger.warning("jev-router: himalaya search failed to run", exc_info=True)
        return None
    if proc.returncode not in (0, 3):
        logger.warning("jev-router: himalaya exit %s: %.300s", proc.returncode, proc.stderr)
        return None
    try:
        return json.loads(proc.stdout).get("envelopes", [])
    except (ValueError, AttributeError):
        return None


def meeting_search(stems: list[str]) -> Optional[list[dict[str, str]]]:
    if not stems:
        return []
    if not MEETINGS_DIR.is_dir():
        return None
    hits: list[dict[str, str]] = []
    for path in sorted(MEETINGS_DIR.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in {".txt", ".md"}:
            continue
        try:
            text = path.read_bytes()[:MAX_FILE_BYTES].decode("utf-8", errors="ignore")
        except OSError:
            continue
        lowered = text.lower()
        for stem in stems:
            at = lowered.find(stem)
            if at >= 0:
                snippet = " ".join(text[max(0, at - 80): at + 120].split())
                hits.append({"name": path.name, "snippet": snippet})
                break
        if len(hits) >= LIMIT:
            break
    return hits


def _mail_lines(items: list[dict[str, Any]]) -> list[str]:
    lines = []
    for env in items[:LIMIT]:
        sender = ((env.get("from") or [{}])[0] or {}).get("name") or ""
        if not sender:
            sender = ((env.get("from") or [{}])[0] or {}).get("email") or "?"
        date = str(env.get("date") or "")[:16].replace("T", " ")
        lines.append(f"• {date} · {sender} · {env.get('subject') or '(без темы)'}")
    return lines


def search_reply(message: str, target: str) -> Optional[str]:
    stems = build_stems(message)
    words = build_words(message)
    want = {"mail", "mp3", "telegram", "bitrix"} if target == "all" else {target}
    sections: list[str] = []

    if "mail" in want:
        items = mail_search(words)
        if items is None:
            sections.append("### Почта\nОшибка поиска в почте.")
        elif items:
            sections.append(f"### Почта ({len(items)})\n" + "\n".join(_mail_lines(items)))
        else:
            sections.append("### Почта\nВ почте не найдено. Данных нет.")

    if "mp3" in want:
        hits = meeting_search(stems)
        if hits is None:
            sections.append("### Встречи\nПапка с расшифровками не подключена.")
        elif hits:
            body = "\n".join(f"• {h['name']}: {h['snippet']}" for h in hits)
            sections.append(f"### Встречи ({len(hits)})\n{body}")
        else:
            sections.append("### Встречи\nВ расшифровках не найдено. Данных нет.")

    if "bitrix" in want:
        checked = direct.duplicate_check(message)
        if checked is None:
            sections.append("### Битрикс24\nБитрикс24 недоступен.")
        elif checked[1]:
            body = "\n".join(f"• #{t['id']} {t['title']} (статус {t['status']})" for t in checked[1][:LIMIT])
            sections.append(f"### Битрикс24 ({len(checked[1])})\n{body}")
        else:
            sections.append("### Битрикс24\nВ задачах не найдено. Данных нет.")

    if "telegram" in want:
        sections.append("### Telegram\nАрхив Telegram-чатов не подключён.")

    if not sections:
        return None
    return "\n\n".join(sections)
