"""Zero-LLM execution: six fast reads, duplicate checks, digests, and confirmed writes."""

from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

TOOL = "mcp__bitrix24__bx24_call"
ACCOUNT = "gmail"
LIMIT = 50  # one full Bitrix page
CHAR_BUDGET = 3500  # stay under Telegram's 4096-character limit
MAIL_LIMIT = 10
HERMES_HOME = Path(os.environ.get("HERMES_HOME", "/opt/data"))
MEETINGS_DIR = Path(os.environ.get("MEETINGS_DIR", "/opt/meetings"))
DIGEST_SOURCE_TIMEOUT_SECS = 12.0  # a slow source never stalls the whole digest
DIGEST_CACHE_TTL_SECS = 45.0  # back-to-back digest requests reuse fetched sources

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

_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="jev-fastpath")
# Tool dispatch lives on its own pool so digest sources (which call _dispatch) never
# occupy every fastpath worker while waiting on their own nested call.
_tool_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="jev-tools")
_digest_cache: dict[str, tuple[float, Optional[str]]] = {}
_digest_cache_lock = threading.Lock()


def _dispatch(args: dict[str, Any], tool: Optional[str] = TOOL) -> Optional[dict[str, Any]]:
    context = contextvars.copy_context()
    try:
        from tools.registry import registry

        raw = _tool_pool.submit(context.run, registry.dispatch, tool or TOOL, args).result(timeout=30)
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
    if tool == "terminal":
        payload = _dispatch(args, "terminal")
        if payload is None:
            return None
        exit_code = payload.get("exit_code")
        if exit_code != 0:
            logger.warning(
                "jev-router: confirmed terminal command failed (exit_code=%s): %.300s",
                exit_code,
                payload.get("output") or payload.get("stdout") or payload.get("stderr") or payload,
            )
            return None
        return payload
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


def _mail_recent(limit: int = 8, timeout: int = 30) -> Optional[list[dict[str, Any]]]:
    return _himalaya(["envelope", "list", "--page-size", str(limit)], timeout=timeout)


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


def _digest_tasks() -> Optional[str]:
    tasks = run_fast_read("bitrix_tasks", "")
    if not tasks:
        return None
    return "\n[Bitrix24 Tasks]\n" + "\n".join(tasks.splitlines()[:15])


def _digest_crm() -> Optional[str]:
    crm = run_fast_read("bitrix_crm_summary", "")
    return "\n[Bitrix24 CRM]\n" + crm if crm else None


def _digest_mail() -> Optional[str]:
    mails = _mail_recent(8, timeout=int(DIGEST_SOURCE_TIMEOUT_SECS))
    if mails is None:
        return None
    body = "\n".join(_mail_lines(mails, limit=8)) if mails else "Писем нет."
    return "\n[Gmail Recent Envelopes]\n" + body


def _digest_meetings() -> Optional[str]:
    if not MEETINGS_DIR.is_dir():
        return None
    files = [
        path.name for path in sorted(MEETINGS_DIR.rglob("*"))
        if path.is_file() and path.suffix.lower() in {".txt", ".md"}
    ]
    return "\n[Meetings]\n" + (", ".join(files[:10]) if files else "Расшифровок встреч нет.")


DIGEST_SOURCES: dict[str, Callable[[], Optional[str]]] = {
    "tasks": _digest_tasks,
    "crm": _digest_crm,
    "mail": _digest_mail,
    "meetings": _digest_meetings,
}


def _digest_cached(key: str, fetch: Callable[[], Optional[str]]) -> Optional[str]:
    """One source, served from the 45-second cache or fetched now."""
    now = time.monotonic()
    with _digest_cache_lock:
        hit = _digest_cache.get(key)
    if hit is not None and now - hit[0] < DIGEST_CACHE_TTL_SECS:
        return hit[1]
    try:
        value = fetch()
    except Exception:
        logger.warning("jev-router: digest source %s failed", key, exc_info=True)
        return None
    with _digest_cache_lock:
        _digest_cache[key] = (time.monotonic(), value)
    return value


def digest_context(include_tasks: bool = True, include_crm: bool = True,
                   include_mail: bool = True, include_meetings: bool = True) -> str:
    """Pre-gather the requested sources concurrently for a digest.

    With no flags (``digest_context()``) every source is used, keeping the old behavior.
    An all-``False`` call means the user named no source, so all sources are used too.
    """
    if not (include_tasks or include_crm or include_mail or include_meetings):
        include_tasks = include_crm = include_mail = include_meetings = True
    requested = [
        key for key, wanted in (
            ("tasks", include_tasks),
            ("crm", include_crm),
            ("mail", include_mail),
            ("meetings", include_meetings),
        ) if wanted
    ]

    parts: list[str] = ["Pre-fetched digest data (use this directly; do not re-fetch unless needed):"]
    futures = {key: _pool.submit(_digest_cached, key, DIGEST_SOURCES[key]) for key in requested}
    _, pending = wait(futures.values(), timeout=DIGEST_SOURCE_TIMEOUT_SECS)
    for key in requested:
        future = futures[key]
        if future in pending:
            logger.warning("jev-router: digest source %s timed out after %.1fs",
                           key, DIGEST_SOURCE_TIMEOUT_SECS)
            continue
        try:
            section = future.result()
        except Exception:
            logger.warning("jev-router: digest source %s failed", key, exc_info=True)
            continue
        if section:
            parts.append(section)
    parts.append("\n[Telegram Archive]\nАрхив Telegram-чатов не подключён.")
    return "\n".join(parts)


# --- Read-only preview lookups for the confirmation card ---------------------------------

PREVIEW_ID_KEYS = ("taskId", "task_id", "entityId", "elementId", "id", "ID")
RESPONSIBLE_KEYS = ("RESPONSIBLE_ID", "responsibleId", "ASSIGNED_BY_ID", "assignedById")

CRM_TOOL_BY_PLURAL = {
    "deals": "bx24_crm_deals", "leads": "bx24_crm_leads", "contacts": "bx24_crm_contacts",
    "companies": "bx24_crm_companies", "invoices": "bx24_crm_invoices", "quotes": "bx24_crm_quotes",
}
CRM_KIND_BY_PLURAL = {
    "deals": "deal", "leads": "lead", "contacts": "contact", "companies": "company",
    "invoices": "invoice", "quotes": "quote",
}
CRM_PLURAL_BY_KIND = {kind: plural for plural, kind in CRM_KIND_BY_PLURAL.items()}


def _flat(value: Any) -> str:
    if value is None or isinstance(value, (dict, list)):
        return ""
    return " ".join(str(value).split())


def _snippet(value: Any, limit: int) -> str:
    text = " ".join(re.sub(r"<[^>]+>", " ", str(value or "")).split())
    if len(text) <= limit:
        return text
    return text[:limit].rstrip(" ,;:—-") + "…"


def _deep_value(node: Any, keys: tuple[str, ...], depth: int = 0) -> str:
    """First non-empty scalar for ``keys`` anywhere in the payload."""
    if depth > 6:
        return ""
    if isinstance(node, str):
        try:
            return _deep_value(json.loads(node), keys, depth + 1)
        except ValueError:
            return ""
    if isinstance(node, dict):
        for key in keys:
            value = node.get(key)
            if value not in (None, "") and not isinstance(value, (dict, list)):
                return _flat(value)
        for value in node.values():
            found = _deep_value(value, keys, depth + 1)
            if found:
                return found
        return ""
    if isinstance(node, list):
        for value in node[:20]:
            found = _deep_value(value, keys, depth + 1)
            if found:
                return found
    return ""


def _nodes(node: Any, depth: int = 0) -> list[dict[str, Any]]:
    """Every dict in the payload, flattened and JSON strings decoded."""
    if depth > 8:
        return []
    if isinstance(node, str):
        try:
            node = json.loads(node)
        except ValueError:
            return []
    if isinstance(node, dict):
        found = [node]
        for value in node.values():
            found.extend(_nodes(value, depth + 1))
        return found
    if isinstance(node, list):
        found = []
        for value in node[:20]:
            found.extend(_nodes(value, depth + 1))
        return found
    return []


def _record(payload: dict[str, Any], title_keys: tuple[str, ...], rid: str) -> Optional[dict[str, Any]]:
    """The dict matching ``rid`` that also carries one of ``title_keys``."""
    for node in _nodes(payload):
        node_id = _flat(node.get("id")) or _flat(node.get("ID"))
        if node_id != str(rid):
            continue
        if any(_flat(node.get(key)) for key in title_keys):
            return node
    return None


def _person(node: dict[str, Any]) -> str:
    return " ".join(part for part in (_flat(node.get("NAME")), _flat(node.get("LAST_NAME"))) if part)


def _nested_name(node: dict[str, Any], key: str) -> str:
    value = node.get(key)
    if isinstance(value, dict):
        return _flat(value.get("name")) or _flat(value.get("NAME"))
    return ""


def _when(value: Any) -> str:
    text = _flat(value)
    if not text:
        return ""
    try:
        return datetime.fromisoformat(text).strftime("%d.%m.%Y %H:%M")
    except ValueError:
        return text


def _money(opportunity: Any, currency: Any) -> str:
    value = _flat(opportunity)
    if not value:
        return ""
    try:
        value = f"{float(value):.2f}".rstrip("0").rstrip(".")
    except ValueError:
        pass
    return " ".join(part for part in (value, _flat(currency)) if part)


def _employee_name(uid: str) -> str:
    if not uid:
        return ""
    payload = _dispatch({"action": "employee_get", "id": str(uid)}, "mcp__bitrix24__bx24_hr")
    if not payload:
        return ""
    node = _record(payload, ("NAME", "LAST_NAME"), uid)
    return _person(node) if node else ""


def _preview_task(payload: dict[str, Any], rid: str) -> dict[str, str]:
    node = _record(payload, ("title", "TITLE"), rid)
    if node is None:
        return {}
    status = _flat(node.get("status") or node.get("STATUS"))
    raw_deadline = node.get("deadline") or node.get("DEADLINE")
    responsible = _nested_name(node, "responsible")
    if not responsible:
        responsible = _employee_name(
            _flat(node.get("responsibleId")) or _flat(node.get("RESPONSIBLE_ID"))
        )
    return {key: value for key, value in {
        "kind": "task",
        "id": _flat(node.get("id") or node.get("ID")) or rid,
        "title": _snippet(node.get("title") or node.get("TITLE"), 120),
        "responsible": responsible,
        "deadline": _deadline(raw_deadline) if raw_deadline else "",
        "status": STATUS.get(status, status),
        "description": _snippet(node.get("description") or node.get("DESCRIPTION"), 160),
    }.items() if value}


def _preview_crm(payload: dict[str, Any], rid: str, kind: str) -> dict[str, str]:
    node = _record(payload, ("TITLE", "title", "NAME"), rid)
    if node is None:
        return {}
    title = _flat(node.get("TITLE") or node.get("title")) or _person(node) or _flat(node.get("NAME"))
    stage = _flat(node.get("STAGE_ID") or node.get("stageId")
                  or node.get("STATUS_ID") or node.get("statusId"))
    return {key: value for key, value in {
        "kind": kind,
        "id": _flat(node.get("ID") or node.get("id")) or rid,
        "title": _snippet(title, 120),
        "status": _snippet(stage, 60),
        "amount": _money(node.get("OPPORTUNITY"), node.get("CURRENCY_ID")),
        "responsible": _employee_name(
            _flat(node.get("ASSIGNED_BY_ID")) or _flat(node.get("assignedById"))
        ),
    }.items() if value}


def _preview_project(payload: dict[str, Any], rid: str) -> dict[str, str]:
    node = _record(payload, ("NAME",), rid)
    if node is None:
        return {}
    return {key: value for key, value in {
        "kind": "project",
        "id": _flat(node.get("ID") or node.get("id")) or rid,
        "title": _snippet(node.get("NAME") or node.get("name"), 120),
        "description": _snippet(node.get("DESCRIPTION") or node.get("description"), 160),
    }.items() if value}


def _preview_employee(payload: dict[str, Any], rid: str) -> dict[str, str]:
    node = _record(payload, ("NAME", "LAST_NAME"), rid)
    if node is None:
        return {}
    return {key: value for key, value in {
        "kind": "employee",
        "id": _flat(node.get("ID") or node.get("id")) or rid,
        "title": _snippet(_person(node), 120),
        "email": _flat(node.get("EMAIL")),
        "position": _flat(node.get("WORK_POSITION")),
    }.items() if value}


def _preview_calendar(payload: dict[str, Any], rid: str) -> dict[str, str]:
    node = _record(payload, ("NAME", "name"), rid)
    if node is None:
        return {}
    start = _when(node.get("DATE_FROM") or node.get("dateFrom"))
    end = _when(node.get("DATE_TO") or node.get("dateTo"))
    return {key: value for key, value in {
        "kind": "calendar",
        "id": _flat(node.get("ID") or node.get("id")) or rid,
        "title": _snippet(node.get("NAME") or node.get("name"), 120),
        "when": f"{start} — {end}" if start and end else (start or end),
    }.items() if value}


def _preview_target(tool: Any, args: dict[str, Any]) -> tuple[str, str, str]:
    """``(kind, tool, lookup action)`` for a Bitrix write, or empty strings."""
    name = str(tool or "").rsplit("__", 1)[-1]
    key = str(args.get("method") or "").strip() or name
    if key.startswith("tasks.task") or key in ("bx24_tasks", "task.item"):
        return "task", "mcp__bitrix24__bx24_tasks", "get"
    if key.startswith("crm."):
        kind = CRM_KIND_BY_PLURAL.get(key.split(".")[1] + "s", "")
        if kind:
            plural = CRM_PLURAL_BY_KIND[kind] + "s"
            return kind, f"mcp__bitrix24__bx24_crm_{plural}", "get"
        return "", "", ""
    if key.startswith("bx24_crm_"):
        kind = CRM_KIND_BY_PLURAL.get(key[len("bx24_crm_"):], "")
        if kind:
            return kind, f"mcp__bitrix24__{key}", "get"
        return "", "", ""
    if key in ("bx24_projects", "sonet_group"):
        return "project", "mcp__bitrix24__bx24_projects", "get"
    if key in ("bx24_hr", "bx24_users", "user") or key.startswith("user."):
        return "employee", "mcp__bitrix24__bx24_hr", "employee_get"
    if key == "bx24_calendar" or key.startswith("calendar."):
        return "calendar", "mcp__bitrix24__bx24_calendar", "event_getbyid"
    return "", "", ""


def fetch_preview(op: dict[str, Any]) -> dict[str, str]:
    """Best-effort, read-only record preview for the confirmation card.

    Only runs when the pending write targets an existing ID. Any failure returns ``{}``
    so the card still renders from the raw arguments.
    """
    if not isinstance(op, dict):
        return {}
    try:
        args = op.get("args") if isinstance(op.get("args"), dict) else {}
        kind, tool, action = _preview_target(op.get("tool"), args)
        preview: dict[str, str] = {}
        rid = _deep_value(args, PREVIEW_ID_KEYS)
        if kind and tool and rid:
            if kind == "task":
                call_args: dict[str, Any] = {"action": action, "taskId": str(rid)}
            else:
                call_args = {"action": action, "id": str(rid)}
            payload = _dispatch(call_args, tool)
            if payload:
                if kind == "task":
                    preview = _preview_task(payload, str(rid))
                elif kind in CRM_PLURAL_BY_KIND:
                    preview = _preview_crm(payload, str(rid), kind)
                elif kind == "project":
                    preview = _preview_project(payload, str(rid))
                elif kind == "employee":
                    preview = _preview_employee(payload, str(rid))
                elif kind == "calendar":
                    preview = _preview_calendar(payload, str(rid))
        if kind != "employee":
            # On a create/update the assignee in the arguments is the new value, so it wins.
            assigned = _deep_value(args, RESPONSIBLE_KEYS)
            if assigned:
                name = _employee_name(assigned)
                if name:
                    preview["responsible"] = name
        return preview
    except Exception:
        logger.warning("jev-router: preview lookup failed", exc_info=True)
        return {}
