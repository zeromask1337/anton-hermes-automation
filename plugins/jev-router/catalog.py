"""Read tools Jev can pick. Every entry is a call that was verified against the live portal.

Jev sees `key` and `description`; code runs `tool` with `args` and renders `fields`. Only reads
live here, so a picked tool can never write. Anything not in this list goes to the main model.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

NONE = "none"


@dataclass(frozen=True)
class Read:
    key: str
    title: str
    description: str
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    fields: tuple[str, ...] = ()
    render: str = "rows"
    detail: Optional[tuple[str, str, str]] = None  # (tool, action, id param) for a single record


MCP = "mcp__bitrix24__"

READS: tuple[Read, ...] = (
    Read(
        key="bitrix_tasks",
        title="Задачи в Битрикс24",
        description="Список задач Битрикс24: «покажи задачи», «какие задачи», «список задач», "
                    "«задачи в работе».",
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
        description="Сотрудники и пользователи портала: «список сотрудников», «кто работает», "
                    "«наши сотрудники», «люди в компании».",
        tool=MCP + "bx24_hr",
        args={"action": "employee_list"},
        fields=("LAST_NAME", "NAME", "EMAIL", "WORK_POSITION"),
        detail=(MCP + "bx24_hr", "employee_get", "id"),
    ),
    Read(
        key="bitrix_departments",
        title="Отделы Битрикс24",
        description="Отделы и оргструктура: «отделы», «подразделения», «оргструктура», "
                    "«структура компании».",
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
        key="bitrix_deals",
        title="Сделки в Битрикс24",
        description="Сделки CRM: «сделки», «список сделок», «что в воронке», «какие сделки».",
        tool=MCP + "bx24_crm_deals",
        args={"action": "list"},
        fields=("TITLE", "STAGE_ID", "OPPORTUNITY", "CURRENCY_ID"),
        detail=(MCP + "bx24_crm_deals", "get", "id"),
    ),
    Read(
        key="bitrix_leads",
        title="Лиды в Битрикс24",
        description="Лиды CRM: «лиды», «список лидов», «новые лиды», «необработанные лиды».",
        tool=MCP + "bx24_crm_leads",
        args={"action": "list"},
        fields=("TITLE", "NAME", "LAST_NAME", "STATUS_ID"),
        detail=(MCP + "bx24_crm_leads", "get", "id"),
    ),
    Read(
        key="bitrix_contacts",
        title="Контакты в Битрикс24",
        description="Контакты CRM (клиенты, физлица): «контакты», «список контактов», "
                    "«клиенты в CRM».",
        tool=MCP + "bx24_crm_contacts",
        args={"action": "list"},
        fields=("LAST_NAME", "NAME", "POST", "COMPANY_ID"),
        detail=(MCP + "bx24_crm_contacts", "get", "id"),
    ),
    Read(
        key="bitrix_companies",
        title="Компании в Битрикс24",
        description="Компании CRM (юрлица, клиенты): «компании», «список компаний», "
                    "«контрагенты», «клиенты-юрлица».",
        tool=MCP + "bx24_crm_companies",
        args={"action": "list"},
        fields=("TITLE", "COMPANY_TYPE", "INDUSTRY"),
        detail=(MCP + "bx24_crm_companies", "get", "id"),
    ),
    Read(
        key="bitrix_activities",
        title="Дела CRM в Битрикс24",
        description="Дела CRM: звонки, встречи, письма по клиентам. «дела», «звонки», "
                    "«активности», «что по клиенту делали».",
        tool=MCP + "bx24_crm_activities",
        args={"action": "list"},
        fields=("SUBJECT", "TYPE_ID", "START_TIME"),
        detail=(MCP + "bx24_crm_activities", "get", "id"),
    ),
    Read(
        key="bitrix_crm_summary",
        title="Сводка CRM Битрикс24",
        description="Общая сводка CRM: сколько лидов, сделок, контактов и компаний. "
                    "«сводка по CRM», «сколько сделок», «общая картина по CRM».",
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
        description="Коммерческие предложения CRM: «коммерческие предложения», «КП», «предложения».",
        tool=MCP + "bx24_crm_quotes",
        args={"action": "list"},
        fields=("TITLE", "STATUS_ID", "OPPORTUNITY", "CURRENCY_ID"),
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
        description="Веб-формы и заявки с сайта: «веб-формы», «формы обратной связи», «заявки с сайта».",
        tool=MCP + "bx24_crm_webform",
        args={"action": "list"},
        fields=("NAME", "ACTIVE"),
    ),
    Read(
        key="bitrix_calllists",
        title="Списки обзвона в Битрикс24",
        description="Списки обзвона: «списки обзвона», «обзвон», «кому звонить».",
        tool=MCP + "bx24_crm_calllists",
        args={"action": "list"},
        fields=("NAME", "TITLE"),
    ),
    Read(
        key="bitrix_smart_types",
        title="Умные процессы в Битрикс24",
        description="Умные процессы и произвольные CRM-сущности: «умные процессы», «смарт-процессы», "
                    "«произвольные сущности».",
        tool=MCP + "bx24_smart_processes",
        args={"action": "type_list"},
        fields=("TITLE", "ENTITY_TYPE_ID"),
    ),
    Read(
        key="bitrix_currencies",
        title="Валюты в Битрикс24",
        description="Валюты и курсы: «валюты», «курсы валют», «какие валюты».",
        tool=MCP + "bx24_crm_currency",
        args={"action": "list"},
        fields=("FULL_NAME", "CURRENCY", "AMOUNT"),
    ),
    Read(
        key="bitrix_tracking_sources",
        title="Источники трафика в Битрикс24",
        description="Источники лидов и каналы трафика: «источники», «откуда клиенты», «источники лидов».",
        tool=MCP + "bx24_crm_tracking",
        args={"action": "source_list"},
        fields=("NAME", "DESCRIPTION"),
    ),
    Read(
        key="bitrix_disk_storages",
        title="Хранилища диска Битрикс24",
        description="Диск и хранилища файлов: «диск», «хранилища», «где файлы», «общий диск».",
        tool=MCP + "bx24_disk",
        args={"action": "storage_list"},
        fields=("NAME", "ENTITY_TYPE"),
    ),
    Read(
        key="bitrix_document_templates",
        title="Шаблоны документов в Битрикс24",
        description="Шаблоны генератора документов: «шаблоны документов», «шаблоны договоров».",
        tool=MCP + "bx24_crm_documents",
        args={"action": "template_list"},
        fields=("NAME", "ACTIVE"),
    ),
    Read(
        key="bitrix_openlines",
        title="Открытые линии в Битрикс24",
        description="Открытые линии и чаты поддержки: «открытые линии», «линии поддержки».",
        tool=MCP + "bx24_openlines",
        args={"action": "config_list"},
        fields=("LINE_NAME",),
    ),
    Read(
        key="bitrix_segments",
        title="Сегменты маркетинга в Битрикс24",
        description="Сегменты и база для рассылок: «сегменты», «рассылки», «база для рассылки».",
        tool=MCP + "bx24_marketing",
        args={"action": "segment_list"},
        fields=("TITLE", "LAST_NAME", "NAME"),
    ),
)

BY_KEY = {read.key: read for read in READS}


def jev_criteria() -> dict[str, str]:
    """Tool question for Jev: every verified read plus an explicit "no tool" option."""
    criteria = {read.key: read.description for read in READS}
    criteria[NONE] = ("Ни один инструмент не подходит: просьба создать, изменить или удалить что-то, "
                      "вопрос, требующий рассуждения, поиск по почте, встречам или Telegram, "
                      "сводка за период, подтверждение черновика, светская беседа.")
    return criteria


def hint_list() -> str:
    """Short tool list for the main model, so it does not guess tool names either."""
    return "; ".join(f"{read.tool.rsplit('__', 1)[-1]}{read.args.get('action', '')} → {read.title}"
                     for read in READS)
