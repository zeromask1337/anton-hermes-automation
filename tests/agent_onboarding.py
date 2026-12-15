"""Run agent setup without a TTY, a Docker socket or any host credentials."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[1]
ACCESS = {
    "OPENCODE_GO_API_KEY": "test-key-$literal#private",
    "TELEGRAM_BOT_TOKEN": "123456:fake-telegram-secret",
    "TELEGRAM_ALLOWED_USERS": "809124, 907513",
}
GMAIL = {
    "GMAIL_ADDRESS": "agent@example.com",
    "GMAIL_DISPLAY_NAME": 'Антон "Тест"',
    "GMAIL_APP_PASSWORD": "abcd efgh ijkl mnop",
}
WEBHOOK = "https://portal.example.org/rest/123/fake-webhook-secret/"
OAUTH = {
    "BX24_MODE": "oauth", "BX24_DOMAIN": "portal.example.org",
    "BX24_CLIENT_ID": "local.fake-client", "BX24_CLIENT_SECRET": "fake-secret",
    "BX24_ACCESS_TOKEN": "fake-access", "BX24_REFRESH_TOKEN": "fake-refresh",
}


def run(root: Path, values: dict[str, str], *, start: bool = False, succeeds: bool = True) -> str:
    args = [sys.executable, str(root / "scripts/onboard.py"), "--non-interactive"]
    if start:
        args.append("--start")
    result = subprocess.run(args, cwd=root.parent, stdin=subprocess.DEVNULL, capture_output=True,
                            env={"PATH": f"{root}:{os.environ['PATH']}", **values},
                            text=True, timeout=10, start_new_session=True)
    output = result.stdout + result.stderr
    for private in [*ACCESS.values(), *GMAIL.values(), WEBHOOK, "809124", "abcdefghijklmnop",
                    "fake-", "invalid-key", "private-override", "rotated-token"]:
        assert private not in output, "Non-interactive output revealed a supplied value"
    assert result.returncode == (0 if succeeds else 1), output
    assert "Traceback" not in output and " > " not in output
    return output


with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    for name in ("config", "skills", "scripts"):
        shutil.copytree(ROOT / name, root / name)
    shutil.copy(ROOT / ".env.example", root)
    env = root / ".env"
    home = root / "data/hermes"
    config = home / "config.yaml"
    mail = home / ".config/himalaya/config.toml"
    docker = root / "docker"
    docker.write_text('#!/bin/sh\necho "$@" > docker-call\n')
    docker.chmod(0o700)

    missing = run(root, {}, start=True, succeeds=False)
    assert all(key in missing for key in ACCESS)
    malformed = run(root, {"OPENCODE_GO_API_KEY": "invalid-key with spaces",
                            "TELEGRAM_BOT_TOKEN": "fake-malformed", "TELEGRAM_ALLOWED_USERS": "*",
                            "GMAIL_APP_PASSWORD": "fake-password", "BX24_MODE": "oauth"}, succeeds=False)
    assert all(key in malformed for key in (*ACCESS, *GMAIL, *OAUTH) if key != "BX24_MODE")
    assert "BX24_WEBHOOK_URL" in run(root, {**ACCESS, "BX24_MODE": "webhook"}, succeeds=False)
    assert "BX24_MODE" in run(root, {**ACCESS, "BX24_MODE": "unknown"}, succeeds=False)
    mixed = {**ACCESS, "BX24_WEBHOOK_URL": WEBHOOK, "BX24_DOMAIN": OAUTH["BX24_DOMAIN"]}
    assert "BX24_MODE" in run(root, mixed, succeeds=False)
    assert "TELEGRAM_ALLOW_ALL_USERS" in run(root, {**ACCESS, "TELEGRAM_ALLOW_ALL_USERS": "true"}, succeeds=False)
    assert not any((root / name).exists() for name in (".env", "data", "meetings", "docker-call"))

    output = run(root, ACCESS)
    assert "docker compose up" in output and not (root / "docker-call").exists()
    assert "Telegram (allowlist)" in output and "Gmail" not in output and "Битрикс24" not in output
    assert env.stat().st_mode & 0o777 == 0o600
    assert "TELEGRAM_ALLOWED_USERS=809124,907513\n" in env.read_text()
    assert f"OPENCODE_GO_API_KEY='{ACCESS['OPENCODE_GO_API_KEY']}'" in env.read_text()
    assert config.read_bytes() == (root / "config/hermes-config.yaml").read_bytes()
    assert (home / "skills/meeting-transcripts/SKILL.md").exists()
    assert mail.read_bytes() == (root / "config/himalaya/config.example.toml").read_bytes()

    extra = '# keep me\nOTHER="$(touch should-never-run)"\n'
    env.write_text(env.read_text() + extra)
    config.write_text(config.read_text().replace("group_policy: allowlist", "group_policy: open  # local"))
    mail.write_text(mail.read_text() + '\n[accounts.work]\nemail = "work@example.com"\n')
    before = (env.read_bytes(), config.read_bytes(), mail.read_bytes())
    run(root, {**GMAIL, "BX24_WEBHOOK_URL": "http://fake-invalid"}, start=True, succeeds=False)
    assert (env.read_bytes(), config.read_bytes(), mail.read_bytes()) == before
    assert not (root / "docker-call").exists()

    run(root, {**GMAIL, "BX24_WEBHOOK_URL": WEBHOOK, "OPENCODE_GO_API_KEY": "private-override"}, start=True)
    assert (root / "docker-call").read_text().strip() == "compose up -d --build --force-recreate gateway"
    assert "group_policy: allowlist  # local" in config.read_text()
    assert extra in env.read_text() and not (root / "should-never-run").exists()
    assert "OPENCODE_GO_API_KEY=private-override" in env.read_text()
    assert "GMAIL_APP_PASSWORD=abcdefghijklmnop" in env.read_text()
    assert "BX24_MODE=webhook" in env.read_text() and WEBHOOK in env.read_text()
    accounts = tomllib.loads(mail.read_text())["accounts"]
    assert accounts["gmail"]["display-name"] == GMAIL["GMAIL_DISPLAY_NAME"]
    assert accounts["work"]["email"] == "work@example.com"
    for protocol in ("imap", "smtp"):
        assert accounts["gmail"][protocol]["sasl"]["plain"]["username"] == GMAIL["GMAIL_ADDRESS"]

    run(root, OAUTH)
    assert "BX24_OAUTH_SERVER=https://portal.example.org" in env.read_text()
    assert "BX24_REFRESH_TOKEN=fake-refresh" in env.read_text()
    assert "BX24_TOKEN_FILE=/opt/data/bitrix24-token.json" in env.read_text()
    assert "BX24_CLIENT_SECRET" in run(root, {"BX24_DOMAIN": "other.example.org"}, succeeds=False)
    tokens = home / "bitrix24-token.json"
    tokens.write_text('{"refresh_token":"rotated-token"}')
    before = (env.read_bytes(), config.read_bytes(), mail.read_bytes(), tokens.read_bytes())
    summary = run(root, {})
    assert "Gmail" in summary and "Битрикс24 (oauth)" in summary
    assert "токены OAuth" in run(root, {"BX24_DOMAIN": "other.example.org"}, succeeds=False)
    docker.write_text('#!/bin/sh\necho "$OPENCODE_GO_API_KEY" >&2\nexit 1\n')
    assert "Не удалось запустить" in run(root, {"OPENCODE_GO_API_KEY": "private-override"}, start=True, succeeds=False)
    assert (env.read_bytes(), config.read_bytes(), mail.read_bytes(), tokens.read_bytes()) == before

    # A credentials provider can supply a partial .env before init.sh seeds any files.
    shutil.rmtree(root / "data")
    env.write_text("HERMES_UID=15555\n" + "".join(f"{key}='{value}'\n" for key, value in ACCESS.items()))
    run(root, {})
    assert "HERMES_UID=15555\n" in env.read_text() and f"HERMES_GID={os.getgid()}\n" in env.read_text()
    assert env.stat().st_mode & 0o777 == 0o600 and config.is_file()
    env.write_text(env.read_text() + "".join(f"{key}='{value}'\n" for key, value in GMAIL.items()))
    run(root, {})
    assert tomllib.loads(mail.read_text())["accounts"]["gmail"]["email"] == GMAIL["GMAIL_ADDRESS"]
    run(root, {"GMAIL_ADDRESS": "new@example.com", "GMAIL_DISPLAY_NAME": "Новое имя"})
    run(root, {})
    updated = tomllib.loads(mail.read_text())["accounts"]["gmail"]
    assert updated["email"] == "new@example.com" and updated["display-name"] == "Новое имя"
    print("PASS  non-interactive onboarding, validation, reruns, safe output and opt-in launch")
