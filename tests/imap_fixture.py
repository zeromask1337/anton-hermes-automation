"""A read-only loopback mailbox for exercising the installed Himalaya executable."""

from contextlib import contextmanager
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path
import re
from socketserver import StreamRequestHandler, ThreadingTCPServer
from threading import Barrier, Thread

# IMAP modified UTF-7 form of [Gmail]/Вся почта.
ARCHIVE = '"[Gmail]/&BBIEQQRP- &BD8EPgRHBEIEMA-"'


def receipt(uid: int) -> bytes:
    msg = EmailMessage(policy=SMTP)
    msg["Message-ID"] = f"<{uid}@example.test>"
    msg["Subject"] = "Скидки" if uid == 14 else "Чек + подарок"
    if uid <= 3:
        fd = 77 if uid < 3 else 78
        msg.set_content(f"""<html><body><p>Кассовый чек / Приход</p>
            <p>АО «Пример» ул. Зелёная 10</p><span>ИТОГО</span><b>1&nbsp;200,00 ₽</b>
            <p>ФН № 1234567890123456</p><p>ФД: {fd}</p></body></html>""", subtype="html")
    elif uid <= 7:
        seller = {5: "Альфа Бета Весна", 7: "Другое имя"}.get(uid, "АБВ")
        tax_id = "2222222222" if uid == 6 else "1111111111"
        msg.set_content(f"ООО «{seller}»\nИНН {tax_id}\nПриход\nИтого 3,50")
    elif uid <= 9:
        msg.set_content("Дата оплаты: 31.03.2026\nПолучатель: ООО «Свет»\nСумма платежа: 77 руб.\nID платежа: 88123")
    elif uid <= 11:
        msg.set_content("Receipt from Example, Inc. Receipt #123-456\nAmount paid\n$19.00")
    elif uid == 12:
        msg.set_content("Receipt attached")
        msg.add_attachment("Receipt from Example #12345\nAmount paid: $500", filename="receipt.txt")
        msg.set_boundary("fixture-boundary")
    else:
        msg.set_content({
            13: "Возврат прихода\nООО «Магазин»\nИтого 60,00",
            14: "Кассовый чек\nООО «Магазин»\nИтого 50",
            15: "Кассовый чек\nООО «Магазин»\nИтого 0.00",
            16: "Кассовый чек\nИтого 70",
            17: "Ваш счёт\nООО «Магазин»\nИтого 50",
        }.get(uid, f"Receipt from Market Receipt #{uid}-2026\nAmount paid: $17"))
    return msg.as_bytes()


class Mailbox(ThreadingTCPServer):
    def __init__(self, count: int, failure: str, message_size: int):
        super().__init__(("127.0.0.1", 0), Handler)
        self.count = count
        self.connections = 0
        self.failure = failure
        self.message_size = message_size
        self.searches: list[str] = []
        self.reads: list[list[int]] = []
        self.sessions: set[int] = set()
        self.selections: list[str] = []
        self.unexpected: list[str] = []
        self.concurrent = Barrier(4, timeout=10) if count > 1000 else None


class Handler(StreamRequestHandler):
    server: Mailbox

    def send(self, line: str):
        self.wfile.write((line + "\r\n").encode())

    def handle(self):
        self.server.connections += 1
        caps = "IMAP4rev1 AUTH=PLAIN SASL-IR"
        self.send(f"* OK [CAPABILITY {caps}] ready")
        db = self.server
        first = True
        while raw := self.rfile.readline():
            tag, cmd = raw.decode().rstrip().split(" ", 1)
            while literal := re.search(r"\{(\d+)\}$", cmd):
                self.send("+ continue")
                cmd = cmd[:literal.start()] + self.rfile.read(int(literal[1])).decode()
                cmd += self.rfile.readline().decode().rstrip()
            if cmd.startswith("AUTHENTICATE PLAIN "):
                pass
            elif cmd == "CAPABILITY":
                self.send("* CAPABILITY " + caps)
            elif cmd.startswith("SELECT "):
                db.selections.append(cmd[7:])
                self.send("* FLAGS (\\Seen)")
                self.send(f"* {db.count} EXISTS")
                self.send("* 0 RECENT")
                self.send("* OK [UIDVALIDITY 12] UIDs")
                self.send(f"* OK [UIDNEXT {db.count + 1}] next")
            elif cmd.startswith("UID SEARCH "):
                db.searches.append(cmd)
                if db.failure == "search":
                    self.send(tag + " NO search unavailable")
                    continue
                self.send("* SEARCH " + " ".join(map(str, range(1, db.count + 1))))
            elif match := re.fullmatch(r"(?:UID )?FETCH ([0-9,:]+) (.+)", cmd):
                uids = []
                for item in match[1].split(","):
                    ends = item.split(":")
                    uids.extend(range(int(ends[0]), int(ends[-1]) + 1))
                if "BODY[" in match[2] or "RFC822 " in match[2]:
                    db.unexpected.append(cmd)
                    self.send(tag + " BAD fetch changes read state")
                    continue
                if cmd.startswith("UID FETCH ") and "BODY.PEEK[]" in match[2]:
                    if first and db.concurrent:
                        db.concurrent.wait()
                    first = False
                    db.sessions.add(self.client_address[1])
                    db.reads.append(uids)
                    if db.failure == "fetch":
                        self.send(tag + " NO cannot fetch")
                        continue
                    for uid in reversed(uids):
                        if uid == db.count and db.failure == "missing":
                            continue
                        if db.failure == "wrong-uid":
                            uid += db.count
                        body = receipt(uid)
                        self.send(f"* {uid} FETCH (UID {uid} BODY[] {{{len(body)}}}")
                        self.wfile.write(body + b")\r\n")
                elif "ENVELOPE" in match[2]:
                    for uid in uids:
                        self.send(f'* {uid} FETCH (UID {uid} ENVELOPE ("Sat, 1 Jan 2022 00:00:00 +0000" '
                                  f'"Order {uid}" NIL NIL NIL NIL NIL NIL NIL "<{uid}@example.test>") '
                                  f'FLAGS () RFC822.SIZE {db.message_size} INTERNALDATE "01-Jan-2022 00:00:00 +0000")')
                elif "RFC822.SIZE" in match[2]:
                    for uid in uids:
                        size = len(receipt(uid)) + int(db.failure == "wrong-size")
                        self.send(f"* {uid} FETCH (UID {uid} RFC822.SIZE {size})")
                else:
                    db.unexpected.append(cmd)
            elif cmd == "LOGOUT":
                self.send("* BYE logout")
                return
            else:
                db.unexpected.append(cmd)
                self.send(tag + " BAD read-only fixture")
                continue
            self.send(tag + " OK done")


@contextmanager
def mailbox(count: int, failure: str = "", *, message_size: int = 500, archive: bool = False):
    with Mailbox(count, failure, message_size) as server:
        path = Path("/opt/data/.config/himalaya") / ("archive.toml" if archive else "config.toml")
        account = "archive" if archive else "gmail"
        password = 'command = "printenv ARCHIVE_IMAP_PASSWORD"' if archive else 'raw = "dummy"'
        path.write_text(f"""[accounts.{account}]
default = {"false" if archive else "true"}
email = "{account}@example.test"
imap.server = "imap://127.0.0.1:{server.server_address[1]}"
imap.sasl.plain.username = "{account}"
imap.sasl.plain.password.{password}
""")
        Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        try:
            yield server
            assert not server.unexpected, server.unexpected
        finally:
            server.shutdown()
