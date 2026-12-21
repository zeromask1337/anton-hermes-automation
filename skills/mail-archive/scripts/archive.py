"""Save .eml files from the dedicated second IMAP account. Never use the default account."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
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


def export(mailbox: str, root: Path, limit: int | None) -> dict:
    folder = destination(root, mailbox)
    # A single UID SEARCH snapshots the IDs without shifting page boundaries.
    result = request("search", "--mailbox", mailbox)
    ids = result["ids"]
    if result["uidMode"] is not True or not isinstance(ids, list) or any(
        type(uid) is not int or uid <= 0 for uid in ids
    ):
        raise MailError("Expected numeric IMAP UIDs")
    ids = sorted(set(ids), reverse=True)[:limit]
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    saved = skipped = 0
    for start in range(0, len(ids), 500):
        pending: dict[int, int] = {}
        for uid, row in fetch(mailbox, ids[start:start + 500], "size").items():
            size = row["size"]
            if type(size) is not int or size <= 0:
                raise MailError("Invalid IMAP message size")
            path = folder / f"{uid}.eml"
            if not path.exists():
                pending[uid] = size
            elif path.is_symlink() or not path.is_file() or path.stat().st_size != size:
                raise MailError(f"Existing copy {uid}.eml conflicts with server. Preserved original.")
            else:
                skipped += 1
        for batch in batches(pending):
            for uid, row in fetch(mailbox, batch, "body").items():
                raw = base64.b64decode(row["body"], validate=True)
                if len(raw) != pending[uid]:
                    raise MailError(f"Size mismatch for UID {uid}. Incomplete copy discarded.")
                save(folder / f"{uid}.eml", raw)
                saved += 1
    return dict(directory=str(folder), selected=len(ids), saved=saved, skipped=skipped,
                missing=len(ids) - saved - skipped)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mailbox", default="INBOX", help="Second account folder (default: INBOX)")
    parser.add_argument("--out", type=Path, default=Path("/opt/data/mail-archive"))
    parser.add_argument("--limit", type=int, help="Only the N highest UIDs, including existing copies")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    try:
        report = export(args.mailbox, args.out, args.limit)
    except MailError as exc:
        sys.exit(str(exc))
    except OSError as exc:
        sys.exit(f"Archive file error ({exc.strerror})")
    except (ValueError, KeyError, TypeError, AttributeError):
        sys.exit("Invalid Himalaya configuration or response")
    print(json.dumps(report))
    if report["missing"]:
        sys.exit("Some messages could not be copied. Rerun to retry.")


if __name__ == "__main__":
    main()
