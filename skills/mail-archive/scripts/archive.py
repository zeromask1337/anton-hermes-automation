"""Save .eml files from the dedicated second IMAP account. Never use the default account."""

import argparse
import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import tomllib
from urllib.parse import urlsplit

CONFIG = Path("/opt/data/.config/himalaya/archive.toml")


class MailError(RuntimeError):
    pass


def request(*args: str) -> dict:
    try:
        result = subprocess.run(
            ["himalaya", "-c", str(CONFIG), "--account", "archive", "--json", "imap", *args],
            capture_output=True, timeout=120, stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        raise MailError("Archive IMAP request timed out") from None
    # Neither the raw server error nor the message body belongs in logs.
    if result.returncode:
        raise MailError(f"Archive IMAP {args[0]} failed. Check the second account's settings.")
    response = json.loads(result.stdout)
    if not isinstance(response, dict) or response.get("errors") or response.get("status") != "OK":
        raise MailError("Incomplete IMAP response")
    return response


def destination(root: Path, mailbox: str) -> Path:
    if not CONFIG.is_file():
        raise MailError("Configure the second IMAP account in the setup wizard before exporting.")
    with CONFIG.open("rb") as file:
        accounts = tomllib.load(file)["accounts"]
    if set(accounts) != {"archive"}:
        raise MailError("Expected only the dedicated archive account in archive.toml")
    imap = accounts["archive"]["imap"]
    host = urlsplit(imap["server"]).hostname
    if not host or host.rstrip(".") in ("imap.gmail.com", "imap.googlemail.com"):
        raise MailError("Expected the second account's IMAP server, not Gmail")
    username = imap["sasl"]["plain"]["username"]
    if not username or not mailbox.strip() or any(c in mailbox for c in "\r\n\0"):
        raise MailError("Invalid archive account or mailbox")
    validity = request("select", mailbox)["uidValidity"]
    if not isinstance(validity, int) or validity <= 0:
        raise MailError("Missing IMAP UIDVALIDITY")
    key = json.dumps([imap["server"], username, mailbox, validity])
    return root / hashlib.sha256(key.encode()).hexdigest()[:24]


def save(path: Path, raw: bytes) -> None:
    # Publish only complete files. A simultaneous export cannot overwrite a copy.
    with tempfile.NamedTemporaryFile(dir=path.parent) as tmp:
        tmp.write(raw)
        tmp.flush()
        os.link(tmp.name, path)


def fetch(mailbox: str, ids: list[int], field: str) -> dict[int, dict]:
    result = request("fetch", ",".join(map(str, ids)), "--mailbox", mailbox, "--" + field)
    rows = {}
    expected = set(ids)
    for row in result["messages"]:
        uid = row["uid"]
        if type(uid) is not int or uid not in expected:
            raise MailError("Unexpected or duplicate IMAP UID")
        expected.remove(uid)
        rows[uid] = row
    return rows


def batches(pending: dict[int, int]):
    # Keep body downloads bounded even for messages with large attachments.
    batch: list[int] = []
    size = 0
    for uid, length in pending.items():
        if batch and (len(batch) >= 80 or size + length > 8_000_000):
            yield batch
            batch, size = [], 0
        batch.append(uid)
        size += length
    if batch:
        yield batch


def export(mailbox: str, folder: Path, limit: int | None, sizes: dict[int, int]) -> dict:
    # A single UID SEARCH snapshots the IDs without shifting page boundaries.
    result = request("search", "--mailbox", mailbox)
    ids = result["ids"]
    if result["uidMode"] is not True or not isinstance(ids, list) or any(
        type(uid) is not int or uid <= 0 for uid in ids
    ):
        raise MailError("Expected numeric IMAP UIDs")
    ids = sorted(set(ids), reverse=True)[:limit]
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    saved = skipped = conflicts = 0
    for start in range(0, len(ids), 500):
        pending: dict[int, int] = {}
        chunk = ids[start:start + 500]
        # IMAP sizes are immutable within one folder and UIDVALIDITY epoch.
        unknown = [uid for uid in chunk if uid not in sizes]
        if unknown:
            for uid, row in fetch(mailbox, unknown, "size").items():
                size = row["size"]
                if type(size) is not int or size <= 0:
                    raise MailError("Invalid IMAP message size")
                sizes[uid] = size
        for uid in chunk:
            if uid not in sizes:
                continue
            size = sizes[uid]
            path = folder / f"{uid}.eml"
            if not path.exists():
                pending[uid] = size
            elif path.is_symlink() or not path.is_file() or path.stat().st_size != size:
                conflicts += 1
            else:
                skipped += 1
        for batch in batches(pending):
            for uid, row in fetch(mailbox, batch, "body").items():
                raw = base64.b64decode(row["body"], validate=True)
                if len(raw) != pending[uid]:
                    del sizes[uid]  # Refresh metadata on the next pass.
                    continue
                save(folder / f"{uid}.eml", raw)
                saved += 1
    return dict(directory=str(folder), selected=len(ids), saved=saved, skipped=skipped,
                conflicts=conflicts, missing=len(ids) - saved - skipped - conflicts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mailbox", default="INBOX", help="Second account folder (default: INBOX)")
    parser.add_argument("--out", type=Path, default=Path("/opt/data/mail-archive"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--limit", type=int, help="Only the N highest UIDs, including existing copies")
    mode.add_argument("--interval", type=int, help="Repeat after this many seconds, including after errors")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if args.interval is not None and args.interval <= 0:
        parser.error("--interval must be positive")

    previous = None
    sizes: dict[int, int] = {}
    while True:
        error = None
        try:
            args.out.mkdir(mode=0o700, parents=True, exist_ok=True)
            # A manual run and the worker may share the same host directory.
            with (args.out / ".archive.lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise MailError("Another archive export is running") from None
                folder = destination(args.out, args.mailbox)
                if folder != previous:
                    sizes.clear()
                    previous = folder
                report = export(args.mailbox, folder, args.limit, sizes)
            print(json.dumps(report), flush=True)
            if report["conflicts"]:
                error = "Existing copies have conflicts. Preserved local files."
            elif report["missing"]:
                error = "Some messages could not be copied."
        except MailError as exc:
            error = str(exc)
        except OSError as exc:
            error = f"Archive file error ({exc.strerror})"
        except (ValueError, KeyError, TypeError, AttributeError):
            error = "Invalid Himalaya configuration or response"

        if args.interval is None:
            if error:
                sys.exit(error)
            return
        if error:
            print(f"{error} Retrying in {args.interval} seconds.", file=sys.stderr, flush=True)
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
