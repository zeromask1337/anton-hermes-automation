"""Zero-LLM Bitrix24 reads: the catalog tools Jev picks and the duplicate check.

Jev names a tool from catalog.py; code makes that exact call and formats the answer.
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Optional

from . import catalog

logger = logging.getLogger(__name__)

TOOL = "mcp__bitrix24__bx24_call"
LIMIT = 50  # one Bitrix page
CHAR_BUDGET = 3500  # stay under Telegram's 4096-character message limit
STATUS = {
    "1": "новая", "2": "ждёт выполнения", "3": "выполняется", "4": "ждёт контроля",
    "5": "завершена", "6": "отложена",
}
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="jev-direct")


def _dispatch(args: dict[str, Any], tool: str = TOOL) -> Optional[dict[str, Any]]:
    context = contextvars.copy_context()
    try:
        from tools.registry import registry

        raw = _pool.submit(context.run, registry.dispatch, tool, args).result(timeout=30)
    except Exception:
        logger.warning("jev-router: direct dispatch failed", exc_info=True)
        return None
    try:
        payload = raw if isinstance(raw, dict) else json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("jev-router: direct dispatch returned non-JSON: %.200s", raw)
        return None
    if not isinstance(payload, dict) or payload.get("error"):
        logger.warning("jev-router: direct dispatch error: %.300s", payload)
        return None
    return payload


def _deadline(value: Any) -> str:
    try:
        return "до " + datetime.fromisoformat(str(value)).strftime("%d.%m.%Y")
    except ValueError:
        return "без срока"


def _find_tasks(node: Any, depth: int = 0) -> Optional[dict[str, Any]]:
    if depth > 5:
        return None
    if isinstance(node, str):
        try:
            return _find_tasks(json.loads(node), depth + 1)
        except ValueError:
            return None
    if isinstance(node, dict):
        if isinstance(node.get("tasks"), list):
            return node
        children = node.values()
    elif isinstance(node, list):
        children = node
    else:
        return None
    for child in children:
        found = _find_tasks(child, depth + 1)
        if found is not None:
            return found
    return None


STOP_WORDS = {
    "создай", "создать", "создайте", "задачу", "задача", "задачи", "поставь", "поставить",
    "сделай", "нужно", "надо", "письму", "письмо", "письма", "почте", "чате", "создать",
    "пожалуйста", "новую", "новая", "который", "которая", "конвейера", "битрикс", "битриксе",
}


def title_stems(message: str) -> list[str]:
    stems: list[str] = []
    for word in re.findall(r"[0-9a-zа-яё][0-9a-zа-яё-]{4,}", message.lower()):
        if word in STOP_WORDS:
            continue
        stem = word[: min(6, max(5, len(word) - 2))]
        if stem not in stems:
            stems.append(stem)
    return stems[:3]


def duplicate_check(message: str) -> Optional[tuple[list[str], list[dict[str, Any]]]]:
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
            found.setdefault(str(task.get("id")), {
                "id": task.get("id"), "title": task.get("title"), "status": task.get("status"),
            })
    return stems, list(found.values())


def task_list_reply() -> Optional[str]:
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
        logger.warning("jev-router: direct task list has no tasks; keys=%s", list(payload)[:8])
        return None
    tasks = result["tasks"]

    total = result.get("total") if isinstance(result.get("total"), int) else len(tasks)
    body: list[str] = []
    used = 0
    for task in tasks[:LIMIT]:
        responsible = (task.get("responsible") or {}).get("name") or "без ответственного"
        status = STATUS.get(str(task.get("status")), "статус " + str(task.get("status")))
        line = (f"#{task.get('id')} {task.get('title')} — {responsible} — "
                f"{_deadline(task.get('deadline'))} — {status}")
        if body and used + len(line) > CHAR_BUDGET:
            break
        body.append(line)
        used += len(line)
    head = (f"Задачи в Битрикс24 (показаны {len(body)} из {total}):" if total > len(body)
            else f"Задачи в Битрикс24 ({len(body)}):")
    return "\n".join([head] + body)


def _find_key(node: Any, key: str, depth: int = 0) -> Optional[dict[str, Any]]:
    """First dict in the tool result that has `key`; tool results nest JSON as strings."""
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
    if value is None or isinstance(value, (dict, list)):
        return ""
    text = " ".join(str(value).split())
    if re.fullmatch(r"-?\d+\.\d+", text):  # 10000.00000000 -> 10000
        text = f"{float(text):.2f}".rstrip("0").rstrip(".")
    return text


def _rows_reply(read: catalog.Read, payload: dict[str, Any]) -> Optional[str]:
    result = _find_key(payload, "rows")
    if result is None or not isinstance(result.get("rows"), list):
        logger.warning("jev-router: %s returned no rows; keys=%s", read.key, list(payload)[:8])
        return None
    rows = result["rows"]
    total = result.get("total")
    if not rows:
        if isinstance(total, int) and total > 0:
            return f"{read.title}: записей {total}, но сервер не отдал список."
        return f"{read.title}: данных нет."
    lines: list[str] = []
    used = 0
    for row in rows[:LIMIT]:
        if not isinstance(row, dict):
            continue
        parts = [f"#{row['ID']}"] if row.get("ID") else []
        parts += [cell for cell in (_cell(row, name) for name in read.fields) if cell]
        line = "• " + " — ".join(parts)
        if lines and used + len(line) > CHAR_BUDGET:
            break
        lines.append(line)
        used += len(line)
    head = (f"{read.title} (показаны {len(lines)} из {total}):" if isinstance(total, int) and total > len(lines)
            else f"{read.title} ({len(lines)}):")
    return "\n".join([head] + lines)


def _summary_reply(read: catalog.Read, payload: dict[str, Any]) -> Optional[str]:
    result = _find_key(payload, "totalDeals")
    if result is None:
        logger.warning("jev-router: %s returned no totals; keys=%s", read.key, list(payload)[:8])
        return None
    labels = (("totalLeads", "Лиды"), ("totalDeals", "Сделки"),
              ("totalContacts", "Контакты"), ("totalCompanies", "Компании"))
    return "\n".join([f"{read.title}:"] + [f"• {label}: {result.get(key, 0)}" for key, label in labels])


def extract_ids(message: str) -> list[str]:
    """Record numbers in the message: explicit «#42»/«№42» first, then any bare number."""
    marked = re.findall(r"[#№]\s*(\d{1,9})", message)
    bare = re.findall(r"(?<![\d.])(\d{1,9})(?![\d.])", message)
    found: list[str] = []
    for token in marked + bare:
        if token not in found:
            found.append(token)
    return found[:3]


def _find_record(node: Any, wanted: str, depth: int = 0) -> Optional[dict[str, Any]]:
    """The record dict for `wanted`; tool results nest JSON as strings and wrap records in lists."""
    if depth > 6:
        return None
    if isinstance(node, str):
        try:
            return _find_record(json.loads(node), wanted, depth + 1)
        except ValueError:
            return None
    if isinstance(node, dict):
        if str(node.get("ID") or node.get("id") or "") == wanted:
            return node
        children: Any = list(node.values())
    elif isinstance(node, list):
        children = node
    else:
        return None
    for child in children:
        found = _find_record(child, wanted, depth + 1)
        if found is not None:
            return found
    return None


def _detail_reply(read: catalog.Read, record_id: str) -> Optional[str]:
    tool, action, param = read.detail  # type: ignore[misc]
    payload = _dispatch({"action": action, param: record_id}, tool)
    if payload is None:
        return None
    record = _find_record(payload, str(record_id))
    if record is None:
        logger.info("jev-router: %s has no record %s", read.key, record_id)
        return None
    lines = [f"{read.title} #{record_id}:"]
    for key, value in record.items():
        if len(lines) >= 14:
            break
        if value in (None, "", [], {}) or isinstance(value, (dict, list)):
            continue
        lines.append(f"• {key}: {_cell(record, key)}")
    return "\n".join(lines) if len(lines) > 1 else None


def tool_reply(key: str, record_id: Optional[str] = None) -> Optional[str]:
    """Run the catalog tool Jev picked and format it. None means: let the main model handle it."""
    read = catalog.BY_KEY.get(key)
    if read is None:
        return None
    if record_id and read.detail:
        detail = _detail_reply(read, str(record_id))
        if detail:
            return detail
    if read.render == "tasks":
        return task_list_reply()
    payload = _dispatch(read.args, read.tool)
    if payload is None:
        return None
    if read.render == "summary":
        return _summary_reply(read, payload)
    return _rows_reply(read, payload)
