"""Read tools Jev can pick. Every entry is a call that was verified against the live portal.

Jev sees `key` and `description`; code runs `tool` with `args` and renders `fields`. Only reads
live here, so a picked tool can never write. Anything not in this list goes to the main model.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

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
    ),
    Read(
        key="bitrix_employees",
        title="Сотрудники Битрикс24",
        description="Сотрудники и пользователи портала: «список сотрудников», «кто работает», "
                    "«наши сотрудники», «люди в компании».",
        tool=MCP + "bx24_hr",
        args={"action": "employee_list"},
        fields=("LAST_NAME", "NAME", "EMAIL", "WORK_POSITION"),
    ),
    Read(
        key="bitrix_departments",
        title="Отделы Битрикс24",
        description="Отделы и оргструктура: «отделы», «подразделения», «оргструктура», "
                    "«структура компании».",
        tool=MCP + "bx24_departments",
        args={"action": "list"},
        fields=("NAME",),
    ),
    Read(
        key="bitrix_projects",
        title="Проекты и группы Битрикс24",
        description="Проекты и рабочие группы: «проекты», «рабочие группы», «список проектов».",
        tool=MCP + "bx24_projects",
        args={"action": "list"},
        fields=("NAME",),
    ),
    Read(
        key="bitrix_deals",
        title="Сделки в Битрикс24",
        description="Сделки CRM: «сделки», «список сделок», «что в воронке», «какие сделки».",
        tool=MCP + "bx24_crm_deals",
        args={"action": "list"},
        fields=("TITLE", "STAGE_ID", "OPPORTUNITY", "CURRENCY_ID"),
    ),
    Read(
        key="bitrix_leads",
        title="Лиды в Битрикс24",
        description="Лиды CRM: «лиды», «список лидов», «новые лиды», «необработанные лиды».",
        tool=MCP + "bx24_crm_leads",
        args={"action": "list"},
        fields=("TITLE", "NAME", "LAST_NAME", "STATUS_ID"),
    ),
    Read(
        key="bitrix_contacts",
        title="Контакты в Битрикс24",
        description="Контакты CRM (клиенты, физлица): «контакты», «список контактов», "
                    "«клиенты в CRM».",
        tool=MCP + "bx24_crm_contacts",
        args={"action": "list"},
        fields=("LAST_NAME", "NAME", "POST", "COMPANY_ID"),
    ),
    Read(
        key="bitrix_companies",
        title="Компании в Битрикс24",
        description="Компании CRM (юрлица, клиенты): «компании», «список компаний», "
                    "«контрагенты», «клиенты-юрлица».",
        tool=MCP + "bx24_crm_companies",
        args={"action": "list"},
        fields=("TITLE", "COMPANY_TYPE", "INDUSTRY"),
    ),
    Read(
        key="bitrix_activities",
        title="Дела CRM в Битрикс24",
        description="Дела CRM: звонки, встречи, письма по клиентам. «дела», «звонки», "
                    "«активности», «что по клиенту делали».",
        tool=MCP + "bx24_crm_activities",
        args={"action": "list"},
        fields=("SUBJECT", "TYPE_ID", "START_TIME"),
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
