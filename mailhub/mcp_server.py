"""MCP-Server für Claude & andere KI-Agenten.

Spricht über die REST-API mit dem MailHub, authentifiziert mit einem Bot-Schlüssel.
Damit gelten exakt dieselben Rechte und dieselbe Freigabepflicht wie für jeden Bot:
Versenden ist über MCP NICHT möglich – nur Entwürfe zur Freigabe.

Umgebung:
  MAILHUB_URL      z. B. https://mail.example.com
  MAILHUB_API_KEY  Bot-Schlüssel (mh_...)

Start:
  python -m mailhub.mcp_server                 # stdio (Claude Desktop / Claude Code)
  python -m mailhub.mcp_server --http 8765     # Streamable HTTP
"""
from __future__ import annotations

import os
import sys

import httpx

try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server

INSTRUCTIONS = (
    "Zugriff auf alle freigegebenen E-Mail-Konten des Besitzers. Zuerst list_accounts aufrufen. "
    "Nachrichten werden über (account_id, folder, uid) adressiert. Antworten und neue Mails landen "
    "im Postausgang und werden erst nach Freigabe durch den Besitzer versendet."
)

mcp = _Server("mailhub", instructions=INSTRUCTIONS)


def _client() -> httpx.Client:
    url = os.environ.get("MAILHUB_URL", "http://127.0.0.1:8000").rstrip("/")
    key = os.environ.get("MAILHUB_API_KEY", "")
    if not key:
        raise RuntimeError("MAILHUB_API_KEY ist nicht gesetzt")
    return httpx.Client(base_url=url, headers={"Authorization": f"Bearer {key}"}, timeout=90)


def _call(method: str, path: str, **kw):
    with _client() as c:
        r = c.request(method, path, **kw)
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail", r.text)
        except Exception:
            detail = r.text
        raise RuntimeError(f"MailHub {r.status_code}: {detail}")
    return r.json()


@mcp.tool()
def list_accounts() -> list:
    """Alle E-Mail-Konten, auf die dieser Bot Zugriff hat."""
    return _call("GET", "/api/accounts")


@mcp.tool()
def list_folders(account_id: str) -> list:
    """Ordner eines Kontos (z. B. INBOX, Archiv, Papierkorb)."""
    return _call("GET", f"/api/accounts/{account_id}/folders")


@mcp.tool()
def list_messages(account_id: str, folder: str = "INBOX", limit: int = 25, offset: int = 0,
                  unseen_only: bool = False, search: str | None = None, since: str | None = None) -> dict:
    """Nachrichtenliste (neueste zuerst). search = Volltextsuche, since = YYYY-MM-DD."""
    params = {"folder": folder, "limit": limit, "offset": offset, "unseen": unseen_only}
    if search:
        params["q"] = search
    if since:
        params["since"] = since
    return _call("GET", f"/api/accounts/{account_id}/messages", params=params)


@mcp.tool()
def list_all_inboxes(limit: int = 10, unseen_only: bool = True) -> dict:
    """Neueste Nachrichten aller freigegebenen Konten auf einmal."""
    return _call("GET", "/api/messages", params={"limit": limit, "unseen": unseen_only})


@mcp.tool()
def read_message(account_id: str, uid: int, folder: str = "INBOX") -> dict:
    """Komplette Nachricht lesen (Text, Kopfzeilen, Anhangsliste). Markiert NICHT als gelesen."""
    msg = _call("GET", f"/api/accounts/{account_id}/messages/{uid}", params={"folder": folder})
    msg.pop("html", None)  # Text reicht für Agenten, spart Kontext
    return msg


@mcp.tool()
def move_messages(account_id: str, uids: list[int], target_folder: str, folder: str = "INBOX") -> dict:
    """Nachrichten in einen anderen Ordner verschieben."""
    return _call("POST", f"/api/accounts/{account_id}/move",
                 json={"uids": uids, "target": target_folder, "folder": folder})


@mcp.tool()
def delete_messages(account_id: str, uids: list[int], folder: str = "INBOX", permanent: bool = False) -> dict:
    """Nachrichten löschen (Standard: in den Papierkorb verschieben)."""
    return _call("POST", f"/api/accounts/{account_id}/delete",
                 json={"uids": uids, "folder": folder, "permanent": permanent})


@mcp.tool()
def set_flags(account_id: str, uids: list[int], folder: str = "INBOX", add: list[str] | None = None,
              remove: list[str] | None = None) -> dict:
    r"""Flags setzen/entfernen: \Seen (gelesen), \Flagged (markiert), \Answered."""
    return _call("POST", f"/api/accounts/{account_id}/flags",
                 json={"uids": uids, "folder": folder, "add": add or [], "remove": remove or []})


@mcp.tool()
def draft_reply(account_id: str, uid: int, body: str, folder: str = "INBOX", reply_all: bool = False,
                include_quote: bool = True, note_for_owner: str = "") -> dict:
    """Antwort entwerfen. Wird vom passenden Konto/Alias gesendet – aber ERST nach Freigabe durch den Besitzer."""
    return _call("POST", f"/api/accounts/{account_id}/messages/{uid}/reply",
                 json={"body": body, "folder": folder, "reply_all": reply_all,
                       "include_quote": include_quote, "note": note_for_owner})


@mcp.tool()
def draft_new_mail(account_id: str, to: list[str], subject: str, body: str, cc: list[str] | None = None,
                   note_for_owner: str = "") -> dict:
    """Neue Mail entwerfen. Versand erst nach Freigabe durch den Besitzer."""
    return _call("POST", "/api/outbox", json={"account_id": account_id, "to": to, "cc": cc or [],
                                              "subject": subject, "body": body, "note": note_for_owner})


@mcp.tool()
def outbox_status(status: str | None = None) -> list:
    """Eigene Entwürfe und deren Status (pending, sent, rejected, failed, cancelled)."""
    return _call("GET", "/api/outbox", params={"status": status} if status else None)


@mcp.tool()
def cancel_draft(outbox_id: int) -> dict:
    """Eigenen, noch nicht freigegebenen Entwurf zurückziehen."""
    return _call("POST", f"/api/outbox/{outbox_id}/cancel")


def main() -> None:
    if "--http" in sys.argv:
        port = int(sys.argv[sys.argv.index("--http") + 1])
        try:
            mcp.run(transport="streamable-http", host="127.0.0.1", port=port)
        except TypeError:  # mcp 1.x: Host/Port über settings
            mcp.settings.port = port
            mcp.run(transport="streamable-http")
    else:
        mcp.run()


if __name__ == "__main__":
    main()
