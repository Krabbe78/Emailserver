"""Aktionen der Prozessschritte (Eingabemasken + Fachlogik + optionale Schnittstellen)."""
from __future__ import annotations

import datetime as dt
import time
from dataclasses import dataclass

from . import documents as D
from . import logic as L
from .ai import AIService
from .db import Store
from .integrations import Hub, IntegrationError
from .security import has_perm


class ActionError(Exception):
    pass


@dataclass
class Ctx:
    store: Store
    hub: Hub
    ai: AIService
    user: dict

    @property
    def actor(self) -> str:
        return self.user["username"]


ACTIONS: dict[str, dict] = {}


def action(name: str, label: str, inputs: list[dict] | None = None, perm: str | None = None):
    def deco(fn):
        ACTIONS[name] = {"name": name, "label": label, "inputs": inputs or [], "perm": perm, "fn": fn}
        return fn
    return deco


def I(name, label, type="text", **kw):
    return {"name": name, "label": label, "type": type, **kw}


ITEMS = lambda label="Positionen", **kw: I("items", label, "items", **kw)


# ------------------------------------------------------------------ Hilfen
def save_list(ctx: Ctx, p: dict, kind: str, items: list[dict], title: str = "", partner: str = "",
              status: str = "entwurf", meta: dict | None = None) -> dict:
    items = L.norm_items(items)
    prev = ctx.store.latest_list(p["id"], kind)
    lid = ctx.store.insert("lists", {
        "project_id": p["id"], "kind": kind, "title": title or kind, "partner": partner, "status": status,
        "version": (prev["version"] + 1) if prev else 1, "items": items, "meta": meta or {},
        "total": L.items_total(items), "created_by": ctx.actor, "created_at": time.time()})
    ctx.store.audit(ctx.actor, "liste.angelegt", p["id"], list_id=lid, kind=kind, summe=L.items_total(items))
    return ctx.store.get_list(lid)


def make_doc(ctx: Ctx, p: dict, kind: str, title: str, body: str, ai: bool = False) -> int:
    content = D.render(title, p, body, ctx.store.setting("company_name") or "", ai_generated=ai)
    did = ctx.store.insert("documents", {"project_id": p["id"], "kind": kind, "title": title, "content": content,
                                         "ai_generated": int(ai), "created_by": ctx.actor, "created_at": time.time()})
    res, _ = ctx.hub.try_call("m365", "upload_document", actor=ctx.actor, project_id=p["id"],
                              path=f"{p['number']}/{kind}_{did}.html", content=content)
    if res and res.get("url"):
        ctx.store.update("documents", {"id": did}, {"ext_ref": res["url"]})
    ctx.store.audit(ctx.actor, "dokument.erzeugt", p["id"], doc_id=did, kind=kind)
    return did


def draft_mail(ctx: Ctx, p: dict, kind: str, to: list[str], subject: str, body: str, ai: bool = False) -> int:
    oid = ctx.store.insert("outbox", {"project_id": p["id"], "kind": kind, "to_addrs": [a for a in to if a],
                                      "cc_addrs": [], "subject": subject, "body": body, "status": "entwurf",
                                      "ai_generated": int(ai), "created_by": ctx.actor, "created_at": time.time()})
    ctx.store.audit(ctx.actor, "mail.entwurf", p["id"], outbox_id=oid, kind=kind)
    return oid


def need_list(ctx: Ctx, p: dict, kind: str, label: str) -> dict:
    lst = ctx.store.latest_list(p["id"], kind)
    if not lst:
        raise ActionError(f"Zuerst {label} erfassen.")
    return lst


def items_or(inp: dict, fallback: list[dict] | None = None) -> list[dict]:
    items = [i for i in (inp.get("items") or []) if (i.get("artikel") or i.get("text"))]
    return L.norm_items(items) if items else (fallback or [])


def signer(ctx: Ctx) -> str:
    return ctx.user["display_name"]


def F(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


# ================================================================== 1 Angebot
@action("tab_import", "TAB-Konfiguration übernehmen",
        [I("config_id", "Konfigurations-ID (Website)"), ITEMS("Positionen (falls nicht über Schnittstelle)")])
def a_tab_import(ctx, p, inp):
    items = items_or(inp)
    note = "manuell erfasst"
    if not items:
        if not inp.get("config_id"):
            raise ActionError("Konfigurations-ID oder Positionen angeben.")
        res, note = ctx.hub.try_call("konfigurator_tab", "get_configuration", actor=ctx.actor, project_id=p["id"],
                                     config_id=inp["config_id"])
        if not res:
            raise ActionError(note + " Positionen bitte manuell eingeben.")
        items = L.norm_items(res.get("items", []))
    lst = save_list(ctx, p, "tab_konfiguration", items, f"TAB-Konfiguration {inp.get('config_id') or ''}".strip(),
                    status="erfasst", meta={"config_id": inp.get("config_id", "")})
    ctx.store.merge_step_data(p["id"], "1.1", {"config_id": inp.get("config_id", ""), "list_id": lst["id"]})
    return {"message": f"{len(items)} Positionen übernommen ({note}).", "list_id": lst["id"]}


def _compare_step(ctx, p, step, soll, ist, labels, tol=0.0, check_price=True):
    res = L.compare_items(soll, ist, tol, check_price, *labels)
    ctx.store.merge_step_data(p["id"], step, {"abgleich": res})
    ctx.store.set_step(p["id"], step, status="in_arbeit") if ctx.store.steps(p["id"]).get(step, {}).get("status") != "erledigt" else None
    return {"message": "Abgleich ohne Abweichungen." if res["ok"] else
            f"{len(res['abweichungen'])} Abweichung(en), Differenz {res['differenz']:.2f} €.", "abgleich": res}


@action("mod_abgleich", "Abgleich mit Konfigurator MOD", [ITEMS("MOD-Stückliste (nur ohne Schnittstelle)")])
def a_mod(ctx, p, inp):
    tab = need_list(ctx, p, "tab_konfiguration", "die TAB-Konfiguration (1.1)")
    material = [i for i in tab["items"] if i["typ"] == "material"]
    mod = items_or(inp)
    if not mod:
        res, note = ctx.hub.try_call("konfigurator_mod", "get_bom", actor=ctx.actor, project_id=p["id"],
                                     items=material, project_no=p["number"])
        if not res:
            raise ActionError(note + " MOD-Stückliste bitte manuell eingeben.")
        mod = L.norm_items(res.get("items", []))
    save_list(ctx, p, "mod_konfiguration", mod, "Stückliste Konfigurator MOD", status="erfasst")
    return _compare_step(ctx, p, "1.1.1", material, mod, ("TAB", "MOD"), check_price=False)


@action("tab_schrank", "TAB-Schrank konfigurieren",
        [I("standort", "Standort / Aufstellort"), I("anschluesse", "Anzahl Anschlüsse", "number"),
         ITEMS("Positionen (nur ohne Schnittstelle)")])
def a_tab_schrank(ctx, p, inp):
    items = items_or(inp)
    if not items:
        res, note = ctx.hub.try_call("konfigurator_tab_schrank", "configure", actor=ctx.actor, project_id=p["id"],
                                     project_no=p["number"], standort=inp.get("standort", ""),
                                     anschluesse=inp.get("anschluesse", 0))
        if not res:
            raise ActionError(note + " Positionen bitte manuell eingeben.")
        items = L.norm_items(res["items"])
    lst = save_list(ctx, p, "tab_schrank", items, "TAB-Schrank (Arealnetz)", status="erfasst",
                    meta={"standort": inp.get("standort", "")})
    return {"message": f"TAB-Schrank mit {len(items)} Positionen konfiguriert.", "list_id": lst["id"]}


@action("pxcc_anfrage", "Angebot bei PxCC anfragen", [I("email", "E-Mail PxCC (wenn ohne Schnittstelle)")])
def a_pxcc_req(ctx, p, inp):
    ts = need_list(ctx, p, "tab_schrank", "den TAB-Schrank (1.1.2)")
    res, note = ctx.hub.try_call("pxcc", "request_quote", actor=ctx.actor, project_id=p["id"],
                                 project_no=p["number"], items=ts["items"])
    meta = {"anfrage_id": (res or {}).get("anfrage_id", ""), "angefragt_am": time.time()}
    if not res:
        to = inp.get("email") or ctx.store.setting("pxcc_email")
        if not to:
            raise ActionError("Keine PxCC-Schnittstelle und keine E-Mail-Adresse (Einstellungen › pxcc_email).")
        body = (f"Sehr geehrte Damen und Herren,\n\nfür unser Projekt {p['number']} ({p['customer']}) bitten wir um "
                f"ein Angebot für folgende Positionen:\n\n" +
                "\n".join(f"- {i['menge']:g} {i['einheit']} {i['artikel']} {i['text']}" for i in ts["items"]) +
                f"\n\nMit freundlichen Grüßen\n{signer(ctx)}")
        meta["mail_id"] = draft_mail(ctx, p, "pxcc_anfrage", [to], f"Angebotsanfrage {p['number']} – TAB-Schrank", body)
        note = "Anfrage als E-Mail-Entwurf im Postausgang."
    save_list(ctx, p, "pxcc_angebot", [dict(i, preis=0) for i in ts["items"]], "PxCC-Angebot", "PxCC",
              status="angefragt", meta=meta)
    return {"message": note}


@action("pxcc_erhalten", "PxCC-Angebot erfassen",
        [I("angebot_nr", "Angebotsnummer PxCC"), ITEMS("Angebotspositionen mit Preisen")])
def a_pxcc_rec(ctx, p, inp):
    lst = need_list(ctx, p, "pxcc_angebot", "die PxCC-Anfrage")
    items = items_or(inp, lst["items"])
    ctx.store.update("lists", {"id": lst["id"]}, {"items": items, "total": L.items_total(items), "status": "erhalten",
                                                  "meta": dict(lst["meta"], angebot_nr=inp.get("angebot_nr", ""))})
    ctx.store.audit(ctx.actor, "pxcc.erhalten", p["id"], list_id=lst["id"], summe=L.items_total(items))
    return {"message": f"PxCC-Angebot über {D.money(L.items_total(items))} erfasst."}


@action("dl_abgleich", "Abgleich mit Dienstleistungskonfigurator", [ITEMS("Dienstleistungen (nur ohne Schnittstelle)")])
def a_dl(ctx, p, inp):
    tab = need_list(ctx, p, "tab_konfiguration", "die TAB-Konfiguration (1.1)")
    services = [i for i in tab["items"] if i["typ"] == "dienstleistung"]
    dl = items_or(inp)
    if not dl:
        res, note = ctx.hub.try_call("konfigurator_dl", "get_services", actor=ctx.actor, project_id=p["id"],
                                     items=tab["items"], project_no=p["number"])
        if not res:
            raise ActionError(note + " Dienstleistungen bitte manuell eingeben.")
        dl = L.norm_items(res.get("items", []))
    save_list(ctx, p, "dl_konfiguration", dl, "Dienstleistungskonfigurator", status="erfasst")
    return _compare_step(ctx, p, "1.1.3", services, dl, ("TAB", "DL-Konfigurator"))


@action("extern_angebot", "Angebot externer Dienstleister erfassen",
        [I("partner", "Dienstleister", required=True), I("email", "E-Mail Dienstleister"),
         I("angebot_nr", "Angebotsnummer"), ITEMS("Angebotspositionen", default_typ="extern")])
def a_ext(ctx, p, inp):
    items = items_or(inp)
    if not items:
        raise ActionError("Positionen des Angebots angeben.")
    items = [dict(i, typ="extern") for i in items]
    lst = save_list(ctx, p, "extern_angebot", items, f"Angebot {inp.get('partner')}", inp.get("partner", ""),
                    status="erhalten", meta={"angebot_nr": inp.get("angebot_nr", ""), "email": inp.get("email", "")})
    return {"message": f"Angebot {inp.get('partner')} über {D.money(lst['total'])} erfasst."}


@action("angebot_erstellen", "Angebot mit Stundenbudget erstellen",
        [I("aufschlag_pct", "Aufschlag auf Fremdleistungen (%)", "number", default=10),
         I("gueltig_bis", "Gültig bis", "date"),
         I("items", "Stundenbudget (Rolle, Stunden, Stundensatz)", "items", default_typ="stunden",
           default=[{"text": "Projektleitung", "rolle": "Projektleitung", "menge": 8, "preis": 110, "typ": "stunden",
                     "einheit": "h"},
                    {"text": "Technik / Engineering", "rolle": "Technik", "menge": 16, "preis": 95, "typ": "stunden",
                     "einheit": "h"},
                    {"text": "Inbetriebnahme Service", "rolle": "Service", "menge": 8, "preis": 95, "typ": "stunden",
                     "einheit": "h"}]),
         I("bemerkung", "Hinweise / Leistungsbeschreibung", "textarea")])
def a_offer(ctx, p, inp):
    tab = need_list(ctx, p, "tab_konfiguration", "die TAB-Konfiguration (1.1)")
    markup = 1 + F(inp.get("aufschlag_pct", 10)) / 100
    pos = list(tab["items"])
    for kind in ("tab_schrank",):
        if p["flags"].get("arealnetz") and ctx.store.latest_list(p["id"], kind):
            pos += ctx.store.latest_list(p["id"], kind)["items"]
    px = ctx.store.latest_list(p["id"], "pxcc_angebot")
    if p["flags"].get("arealnetz") and px and px["status"] == "erhalten":
        # TAB-Schrank-Material wird durch das PxCC-Angebot bepreist
        ts = {L._key(i) for i in (ctx.store.latest_list(p["id"], "tab_schrank") or {"items": []})["items"]}
        pos = [i for i in pos if L._key(i) not in ts] + [dict(i, preis=round(i["preis"] * markup, 2)) for i in px["items"]]
    if p["flags"].get("externe_dienstleister"):
        for ext in ctx.store.lists(p["id"], "extern_angebot"):
            pos += [dict(i, preis=round(i["preis"] * markup, 2)) for i in ext["items"]]
    hours = [dict(i, typ="stunden", einheit="h") for i in items_or(inp)]
    pos += hours
    pos = [dict(i, pos=str(n + 1)) for n, i in enumerate(pos)]
    budget_h = sum(i["menge"] for i in hours)
    lst = save_list(ctx, p, "angebot", pos, "Angebot", p["customer"], status="versendet",
                    meta={"gueltig_bis": inp.get("gueltig_bis", ""), "aufschlag_pct": F(inp.get("aufschlag_pct"))})
    rate = round(sum(i["menge"] * i["preis"] for i in hours) / budget_h, 2) if budget_h else p["hourly_rate"]
    ctx.store.update("projects", {"id": p["id"]}, {"budget_hours": budget_h, "budget_amount": lst["total"],
                                                   "hourly_rate": rate, "updated_at": time.time()})
    body = (D.para(inp.get("bemerkung", "")) + "<h2>Positionen</h2>" + D.items_table(pos) +
            "<h2>Stundenbudget (nach Aufwand)</h2>" +
            D.table(["Rolle", "Stunden", "Satz"], [[h["rolle"] or h["text"], f"{h['menge']:g} h", D.money(h["preis"])]
                                                  for h in hours], {1, 2}) +
            f"<p>Abrechnung der Dienstleistungsstunden nach tatsächlichem Aufwand. Kalkuliertes Budget: "
            f"{budget_h:g} h.</p><p>Gültig bis: {D.e(inp.get('gueltig_bis') or '–')}</p>")
    did = make_doc(ctx, p, "angebot", f"Angebot {p['number']}-V{lst['version']}", body)
    return {"message": f"Angebot V{lst['version']} über {D.money(lst['total'])} mit {budget_h:g} h Budget erstellt.",
            "doc_id": did}


# ================================================================== 2 Auftragseingang
@action("bestellung_erfassen", "Kundenbestellung erfassen & abgleichen",
        [I("bestell_nr", "Bestellnummer Kunde", required=True), I("bestelldatum", "Bestelldatum", "date"),
         I("toleranz_pct", "Preistoleranz (%)", "number", default=0),
         ITEMS("Bestellpositionen (leer = wie Angebot)")])
def a_order(ctx, p, inp):
    offer = need_list(ctx, p, "angebot", "das Angebot (1.2)")
    items = items_or(inp, offer["items"])
    lst = save_list(ctx, p, "bestellung_kunde", items, f"Bestellung {inp.get('bestell_nr')}", p["customer"],
                    status="eingegangen", meta={"bestell_nr": inp.get("bestell_nr"), "datum": inp.get("bestelldatum")})
    ctx.store.update("projects", {"id": p["id"]}, {"order_amount": lst["total"], "updated_at": time.time()})
    return _compare_step(ctx, p, "2.1", offer["items"], items, ("Angebot", "Bestellung"), F(inp.get("toleranz_pct")))


@action("verhandlung_abgleich", "Verhandlungsprotokoll abgleichen",
        [I("protokoll_datum", "Datum Verhandlung", "date"), I("vereinbarungen", "Sonstige Vereinbarungen", "textarea"),
         ITEMS("Vereinbarte Positionen/Preise")])
def a_neg(ctx, p, inp):
    order = need_list(ctx, p, "bestellung_kunde", "die Bestellung (2.1)")
    items = items_or(inp)
    if not items:
        raise ActionError("Vereinbarte Positionen aus dem Verhandlungsprotokoll angeben.")
    save_list(ctx, p, "verhandlungsprotokoll", items, "Verhandlungsprotokoll", p["customer"], status="erfasst",
              meta={"datum": inp.get("protokoll_datum"), "vereinbarungen": inp.get("vereinbarungen", "")})
    return _compare_step(ctx, p, "2.2", items, order["items"], ("Verhandlung", "Bestellung"))


@action("pl_zuweisen", "Projektleiter zuweisen",
        [I("user_id", "Projektleiter (leer = Vorschlag nach Auslastung)", "select", options_from="projektleiter")],
        perm="pl.assign")
def a_pl(ctx, p, inp):
    uid = inp.get("user_id")
    if not uid:
        sug = L.suggest_pl(ctx.store, L.pl_hours_of(p, ctx.store))
        if not sug:
            raise ActionError("Es gibt keinen aktiven Benutzer mit der Rolle Projektleiter.")
        uid = sug["vorschlag"]["user_id"]
    u = ctx.store.user(int(uid))
    if not u or "projektleiter" not in u["roles"] or not u["active"]:
        raise ActionError("Ungültiger Projektleiter.")
    ctx.store.update("projects", {"id": p["id"]}, {"pl_user_id": u["id"], "updated_at": time.time()})
    ctx.store.notify(f"Sie wurden als Projektleiter für {p['number']} – {p['title']} eingesetzt.", p["id"], u["id"])
    ctx.store.audit(ctx.actor, "pl.zugewiesen", p["id"], pl=u["username"])
    return {"message": f"{u['display_name']} ist Projektleiter."}


@action("auftragsbestaetigung", "Auftragsbestätigung erzeugen",
        [I("planned_start", "Geplanter Projektstart", "date"), I("planned_end", "Geplantes Projektende", "date"),
         I("liefertermin", "Voraussichtlicher Liefertermin", "date"), I("text", "Ergänzender Text", "textarea")])
def a_ab(ctx, p, inp):
    order = need_list(ctx, p, "bestellung_kunde", "die Bestellung (2.1)")
    upd = {k: inp[k] for k in ("planned_start", "planned_end") if inp.get(k)}
    if upd:
        ctx.store.update("projects", {"id": p["id"]}, upd)
        p = ctx.store.project(p["id"])
    res, note = ctx.hub.try_call("psi_penta", "create_order", actor=ctx.actor, project_id=p["id"],
                                 project_no=p["number"], customer=p["customer"], items=order["items"],
                                 customer_order_no=order["meta"].get("bestell_nr", ""))
    order_no = (res or {}).get("auftrag_nr", "")
    ctx.store.merge_step_data(p["id"], "2.4", {"auftrag_nr": order_no, "penta": note})
    ctx.store.merge_project_data(p["id"], {"auftrag_nr": order_no})
    body = (f"<p>Vielen Dank für Ihre Bestellung {D.e(order['meta'].get('bestell_nr'))}"
            f" vom {D.e(order['meta'].get('datum') or '')}. Wir bestätigen den Auftrag wie folgt:</p>"
            + D.kv({"Auftragsnummer": order_no or p["number"], "Projektzeitraum":
                    f"{p['planned_start'] or '–'} bis {p['planned_end'] or '–'}",
                    "Voraussichtlicher Liefertermin": inp.get("liefertermin") or "–"})
            + D.items_table(order["items"]) + D.para(inp.get("text", "")))
    did = make_doc(ctx, p, "auftragsbestaetigung", f"Auftragsbestätigung {order_no or p['number']}", body)
    draft_mail(ctx, p, "auftragsbestaetigung", [p["customer_email"]],
               f"Auftragsbestätigung {order_no or p['number']} – {p['title']}",
               f"Sehr geehrte Damen und Herren,\n\nanbei erhalten Sie die Auftragsbestätigung zu Ihrer Bestellung "
               f"{order['meta'].get('bestell_nr', '')} (Auftragssumme netto {D.money(order['total'])}).\n\n"
               f"Mit freundlichen Grüßen\n{signer(ctx)}")
    return {"message": f"Auftragsbestätigung erzeugt, E-Mail-Entwurf im Postausgang. {note}", "doc_id": did}


# ================================================================== 3 Auftragsabwicklung
@action("kickoff_termin", "Kick-off-Termin festlegen",
        [I("datum", "Datum/Uhrzeit", "datetime-local", required=True), I("ort", "Ort / Teams-Link"),
         I("teilnehmer", "Teilnehmer", "textarea"), I("einladen", "Einladung als E-Mail-Entwurf", "checkbox", default=True)])
def a_ko_date(ctx, p, inp):
    if not inp.get("datum"):
        raise ActionError("Datum angeben.")
    ctx.store.merge_step_data(p["id"], "3.2", {"kickoff_datum": inp["datum"], "ort": inp.get("ort", ""),
                                               "teilnehmer": inp.get("teilnehmer", "")})
    if inp.get("einladen", True):
        to = [c["email"] for c in ctx.store.q("SELECT email FROM contacts WHERE project_id=? AND email!=''", (p["id"],))]
        draft_mail(ctx, p, "kickoff_einladung", to or [p["customer_email"]], f"Einladung Kick-off {p['number']}",
                   f"Guten Tag,\n\nhiermit laden wir Sie zum Kick-off des Projekts {p['title']} ein.\n\n"
                   f"Termin: {inp['datum'].replace('T', ' ')}\nOrt: {inp.get('ort', '')}\n\nTagesordnung:\n"
                   "1. Vorstellung der Beteiligten\n2. Bedarfsabfrage und Abgleich mit dem Auftrag\n"
                   "3. Terminplanung und Liefertermine\n4. Kommunikationswege\n5. Benötigte Informationen\n\n"
                   f"Mit freundlichen Grüßen\n{signer(ctx)}")
    return {"message": "Kick-off-Termin gespeichert."}


@action("kickoff_protokoll", "Kick-off-Protokoll (Bedarfsabfrage)",
        [I("anforderungen", "Anforderungen / Bedarf des Kunden", "textarea"),
         I("vereinbarungen", "Vereinbarungen", "textarea"), I("offene_punkte", "Offene Punkte", "textarea"),
         I("risiken", "Risiken", "textarea"), ITEMS("Bedarf (Positionen; leer = wie Auftrag)")])
def a_ko_prot(ctx, p, inp):
    order = need_list(ctx, p, "bestellung_kunde", "die Bestellung (2.1)")
    items = items_or(inp, order["items"])
    save_list(ctx, p, "bedarf", items, "Bedarf aus Kick-off", p["customer"], status="erfasst")
    d = ctx.store.step_data(p["id"], "3.2")
    body = (D.kv({"Termin": d.get("kickoff_datum", "").replace("T", " "), "Ort": d.get("ort", ""),
                  "Teilnehmer": d.get("teilnehmer", "")})
            + "<h2>Anforderungen / Bedarf</h2>" + D.para(inp.get("anforderungen", ""))
            + "<h2>Bedarfspositionen</h2>" + D.items_table(items, with_price=False)
            + "<h2>Vereinbarungen</h2>" + D.para(inp.get("vereinbarungen", ""))
            + "<h2>Offene Punkte</h2>" + D.para(inp.get("offene_punkte", ""))
            + "<h2>Risiken</h2>" + D.para(inp.get("risiken", "")) + D.signatures("Kunde", "Projektleitung"))
    did = make_doc(ctx, p, "kickoff_protokoll", f"Kick-off-Protokoll {p['number']}", body)
    return {"message": "Kick-off-Protokoll und Bedarf gespeichert.", "doc_id": did}


@action("kontakt_hinzufuegen", "Ansprechpartner hinzufügen",
        [I("name", "Name", required=True), I("company", "Firma"), I("role", "Rolle im Projekt"),
         I("email", "E-Mail", "email"), I("phone", "Telefon"),
         I("channel", "Bevorzugter Kanal", "select", options=["E-Mail", "Telefon", "Teams", "Vor Ort"]),
         I("escalation", "Eskalationsstufe", "select", options=["1", "2", "3"]),
         I("receives_status", "Erhält Statusberichte", "checkbox")])
def a_contact(ctx, p, inp):
    if not inp.get("name"):
        raise ActionError("Name angeben.")
    ctx.store.insert("contacts", {"project_id": p["id"], "name": inp["name"], "company": inp.get("company", ""),
                                  "role": inp.get("role", ""), "email": inp.get("email", ""),
                                  "phone": inp.get("phone", ""), "channel": inp.get("channel") or "E-Mail",
                                  "escalation": int(inp.get("escalation") or 1),
                                  "receives_status": int(bool(inp.get("receives_status")))})
    ctx.store.audit(ctx.actor, "kontakt.angelegt", p["id"])
    return {"message": f"{inp['name']} hinzugefügt."}


@action("kommunikation", "Kommunikationsübersicht erzeugen",
        [I("regeln", "Kommunikationsregeln (z. B. Jour fixe, Reaktionszeiten)", "textarea",
           default="Jour fixe: wöchentlich\nReaktionszeit E-Mail: 1 Arbeitstag\nStatusbericht: gemäß Intervall")])
def a_comm(ctx, p, inp):
    cs = ctx.store.q("SELECT * FROM contacts WHERE project_id=? ORDER BY escalation, name", (p["id"],))
    if not cs:
        raise ActionError("Zuerst Ansprechpartner hinzufügen.")
    pl = ctx.store.user(p["pl_user_id"]) if p["pl_user_id"] else None
    body = ("<h2>Projektbeteiligte</h2>" + D.table(
        ["Name", "Firma", "Rolle", "E-Mail", "Telefon", "Kanal", "Eskalation", "Statusbericht"],
        [[c["name"], c["company"], c["role"], c["email"], c["phone"], c["channel"], c["escalation"],
          "ja" if c["receives_status"] else ""] for c in cs])
        + "<h2>Interne Verantwortung</h2>" + D.kv({"Projektleitung": pl["display_name"] if pl else "–",
                                                   "E-Mail": pl["email"] if pl else ""})
        + "<h2>Regeln</h2>" + D.para(inp.get("regeln", "")))
    did = make_doc(ctx, p, "kommunikationsuebersicht", f"Kommunikationsübersicht {p['number']}", body)
    return {"message": "Kommunikationsübersicht erzeugt.", "doc_id": did}


@action("bedarf_abgleich", "Bedarf mit Auftrag abgleichen")
def a_need(ctx, p, inp):
    order = need_list(ctx, p, "bestellung_kunde", "die Bestellung (2.1)")
    need = need_list(ctx, p, "bedarf", "den Bedarf (3.2.1)")
    surplus = L.surplus_items(need["items"], order["items"])
    flags = dict(p["flags"], mehrbedarf=bool(surplus))
    ctx.store.update("projects", {"id": p["id"]}, {"flags": flags, "updated_at": time.time()})
    ctx.store.merge_step_data(p["id"], "3.3", {"mehrbedarf": surplus})
    r = _compare_step(ctx, p, "3.3", order["items"], need["items"], ("Auftrag", "Bedarf"), check_price=False)
    r["message"] += (f" Mehrbedarf: {len(surplus)} Position(en) → Schritt 3.4 (Nachtragsangebot) ist aktiv."
                     if surplus else " Kein Mehrbedarf.")
    return r


@action("nachtrag", "Nachtragsangebot erstellen",
        [I("zusatz_stunden", "Zusätzliche Stunden", "number", default=0), I("text", "Begründung", "textarea")])
def a_addendum(ctx, p, inp):
    surplus = ctx.store.step_data(p["id"], "3.3").get("mehrbedarf") or []
    items = list(surplus)
    h = F(inp.get("zusatz_stunden"))
    if h:
        items.append({"text": "Zusätzlicher Dienstleistungsaufwand", "rolle": "Technik", "menge": h,
                      "preis": p["hourly_rate"], "typ": "stunden", "einheit": "h"})
    if not items:
        raise ActionError("Kein Mehrbedarf ermittelt (3.3) und keine Zusatzstunden angegeben.")
    lst = save_list(ctx, p, "nachtragsangebot", items, "Nachtragsangebot", p["customer"], status="versendet")
    cid = ctx.store.insert("claims", {"project_id": p["id"], "trigger": "bedarf",
                                      "description": inp.get("text") or "Mehrbedarf aus Kick-off (Bedarf > Auftrag)",
                                      "hours": h, "amount": lst["total"], "status": "an_kunde",
                                      "offer_list_id": lst["id"], "created_by": ctx.actor, "created_at": time.time()})
    did = make_doc(ctx, p, "nachtragsangebot", f"Nachtragsangebot {p['number']}-N{lst['version']}",
                   D.para(inp.get("text", "")) + D.items_table(lst["items"]))
    draft_mail(ctx, p, "nachtragsangebot", [p["customer_email"]], f"Nachtragsangebot {p['number']}",
               f"Sehr geehrte Damen und Herren,\n\nim Kick-off wurde ein über den Auftrag hinausgehender Bedarf "
               f"festgestellt. Unser Nachtragsangebot über {D.money(lst['total'])} netto erhalten Sie anbei.\n\n"
               f"Mit freundlichen Grüßen\n{signer(ctx)}")
    return {"message": f"Nachtragsangebot über {D.money(lst['total'])} erstellt (Claim #{cid}).", "doc_id": did}


@action("bestellung_intern", "Interne Bestellung auslösen",
        [I("lieferant", "Lieferant / Werk"), I("wunschtermin", "Wunschliefertermin", "date"),
         ITEMS("Positionen (leer = Material aus Auftrag)")])
def a_po_int(ctx, p, inp):
    order = need_list(ctx, p, "bestellung_kunde", "die Bestellung (2.1)")
    items = items_or(inp, [i for i in order["items"] if i["typ"] == "material"])
    if not items:
        raise ActionError("Keine Materialpositionen vorhanden.")
    res, note = ctx.hub.try_call("sap_s4hana", "create_purchase_order", actor=ctx.actor, project_id=p["id"],
                                 items=items, reference=p["number"])
    lst = save_list(ctx, p, "bestellung_intern", items, "Interne Bestellung", inp.get("lieferant", ""),
                    status="bestellt", meta={"bestell_nr": (res or {}).get("bestell_nr", ""),
                                             "wunschtermin": inp.get("wunschtermin", ""), "sap": note})
    return {"message": f"Interne Bestellung über {D.money(lst['total'])} ausgelöst. {note}"}


@action("bestellung_extern", "Externe Dienstleistung beauftragen",
        [I("partner", "Dienstleister (leer = aus Angebot)"), I("email", "E-Mail Dienstleister"),
         I("termin", "Leistungstermin", "date"), ITEMS("Positionen (leer = wie Angebot)")])
def a_po_ext(ctx, p, inp):
    quotes = ctx.store.lists(p["id"], "extern_angebot")
    q = next((x for x in quotes if x["partner"] == inp.get("partner")), quotes[-1] if quotes else None)
    items = items_or(inp, q["items"] if q else [])
    if not items:
        raise ActionError("Positionen angeben (kein Angebot eines externen Dienstleisters vorhanden).")
    partner = inp.get("partner") or (q["partner"] if q else "")
    lst = save_list(ctx, p, "bestellung_extern", items, f"Beauftragung {partner}", partner, status="bestellt",
                    meta={"angebot_list_id": q["id"] if q else None, "termin": inp.get("termin", "")})
    email = inp.get("email") or (q["meta"].get("email") if q else "")
    if email:
        draft_mail(ctx, p, "beauftragung_extern", [email], f"Beauftragung {p['number']}",
                   f"Sehr geehrte Damen und Herren,\n\nhiermit beauftragen wir Sie auf Basis Ihres Angebots "
                   f"{(q or {}).get('meta', {}).get('angebot_nr', '')} mit folgenden Leistungen:\n\n" +
                   "\n".join(f"- {i['menge']:g} {i['einheit']} {i['text']} à {D.money(i['preis'])}" for i in items) +
                   f"\n\nLeistungstermin: {inp.get('termin') or 'nach Absprache'}\n\nMit freundlichen Grüßen\n{signer(ctx)}")
    return {"message": f"Beauftragung {partner} über {D.money(lst['total'])} angelegt."}


@action("lieferantenrechnung", "Lieferantenrechnung erfassen & prüfen",
        [I("lieferant", "Lieferant", required=True), I("rechnungs_nr", "Rechnungsnummer", required=True),
         I("bezug", "Prüfen gegen", "select", options_from="einkaufslisten"), ITEMS("Rechnungspositionen")])
def a_sup_inv(ctx, p, inp):
    items = items_or(inp)
    if not items:
        raise ActionError("Rechnungspositionen angeben.")
    ref = ctx.store.get_list(int(inp["bezug"])) if inp.get("bezug") else None
    if not ref:
        cands = [x for x in ctx.store.lists(p["id"]) if x["kind"] in ("extern_angebot", "bestellung_extern",
                                                                     "bestellung_intern", "pxcc_angebot")
                 and x["partner"] == inp["lieferant"]]
        ref = cands[-1] if cands else None
    if not ref or ref["project_id"] != p["id"]:
        raise ActionError("Bezugsangebot/-bestellung auswählen.")
    tol = float(ctx.store.setting("invoice_tolerance_pct") or 0)
    res = L.compare_items(ref["items"], items, tol, True, "Angebot", "Rechnung")
    lst = save_list(ctx, p, "lieferantenrechnung", items, f"RE {inp['rechnungs_nr']} {inp['lieferant']}",
                    inp["lieferant"], status="geprueft" if res["ok"] else "abweichung",
                    meta={"rechnungs_nr": inp["rechnungs_nr"], "bezug_list_id": ref["id"], "pruefung": res})
    return {"message": ("Rechnung stimmt mit dem Angebot überein (Toleranz " f"{tol:g} %)." if res["ok"] else
                        f"Abweichung: {len(res['abweichungen'])} Position(en), Differenz {D.money(res['differenz'])}."),
            "abgleich": res, "list_id": lst["id"]}


@action("rechnung_freigeben", "Lieferantenrechnung freigeben (4-Augen)",
        [I("list_id", "Rechnung", "select", options_from="lieferantenrechnungen_offen", required=True),
         I("entscheidung", "Entscheidung", "select", options=["freigeben", "ablehnen"], required=True),
         I("begruendung", "Begründung (Pflicht bei Abweichung/Ablehnung)", "textarea")], perm="invoice.approve")
def a_sup_rel(ctx, p, inp):
    lst = ctx.store.get_list(int(inp.get("list_id") or 0))
    if not lst or lst["project_id"] != p["id"] or lst["kind"] != "lieferantenrechnung":
        raise ActionError("Rechnung nicht gefunden.")
    if lst["created_by"] == ctx.actor:
        raise ActionError("Vier-Augen-Prinzip: Die Freigabe muss durch eine andere Person als den Erfasser erfolgen.")
    if lst["status"] in ("freigegeben", "abgelehnt"):
        raise ActionError("Rechnung ist bereits entschieden.")
    ok = lst["meta"].get("pruefung", {}).get("ok")
    if (not ok or inp.get("entscheidung") == "ablehnen") and len((inp.get("begruendung") or "").strip()) < 10:
        raise ActionError("Bitte eine Begründung (mind. 10 Zeichen) angeben.")
    status = "freigegeben" if inp.get("entscheidung") == "freigeben" else "abgelehnt"
    ctx.store.update("lists", {"id": lst["id"]}, {"status": status, "approved_by": ctx.actor,
                                                  "approved_at": time.time(),
                                                  "meta": dict(lst["meta"], begruendung=inp.get("begruendung", ""))})
    ctx.store.audit(ctx.actor, f"lieferantenrechnung.{status}", p["id"], list_id=lst["id"], summe=lst["total"],
                    abweichung=not ok)
    return {"message": f"Rechnung {lst['title']} {status}."}


@action("erp_positionen", "Arbeitsplatzpositionen in ERP anlegen",
        [ITEMS("Arbeitsplatzpositionen (leer = Stundenpositionen aus Angebot)", default_typ="stunden")])
def a_erp(ctx, p, inp):
    offer = need_list(ctx, p, "angebot", "das Angebot")
    pos = items_or(inp, [i for i in offer["items"] if i["typ"] == "stunden"])
    if not pos:
        raise ActionError("Keine Stundenpositionen vorhanden.")
    order_no = ctx.store.step_data(p["id"], "2.4").get("auftrag_nr") or p["number"]
    res, note = ctx.hub.try_call("psi_penta", "create_work_positions", actor=ctx.actor, project_id=p["id"],
                                 order_no=order_no, positions=pos)
    ids = (res or {}).get("positionen") or [f"manuell-{i+1}" for i in range(len(pos))]
    data = [{"id": ids[i] if i < len(ids) else "", "text": x["text"], "rolle": x["rolle"], "stunden": x["menge"]}
            for i, x in enumerate(pos)]
    ctx.store.merge_step_data(p["id"], "3.6", {"erp_positionen": data, "hinweis": note})
    return {"message": f"{len(pos)} Arbeitsplatzpositionen angelegt. {note}"}


def _plan_tasks(store: Store, start: dt.date, delivery: dt.date) -> list[dict]:
    tpl = store.setting("planner_template") or []
    out = []
    for t in tpl:
        base = delivery if t.get("anchor") == "liefertermin" else start
        out.append({"title": t["title"], "bucket": t.get("bucket", ""),
                    "due": str(base + dt.timedelta(days=int(t.get("offset_days", 0))))})
    return out


@action("terminplan", "Terminplan aus Projektvorlage erzeugen",
        [I("start", "Projektstart", "date"), I("liefertermin", "Bestätigter Liefertermin", "date", required=True),
         I("planner", "In MS Planner anlegen", "checkbox", default=True)])
def a_schedule(ctx, p, inp):
    try:
        delivery = dt.date.fromisoformat(inp.get("liefertermin", ""))
    except ValueError:
        raise ActionError("Liefertermin (Rückmeldung des Lieferanten) angeben.")
    start = dt.date.fromisoformat(inp["start"]) if inp.get("start") else (
        dt.date.fromisoformat(p["planned_start"]) if p["planned_start"] else dt.date.today())
    tasks = _plan_tasks(ctx.store, start, delivery)
    plan = {}
    note = "MS Planner nicht verwendet."
    if inp.get("planner", True):
        plan, note = ctx.hub.try_call("ms_planner", "create_plan", actor=ctx.actor, project_id=p["id"],
                                      title=f"{p['number']} {p['title']}", tasks=tasks)
        plan = plan or {}
    end = max(t["due"] for t in tasks) if tasks else str(delivery)
    ctx.store.update("projects", {"id": p["id"]}, {"planned_start": str(start), "planned_end": end,
                                                   "updated_at": time.time()})
    ctx.store.merge_step_data(p["id"], "3.7", {"terminplan": tasks, "liefertermin": str(delivery),
                                               "plan_id": plan.get("plan_id", ""), "planner": note})
    ctx.store.merge_project_data(p["id"], {"planner_plan_id": plan.get("plan_id", "")})
    make_doc(ctx, p, "terminplan", f"Terminplan {p['number']}",
             D.table(["Aufgabe", "Bereich", "Fällig"], [[t["title"], t["bucket"], t["due"]] for t in tasks]))
    return {"message": f"Terminplan mit {len(tasks)} Aufgaben erstellt (Ende {end}). {note}"}


@action("info_anfordern", "Informationen beim Kunden anfordern",
        [I("punkte", "Benötigte Informationen (eine je Zeile)", "textarea", required=True),
         I("frist", "Frist", "date"), I("an", "Empfänger (leer = Kunde)", "email")])
def a_info_req(ctx, p, inp):
    pts = [x.strip("-• ").strip() for x in (inp.get("punkte") or "").splitlines() if x.strip()]
    if not pts:
        raise ActionError("Mindestens eine Information angeben.")
    for x in pts:
        ctx.store.insert("info_requests", {"project_id": p["id"], "item": x, "due": inp.get("frist", ""),
                                           "status": "angefordert", "requested_at": time.time()})
    draft_mail(ctx, p, "info_anforderung", [inp.get("an") or p["customer_email"]],
               f"Benötigte Projektinformationen {p['number']}",
               "Guten Tag,\n\nfür die weitere Bearbeitung des Projekts benötigen wir folgende Informationen"
               + (f" bis zum {inp['frist']}" if inp.get("frist") else "") + ":\n\n"
               + "\n".join(f"- {x}" for x in pts) + f"\n\nVielen Dank und freundliche Grüße\n{signer(ctx)}")
    return {"message": f"{len(pts)} Informationen angefordert (E-Mail-Entwurf im Postausgang)."}


@action("info_erhalten", "Information als erhalten markieren",
        [I("id", "Information", "select", options_from="info_offen", required=True), I("notiz", "Notiz")])
def a_info_rec(ctx, p, inp):
    r = ctx.store.one("SELECT * FROM info_requests WHERE id=? AND project_id=?", (int(inp.get("id") or 0), p["id"]))
    if not r:
        raise ActionError("Eintrag nicht gefunden.")
    ctx.store.update("info_requests", {"id": r["id"]}, {"status": "erhalten", "received_at": time.time(),
                                                        "note": inp.get("notiz", "")})
    return {"message": f"„{r['item']}“ erhalten."}


@action("inbetriebnahme", "Inbetriebnahme dokumentieren",
        [I("datum", "Datum Inbetriebnahme", "date", required=True), I("teilnehmer", "Teilnehmer"),
         I("ergebnis", "Ergebnis / Messwerte / Besonderheiten", "textarea")])
def a_ibn(ctx, p, inp):
    if not inp.get("datum"):
        raise ActionError("Datum angeben.")
    ctx.store.merge_step_data(p["id"], "3.9", {"ibn_datum": inp["datum"], "teilnehmer": inp.get("teilnehmer", ""),
                                               "ergebnis": inp.get("ergebnis", "")})
    make_doc(ctx, p, "inbetriebnahme", f"Inbetriebnahmeprotokoll {p['number']}",
             D.kv({"Datum": inp["datum"], "Teilnehmer": inp.get("teilnehmer", "")}) + D.para(inp.get("ergebnis", ""))
             + D.signatures("Service", "Kunde"))
    return {"message": "Inbetriebnahme dokumentiert."}


@action("service_anfrage", "Rückmeldung Stundenbudget beim Service anfordern", [I("an", "E-Mail Service", "email")])
def a_srv_req(ctx, p, inp):
    to = inp.get("an") or ctx.store.setting("service_email")
    if not to:
        raise ActionError("E-Mail des Service angeben (oder in den Einstellungen hinterlegen).")
    kpi = L.controlling(ctx.store, p)
    draft_mail(ctx, p, "service_anfrage", [to], f"Rückmeldung Stundenbudget {p['number']}",
               f"Hallo Service-Team,\n\nbitte meldet die für die Inbetriebnahme von {p['number']} ({p['title']}) "
               f"angefallenen Stunden zurück.\n\nBudget gesamt: {kpi['budget_stunden']:g} h\nBisher gebucht: "
               f"{kpi['ist_stunden']:g} h\n\nDanke und Gruß\n{signer(ctx)}")
    return {"message": "Anfrage an den Service als E-Mail-Entwurf erstellt."}


@action("service_rueckmeldung", "Service-Stunden erfassen",
        [I("stunden", "Stunden", "number", required=True), I("person", "Techniker"), I("datum", "Datum", "date"),
         I("bemerkung", "Bemerkung")])
def a_srv_hours(ctx, p, inp):
    h = F(inp.get("stunden"))
    if h <= 0 or h > 1000:
        raise ActionError("Stunden zwischen 0 und 1000 angeben.")
    ctx.store.insert("time_entries", {"project_id": p["id"], "person": inp.get("person") or "Service",
                                      "day": inp.get("datum") or str(dt.date.today()), "hours": h,
                                      "activity": inp.get("bemerkung") or "Inbetriebnahme", "source": "service",
                                      "created_at": time.time()})
    ctx.store.merge_step_data(p["id"], "3.9.1", {"service_rueckmeldung": True})
    L.check_claiming(ctx.store, ctx.store.project(p["id"]), ctx.actor)
    return {"message": f"{h:g} h Service gebucht."}


# ================================================================== 4 Projektcontrolling
@action("fortschritt", "Fortschritt & Plantermine aktualisieren",
        [I("progress_pct", "Fertigstellungsgrad (%)", "number", required=True),
         I("planned_start", "Planstart", "date"), I("planned_end", "Planende", "date")])
def a_progress(ctx, p, inp):
    v = F(inp.get("progress_pct"))
    if not 0 <= v <= 100:
        raise ActionError("Fortschritt 0–100 %.")
    upd = {"progress_pct": v, "updated_at": time.time()}
    upd.update({k: inp[k] for k in ("planned_start", "planned_end") if inp.get(k)})
    ctx.store.update("projects", {"id": p["id"]}, upd)
    ctx.store.audit(ctx.actor, "fortschritt", p["id"], pct=v)
    return {"message": f"Fortschritt {v:g} % gespeichert."}


@action("stunden_buchen", "Stunden buchen",
        [I("stunden", "Stunden", "number", required=True), I("person", "Person (leer = ich)"),
         I("datum", "Datum", "date"), I("taetigkeit", "Tätigkeit")], perm="time.book")
def a_book(ctx, p, inp):
    h = F(inp.get("stunden"))
    if h <= 0 or h > 24:
        raise ActionError("Stunden je Buchung zwischen 0 und 24.")
    ctx.store.insert("time_entries", {"project_id": p["id"], "person": inp.get("person") or ctx.actor,
                                      "day": inp.get("datum") or str(dt.date.today()), "hours": h,
                                      "activity": inp.get("taetigkeit", ""), "source": "manuell",
                                      "created_at": time.time()})
    ctx.store.audit(ctx.actor, "stunden.gebucht", p["id"], stunden=h)
    c = L.check_claiming(ctx.store, ctx.store.project(p["id"]), ctx.actor)
    return {"message": f"{h:g} h gebucht." + (" Claiming-Schwelle erreicht – Claim-Entwurf angelegt." if c else "")}


@action("stunden_import", "Stunden aus PSI Stundenbogen importieren", [I("seit", "Buchungen seit", "date")])
def a_import(ctx, p, inp):
    res, note = ctx.hub.try_call("psi_stundenbogen", "fetch_hours", actor=ctx.actor, project_id=p["id"],
                                 project_no=p["number"], since=inp.get("seit") or "")
    if res is None:
        raise ActionError(note)
    n = 0
    for e in res.get("entries", []):
        ext = f"psi:{e.get('id')}"
        if ctx.store.one("SELECT 1 FROM time_entries WHERE ext_id=?", (ext,)):
            continue
        ctx.store.insert("time_entries", {"project_id": p["id"], "person": str(e.get("person", ""))[:80],
                                          "day": str(e.get("day", ""))[:10], "hours": F(e.get("hours")),
                                          "activity": str(e.get("activity", ""))[:200], "source": "psi_stundenbogen",
                                          "ext_id": ext, "created_at": time.time()})
        n += 1
    c = L.check_claiming(ctx.store, ctx.store.project(p["id"]), ctx.actor)
    return {"message": f"{n} neue Buchungen importiert." + (" Claim-Entwurf angelegt (Schwelle)." if c else "")}


@action("dreieck_snapshot", "Controlling-Snapshot (magisches Dreieck) ablegen")
def a_snapshot(ctx, p, inp):
    k = L.controlling(ctx.store, p)
    tri = k["dreieck"]
    body = (D.table(["Dimension", "Kennzahl", "Ampel", "Erläuterung"],
                    [["Leistung", tri["leistung"]["wert"], tri["leistung"]["ampel"], tri["leistung"]["text"]],
                     ["Zeit", tri["zeit"]["wert"], tri["zeit"]["ampel"], tri["zeit"]["text"]],
                     ["Kosten", tri["kosten"]["wert"], tri["kosten"]["ampel"], tri["kosten"]["text"]]])
            + D.kv({"Budget (inkl. Nachträge)": f"{k['budget_stunden']:g} h", "Ist": f"{k['ist_stunden']:g} h",
                    "Verbrauch": f"{k['verbrauch_pct']:g} %", "Fortschritt": f"{k['fortschritt_pct']:g} %",
                    "Hochrechnung": f"{k['eac_stunden'] or '–'} h", "Ist-Kosten": D.money(k["ist_kosten"]),
                    "Deckungsbeitrag (Plan-Erlös − Ist)": D.money(k["deckungsbeitrag"])})
            + "<h2>Warnungen</h2>" + ("".join(f"<p>⚠ {D.e(w)}</p>" for w in k["warnungen"]) or "<p>keine</p>"))
    did = make_doc(ctx, p, "controlling", f"Controlling {p['number']} {dt.date.today():%d.%m.%Y}", body)
    return {"message": "Snapshot abgelegt.", "doc_id": did}


@action("evidanza_export", "Kennzahlen an Evidanza übertragen")
def a_evidanza(ctx, p, inp):
    k = L.controlling(ctx.store, p)
    res, note = ctx.hub.try_call("evidanza", "push_kpis", actor=ctx.actor, project_id=p["id"], project_no=p["number"],
                                 kpis={x: k[x] for x in ("budget_stunden", "ist_stunden", "fortschritt_pct", "spi",
                                                         "cpi", "eac_stunden", "ist_kosten", "erloes_plan")})
    if res is None:
        raise ActionError(note)
    return {"message": note}


@action("claim_anlegen", "Claim anlegen (Änderung/Ergänzung)",
        [I("trigger", "Anlass", "select", options=["aenderung", "ergaenzung"], required=True),
         I("beschreibung", "Beschreibung", "textarea", required=True), I("stunden", "Mehrstunden", "number"),
         I("betrag", "Betrag netto (leer = Stunden × Satz)", "number")])
def a_claim(ctx, p, inp):
    if len((inp.get("beschreibung") or "").strip()) < 5:
        raise ActionError("Beschreibung angeben.")
    h = F(inp.get("stunden"))
    amount = F(inp.get("betrag")) or round(h * p["hourly_rate"], 2)
    cid = ctx.store.insert("claims", {"project_id": p["id"], "trigger": inp.get("trigger") or "aenderung",
                                      "description": inp["beschreibung"], "hours": h, "amount": amount,
                                      "status": "entwurf", "created_by": ctx.actor, "created_at": time.time()})
    ctx.store.audit(ctx.actor, "claim.angelegt", p["id"], claim_id=cid, betrag=amount)
    return {"message": f"Claim #{cid} über {D.money(amount)} angelegt."}


@action("claim_status", "Claim-Status ändern",
        [I("claim_id", "Claim", "select", options_from="claims_offen", required=True),
         I("status", "Neuer Status", "select", options=["an_kunde", "angenommen", "abgelehnt"], required=True)])
def a_claim_status(ctx, p, inp):
    c = ctx.store.one("SELECT * FROM claims WHERE id=? AND project_id=?", (int(inp.get("claim_id") or 0), p["id"]))
    if not c:
        raise ActionError("Claim nicht gefunden.")
    st = inp.get("status")
    if st not in ("an_kunde", "angenommen", "abgelehnt"):
        raise ActionError("Ungültiger Status.")
    ctx.store.update("claims", {"id": c["id"]}, {"status": st, "decided_at": time.time() if st != "an_kunde" else None})
    if st == "an_kunde":
        did = make_doc(ctx, p, "claim", f"Nachtrag / Claim #{c['id']} {p['number']}",
                       D.kv({"Anlass": c["trigger"], "Mehrstunden": f"{c['hours']:g} h",
                             "Betrag netto": D.money(c["amount"])}) + D.para(c["description"]))
        draft_mail(ctx, p, "claim", [p["customer_email"]], f"Nachtrag zu Projekt {p['number']}",
                   f"Sehr geehrte Damen und Herren,\n\nwir zeigen hiermit einen Mehraufwand an:\n\n{c['description']}\n\n"
                   f"Mehrstunden: {c['hours']:g} h, Betrag netto: {D.money(c['amount'])}\n\nWir bitten um Freigabe.\n\n"
                   f"Mit freundlichen Grüßen\n{signer(ctx)}")
    ctx.store.audit(ctx.actor, "claim.status", p["id"], claim_id=c["id"], status=st)
    return {"message": f"Claim #{c['id']}: {st}."}


@action("status_einstellungen", "Intervall Statusinformation einstellen",
        [I("intervall_tage", "Intervall (Tage, 0 = aus)", "number", required=True),
         I("naechster", "Nächster Bericht am", "date"),
         I("schwelle_pct", "Claiming-Schwelle (% der Stunden)", "number")])
def a_status_cfg(ctx, p, inp):
    days = int(F(inp.get("intervall_tage")))
    if not 0 <= days <= 365:
        raise ActionError("Intervall 0–365 Tage.")
    upd = {"status_interval_days": days, "updated_at": time.time()}
    if inp.get("naechster"):
        upd["status_next_due"] = dt.datetime.fromisoformat(inp["naechster"]).timestamp()
    elif days and not p["status_next_due"]:
        upd["status_next_due"] = time.time() + days * 86400
    if inp.get("schwelle_pct") not in (None, ""):
        s = F(inp["schwelle_pct"])
        if not 10 <= s <= 150:
            raise ActionError("Schwelle 10–150 %.")
        upd["claim_threshold"] = s / 100
    ctx.store.update("projects", {"id": p["id"]}, upd)
    ctx.store.audit(ctx.actor, "status.einstellungen", p["id"], intervall=days, schwelle=upd.get("claim_threshold"))
    return {"message": "Einstellungen gespeichert."}


@action("status_jetzt", "Statusbericht jetzt erstellen (Entwurf)")
def a_status_now(ctx, p, inp):
    oid = L.create_status_draft(ctx.store, p, ctx.actor)
    return {"message": f"Statusbericht-Entwurf #{oid} im Postausgang."}


@action("status_ki", "Statusbericht mit KI formulieren (Entwurf)",
        [I("hinweise", "Zusätzliche Hinweise an die KI", "textarea")], perm="ai.use")
def a_status_ai(ctx, p, inp):
    names = [c["name"] for c in ctx.store.q("SELECT name FROM contacts WHERE project_id=?", (p["id"],))]
    pl = ctx.store.user(p["pl_user_id"]) if p["pl_user_id"] else None
    if pl:
        names.append(pl["display_name"])
    try:
        text = ctx.ai.complete("statusbericht",
                               "Formuliere aus den Projektdaten einen kurzen, freundlichen Statusbericht an den Kunden. "
                               + (inp.get("hinweise") or ""), L.status_text(ctx.store, p), ctx.actor, p["id"], names)
    except IntegrationError as e:
        raise ActionError(str(e))
    oid = L.create_status_draft(ctx.store, p, ctx.actor, body=text, ai=True)
    return {"message": f"KI-Entwurf #{oid} im Postausgang – bitte prüfen und freigeben."}


@action("abnahme", "Abnahmeprotokoll erstellen",
        [I("datum", "Datum Abnahme", "date", required=True),
         I("ergebnis", "Ergebnis", "select", options=["abgenommen", "mit_maengeln", "verweigert"], required=True),
         I("maengel", "Mängel (eine je Zeile)", "textarea"), I("maengel_behoben", "Mängel behoben", "checkbox"),
         I("kunde", "Teilnehmer Kunde"), I("intern", "Teilnehmer intern")])
def a_accept(ctx, p, inp):
    if inp.get("ergebnis") not in ("abgenommen", "mit_maengeln", "verweigert"):
        raise ActionError("Ergebnis wählen.")
    defects = [x.strip() for x in (inp.get("maengel") or "").splitlines() if x.strip()]
    ctx.store.merge_step_data(p["id"], "4.4", {"ergebnis": inp["ergebnis"], "datum": inp.get("datum"),
                                               "maengel": defects, "maengel_behoben": bool(inp.get("maengel_behoben"))})
    order = ctx.store.latest_list(p["id"], "bestellung_kunde")
    body = (D.kv({"Datum": inp.get("datum", ""), "Ergebnis": {"abgenommen": "Abgenommen ohne Mängel",
                                                              "mit_maengeln": "Abgenommen mit Mängeln",
                                                              "verweigert": "Abnahme verweigert"}[inp["ergebnis"]],
                  "Teilnehmer Kunde": inp.get("kunde", ""), "Teilnehmer intern": inp.get("intern", "")})
            + "<h2>Leistungsumfang</h2>" + D.items_table(order["items"] if order else [], with_price=False)
            + "<h2>Mängel</h2>" + D.table(["Nr.", "Mangel", "Status"],
                                          [[n + 1, d, "behoben" if inp.get("maengel_behoben") else "offen"]
                                           for n, d in enumerate(defects)])
            + "<p>Mit der Unterschrift bestätigt der Auftraggeber die Abnahme der Leistung im oben genannten Umfang.</p>"
            + D.signatures("Auftraggeber", "Auftragnehmer"))
    did = make_doc(ctx, p, "abnahmeprotokoll", f"Abnahmeprotokoll {p['number']}", body)
    return {"message": f"Abnahmeprotokoll erstellt ({inp['ergebnis']}).", "doc_id": did}


# ================================================================== 5 Rechnungsstellung
@action("soll_ist", "Soll-Ist-Abgleich durchführen")
def a_soll_ist(ctx, p, inp):
    r = L.soll_ist(ctx.store, p)
    ctx.store.merge_step_data(p["id"], "5.1", {"soll_ist": r})
    m = r["material"]
    body = (D.kv({"Stunden Soll": f"{r['stunden']['soll']:g} h", "Stunden Ist": f"{r['stunden']['ist']:g} h",
                  "Differenz": f"{r['stunden']['differenz']:+g} h", "Auftragswert": D.money(r["auftragswert"]),
                  "Angenommene Nachträge": D.money(r["nachtraege"]["betrag"]),
                  "Abrechenbar": D.money(r["abrechenbar"])})
            + "<h2>Material Soll/Ist</h2>" + D.table(["Art", "Position", "Soll", "Ist", "Hinweis"],
                                                     [[d["art"], d["position"], d.get("Soll", ""), d.get("Ist", ""),
                                                       d["hinweis"]] for d in m["abweichungen"]]))
    make_doc(ctx, p, "soll_ist", f"Soll-Ist-Abgleich {p['number']}", body)
    return {"message": f"Soll-Ist: {r['stunden']['ist']:g}/{r['stunden']['soll']:g} h, "
                       f"{len(m['abweichungen'])} Materialabweichung(en).", "soll_ist": r}


@action("asb", "Abschlussbericht (ASB) erstellen & an Orderhandling",
        [I("zusammenfassung", "Zusammenfassung", "textarea", required=True),
         I("abrechnung", "Hinweise zur Abrechnung", "textarea"), I("besonderheiten", "Besonderheiten", "textarea"),
         I("an", "E-Mail Orderhandling (leer = Einstellung)", "email")])
def a_asb(ctx, p, inp):
    si = ctx.store.step_data(p["id"], "5.1").get("soll_ist") or L.soll_ist(ctx.store, p)
    claims = ctx.store.q("SELECT * FROM claims WHERE project_id=?", (p["id"],))
    pl = ctx.store.user(p["pl_user_id"]) if p["pl_user_id"] else None
    body = (D.kv({"Projektleiter": pl["display_name"] if pl else "–",
                  "Auftragsnummer": ctx.store.step_data(p["id"], "2.4").get("auftrag_nr", ""),
                  "Auftragswert": D.money(si["auftragswert"]), "Abrechenbar gesamt": D.money(si["abrechenbar"]),
                  "Stunden Soll / Ist": f"{si['stunden']['soll']:g} h / {si['stunden']['ist']:g} h",
                  "Abnahme": ctx.store.step_data(p["id"], "4.4").get("ergebnis", "–")})
            + "<h2>Zusammenfassung</h2>" + D.para(inp.get("zusammenfassung", ""))
            + "<h2>Nachträge / Claims</h2>" + D.table(["#", "Anlass", "Status", "Betrag"],
                                                      [[c["id"], c["trigger"], c["status"], D.money(c["amount"])]
                                                       for c in claims])
            + "<h2>Hinweise zur Abrechnung</h2>" + D.para(inp.get("abrechnung", ""))
            + "<h2>Besonderheiten</h2>" + D.para(inp.get("besonderheiten", "")))
    did = make_doc(ctx, p, "asb", f"Abschlussbericht (ASB) {p['number']}", body)
    order_no = ctx.store.step_data(p["id"], "2.4").get("auftrag_nr") or p["number"]
    res, note = ctx.hub.try_call("psi_penta", "send_asb", actor=ctx.actor, project_id=p["id"], order_no=order_no,
                                 summary=inp.get("zusammenfassung", ""), billable=si["abrechenbar"])
    to = inp.get("an") or ctx.store.setting("orderhandling_email")
    if to:
        draft_mail(ctx, p, "asb", [to], f"ASB {p['number']} – bitte Rechnung vorbereiten",
                   f"Hallo Orderhandling,\n\nder Abschlussbericht zu {p['number']} ({p['title']}) liegt im ProjektHub "
                   f"(Dokument #{did}).\nAbrechenbar gesamt: {D.money(si['abrechenbar'])}\n\nGruß\n{signer(ctx)}")
    elif not res:
        raise ActionError("Weder PSI Penta noch eine E-Mail für das Orderhandling konfiguriert.")
    return {"message": f"ASB erstellt. {note if res else 'E-Mail-Entwurf an Orderhandling im Postausgang.'}",
            "doc_id": did}


@action("rechnung_entwurf", "Rechnungsentwurf erzeugen (Auftrag + Nachträge)")
def a_inv_draft(ctx, p, inp):
    order = need_list(ctx, p, "bestellung_kunde", "die Bestellung")
    items = list(order["items"])
    for c in ctx.store.q("SELECT * FROM claims WHERE project_id=? AND status='angenommen'", (p["id"],)):
        items.append({"artikel": f"NT-{c['id']}", "text": f"Nachtrag: {c['description'][:80]}", "menge": 1,
                      "preis": c["amount"], "typ": "sonstiges"})
    # Stundenpositionen nach Aufwand: Ist-Stunden statt Soll
    actual = L.booked_hours(ctx.store, p["id"])
    hours = [i for i in items if i["typ"] == "stunden"]
    planned = sum(i["menge"] for i in hours)
    if hours and planned and actual:
        factor = actual / planned
        items = [dict(i, menge=round(i["menge"] * factor, 2)) if i["typ"] == "stunden" else i for i in items]
    lst = save_list(ctx, p, "rechnung", items, "Rechnungsentwurf", p["customer"], status="entwurf",
                    meta={"nach_aufwand": bool(hours), "ist_stunden": actual})
    return {"message": f"Rechnungsentwurf über {D.money(lst['total'])} erstellt – Prüfung durch den Projektleiter."}


@action("rechnung_pruefen", "Rechnung prüfen (Projektleiter)",
        [I("ok", "Rechnung sachlich und rechnerisch richtig", "checkbox", required=True), I("bemerkung", "Bemerkung")])
def a_inv_check(ctx, p, inp):
    if ctx.user["id"] != p["pl_user_id"]:
        raise ActionError("Nur der zugewiesene Projektleiter darf die Rechnung prüfen.")
    inv = need_list(ctx, p, "rechnung", "den Rechnungsentwurf")
    if not inp.get("ok"):
        raise ActionError("Bitte die sachliche/rechnerische Richtigkeit bestätigen oder den Entwurf neu erzeugen.")
    ctx.store.update("lists", {"id": inv["id"]}, {"status": "geprueft", "approved_by": ctx.actor,
                                                  "approved_at": time.time(),
                                                  "meta": dict(inv["meta"], bemerkung=inp.get("bemerkung", ""))})
    ctx.store.audit(ctx.actor, "rechnung.geprueft", p["id"], list_id=inv["id"], summe=inv["total"])
    return {"message": "Rechnung geprüft."}


@action("rechnung_versenden", "Rechnung versenden", [I("rechnung_nr", "Rechnungsnummer (falls ohne PSI Penta)")])
def a_inv_send(ctx, p, inp):
    inv = need_list(ctx, p, "rechnung", "den Rechnungsentwurf")
    if inv["status"] != "geprueft":
        raise ActionError("Die Rechnung muss zuerst vom Projektleiter geprüft werden.")
    order_no = ctx.store.step_data(p["id"], "2.4").get("auftrag_nr") or p["number"]
    res, note = ctx.hub.try_call("psi_penta", "create_invoice", actor=ctx.actor, project_id=p["id"],
                                 order_no=order_no, items=inv["items"], total=inv["total"])
    no = (res or {}).get("rechnung_nr") or inp.get("rechnung_nr")
    if not no:
        raise ActionError("Ohne PSI Penta bitte die Rechnungsnummer angeben.")
    did = make_doc(ctx, p, "rechnung", f"Rechnung {no}", D.kv({"Rechnungsnummer": no, "Auftrag": order_no})
                   + D.items_table(inv["items"]))
    if not res:
        draft_mail(ctx, p, "rechnung", [p["customer_email"]], f"Rechnung {no} – {p['title']}",
                   f"Sehr geehrte Damen und Herren,\n\nanbei erhalten Sie unsere Rechnung {no} über "
                   f"{D.money(inv['total'])} netto.\n\nMit freundlichen Grüßen\n{signer(ctx)}")
    ctx.store.update("lists", {"id": inv["id"]}, {"status": "versendet", "meta": dict(inv["meta"], rechnung_nr=no)})
    ctx.store.audit(ctx.actor, "rechnung.versendet", p["id"], rechnung_nr=no, summe=inv["total"])
    return {"message": f"Rechnung {no} versendet. {note if res else 'E-Mail-Entwurf im Postausgang.'}", "doc_id": did}


@action("review", "Projektreview dokumentieren",
        [I("gut", "Was lief gut?", "textarea", required=True), I("besser", "Was machen wir künftig besser?", "textarea"),
         I("zufriedenheit", "Kundenzufriedenheit", "select", options=["sehr hoch", "hoch", "mittel", "niedrig"]),
         I("massnahmen", "Maßnahmen / Lessons learned", "textarea")])
def a_review(ctx, p, inp):
    k = L.controlling(ctx.store, p)
    body = (D.kv({"Budget / Ist": f"{k['budget_stunden']:g} h / {k['ist_stunden']:g} h", "SPI": k["spi"] or "–",
                  "CPI": k["cpi"] or "–", "Kundenzufriedenheit": inp.get("zufriedenheit", "")})
            + "<h2>Was lief gut?</h2>" + D.para(inp.get("gut", "")) + "<h2>Verbesserungen</h2>"
            + D.para(inp.get("besser", "")) + "<h2>Maßnahmen / Lessons learned</h2>" + D.para(inp.get("massnahmen", "")))
    did = make_doc(ctx, p, "projektreview", f"Projektreview {p['number']}", body)
    return {"message": "Projektreview dokumentiert.", "doc_id": did}


@action("mails_ablegen", "Projekt-E-Mails ablegen", [I("manuell", "Manuell abgelegt (ohne Schnittstelle)", "checkbox")])
def a_mails(ctx, p, inp):
    for name in ("mailhub", "m365"):
        if ctx.hub.active(name):
            try:
                res = ctx.hub.call(name, "file_emails", actor=ctx.actor, project_id=p["id"], project_no=p["number"])
            except IntegrationError as e:
                raise ActionError(str(e))
            ctx.store.merge_step_data(p["id"], "5.5.2", {"mails_abgelegt": res})
            return {"message": f"{res.get('verschoben', 0)} E-Mails nach {res.get('ordner')} verschoben."}
    if not inp.get("manuell"):
        raise ActionError("Keine Mail-Schnittstelle aktiv – manuelle Ablage bestätigen.")
    ctx.store.merge_step_data(p["id"], "5.5.2", {"mails_abgelegt": {"manuell": True, "von": ctx.actor}})
    return {"message": "Manuelle Ablage dokumentiert."}


@action("planner_abschluss", "MS Planner-Aufgaben prüfen & abschließen",
        [I("abschliessen", "Offene Aufgaben abschließen", "checkbox", default=True),
         I("manuell", "Ohne Planner: manuell geprüft", "checkbox")])
def a_planner_close(ctx, p, inp):
    plan_id = p["data"].get("planner_plan_id")
    if plan_id and ctx.hub.active("ms_planner"):
        tasks = ctx.hub.call("ms_planner", "list_tasks", actor=ctx.actor, project_id=p["id"], plan_id=plan_id)["tasks"]
        open_t = [t for t in tasks if t.get("percent", 0) < 100]
        if open_t and not inp.get("abschliessen"):
            raise ActionError(f"{len(open_t)} offene Aufgaben: " + ", ".join(t["title"] for t in open_t[:5]))
        n = ctx.hub.call("ms_planner", "complete_tasks", actor=ctx.actor, project_id=p["id"],
                         plan_id=plan_id)["abgeschlossen"] if open_t else 0
        ctx.store.merge_step_data(p["id"], "5.5.3", {"planner_geschlossen": {"aufgaben": len(tasks), "abgeschlossen": n}})
        return {"message": f"{len(tasks)} Planner-Aufgaben geprüft, {n} abgeschlossen."}
    if not inp.get("manuell"):
        raise ActionError("Kein Planner-Plan verknüpft – manuelle Prüfung bestätigen.")
    ctx.store.merge_step_data(p["id"], "5.5.3", {"planner_geschlossen": {"manuell": True}})
    return {"message": "Manuelle Prüfung dokumentiert."}


# ------------------------------------------------------------------ dynamische Auswahllisten
def options(ctx: Ctx, p: dict, source: str) -> list[dict]:
    s = ctx.store
    if source == "projektleiter":
        sug = L.suggest_pl(s, L.pl_hours_of(p, s))
        return [{"value": "", "label": f"Vorschlag: {sug['vorschlag']['name']}" if sug else "–"}] + [
            {"value": r["user_id"], "label": f"{r['name']} – Auslastung {r['auslastung_pct']} % "
                                             f"({r['aktive_projekte']} Projekte)"} for r in (sug["alle"] if sug else [])]
    if source == "einkaufslisten":
        return [{"value": x["id"], "label": f"{x['title']} ({x['partner']}) {D.money(x['total'])}"}
                for x in s.lists(p["id"]) if x["kind"] in ("extern_angebot", "bestellung_extern", "bestellung_intern",
                                                           "pxcc_angebot")]
    if source == "lieferantenrechnungen_offen":
        return [{"value": x["id"], "label": f"{x['title']} {D.money(x['total'])} – {x['status']} (erfasst von "
                                            f"{x['created_by']})"}
                for x in s.lists(p["id"], "lieferantenrechnung") if x["status"] not in ("freigegeben", "abgelehnt")]
    if source == "info_offen":
        return [{"value": r["id"], "label": r["item"]}
                for r in s.q("SELECT * FROM info_requests WHERE project_id=? AND status!='erhalten'", (p["id"],))]
    if source == "claims_offen":
        return [{"value": c["id"], "label": f"#{c['id']} {c['trigger']} {D.money(c['amount'])} ({c['status']})"}
                for c in s.q("SELECT * FROM claims WHERE project_id=? AND status IN ('entwurf','an_kunde')", (p["id"],))]
    return []


def spec(ctx: Ctx, p: dict, name: str) -> dict:
    a = ACTIONS[name]
    inputs = []
    for i in a["inputs"]:
        i = dict(i)
        if "options_from" in i:
            i["options"] = options(ctx, p, i["options_from"])
        inputs.append(i)
    return {"name": name, "label": a["label"], "inputs": inputs, "perm": a["perm"]}


def run(ctx: Ctx, p: dict, step_key: str, name: str, inp: dict) -> dict:
    from .workflow import BY_KEY, applicable
    st = BY_KEY.get(step_key)
    if not st or name not in st["actions"] or name not in ACTIONS:
        raise ActionError("Aktion gehört nicht zu diesem Schritt.")
    if not applicable(st, p):
        raise ActionError("Schritt entfällt für dieses Projekt.")
    if p["status"] != "aktiv":
        raise ActionError("Projekt ist nicht aktiv.")
    perm = ACTIONS[name]["perm"] or st["perm"]
    if not has_perm(ctx.user["roles"], perm):
        raise PermissionError(perm)
    inp = dict(inp or {})
    for spec_in in ACTIONS[name]["inputs"]:
        if spec_in["name"] not in inp and "default" in spec_in:
            inp[spec_in["name"]] = spec_in["default"]
    res = ACTIONS[name]["fn"](ctx, p, inp)
    cur = ctx.store.steps(p["id"]).get(step_key, {})
    if cur.get("status") in (None, "offen"):
        ctx.store.set_step(p["id"], step_key, status="in_arbeit")
    ctx.store.audit(ctx.actor, f"aktion.{name}", p["id"], schritt=step_key)
    return res
