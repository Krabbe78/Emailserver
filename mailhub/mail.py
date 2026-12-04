"""Zugriff auf die echten Postfächer: IMAP zum Lesen/Verwalten, SMTP zum Senden."""
from __future__ import annotations

import email
import email.utils
import imaplib
import re
import smtplib
import ssl
import threading
from contextlib import contextmanager
from email.header import decode_header, make_header
from email.message import EmailMessage, Message
from email.policy import default as default_policy
from typing import Iterator

from imapclient import IMAPClient
from imapclient.exceptions import CapabilityError

from .config import Account

MAX_BODY_CHARS = 200_000


class MailError(Exception):
    pass


def _dec(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return str(value)


def _addr_list(addrs) -> list[dict]:
    out = []
    for a in addrs or []:
        mailbox = _dec(a.mailbox)
        host = _dec(a.host)
        if not mailbox and not host:
            continue  # Gruppen-Marker
        out.append({"name": _dec(a.name), "email": f"{mailbox}@{host}" if host else mailbox})
    return out


def _flags(flags) -> list[str]:
    return [f.decode() if isinstance(f, bytes) else str(f) for f in flags or []]


def _html_to_text(html: str) -> str:
    html = re.sub(r"(?is)<(script|style).*?>.*?</\1>", "", html)
    html = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", html)
    text = re.sub(r"<[^>]+>", "", html)
    import html as html_mod
    text = html_mod.unescape(text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def parse_message(raw: bytes) -> dict:
    msg = email.message_from_bytes(raw, policy=default_policy)
    text_parts, html_parts, attachments = [], [], []
    for idx, part in enumerate(msg.walk()):
        if part.is_multipart():
            continue
        disp = part.get_content_disposition()
        ctype = part.get_content_type()
        filename = part.get_filename()
        if disp == "attachment" or (filename and disp != "inline") or (
            filename and not ctype.startswith("text/")
        ):
            payload = part.get_payload(decode=True) or b""
            attachments.append({"index": idx, "filename": filename or f"part-{idx}",
                                "content_type": ctype, "size": len(payload)})
            continue
        if ctype == "text/plain":
            text_parts.append(_safe_content(part))
        elif ctype == "text/html":
            html_parts.append(_safe_content(part))
    text = "\n".join(text_parts).strip()
    html = "\n".join(html_parts).strip()
    if not text and html:
        text = _html_to_text(html)
    return {
        "message_id": msg.get("Message-ID", ""),
        "in_reply_to": msg.get("In-Reply-To", ""),
        "references": msg.get("References", ""),
        "subject": str(msg.get("Subject", "")),
        "from": _parse_addrs(msg.get_all("From", [])),
        "reply_to": _parse_addrs(msg.get_all("Reply-To", [])),
        "to": _parse_addrs(msg.get_all("To", [])),
        "cc": _parse_addrs(msg.get_all("Cc", [])),
        "delivered_to": [str(v).lower() for v in msg.get_all("Delivered-To", [])],
        "date": msg.get("Date", ""),
        "text": text[:MAX_BODY_CHARS],
        "html": html[:MAX_BODY_CHARS],
        "attachments": attachments,
    }


def _safe_content(part: Message) -> str:
    try:
        return part.get_content()
    except Exception:
        payload = part.get_payload(decode=True) or b""
        return payload.decode("utf-8", errors="replace")


def _parse_addrs(values) -> list[dict]:
    return [{"name": n, "email": a} for n, a in email.utils.getaddresses([str(v) for v in values]) if a]


def get_attachment(raw: bytes, index: int) -> tuple[str, str, bytes]:
    msg = email.message_from_bytes(raw, policy=default_policy)
    for idx, part in enumerate(msg.walk()):
        if idx == index and not part.is_multipart():
            return (part.get_filename() or f"part-{idx}", part.get_content_type(),
                    part.get_payload(decode=True) or b"")
    raise MailError("Anhang nicht gefunden")


class MailBackend:
    """Kapselt IMAP/SMTP. Pro Konto wird eine Sperre gehalten, damit parallele
    Anfragen sich auf demselben Postfach nicht in die Quere kommen."""

    def __init__(self, timeout: int = 30):
        self.timeout = timeout
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def _lock(self, acc_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(acc_id, threading.Lock())

    @contextmanager
    def imap(self, acc: Account) -> Iterator[IMAPClient]:
        with self._lock(acc.id):
            try:
                client = IMAPClient(acc.imap_host, port=acc.imap_port, ssl=acc.imap_ssl,
                                    ssl_context=ssl.create_default_context(), timeout=self.timeout)
                client.login(acc.username, acc.password)
            except (IMAPClient.Error, OSError, RuntimeError) as e:
                raise MailError(f"IMAP-Verbindung zu '{acc.id}' fehlgeschlagen: {e}") from e
            try:
                yield client
            except (IMAPClient.Error, imaplib.IMAP4.error) as e:
                raise MailError(str(e)) from e
            finally:
                try:
                    client.logout()
                except Exception:
                    pass

    # ------------------------------------------------------------ Ordner
    def list_folders(self, acc: Account) -> list[dict]:
        with self.imap(acc) as c:
            result = []
            for flags, _delim, name in c.list_folders():
                result.append({"name": name, "flags": _flags(flags)})
            return result

    def _special(self, c: IMAPClient, flag: bytes, configured: str | None, fallbacks: list[str]) -> str:
        if configured:
            return configured
        found = c.find_special_folder(flag)
        if found:
            return found
        names = {name.lower(): name for _f, _d, name in c.list_folders()}
        for fb in fallbacks:
            if fb.lower() in names:
                return names[fb.lower()]
        raise MailError("Spezialordner nicht gefunden – bitte in accounts.yaml angeben")

    def trash_folder(self, c: IMAPClient, acc: Account) -> str:
        from imapclient.imapclient import TRASH
        return self._special(c, TRASH, acc.trash_folder,
                             ["Trash", "Deleted Messages", "Papierkorb", "Gelöscht", "[Gmail]/Trash"])

    def sent_folder(self, c: IMAPClient, acc: Account) -> str:
        from imapclient.imapclient import SENT
        return self._special(c, SENT, acc.sent_folder,
                             ["Sent", "Sent Messages", "Gesendet", "Gesendete Objekte", "[Gmail]/Sent Mail"])

    # ---------------------------------------------------------- Nachrichten
    def list_messages(self, acc: Account, folder: str, limit: int = 50, offset: int = 0,
                      unseen_only: bool = False, query: str | None = None,
                      since: str | None = None) -> dict:
        with self.imap(acc) as c:
            c.select_folder(folder, readonly=True)
            criteria: list = []
            if unseen_only:
                criteria.append("UNSEEN")
            if since:
                import datetime as dt
                criteria += ["SINCE", dt.date.fromisoformat(since)]
            if query:
                criteria += ["TEXT", query]
            uids = c.search(criteria or ["ALL"], charset="UTF-8" if query else None)
            uids = sorted(uids, reverse=True)
            total = len(uids)
            page = uids[offset: offset + limit]
            items = []
            if page:
                data = c.fetch(page, ["ENVELOPE", "FLAGS", "RFC822.SIZE", "INTERNALDATE"])
                for uid in page:
                    d = data.get(uid)
                    if not d:
                        continue
                    env = d[b"ENVELOPE"]
                    items.append({
                        "uid": uid,
                        "subject": _dec(env.subject),
                        "from": _addr_list(env.from_),
                        "to": _addr_list(env.to),
                        "date": (env.date or d.get(b"INTERNALDATE")).isoformat()
                        if (env.date or d.get(b"INTERNALDATE")) else None,
                        "flags": _flags(d.get(b"FLAGS")),
                        "size": d.get(b"RFC822.SIZE"),
                        "message_id": _dec(env.message_id),
                    })
            return {"folder": folder, "total": total, "offset": offset, "messages": items}

    def fetch_raw(self, acc: Account, folder: str, uid: int, mark_seen: bool = False) -> tuple[bytes, list[str]]:
        with self.imap(acc) as c:
            c.select_folder(folder, readonly=not mark_seen)
            key = "BODY[]" if mark_seen else "BODY.PEEK[]"
            data = c.fetch([uid], [key, "FLAGS"])
            if uid not in data:
                raise MailError(f"Nachricht {uid} nicht in '{folder}' gefunden")
            return data[uid][b"BODY[]"], _flags(data[uid].get(b"FLAGS"))

    def get_message(self, acc: Account, folder: str, uid: int, mark_seen: bool = False) -> dict:
        raw, flags = self.fetch_raw(acc, folder, uid, mark_seen)
        parsed = parse_message(raw)
        parsed.update({"uid": uid, "folder": folder, "account_id": acc.id, "flags": flags})
        return parsed

    def move(self, acc: Account, folder: str, uids: list[int], target: str) -> None:
        with self.imap(acc) as c:
            c.select_folder(folder)
            existing = {name for _f, _d, name in c.list_folders()}
            if target not in existing:
                raise MailError(f"Zielordner '{target}' existiert nicht")
            try:
                c.move(uids, target)
            except CapabilityError:
                c.copy(uids, target)
                c.delete_messages(uids)
                c.uid_expunge(uids) if c.has_capability("UIDPLUS") else c.expunge()

    def delete(self, acc: Account, folder: str, uids: list[int], permanent: bool = False) -> str:
        with self.imap(acc) as c:
            trash = self.trash_folder(c, acc)
            c.select_folder(folder)
            if permanent or folder == trash:
                c.delete_messages(uids)
                c.uid_expunge(uids) if c.has_capability("UIDPLUS") else c.expunge()
                return "permanently_deleted"
            try:
                c.move(uids, trash)
            except CapabilityError:
                c.copy(uids, trash)
                c.delete_messages(uids)
                c.uid_expunge(uids) if c.has_capability("UIDPLUS") else c.expunge()
            return f"moved_to:{trash}"

    def set_flags(self, acc: Account, folder: str, uids: list[int], add: list[str], remove: list[str]) -> None:
        with self.imap(acc) as c:
            c.select_folder(folder)
            if add:
                c.add_flags(uids, [f.encode() for f in add])
            if remove:
                c.remove_flags(uids, [f.encode() for f in remove])

    def create_folder(self, acc: Account, name: str) -> None:
        with self.imap(acc) as c:
            c.create_folder(name)

    # ---------------------------------------------------------------- SMTP
    def send(self, acc: Account, msg: EmailMessage, reply_folder: str | None = None,
             reply_uid: int | None = None) -> None:
        recipients = [a for _n, a in email.utils.getaddresses(
            msg.get_all("To", []) + msg.get_all("Cc", []) + msg.get_all("Bcc", []))]
        del msg["Bcc"]  # Bcc-Empfänger nur im SMTP-Umschlag, nie im Header
        bcc_free = msg
        ctx = ssl.create_default_context()
        try:
            if acc.smtp_security == "ssl":
                server = smtplib.SMTP_SSL(acc.smtp_host, acc.smtp_port, context=ctx, timeout=self.timeout)
            else:
                server = smtplib.SMTP(acc.smtp_host, acc.smtp_port, timeout=self.timeout)
                if acc.smtp_security == "starttls":
                    server.starttls(context=ctx)
            with server:
                if acc.smtp_auth:
                    server.login(acc.username, acc.password)
                server.send_message(bcc_free, from_addr=email.utils.parseaddr(msg["From"])[1],
                                    to_addrs=recipients)
        except (smtplib.SMTPException, OSError, RuntimeError) as e:
            raise MailError(f"Versand über '{acc.id}' fehlgeschlagen: {e}") from e

        # Nachgelagerte IMAP-Schritte: Fehler hier dürfen den Versand nicht als
        # fehlgeschlagen markieren (die Mail ist bereits raus).
        try:
            with self.imap(acc) as c:
                if acc.save_sent:
                    c.append(self.sent_folder(c, acc), bcc_free.as_bytes(), flags=[b"\\Seen"])
                if reply_folder and reply_uid:
                    c.select_folder(reply_folder)
                    c.add_flags([reply_uid], [b"\\Answered"])
        except Exception:
            pass
