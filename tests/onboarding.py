"""Drive the real wizard through a terminal in a disposable copy of the public templates."""

import errno
import fcntl
import os
from pathlib import Path
import pty
from select import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import tomllib

ROOT = Path(__file__).resolve().parents[1]
KEY = "test-$literal#key"
BOT = "123456:fake-bot-secret"
WEBHOOK = "https://example.test/rest/123/fake-webhook/"
PASSWORD = "abcd efgh ijkl mnop"


def wizard(root: Path, *answers: str, status: int = 0, screen: bool = False,
           size: tuple[int, int] = (24, 80)) -> str:
    # Wait for each prompt so getpass has disabled echo before writing credentials.
    reader, terminal = pty.openpty()
    fcntl.ioctl(terminal, termios.TIOCSWINSZ, struct.pack("HHHH", *size, 0, 0))
    with subprocess.Popen(
        [sys.executable, root / "scripts/onboard.py"], stdin=terminal, stdout=terminal,
        stderr=terminal, start_new_session=True, cwd=root.parent,
        env={**os.environ, "PATH": f"{root}:{os.environ['PATH']}", "TERM": "xterm-256color" if screen else "dumb"},
    ) as process:
        os.close(terminal)
        output = b""
        sent = 0
        try:
            while True:
                assert select([reader], [], [], 5)[0], output
                try:
                    chunk = os.read(reader, 4096)
                except OSError as error:
                    if error.errno == errno.EIO:  # Linux closes the terminal on exit.
                        break
                    raise
                if not chunk:
                    break
                output += chunk
                if screen:
                    assert b" > " not in output, f"Unexpected plain prompt at {size}"
                if screen and not sent and b"Ctrl+U" in output:
                    # The screen owns the terminal until the wizard exits. Send raw keystrokes.
                    os.write(reader, "".join(answers).encode())
                    sent = len(answers)
                elif not screen and output.endswith(b" > "):
                    assert sent < len(answers), output
                    os.write(reader, (answers[sent] + "\n").encode())
                    sent += 1
            assert process.wait(timeout=5) == status and sent == len(answers), output
        finally:
            os.close(reader)
            if process.poll() is None:
                process.kill()
    text = output.decode()
    for secret in (KEY, BOT, WEBHOOK, PASSWORD, PASSWORD.replace(" ", ""), "fake-oauth", "fake-archive"):
        assert secret not in text, "Wizard echoed a secret"
    return text


with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    for name in ("config", "skills", "scripts"):
        shutil.copytree(ROOT / name, root / name)
    shutil.copy(ROOT / ".env.example", root)
    docker = root / "docker"
    docker.write_text('#!/bin/sh\necho "$@" > docker-call\n')
    docker.chmod(0o700)
    env = root / ".env"
    home = root / "data/hermes"
    mail = home / ".config/himalaya/config.toml"

    result = wizard(root, KEY, "\x1b", screen=True, status=1)
    assert "Настройка прервана" in result and "•" in result and not env.exists()
    result = wizard(root, KEY, "\rwrong\r\x1b", screen=True, size=(10, 52), status=1)
    assert "Вставьте токен" in result and not env.exists()
    down = "\x1bOB"  # xterm application cursor mode
    result = wizard(root, KEY, "\r", BOT, "\r123x\x7f\r", down, "\rname@example.com\rАлёна\r",
                    PASSWORD, "\r\r", down, "\r", WEBHOOK, "\r", down, "\r\r", screen=True, size=(15, 103))
    assert "Шаг 1 из 4" in result and "❯" in result
    assert "Настройки сохранены" in result and not (root / "docker-call").exists()
    assert "TELEGRAM_ALLOWED_USERS=123\n" in env.read_text() and "BX24_MODE=webhook" in env.read_text()
    assert tomllib.loads(mail.read_text())["accounts"]["gmail"]["display-name"] == "Алёна"
    env.unlink()
    shutil.rmtree(root / "data")

    result = wizard(root, KEY, BOT, "123", "Нет", "", "", "")
    assert "Настройка Hermes" in result and "Настройка отменена" in result
    assert not env.exists() and not home.exists()

    result = wizard(root, "", KEY, "invalid", BOT, "*", "123, 456", "", "", "", "может быть", "Да", "н")
    assert "Введите числовой ID" in result and "docker compose up" in result
    assert "Введите «да» или «нет»" in result and "Настройки сохранены" in result
    assert not (root / "docker-call").exists()
    assert env.stat().st_mode & 0o777 == 0o600
    initial = env.read_text()
    assert f"OPENCODE_GO_API_KEY='{KEY}'" in initial
    assert f"TELEGRAM_BOT_TOKEN={BOT}" in initial and "TELEGRAM_ALLOWED_USERS=123,456\n" in initial
    assert (home / "skills/meeting-transcripts/SKILL.md").exists()
    assert mail.read_bytes() == (root / "config/himalaya/config.example.toml").read_bytes()

    extra = '# keep this\nEXTRA="$(touch should-never-run)"\n'
    env.write_text(initial + extra)
    mail.write_text(mail.read_text() + '\n[accounts.work]\nemail = "work@example.com"\n')
    result = wizard(root, "", "", "", "Д", "bad", "user@example.com", 'Пётр "Тест"', PASSWORD, "",
                    "2", "http://bad", WEBHOOK, "да", "ДА")
    assert "Введите адрес целиком" in result and "Адрес входящего вебхука" in result
    assert (root / "docker-call").read_text().strip() == "compose up -d --build gateway"
    assert not (root / "should-never-run").exists()
    assert extra in env.read_text() and "GMAIL_APP_PASSWORD=abcdefghijklmnop" in env.read_text()
    assert f"BX24_WEBHOOK_URL={WEBHOOK}" in env.read_text() and "BX24_MODE=webhook" in env.read_text()
    accounts = tomllib.loads(mail.read_text())["accounts"]
    gmail = accounts["gmail"]
    assert accounts["work"]["email"] == "work@example.com" and gmail["display-name"] == 'Пётр "Тест"'
    assert gmail["email"] == "user@example.com"
    for protocol in ("imap", "smtp"):
        assert gmail[protocol]["sasl"]["plain"]["username"] == gmail["email"]

    before = (env.read_bytes(), mail.read_bytes())
    result = wizard(root, "", "", "", "", "", "", "yes", "n")
    assert "Enter — оставить 123,456" in result
    assert (env.read_bytes(), mail.read_bytes()) == before

    # Existing Telegram IDs and DM policy do not imply that groups use the same policy.
    config = home / "config.yaml"
    expected = config.read_text().replace("group_policy: allowlist", 'group_policy: "allowlist"  # группы')
    existing = expected.replace('group_policy: "allowlist"', 'group_policy: "open"')
    config.write_text(existing)
    result = wizard(root, "нет")
    assert "group_policy" in result and "open" in result and "ID уже" in result
    assert config.read_text() == existing
    # An unrelated platform's allowlist must not mask the Telegram setting.
    other = "  other:\n    extra:\n      group_policy: allowlist\n"
    existing = existing.replace("platforms:\n", "platforms:\n" + other)
    config.write_text(existing)
    wizard(root, "да", "", "", "", "", "", "", "нет")
    assert config.read_text() == existing and env.read_bytes() == before[0]
    result = wizard(root, "да", "", "", "", "", "", "", "да", "нет")
    assert config.read_text() == existing.replace('group_policy: "open"', 'group_policy: "allowlist"')
    assert "docker compose up -d --build --force-recreate gateway" in result
    assert env.read_bytes() == before[0] and "Настройки сохранены" in result

    wizard(root, "", "", "987", "", "", "3", "portal.example.com", "fake-oauth-id", "fake-oauth-secret",
           "fake-oauth-access", "fake-oauth-refresh", "y", "")
    settings = env.read_text()
    assert "BX24_MODE=oauth" in settings and "BX24_OAUTH_SERVER=https://portal.example.com" in settings
    assert "BX24_TOKEN_FILE=/opt/data/bitrix24-token.json" in settings
    assert "BX24_REFRESH_TOKEN=fake-oauth-refresh" in settings and "TELEGRAM_ALLOWED_USERS=987\n" in settings
    tokens = home / "bitrix24-token.json"
    tokens.write_text('{"refresh_token":"fake-oauth-rotated"}')
    docker.write_text("#!/bin/sh\nexit 1\n")
    result = wizard(root, "", "", "", "", "", "3", "", "y", "y", status=1)
    assert "сохранённые токены OAuth" in result and "Не удалось запустить бота" in result
    assert "docker compose up -d --build gateway" in result
    assert env.read_text() == settings and "fake-oauth-rotated" in tokens.read_text()
    result = wizard(root, "", "", "", "", "да", "second@example.org", "mail.example.org", "",
                    "fake-archive $secret#1", "", "да", "нет")
    assert "Второй ящик" in result and mail.read_bytes() == before[1]
    archive = mail.with_name("archive.toml")
    assert archive.stat().st_mode & 0o777 == 0o600 and "fake-archive" not in archive.read_text()
    account = tomllib.loads(archive.read_text())["accounts"]["archive"]
    assert account["imap"]["server"] == "imaps://mail.example.org:993"
    assert account["imap"]["sasl"]["plain"]["username"] == "second@example.org"
    assert "ARCHIVE_IMAP_PASSWORD='fake-archive $secret#1'" in env.read_text()
    env.write_text(settings + "GATEWAY_ALLOW_ALL_USERS=true\n")
    assert "GATEWAY_ALLOW_ALL_USERS" in wizard(root, status=1)
    print("PASS  interactive setup, cancellation, hidden input, optional accounts and reconfiguration")
