"""Save read-only IMAP copies as .eml files in the mounted Hermes home."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import tomllib

from mail_batch import CONFIG, Envelope, MailError, batches, read_many, run_himalaya, validate_mailbox


def request(account: str, *args: str) -> dict:
    response = json.loads(run_himalaya(*args, account=account))
    if not isinstance(response, dict) or response.get("errors") or response.get("status", "OK") != "OK":
        raise MailError("Incomplete Himalaya response")
    return response


def all_mail(account: str) -> str:
    rows = request(account, "mailbox", "list")["mailboxes"]
    names = [row["name"] for row in rows if row.get("role") == "all"]
    if len(names) != 1:
        raise MailError("Cannot identify All Mail. Specify --mailbox explicitly.")
    return names[0]


def destination(root: Path, account: str, mailbox: str | None) -> tuple[Path, str]:
    with open(CONFIG, "rb") as file:
        imap = tomllib.load(file)["accounts"][account]["imap"]
    username = imap["sasl"]["plain"]["username"]
    if not username or username == "you@gmail.com":
        raise MailError("Configure Gmail in the setup wizard before exporting.")
    if mailbox is None:
        mailbox = all_mail(account)
    if not mailbox.strip():
        raise MailError("Empty mailbox")
    validate_mailbox(mailbox)
    validity = request(account, "imap", "select", mailbox)["uidValidity"]
    if not isinstance(validity, int) or validity <= 0:
        raise MailError("Missing IMAP UIDVALIDITY")
    # The wizard can switch the login behind the same account name. UIDs are
    # unique only for one login, mailbox and UIDVALIDITY epoch.
    key = json.dumps([account, imap["server"], username, mailbox, validity])
    return root / hashlib.sha256(key.encode()).hexdigest()[:24], mailbox


def save(path: Path, raw: bytes) -> None:
    # Publish only complete files. A simultaneous export cannot overwrite a copy.
    with tempfile.NamedTemporaryFile(dir=path.parent) as tmp:
        tmp.write(raw)
        tmp.flush()
        os.link(tmp.name, path)


def pending_messages(account: str, mailbox: str, folder: Path, chunk: list[int]) -> tuple[dict[str, Envelope], int]:
    sizes = request(account, "imap", "fetch", ",".join(map(str, chunk)), "--mailbox", mailbox, "--size")
    pending: dict[str, Envelope] = {}
    expected = set(chunk)
    for row in sizes["messages"]:
        uid, size = row["uid"], row["size"]
        if type(uid) is not int or uid not in expected or type(size) is not int or size <= 0:
            raise MailError("Invalid IMAP UID or size")
        expected.remove(uid)
        path = folder / f"{uid}.eml"
        if path.exists():
            if path.is_symlink() or not path.is_file() or path.stat().st_size != size:
                raise MailError(f"Existing copy {uid}.eml conflicts with server. Preserved original.")
        else:
            pending[str(uid)] = row
    skipped = len(chunk) - len(expected) - len(pending)
    return pending, skipped


def export(account: str, mailbox: str | None, root: Path, limit: int | None) -> dict:
    folder, mailbox = destination(root, account, mailbox)
    # A single UID SEARCH snapshots the IDs without shifting page boundaries.
    result = request(account, "imap", "search", "--mailbox", mailbox)
    ids = result["ids"]
    if result["uidMode"] is not True or not isinstance(ids, list) or any(
        type(uid) is not int or uid <= 0 for uid in ids
    ):
        raise MailError("Expected numeric IMAP UIDs")
    ids = sorted(set(ids), reverse=True)[:limit]
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    saved = skipped = 0
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        pending, existing = pending_messages(account, mailbox, folder, chunk)
        skipped += existing
        for batch in batches(pending):
            messages = read_many({uid: pending[uid] for uid in batch}, bytes, mailbox, account=account)
            for uid, raw in messages.items():
                if len(raw) != pending[uid]["size"]:
                    raise MailError(f"Size mismatch for UID {uid}. Incomplete copy discarded.")
                save(folder / f"{uid}.eml", raw)
                saved += 1
    return dict(directory=str(folder), selected=len(ids), saved=saved, skipped=skipped,
                missing=len(ids) - saved - skipped)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", default="gmail", help="Himalaya account name")
    parser.add_argument("--mailbox", help="IMAP mailbox (default: discover All Mail)")
    parser.add_argument("--out", type=Path, default=Path("/opt/data/mail-archive"))
    parser.add_argument("--limit", type=int, help="Only the N highest UIDs, including existing copies")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    try:
        report = export(args.account, args.mailbox, args.out, args.limit)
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
