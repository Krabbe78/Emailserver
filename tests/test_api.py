import email
import threading
import time

import pytest
from fastapi.testclient import TestClient

from mailhub import compose
from mailhub.api import create_app
from mailhub.config import Account, Settings
from mailhub.db import Store
from mailhub.mail import MailBackend, MailError, parse_message

ADMIN = "a" * 32
RAW = (b"From: Alice <alice@example.org>\r\nTo: Ich <alias@icloud.com>\r\nCc: bob@example.org\r\n"
       b"Subject: Termin\r\nMessage-ID: <m1@example.org>\r\nDate: Thu, 03 Dec 2026 10:00:00 +0100\r\n"
       b"Content-Type: text/plain; charset=utf-8\r\n\r\nHallo, passt Montag?\r\n")


class FakeBackend(MailBackend):
    def __init__(self):
        super().__init__()
        self.sent, self.moves, self.deletes = [], [], []

    def list_folders(self, acc):
        return [{"name": "INBOX", "flags": []}, {"name": "Archiv", "flags": []}]

    def list_messages(self, acc, folder, limit=50, offset=0, unseen_only=False, query=None, since=None):
        return {"folder": folder, "total": 1, "offset": 0,
                "messages": [{"uid": 7, "subject": "Termin", "from": [], "to": [], "flags": []}]}

    def get_message(self, acc, folder, uid, mark_seen=False):
        if uid != 7:
            raise MailError("nicht gefunden")
        m = parse_message(RAW)
        m.update(uid=uid, folder=folder, account_id=acc.id, flags=[])
        return m

    def move(self, acc, folder, uids, target):
        self.moves.append((acc.id, folder, uids, target))

    def delete(self, acc, folder, uids, permanent=False):
        self.deletes.append((acc.id, uids, permanent))
        return "permanently_deleted" if permanent else "moved_to:Trash"

    def set_flags(self, acc, folder, uids, add, remove):
        pass

    def send(self, acc, msg, reply_folder=None, reply_uid=None):
        self.sent.append((acc.id, msg))


@pytest.fixture
def env():
    accounts = {
        "icloud": Account(id="icloud", email="me@icloud.com", name="Timo", aliases=["alias@icloud.com"],
                          imap_host="x", smtp_host="y"),
        "gmail": Account(id="gmail", email="me@gmail.com", imap_host="x", smtp_host="y"),
    }
    backend = FakeBackend()
    settings = Settings(admin_token=ADMIN, db_path=":memory:", accounts_file="")
    app = create_app(settings, accounts, Store(":memory:"), backend)
    return TestClient(app), backend


def H(tok):
    return {"Authorization": f"Bearer {tok}"}


def register(c, scopes=("read", "manage", "draft"), accounts=("*",)):
    r = c.post("/api/bots/register", json={"name": "claude", "requested_scopes": list(scopes),
                                           "requested_accounts": list(accounts)})
    assert r.status_code == 201
    return r.json()


def test_requires_auth(env):
    c, _ = env
    assert c.get("/api/accounts").status_code == 401
    assert c.get("/api/accounts", headers=H("falsch")).status_code == 401


def test_bot_registration_flow(env):
    c, _ = env
    reg = register(c)
    key = reg["api_key"]
    assert c.get("/api/accounts", headers=H(key)).status_code == 403  # wartet auf Freigabe
    assert c.get("/api/admin/bots", headers=H(key)).status_code == 403
    r = c.post(f"/api/admin/bots/{reg['bot_id']}/approve", json={"scopes": ["read"], "accounts": ["gmail"]},
               headers=H(ADMIN))
    assert r.status_code == 200 and r.json()["status"] == "active"
    accs = c.get("/api/accounts", headers=H(key)).json()
    assert [a["id"] for a in accs] == ["gmail"]  # nur freigegebene Konten
    assert c.get("/api/accounts/icloud/messages", headers=H(key)).status_code == 404
    assert c.post("/api/accounts/gmail/move", json={"uids": [7], "target": "Archiv"},
                  headers=H(key)).status_code == 403  # kein 'manage'
    c.post(f"/api/admin/bots/{reg['bot_id']}/revoke", headers=H(ADMIN))
    assert c.get("/api/accounts", headers=H(key)).status_code == 403


def test_manage_and_permanent_delete(env):
    c, backend = env
    reg = register(c)
    c.post(f"/api/admin/bots/{reg['bot_id']}/approve", json={}, headers=H(ADMIN))
    k = reg["api_key"]
    assert c.post("/api/accounts/icloud/move", json={"uids": [7], "target": "Archiv"}, headers=H(k)).status_code == 200
    assert backend.moves == [("icloud", "INBOX", [7], "Archiv")]
    r = c.post("/api/accounts/icloud/delete", json={"uids": [7]}, headers=H(k))
    assert r.json()["result"] == "moved_to:Trash"
    assert c.post("/api/accounts/icloud/delete", json={"uids": [7], "permanent": True},
                  headers=H(k)).status_code == 403
    assert c.post("/api/accounts/icloud/flags", json={"uids": [7], "add": ["\\Deleted"]},
                  headers=H(k)).status_code == 422


def test_reply_needs_owner_approval(env):
    c, backend = env
    reg = register(c)
    c.post(f"/api/admin/bots/{reg['bot_id']}/approve", json={}, headers=H(ADMIN))
    k = reg["api_key"]
    r = c.post("/api/accounts/icloud/messages/7/reply", json={"body": "Montag passt.", "reply_all": True},
               headers=H(k))
    assert r.status_code == 201, r.text
    item = r.json()
    assert item["status"] == "pending"
    assert item["from_addr"] == "alias@icloud.com"  # Antwort vom Alias, an den die Mail ging
    assert item["to"] == ["alice@example.org"] and item["cc"] == ["bob@example.org"]
    assert item["subject"] == "Re: Termin" and item["in_reply_to"] == "<m1@example.org>"
    assert backend.sent == []
    # Bot kann nicht selbst freigeben
    assert c.post(f"/api/admin/outbox/{item['id']}/approve", headers=H(k)).status_code == 403
    # Besitzer bearbeitet und gibt frei
    c.patch(f"/api/admin/outbox/{item['id']}", json={"body": "Montag passt gut."}, headers=H(ADMIN))
    r = c.post(f"/api/admin/outbox/{item['id']}/approve", headers=H(ADMIN))
    assert r.status_code == 200 and r.json()["status"] == "sent"
    acc_id, msg = backend.sent[0]
    assert acc_id == "icloud" and "alias@icloud.com" in msg["From"] and msg["In-Reply-To"] == "<m1@example.org>"
    assert msg.get_content().startswith("Montag passt gut.")
    # kein doppelter Versand
    assert c.post(f"/api/admin/outbox/{item['id']}/approve", headers=H(ADMIN)).status_code == 409
    assert len(backend.sent) == 1
    assert c.get("/api/outbox", headers=H(k)).json()[0]["status"] == "sent"


def test_compose_rejects_foreign_sender_and_header_injection(env):
    c, _ = env
    base = {"account_id": "gmail", "to": ["x@example.org"], "subject": "Hi", "body": "Text"}
    assert c.post("/api/outbox", json={**base, "from_addr": "me@icloud.com"}, headers=H(ADMIN)).status_code == 422
    assert c.post("/api/outbox", json={**base, "to": ["x@example.org\nBcc: y@evil.com"]},
                  headers=H(ADMIN)).status_code == 422
    r = c.post("/api/outbox", json={**base, "subject": "Hi\r\nBcc: y@evil.com"}, headers=H(ADMIN))
    assert r.status_code == 201 and "\n" not in r.json()["subject"]


def test_bots_only_see_own_outbox(env):
    c, _ = env
    a, b = register(c), register(c)
    for x in (a, b):
        c.post(f"/api/admin/bots/{x['bot_id']}/approve", json={}, headers=H(ADMIN))
    item = c.post("/api/outbox", json={"account_id": "gmail", "to": ["x@example.org"], "subject": "s",
                                       "body": "b"}, headers=H(a["api_key"])).json()
    assert c.get(f"/api/outbox/{item['id']}", headers=H(b["api_key"])).status_code == 404
    assert c.post(f"/api/outbox/{item['id']}/cancel", headers=H(b["api_key"])).status_code == 404
    assert c.post(f"/api/outbox/{item['id']}/cancel", headers=H(a["api_key"])).json()["status"] == "cancelled"


def test_smtp_send_real(tmp_path, monkeypatch):
    """Echter SMTP-Versand gegen lokalen Testserver; Bcc darf nicht im Header landen."""
    from aiosmtpd.controller import Controller

    received = []

    class Handler:
        async def handle_DATA(self, server, session, envelope):
            received.append(envelope)
            return "250 OK"

    ctrl = Controller(Handler(), hostname="127.0.0.1", port=8025)
    ctrl.start()
    try:
        acc = Account(id="t", email="me@test.local", imap_host="127.0.0.1", imap_port=1, imap_ssl=False,
                      smtp_host="127.0.0.1", smtp_port=8025, smtp_security="none", smtp_auth=False,
                      save_sent=False)
        item = {"from_addr": "me@test.local", "to": ["a@x.org"], "cc": [], "bcc": ["secret@x.org"],
                "subject": "Test", "body": "Hallo"}
        MailBackend(timeout=2).send(acc, compose.to_email_message(acc, item))
    finally:
        ctrl.stop()
    env = received[0]
    assert set(env.rcpt_tos) == {"a@x.org", "secret@x.org"}
    assert b"secret@x.org" not in env.content
