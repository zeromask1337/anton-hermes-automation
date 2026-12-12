"""Parameterized zero-LLM reads: filters, person resolution, pagination, exports, mail ranking."""

from __future__ import annotations

import csv
import io
import logging
import re
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Optional

from . import fastpath

logger = logging.getLogger(__name__)

DEFAULT_PAGE_SIZE = 10
MAX_PAGE_SIZE = 20
DEFAULT_FETCH = 50
MAX_FETCH = 100
QUERY_TTL_SECS = 900.0  # cached query rows live 15 minutes
MAX_STORED_QUERIES = 100
ROSTER_TTL_SECS = 3600.0  # Bitrix employee roster refreshes once an hour
MAX_TEXT_CHARS = 3200  # stay well under Telegram's 4096-character limit

STATUS = fastpath.STATUS

SCOPE_LABELS = {
    "all": "",
    "mine": "мои",
    "overdue": "просроченные",
    "today": "на сегодня",
    "this_week": "на неделю",
    "open": "открытые",
    "completed": "завершённые",
}

ENTITY_META = {
    "tasks": ("📋", "Задачи", "Задача"),
    "deals": ("💼", "Сделки", "Сделка"),
    "leads": ("🎯", "Лиды", "Лид"),
    "calendar": ("📅", "Календарь", "Событие"),
    "employees": ("👥", "Сотрудники", "Сотрудник"),
    "departments": ("🏢", "Отделы", "Отдел"),
    "crm_summary": ("📊", "Сводка CRM", "Сводка CRM"),
    "mail": ("✉️", "Письма", "Письмо"),
}

ENTITY_ALIASES = {
    "task": "tasks", "deal": "deals", "lead": "leads",
    "event": "calendar", "events": "calendar", "meeting": "calendar", "meetings": "calendar",
    "employee": "employees", "department": "departments",
    "summary": "crm_summary", "crm": "crm_summary", "crm-summary": "crm_summary",
    "email": "mail", "emails": "mail", "message": "mail", "messages": "mail",
}

DEAL_STAGES = {
    "NEW": "Новая", "PREPARATION": "Подготовка", "PREPAYMENT_INVOICE": "Счёт",
    "EXECUTING": "В работе", "FINAL_INVOICE": "Финальный счёт",
    "WON": "Успешна", "LOSE": "Проиграна",
}

LEAD_STATUSES = {
    "NEW": "Новый", "IN_PROCESS": "В работе", "PROCESSED": "Обработан",
    "CONVERTED": "Конвертирован", "JUNK": "Мусор",
}

CURRENCY_SIGNS = {"RUB": "₽", "USD": "$", "EUR": "€", "KZT": "₸", "BYN": "Br", "UAH": "₴"}

# --- Regex extractors -------------------------------------------------------------------

_DATE_RE = re.compile(r"\b\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?\b")
_ID_STRIP_RE = re.compile(
    r"(?:[#№]\s*\d+"
    r"|\b(?:задач[аиуе]?|сделк[аиуе]?|сделку|лид[аыуе]?|запись|позици[яюи]|id)\s*(?:#|№)?\s*\d{1,9}\b)",
    re.IGNORECASE,
)
_COUNT_ENTITY_RE = re.compile(
    r"(\d{1,3})\s*(?:задач|сделк|лид|письм|сотрудник|отдел|запис|встреч|событ|контакт"
    r"|компан|элемент|позиц|строк|шт)",
    re.IGNORECASE,
)
_COUNT_TRIGGER_RE = re.compile(
    r"(?:последн\w*|перв\w*|топ|покажи|показывай|выведи|дай)\s+(?:мне\s+|из\s+)?(\d{1,3})",
    re.IGNORECASE,
)
_RECORD_ID_RES = (
    re.compile(r"[#№]\s*(\d{1,9})"),
    re.compile(
        r"\b(?:задач[аиуе]?|сделк[аиуе]?|сделку|лид[аыуе]?|запись|позици[яюи])\s*(?:#|№)?\s*(\d{1,9})\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:task|deal|lead|id)\s*(?:#|№)?\s*(\d{1,9})\b", re.IGNORECASE),
)


@dataclass
class QueryResult:
    text: str
    qid: str
    has_more: bool = False
    has_prev: bool = False
    entity: str = ""
    scope: str = "all"
    prev_scope: str = ""  # list the overdue toggle returns to, when ``scope`` is overdue
    total: int = 0
    rows_count: int = 0
    exportable: bool = False
    disambiguate_people: Optional[list[dict[str, str]]] = None


def extract_limit(text: str) -> Optional[int]:
    """An explicit row count («30 задач», «последние 15», «топ 5»), clamped to 1..100."""
    if not isinstance(text, str) or not text.strip():
        return None
    cleaned = _DATE_RE.sub(" ", text)
    cleaned = _ID_STRIP_RE.sub(" ", cleaned)
    for pattern in (_COUNT_ENTITY_RE, _COUNT_TRIGGER_RE):
        match = pattern.search(cleaned)
        if not match:
            continue
        try:
            value = int(match.group(1))
        except ValueError:
            continue
        return max(1, min(100, value))
    return None


def extract_record_id(text: str) -> Optional[str]:
    """An explicit record ID («#114», «№ 114», «задача 114», «сделка 42», «лид 7»)."""
    if not isinstance(text, str) or not text.strip():
        return None
    for pattern in _RECORD_ID_RES:
        match = pattern.search(text)
        if match:
            return match.group(1).lstrip("0") or "0"
    return None


# --- Cached Bitrix employee roster ------------------------------------------------------

_roster: Optional[list[dict[str, str]]] = None
_roster_ts = 0.0
_roster_lock = threading.Lock()
_roster_fetch_lock = threading.Lock()

_PERSON_STOPWORDS = set(fastpath.STOPWORDS) | {
    "январь", "января", "февраль", "февраля", "март", "марта", "апрель", "апреля",
    "май", "мая", "июнь", "июня", "июль", "июля", "август", "августа",
    "сентябрь", "сентября", "октябрь", "октября", "ноябрь", "ноября", "декабрь", "декабря",
    "понедельник", "вторник", "среда", "среду", "четверг", "пятница", "пятницу",
    "суббота", "субботу", "воскресенье", "сегодня", "завтра", "вчера",
    "неделя", "неделю", "неделе", "месяц", "месяца", "месяцев", "год", "года", "лет",
    "сделки", "сделок", "сделку", "лиды", "лидов", "сотрудники", "сотрудников",
    "отделы", "отделов", "письма", "писем", "календарь", "календаре",
    "встречи", "встреч", "события", "событий", "просроченные", "открытые",
    "завершённые", "завершенные", "последние", "последних", "покажи", "найди",
    "список", "сводка", "сводку", "задачам", "задачах",
}


def _employee_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    rows, _ = fastpath._rows(payload)
    if rows is None:
        for key in ("employees", "items", "list", "users"):
            node = fastpath._find_key(payload, key)
            if isinstance(node, dict) and isinstance(node.get(key), list):
                rows = [row for row in node[key] if isinstance(row, dict)]
                break
        if rows is None and isinstance(payload.get("result"), list):
            rows = [row for row in payload["result"] if isinstance(row, dict)]
    return rows or []


def _parse_employees(payload: dict[str, Any]) -> list[dict[str, str]]:
    employees: list[dict[str, str]] = []
    seen: set[str] = set()
    for row in _employee_rows(payload):
        rid = fastpath._cell(row, "ID") or fastpath._cell(row, "id")
        name = " ".join(
            part for part in (fastpath._cell(row, "LAST_NAME"), fastpath._cell(row, "NAME")) if part
        )
        if not name:
            name = fastpath._cell(row, "NAME") or fastpath._cell(row, "EMAIL")
        if rid and name and rid not in seen:
            seen.add(rid)
            employees.append({"id": rid, "name": name})
    return employees


def _roster_employees() -> list[dict[str, str]]:
    """The cached roster: one ``employee_list`` call per hour, thread-safe."""
    global _roster, _roster_ts
    now = time.monotonic()
    with _roster_lock:
        if _roster is not None and now - _roster_ts < ROSTER_TTL_SECS:
            return list(_roster)
    with _roster_fetch_lock:
        now = time.monotonic()
        with _roster_lock:
            if _roster is not None and now - _roster_ts < ROSTER_TTL_SECS:
                return list(_roster)
        payload = fastpath._dispatch({"action": "employee_list"}, "mcp__bitrix24__bx24_hr")
        if payload is None:
            with _roster_lock:
                return list(_roster or [])
        employees = _parse_employees(payload)
        with _roster_lock:
            _roster = employees
            _roster_ts = time.monotonic()
        return list(employees)


def _roster_map() -> dict[str, str]:
    """ID → name from the cached roster only; never triggers a fetch."""
    with _roster_lock:
        if _roster is not None and time.monotonic() - _roster_ts < ROSTER_TTL_SECS:
            return {employee["id"]: employee["name"] for employee in _roster}
    return {}


def _name_for(uid: Any) -> str:
    key = str(uid or "").strip()
    return _roster_map().get(key, "") if key else ""


def _person_words(text: str) -> list[str]:
    words: list[str] = []
    for token in re.findall(r"[a-zа-яё\-]+", (text or "").lower()):
        clean = token.strip("-")
        if len(clean) < 2 or clean in _PERSON_STOPWORDS or clean in words:
            continue
        words.append(clean)
    return words


def _token_matches(word: str, name_token: str) -> bool:
    if word == name_token:
        return True
    return len(word) >= 4 and name_token.startswith(word[:4])


def resolve_person(text: str) -> list[dict[str, str]]:
    """Match «Иванова»/«Иванову» against the cached roster via 4+ character prefix stems."""
    words = _person_words(text)
    if not words:
        return []
    employees = _roster_employees()
    if not employees:
        return []
    scored: list[tuple[int, dict[str, str]]] = []
    for employee in employees:
        tokens = [token for token in re.findall(r"[a-zа-яё\-]+", employee["name"].lower()) if token]
        hits = sum(1 for token in tokens if any(_token_matches(word, token) for word in words))
        if hits:
            scored.append((hits, employee))
    scored.sort(key=lambda pair: (-pair[0], pair[1]["name"].lower()))
    return [{"id": employee["id"], "name": employee["name"]} for _, employee in scored[:6]]


# --- Query store ------------------------------------------------------------------------

_queries: dict[str, dict[str, Any]] = {}
_queries_lock = threading.Lock()


def _new_qid() -> str:
    for _ in range(10):
        qid = uuid.uuid4().hex[:10]
        with _queries_lock:
            if qid not in _queries:
                return qid
    return uuid.uuid4().hex


def _store(qid: str, entry: dict[str, Any]) -> None:
    now = time.monotonic()
    with _queries_lock:
        for key in [key for key, value in _queries.items()
                    if now - float(value.get("ts") or 0) > QUERY_TTL_SECS]:
            _queries.pop(key, None)
        while len(_queries) >= MAX_STORED_QUERIES:
            oldest = min(_queries, key=lambda key: float(_queries[key].get("ts") or 0))
            _queries.pop(oldest, None)
        _queries[qid] = entry


def _get_query(qid: str) -> Optional[dict[str, Any]]:
    if not qid:
        return None
    now = time.monotonic()
    with _queries_lock:
        entry = _queries.get(str(qid))
        if entry is None:
            return None
        if now - float(entry.get("ts") or 0) > QUERY_TTL_SECS:
            _queries.pop(str(qid), None)
            return None
        entry["ts"] = now
        return entry


# --- Small formatting helpers -----------------------------------------------------------

def _fit(text: str) -> str:
    if len(text) <= MAX_TEXT_CHARS:
        return text
    lines: list[str] = []
    used = 0
    for line in text.splitlines():
        extra = len(line) + (1 if lines else 0)
        if used + extra > MAX_TEXT_CHARS:
            break
        lines.append(line)
        used += extra
    return "\n".join(lines) if lines else text[:MAX_TEXT_CHARS]


def _iso(value: datetime) -> str:
    return value.replace(microsecond=0).isoformat()


def _start_of_day(now: datetime) -> datetime:
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def _end_of_day(now: datetime) -> datetime:
    return now.replace(hour=23, minute=59, second=59, microsecond=0)


def _header(entity: str, scope: str, person_name: Optional[str] = None,
            person_id: Optional[str] = None, extra: Optional[str] = None) -> str:
    icon, label, _ = ENTITY_META.get(entity, ("•", "Данные", "Запись"))
    parts = [f"{icon} {label}"]
    scope_label = SCOPE_LABELS.get(scope)
    if scope_label:
        parts.append(scope_label)
    if person_name:
        parts.append(person_name)
    elif person_id:
        parts.append(f"сотрудник #{person_id}")
    if extra:
        parts.append(extra)
    return " · ".join(parts)


def _short_money(value: Any, currency: Any) -> str:
    text = fastpath._money(value, currency)
    if not text:
        return ""
    code = fastpath._flat(currency).upper()
    sign = CURRENCY_SIGNS.get(code)
    number, suffix = text, ""
    if code and text.endswith(" " + code):
        number = text[: -(len(code) + 1)].rstrip()
        suffix = " " + (sign or code)
    if re.fullmatch(r"-?\d+(?:\.\d+)?", number):
        try:
            number = f"{float(number):,.2f}".rstrip("0").rstrip(".").replace(",", " ")
        except ValueError:
            pass
    return number + suffix


def _stage_label(raw: str, table: dict[str, str]) -> str:
    return table.get(raw.upper(), raw) if raw else ""


def _attendee_count(row: dict[str, Any]) -> int:
    for key in ("ATTENDEES", "attendees", "ATTENDEE_LIST", "attendeeList"):
        value = row.get(key)
        if isinstance(value, list):
            return len(value)
    for key in ("ATTENDEE_COUNT", "attendeesCount", "attendeeCount"):
        value = row.get(key)
        if isinstance(value, int):
            return value
    return 0


def _mail_raw_row(envelope: dict[str, Any]) -> dict[str, str]:
    senders = envelope.get("from") or [{}]
    sender = (senders[0] or {}) if senders else {}
    return {
        "ID": str(envelope.get("id") or ""),
        "Дата": str(envelope.get("date") or "")[:16].replace("T", " "),
        "От": str(sender.get("name") or sender.get("email") or "?"),
        "Тема": str(envelope.get("subject") or "(без темы)"),
    }


# --- Result building / pagination -------------------------------------------------------

def _render_entry(entry: dict[str, Any], offset: int) -> tuple[str, int, bool, bool]:
    frozen = entry.get("text")
    if frozen is not None:
        return str(frozen), 0, False, False

    items = entry.get("items") or []
    available = len(items)
    prefix = str(entry.get("header_prefix") or "Данные")
    empty_text = str(entry.get("empty_text") or "данных нет.")
    total = int(entry.get("total") or 0)
    total = max(0, min(total, available)) if available else 0
    if total <= 0:
        return _fit(f"{prefix}: {empty_text}"), 0, False, False

    size = max(1, int(entry.get("page_size") or DEFAULT_PAGE_SIZE))
    start = max(0, min(offset, total - 1))
    end = min(start + size, total)
    lines = [str(item.get("line") or "") for item in items[start:end]]
    lines = [line for line in lines if line]
    if not lines:
        return _fit(f"{prefix}: {empty_text}"), 0, False, False
    header = f"{prefix} ({start + 1}–{end} из {total}):"
    return _fit(header + "\n" + "\n".join(lines)), len(lines), end < total, start > 0


def _result_from_entry(entry: dict[str, Any], offset: int,
                       disambiguate: Optional[list[dict[str, str]]] = None) -> QueryResult:
    text, rows_count, has_more, has_prev = _render_entry(entry, offset)
    return QueryResult(
        text=text,
        qid=str(entry.get("qid") or ""),
        has_more=has_more,
        has_prev=has_prev,
        entity=str(entry.get("entity") or ""),
        scope=str(entry.get("scope") or "all"),
        prev_scope=str(entry.get("prev_scope") or ""),
        total=int(entry.get("total") or 0),
        rows_count=rows_count,
        exportable=bool(entry.get("exportable")),
        disambiguate_people=disambiguate,
    )


def _build(*, entity: str, scope: str, spec: dict[str, Any], raw_text: str,
           header_prefix: str, items: Optional[list[dict[str, Any]]] = None,
           total: int = 0, page_size: int = DEFAULT_PAGE_SIZE, offset: int = 0,
           fieldnames: Optional[list[str]] = None, exportable: bool = True,
           empty_text: str = "данных нет.", text: Optional[str] = None,
           disambiguate_people: Optional[list[dict[str, str]]] = None) -> QueryResult:
    qid = _new_qid()
    page_size = max(1, int(page_size))
    # ``prev_scope`` rides along in the spec only while the overdue list is built: peel it
    # off so the stored spec carries just the query and nothing sees it as a filter.
    prev_scope = str(spec.pop("prev_scope", "") or "")
    if text is not None:
        entry: dict[str, Any] = {
            "qid": qid, "entity": entity, "scope": scope, "prev_scope": prev_scope,
            "spec": dict(spec), "raw_text": raw_text, "text": _fit(text), "items": [],
            "raw_rows": [], "fieldnames": [], "header_prefix": header_prefix,
            "empty_text": empty_text, "total": 0, "page_size": page_size, "offset": 0,
            "exportable": False, "ts": time.monotonic(),
        }
    else:
        rows = items or []
        raw_rows = [item.get("raw") or {} for item in rows]
        available = len(rows)
        total = max(0, min(int(total or 0), available)) if available else 0
        fields = [str(name) for name in (fieldnames or
                                         (list(raw_rows[0].keys()) if raw_rows else []))]
        entry = {
            "qid": qid, "entity": entity, "scope": scope, "prev_scope": prev_scope,
            "spec": dict(spec), "raw_text": raw_text, "text": None, "items": rows,
            "raw_rows": raw_rows, "fieldnames": fields, "header_prefix": header_prefix,
            "empty_text": empty_text, "total": total, "page_size": page_size,
            "offset": max(0, int(offset)), "exportable": bool(exportable and raw_rows),
            "ts": time.monotonic(),
        }
    _store(qid, entry)
    return _result_from_entry(entry, max(0, int(offset)), disambiguate_people)


# --- Entity executors -------------------------------------------------------------------

def _exec_tasks(scope: str, person_id: Optional[str], person_name: Optional[str],
                record_id: Optional[str], wanted: int, page_size: int, offset: int,
                spec: dict[str, Any], raw_text: str) -> Optional[QueryResult]:
    if record_id:
        return _task_detail(scope, record_id, spec, raw_text, page_size)

    flt: dict[str, Any] = {}
    now = datetime.now()
    if scope == "overdue":
        flt["<DEADLINE"] = _iso(now)
        flt["!STATUS"] = 5
    elif scope == "today":
        start = _start_of_day(now)
        flt[">=DEADLINE"] = _iso(start)
        flt["<=DEADLINE"] = _iso(_end_of_day(now))
    elif scope == "this_week":
        start = _start_of_day(now)
        flt[">=DEADLINE"] = _iso(start)
        flt["<=DEADLINE"] = _iso(start + timedelta(days=7))
    elif scope == "open":
        flt["!STATUS"] = 5
    elif scope == "completed":
        flt["STATUS"] = 5
    if person_id:
        flt["RESPONSIBLE_ID"] = str(person_id)

    payload = fastpath._dispatch({
        "method": "tasks.task.list",
        "params": {
            "filter": flt,
            "select": ["ID", "TITLE", "DEADLINE", "STATUS", "RESPONSIBLE_ID"],
            "order": {"ID": "DESC"},
            "start": 0,
        },
    })
    if not payload:
        return None
    result = fastpath._find_tasks(payload)
    if result is None:
        logger.warning("jev-router: task query has no task list; keys=%s", list(payload)[:8])
        return None

    tasks = [task for task in result.get("tasks") or [] if isinstance(task, dict)][:wanted]
    server_total = result.get("total") if isinstance(result.get("total"), int) else None

    items: list[dict[str, Any]] = []
    for task in tasks:
        tid = fastpath._flat(task.get("id") or task.get("ID"))
        title = fastpath._flat(task.get("title") or task.get("TITLE")) or "(без названия)"
        raw_deadline = task.get("deadline") or task.get("DEADLINE")
        deadline = fastpath._deadline(raw_deadline)
        raw_status = fastpath._flat(task.get("status") or task.get("STATUS"))
        status = STATUS.get(raw_status, f"статус {raw_status}" if raw_status else "статус ?")
        responsible = fastpath._nested_name(task, "responsible")
        if not responsible:
            uid = fastpath._flat(task.get("RESPONSIBLE_ID") or task.get("responsibleId"))
            responsible = _name_for(uid) or (f"ID {uid}" if uid else "")
        parts = [f"#{tid} {title}" if tid else title]
        if responsible:
            parts.append(responsible)
        parts.append(deadline)
        parts.append(status)
        items.append({
            "line": "• " + " — ".join(parts),
            "raw": {
                "ID": tid, "Заголовок": title, "Ответственный": responsible,
                "Срок": deadline, "Статус": status,
            },
        })

    if server_total and server_total > 0:
        total = min(server_total, len(items))
    else:
        total = len(items)
    return _build(
        entity="tasks", scope=scope, spec=spec, raw_text=raw_text,
        header_prefix=_header("tasks", scope, person_name, person_id),
        items=items, total=total, page_size=page_size, offset=offset,
        fieldnames=["ID", "Заголовок", "Ответственный", "Срок", "Статус"],
    )


def _task_detail(scope: str, record_id: str, spec: dict[str, Any], raw_text: str,
                 page_size: int) -> Optional[QueryResult]:
    rid = str(record_id)
    payload = fastpath._dispatch({"action": "get", "taskId": rid}, "mcp__bitrix24__bx24_tasks")
    if not payload:
        return None
    node = fastpath._record(payload, ("title", "TITLE"), rid) or {}

    title = fastpath._snippet(
        node.get("title") or node.get("TITLE") or fastpath._deep_value(payload, ("TITLE", "title")),
        200,
    )
    if not title:
        return None
    raw_status = (fastpath._flat(node.get("status") or node.get("STATUS"))
                  or fastpath._deep_value(payload, ("STATUS", "status")))
    status = STATUS.get(raw_status, f"статус {raw_status}" if raw_status else "неизвестен")
    raw_deadline = (node.get("deadline") or node.get("DEADLINE")
                    or fastpath._deep_value(payload, ("DEADLINE", "deadline")))
    responsible = fastpath._nested_name(node, "responsible")
    if not responsible:
        uid = (fastpath._flat(node.get("RESPONSIBLE_ID") or node.get("responsibleId"))
               or fastpath._deep_value(payload, ("RESPONSIBLE_ID", "responsibleId")))
        responsible = _name_for(uid) or (f"ID {uid}" if uid else "без ответственного")
    description = fastpath._snippet(
        node.get("description") or node.get("DESCRIPTION")
        or fastpath._deep_value(payload, ("DESCRIPTION", "description")),
        300,
    )

    lines = [
        f"📋 Задача #{rid}",
        f"• Название: {title}",
        f"• Статус: {status}",
        f"• Ответственный: {responsible or 'без ответственного'}",
        f"• Срок: {fastpath._deadline(raw_deadline)}",
    ]
    if description:
        lines.append(f"• Описание: {description}")
    return _build(
        entity="tasks", scope=scope, spec=spec, raw_text=raw_text,
        header_prefix="", text="\n".join(lines), page_size=page_size,
    )


def _exec_crm(entity: str, scope: str, person_id: Optional[str], person_name: Optional[str],
              record_id: Optional[str], wanted: int, page_size: int, offset: int,
              spec: dict[str, Any], raw_text: str) -> Optional[QueryResult]:
    tool = f"mcp__bitrix24__bx24_crm_{entity}"
    if record_id:
        return _crm_detail(entity, scope, record_id, spec, raw_text, page_size)

    payload = fastpath._dispatch({"action": "list"}, tool)
    if payload is None:
        return None
    rows, server_total = fastpath._rows(payload)
    if rows is None:
        logger.warning("jev-router: %s list has no rows; keys=%s", entity, list(payload)[:8])
        return None

    if person_id:
        pid = str(person_id)
        rows = [row for row in rows
                if str(row.get("ASSIGNED_BY_ID") or row.get("assignedById") or "") == pid]
        total = len(rows)
    elif isinstance(server_total, int) and server_total > 0:
        total = min(server_total, len(rows))
    else:
        total = len(rows)
    rows = rows[:wanted]

    items: list[dict[str, Any]] = []
    for row in rows:
        rid = fastpath._cell(row, "ID") or fastpath._cell(row, "id")
        title = fastpath._cell(row, "TITLE") or fastpath._cell(row, "title") or "(без названия)"
        raw_stage = (fastpath._flat(row.get("STAGE_ID") or row.get("stageId") or row.get("STAGE"))
                     if entity == "deals"
                     else fastpath._flat(row.get("STATUS_ID") or row.get("statusId")
                                         or row.get("STATUS")))
        stage = _stage_label(raw_stage, DEAL_STAGES if entity == "deals" else LEAD_STATUSES)
        amount = _short_money(
            row.get("OPPORTUNITY") or row.get("opportunity"),
            row.get("CURRENCY_ID") or row.get("currencyId") or row.get("currency"),
        )
        uid = fastpath._flat(row.get("ASSIGNED_BY_ID") or row.get("assignedById"))
        responsible = _name_for(uid) or (f"ID {uid}" if uid else "")
        parts = [f"#{rid} {title}" if rid else title]
        if stage:
            parts.append(stage)
        if amount:
            parts.append(amount)
        if responsible:
            parts.append(responsible)
        items.append({
            "line": "• " + " — ".join(parts),
            "raw": {
                "ID": rid, "Название": title, "Стадия": stage,
                "Сумма": amount, "Ответственный": responsible,
            },
        })

    return _build(
        entity=entity, scope=scope, spec=spec, raw_text=raw_text,
        header_prefix=_header(entity, scope, person_name, person_id),
        items=items, total=total, page_size=page_size, offset=offset,
        fieldnames=["ID", "Название", "Стадия", "Сумма", "Ответственный"],
    )


def _crm_detail(entity: str, scope: str, record_id: str, spec: dict[str, Any], raw_text: str,
                page_size: int) -> Optional[QueryResult]:
    rid = str(record_id)
    tool = f"mcp__bitrix24__bx24_crm_{entity}"
    payload = fastpath._dispatch({"action": "get", "id": rid}, tool)
    if not payload:
        return None
    node = fastpath._record(payload, ("TITLE", "title", "NAME"), rid) or {}

    title = (fastpath._cell(node, "TITLE") or fastpath._cell(node, "title")
             or fastpath._deep_value(payload, ("TITLE", "title", "NAME")))
    if not title:
        return None
    if entity == "deals":
        raw_stage = fastpath._flat(node.get("STAGE_ID") or node.get("stageId"))
        stage = _stage_label(raw_stage, DEAL_STAGES)
    else:
        raw_stage = fastpath._flat(node.get("STATUS_ID") or node.get("statusId"))
        stage = _stage_label(raw_stage, LEAD_STATUSES)
    amount = _short_money(
        node.get("OPPORTUNITY") or node.get("opportunity"),
        node.get("CURRENCY_ID") or node.get("currencyId"),
    )
    uid = fastpath._flat(node.get("ASSIGNED_BY_ID") or node.get("assignedById"))
    responsible = _name_for(uid) or (f"ID {uid}" if uid else "без ответственного")
    created = fastpath._when(node.get("DATE_CREATE") or node.get("dateCreate"))
    comments = fastpath._snippet(
        node.get("COMMENTS") or node.get("comments") or node.get("DESCRIPTION"), 240,
    )

    icon, _, singular = ENTITY_META[entity]
    lines = [f"{icon} {singular} #{rid}", f"• Название: {fastpath._snippet(title, 160)}"]
    if stage:
        lines.append(f"• Стадия: {stage}")
    if amount:
        lines.append(f"• Сумма: {amount}")
    lines.append(f"• Ответственный: {responsible}")
    if created:
        lines.append(f"• Создана: {created}")
    if comments:
        lines.append(f"• Комментарий: {comments}")
    return _build(
        entity=entity, scope=scope, spec=spec, raw_text=raw_text,
        header_prefix="", text="\n".join(lines), page_size=page_size,
    )


def _exec_calendar(scope: str, person_id: Optional[str], person_name: Optional[str],
                   wanted: int, page_size: int, offset: int, spec: dict[str, Any],
                   raw_text: str) -> Optional[QueryResult]:
    days = 1 if scope == "today" else 7 if scope in ("this_week", "mine") else 14 if scope == "all" else 7
    payload = fastpath._dispatch(
        {"action": "event_get_nearest", "daysCount": days}, "mcp__bitrix24__bx24_calendar",
    )
    if payload is None:
        return None
    rows, _ = fastpath._rows(payload)
    if not rows:
        return None  # let the LLM handle an empty or unexpected calendar response
    rows = rows[:wanted]

    items: list[dict[str, Any]] = []
    for row in rows:
        name = (fastpath._cell(row, "NAME") or fastpath._cell(row, "name")
                or fastpath._cell(row, "TITLE") or "(без названия)")
        when = fastpath._when(
            row.get("DATE_FROM") or row.get("dateFrom") or row.get("START_DATE")
            or row.get("start"),
        )
        attendees = _attendee_count(row)
        parts = [when, name] if when else [name]
        if attendees:
            parts.append(f"{attendees} уч.")
        items.append({
            "line": "• " + " — ".join(parts),
            "raw": {"Дата": when, "Событие": name,
                    "Участники": str(attendees) if attendees else ""},
        })

    return _build(
        entity="calendar", scope=scope, spec=spec, raw_text=raw_text,
        header_prefix=_header("calendar", scope, person_name, person_id),
        items=items, total=len(items), page_size=page_size, offset=offset,
        fieldnames=["Дата", "Событие", "Участники"],
    )


def _exec_employees(scope: str, person_id: Optional[str], person_name: Optional[str],
                    wanted: int, page_size: int, offset: int, spec: dict[str, Any],
                    raw_text: str) -> Optional[QueryResult]:
    payload = fastpath._dispatch({"action": "employee_list"}, "mcp__bitrix24__bx24_hr")
    if payload is None:
        return None
    rows = _employee_rows(payload)
    if person_id:
        pid = str(person_id)
        rows = [row for row in rows
                if str(fastpath._cell(row, "ID") or fastpath._cell(row, "id")) == pid]
    rows = rows[:wanted]

    items: list[dict[str, Any]] = []
    for row in rows:
        rid = fastpath._cell(row, "ID") or fastpath._cell(row, "id")
        name = " ".join(
            part for part in (fastpath._cell(row, "LAST_NAME"), fastpath._cell(row, "NAME")) if part
        ) or fastpath._cell(row, "NAME") or fastpath._cell(row, "EMAIL") or "?"
        position = fastpath._cell(row, "WORK_POSITION")
        email = fastpath._cell(row, "EMAIL")
        parts = [f"#{rid} {name}" if rid else name]
        if position:
            parts.append(position)
        if email:
            parts.append(email)
        items.append({
            "line": "• " + " — ".join(parts),
            "raw": {"ID": rid, "Сотрудник": name, "Должность": position, "Email": email},
        })

    return _build(
        entity="employees", scope=scope, spec=spec, raw_text=raw_text,
        header_prefix=_header("employees", scope, person_name, person_id),
        items=items, total=len(items), page_size=page_size, offset=offset,
        fieldnames=["ID", "Сотрудник", "Должность", "Email"],
    )


def _exec_departments(scope: str, person_id: Optional[str], person_name: Optional[str],
                      wanted: int, page_size: int, offset: int, spec: dict[str, Any],
                      raw_text: str) -> Optional[QueryResult]:
    payload = fastpath._dispatch({"action": "list"}, "mcp__bitrix24__bx24_departments")
    if payload is None:
        return None
    rows, server_total = fastpath._rows(payload)
    if rows is None:
        return None
    if isinstance(server_total, int) and server_total > 0:
        total = min(server_total, len(rows))
    else:
        total = len(rows)
    rows = rows[:wanted]

    items: list[dict[str, Any]] = []
    for row in rows:
        rid = fastpath._cell(row, "ID") or fastpath._cell(row, "id")
        name = fastpath._cell(row, "NAME") or fastpath._cell(row, "name") or "?"
        parent = fastpath._cell(row, "PARENT") or fastpath._cell(row, "PARENT_ID")
        line = f"• #{rid} {name}" if rid else f"• {name}"
        if parent:
            line += f" (родитель #{parent})"
        items.append({
            "line": line,
            "raw": {"ID": rid, "Отдел": name, "Родительский отдел": parent},
        })

    return _build(
        entity="departments", scope=scope, spec=spec, raw_text=raw_text,
        header_prefix=_header("departments", scope, person_name, person_id),
        items=items, total=total, page_size=page_size, offset=offset,
        fieldnames=["ID", "Отдел", "Родительский отдел"],
    )


def _exec_crm_summary(scope: str, spec: dict[str, Any], raw_text: str) -> Optional[QueryResult]:
    payload = fastpath._dispatch({}, "mcp__bitrix24__bx24_crm_summary")
    if payload is None:
        return None
    node = fastpath._find_key(payload, "totalDeals")
    if node is None:
        logger.warning("jev-router: CRM summary has no totals; keys=%s", list(payload)[:8])
        return None
    labels = (("totalLeads", "Лиды"), ("totalDeals", "Сделки"),
              ("totalContacts", "Контакты"), ("totalCompanies", "Компании"))
    lines = ["📊 Сводка CRM"] + [f"• {label}: {node.get(key, 0)}" for key, label in labels]
    return _build(
        entity="crm_summary", scope=scope, spec=spec, raw_text=raw_text,
        header_prefix="", text="\n".join(lines), page_size=1,
    )


def _rank_mail(query: str, envelopes: list[dict[str, Any]]) -> Optional[list[dict[str, Any]]]:
    try:
        from . import jev

        ranker = getattr(jev, "rank_mail_candidates", None)
        if not callable(ranker):
            return None
        ranked = ranker(query, envelopes)
        if not isinstance(ranked, list) or not ranked:
            return None
        if all(isinstance(item, dict) for item in ranked):
            return ranked
        # ``jev.rank_mail_candidates`` returns ``[(envelope, score), ...]`` newest-first.
        if all(isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], dict)
               for item in ranked):
            return [item[0] for item in ranked]
    except Exception:
        logger.warning("jev-router: mail rerank failed", exc_info=True)
    return None


def _exec_mail(scope: str, wanted: int, page_size: int, offset: int, explicit: bool,
               spec: dict[str, Any], raw_text: str) -> Optional[QueryResult]:
    query = str(raw_text or spec.get("query_text") or "")
    words = fastpath.mail_words(query)
    if words:
        envelopes = fastpath._himalaya([
            "envelope", "search", " or ".join(words), "--page-size", "15",
        ])
    elif scope in ("today", "all", "mine"):
        envelopes = fastpath._himalaya(["envelope", "list", "--page-size", "15"])
    else:
        return None
    if envelopes is None:
        return None

    if words and len(envelopes) > 1:
        ranked = _rank_mail(query, envelopes)
        if ranked:
            envelopes = ranked
    if explicit:
        envelopes = envelopes[:wanted]

    lines = fastpath._mail_lines(envelopes, limit=len(envelopes)) if envelopes else []
    items = [
        {"line": line, "raw": _mail_raw_row(envelope)}
        for envelope, line in zip(envelopes, lines)
    ]
    extra = ("поиск: " + " ".join(words)[:60]) if words else "последние"
    return _build(
        entity="mail", scope=scope, spec=spec, raw_text=raw_text,
        header_prefix=_header("mail", scope, extra=extra),
        items=items, total=len(items), page_size=page_size, offset=offset,
        fieldnames=["ID", "Дата", "От", "Тема"],
    )


# --- Public entry point -----------------------------------------------------------------

def _positive_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _entity_name(value: Any) -> Optional[str]:
    key = str(value or "").strip().lower()
    if not key:
        return None
    key = ENTITY_ALIASES.get(key, key)
    return key if key in ENTITY_META else None


def execute(spec: dict[str, Any], raw_text: str = "") -> Optional[QueryResult]:
    """Run one parameterized read. ``None`` means: let the LLM handle it."""
    try:
        return _execute(spec, raw_text)
    except Exception:
        logger.warning("jev-router: parameterized query failed", exc_info=True)
        return None


def _execute(spec: dict[str, Any], raw_text: str) -> Optional[QueryResult]:
    spec = dict(spec) if isinstance(spec, dict) else {}
    entity = _entity_name(spec.get("entity"))
    if entity is None:
        return None
    scope = str(spec.get("scope") or "all").strip().lower()
    if scope not in SCOPE_LABELS:
        scope = "all"

    # Set only by the overdue toggle: the list to return to. It is meaningful solely on an
    # overdue task list and never becomes an API filter, so drop it everywhere else.
    prev_scope = str(spec.get("prev_scope") or "").strip().lower()
    if (entity != "tasks" or scope != "overdue"
            or prev_scope not in SCOPE_LABELS or prev_scope == "overdue"):
        prev_scope = ""
    if prev_scope:
        spec["prev_scope"] = prev_scope
    else:
        spec.pop("prev_scope", None)

    source = raw_text if isinstance(raw_text, str) and raw_text.strip() else str(
        spec.get("query_text") or ""
    )
    raw_limit = _positive_int(spec.get("limit"))
    explicit = raw_limit is not None
    if not explicit:
        extracted = extract_limit(source)
        if extracted is not None:
            raw_limit = extracted
            explicit = True
    if explicit:
        raw_limit = max(1, min(MAX_FETCH, raw_limit or DEFAULT_PAGE_SIZE))
        wanted = raw_limit
        page_size = max(1, min(MAX_PAGE_SIZE, raw_limit))
    else:
        wanted = DEFAULT_FETCH
        page_size = DEFAULT_PAGE_SIZE
    offset = max(0, _positive_int(spec.get("offset")) or 0)

    record_id = str(spec.get("record_id") or "").strip() or None
    if not record_id:
        record_id = extract_record_id(source)

    spec["entity"] = entity
    spec["scope"] = scope
    if explicit:
        spec["limit"] = raw_limit
    if record_id:
        spec["record_id"] = record_id

    if entity == "tasks" and scope == "mine":
        return None  # never guess the current Bitrix user

    person_id = str(spec.get("person_id") or "").strip() or None
    person_name = str(spec.get("person_name") or "").strip() or None
    if person_name:
        matches = resolve_person(person_name)
        if len(matches) == 1:
            person_id = matches[0]["id"]
            person_name = matches[0]["name"]
        elif len(matches) > 1:
            text = "👥 Уточните сотрудника:\n" + "\n".join(
                f"• {match['name']}" for match in matches
            )
            return QueryResult(
                text=text, qid="", has_more=False, entity=entity, scope=scope,
                total=0, rows_count=0, exportable=False, disambiguate_people=matches,
            )
        elif not person_id:
            return None  # a named person we cannot place: let the LLM search
    elif person_id:
        canonical = _name_for(person_id)
        if canonical:
            person_name = canonical

    if person_id:
        spec["person_id"] = person_id
    if person_name:
        spec["person_name"] = person_name

    if scope == "mine":
        if entity in ("calendar", "employees", "departments"):
            return None
        if entity in ("deals", "leads") and not person_id:
            return None

    if entity == "tasks":
        return _exec_tasks(scope, person_id, person_name, record_id,
                           wanted, page_size, offset, spec, source)
    if entity in ("deals", "leads"):
        return _exec_crm(entity, scope, person_id, person_name, record_id,
                         wanted, page_size, offset, spec, source)
    if entity == "calendar":
        return _exec_calendar(scope, person_id, person_name, wanted, page_size,
                              offset, spec, source)
    if entity == "employees":
        return _exec_employees(scope, person_id, person_name, wanted, page_size,
                               offset, spec, source)
    if entity == "departments":
        return _exec_departments(scope, person_id, person_name, wanted, page_size,
                                 offset, spec, source)
    if entity == "crm_summary":
        return _exec_crm_summary(scope, spec, source)
    if entity == "mail":
        return _exec_mail(scope, wanted, page_size, offset, explicit, spec, source)
    return None


# --- Pagination, filters, exports -------------------------------------------------------

def _export(entry: dict[str, Any]) -> Optional[tuple[str, bytes]]:
    if not entry.get("exportable"):
        return None
    entity = str(entry.get("entity") or "data")
    qid = str(entry.get("qid") or "")

    raw_rows = entry.get("raw_rows") or []
    if raw_rows:
        fields = [str(name) for name in
                  (entry.get("fieldnames") or list(raw_rows[0].keys()))]
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(fields)
        for row in raw_rows:
            writer.writerow([row.get(name, "") for name in fields])
        content = ("\ufeff" + buffer.getvalue()).encode("utf-8")
        return f"{entity}_{qid}.csv", content

    lines = [str(item.get("line") or "") for item in entry.get("items") or [] if item.get("line")]
    if lines:
        title = str(entry.get("header_prefix") or entity)
        content = (f"# {title}\n\n" + "\n".join(f"- {line}" for line in lines) + "\n").encode("utf-8")
        return f"{entity}_{qid}.md", content
    return None


def page_action(qid: str, action: str) -> tuple[Optional[QueryResult], Optional[tuple[str, bytes]]]:
    """Move through a cached page, toggle «просроченные», refresh, or export the full list."""
    entry = _get_query(qid)
    if entry is None:
        return None, None
    action = str(action or "").strip().lower()

    if action in ("next", "prev"):
        size = max(1, int(entry.get("page_size") or DEFAULT_PAGE_SIZE))
        total = len(entry.get("items") or [])
        offset = max(0, int(entry.get("offset") or 0))
        if action == "next":
            offset = min(offset + size, max(0, ((total - 1) // size) * size)) if total else 0
        else:
            offset = max(0, offset - size)
        entry["offset"] = offset
        entry["ts"] = time.monotonic()
        return _result_from_entry(entry, offset), None

    if action == "overdue":
        spec = dict(entry.get("spec") or {})
        current = str(entry.get("scope") or spec.get("scope") or "all")
        if current == "overdue":
            spec["scope"] = str(entry.get("prev_scope") or "all") or "all"
            spec.pop("prev_scope", None)
        else:
            spec["scope"] = "overdue"
            spec["prev_scope"] = current
        spec["offset"] = 0
        return execute(spec, str(entry.get("raw_text") or "")), None

    if action == "refresh":
        spec = dict(entry.get("spec") or {})
        prev_scope = str(entry.get("prev_scope") or "")
        if str(entry.get("scope") or "") == "overdue" and prev_scope:
            spec["prev_scope"] = prev_scope
        spec["offset"] = 0
        return execute(spec, str(entry.get("raw_text") or "")), None

    if action == "file":
        exported = _export(entry)
        return (None, exported) if exported else (None, None)

    return None, None
