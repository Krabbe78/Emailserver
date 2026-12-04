"""Erstellt Antworten/neue Mails als Entwurf für den Postausgang (Freigabe nötig)."""
from __future__ import annotations

import email.utils
import re
from email.message import EmailMessage
from email.headerregistry import Address

from .config import Account

EMAIL_RE = re.compile(r"^[^@\s<>\"',;]+@[^@\s<>\"',;]+\.[^@\s<>\"',;]+$")


class ComposeError(ValueError):
    pass


def validate_addrs(addrs: list[str], field: str) -> list[str]:
    out = []
    for a in addrs or []:
        name, addr = email.utils.parseaddr(a)
        if not addr or not EMAIL_RE.match(addr) or "\n" in a or "\r" in a:
            raise ComposeError(f"Ungültige Adresse in '{field}': {a!r}")
        out.append(email.utils.formataddr((name, addr)) if name else addr)
    return out


def choose_from(acc: Account, original: dict | None, requested: str | None) -> str:
    """Absender wählen: explizit gewünscht > Adresse, an die die Mail ging > Hauptadresse."""
    if requested:
        if requested.lower() not in acc.addresses:
            raise ComposeError(f"'{requested}' gehört nicht zu Konto '{acc.id}' (erlaubt: {acc.addresses})")
        return requested
    if original:
        received = {r["email"].lower() for r in original.get("to", []) + original.get("cc", [])}
        received |= set(original.get("delivered_to", []))
        for addr in acc.addresses:
            if addr in received:
                return addr
    return acc.email


def reply_subject(subject: str) -> str:
    return subject if re.match(r"(?i)^\s*(re|aw|antw)\s*:", subject or "") else f"Re: {subject or ''}".strip()


def quote(original: dict) -> str:
    sender = original["from"][0] if original.get("from") else {"name": "", "email": ""}
    who = sender["name"] or sender["email"]
    date = original.get("date") or ""
    head = f"Am {date} schrieb {who}:" if date else f"{who} schrieb:"
    body = "\n".join("> " + line for line in (original.get("text") or "").splitlines())
    return f"\n\n{head}\n{body}"


def build_reply(acc: Account, original: dict, body: str, reply_all: bool, include_quote: bool,
                from_addr: str | None, extra_cc: list[str]) -> dict:
    sender = choose_from(acc, original, from_addr)
    own = set(acc.addresses)
    target = original.get("reply_to") or original.get("from") or []
    to = [a["email"] for a in target if a["email"].lower() not in own] or [a["email"] for a in target]
    cc: list[str] = []
    if reply_all:
        for a in original.get("to", []) + original.get("cc", []):
            e = a["email"]
            if e.lower() not in own and e.lower() not in {x.lower() for x in to + cc}:
                cc.append(e)
    cc += extra_cc
    if not to:
        raise ComposeError("Ursprüngliche Nachricht hat keinen Absender – Antwort nicht möglich")
    refs = " ".join(x for x in [original.get("references", ""), original.get("message_id", "")] if x).strip()
    return {
        "account_id": acc.id,
        "from_addr": sender,
        "to": validate_addrs(to, "to"),
        "cc": validate_addrs(cc, "cc"),
        "bcc": [],
        "subject": reply_subject(original.get("subject", "")),
        "body": body + (quote(original) if include_quote else ""),
        "in_reply_to": original.get("message_id") or None,
        "references": refs or None,
        "reply_folder": original.get("folder"),
        "reply_uid": original.get("uid"),
    }


def to_email_message(acc: Account, item: dict) -> EmailMessage:
    msg = EmailMessage()
    from_addr = item["from_addr"]
    if acc.name:
        local, _, domain = from_addr.partition("@")
        msg["From"] = Address(display_name=acc.name, username=local, domain=domain)
    else:
        msg["From"] = from_addr
    msg["To"] = ", ".join(item["to"])
    if item.get("cc"):
        msg["Cc"] = ", ".join(item["cc"])
    if item.get("bcc"):
        msg["Bcc"] = ", ".join(item["bcc"])
    msg["Subject"] = item["subject"]
    msg["Date"] = email.utils.formatdate(localtime=True)
    domain = from_addr.partition("@")[2] or None
    msg["Message-ID"] = email.utils.make_msgid(domain=domain)
    if item.get("in_reply_to"):
        msg["In-Reply-To"] = item["in_reply_to"]
    if item.get("references"):
        msg["References"] = item["references"]
    msg.set_content(item["body"])
    return msg
