"""MCP-Zugang für Claude & andere KI-Agenten.

Zwei Betriebsarten, beide mit denselben Rechten und derselben Freigabepflicht wie jeder Bot
(Versenden ist über MCP NICHT möglich, nur Entwürfe zur Freigabe):

1. **Eingebaut im Server (empfohlen, kein eigener Rechner nötig):**
   `https://<domain>/mcp` mit Header `Authorization: Bearer mh_…`
   oder für Clients ohne Header-Option: `https://<domain>/mcp/mh_…`
   Wird automatisch von `mailhub.api` bereitgestellt.

2. **Lokal über stdio** (z. B. Claude Desktop):
   MAILHUB_URL=https://<domain> MAILHUB_API_KEY=mh_… python -m mailhub.mcp_server
"""
from __future__ import annotations

import os
from typing import Any, Callable

import httpx

try:  # mcp >= 2
    from mcp.server.mcpserver import Context, MCPServer as _Server
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import Context, FastMCP as _Server

INSTRUCTIONS = (
    "Zugriff auf alle freigegebenen E-Mail-Konten des Besitzers. Zuerst list_accounts aufrufen. "
    "Nachrichten werden über (account_id, folder, uid) adressiert. Antworten und neue Mails landen "
    "im Postausgang und werden erst nach Freigabe durch den Besitzer versendet."
)


def _request_headers(ctx: Context | None) -> dict[str, str]:
    """HTTP-Header der aktuellen MCP-Anfrage (leer bei stdio)."""
    if ctx is None:
        return {}
    try:
        rc = ctx.request_context
    except Exception:
        return {}
    for getter in (lambda: rc.headers, lambda: rc.transport.headers, lambda: rc.request.headers):
        try:
            h = getter()
        except Exception:
            continue
        if h:
            return {k.lower(): v for k, v in dict(h).items()}
    return {}


def build_mcp(asgi_app: Callable | None = None) -> Any:
    """Erzeugt den MCP-Server.

    asgi_app gesetzt  → Aufrufe gehen intern (ohne Netzwerk) an die REST-API, Schlüssel aus
                        dem Authorization-Header der MCP-Anfrage.
    asgi_app = None   → Aufrufe gehen per HTTP an MAILHUB_URL mit MAILHUB_API_KEY (stdio).
    """
    mcp = _Server("mailhub", instructions=INSTRUCTIONS)

    def client(ctx: Context | None) -> httpx.AsyncClient:
        if asgi_app is not None:
            auth = _request_headers(ctx).get("authorization", "")
            if not auth:
                raise RuntimeError("Kein Bot-Schlüssel in der MCP-Anfrage")
            return httpx.AsyncClient(transport=httpx.ASGITransport(app=asgi_app), base_url="http://mailhub",
                                     headers={"Authorization": auth}, timeout=120)
        url = os.environ.get("MAILHUB_URL", "http://127.0.0.1:8000").rstrip("/")
        key = os.environ.get("MAILHUB_API_KEY", "")
        if not key:
            raise RuntimeError("MAILHUB_API_KEY ist nicht gesetzt")
        return httpx.AsyncClient(base_url=url, headers={"Authorization": f"Bearer {key}"}, timeout=120)

    async def call(ctx: Context | None, method: str, path: str, **kw):
        async with client(ctx) as c:
            r = await c.request(method, path, **kw)
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail", r.text)
            except Exception:
                detail = r.text
            raise RuntimeError(f"MailHub {r.status_code}: {detail}")
        return r.json()

    @mcp.tool()
    async def list_accounts(ctx: Context) -> list:
        """Alle E-Mail-Konten, auf die dieser Bot Zugriff hat."""
        return await call(ctx, "GET", "/api/accounts")

    @mcp.tool()
    async def list_folders(account_id: str, ctx: Context) -> list:
        """Ordner eines Kontos (z. B. INBOX, Archiv, Papierkorb)."""
        return await call(ctx, "GET", f"/api/accounts/{account_id}/folders")

    @mcp.tool()
    async def list_messages(account_id: str, ctx: Context, folder: str = "INBOX", limit: int = 25,
                            offset: int = 0, unseen_only: bool = False, search: str | None = None,
                            since: str | None = None) -> dict:
        """Nachrichtenliste (neueste zuerst). search = Volltextsuche, since = YYYY-MM-DD."""
        params: dict = {"folder": folder, "limit": limit, "offset": offset, "unseen": unseen_only}
        if search:
            params["q"] = search
        if since:
            params["since"] = since
        return await call(ctx, "GET", f"/api/accounts/{account_id}/messages", params=params)

    @mcp.tool()
    async def list_all_inboxes(ctx: Context, limit: int = 10, unseen_only: bool = True) -> dict:
        """Neueste Nachrichten aller freigegebenen Konten auf einmal."""
        return await call(ctx, "GET", "/api/messages", params={"limit": limit, "unseen": unseen_only})

    @mcp.tool()
    async def read_message(account_id: str, uid: int, ctx: Context, folder: str = "INBOX") -> dict:
        """Komplette Nachricht lesen (Text, Kopfzeilen, Anhangsliste). Markiert NICHT als gelesen."""
        msg = await call(ctx, "GET", f"/api/accounts/{account_id}/messages/{uid}", params={"folder": folder})
        msg.pop("html", None)  # Text reicht für Agenten, spart Kontext
        return msg

    @mcp.tool()
    async def move_messages(account_id: str, uids: list[int], target_folder: str, ctx: Context,
                            folder: str = "INBOX") -> dict:
        """Nachrichten in einen anderen Ordner verschieben."""
        return await call(ctx, "POST", f"/api/accounts/{account_id}/move",
                          json={"uids": uids, "target": target_folder, "folder": folder})

    @mcp.tool()
    async def delete_messages(account_id: str, uids: list[int], ctx: Context, folder: str = "INBOX",
                              permanent: bool = False) -> dict:
        """Nachrichten löschen (Standard: in den Papierkorb verschieben)."""
        return await call(ctx, "POST", f"/api/accounts/{account_id}/delete",
                          json={"uids": uids, "folder": folder, "permanent": permanent})

    @mcp.tool()
    async def set_flags(account_id: str, uids: list[int], ctx: Context, folder: str = "INBOX",
                        add: list[str] | None = None, remove: list[str] | None = None) -> dict:
        r"""Flags setzen/entfernen: \Seen (gelesen), \Flagged (markiert), \Answered."""
        return await call(ctx, "POST", f"/api/accounts/{account_id}/flags",
                          json={"uids": uids, "folder": folder, "add": add or [], "remove": remove or []})

    @mcp.tool()
    async def draft_reply(account_id: str, uid: int, body: str, ctx: Context, folder: str = "INBOX",
                          reply_all: bool = False, include_quote: bool = True, note_for_owner: str = "") -> dict:
        """Antwort entwerfen. Wird vom passenden Konto/Alias gesendet, aber ERST nach Freigabe durch den Besitzer."""
        return await call(ctx, "POST", f"/api/accounts/{account_id}/messages/{uid}/reply",
                          json={"body": body, "folder": folder, "reply_all": reply_all,
                                "include_quote": include_quote, "note": note_for_owner})

    @mcp.tool()
    async def draft_new_mail(account_id: str, to: list[str], subject: str, body: str, ctx: Context,
                             cc: list[str] | None = None, note_for_owner: str = "") -> dict:
        """Neue Mail entwerfen. Versand erst nach Freigabe durch den Besitzer."""
        return await call(ctx, "POST", "/api/outbox",
                          json={"account_id": account_id, "to": to, "cc": cc or [], "subject": subject,
                                "body": body, "note": note_for_owner})

    @mcp.tool()
    async def outbox_status(ctx: Context, status: str | None = None) -> list:
        """Eigene Entwürfe und deren Status (pending, sent, rejected, failed, cancelled)."""
        return await call(ctx, "GET", "/api/outbox", params={"status": status} if status else None)

    @mcp.tool()
    async def cancel_draft(outbox_id: int, ctx: Context) -> dict:
        """Eigenen, noch nicht freigegebenen Entwurf zurückziehen."""
        return await call(ctx, "POST", f"/api/outbox/{outbox_id}/cancel")

    return mcp


def main() -> None:
    build_mcp(None).run()


if __name__ == "__main__":
    main()
