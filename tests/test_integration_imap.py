"""Ende-zu-Ende-Test gegen einen echten IMAP-Server (z. B. lokales Dovecot) und lokalen SMTP.

Wird nur ausgeführt, wenn MAILHUB_IT_IMAP=host:port gesetzt ist (Klartext-IMAP,
Login mit beliebigem Benutzer und Passwort aus MAILHUB_IT_PASSWORD).
"""
import os
import time

import pytest
from fastapi.testclient import TestClient
from imapclient import IMAPClient

from mailhub.api import create_app
from mailhub.config import Account, Settings
from mailhub.db import Store
from mailhub.mail import MailBackend

IT = os.environ.get("MAILHUB_IT_IMAP")
pytestmark = pytest.mark.skipif(not IT, reason="MAILHUB_IT_IMAP nicht gesetzt")
ADMIN = "b" * 32


@pytest.fixture
def setup(monkeypatch):
    from aiosmtpd.controller import Controller
    host, port = IT.split(":")
    user = f"it{int(time.time() * 1000)}@test.local"
    monkeypatch.setenv("MAILHUB_PW_IT", os.environ.get("MAILHUB_IT_PASSWORD", "geheim"))
    acc = Account(id="it", email=user, aliases=["alias@test.local"], username=user, password_env="MAILHUB_PW_IT",
                  imap_host=host, imap_port=int(port), imap_ssl=False,
                  smtp_host="127.0.0.1", smtp_port=8026, smtp_security="none", smtp_auth=False)
    # Testnachrichten einspielen
    c = IMAPClient(host, port=int(port), ssl=False)
    c.login(user, os.environ["MAILHUB_PW_IT"])
    for i in range(3):
        c.append("INBOX", (f"From: Alice <alice@example.org>\r\nTo: alias@test.local\r\nSubject: Testmail {i} äöü\r\n"
                           f"Message-ID: <it{i}@example.org>\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
                           f"Inhalt {i} – Grüße\r\n").encode())
    c.logout()
    received = []

    class Handler:
        async def handle_DATA(self, server, session, envelope):
            received.append(envelope)
            return "250 OK"

    ctrl = Controller(Handler(), hostname="127.0.0.1", port=8026)
    ctrl.start()
    app = create_app(Settings(admin_token=ADMIN, db_path=":memory:", accounts_file=""), {"it": acc},
                     Store(":memory:"), MailBackend(timeout=5))
    yield TestClient(app), received, acc
    ctrl.stop()


def test_full_flow(setup):
    c, received, acc = setup
    h = {"Authorization": f"Bearer {ADMIN}"}
    folders = {f["name"] for f in c.get("/api/accounts/it/folders", headers=h).json()}
    assert {"INBOX", "Trash", "Sent", "Archiv"} <= folders

    lst = c.get("/api/accounts/it/messages", headers=h).json()
    assert lst["total"] == 3
    uids = [m["uid"] for m in lst["messages"]]
    assert lst["messages"][0]["subject"] == "Testmail 2 äöü"

    msg = c.get(f"/api/accounts/it/messages/{uids[0]}", headers=h).json()
    assert "Grüße" in msg["text"] and "\\Seen" not in msg["flags"]

    assert c.get("/api/accounts/it/messages", params={"q": "Inhalt 1"}, headers=h).json()["total"] == 1

    assert c.post("/api/accounts/it/move", json={"uids": [uids[2]], "target": "Archiv"}, headers=h).status_code == 200
    assert c.get("/api/accounts/it/messages", params={"folder": "Archiv"}, headers=h).json()["total"] == 1

    r = c.post("/api/accounts/it/delete", json={"uids": [uids[1]]}, headers=h).json()
    assert r["result"] == "moved_to:Trash"
    assert c.get("/api/accounts/it/messages", params={"folder": "Trash"}, headers=h).json()["total"] == 1

    item = c.post(f"/api/accounts/it/messages/{uids[0]}/reply", json={"body": "Danke!"}, headers=h).json()
    assert item["from_addr"] == "alias@test.local"
    sent = c.post(f"/api/admin/outbox/{item['id']}/approve", headers=h)
    assert sent.status_code == 200, sent.text
    assert received and received[0].rcpt_tos == ["alice@example.org"]
    # Kopie im Gesendet-Ordner + Original als beantwortet markiert
    assert c.get("/api/accounts/it/messages", params={"folder": "Sent"}, headers=h).json()["total"] == 1
    msg = c.get(f"/api/accounts/it/messages/{uids[0]}", headers=h).json()
    assert "\\Answered" in msg["flags"]
