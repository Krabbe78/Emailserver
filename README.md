# MailHub – ein Zugang für alle E-Mail-Konten

> **Neu in diesem Repository: ProjektHub**, ein Projektmanagement-Tool vom Angebot bis zum Projektabschluss
> (Angebot, Auftragseingang, Auftragsabwicklung, Controlling, Rechnungsstellung) mit optionalen Schnittstellen zu
> PSI Penta, SAP S/4HANA, MS Planner, Microsoft 365, Evidanza und PSI Stundenbogen. Siehe
> [docs/projekthub/README.md](docs/projekthub/README.md) und das
> [Sicherheitskonzept](docs/projekthub/SICHERHEITSKONZEPT.md).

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
Bots (HTTPS) ─┼─▶ MailHub in der ─────┤
Du (/admin) ──┘   Cloud (24/7)        └─ SMTP ─▶ jeweiliges Konto     (nur nach Freigabe)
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

## Einrichtung ohne eigenen Rechner (Cloud, empfohlen)

Der MailHub läuft rund um die Uhr bei **Fly.io** (Rechenzentrum Frankfurt, ca. 3–5 € im Monat).
Alles Weitere erledigst du im Browser, auch am Handy. Konten und App-Passwörter trägst du in der
Weboberfläche ein, Freigaben erteilst du dort ebenfalls. Claude greift über einen Connector direkt
auf den MailHub zu.

1. **Fly.io-Konto** anlegen (fly.io, Zahlungsmittel hinterlegen).
   Unter *Account › Access Tokens* einen Token erstellen.
2. **Zwei Zufallsschlüssel** erzeugen, je mindestens 32 Zeichen, z. B. mit einem Passwortmanager:
   einen als Admin-Token (zum Anmelden) und einen als Verschlüsselungsschlüssel.
3. In **GitHub** unter *Settings › Secrets and variables › Actions* anlegen:
   * Secrets: `FLY_API_TOKEN`, `MAILHUB_ADMIN_TOKEN`, `MAILHUB_SECRET_KEY`,
     optional `MAILHUB_NOTIFY_WEBHOOK` (siehe Push-Benachrichtigung)
   * Variable: `FLY_APP_NAME`, z. B. `mailhub-timo-7k2` (wird Teil der Adresse)
4. Unter *Actions › Deploy to Fly.io › Run workflow* starten. Danach läuft das Deployment auch bei
   jedem Push auf `main` automatisch. Beim ersten Lauf werden App und Speicher angelegt.
5. `https://<FLY_APP_NAME>.fly.dev/admin` öffnen, mit dem Admin-Token anmelden und unter
   **Konten** jede Adresse hinzufügen. Dafür reichen Anbieter, Adresse und App-Passwort, die
   Verbindung wird vor dem Speichern getestet.
6. Unter **Bots** einen Zugang für Claude anlegen und den Schlüssel notieren (siehe unten).

**Push-Benachrichtigung bei Freigaben:** App *ntfy* installieren, ein langes, zufälliges Topic
abonnieren und `https://ntfy.sh/<topic>` als `MAILHUB_NOTIFY_WEBHOOK` hinterlegen.

### App-Passwörter

Fast alle Anbieter verlangen ein **App-spezifisches Passwort** statt deines normalen Passworts:

| Anbieter | Wo | Hinweis |
|---|---|---|
| iCloud | appleid.apple.com → Anmeldung & Sicherheit → App-spezifische Passwörter | Benutzername = Apple-ID-Mailadresse |
| Gmail | myaccount.google.com → Sicherheit → App-Passwörter | 2-Faktor muss aktiv sein |
| GMX / web.de | Einstellungen → POP3/IMAP-Abruf aktivieren | ggf. App-Passwort bei 2FA |
| Outlook/Hotmail | ⚠️ Microsoft erlaubt für private Konten kein Passwort-IMAP mehr (nur OAuth) | Weiterleitung an ein anderes Konto als Umweg |

Die Passwörter liegen verschlüsselt in der Datenbank. Der Schlüssel `MAILHUB_SECRET_KEY` existiert nur
als Secret beim Hoster.

### Alternative: eigener Server (VPS)

Auf einem kleinen VPS (z. B. Hetzner, ab ca. 4 € im Monat) mit Docker:

```bash
cp .env.example .env    # MAILHUB_ADMIN_TOKEN, MAILHUB_SECRET_KEY, MAILHUB_DOMAIN eintragen
docker compose up -d --build     # inkl. automatischem HTTPS über Caddy
```

Ohne eigene Domain funktioniert `MAILHUB_DOMAIN=<ip-mit-bindestrichen>.sslip.io`, z. B. `49-12-1-2.sslip.io`.

Konten können statt über die Weboberfläche auch in `config/accounts.yaml` stehen (Vorlage:
`config/accounts.example.yaml`, Passwörter dann als `MAILHUB_PW_<ID>` in `.env`). Das eignet sich
für Server, die du per Datei verwaltest. Bei Fly.io geht das auch als Secret `MAILHUB_ACCOUNTS_YAML`.

### Lokal zum Ausprobieren

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
set -a; . ./.env; set +a
python -m mailhub            # http://127.0.0.1:8000/admin
```

### Verwaltungsoberfläche

`https://<deine-adresse>/admin`, funktioniert auch auf dem Handy:

* **Freigaben**: Entwürfe prüfen, bearbeiten (Absender, Empfänger, Betreff, Text), dann *Freigeben & senden* oder *Ablehnen*
* **Postfächer**: alle Konten durchsehen, lesen, verschieben, löschen, selbst antworten
* **Konten**: Adressen hinzufügen, ändern, testen, entfernen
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

### Claude (MCP), läuft im Server

Der MailHub stellt selbst einen MCP-Endpunkt bereit. Für Claude gelten dieselben Rechte und dieselbe
Freigabepflicht wie für jeden anderen Bot. Senden kann Claude also nie, nur entwerfen.

* **Claude-App (claude.ai, Desktop, Handy):** *Einstellungen › Connectors › Eigenen Connector hinzufügen*,
  URL: `https://<deine-adresse>/mcp/<bot-schlüssel>`
  (Den Schlüssel trägst du in die URL ein, weil der Connector keine eigenen Header unterstützt. Die
  Adresse also wie ein Passwort behandeln. Der Schlüssel wird aus den Server-Logs entfernt.)
* **Claude Code / Clients mit Header-Unterstützung:**
  `claude mcp add --transport http mailhub https://<deine-adresse>/mcp --header "Authorization: Bearer mh_…"`
* **Lokal über stdio** (optional): `MAILHUB_URL=… MAILHUB_API_KEY=mh_… python -m mailhub.mcp_server`

Das Admin-Token wird am MCP-Endpunkt bewusst abgelehnt. Dort sind nur Bot-Schlüssel erlaubt.

Werkzeuge: `list_accounts`, `list_folders`, `list_messages`, `list_all_inboxes`, `read_message`,
`move_messages`, `delete_messages`, `set_flags`, `draft_reply`, `draft_new_mail`,
`outbox_status`, `cancel_draft`.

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

* App-Passwörter liegen verschlüsselt in der Datenbank (Fernet, Schlüssel nur als Secret beim Hoster) oder als Umgebungsvariable, nie im Klartext in Dateien.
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
