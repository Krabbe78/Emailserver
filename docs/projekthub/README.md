# ProjektHub – Projektmanagement vom Angebot bis zum Projektabschluss

Der ProjektHub führt jedes Projekt durch einen festen, prüfbaren Prozess mit fünf Phasen und
40 Schritten. Jeder Schritt hat Eingabemasken, automatische Abgleiche, erzeugte Dokumente,
E-Mail-Entwürfe und optionale Schnittstellen. Abgeschlossen wird ein Schritt erst, wenn seine Prüfung
bestanden ist. Abweichungen lassen sich nur mit schriftlicher Begründung übersteuern; das landet im Audit-Log.

```
Weboberfläche (Browser)  ──HTTPS──▶  ProjektHub (FastAPI, SQLite)  ──(optional, Allowlist)──▶
   Vertrieb · PL · Einkauf ·            Prozess · Abgleiche · Controlling       PSI Penta · SAP S/4HANA ·
   Controlling · Orderhandling          Dokumente · Postausgang · Audit         MS Planner · Microsoft 365 ·
                                                                                Evidanza · PSI Stundenbogen ·
                                                                                Konfiguratoren · PxCC · MailHub · KI
```

## Prozess (Abbildung der Anforderungen)

| Nr. | Anforderung | Umsetzung im ProjektHub |
|---|---|---|
| **1** | **Angebot** | |
| 1.1 | TAB-Konfiguration (Website) | Übernahme per Konfigurations-ID (Schnittstelle *TAB-Konfigurator*) oder manuelle Positionsliste |
| 1.1.1 | Abgleich mit Konfigurator MOD | MOD-Stückliste abrufen, automatischer Positionsabgleich (Menge, fehlend, zusätzlich) |
| 1.1.2 | Bei Arealnetz: Konfigurator TAB-Schrank | nur wenn Merkmal *Arealnetz* gesetzt, sonst „entfällt“ |
| 1.1.2.1 | Angebot PxCC anfragen | Anfrage über Schnittstelle oder E-Mail-Entwurf; Angebotseingang erfassen; ohne Eingang keine Kalkulation |
| 1.1.3 | Abgleich mit Dienstleistungskonfigurator | Dienstleistungen aus TAB-Konfiguration ↔ DL-Konfigurator inkl. Preis |
| 1.1.4 | Angebot externer Dienstleister | nur mit Merkmal *Externe Dienstleister* |
| 1.2 | Angebot mit Stundenbudget (nach Aufwand) | Angebot aus allen Quellen (Aufschlag auf Fremdleistung), Stundenbudget je Rolle → Projektbudget, Angebotsdokument |
| **2** | **Auftragseingang** | |
| 2.1 | Abgleich Bestellung mit Angebot | Bestellung erfassen; Abgleich mit einstellbarer Preistoleranz |
| 2.2 | Abgleich mit Verhandlungsprotokoll (wenn vorhanden) | nur mit Merkmal *Verhandlungsprotokoll* |
| 2.3 | (Auswahl Projektleiter nach Auslastung) | optionaler Schritt, gleiche Logik wie 3.1 |
| 2.4 | Auftragsbestätigung | AB-Dokument, Auftrag in PSI Penta, E-Mail-Entwurf an Kunden |
| **3** | **Auftragsabwicklung** | |
| 3.1 | Auswahl Projektleiter (nach Auslastung) | Vorschlag = geringste Auslastung (offene PL-Stunden ÷ Kapazität im Planungshorizont, inkl. neuem Projekt) |
| 3.2 | Kick-off-Termin | Termin, Ort, Teilnehmer, Einladung als Entwurf |
| 3.2.1 | Kick-off-Protokoll (Bedarfsabfrage) | Bedarf als Positionsliste + Protokolldokument |
| 3.2.2 | Kommunikationsübersicht | Kontakte, Kanäle, Eskalationsstufen, Statusberichts-Empfänger → Dokument |
| 3.3 | Abgleich Bedarf mit Auftrag | ermittelt Mehrbedarf automatisch und aktiviert 3.4 |
| 3.4 | Neues Angebot (wenn Bedarf > Auftrag) | Nachtragsangebot aus dem Mehrbedarf + Claim + E-Mail-Entwurf |
| 3.5.1 | Interne Bestellungen | Bestellung in SAP S/4HANA (OData API_PURCHASEORDER_PROCESS_SRV) |
| 3.5.2 | Externe Dienstleistungen | Beauftragung auf Basis des Dienstleister-Angebots |
| 3.5.3.1 | Lieferantenrechnung gegen Angebot prüfen | Positionsabgleich mit Toleranz (Einstellung `invoice_tolerance_pct`) |
| 3.5.3.2 | Rechnung freigeben | **Vier-Augen-Prinzip**: Freigebender ≠ Erfasser; Begründungspflicht bei Abweichung |
| 3.6 | Arbeitsplatzpositionen in ERP | Stundenpositionen → PSI Penta |
| 3.7 | Terminplan nach Liefertermin (MS Planner, Projektvorlage) | Vorlage `planner_template` (relativ zu Start/Liefertermin) → Plan, Buckets, Aufgaben in Planner |
| 3.8 | Projektinformationen beim Kunden einfordern | Anforderungen mit Frist, Erinnerung bei Überfälligkeit |
| 3.9 | Inbetriebnahme begleiten | IBN-Protokoll |
| 3.9.1 | Rückmeldung Stundenbudget vom Service | Anfrage an den Service + Erfassung der Service-Stunden |
| **4** | **Projektcontrolling** (laufend) | |
| 4.1 | Magisches Dreieck | Leistung (Umfang/offene Punkte), Zeit (SPI), Kosten (CPI, EAC) mit Ampeln; Snapshot-Dokument; Export an Evidanza; Stundenimport aus PSI Stundenbogen |
| 4.2 | Claiming ab Limit (Standard 80 %, einstellbar) oder bei Änderung/Ergänzung | automatischer Claim-Entwurf + Benachrichtigung bei Schwelle; manuelle Claims; Status an Kunde/angenommen/abgelehnt; angenommene Claims erhöhen das Budget |
| 4.3 | Wiederkehrende Statusinformation (Intervall einstellbar) | Hintergrundjob erzeugt fällige Berichte als Entwurf; optional KI-Formulierung |
| 4.4 | Abnahme durch Abnahmeprotokoll | Protokoll (abgenommen / mit Mängeln / verweigert); Verweigerung blockiert die Rechnung |
| **5** | **Rechnungsstellung** | |
| 5.1 | Abgleich Soll-Ist | Material (Auftrag ↔ Bestellungen), Stunden (Budget ↔ Ist), Nachträge |
| 5.2 | Abschlussbericht (ASB) an Orderhandling | ASB-Dokument, PSI Penta, E-Mail an Orderhandling |
| 5.3 | Rechnung prüfen durch Projektleiter | Rechnungsentwurf (Stunden nach Aufwand + angenommene Nachträge); **nur der zugewiesene PL** darf prüfen |
| 5.4 | Rechnungsversand | PSI Penta oder E-Mail-Entwurf |
| 5.5.1 | Projektreview | Lessons learned + Kennzahlen |
| 5.5.2 | E-Mails sortiert ablegen | MailHub oder Microsoft 365: Mails mit Projektnummer → `Projekte/<Nr>` |
| 5.5.3 | MS Planner-Aufgaben kontrollieren und abschließen | offene Aufgaben auflisten und abschließen; danach ist das Projekt **abgeschlossen** |

## Rollen

| Rolle | Darf |
|---|---|
| vertrieb | Projekte anlegen, Angebot, Auftragseingang, PL zuweisen, E-Mails freigeben, KI nutzen |
| projektleiter | Auftragsabwicklung, Controlling, Rechnung prüfen (nur eigene Projekte), Stunden buchen |
| einkauf | Bestellungen, Lieferantenrechnungen prüfen und freigeben (4-Augen) |
| controlling | Controlling, Claims, Audit-Log lesen |
| orderhandling | Auftragseingang, Rechnungsstellung |
| service | Stunden buchen |
| admin | Benutzer, Schnittstellen, Einstellungen, Audit; **keine** fachlichen Rechte (Funktionstrennung) |
| leser | nur lesen |

## Schnittstellen (alle optional, Standard: aus)

Jede Schnittstelle hat drei Zustände: **aus** (Schritt manuell, nur Dokumentation), **simulation**
(Testdaten für Schulung und Abnahme) und **live**. Live-Aufrufe gehen nur über HTTPS und nur an Hosts in
`PROJEKTHUB_OUTBOUND_ALLOWLIST`. Secrets werden verschlüsselt gespeichert und nie ausgegeben.

| Schnittstelle | Zweck | Technik live |
|---|---|---|
| PSI Penta | Auftrag, Arbeitsplatzpositionen, ASB, Rechnung | REST-Fassade (Pfade je Operation konfigurierbar) |
| SAP S/4HANA | interne Bestellungen | OData `API_PURCHASEORDER_PROCESS_SRV` mit CSRF-Token, Basic Auth |
| MS Planner | Terminplan, Abschlusskontrolle | Microsoft Graph (`/planner/plans`, `/buckets`, `/tasks`), Client-Credentials |
| Microsoft 365 | Dokumentablage (SharePoint), Mailversand, Mailablage | Microsoft Graph (`/drives`, `/users/{mb}/sendMail`, `mailFolders`) |
| Evidanza | Controlling-Kennzahlen | REST-Fassade |
| PSI Stundenbogen | Stundenimport (dublettenfrei über externe ID) | REST-Fassade |
| TAB-/MOD-/TAB-Schrank-/DL-Konfigurator, PxCC | Angebotsphase | REST-Fassade |
| MailHub | Versand & Ablage über die bestehenden Postfächer (dieses Repo) | MailHub-API mit Bot-Schlüssel |
| KI (Claude) | Statusberichte formulieren | Anthropic API, siehe Sicherheitskonzept |

Für REST-Fassaden: `config = {"base_url": "https://…", "auth": "bearer|basic|header:X-Api-Key",
"paths": {"create_order": "/v2/auftraege"}}`, Secret = Token bzw. `benutzer:passwort`.

## Betrieb

```bash
pip install -r requirements-projekthub.txt
export PROJEKTHUB_SECRET_KEY="$(python -c 'import secrets;print(secrets.token_urlsafe(48))')"
export PROJEKTHUB_BOOTSTRAP_ADMIN_PASSWORD='Erst-Passwort-2026!'
python -m projekthub          # http://127.0.0.1:8100
```

Mit Docker und automatischem HTTPS: `.env.projekthub.example` nach `.env.projekthub` kopieren und ausfüllen,
dann `docker compose -f docker-compose.projekthub.yml --env-file .env.projekthub up -d`.

Erste Anmeldung als `admin`: Passwort ändern, 2FA einrichten, Benutzer mit Fachrollen anlegen, unter
*Einstellungen* die E-Mail-Adressen (Orderhandling, Service, PxCC), den Mailkanal und die Planner-Vorlage
festlegen und die gewünschten Schnittstellen aktivieren.

Hintergrundjobs laufen alle `PROJEKTHUB_SCHEDULER_SECONDS` Sekunden: Claiming-Prüfung, fällige
Statusberichte, Erinnerungen bei überfälligen Kundeninformationen. Sie lassen sich auch über
`POST /api/jobs/run` auslösen. Die API-Dokumentation liegt unter `/api/docs`.

**Datensicherung:** Die SQLite-Datei (`PROJEKTHUB_DB`) täglich sichern, z. B. mit
`sqlite3 projekthub.sqlite3 ".backup backup.sqlite3"`. Den `PROJEKTHUB_SECRET_KEY` getrennt davon im
Passwort-Tresor aufbewahren, denn ohne ihn sind Schnittstellen-Secrets und 2FA-Schlüssel nicht lesbar.
