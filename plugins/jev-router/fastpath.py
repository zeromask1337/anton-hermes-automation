"""Zero-LLM execution: six fast reads, duplicate checks, digests, and confirmed writes."""

from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

TOOL = "mcp__bitrix24__bx24_call"
ACCOUNT = "gmail"
LIMIT = 50  # one full Bitrix page
CHAR_BUDGET = 3500  # stay under Telegram's 4096-character limit
MAIL_LIMIT = 10
HERMES_HOME = Path(os.environ.get("HERMES_HOME", "/opt/data"))
MEETINGS_DIR = Path(os.environ.get("MEETINGS_DIR", "/opt/meetings"))

STATUS = {
    "1": "новая", "2": "ждёт выполнения", "3": "выполняется", "4": "ждёт контроля",
    "5": "завершена", "6": "отложена",
}

STOPWORDS = {
    "найди", "покажи", "поищи", "скажи", "дай", "расскажи", "подскажи", "пожалуйста",
    "создай", "создать", "поставь", "поставить", "сделай", "сделать", "добавь",
    "письма", "письмо", "письмах", "письме", "письму", "сообщения", "сообщение", "сообщениях",
    "телеграм", "телеграме", "телеграма", "почте", "почта", "почту", "почты",
    "встречах", "встречи", "встреча", "битриксе", "битрикс", "битрикса",
    "задача", "задачи", "задач", "задачу", "дайджест", "сводку", "сводка", "отчет", "отчёт",
    "открытые", "открытых", "новые", "новых", "последние", "последних",
    "все", "всех", "весь", "меня", "мне", "нам", "надо", "нужно", "нужны", "нужен",
    "нужна", "есть", "было", "были", "это", "этот", "эта", "эти", "для", "как",
    "что", "кто", "где", "когда", "чем", "про", "при", "над", "под", "без",
    "или", "если", "чтобы", "тоже", "также", "очень", "самый", "ещё", "еще",
    "они", "она", "оно", "его", "её", "их", "мы", "вы", "ты", "я", "в", "во",
    "на", "по", "за", "из", "от", "до", "со", "с", "и", "а", "о", "об", "у",
    "к", "ко", "не", "ни", "же", "ли", "бы", "который", "которые", "этого", "этой",
}

TITLE_STOPWORDS = {
    "создай", "создать", "создайте", "задачу", "задача", "задачи", "поставь", "поставить",
    "сделай", "нужно", "надо", "письму", "письмо", "письма", "почте", "чате",
    "пожалуйста", "новую", "новая", "который", "которая", "конвейера", "битрикс", "битриксе",
}

_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="jev-fastpath")


def _dispatch(args: dict[str, Any], tool: Optional[str] = TOOL) -> Optional[dict[str, Any]]:
    context = contextvars.copy_context()
    try:
        from tools.registry import registry

        raw = _pool.submit(context.run, registry.dispatch, tool or TOOL, args).result(timeout=30)
    except Exception:
        logger.warning("jev-router: fastpath dispatch failed", exc_info=True)
        return None
    try:
        payload = raw if isinstance(raw, dict) else json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("jev-router: fastpath dispatch returned non-JSON: %.200s", raw)
        return None
    if not isinstance(payload, dict) or payload.get("error"):
        logger.warning("jev-router: fastpath dispatch error: %.300s", payload)
        return None
    return payload


def execute_confirmed(op: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Run a confirmed write, injecting ``confirm=True`` for Bitrix24 tools."""
    tool = str(op.get("tool") or TOOL)
    raw_args = op.get("args")
    args = dict(raw_args) if isinstance(raw_args, dict) else {}
    if tool.startswith("mcp__bitrix24__"):
        args["confirm"] = True
    return _dispatch(args, tool)


def _find_tasks(node: Any, depth: int = 0, parent_total: Optional[int] = None) -> Optional[dict[str, Any]]:
    if depth > 6:
        return None
    if isinstance(node, str):
        try:
            return _find_tasks(json.loads(node), depth + 1, parent_total)
        except ValueError:
            return None
    if isinstance(node, dict):
        own_total = node.get("total") if isinstance(node.get("total"), int) else parent_total
        if isinstance(node.get("tasks"), list):
            if own_total is not None and not isinstance(node.get("total"), int):
                return {**node, "total": own_total}
            return node
        if isinstance(node.get("rows"), list) and any(
            isinstance(row, dict) and ("responsible" in row or "deadline" in row)
            for row in node["rows"][:3]
        ):
            return {"tasks": node["rows"], "total": own_total}
        children: Any = node.values()
    elif isinstance(node, list):
        own_total = parent_total
        children = node
    else:
        return None
    for child in children:
        found = _find_tasks(child, depth + 1, own_total)
        if found is not None:
            return found
    return None


def _find_key(node: Any, key: str, depth: int = 0) -> Optional[dict[str, Any]]:
    if depth > 6:
        return None
    if isinstance(node, str):
        try:
            return _find_key(json.loads(node), key, depth + 1)
        except ValueError:
            return None
    if isinstance(node, dict):
        if key in node:
            return node
        children: Any = node.values()
    elif isinstance(node, list):
        children = node
    else:
        return None
    for child in children:
        found = _find_key(child, key, depth + 1)
        if found is not None:
            return found
    return None


def _cell(row: dict[str, Any], name: str) -> str:
    value = row.get(name)
    if value is None and name.lower() in row:
        value = row.get(name.lower())
    if value is None or isinstance(value, (dict, list)):
        return ""
    text = " ".join(str(value).split())
    if re.fullmatch(r"-?\d+\.\d+", text):
        text = f"{float(text):.2f}".rstrip("0").rstrip(".")
    return text


def _rows(payload: dict[str, Any]) -> tuple[Optional[list[dict[str, Any]]], Optional[int]]:
    node = _find_key(payload, "rows")
    if node is not None and isinstance(node.get("rows"), list):
        total = node.get("total") if isinstance(node.get("total"), int) else None
        return [row for row in node["rows"] if isinstance(row, dict)], total
    if isinstance(payload.get("rows"), list):
        total = payload.get("total") if isinstance(payload.get("total"), int) else None
        return [row for row in payload["rows"] if isinstance(row, dict)], total
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)], None
    return None, None


def _rows_reply(payload: dict[str, Any], title: str, fields: tuple[str, ...]) -> Optional[str]:
    rows, total = _rows(payload)
    if rows is None:
        logger.warning("jev-router: %s returned no rows; keys=%s", title, list(payload)[:8])
        return None
    if not rows:
        if isinstance(total, int) and total > 0:
            return f"{title}: записей {total}, но сервер не отдал список."
        return f"{title}: данных нет."
    lines: list[str] = []
    used = 0
    for row in rows[:LIMIT]:
        rid = row.get("ID") or row.get("id")
        parts = [f"#{rid}"] if rid else []
        for name in fields:
            if name.upper() == "ID" and rid:
                continue
            cell = _cell(row, name)
            if cell:
                parts.append(cell)
        line = "• " + " — ".join(parts)
        if lines and used + len(line) > CHAR_BUDGET:
            break
        lines.append(line)
        used += len(line)
    head = (f"{title} (показаны {len(lines)} из {total}):" if isinstance(total, int) and total > len(lines)
            else f"{title} ({len(lines)}):")
    return "\n".join([head] + lines)


def _deadline(value: Any) -> str:
    if not value:
        return "без срока"
    try:
        return "до " + datetime.fromisoformat(str(value)).strftime("%d.%m.%Y")
    except ValueError:
        return "без срока"


def _tasks_reply() -> Optional[str]:
    payload = _dispatch({
        "method": "tasks.task.list",
        "params": {
            "select": ["ID", "TITLE", "DEADLINE", "STATUS", "RESPONSIBLE_ID"],
            "order": {"ID": "DESC"},
            "start": 0,
        },
    })
    if not payload:
        return None
    result = _find_tasks(payload)
    if result is None:
        logger.warning("jev-router: task list has no tasks; keys=%s", list(payload)[:8])
        return None
    tasks = result["tasks"]
    if not tasks:
        return "Задачи в Битрикс24: данных нет."

    total = result.get("total") if isinstance(result.get("total"), int) else len(tasks)
    body: list[str] = []
    used = 0
    for task in tasks[:LIMIT]:
        tid = task.get("id") or task.get("ID")
        title = task.get("title") or task.get("TITLE")
        deadline = task.get("deadline") or task.get("DEADLINE")
        raw_status = str(task.get("status") or task.get("STATUS") or "")
        responsible = (task.get("responsible") or {}).get("name") or "без ответственного"
        status = STATUS.get(raw_status, "статус " + raw_status)
        line = f"#{tid} {title} — {responsible} — {_deadline(deadline)} — {status}"
        if body and used + len(line) > CHAR_BUDGET:
            break
        body.append(line)
        used += len(line)
    head = (f"Задачи в Битрикс24 (показаны {len(body)} из {total}):" if total > len(body)
            else f"Задачи в Битрикс24 ({len(body)}):")
    return "\n".join([head] + body)


def _employees_reply() -> Optional[str]:
    payload = _dispatch({"action": "employee_list"}, "mcp__bitrix24__bx24_hr")
    if payload is None:
        return None
    return _rows_reply(payload, "Сотрудники Битрикс24", ("LAST_NAME", "NAME", "EMAIL", "WORK_POSITION"))


def _departments_reply() -> Optional[str]:
    payload = _dispatch({"action": "list"}, "mcp__bitrix24__bx24_departments")
    if payload is None:
        return None
    return _rows_reply(payload, "Отделы Битрикс24", ("NAME",))


def _deals_reply() -> Optional[str]:
    payload = _dispatch({"action": "list"}, "mcp__bitrix24__bx24_crm_deals")
    if payload is None:
        return None
    return _rows_reply(payload, "Сделки в Битрикс24", ("TITLE", "STAGE_ID", "OPPORTUNITY", "CURRENCY_ID"))


def _crm_summary_reply() -> Optional[str]:
    payload = _dispatch({}, "mcp__bitrix24__bx24_crm_summary")
    if payload is None:
        return None
    result = _find_key(payload, "totalDeals")
    if result is None:
        logger.warning("jev-router: CRM summary returned no totals; keys=%s", list(payload)[:8])
        return None
    labels = (("totalLeads", "Лиды"), ("totalDeals", "Сделки"),
              ("totalContacts", "Контакты"), ("totalCompanies", "Компании"))
    return "\n".join(["Сводка CRM Битрикс24:"] + [f"• {label}: {result.get(key, 0)}" for key, label in labels])


def mail_words(text: str, limit: int = 6) -> list[str]:
    picked: list[str] = []
    for token in re.findall(r"[a-zа-яё0-9-]+", text.lower()):
        clean = token.rstrip("-")
        if len(clean) < 4 or clean in STOPWORDS or clean in picked:
            continue
        picked.append(clean)
        if len(picked) >= limit:
            break
    return picked


def _himalaya(argv: list[str], timeout: int = 45) -> Optional[list[dict[str, Any]]]:
    env = {**os.environ, "HOME": str(HERMES_HOME)}
    command = ["himalaya", "--json", "--account", ACCOUNT, *argv]
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError):
        logger.warning("jev-router: himalaya failed to run", exc_info=True)
        return None
    if proc.returncode not in (0, 3):
        logger.warning("jev-router: himalaya exit %s: %.300s", proc.returncode, proc.stderr)
        return None
    try:
        return json.loads(proc.stdout).get("envelopes", [])
    except (ValueError, AttributeError):
        return None


def _mail_lines(items: list[dict[str, Any]], limit: int = MAIL_LIMIT) -> list[str]:
    lines = []
    for envelope in items[:limit]:
        sender = ((envelope.get("from") or [{}])[0] or {}).get("name") or ""
        if not sender:
            sender = ((envelope.get("from") or [{}])[0] or {}).get("email") or "?"
        date = str(envelope.get("date") or "")[:16].replace("T", " ")
        eid = envelope.get("id") or ""
        prefix = f"#{eid} · " if eid else ""
        lines.append(f"• {prefix}{date} · {sender} · {envelope.get('subject') or '(без темы)'}")
    return lines


def _mail_reply(message: str) -> Optional[str]:
    words = mail_words(message)
    if not words:
        return None
    items = _himalaya([
        "envelope", "search", " or ".join(words), "--page-size", str(MAIL_LIMIT),
    ])
    if items is None:
        return None
    if not items:
        return "Письма Gmail: ничего не найдено."
    return f"Письма Gmail ({len(items)}):\n" + "\n".join(_mail_lines(items))


def _mail_recent(limit: int = 8) -> Optional[list[dict[str, Any]]]:
    return _himalaya(["envelope", "list", "--page-size", str(limit)], timeout=30)


def run_fast_read(key: str, message: str) -> Optional[str]:
    """Run one of the six direct reads. ``None`` means: let DeepSeek handle it."""
    if key == "bitrix_tasks":
        return _tasks_reply()
    if key == "bitrix_employees":
        return _employees_reply()
    if key == "bitrix_departments":
        return _departments_reply()
    if key == "bitrix_deals":
        return _deals_reply()
    if key == "bitrix_crm_summary":
        return _crm_summary_reply()
    if key == "mail_search":
        return _mail_reply(message)
    return None


def title_stems(message: str) -> list[str]:
    stems: list[str] = []
    for word in re.findall(r"[0-9a-zа-яё][0-9a-zа-яё-]{4,}", message.lower()):
        if word in TITLE_STOPWORDS:
            continue
        stem = word[: min(6, max(5, len(word) - 2))]
        if stem not in stems:
            stems.append(stem)
    return stems[:3]


def duplicate_check(message: str) -> Optional[tuple[list[str], list[dict[str, Any]]]]:
    """Search existing tasks by title stems before a create. ``None`` means the search failed."""
    stems = title_stems(message)
    if not stems:
        return stems, []
    found: dict[str, dict[str, Any]] = {}
    for stem in stems:
        payload = _dispatch({
            "method": "tasks.task.list",
            "params": {
                "filter": {"%TITLE": stem},
                "select": ["ID", "TITLE", "STATUS", "RESPONSIBLE_ID"],
                "order": {"ID": "DESC"},
                "start": 0,
            },
        })
        result = _find_tasks(payload) if payload else None
        if result is None:
            return None
        for task in result["tasks"][:20]:
            tid = task.get("id") or task.get("ID")
            title = task.get("title") or task.get("TITLE")
            status = task.get("status") or task.get("STATUS")
            found.setdefault(str(tid), {"id": tid, "title": title, "status": status})
    return stems, list(found.values())


def digest_context() -> str:
    """Pre-gather tasks, CRM, recent Gmail, meetings, and the Telegram notice for digests."""
    parts: list[str] = ["Pre-fetched digest data (use this directly; do not re-fetch unless needed):"]
    tasks = run_fast_read("bitrix_tasks", "")
    if tasks:
        parts.append("\n[Bitrix24 Tasks]\n" + "\n".join(tasks.splitlines()[:15]))
    crm = run_fast_read("bitrix_crm_summary", "")
    if crm:
        parts.append("\n[Bitrix24 CRM]\n" + crm)
    mails = _mail_recent(8)
    if mails:
        parts.append("\n[Gmail Recent Envelopes]\n" + "\n".join(_mail_lines(mails, limit=8)))
    elif mails is not None:
        parts.append("\n[Gmail Recent Envelopes]\nПисем нет.")
    if MEETINGS_DIR.is_dir():
        files = [
            path.name for path in sorted(MEETINGS_DIR.rglob("*"))
            if path.is_file() and path.suffix.lower() in {".txt", ".md"}
        ]
        parts.append("\n[Meetings]\n" + (", ".join(files[:10]) if files else "Расшифровок встреч нет."))
    parts.append("\n[Telegram Archive]\nАрхив Telegram-чатов не подключён.")
    return "\n".join(parts)
