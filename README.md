# MailHub – ein Zugang für alle E-Mail-Konten

MailHub bündelt alle deine Mailadressen (iCloud, Gmail, GMX, web.de, eigene Domain, …)
hinter **einer** abgesicherten Schnittstelle. Du und von dir freigegebene Bots (z. B. Claude)
können damit Mails **lesen, durchsuchen, verschieben, markieren, löschen und beantworten**.
Das passiert jeweils direkt im richtigen Konto.

**Versendet wird nichts ohne deine Freigabe.** Bots legen Antworten nur als Entwurf in den
Postausgang. Du prüfst sie in der Verwaltungsoberfläche, kannst sie bearbeiten und gibst sie frei.
Erst dann geht die Mail über das SMTP des jeweiligen Kontos raus, vom richtigen Absender (auch
vom Alias). Eine Kopie landet in „Gesendet“, und das Original wird als beantwortet markiert.

```
Claude (MCP) ─┐                       ┌─ IMAP ─▶ iCloud, Gmail, GMX, …   (lesen/verwalten)
Bots (HTTPS) ─┼─▶ MailHub (Rechte, ───┤
Du (/admin) ──┘   Postausgang, Log)   └─ SMTP ─▶ jeweiliges Konto     (nur nach Freigabe)
```

> MailHub ist **kein** eigener Mailserver mit eigenen Domains/MX-Einträgen. Er verbindet sich mit
> deinen bestehenden Postfächern. Deine Adressen und Zustellbarkeit bleiben unverändert.

## Funktionen

| Funktion | Besitzer | Bot (nach Freigabe) |
|---|---|---|
| Konten, Ordner, Mails lesen und suchen | ✅ | Scope `read` |
| Verschieben, Flags (gelesen/markiert), Löschen in den Papierkorb, Ordner anlegen | ✅ | Scope `manage` |
| Endgültig löschen | ✅ | Scope `delete_permanent` |
| Antwort oder neue Mail **entwerfen** | ✅ | Scope `draft` |
| **Senden** (Freigabe im Postausgang) | ✅ | ❌ niemals |
| Bots freigeben/sperren, Audit-Log | ✅ | ❌ |

* Pro Bot legst du fest, welche **Konten** er sieht (z. B. nur `gmail`, oder `*` für alle).
* Ein Bot sieht nur **seine eigenen** Entwürfe im Postausgang.
* Jede Aktion (Lesen, Verschieben, Löschen, Senden …) steht im **Audit-Log**.
* Optional bekommst du eine **Push-Nachricht** bei neuen Freigabe-Anfragen (z. B. über die ntfy-App).

## Einrichtung

### 1. App-Passwörter besorgen

Für fast alle Anbieter brauchst du ein **App-spezifisches Passwort** statt deines normalen Passworts:

| Anbieter | Wo | Hinweis |
|---|---|---|
| iCloud | appleid.apple.com → Anmeldung & Sicherheit → App-spezifische Passwörter | Benutzername = Apple-ID-Mailadresse |
| Gmail | myaccount.google.com → Sicherheit → App-Passwörter | 2-Faktor muss aktiv sein |
| GMX / web.de | Einstellungen → POP3/IMAP-Abruf aktivieren | ggf. App-Passwort bei 2FA |
| Outlook/Hotmail | ⚠️ Microsoft erlaubt für private Konten kein Passwort-IMAP mehr (nur OAuth) | Weiterleitung an ein anderes Konto als Umweg |

### 2. Konfigurieren

```bash
cp config/accounts.example.yaml config/accounts.yaml   # Konten eintragen
cp .env.example .env                                   # Token + App-Passwörter eintragen
python -c 'import secrets; print(secrets.token_urlsafe(32))'   # → MAILHUB_ADMIN_TOKEN
```

Die Passwort-Variable heißt `MAILHUB_PW_<KONTO-ID>`, z. B. Konto-ID `icloud` → `MAILHUB_PW_ICLOUD`.

### 3. Starten

**Mit Docker (empfohlen, Server mit eigener Domain, automatisches HTTPS):**

```bash
# DNS: mail.example.com → IP des Servers; in .env MAILHUB_DOMAIN setzen
docker compose up -d --build
```

**Lokal ohne Docker:**

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
set -a; . ./.env; set +a
python -m mailhub            # http://127.0.0.1:8000/admin
```

Für Bots, die von außen zugreifen sollen, muss MailHub per **HTTPS** erreichbar sein, entweder
über den mitgelieferten Caddy oder z. B. über einen Cloudflare-/Tailscale-Tunnel.

### 4. Verwaltung

`https://<deine-domain>/admin` öffnen und mit dem Admin-Token anmelden:

* **Freigaben**: Entwürfe prüfen, bearbeiten (Absender, Empfänger, Betreff, Text), dann *Freigeben & senden* oder *Ablehnen*
* **Postfächer**: alle Konten durchsehen, lesen, verschieben, löschen, selbst antworten
* **Bots**: Anmeldungen freigeben, Rechte und Konten festlegen, Zugänge sperren
* **Verlauf**: Postausgang und vollständiges Protokoll

## Bots anbinden

### Variante A: Bot meldet sich selbst an („auf Anfrage“)

```bash
curl -X POST https://mail.example.com/api/bots/register \
  -H 'Content-Type: application/json' \
  -d '{"name":"Mein Bot","description":"Sortiert Rechnungen","contact":"…",
       "requested_scopes":["read","manage","draft"],"requested_accounts":["*"]}'
# → {"bot_id": 3, "status": "pending", "api_key": "mh_…"}
```

Der Schlüssel wird nur **einmal** angezeigt und funktioniert erst, wenn du die Anmeldung unter
*Bots* freigibst. Dabei kannst du Rechte und Konten noch einschränken.
Mit `MAILHUB_ALLOW_REGISTRATION=false` schaltest du die Selbst-Anmeldung ab.

### Variante B: Du legst den Bot direkt an

Unter *Bots → Bot direkt anlegen* bekommst du sofort einen aktiven Schlüssel.

### Claude (MCP)

MailHub bringt einen MCP-Server mit. Er nutzt die REST-API mit einem Bot-Schlüssel, deshalb gelten
für Claude dieselben Rechte und dieselbe Freigabepflicht wie für jeden anderen Bot.

Claude Desktop / Claude Code (`claude_desktop_config.json` bzw. `.mcp.json`):

```json
{
  "mcpServers": {
    "mailhub": {
      "command": "python",
      "args": ["-m", "mailhub.mcp_server"],
      "cwd": "/pfad/zu/Emailserver",
      "env": {
        "MAILHUB_URL": "https://mail.example.com",
        "MAILHUB_API_KEY": "mh_…"
      }
    }
  }
}
```

Werkzeuge: `list_accounts`, `list_folders`, `list_messages`, `list_all_inboxes`, `read_message`,
`move_messages`, `delete_messages`, `set_flags`, `draft_reply`, `draft_new_mail`,
`outbox_status`, `cancel_draft`.

Als HTTP-MCP-Server (für Remote-Clients): `python -m mailhub.mcp_server --http 8765`.

### REST-API (für alle anderen Bots)

Authentifizierung: `Authorization: Bearer <api_key>`. Interaktive Doku unter `/docs`.

| Methode | Pfad | Zweck |
|---|---|---|
| GET | `/api/me` | eigene Rechte |
| GET | `/api/accounts` | freigegebene Konten |
| GET | `/api/accounts/{id}/folders` | Ordner |
| GET | `/api/accounts/{id}/messages?folder=INBOX&q=…&unseen=true&since=2026-12-01` | Liste/Suche |
| GET | `/api/messages?unseen=true` | neueste Mails aller Konten |
| GET | `/api/accounts/{id}/messages/{uid}?folder=…` | Mail lesen |
| GET | `/api/accounts/{id}/messages/{uid}/attachments/{index}` | Anhang laden |
| POST | `/api/accounts/{id}/move` `{"uids":[…],"folder":"INBOX","target":"Archiv"}` | verschieben |
| POST | `/api/accounts/{id}/delete` `{"uids":[…],"permanent":false}` | löschen |
| POST | `/api/accounts/{id}/flags` `{"uids":[…],"add":["\\Seen"]}` | markieren |
| POST | `/api/accounts/{id}/messages/{uid}/reply` `{"body":"…","reply_all":false,"note":"…"}` | Antwort entwerfen |
| POST | `/api/outbox` `{"account_id":"…","to":[…],"subject":"…","body":"…"}` | neue Mail entwerfen |
| GET | `/api/outbox` | eigene Entwürfe und Status |
| POST | `/api/outbox/{id}/cancel` | Entwurf zurückziehen |

## Sicherheit

* App-Passwörter liegen nur in Umgebungsvariablen, nie in der Konfiguration oder Datenbank.
* Bot-Schlüssel werden nur als SHA-256-Hash gespeichert.
* Versand ist ausschließlich mit dem Admin-Token möglich. Ein Statuswechsel verhindert doppeltes Senden.
* Absender müssen zum Konto gehören (Hauptadresse oder eingetragener Alias). Adressen und
  Betreff werden gegen Header-Injection geprüft. Bcc landet nicht im Mail-Header.
* Die Verwaltungsoberfläche zeigt Mailinhalte nur als Text an, ohne HTML-Rendering und ohne Skripte.
* Betrieb nur hinter HTTPS. Das Admin-Token wie ein Master-Passwort behandeln.

## Tests

```bash
pip install -r requirements-dev.txt
pytest
# zusätzlich Ende-zu-Ende gegen einen echten IMAP-Server (z. B. lokales Dovecot):
MAILHUB_IT_IMAP=127.0.0.1:1143 MAILHUB_IT_PASSWORD=… pytest tests/test_integration_imap.py
```
