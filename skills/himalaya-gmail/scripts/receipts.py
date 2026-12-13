"""Rank receipt emails by seller. Keep all raw MIME and receipt identifiers local."""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from email import policy
from email.errors import MessageError
from email.parser import BytesParser
from html.parser import HTMLParser
import json
import re
import sys
import time

from mail_batch import ALL_MAIL, Envelope, MailError, read_many, search

QUERY = "чек OR receipt OR кассовом OR платеже OR ОФД OR ofd"


class VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.lines: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "head"}:
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style", "head"}:
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden and data.strip():
            self.lines.append(data.strip())


def body_text(message) -> str:
    part = message.get_body(preferencelist=("html", "plain"))
    if part is None:
        return ""
    text = part.get_content()
    if part.get_content_type() == "text/html":
        parser = VisibleText()
        parser.feed(text)
        parser.close()
        text = "\n".join(parser.lines)
    text = re.sub(r"[\u200b-\u200f\ufeff\u034f]", "", text)
    return re.sub(r" *\n[ \n]*", "\n", re.sub(r"[^\S\n]+", " ", text)).strip()


# Require evidence in the payment itself. A bare price or an order subject is insufficient.
PAID = re.compile(
    r"\b(?:итого?(?: без НДС)?|сумма(?: платежа)?|amount paid|total paid|total"
    r"|чек за плат[её]ж [^\n]{1,90} на)\b"
    r"[\s:=]*(?:[$€£₽]|USD|EUR|RUB)?\s*([0-9][0-9 .,]*)", re.I
)
RECEIPT = re.compile(
    r"кассовый чек|\bприход\b|\breceipt\b|квитанция|чек за плат[её]ж"
    r"|произвед[её]н плат[её]ж|дата оплаты:\s*\d", re.I
)
REFUND = re.compile(r"возврат\s+(?:прихода|средств|денег)|\brefund(?:ed)?\b|чек коррекции", re.I)
COMPANY = (r"(?:[ОO]{3}|П?АО|ОАО|ЗАО|(?:публичное )?акционерное общество"
           r"|общество с ограниченной ответственностью)")
QUOTES = ' "«»“”„<>'
SELLERS = [
    re.compile(r"(?:получатель|продавец|пользователь)\s*:\s*([^\n]{2,100})", re.I),
    re.compile(r"\breceipt from (.{2,80}?)(?=\s+(?:receipt|\[?#|amount paid)|\n|$)", re.I),
    re.compile(r"^(.{2,50})\. чек за плат[её]ж\b", re.I | re.M),
    re.compile(r"\bчек от (.{2,100}?) (?:за )?\d{1,2}\.\d{1,2}\.\d{4}", re.I),
    re.compile(r"квитанция от (.{2,80}?)(?:\n|$)", re.I),
    re.compile(rf'(?:^|\n|компании )["«]?((?:{COMPANY}|ИП) +[^\n]{{2,90}})(?=\n|$)', re.I),
]


def merchant(subject: str, text: str) -> str:
    content = text + "\n" + subject
    for pattern in SELLERS:
        match = pattern.search(content)
        if not match:
            continue
        name = re.sub(rf"^{COMPANY}\s+", "", match[1].lstrip(' "«'), flags=re.I)
        # A quoted legal name can share a line with a street address or branch number.
        quoted = re.match(r'^["«“<]+(.+)["»”>]', name)
        if quoted:
            name = quoted[1]
        name = name.strip(QUOTES).strip(".")
        if (2 <= len(name) <= 70 and re.search(r"[а-яa-z]", name, re.I)
                and not re.search(r"@|://|\d{6}|\bОФД\b|\bИНН\b|\bул\.|\bадрес\b", name, re.I)):
            return name
    return ""


def field(pattern: str, text: str) -> str:
    match = re.search(rf"\b(?:{pattern})[\s№:#-]*(\d+)\b", text, re.I)
    return match[1] if match else ""


@dataclass(frozen=True)
class Receipt:
    seller: str
    document: tuple[str, ...] = ()
    message_id: str = ""
    tax_id: str = ""


def parse(raw: bytes) -> Receipt | str:
    try:
        message = BytesParser(policy=policy.default).parsebytes(raw)
        subject = str(message.get("Subject") or "")
        text = body_text(message)
    except (MessageError, ValueError, LookupError, TypeError, RecursionError):
        return "unreadable"
    if re.search(r"возврат|refund|отмен[ае]|cancelled", subject, re.I) or REFUND.search(text):
        return "refund_or_cancelled"
    if re.search(r"рассылка|подтвердите|newsletter|промокод|предложение|скидк", subject, re.I):
        return "promotion_or_notice"
    if not RECEIPT.search(text):
        return "no_confirmation"
    if not any(re.search("[1-9]", m[1]) for m in PAID.finditer(text)):
        return "no_amount"
    seller = merchant(subject, text)
    if not seller:
        return "no_seller"

    # Fiscal storage + document number identify a fiscal receipt across different senders.
    fn = field("ФН", text)
    fd = field("ФД|фискальный документ", text)
    number = re.search(r"receipt\s+\[?#([\w-]{4,})", subject + "\n" + text, re.I)
    payment = field("ID платежа|номер транзакции", text)
    document: tuple[str, ...] = ()
    if fn and fd:
        document = ("fiscal", fn, fd)
    elif number:
        document = ("receipt", seller.casefold(), number[1])
    elif payment:
        document = ("payment", seller.casefold(), payment)
    return Receipt(seller, document, str(message.get("Message-ID") or "").strip(), field("ИНН", text))


def expanded_names(results: Mapping[str, Receipt | str]) -> dict[tuple[str, str], str]:
    # A marketplace receipt can list a supplier's tax ID. Never merge by tax ID alone.
    names: dict[tuple[str, str], str] = {}
    for item in results.values():
        if not isinstance(item, Receipt) or len(item.tax_id) not in (10, 12):
            continue
        words = item.seller.split()
        if len(words) >= 3:
            initials = "".join(word[0] for word in words).casefold()
            key = item.tax_id, initials
            if names.setdefault(key, item.seller).casefold() != item.seller.casefold():
                names[key] = ""  # An ambiguous abbreviation stays as written.
    return names


def summarize(envelopes: Mapping[str, Envelope], results: Mapping[str, Receipt | str],
              top: int = 10) -> dict[str, object]:
    counts: Counter[str] = Counter()
    excluded: Counter[str] = Counter()
    sellers: dict[str, str] = {}
    expansions = expanded_names(results)
    seen_docs: set[tuple[str, ...]] = set()
    seen_messages: set[str] = set()
    with_document_id = 0
    for uid in envelopes:
        item = results.get(uid, "missing")
        if not isinstance(item, Receipt):
            excluded[item] += 1
            continue
        duplicate = item.document in seen_docs or item.message_id in seen_messages
        if item.document:
            seen_docs.add(item.document)
        if item.message_id:
            seen_messages.add(item.message_id)
        if duplicate:
            excluded["duplicate"] += 1
            continue
        if item.document:
            with_document_id += 1
        seller = expansions.get((item.tax_id, item.seller.casefold())) or item.seller
        key = seller.casefold().replace("ё", "е")
        sellers.setdefault(key, seller)
        counts[key] += 1
    return {
        "search_matches": len(envelopes), "bodies_fetched": len(results),
        "ranked_receipt_emails": sum(counts.values()), "distinct_merchants": len(counts),
        "with_document_id": with_document_id, "excluded": dict(excluded),
        "top": [{"merchant": sellers[key], "emails": n} for key, n in counts.most_common(top)],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mailbox", default=ALL_MAIL)
    parser.add_argument("--date", help="Himalaya date term such as 2026-03 or 2026-03-01..2026-04-01")
    parser.add_argument("--top", type=int, default=10)
    args = parser.parse_args()
    query = f"({QUERY}) date:{args.date}" if args.date else QUERY
    start = time.monotonic()
    try:
        envelopes = search(query, args.mailbox)
        found = time.monotonic()
        results = read_many(envelopes, parse, args.mailbox)
        report = summarize(envelopes, results, args.top)
    except (MailError, ValueError, KeyError) as exc:
        sys.exit(str(exc) if isinstance(exc, MailError) else "Invalid Himalaya response")
    report.update(search_seconds=round(found - start, 2), total_seconds=round(time.monotonic() - start, 2))
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
