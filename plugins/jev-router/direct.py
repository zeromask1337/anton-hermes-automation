"""Zero-LLM Bitrix24 read for plain task lists: Jev says read, code answers.

Only the unfiltered "show tasks" shape is handled here. Anything personal, dated, project-scoped
or about other entities returns None and goes to the agent as before.
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Optional

logger = logging.getLogger(__name__)

TOOL = "mcp__bitrix24__bx24_call"
LIMIT = 10
TASK_WORD = re.compile(r"задач|task", re.IGNORECASE)
EXCLUDED = re.compile(
    r"\bмо[иеёюя]\b|\bмне\b|у меня|\bmy\b|\bmine\b|\bfor me\b|просроч|overdue|"
    r"проект|project|групп|group|сделк|deal|лид|lead|контакт|contact|компан|company|"
    r"сотрудн|employee|сегодня|завтра|недел|месяц|дедлайн|deadline|\bза\b|\bпо\b|"
    r"созда|добав|поставь|удали|измени|обнови|\bcreate\b|\bdelete\b|\bupdate\b|\badd\b|\bassign\b",
    re.IGNORECASE,
)
STATUS = {
    "1": "новая", "2": "ждёт выполнения", "3": "выполняется", "4": "ждёт контроля",
    "5": "завершена", "6": "отложена",
}
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="jev-direct")


def is_task_list(message: str) -> bool:
    text = message.strip()
    return len(text) <= 160 and bool(TASK_WORD.search(text)) and not EXCLUDED.search(text)


def _dispatch(args: dict[str, Any]) -> Optional[dict[str, Any]]:
    from tools.registry import registry

    context = contextvars.copy_context()
    try:
        raw = _pool.submit(context.run, registry.dispatch, TOOL, args).result(timeout=30)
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
    lines = [f"Задачи в Битрикс24 (показаны {min(LIMIT, len(tasks))} из {total}):"]
    for task in tasks[:LIMIT]:
        responsible = (task.get("responsible") or {}).get("name") or "без ответственного"
        status = STATUS.get(str(task.get("status")), "статус " + str(task.get("status")))
        lines.append(
            f"#{task.get('id')} {task.get('title')} — {responsible} — "
            f"{_deadline(task.get('deadline'))} — {status}"
        )
    return "\n".join(lines)
