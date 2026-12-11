"""Prozessmodell: Phasen und Schritte vom Angebot bis zum Projektabschluss.

Jeder Schritt hat
  * cond      – Bedingung (Projekt-Flag); nicht zutreffende Schritte „entfallen“ automatisch
  * requires  – Vorgänger, die erledigt sein (oder entfallen) müssen
  * perm      – benötigtes Recht (siehe security.PERMISSIONS)
  * check     – Abschlussprüfung; liefert Befunde. „hard“-Befunde blockieren immer, übrige können
                mit schriftlicher Begründung übersteuert werden (wird im Audit-Log festgehalten).
  * actions   – Aktionen, die im Schritt angeboten werden (siehe actions.py)
"""
from __future__ import annotations

from .db import Store

PHASES = {
    "angebot": "1 Angebot",
    "auftragseingang": "2 Auftragseingang",
    "auftragsabwicklung": "3 Auftragsabwicklung",
    "projektcontrolling": "4 Projektcontrolling",
    "rechnungsstellung": "5 Rechnungsstellung",
    "abgeschlossen": "Abgeschlossen",
}

FLAGS = {
    "arealnetz": "Arealnetz (TAB-Schrank-Konfiguration & PxCC-Angebot erforderlich)",
    "externe_dienstleister": "Externe Dienstleister erforderlich",
    "verhandlungsprotokoll": "Verhandlungsprotokoll vorhanden",
    "mehrbedarf": "Bedarf > Auftrag (wird in 3.3 ermittelt)",
}


def S(key, title, phase, perm, requires=(), cond=None, hint="", actions=(), optional=False, group=False,
      continuous=False, check=None):
    return {"key": key, "title": title, "phase": phase, "perm": perm, "requires": list(requires), "cond": cond,
            "hint": hint, "actions": list(actions), "optional": optional, "group": group,
            "continuous": continuous, "check": check}


STEPS = [
    # ---------------------------------------------------------------- 1 Angebot
    S("1.1", "TAB-Konfiguration (Website)", "angebot", "phase.angebot",
      hint="Konfiguration von der Website übernehmen (Konfigurations-ID oder Positionsliste).",
      actions=["tab_import"], check="has_list:tab_konfiguration"),
    S("1.1.1", "Abgleich mit Konfigurator MOD", "angebot", "phase.angebot", ["1.1"],
      hint="Stückliste aus dem Konfigurator MOD abrufen und mit der TAB-Konfiguration abgleichen.",
      actions=["mod_abgleich"], check="compare:mod"),
    S("1.1.2", "Konfigurator TAB-Schrank (Arealnetz)", "angebot", "phase.angebot", ["1.1"], cond="arealnetz",
      hint="Bei Arealnetz: TAB-Schrank konfigurieren.", actions=["tab_schrank"], check="has_list:tab_schrank"),
    S("1.1.2.1", "Angebot PxCC anfragen", "angebot", "phase.angebot", ["1.1.2"], cond="arealnetz",
      hint="Anfrage an PxCC senden und das erhaltene Angebot erfassen.",
      actions=["pxcc_anfrage", "pxcc_erhalten"], check="pxcc"),
    S("1.1.3", "Abgleich mit Dienstleistungskonfigurator", "angebot", "phase.angebot", ["1.1"],
      hint="Dienstleistungen aus dem Dienstleistungskonfigurator abrufen und abgleichen.",
      actions=["dl_abgleich"], check="compare:dl"),
    S("1.1.4", "Angebot externer Dienstleister", "angebot", "phase.angebot", [], cond="externe_dienstleister",
      hint="Angebote externer Dienstleister erfassen (nur wenn erforderlich).",
      actions=["extern_angebot"], check="has_list:extern_angebot"),
    S("1.2", "Angebot mit Stundenbudget (nach Aufwand)", "angebot", "phase.angebot",
      ["1.1.1", "1.1.2.1", "1.1.3", "1.1.4"],
      hint="Angebot aus Konfigurationen erzeugen und das Stundenbudget je Rolle kalkulieren.",
      actions=["angebot_erstellen"], check="offer"),
    # ---------------------------------------------------------------- 2 Auftragseingang
    S("2.1", "Abgleich Bestellung mit Angebot", "auftragseingang", "phase.auftragseingang", ["1.2"],
      hint="Kundenbestellung erfassen; Abweichungen zum Angebot werden automatisch ermittelt.",
      actions=["bestellung_erfassen"], check="compare:bestellung"),
    S("2.2", "Abgleich mit Verhandlungsprotokoll", "auftragseingang", "phase.auftragseingang", ["2.1"],
      cond="verhandlungsprotokoll", hint="Vereinbarungen aus dem Verhandlungsprotokoll gegen die Bestellung prüfen.",
      actions=["verhandlung_abgleich"], check="compare:verhandlung"),
    S("2.3", "Auswahl Projektleiter (optional)", "auftragseingang", "pl.assign", ["2.1"], optional=True,
      hint="Optional schon hier: Projektleiter nach Auslastung vorschlagen lassen und zuweisen.",
      actions=["pl_zuweisen"], check="pl"),
    S("2.4", "Auftragsbestätigung", "auftragseingang", "phase.auftragseingang", ["2.1", "2.2"],
      hint="Auftragsbestätigung erzeugen, in PSI Penta anlegen und als Entwurf an den Kunden vorbereiten.",
      actions=["auftragsbestaetigung"], check="has_doc:auftragsbestaetigung"),
    # ---------------------------------------------------------------- 3 Auftragsabwicklung
    S("3.1", "Auswahl Projektleiter (nach Auslastung)", "auftragsabwicklung", "pl.assign", ["2.4"],
      hint="Vorschlag nach aktueller Auslastung (offene PL-Stunden ÷ Kapazität im Planungshorizont).",
      actions=["pl_zuweisen"], check="pl"),
    S("3.2", "Kick-off-Termin", "auftragsabwicklung", "phase.auftragsabwicklung", ["3.1"],
      hint="Termin und Teilnehmer festlegen; Einladung als Entwurf.", actions=["kickoff_termin"], check="data:kickoff_datum"),
    S("3.2.1", "Kick-off-Protokoll (Bedarfsabfrage)", "auftragsabwicklung", "phase.auftragsabwicklung", ["3.2"],
      hint="Bedarf des Kunden aufnehmen (Positionen) und Protokoll erzeugen.",
      actions=["kickoff_protokoll"], check="kickoff"),
    S("3.2.2", "Projektspezifische Kommunikationsübersicht", "auftragsabwicklung", "phase.auftragsabwicklung", ["3.2"],
      hint="Ansprechpartner, Kanäle und Eskalationsstufen pflegen und Übersicht erzeugen.",
      actions=["kontakt_hinzufuegen", "kommunikation"], check="kommunikation"),
    S("3.3", "Abgleich Bedarf mit Auftrag", "auftragsabwicklung", "phase.auftragsabwicklung", ["3.2.1"],
      hint="Ermittelt Mehrbedarf. Bedarf > Auftrag aktiviert Schritt 3.4.", actions=["bedarf_abgleich"],
      check="compare:bedarf"),
    S("3.4", "Neues Angebot (Bedarf > Auftrag)", "auftragsabwicklung", "phase.angebot", ["3.3"], cond="mehrbedarf",
      hint="Nachtragsangebot über den Mehrbedarf erzeugen (inkl. Claim).", actions=["nachtrag"],
      check="has_list:nachtragsangebot"),
    S("3.5", "Bestellungen auslösen", "auftragsabwicklung", "phase.einkauf", ["3.3"], group=True),
    S("3.5.1", "Interne Bestellungen auslösen", "auftragsabwicklung", "phase.einkauf", ["3.3"],
      hint="Material aus dem Auftrag intern bestellen (SAP S/4HANA).", actions=["bestellung_intern"],
      check="has_list:bestellung_intern"),
    S("3.5.2", "Externe Dienstleistungen bestellen", "auftragsabwicklung", "phase.einkauf", ["3.3"],
      cond="externe_dienstleister", hint="Externe Dienstleister auf Basis ihres Angebots beauftragen.",
      actions=["bestellung_extern"], check="has_list:bestellung_extern"),
    S("3.5.3", "Rechnung von Lieferanten", "auftragsabwicklung", "phase.einkauf", ["3.5.1", "3.5.2"], group=True),
    S("3.5.3.1", "Rechnung gegen Angebot prüfen", "auftragsabwicklung", "phase.einkauf", ["3.5.1", "3.5.2"],
      hint="Lieferantenrechnung erfassen; Prüfung gegen Angebot/Bestellung mit Toleranz.",
      actions=["lieferantenrechnung"], check="supplier_checked"),
    S("3.5.3.2", "Rechnung freigeben", "auftragsabwicklung", "invoice.approve", ["3.5.3.1"],
      hint="Freigabe im Vier-Augen-Prinzip (Freigebender ≠ Erfasser).", actions=["rechnung_freigeben"],
      check="supplier_released"),
    S("3.6", "Arbeitsplatzpositionen in ERP anlegen", "auftragsabwicklung", "phase.auftragsabwicklung", ["3.3"],
      hint="Stundenpositionen als Arbeitsplatzpositionen in PSI Penta anlegen (Basis für Stundenbuchung).",
      actions=["erp_positionen"], check="data:erp_positionen"),
    S("3.7", "Terminplan nach Liefertermin (MS Planner)", "auftragsabwicklung", "phase.auftragsabwicklung", ["3.5.1"],
      hint="Liefertermine erfassen; Terminplan nach Projektvorlage erzeugen und in MS Planner übertragen.",
      actions=["terminplan"], check="data:terminplan"),
    S("3.8", "Projektinformationen beim Kunden einfordern", "auftragsabwicklung", "phase.auftragsabwicklung", ["3.2.1"],
      hint="Benötigte Informationen mit Frist anfordern; Erinnerung bei Überfälligkeit.",
      actions=["info_anfordern", "info_erhalten"], check="infos"),
    S("3.9", "Inbetriebnahme begleiten", "auftragsabwicklung", "phase.auftragsabwicklung", ["3.7"],
      hint="Inbetriebnahme dokumentieren.", actions=["inbetriebnahme"], check="data:ibn_datum"),
    S("3.9.1", "Rückmeldung Stundenbudget vom Service", "auftragsabwicklung", "phase.auftragsabwicklung", ["3.9"],
      hint="Rückmeldung beim Service anfordern und verbrauchte Service-Stunden erfassen.",
      actions=["service_anfrage", "service_rueckmeldung"], check="service"),
    # ---------------------------------------------------------------- 4 Projektcontrolling (laufend)
    S("4.1", "Magisches Dreieck anwenden", "projektcontrolling", "phase.controlling", ["2.4"], continuous=True,
      hint="Leistung – Zeit – Kosten (SPI/CPI, Hochrechnung). Laufend; Snapshot als Dokument ablegen.",
      actions=["fortschritt", "stunden_buchen", "stunden_import", "dreieck_snapshot", "evidanza_export"]),
    S("4.2", "Claiming (Schwelle / Änderung)", "projektcontrolling", "phase.controlling", ["2.4"], continuous=True,
      hint="Automatisch bei Erreichen der Schwelle (Standard 80 % der kalkulierten Stunden) oder manuell bei "
           "Änderung/Ergänzung zum Auftrag.", actions=["claim_anlegen", "claim_status"], check="claims"),
    S("4.3", "Wiederkehrende Statusinformation an Kunden", "projektcontrolling", "phase.controlling", ["3.1"],
      continuous=True, hint="Intervall einstellen; fällige Berichte landen als Entwurf im Postausgang.",
      actions=["status_einstellungen", "status_jetzt", "status_ki"]),
    S("4.4", "Abnahme durch Abnahmeprotokoll", "projektcontrolling", "phase.controlling", ["3.9"],
      actions=["abnahme"], check="abnahme"),
    # ---------------------------------------------------------------- 5 Rechnungsstellung
    S("5.1", "Abgleich Soll-Ist", "rechnungsstellung", "phase.rechnung", ["4.4", "3.9.1", "3.5", "3.6"],
      actions=["soll_ist"], check="data:soll_ist"),
    S("5.2", "Abschlussbericht (ASB) an Orderhandling", "rechnungsstellung", "phase.rechnung", ["5.1"],
      hint="ASB ausfüllen und an das Orderhandling senden.", actions=["asb"], check="has_doc:asb"),
    S("5.3", "Rechnung prüfen durch Projektleiter", "rechnungsstellung", "phase.rechnung", ["5.2"],
      hint="Rechnungsentwurf aus Auftrag + angenommenen Nachträgen; nur der Projektleiter kann prüfen.",
      actions=["rechnung_entwurf", "rechnung_pruefen"], check="invoice_checked"),
    S("5.4", "Rechnungsversand", "rechnungsstellung", "phase.rechnung", ["5.3"],
      actions=["rechnung_versenden"], check="invoice_sent"),
    S("5.5", "Projektabschluss", "rechnungsstellung", "phase.rechnung", ["5.4"], group=True),
    S("5.5.1", "Projektreview", "rechnungsstellung", "phase.rechnung", ["5.4"], actions=["review"],
      check="has_doc:projektreview"),
    S("5.5.2", "E-Mails sortiert ablegen", "rechnungsstellung", "phase.rechnung", ["5.4"],
      hint="Projekt-E-Mails (Projektnummer im Betreff) in den Projektordner verschieben (MailHub / Microsoft 365).",
      actions=["mails_ablegen"], check="data:mails_abgelegt"),
    S("5.5.3", "MS Planner-Aufgaben kontrollieren und abschließen", "rechnungsstellung", "phase.rechnung", ["5.4"],
      actions=["planner_abschluss"], check="data:planner_geschlossen"),
]

BY_KEY = {s["key"]: s for s in STEPS}
PHASE_ORDER = list(PHASES)


def parent_key(key: str) -> str | None:
    return key.rsplit(".", 1)[0] if key.count(".") >= 1 and key.rsplit(".", 1)[0] in BY_KEY else None


def children(key: str) -> list[dict]:
    return [s for s in STEPS if parent_key(s["key"]) == key]


def applicable(step: dict, project: dict) -> bool:
    cond = step["cond"]
    if cond and not project["flags"].get(cond):
        return False
    par = parent_key(step["key"])
    return applicable(BY_KEY[par], project) if par else True


def status_of(step: dict, project: dict, steps: dict) -> str:
    if not applicable(step, project):
        return "entfaellt"
    if step["group"]:
        kids = [c for c in children(step["key"]) if applicable(c, project)]
        if kids and all(status_of(c, project, steps) in ("erledigt", "entfaellt") for c in kids):
            return "erledigt"
        if any(status_of(c, project, steps) in ("erledigt", "in_arbeit") for c in kids):
            return "in_arbeit"
        return "offen"
    return steps.get(step["key"], {}).get("status", "offen")


def done(key: str, project: dict, steps: dict) -> bool:
    st = BY_KEY[key]
    s = status_of(st, project, steps)
    return s in ("erledigt", "entfaellt") or (st["optional"] and s != "in_arbeit")


def blockers(step: dict, project: dict, steps: dict) -> list[str]:
    return [f"{k} {BY_KEY[k]['title']}" for k in step["requires"] if not done(k, project, steps)]


def current_phase(project: dict, steps: dict) -> str:
    for ph in PHASE_ORDER[:-1]:
        for st in STEPS:
            if st["phase"] == ph and not st["continuous"] and not st["optional"] and not done(st["key"], project, steps):
                return ph
    return "abgeschlossen"


# ================================================================ Abschlussprüfungen
def run_check(store: Store, project: dict, step: dict) -> list[dict]:
    """Liefert Befunde [{text, hard}] – leer = Schritt kann abgeschlossen werden."""
    chk = step["check"]
    if not chk:
        return []
    pid = project["id"]
    data = store.step_data(pid, step["key"])
    f: list[dict] = []

    def need(cond: bool, text: str, hard: bool = False):
        if not cond:
            f.append({"text": text, "hard": hard})

    kind, _, arg = chk.partition(":")
    if kind == "has_list":
        need(bool(store.lists(pid, arg)), f"Es ist noch keine Liste „{arg}“ erfasst.")
    elif kind == "has_doc":
        need(bool(store.q("SELECT 1 FROM documents WHERE project_id=? AND kind=?", (pid, arg))),
             f"Das Dokument „{arg}“ wurde noch nicht erzeugt.", hard=True)
    elif kind == "data":
        need(bool(data.get(arg)), f"Angabe „{arg}“ fehlt.")
    elif kind == "compare":
        res = data.get("abgleich")
        need(res is not None, "Der Abgleich wurde noch nicht durchgeführt.", hard=True)
        if res is not None:
            need(res.get("ok"), f"Abgleich weist {len(res.get('abweichungen', []))} Abweichung(en) "
                                f"bzw. eine Summendifferenz von {res.get('differenz', 0):.2f} auf.")
    elif chk == "pxcc":
        lst = store.latest_list(pid, "pxcc_angebot")
        need(bool(lst), "PxCC wurde noch nicht angefragt.", hard=True)
        need(bool(lst) and lst["status"] == "erhalten", "Das PxCC-Angebot ist noch nicht eingegangen.")
    elif chk == "offer":
        need(bool(store.latest_list(pid, "angebot")), "Angebot wurde noch nicht erstellt.", hard=True)
        need(project["budget_hours"] > 0, "Das Stundenbudget ist 0 h.")
    elif chk == "pl":
        need(bool(project["pl_user_id"]), "Es ist kein Projektleiter zugewiesen.", hard=True)
    elif chk == "kickoff":
        need(bool(store.lists(pid, "bedarf")), "Der Bedarf (Bedarfsabfrage) ist nicht erfasst.", hard=True)
        need(bool(store.q("SELECT 1 FROM documents WHERE project_id=? AND kind='kickoff_protokoll'", (pid,))),
             "Das Kick-off-Protokoll wurde noch nicht erzeugt.", hard=True)
    elif chk == "kommunikation":
        need(bool(store.q("SELECT 1 FROM contacts WHERE project_id=?", (pid,))), "Keine Ansprechpartner erfasst.",
             hard=True)
        need(bool(store.q("SELECT 1 FROM documents WHERE project_id=? AND kind='kommunikationsuebersicht'", (pid,))),
             "Die Kommunikationsübersicht wurde noch nicht erzeugt.", hard=True)
    elif chk == "supplier_checked":
        inv = store.lists(pid, "lieferantenrechnung")
        need(bool(inv), "Es ist keine Lieferantenrechnung erfasst.")
        for i in inv:
            need("pruefung" in i["meta"], f"Rechnung {i['title']} ist noch nicht geprüft.", hard=True)
            if "pruefung" in i["meta"]:
                need(i["meta"]["pruefung"]["ok"], f"Rechnung {i['title']} weicht vom Angebot ab.")
    elif chk == "supplier_released":
        for i in store.lists(pid, "lieferantenrechnung"):
            need(i["status"] in ("freigegeben", "abgelehnt"), f"Rechnung {i['title']} ist nicht freigegeben.",
                 hard=True)
    elif chk == "infos":
        n = store.one("SELECT COUNT(*) n FROM info_requests WHERE project_id=? AND status!='erhalten'", (pid,))["n"]
        need(n == 0, f"{n} Kundeninformation(en) noch offen.")
    elif chk == "service":
        n = store.one("SELECT COUNT(*) n FROM time_entries WHERE project_id=? AND source='service'", (pid,))["n"]
        need(n > 0 or data.get("service_rueckmeldung"), "Es liegt keine Rückmeldung des Service vor.")
    elif chk == "claims":
        n = store.one("SELECT COUNT(*) n FROM claims WHERE project_id=? AND status IN ('entwurf','an_kunde')",
                      (pid,))["n"]
        need(n == 0, f"{n} Claim(s) noch offen.")
    elif chk == "abnahme":
        res = data.get("ergebnis")
        need(bool(res), "Das Abnahmeprotokoll fehlt.", hard=True)
        need(res != "verweigert", "Die Abnahme wurde verweigert.", hard=True)
        need(res != "mit_maengeln" or data.get("maengel_behoben"), "Es sind noch Mängel aus der Abnahme offen.")
    elif chk == "invoice_checked":
        inv = store.latest_list(pid, "rechnung")
        need(bool(inv), "Es ist kein Rechnungsentwurf vorhanden.", hard=True)
        need(bool(inv) and inv["status"] in ("geprueft", "versendet"), "Die Rechnung ist noch nicht durch den "
             "Projektleiter geprüft.", hard=True)
        n = store.one("SELECT COUNT(*) n FROM claims WHERE project_id=? AND status IN ('entwurf','an_kunde')",
                      (pid,))["n"]
        need(n == 0, f"{n} Claim(s) sind noch nicht entschieden und fehlen ggf. in der Rechnung.")
    elif chk == "invoice_sent":
        inv = store.latest_list(pid, "rechnung")
        need(bool(inv) and inv["status"] == "versendet", "Die Rechnung wurde noch nicht versendet.", hard=True)
    return f


def overview(store: Store, project: dict) -> list[dict]:
    steps = store.steps(project["id"])
    out = []
    for st in STEPS:
        s = steps.get(st["key"], {})
        out.append({
            "key": st["key"], "title": st["title"], "phase": st["phase"], "hint": st["hint"],
            "level": st["key"].count("."), "status": status_of(st, project, steps),
            "optional": st["optional"], "group": st["group"], "continuous": st["continuous"],
            "cond": st["cond"], "perm": st["perm"], "actions": st["actions"],
            "blockiert_durch": blockers(st, project, steps),
            "note": s.get("note", ""), "data": s.get("data", {}), "done_by": s.get("done_by"),
            "done_at": s.get("done_at"),
        })
    return out
