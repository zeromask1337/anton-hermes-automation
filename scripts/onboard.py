#!/usr/bin/env python3
"""Мастер настройки Hermes. Использует только стандартную библиотеку Python."""

from __future__ import annotations

import argparse
import getpass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import warnings

from onboard_ui import Wizard, run, valid

ROOT = Path(__file__).resolve().parents[1]
ENV = ROOT / ".env"
HOME = ROOT / "data/hermes"
CONFIG = HOME / "config.yaml"
MAIL = HOME / ".config/himalaya/config.toml"
ARCHIVE = MAIL.with_name("archive.toml")
ARCHIVE_KEYS = ("ARCHIVE_ADDRESS", "ARCHIVE_IMAP_HOST", "ARCHIVE_IMAP_USERNAME", "ARCHIVE_IMAP_PASSWORD")
GMAIL_KEYS = ("GMAIL_ADDRESS", "GMAIL_DISPLAY_NAME", "GMAIL_APP_PASSWORD")
OAUTH_KEYS = ("BX24_DOMAIN", "BX24_CLIENT_ID", "BX24_CLIENT_SECRET", "BX24_ACCESS_TOKEN", "BX24_REFRESH_TOKEN")


class Inputs:
    """Общие поля для мастера и запуска без терминала."""

    def __init__(self, ui: Wizard | None, current: dict[str, str]):
        self.ui = ui
        self.current = current
        self.errors: list[str] = []

    def value(self, key: str, configured: str = "") -> str:
        # У Gmail адрес и имя хранятся в TOML. В .env они могут остаться от первой установки.
        saved = configured or self.current.get(key, "")
        return saved if self.ui else os.environ.get(key, saved).strip()

    def field(self, key: str, label: str, pattern: str, hint: str, *, detail: str,
              secret: bool = False, keep: bool = True, configured: str = "") -> str:
        if self.ui:
            previous = self.value(key, configured) if keep else ""
            return self.ui.ask(label, pattern, hint, previous if valid(previous, pattern) else "",
                               secret=secret, detail=detail)
        # При смене портала нельзя передавать на новый адрес сохранённые ключи старого портала.
        value = self.value(key, configured) if keep else os.environ.get(key, "").strip()
        if not valid(value, pattern):
            problem = "не задано" if not value else "неверный формат"
            self.errors.append(f"{key} — {problem}. {hint}")
        return value


def read_env(text: str) -> dict[str, str]:
    # Читаем однострочные записи init.sh и Infisical без выполнения команд из .env.
    values: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(
            r"""\s*(?:export\s+)?(\w+)\s*=\s*('[^']*'|"(?:[^"\\]|\\.)*"|[^'"]*?)\s*(?:\s+#.*)?""",
            line,
        )
        if not match or match[1] in values:
            sys.exit(f"Проверьте строку {number} в .env. Каждую переменную задайте один раз на отдельной строке.")
        value = match[2]
        values[match[1]] = value[1:-1] if value.startswith(("'", '"')) else value
    return values


def update_env(text: str, changes: dict[str, str]) -> str:
    lines = text.splitlines()
    for key, value in changes.items():
        # В одинарных кавычках Compose сохраняет знак доллара без подстановки переменных.
        literal = f"'{value}'" if "$" in value or "#" in value or " " in value else value
        assignment = f"{key}={literal}"
        for index, line in enumerate(lines):
            if re.match(rf"\s*(?:export\s+)?{key}\s*=", line):
                lines[index] = assignment
                break
        else:
            lines.append(assignment)
    return "\n".join(lines) + "\n"


def save(path: Path, text: str, *, mode: int = 0o600) -> None:
    file = tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False)
    try:
        with file:
            file.write(text)
            os.fchmod(file.fileno(), mode)
        os.replace(file.name, path)
    finally:
        Path(file.name).unlink(missing_ok=True)


def telegram_access(ui: Wizard | None, text: str, has_ids: bool) -> str | None:
    # Меняем только простые поля в блоке из шаблона, сохраняя комментарии и кавычки.
    labels = {"dm_policy": "Личные сообщения", "group_policy": "Группы"}
    lines = text.splitlines(keepends=True)
    parents: list[tuple[int, str]] = []
    seen: set[str] = set()
    changes: list[str] = []
    for index, line in enumerate(lines):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        while parents and parents[-1][0] >= indent:
            parents.pop()
        key = line.partition(":")[0].strip()
        path = [name for _, name in parents]
        parents.append((indent, key))
        if path != ["platforms", "telegram", "extra"] or key not in labels:
            continue
        match = re.fullmatch(r"""\s*\w+\s*:\s*(['"]?)(allowlist|open)\1\s*(?:#.*)?\s*""", line)
        if not match or key in seen:
            sys.exit(f"Проверьте platforms.telegram.extra.{key} в {CONFIG}. "
                     "Мастер может автоматически заменить только open на allowlist.")
        seen.add(key)
        if match[2] == "open":
            changes.append(f"{labels[key]} ({key})")
            lines[index] = line[:match.start(2)] + "allowlist" + line[match.end(2):]
    for key in labels:
        if key not in seen:
            sys.exit(f"В {CONFIG} не найден параметр platforms.telegram.extra.{key}. "
                     "Сверьте настройки с config/hermes-config.yaml.")
    if changes and ui:
        details = ["Список ID уже задан. Режим доступа настраивается отдельно."] if has_ids else []
        details.extend(f"{label} — сейчас open." for label in changes)
        details.append("Режим allowlist ограничит доступ по списку ID.")
        if not ui.yes("Ограничить доступ в Telegram?", "\n".join(details),
                      ("Нет, отменить настройку", "Да, заменить open на allowlist при сохранении")):
            return None
    return "".join(lines)


def gmail_config(inputs: Inputs, original: str) -> str:
    lines = original.splitlines()
    fields: dict[str, int] = {}
    in_gmail = False
    keys = ("email", "display-name", "imap.sasl.plain.username", "smtp.sasl.plain.username")
    for index, line in enumerate(lines):
        if line.lstrip().startswith("["):
            in_gmail = line.split("#")[0].strip() == "[accounts.gmail]"
        key = line.partition("=")[0].strip()
        if in_gmail and key in keys:
            fields[key] = index
    if fields.keys() != set(keys):
        sys.exit(f"В файле {MAIL} нестандартные настройки Gmail. Настройте почту вручную или пропустите этот шаг.")

    def saved(key: str) -> str:
        # Шаблон и мастер используют строки в двойных кавычках.
        raw = lines[fields[key]].partition("=")[2].strip()
        try:
            value, _ = json.JSONDecoder().raw_decode(raw)
        except ValueError:
            return ""
        return value if isinstance(value, str) else ""

    address, sender = saved("email"), saved("display-name")
    email = inputs.field("GMAIL_ADDRESS", "Адрес Gmail", r"[^\s@]+@[^\s@]+\.[^\s@]+",
                         "Введите адрес целиком, например name@gmail.com.",
                         detail="Укажите полный адрес почты, например name@gmail.com.",
                         configured=address if address != "you@gmail.com" else "")
    name = inputs.field("GMAIL_DISPLAY_NAME", "Имя отправителя", r".+", "Введите имя отправителя.",
                        detail="Это имя увидят получатели ваших писем.",
                        configured=sender if sender != "Your Name" else "")
    if email == address and name == sender:
        return original
    for key, index in fields.items():
        if email == address and key != "display-name":
            continue
        value = name if key == "display-name" else email
        if value != saved(key):
            lines[index] = f"{key} = {json.dumps(value, ensure_ascii=False)}"
    return "\n".join(lines) + "\n"


def archive_config(inputs: Inputs, original: str, changes: dict[str, str]) -> str:
    # Отдельный файл не содержит аккаунта Gmail и не меняет его настройки.
    def saved(key: str) -> str:
        for line in original.splitlines():
            field, _, raw = line.partition("=")
            if field.strip() == key:
                value = json.loads(raw)
                return value if isinstance(value, str) else ""
        return ""

    def render(address: str, server: str, username: str) -> str:
        return ("[accounts.archive]\n"
                f"email = {json.dumps(address, ensure_ascii=False)}\n"
                f"imap.server = {json.dumps(server, ensure_ascii=False)}\n"
                f"imap.sasl.plain.username = {json.dumps(username, ensure_ascii=False)}\n"
                'imap.sasl.plain.password.command = "printenv ARCHIVE_IMAP_PASSWORD"\n')

    try:
        old_address, old_server, old_user = saved("email"), saved("imap.server"), saved("imap.sasl.plain.username")
    except ValueError:
        sys.exit("Проверьте настройки в archive.toml.")
    if original and original != render(old_address, old_server, old_user):
        sys.exit("В archive.toml есть ручные изменения. Настройте второй ящик вручную или пропустите этот шаг.")

    address = inputs.field("ARCHIVE_ADDRESS", "Адрес второго ящика", r"[^\s@]+@[^\s@]+\.[^\s@]+",
                           "Введите полный адрес почты.", configured=old_address,
                           detail="Локальные копии будут создаваться только для этого ящика.")
    host = inputs.field("ARCHIVE_IMAP_HOST", "Сервер IMAP с TLS",
                        r"[a-zA-Z0-9][a-zA-Z0-9.-]*(?::[1-9][0-9]{0,4})?",
                        "Укажите имя сервера, например imap.example.org или imap.example.org:993.",
                        configured=old_server.removeprefix("imaps://"),
                        detail="Уточните у провайдера адрес сервера входящей почты. По умолчанию порт 993.")
    if ":" not in host:
        host += ":993"
    port = host.rpartition(":")[2]
    if re.fullmatch(r"[0-9]{1,5}", port) and int(port) > 65535:
        inputs.errors.append("ARCHIVE_IMAP_HOST — порт должен быть от 1 до 65535.")
    if host.partition(":")[0].lower().rstrip(".") in ("imap.gmail.com", "imap.googlemail.com"):
        inputs.errors.append("ARCHIVE_IMAP_HOST — укажите сервер второго ящика, отличный от Gmail.")
    server = f"imaps://{host}"
    same = address == old_address and server == old_server
    username = inputs.field("ARCHIVE_IMAP_USERNAME", "Логин IMAP", r"\S+", "Введите логин без пробелов.",
                            configured=old_user if same else address,
                            detail="Обычно это адрес почты. Если провайдер выдал другой логин, введите его.")
    password = inputs.field("ARCHIVE_IMAP_PASSWORD", "Пароль второго ящика", r"""[^'"\\]+""",
                            "Введите пароль одной строкой без кавычек и обратной косой черты.",
                            secret=True, keep=same and username == old_user,
                            detail="Используйте пароль для IMAP, выданный вашим почтовым провайдером.")
    if password != inputs.current.get("ARCHIVE_IMAP_PASSWORD"):
        changes["ARCHIVE_IMAP_PASSWORD"] = password
    return render(address, server, username)


def bitrix_mode(inputs: Inputs, cached: bool) -> str:
    if inputs.ui:
        methods = ("Пропустить", "Входящий вебхук") if cached else ("Пропустить", "Входящий вебхук", "Приложение OAuth")
        mode = inputs.ui.ask("Как подключить Битрикс24?", "[12]" if cached else "[123]",
                             "Введите 1 или 2." if cached else "Введите 1, 2 или 3.", "1", choices=methods,
                             detail="Битрикс24 использует сохранённые токены OAuth. Чтобы сохранить подключение, пропустите шаг."
                             if cached else "Уточните способ подключения у администратора портала. "
                             "Если пропустить шаг, текущие настройки сохранятся.")
        return {"1": "", "2": "webhook", "3": "oauth"}[mode]

    mode = inputs.value("BX24_MODE")
    webhook = inputs.value("BX24_WEBHOOK_URL")
    oauth = any(inputs.value(key) for key in OAUTH_KEYS)
    if not mode:
        if webhook and oauth:
            inputs.errors.append("BX24_MODE — указаны оба способа подключения. Выберите webhook или oauth.")
            return ""
        if webhook:
            mode = "webhook"
        elif oauth:
            mode = "oauth"
    if mode not in ("", "oauth", "webhook"):
        inputs.errors.append("BX24_MODE — выберите webhook или oauth.")
    if mode == "oauth" and cached and any(
        inputs.value(key) != inputs.current.get(key, "") for key in ("BX24_MODE", *OAUTH_KEYS)
    ):
        inputs.errors.append("Битрикс24 использует сохранённые токены OAuth. "
                             "Перед сменой подключения проверьте data/hermes/bitrix24-token.json.")
    return mode


def configure(ui: Wizard | None, *, launch: bool = False) -> tuple[list[str], bool] | None:
    original = ENV.read_text() if ENV.exists() else ""
    current = read_env(original)
    inputs = Inputs(ui, current)
    changes: dict[str, str] = {}
    # init.sh заполняет UID и GID только при создании нового .env.
    if ENV.exists():
        if not current.get("HERMES_UID"):
            changes["HERMES_UID"] = str(os.getuid())
        if not current.get("HERMES_GID"):
            changes["HERMES_GID"] = str(os.getgid())

    for key in ("GATEWAY_ALLOW_ALL_USERS", "TELEGRAM_ALLOW_ALL_USERS"):
        values = (current.get(key, ""), inputs.value(key))
        if any(value.strip().lower() in ("true", "1", "yes", "on") for value in values):
            problem = f"Отключите {key} в .env и окружении. Подробнее в docs/onboarding.md."
            if ui:
                sys.exit(problem)
            inputs.errors.append(problem)

    def credential(key: str, label: str, pattern: str = r"""[^\s'"\\]+""",
                   hint: str = "Введите значение одной строкой без кавычек и пробелов.",
                   *, detail: str = "", keep: bool = True) -> None:
        value = inputs.field(key, label, pattern, hint, secret=True, keep=keep, detail=detail)
        if key == "GMAIL_APP_PASSWORD":
            value = value.replace(" ", "")
        if value != current.get(key, ""):
            changes[key] = value

    original_config = CONFIG.read_bytes().decode() if CONFIG.exists() else None
    source_config = original_config if original_config is not None else (ROOT / "config/hermes-config.yaml").read_text()
    config = telegram_access(ui, source_config, bool(current.get("TELEGRAM_ALLOWED_USERS")))
    if config is None:
        return
    credential("OPENCODE_GO_API_KEY", "Ключ API OpenCode Go",
               detail="Hermes использует OpenCode Go для ответов на сообщения.\n"
                      "Скопируйте ключ из своего аккаунта или запросите его у администратора.\n"
                      "Инструкция   docs/onboarding.md")
    credential("TELEGRAM_BOT_TOKEN", "Токен Telegram-бота от @BotFather",
               r"[1-9][0-9]*:[A-Za-z0-9_-]+", "Вставьте токен целиком, включая цифры и двоеточие в начале.",
               detail="В Telegram откройте @BotFather и отправьте /newbot.\n"
                      "Создайте отдельного бота для Hermes и скопируйте его токен.")
    previous_ids = current.get("TELEGRAM_ALLOWED_USERS", "")
    id_pattern = r"[1-9][0-9]*(?: *, *[1-9][0-9]*)*"
    ids = inputs.field("TELEGRAM_ALLOWED_USERS", "Кто сможет пользоваться ботом?", id_pattern,
                       "Введите числовой ID пользователя, например 123456789.",
                       detail="Введите свой числовой ID в Telegram. Для нескольких человек разделите ID запятыми.\n"
                              "Каждый из них получит доступ к подключённым аккаунтам.")
    ids = ids.replace(" ", "")
    if ids != previous_ids:
        changes["TELEGRAM_ALLOWED_USERS"] = ids

    if ui:
        ui.step = 2
        gmail = ui.yes("Настроить Gmail?", "Hermes сможет искать письма и готовить ответы. Для подключения "
                       "понадобится пароль приложения Google. Если пропустить шаг, настройки не изменятся.",
                       ("Пропустить", "Настроить Gmail"))
    else:
        gmail = any(inputs.value(key) for key in GMAIL_KEYS)
    mail = original_mail = None
    if gmail:
        original_mail = MAIL.read_text() if MAIL.exists() else None
        source = original_mail if original_mail is not None else (ROOT / "config/himalaya/config.example.toml").read_text()
        mail = gmail_config(inputs, source)
        credential("GMAIL_APP_PASSWORD", "Пароль приложения Google", r"(?:[a-zA-Z0-9] *){16}",
                   "Введите 16 символов пароля приложения Google. Пробелы между группами можно оставить.",
                   detail="Создайте пароль приложения для Gmail в аккаунте Google.\n"
                          "Вставьте все 16 символов. Обычный пароль от почты не подходит.")

    if ui:
        archive = ui.yes("Подключить второй ящик для локальных копий?",
                         "Для копирования писем нужен IMAP. Gmail остаётся отдельным аккаунтом.",
                         ("Пропустить", "Настроить второй ящик"))
    else:
        archive = any(os.environ.get(key) for key in ARCHIVE_KEYS)
    archive_mail = original_archive = None
    if archive:
        original_archive = ARCHIVE.read_text() if ARCHIVE.exists() else None
        archive_mail = archive_config(inputs, original_archive or "", changes)

    mode = bitrix_mode(inputs, (HOME / "bitrix24-token.json").exists())
    host = r"(?:[A-Za-z0-9-]+\.)+[A-Za-z0-9-]+(?::[0-9]+)?"
    if mode and mode != current.get("BX24_MODE"):
        changes["BX24_MODE"] = mode
    if mode == "webhook":
        credential("BX24_WEBHOOK_URL", "Адрес входящего вебхука", rf"https://{host}/rest/[0-9]+/[\w-]+/?",
                   "Попросите у администратора адрес вида https://portal.example.com/rest/123/secret/.",
                   detail="Вставьте HTTPS-адрес вебхука целиком, включая секретный ключ.")
    if mode == "oauth":
        domain = inputs.field("BX24_DOMAIN", "Домен портала Битрикс24", host, "Введите только домен без https:// и пути.",
                              detail="Укажите адрес без https://, например company.bitrix24.ru.")
        same_portal = domain == current.get("BX24_DOMAIN")
        if not same_portal:
            changes["BX24_DOMAIN"] = domain
        if not same_portal or not current.get("BX24_OAUTH_SERVER"):
            changes["BX24_OAUTH_SERVER"] = f"https://{domain}"
        if not current.get("BX24_TOKEN_FILE"):
            changes["BX24_TOKEN_FILE"] = "/opt/data/bitrix24-token.json"
        app = f"Битрикс24  /  {domain}\nИспользуйте данные локального приложения OAuth с этого портала."
        credential("BX24_CLIENT_ID", "ID приложения (client_id)", detail=app, keep=same_portal)
        credential("BX24_CLIENT_SECRET", "Секретный ключ приложения (client_secret)", detail=app, keep=same_portal)
        credential("BX24_ACCESS_TOKEN", "Токен доступа (AUTH_ID)", detail=app, keep=same_portal)
        credential("BX24_REFRESH_TOKEN", "Токен обновления (REFRESH_ID)", detail=app, keep=same_portal)

    if inputs.errors:
        hint = "" if ui else "Проверьте переменные окружения или .env. "
        sys.exit(hint + "Файлы не изменены.\n" + "\n".join(inputs.errors))
    if ui:
        ui.step = 3
        summary = [f"Telegram     {ids}"]
        if config != source_config:
            summary.append("Доступ       allowlist для личных сообщений и групп")
        summary.append("Gmail        " + ("обновить настройки" if mail else "без изменений"))
        if archive:
            summary.append("Второй ящик  обновить настройки IMAP")
        summary.append("Битрикс24    " + {"": "без изменений", "webhook": "входящий вебхук", "oauth": "OAuth"}[mode])
        if not ui.yes("Сохранить настройки на этом компьютере?", "\n".join(summary),
                      ("Нет, отменить настройку", "Да, сохранить настройки")):
            return None

    if (ENV.read_text() if ENV.exists() else "") != original:
        sys.exit("Файл .env изменился во время настройки. Запустите мастер ещё раз.")
    if (CONFIG.read_bytes().decode() if CONFIG.exists() else None) != original_config:
        sys.exit("Файл config.yaml изменился во время настройки. Запустите мастер ещё раз.")
    if mail is not None and (MAIL.read_text() if MAIL.exists() else None) != original_mail:
        sys.exit("Настройки Gmail изменились во время настройки. Запустите мастер ещё раз.")
    if archive and (ARCHIVE.read_text() if ARCHIVE.exists() else None) != original_archive:
        sys.exit("Настройки второго ящика изменились. Запустите мастер ещё раз.")
    subprocess.run(["bash", "scripts/init.sh"], cwd=ROOT, check=True, umask=0o077, stdout=subprocess.DEVNULL)
    start = ["docker", "compose", "up", "-d", "--build"]
    if config != source_config:
        save(CONFIG, config, mode=CONFIG.stat().st_mode & 0o777)
        # Compose не отслеживает изменения внутри подключённой папки data/hermes.
        start.append("--force-recreate")
    start.append("gateway")
    if changes:
        save(ENV, update_env(ENV.read_text(), changes))
    ENV.chmod(0o600)
    if mail is not None and mail != original_mail:
        save(MAIL, mail)
    if archive_mail is not None and archive_mail != original_archive:
        save(ARCHIVE, archive_mail)
    if ui:
        ui.step = 4
        launch = ui.yes("Запустить бота в Docker?",
                        "Настройки сохранены. Мастер проверил только формат данных.\n"
                        "Первая сборка может занять несколько минут.",
                        ("Позже, показать команду", "Собрать и запустить"))
    else:
        services = ["Telegram (allowlist)", "OpenCode Go"]
        if gmail:
            services.append("Gmail")
        if archive:
            services.append("второй ящик (IMAP)")
        if mode:
            services.append(f"Битрикс24 ({mode})")
        print("Проверен формат настроек для " + ", ".join(services) + ". Подключения ещё не проверены.")
    return start, launch


def onboard() -> None:
    parser = argparse.ArgumentParser(description="Настройка Hermes для Telegram", allow_abbrev=False)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--plain", action="store_true", help="построчный режим без экранного меню")
    modes.add_argument("--non-interactive", action="store_true", help="проверить и сохранить настройки из окружения и .env")
    parser.add_argument("--start", action="store_true", help="запустить Docker Compose после настройки без диалога")
    args = parser.parse_args()
    if sys.version_info < (3, 9):
        sys.exit("Для настройки Hermes нужен Python версии 3.9 или новее.")
    if args.start and not args.non_interactive:
        parser.error("--start применяется только вместе с --non-interactive.")
    if not args.non_interactive and not sys.stdin.isatty():
        sys.exit("Откройте терминал в папке проекта и выполните python3 scripts/onboard.py.\n"
                 "Для настройки из окружения и .env без вопросов используйте --non-interactive. См. docs/onboarding.md.")
    warnings.simplefilter("error", getpass.GetPassWarning)
    result = configure(None, launch=args.start) if args.non_interactive else run(configure, plain=args.plain)
    if result is None:
        print("Настройка отменена. Файлы остались без изменений.")
        return
    start, launch = result
    print("✓  Настройки сохранены.")
    if launch:
        try:
            if args.non_interactive:
                # Диагностика Compose может содержать значения из .env.
                subprocess.run(start, cwd=ROOT, check=True, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                subprocess.run(start, cwd=ROOT, check=True)
        except (OSError, subprocess.CalledProcessError):
            sys.exit("Не удалось запустить бота. Проверьте, работает ли Docker, и повторите команду\n" + " ".join(start))
    else:
        print("Чтобы запустить бота с новыми настройками, выполните команду\n" + " ".join(start))
    print("После запуска откройте чат с ботом в Telegram, отправьте /status, а затем напишите «Привет!».")


if __name__ == "__main__":
    try:
        onboard()
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nНастройка прервана.")
    except getpass.GetPassWarning:
        sys.exit("Не удалось скрыть ввод. Запустите мастер в отдельном интерактивном терминале.")
    except (OSError, subprocess.CalledProcessError) as error:
        sys.exit(f"Не удалось завершить настройку. {error}")
