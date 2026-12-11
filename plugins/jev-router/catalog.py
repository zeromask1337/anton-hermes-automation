"""Read tools Jev can pick. Every entry is a call verified against the live Bitrix24 portal.

Jev sees `key` and `description`; code runs `tool` with `args` and renders `fields` (or `detail`
when a specific record ID is requested). Only reads live here, so a picked tool can never write.
Filtered queries, multi-step reasoning, and any create/update/delete select `none` and go to the
main model (DeepSeek).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

NONE = "none"
MCP = "mcp__bitrix24__"


@dataclass(frozen=True)
class Read:
    key: str
    title: str
    description: str
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    fields: tuple[str, ...] = ()
    render: str = "rows"
    detail: Optional[tuple[str, str, str]] = None  # (tool, action, id_param)


READS: tuple[Read, ...] = (
    Read(
        key="bitrix_tasks",
        title="Задачи в Битрикс24",
        description="Общий список задач Битрикс24 или одна задача по номеру: «покажи задачи», "
                    "«список задач», «покажи задачу 114».",
        tool=MCP + "bx24_call",
        args={"method": "tasks.task.list",
              "params": {"select": ["ID", "TITLE", "DEADLINE", "STATUS", "RESPONSIBLE_ID"],
                         "order": {"ID": "DESC"}, "start": 0}},
        render="tasks",
        detail=(MCP + "bx24_tasks", "get", "taskId"),
    ),
    Read(
        key="bitrix_employees",
        title="Сотрудники Битрикс24",
        description="Список всех сотрудников портала или карточка сотрудника по ID: "
                    "«список сотрудников», «кто работает», «наши сотрудники».",
        tool=MCP + "bx24_hr",
        args={"action": "employee_list"},
        fields=("LAST_NAME", "NAME", "EMAIL", "WORK_POSITION"),
        detail=(MCP + "bx24_hr", "employee_get", "id"),
    ),
    Read(
        key="bitrix_departments",
        title="Отделы Битрикс24",
        description="Отделы и оргструктура компании: «отделы», «подразделения», «оргструктура».",
        tool=MCP + "bx24_departments",
        args={"action": "list"},
        fields=("NAME",),
        detail=(MCP + "bx24_departments", "get", "id"),
    ),
    Read(
        key="bitrix_projects",
        title="Проекты и группы Битрикс24",
        description="Проекты и рабочие группы: «проекты», «рабочие группы», «список проектов».",
        tool=MCP + "bx24_projects",
        args={"action": "list"},
        fields=("NAME",),
        detail=(MCP + "bx24_projects", "get", "id"),
    ),
    Read(
        key="bitrix_calendar",
        title="Календарь Битрикс24",
        description="События календаря и расписание встреч в Битрикс24: «дай календарь», "
                    "«покажи календарь», «события в календаре», «расписание».",
        tool=MCP + "bx24_calendar",
        args={"action": "event_list", "type": "user", "ownerId": "1"},
        fields=("NAME", "DATE_FROM", "DATE_TO"),
        detail=(MCP + "bx24_calendar", "event_getbyid", "id"),
    ),
    Read(
        key="bitrix_deals",
        title="Сделки в Битрикс24",
        description="Список сделок CRM или одна сделка по номеру: «сделки», «список сделок», "
                    "«покажи сделку 15».",
        tool=MCP + "bx24_crm_deals",
        args={"action": "list"},
        fields=("TITLE", "STAGE_ID", "OPPORTUNITY", "CURRENCY_ID"),
        detail=(MCP + "bx24_crm_deals", "get", "id"),
    ),
    Read(
        key="bitrix_leads",
        title="Лиды в Битрикс24",
        description="Список лидов CRM или один лид по номеру: «лиды», «список лидов», «покажи лиды».",
        tool=MCP + "bx24_crm_leads",
        args={"action": "list"},
        fields=("TITLE", "NAME", "LAST_NAME", "STATUS_ID"),
        detail=(MCP + "bx24_crm_leads", "get", "id"),
    ),
    Read(
        key="bitrix_contacts",
        title="Контакты в Битрикс24",
        description="Контакты CRM (клиенты-физлица) или один контакт по ID: «контакты», "
                    "«список контактов», «клиенты в CRM».",
        tool=MCP + "bx24_crm_contacts",
        args={"action": "list"},
        fields=("LAST_NAME", "NAME", "POST", "COMPANY_ID"),
        detail=(MCP + "bx24_crm_contacts", "get", "id"),
    ),
    Read(
        key="bitrix_companies",
        title="Компании в Битрикс24",
        description="Компании CRM (юрлица, контрагенты) или одна компания по ID: «компании», "
                    "«список компаний», «контрагенты».",
        tool=MCP + "bx24_crm_companies",
        args={"action": "list"},
        fields=("TITLE", "COMPANY_TYPE", "INDUSTRY"),
        detail=(MCP + "bx24_crm_companies", "get", "id"),
    ),
    Read(
        key="bitrix_activities",
        title="Дела CRM в Битрикс24",
        description="Список дел и активностей CRM (звонки, встречи, дела по клиентам): "
                    "«дела CRM», «активности CRM».",
        tool=MCP + "bx24_crm_activities",
        args={"action": "list"},
        fields=("SUBJECT", "TYPE_ID", "START_TIME"),
        detail=(MCP + "bx24_crm_activities", "get", "id"),
    ),
    Read(
        key="bitrix_crm_summary",
        title="Сводка CRM Битрикс24",
        description="Общая сводка CRM (количество лидов, сделок, контактов и компаний): "
                    "«сводка по CRM», «статистика CRM».",
        tool=MCP + "bx24_crm_summary",
        args={},
        render="summary",
    ),
    Read(
        key="bitrix_invoices",
        title="Счета в Битрикс24",
        description="Счета и смарт-счета CRM: «счета», «список счетов», «выставленные счета».",
        tool=MCP + "bx24_crm_invoices",
        args={"action": "list"},
        fields=("TITLE", "STAGE_ID", "OPPORTUNITY", "CURRENCY_ID"),
        detail=(MCP + "bx24_crm_invoices", "get", "id"),
    ),
    Read(
        key="bitrix_quotes",
        title="Коммерческие предложения в Битрикс24",
        description="Коммерческие предложения CRM: «коммерческие предложения», «КП», «список КП».",
        tool=MCP + "bx24_crm_quotes",
        args={"action": "list"},
        fields=("TITLE", "STATUS_ID", "OPPORTUNITY", "CURRENCY_ID"),
        detail=(MCP + "bx24_crm_quotes", "get", "id"),
    ),
    Read(
        key="bitrix_requisites",
        title="Реквизиты в Битрикс24",
        description="Реквизиты компаний и банковские реквизиты: «реквизиты», «банковские реквизиты».",
        tool=MCP + "bx24_crm_requisites",
        args={"action": "list"},
        fields=("NAME", "PRESET_ID"),
    ),
    Read(
        key="bitrix_webforms",
        title="Веб-формы в Битрикс24",
        description="Веб-формы CRM и формы обратной связи: «веб-формы», «формы обратной связи».",
        tool=MCP + "bx24_crm_webform",
        args={"action": "list"},
        fields=("NAME", "ACTIVE"),
    ),
    Read(
        key="bitrix_calllists",
        title="Списки обзвона в Битрикс24",
        description="Списки обзвона CRM: «списки обзвона», «обзвон».",
        tool=MCP + "bx24_crm_calllists",
        args={"action": "list"},
        fields=("NAME", "TITLE"),
    ),
    Read(
        key="bitrix_smart_types",
        title="Умные процессы в Битрикс24",
        description="Смарт-процессы и произвольные CRM-сущности: «умные процессы», «смарт-процессы».",
        tool=MCP + "bx24_smart_processes",
        args={"action": "type_list"},
        fields=("TITLE", "ENTITY_TYPE_ID"),
    ),
    Read(
        key="bitrix_currencies",
        title="Валюты в Битрикс24",
        description="Валюты и курсы валют в CRM: «валюты», «курсы валют».",
        tool=MCP + "bx24_crm_currency",
        args={"action": "list"},
        fields=("FULL_NAME", "CURRENCY", "AMOUNT"),
    ),
    Read(
        key="bitrix_tracking_sources",
        title="Источники трафика в Битрикс24",
        description="Источники лидов и каналы трафика в CRM: «источники трафика», «источники лидов».",
        tool=MCP + "bx24_crm_tracking",
        args={"action": "source_list"},
        fields=("NAME", "DESCRIPTION"),
    ),
    Read(
        key="bitrix_disk_storages",
        title="Хранилища диска Битрикс24",
        description="Хранилища и диски Битрикс24: «диск», «хранилища», «где лежат файлы».",
        tool=MCP + "bx24_disk",
        args={"action": "storage_list"},
        fields=("NAME", "ENTITY_TYPE"),
    ),
    Read(
        key="bitrix_document_templates",
        title="Шаблоны документов в Битрикс24",
        description="Шаблоны генератора документов CRM: «шаблоны документов», «шаблоны договоров».",
        tool=MCP + "bx24_crm_documents",
        args={"action": "template_list"},
        fields=("NAME", "ACTIVE"),
    ),
    Read(
        key="bitrix_openlines",
        title="Открытые линии в Битрикс24",
        description="Открытые линии поддержки: «открытые линии», «линии поддержки».",
        tool=MCP + "bx24_openlines",
        args={"action": "config_list"},
        fields=("LINE_NAME",),
    ),
    Read(
        key="bitrix_segments",
        title="Сегменты маркетинга в Битрикс24",
        description="Маркетинговые сегменты и базы рассылок: «сегменты», «сегменты для рассылки».",
        tool=MCP + "bx24_marketing",
        args={"action": "segment_list"},
        fields=("TITLE", "LAST_NAME", "NAME"),
    ),
    Read(
        key="bitrix_workflows",
        title="Запущенные бизнес-процессы Битрикс24",
        description="Активные бизнес-процессы и workflow: «бизнес-процессы», «запущенные процессы».",
        tool=MCP + "bx24_workflows",
        args={"action": "instance_list"},
        fields=("ID", "MODIFIED"),
    ),
)

BY_KEY = {read.key: read for read in READS}


def jev_criteria() -> dict[str, str]:
    """Tool question for Jev: every verified read plus an explicit 'none' option."""
    criteria = {read.key: read.description for read in READS}
    criteria[NONE] = (
        "Ни один прямой список не подходит: пользователь просит создать, изменить, закрыть или "
        "удалить запись; ищет по почте, встречам или Telegram; просит отфильтровать по человеку, "
        "проекту, дате или условию; просит общий дайджест; отвечает «да»/«нет» на подтверждение; "
        "или ведёт обычную беседу."
    )
    return criteria


def hint_list() -> str:
    """Short tool list for the main model so it knows the exact MCP tool and action names."""
    items = []
    for read in READS:
        short = read.tool.rsplit("__", 1)[-1]
        action = read.args.get("action") or read.args.get("method") or ""
        items.append(f"{short}({action}) → {read.title}" if action else f"{short} → {read.title}")
    return "; ".join(items)
