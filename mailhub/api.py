"""REST-API des Mail-Hubs.

Rollen:
  * Besitzer (Admin-Token): alles, inkl. Freigabe von Bots und Versand.
  * Bots (API-Schlüssel nach Registrierung + Freigabe): nur die freigegebenen
    Scopes und Konten. Bots können NIE direkt senden – nur Entwürfe in den
    Postausgang legen, die der Besitzer freigibt.
"""
from __future__ import annotations

import hmac
import os
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import anyio
import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import compose
from .config import PROVIDERS, Account, Settings, build_account
from .db import VALID_SCOPES, Store
from .mail import MailBackend, MailError, get_attachment

log = logging.getLogger("mailhub")
STATIC = Path(__file__).parent / "static"


@dataclass
class Principal:
    kind: str  # admin | bot
    name: str
    scopes: set[str] = field(default_factory=set)
    accounts: list[str] = field(default_factory=list)
    bot_id: int | None = None

    @property
    def actor(self) -> str:
        return "owner" if self.kind == "admin" else f"bot:{self.bot_id}:{self.name}"

    def can_account(self, acc_id: str) -> bool:
        return self.kind == "admin" or "*" in self.accounts or acc_id in self.accounts


# ----------------------------------------------------------------- Modelle
class RegisterIn(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    description: str = Field(default="", max_length=1000)
    contact: str = Field(default="", max_length=200)
    requested_scopes: list[str] = Field(default_factory=lambda: ["read"])
    requested_accounts: list[str] = Field(default_factory=lambda: ["*"])


class ApproveBotIn(BaseModel):
    scopes: list[str] | None = None
    accounts: list[str] | None = None


class MoveIn(BaseModel):
    uids: list[int] = Field(min_length=1, max_length=500)
    target: str = Field(min_length=1)
    folder: str = "INBOX"


class DeleteIn(BaseModel):
    uids: list[int] = Field(min_length=1, max_length=500)
    folder: str = "INBOX"
    permanent: bool = False


class FlagsIn(BaseModel):
    uids: list[int] = Field(min_length=1, max_length=500)
    folder: str = "INBOX"
    add: list[str] = Field(default_factory=list)
    remove: list[str] = Field(default_factory=list)


class ReplyIn(BaseModel):
    body: str = Field(min_length=1, max_length=100_000)
    folder: str = "INBOX"
    reply_all: bool = False
    include_quote: bool = True
    from_addr: str | None = None
    cc: list[str] = Field(default_factory=list)
    note: str = Field(default="", max_length=2000, description="Hinweis an den Besitzer zur Freigabe")


class ComposeIn(BaseModel):
    account_id: str
    to: list[str] = Field(min_length=1)
    cc: list[str] = Field(default_factory=list)
    bcc: list[str] = Field(default_factory=list)
    subject: str = Field(max_length=998)
    body: str = Field(min_length=1, max_length=100_000)
    from_addr: str | None = None
    note: str = Field(default="", max_length=2000)


class OutboxEditIn(BaseModel):
    to: list[str] | None = None
    cc: list[str] | None = None
    bcc: list[str] | None = None
    subject: str | None = None
    body: str | None = None
    from_addr: str | None = None


class AccountIn(BaseModel):
    id: str = Field(min_length=1, max_length=41)
    email: str = Field(min_length=3, max_length=254)
    provider: str = ""
    name: str = ""
    username: str = ""
    password: str | None = Field(default=None, description="App-Passwort; leer lassen = unverändert")
    aliases: list[str] = Field(default_factory=list)
    imap_host: str = ""
    imap_port: int | None = None
    imap_ssl: bool | None = None
    smtp_host: str = ""
    smtp_port: int | None = None
    smtp_security: str = ""
    smtp_auth: bool | None = None
    save_sent: bool | None = None
    sent_folder: str = ""
    trash_folder: str = ""
    test: bool = Field(default=True, description="Vor dem Speichern IMAP-Anmeldung testen")


ALLOWED_FLAGS = {"\\Seen", "\\Flagged", "\\Answered", "\\Draft"}


def create_app(settings: Settings, accounts: dict[str, Account], store: Store,
               backend: MailBackend | None = None) -> FastAPI:
    backend = backend or MailBackend()
    for cfg, pw in store.load_accounts():  # in der Weboberfläche angelegte Konten
        try:
            acc = build_account(dict(cfg), secret=pw, source="web")
        except ValueError as e:
            log.warning("Gespeichertes Konto ungültig: %s", e)
            continue
        if acc.id in accounts:
            log.warning("Konto '%s' existiert bereits in der Konfigurationsdatei – Web-Eintrag ignoriert", acc.id)
            continue
        accounts[acc.id] = acc
    app = FastAPI(title="MailHub", version="1.0",
                  description="Zentraler Zugriff auf alle Postfächer für den Besitzer und freigegebene Bots.")

    # ------------------------------------------------------------ Auth
    def resolve_token(token: str) -> Principal:
        if hmac.compare_digest(token.encode(), settings.admin_token.encode()):
            return Principal(kind="admin", name="owner", scopes=set(VALID_SCOPES), accounts=["*"])
        bot = store.bot_by_key(token)
        if not bot:
            raise HTTPException(401, "Unbekannter Schlüssel")
        if bot["status"] == "pending":
            raise HTTPException(403, "Registrierung wartet noch auf Freigabe durch den Besitzer")
        if bot["status"] != "active":
            raise HTTPException(403, f"Zugang ist {bot['status']}")
        return Principal(kind="bot", name=bot["name"], scopes=set(bot["scopes"]),
                         accounts=bot["accounts"], bot_id=bot["id"])

    def principal(authorization: str = Header(default="")) -> Principal:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise HTTPException(401, "Authorization: Bearer <Token> fehlt",
                                headers={"WWW-Authenticate": "Bearer"})
        return resolve_token(token)

    def admin(p: Principal = Depends(principal)) -> Principal:
        if p.kind != "admin":
            raise HTTPException(403, "Nur für den Besitzer")
        return p

    def need(p: Principal, scope: str, acc_id: str | None = None) -> Account | None:
        if scope not in p.scopes:
            raise HTTPException(403, f"Scope '{scope}' fehlt")
        if acc_id is None:
            return None
        if acc_id not in accounts or not p.can_account(acc_id):
            raise HTTPException(404, f"Konto '{acc_id}' nicht gefunden")
        return accounts[acc_id]

    def mail_call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except MailError as e:
            raise HTTPException(502, str(e))
        except compose.ComposeError as e:
            raise HTTPException(422, str(e))

    def notify(item: dict) -> None:
        if not settings.notify_webhook_url:
            return
        link = f"{settings.public_url}/admin" if settings.public_url else "/admin"
        text = (f"Neue Mail zur Freigabe #{item['id']} von {item['created_by']}\n"
                f"Konto: {item['account_id']} ({item['from_addr']})\nAn: {', '.join(item['to'])}\n"
                f"Betreff: {item['subject']}\n{link}")
        try:
            httpx.post(settings.notify_webhook_url, content=text.encode("utf-8"),
                       headers={"Title": "MailHub: Freigabe noetig"}, timeout=10)
        except Exception as e:  # Benachrichtigung ist optional
            log.warning("Benachrichtigung fehlgeschlagen: %s", e)

    # ------------------------------------------------------- Öffentlich
    @app.get("/health")
    def health():
        return {"ok": True}

    @app.get("/admin", include_in_schema=False)
    def admin_ui():
        return FileResponse(STATIC / "admin.html")

    @app.post("/api/bots/register", status_code=201, tags=["bots"])
    def register(body: RegisterIn):
        """Bot meldet sich an. Der Schlüssel wird EINMAL angezeigt und ist erst nach
        Freigabe durch den Besitzer nutzbar."""
        if not settings.allow_registration:
            raise HTTPException(403, "Registrierung ist deaktiviert")
        if store.count_pending_bots() >= settings.max_pending_registrations:
            raise HTTPException(429, "Zu viele offene Registrierungen")
        bad = set(body.requested_scopes) - VALID_SCOPES
        if bad:
            raise HTTPException(422, f"Unbekannte Scopes: {sorted(bad)}")
        bot, key = store.create_bot(body.name, body.description, body.contact,
                                    body.requested_scopes, body.requested_accounts)
        store.audit(f"bot:{bot['id']}:{bot['name']}", "register", scopes=body.requested_scopes)
        return {"bot_id": bot["id"], "status": bot["status"], "api_key": key,
                "hinweis": "Schlüssel sicher speichern – er wird nicht erneut angezeigt. "
                           "Nutzbar, sobald der Besitzer die Anmeldung freigibt."}

    @app.get("/api/me", tags=["bots"])
    def me(p: Principal = Depends(principal)):
        return {"kind": p.kind, "name": p.name, "scopes": sorted(p.scopes), "accounts": p.accounts}

    # -------------------------------------------------------- Postfächer
    @app.get("/api/accounts", tags=["mail"])
    def list_accounts(p: Principal = Depends(principal)):
        need(p, "read")
        return [a.public() for a in accounts.values() if p.can_account(a.id)]

    @app.get("/api/accounts/{acc_id}/folders", tags=["mail"])
    def folders(acc_id: str, p: Principal = Depends(principal)):
        acc = need(p, "read", acc_id)
        return mail_call(backend.list_folders, acc)

    @app.post("/api/accounts/{acc_id}/folders", tags=["mail"])
    def create_folder(acc_id: str, name: str = Query(min_length=1), p: Principal = Depends(principal)):
        acc = need(p, "manage", acc_id)
        mail_call(backend.create_folder, acc, name)
        store.audit(p.actor, "create_folder", acc_id, name=name)
        return {"ok": True}

    @app.get("/api/accounts/{acc_id}/messages", tags=["mail"])
    def messages(acc_id: str, folder: str = "INBOX", limit: int = Query(50, ge=1, le=200),
                 offset: int = Query(0, ge=0), unseen: bool = False, q: str | None = None,
                 since: str | None = Query(None, description="YYYY-MM-DD"),
                 p: Principal = Depends(principal)):
        acc = need(p, "read", acc_id)
        return mail_call(backend.list_messages, acc, folder, limit, offset, unseen, q, since)

    @app.get("/api/messages", tags=["mail"])
    def all_messages(folder: str = "INBOX", limit: int = Query(20, ge=1, le=100), unseen: bool = False,
                     q: str | None = None, p: Principal = Depends(principal)):
        """Neueste Nachrichten über alle freigegebenen Konten hinweg."""
        need(p, "read")
        result = {}
        for acc in accounts.values():
            if not p.can_account(acc.id):
                continue
            try:
                result[acc.id] = backend.list_messages(acc, folder, limit, 0, unseen, q, None)
            except MailError as e:
                result[acc.id] = {"error": str(e)}
        return result

    @app.get("/api/accounts/{acc_id}/messages/{uid}", tags=["mail"])
    def message(acc_id: str, uid: int, folder: str = "INBOX", mark_seen: bool = False,
                p: Principal = Depends(principal)):
        acc = need(p, "read", acc_id)
        if mark_seen:
            need(p, "manage", acc_id)
        msg = mail_call(backend.get_message, acc, folder, uid, mark_seen)
        store.audit(p.actor, "read", acc_id, folder=folder, uid=uid)
        return msg

    @app.get("/api/accounts/{acc_id}/messages/{uid}/attachments/{index}", tags=["mail"])
    def attachment(acc_id: str, uid: int, index: int, folder: str = "INBOX",
                   p: Principal = Depends(principal)):
        acc = need(p, "read", acc_id)
        raw, _ = mail_call(backend.fetch_raw, acc, folder, uid)
        name, ctype, data = mail_call(get_attachment, raw, index)
        safe = name.replace('"', "").replace("\r", "").replace("\n", "")
        return Response(data, media_type=ctype, headers={"Content-Disposition": f'attachment; filename="{safe}"'})

    @app.post("/api/accounts/{acc_id}/move", tags=["mail"])
    def move(acc_id: str, body: MoveIn, p: Principal = Depends(principal)):
        acc = need(p, "manage", acc_id)
        mail_call(backend.move, acc, body.folder, body.uids, body.target)
        store.audit(p.actor, "move", acc_id, folder=body.folder, uids=body.uids, target=body.target)
        return {"ok": True}

    @app.post("/api/accounts/{acc_id}/delete", tags=["mail"])
    def delete(acc_id: str, body: DeleteIn, p: Principal = Depends(principal)):
        acc = need(p, "manage", acc_id)
        if body.permanent:
            need(p, "delete_permanent", acc_id)
        result = mail_call(backend.delete, acc, body.folder, body.uids, body.permanent)
        store.audit(p.actor, "delete", acc_id, folder=body.folder, uids=body.uids, result=result)
        return {"ok": True, "result": result}

    @app.post("/api/accounts/{acc_id}/flags", tags=["mail"])
    def flags(acc_id: str, body: FlagsIn, p: Principal = Depends(principal)):
        acc = need(p, "manage", acc_id)
        bad = (set(body.add) | set(body.remove)) - ALLOWED_FLAGS
        if bad:
            raise HTTPException(422, f"Nicht erlaubte Flags: {sorted(bad)}")
        mail_call(backend.set_flags, acc, body.folder, body.uids, body.add, body.remove)
        store.audit(p.actor, "flags", acc_id, folder=body.folder, uids=body.uids, add=body.add, remove=body.remove)
        return {"ok": True}

    # ------------------------------------------------- Antworten / Outbox
    @app.post("/api/accounts/{acc_id}/messages/{uid}/reply", status_code=201, tags=["outbox"])
    def reply(acc_id: str, uid: int, body: ReplyIn, p: Principal = Depends(principal)):
        """Legt eine Antwort in den Postausgang. Versand erst nach Freigabe des Besitzers."""
        acc = need(p, "draft", acc_id)
        original = mail_call(backend.get_message, acc, body.folder, uid)
        draft = mail_call(lambda: compose.build_reply(
            acc, original, body.body, body.reply_all, body.include_quote, body.from_addr,
            compose.validate_addrs(body.cc, "cc")))
        item = store.add_outbox({**draft, "created_by": p.actor, "note": body.note})
        store.audit(p.actor, "draft_reply", acc_id, outbox_id=item["id"], uid=uid)
        notify(item)
        return item

    @app.post("/api/outbox", status_code=201, tags=["outbox"])
    def new_mail(body: ComposeIn, p: Principal = Depends(principal)):
        acc = need(p, "draft", body.account_id)
        try:
            draft = {
                "account_id": acc.id,
                "from_addr": compose.choose_from(acc, None, body.from_addr),
                "to": compose.validate_addrs(body.to, "to"),
                "cc": compose.validate_addrs(body.cc, "cc"),
                "bcc": compose.validate_addrs(body.bcc, "bcc"),
                "subject": body.subject.replace("\r", " ").replace("\n", " "),
                "body": body.body,
            }
        except compose.ComposeError as e:
            raise HTTPException(422, str(e))
        item = store.add_outbox({**draft, "created_by": p.actor, "note": body.note})
        store.audit(p.actor, "draft_new", acc.id, outbox_id=item["id"])
        notify(item)
        return item

    @app.get("/api/outbox", tags=["outbox"])
    def list_outbox(status: str | None = None, limit: int = Query(100, ge=1, le=500),
                    p: Principal = Depends(principal)):
        return store.list_outbox(status, None if p.kind == "admin" else p.actor, limit)

    def _own_item(item_id: int, p: Principal) -> dict:
        item = store.get_outbox(item_id)
        if not item or (p.kind != "admin" and item["created_by"] != p.actor):
            raise HTTPException(404, "Eintrag nicht gefunden")
        return item

    @app.get("/api/outbox/{item_id}", tags=["outbox"])
    def get_outbox(item_id: int, p: Principal = Depends(principal)):
        return _own_item(item_id, p)

    @app.post("/api/outbox/{item_id}/cancel", tags=["outbox"])
    def cancel(item_id: int, p: Principal = Depends(principal)):
        _own_item(item_id, p)
        if not store.transition_outbox(item_id, "pending", "cancelled"):
            raise HTTPException(409, "Nur offene Einträge können zurückgezogen werden")
        store.audit(p.actor, "outbox_cancel", outbox_id=item_id)
        return store.get_outbox(item_id)

    # ------------------------------------------------------ Besitzer only
    @app.patch("/api/admin/outbox/{item_id}", tags=["admin"])
    def edit_outbox(item_id: int, body: OutboxEditIn, p: Principal = Depends(admin)):
        item = _own_item(item_id, p)
        fields = body.model_dump(exclude_none=True)
        try:
            for k in ("to", "cc", "bcc"):
                if k in fields:
                    fields[k] = compose.validate_addrs(fields[k], k)
            if "from_addr" in fields:
                compose.choose_from(accounts[item["account_id"]], None, fields["from_addr"])
            if "subject" in fields:
                fields["subject"] = fields["subject"].replace("\r", " ").replace("\n", " ")
        except compose.ComposeError as e:
            raise HTTPException(422, str(e))
        if not store.update_outbox_content(item_id, fields):
            raise HTTPException(409, "Nur offene Einträge können bearbeitet werden")
        store.audit(p.actor, "outbox_edit", item["account_id"], outbox_id=item_id, fields=list(fields))
        return store.get_outbox(item_id)

    @app.post("/api/admin/outbox/{item_id}/approve", tags=["admin"])
    def approve(item_id: int, p: Principal = Depends(admin)):
        """Freigabe = Versand über das jeweilige Konto."""
        item = _own_item(item_id, p)
        acc = accounts.get(item["account_id"])
        if not acc:
            raise HTTPException(409, "Konto existiert nicht mehr")
        if not store.transition_outbox(item_id, "pending", "sending", decided_at=time.time()):
            raise HTTPException(409, f"Eintrag ist nicht offen (Status: {item['status']})")
        item = store.get_outbox(item_id)
        msg = compose.to_email_message(acc, item)
        try:
            backend.send(acc, msg, item.get("reply_folder"), item.get("reply_uid"))
        except MailError as e:
            store.transition_outbox(item_id, "sending", "failed", error=str(e))
            store.audit(p.actor, "send_failed", acc.id, outbox_id=item_id, error=str(e))
            raise HTTPException(502, str(e))
        store.transition_outbox(item_id, "sending", "sent", sent_at=time.time(),
                                message_id=msg["Message-ID"])
        store.audit(p.actor, "send", acc.id, outbox_id=item_id, to=item["to"], subject=item["subject"])
        return store.get_outbox(item_id)

    @app.post("/api/admin/outbox/{item_id}/retry", tags=["admin"])
    def retry(item_id: int, p: Principal = Depends(admin)):
        if not store.transition_outbox(item_id, "failed", "pending", error=None):
            raise HTTPException(409, "Nur fehlgeschlagene Einträge können erneut freigegeben werden")
        return store.get_outbox(item_id)

    @app.post("/api/admin/outbox/{item_id}/reject", tags=["admin"])
    def reject(item_id: int, reason: str = "", p: Principal = Depends(admin)):
        if not store.transition_outbox(item_id, "pending", "rejected",
                                       decided_at=time.time(), error=reason or None):
            raise HTTPException(409, "Eintrag ist nicht offen")
        store.audit(p.actor, "reject", outbox_id=item_id, reason=reason)
        return store.get_outbox(item_id)

    @app.get("/api/admin/bots", tags=["admin"])
    def bots(p: Principal = Depends(admin)):
        return store.list_bots()

    @app.post("/api/admin/bots/{bot_id}/approve", tags=["admin"])
    def approve_bot(bot_id: int, body: ApproveBotIn, p: Principal = Depends(admin)):
        bot = store.get_bot(bot_id)
        if not bot:
            raise HTTPException(404, "Bot nicht gefunden")
        scopes = body.scopes if body.scopes is not None else bot["requested_scopes"]
        accs = body.accounts if body.accounts is not None else bot["requested_accounts"]
        bad = set(scopes) - VALID_SCOPES
        if bad:
            raise HTTPException(422, f"Unbekannte Scopes: {sorted(bad)}")
        unknown = {a for a in accs if a != "*" and a not in accounts}
        if unknown:
            raise HTTPException(422, f"Unbekannte Konten: {sorted(unknown)}")
        store.audit(p.actor, "bot_approve", bot_id=bot_id, scopes=scopes, accounts=accs)
        return store.set_bot_status(bot_id, "active", scopes, accs)

    @app.post("/api/admin/bots/{bot_id}/reject", tags=["admin"])
    def reject_bot(bot_id: int, p: Principal = Depends(admin)):
        if not store.get_bot(bot_id):
            raise HTTPException(404, "Bot nicht gefunden")
        store.audit(p.actor, "bot_reject", bot_id=bot_id)
        return store.set_bot_status(bot_id, "rejected")

    @app.post("/api/admin/bots/{bot_id}/revoke", tags=["admin"])
    def revoke_bot(bot_id: int, p: Principal = Depends(admin)):
        if not store.get_bot(bot_id):
            raise HTTPException(404, "Bot nicht gefunden")
        store.audit(p.actor, "bot_revoke", bot_id=bot_id)
        return store.set_bot_status(bot_id, "revoked")

    @app.post("/api/admin/bots", status_code=201, tags=["admin"])
    def create_bot_direct(body: RegisterIn, p: Principal = Depends(admin)):
        """Besitzer legt einen Bot direkt an (sofort aktiv), z. B. für Claude."""
        bad = set(body.requested_scopes) - VALID_SCOPES
        if bad:
            raise HTTPException(422, f"Unbekannte Scopes: {sorted(bad)}")
        bot, key = store.create_bot(body.name, body.description, body.contact,
                                    body.requested_scopes, body.requested_accounts)
        bot = store.set_bot_status(bot["id"], "active", body.requested_scopes, body.requested_accounts)
        store.audit(p.actor, "bot_create", bot_id=bot["id"])
        return {"bot": bot, "api_key": key}

    # ------------------------------------------------ Konten verwalten
    @app.get("/api/admin/providers", tags=["admin"])
    def providers(p: Principal = Depends(admin)):
        return PROVIDERS

    @app.get("/api/admin/accounts", tags=["admin"])
    def admin_accounts(p: Principal = Depends(admin)):
        return [a.admin_view() for a in accounts.values()]

    @app.post("/api/admin/accounts", tags=["admin"])
    def save_account(body: AccountIn, p: Principal = Depends(admin)):
        """Konto anlegen oder ändern (Passwort wird verschlüsselt in der Datenbank gespeichert)."""
        existing = accounts.get(body.id)
        if existing and existing.source != "web":
            raise HTTPException(409, "Dieses Konto stammt aus der Konfigurationsdatei und ist dort zu ändern")
        cfg = body.model_dump(exclude={"password", "test"}, exclude_none=True)
        cfg = {k: v for k, v in cfg.items() if v != ""}
        cfg["aliases"] = body.aliases
        password = body.password or None
        secret = password or (existing.secret if existing else "")
        try:
            acc = build_account(dict(cfg), secret=secret, source="web")
        except ValueError as e:
            raise HTTPException(422, str(e))
        if not secret:
            raise HTTPException(422, "App-Passwort fehlt")
        folders = None
        if body.test:
            folders = len(mail_call(backend.list_folders, acc))
        store.save_account(acc.id, cfg, password)
        accounts[acc.id] = acc
        store.audit(p.actor, "account_save", acc.id, tested=body.test, password_changed=bool(password))
        return {"account": acc.admin_view(), "folders": folders}

    @app.post("/api/admin/accounts/{acc_id}/test", tags=["admin"])
    def test_account(acc_id: str, p: Principal = Depends(admin)):
        acc = need(p, "read", acc_id)
        return {"ok": True, "folders": len(mail_call(backend.list_folders, acc))}

    @app.delete("/api/admin/accounts/{acc_id}", tags=["admin"])
    def delete_account(acc_id: str, p: Principal = Depends(admin)):
        acc = accounts.get(acc_id)
        if not acc:
            raise HTTPException(404, "Konto nicht gefunden")
        if acc.source != "web":
            raise HTTPException(409, "Konto stammt aus der Konfigurationsdatei")
        store.delete_account(acc_id)
        accounts.pop(acc_id, None)
        store.audit(p.actor, "account_delete", acc_id)
        return {"ok": True}

    @app.get("/api/admin/audit", tags=["admin"])
    def audit(limit: int = Query(200, ge=1, le=2000), p: Principal = Depends(admin)):
        return store.list_audit(limit)

    return _with_mcp(app, resolve_token)


def _with_mcp(app: FastAPI, resolve_token) -> Callable:
    """Hängt den MCP-Endpunkt (/mcp) vor die REST-API.

    Authentifizierung: Header `Authorization: Bearer mh_…` oder Pfad `/mcp/mh_…`
    (für Clients wie den Claude-Connector, bei denen man nur eine URL eintragen kann).
    Nur Bot-Schlüssel – das Admin-Token wird hier bewusst abgelehnt.
    """
    from .mcp_server import build_mcp

    mcp = build_mcp(app)
    mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")
    manager = mcp.session_manager

    @asynccontextmanager
    async def lifespan(_app):
        async with manager.run():
            yield

    app.router.lifespan_context = lifespan

    async def deny(send, status: int, detail: str) -> None:
        body = json.dumps({"detail": detail}).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"), (b"www-authenticate", b"Bearer")]})
        await send({"type": "http.response.body", "body": body})

    async def asgi(scope, receive, send):
        path = scope.get("path", "") if scope["type"] == "http" else ""
        if not (path == "/mcp" or path.startswith("/mcp/")):
            return await app(scope, receive, send)
        token = path[len("/mcp/"):].strip("/") if path.startswith("/mcp/") else ""
        headers = [(k, v) for k, v in scope["headers"] if k.lower() != b"authorization"]
        if not token:
            auth = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
            scheme, _, token = auth.partition(" ")
            if scheme.lower() != "bearer":
                token = ""
        if not token:
            return await deny(send, 401, "Bot-Schlüssel fehlt (Header oder /mcp/<schlüssel>)")
        try:
            p = await anyio.to_thread.run_sync(resolve_token, token)
        except HTTPException as e:
            return await deny(send, e.status_code, e.detail)
        if p.kind != "bot":
            return await deny(send, 403, "Für MCP bitte einen Bot-Schlüssel verwenden, nicht das Admin-Token")
        headers.append((b"authorization", f"Bearer {token}".encode()))
        await manager.handle_request({**scope, "headers": headers, "path": "/mcp", "raw_path": b"/mcp"},
                                     receive, send)

    asgi.fastapi = app  # type: ignore[attr-defined]
    return asgi


class _RedactKeys(logging.Filter):
    """Entfernt Bot-Schlüssel aus Zugriffslogs (z. B. /mcp/mh_…)."""
    pattern = re.compile(r"mh_[A-Za-z0-9_-]+")

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(self.pattern.sub("mh_***", a) if isinstance(a, str) else a for a in record.args)
        return True


def build_from_env() -> Callable:
    from .config import load_accounts, load_settings
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("uvicorn.access").addFilter(_RedactKeys())
    settings = load_settings()
    accounts = load_accounts(settings.accounts_file, os.environ.get("MAILHUB_ACCOUNTS_YAML"))
    log.info("MailHub: %d Konto(en) geladen: %s", len(accounts), ", ".join(accounts) or "-")
    return create_app(settings, accounts, Store(settings.db_path, settings.secret_key))
