"""Read-only Himalaya v3 search and bounded IMAP body fetches for the Gmail skill."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
import json
import re
import shlex
import subprocess
from typing import TypeVar

CONFIG = "/opt/data/.config/himalaya/config.toml"
ALL_MAIL = "[Gmail]/Вся почта"
WORKERS = 4
Envelope = dict[str, object]
T = TypeVar("T")


class MailError(RuntimeError):
    pass


def run_himalaya(*args: str, account: str = "gmail", commands: bytes | None = None) -> bytes:
    try:
        result = subprocess.run(
            ["himalaya", "-c", CONFIG, "--account", account, "--json", *args],
            input=commands, capture_output=True, timeout=120
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MailError(f"Himalaya {args[0]} failed ({type(exc).__name__})") from exc
    if result.returncode:
        # CLI errors can contain private mail data. Report the failure without dumping it.
        detail = result.stderr + result.stdout[:1024]
        if re.search(rb"authenticat|invalid credentials", detail, re.I):
            raise MailError("Gmail authentication failed")
        raise MailError(f"Himalaya {args[0]} failed (exit {result.returncode})")
    return result.stdout


def validate_mailbox(mailbox: str) -> None:
    if any(c in mailbox for c in "\r\n\0"):
        raise MailError("Invalid mailbox")


def search(query: str, mailbox: str = ALL_MAIL) -> dict[str, Envelope]:
    """Deduplicate by UID within one mailbox, following the server's actual page tokens."""
    validate_mailbox(mailbox)
    envelopes: dict[str, Envelope] = {}
    seen: set[str] = set()
    page: list[str] = []
    while True:
        data = json.loads(run_himalaya("envelope", "search", query, "--mailbox", mailbox,
                                       "--page-size", "1000", *page))
        if not isinstance(data, dict) or data.get("errors") or not isinstance(data.get("envelopes"), list):
            raise MailError("Incomplete Gmail search")
        for row in data["envelopes"]:
            if not isinstance(row, dict):
                raise MailError("Invalid Gmail envelope")
            uid = str(row["id"])
            if not re.fullmatch(r"[1-9][0-9]*", uid):
                raise MailError("Expected numeric IMAP UIDs")
            envelopes[uid] = row
        token = data.get("nextPage")
        if not token:
            return envelopes
        if not isinstance(token, str):
            raise MailError("Invalid Gmail page token")
        if token in seen:
            raise MailError("Gmail repeated a page token")
        seen.add(token)
        page = ["--page-token", token]


def batches(envelopes: Mapping[str, Envelope]) -> Iterator[list[str]]:
    """Use server sizes as a memory budget. A large message gets its own request."""
    batch: list[str] = []
    size = 0
    for uid, row in envelopes.items():
        n = row.get("size")
        if not isinstance(n, int) or n <= 0:
            n = 128_000
        if batch and (len(batch) >= 80 or size + n > 8_000_000):
            yield batch
            batch, size = [], 0
        batch.append(uid)
        size += n
    if batch:
        yield batch


def _read(group: list[list[str]], mailbox: str, account: str, parse: Callable[[bytes], T]) -> dict[str, T]:
    # A piped REPL returns one JSON line per request and reuses the authenticated client.
    commands = "".join(
        f"imap fetch {','.join(batch)} --mailbox {shlex.quote(mailbox)} --body\n"
        for batch in group
    )
    lines = run_himalaya("repl", account=account, commands=commands.encode()).splitlines()
    if len(lines) != len(group):
        raise MailError("Incomplete Himalaya session")
    parsed: dict[str, T] = {}
    for batch, line in zip(group, lines):
        data = json.loads(line)
        if not isinstance(data, dict):
            raise MailError("Invalid Himalaya response")
        if data.get("status") != "OK":
            if "authenticat" in str(data.get("error", "")).lower():
                raise MailError("Gmail authentication failed")
            raise MailError("IMAP body fetch failed")
        expected = set(batch)
        messages = data.get("messages")
        if not isinstance(messages, list):
            raise MailError("Invalid IMAP body fetch")
        for msg in messages:
            if not isinstance(msg, dict) or not isinstance(msg.get("body") or "", str):
                raise MailError("Invalid IMAP message")
            uid = str(msg["uid"])
            if uid not in expected:
                raise MailError("Unexpected or duplicate UID in IMAP response")
            expected.remove(uid)
            try:
                raw = base64.b64decode(msg.get("body") or "", validate=True)
            except binascii.Error:
                continue
            if raw:
                parsed[uid] = parse(raw)
    return parsed


def read_many(envelopes: Mapping[str, Envelope], parse: Callable[[bytes], T],
              mailbox: str = ALL_MAIL, *, account: str = "gmail") -> dict[str, T]:
    """Map a local MIME parser over batches. Missing UIDs stay absent from the result."""
    validate_mailbox(mailbox)
    if any(not re.fullmatch(r"[1-9][0-9]*", uid) for uid in envelopes):
        raise MailError("Invalid UID")
    requests = list(batches(envelopes))
    # Spread the work across clients. Cap each buffered REPL transcript at four replies.
    n = max(min(WORKERS, len(requests)), (len(requests) + 3) // 4)
    groups = [requests[i::n] for i in range(n)]
    result: dict[str, T] = {}
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for rows in pool.map(lambda group: _read(group, mailbox, account, parse), groups):
            result.update(rows)
    return result
