"""Fachlogik: Positionsabgleiche, Projektleiter-Auswahl, magisches Dreieck, Claiming, Soll-Ist, Statusberichte."""
from __future__ import annotations

import datetime as dt
import re
import time

from .db import Store

ITEM_TYPES = {"material", "dienstleistung", "stunden", "extern", "sonstiges"}


# ============================================================== Positionen
def norm_item(raw: dict, idx: int = 0) -> dict:
    """Normalisiert eine Position (aus Konfigurator, Bestellung, Rechnung …)."""
    def num(v, d=0.0):
        try:
            return float(str(v).replace(",", ".")) if v not in (None, "") else d
        except ValueError:
            return d
    typ = str(raw.get("typ") or raw.get("type") or "material").lower()
    return {
        "pos": str(raw.get("pos") or idx + 1),
        "artikel": str(raw.get("artikel") or raw.get("article") or raw.get("sku") or "").strip(),
        "text": str(raw.get("text") or raw.get("description") or raw.get("bezeichnung") or "").strip(),
        "menge": num(raw.get("menge", raw.get("qty", 1)), 1.0),
        "einheit": str(raw.get("einheit") or raw.get("unit") or ("h" if typ == "stunden" else "Stk")),
        "preis": round(num(raw.get("preis", raw.get("price", 0))), 4),
        "typ": typ if typ in ITEM_TYPES else "sonstiges",
        "rolle": str(raw.get("rolle") or raw.get("role") or ""),
        "liefertermin": str(raw.get("liefertermin") or raw.get("delivery_date") or ""),
    }


def norm_items(items: list[dict]) -> list[dict]:
    return [norm_item(it, i) for i, it in enumerate(items or [])]


def items_total(items: list[dict]) -> float:
    return round(sum(i["menge"] * i["preis"] for i in items), 2)


def _key(it: dict) -> str:
    return (it.get("artikel") or "").lower() or re.sub(r"\s+", " ", (it.get("text") or "").lower()).strip()


def compare_items(soll: list[dict], ist: list[dict], tolerance_pct: float = 0.0,
                  check_price: bool = True, label_soll: str = "Soll", label_ist: str = "Ist") -> dict:
    """Vergleicht zwei Positionslisten. Ergebnis: Abweichungen + Summen.

    art: fehlt (in Ist), zusaetzlich (nur in Ist), menge, preis
    """
    a, b = {}, {}
    for it in soll:
        k = _key(it)
        if k in a:
            a[k] = dict(a[k], menge=a[k]["menge"] + it["menge"])
        else:
            a[k] = dict(it)
    for it in ist:
        k = _key(it)
        if k in b:
            b[k] = dict(b[k], menge=b[k]["menge"] + it["menge"])
        else:
            b[k] = dict(it)
    diffs = []
    tol = tolerance_pct / 100.0
    for k, x in a.items():
        y = b.get(k)
        name = x["artikel"] or x["text"]
        if not y:
            diffs.append({"art": "fehlt", "position": name, "text": x["text"], label_soll: x["menge"], label_ist: 0,
                          "hinweis": f"in {label_ist} nicht vorhanden"})
            continue
        if abs(x["menge"] - y["menge"]) > 1e-9:
            diffs.append({"art": "menge", "position": name, "text": x["text"], label_soll: x["menge"],
                          label_ist: y["menge"], "hinweis": f"Menge {x['menge']:g} → {y['menge']:g}"})
        if check_price and x["preis"] and abs(y["preis"] - x["preis"]) > max(abs(x["preis"]) * tol, 0.005):
            diffs.append({"art": "preis", "position": name, "text": x["text"], label_soll: x["preis"],
                          label_ist: y["preis"], "hinweis": f"Preis {x['preis']:.2f} → {y['preis']:.2f}"})
    for k, y in b.items():
        if k not in a:
            diffs.append({"art": "zusaetzlich", "position": y["artikel"] or y["text"], "text": y["text"],
                          label_soll: 0, label_ist: y["menge"], "hinweis": f"nur in {label_ist}"})
    ts, ti = items_total(soll), items_total(ist)
    delta = round(ti - ts, 2)
    within = abs(delta) <= abs(ts) * tol + 0.005 if ts else abs(delta) < 0.005
    return {"ok": not diffs and within, "abweichungen": diffs, "summe_soll": ts, "summe_ist": ti,
            "differenz": delta, "toleranz_pct": tolerance_pct, "labels": [label_soll, label_ist],
            "geprueft_am": time.time()}


def surplus_items(bedarf: list[dict], auftrag: list[dict]) -> list[dict]:
    """Positionen/Mengen, die über den Auftrag hinausgehen (für Nachtragsangebot)."""
    ordered: dict[str, dict] = {}
    for it in auftrag:
        ordered.setdefault(_key(it), dict(it, menge=0))
        ordered[_key(it)]["menge"] += it["menge"]
    out = []
    for it in bedarf:
        o = ordered.get(_key(it))
        extra = it["menge"] - (o["menge"] if o else 0)
        if extra > 1e-9:
            price = it["preis"] or (o["preis"] if o else 0)
            out.append(dict(it, menge=extra, preis=price))
            if o:
                o["menge"] = max(o["menge"] - it["menge"], 0)
    return out


# ============================================================== Stunden
def booked_hours(store: Store, pid: int, person: str | None = None) -> float:
    if person:
        r = store.one("SELECT COALESCE(SUM(hours),0) h FROM time_entries WHERE project_id=? AND person=?", (pid, person))
    else:
        r = store.one("SELECT COALESCE(SUM(hours),0) h FROM time_entries WHERE project_id=?", (pid,))
    return round(r["h"], 2)


def claimed_hours(store: Store, pid: int) -> float:
    r = store.one("SELECT COALESCE(SUM(hours),0) h FROM claims WHERE project_id=? AND status='angenommen'", (pid,))
    return round(r["h"], 2)


def total_budget_hours(store: Store, p: dict) -> float:
    return round(p["budget_hours"] + claimed_hours(store, p["id"]), 2)


def pl_hours_of(p: dict, store: Store) -> float:
    """Geplante PL-Stunden: Stunden-Positionen mit Rolle 'Projektleitung' im aktuellen Angebot, sonst 15 %."""
    offer = store.latest_list(p["id"], "angebot")
    if offer:
        pl = sum(i["menge"] for i in offer["items"] if i["typ"] == "stunden" and "projektleit" in i["rolle"].lower())
        if pl:
            return pl
    return p["budget_hours"] * 0.15


# ============================================================== Projektleiter nach Auslastung
def pl_workload(store: Store) -> list[dict]:
    horizon = float(store.setting("pl_planning_horizon_weeks") or 12)
    out = []
    for u in store.q("SELECT * FROM users WHERE active=1"):
        if "projektleiter" not in u["roles"]:
            continue
        projects = store.q("SELECT * FROM projects WHERE pl_user_id=? AND status='aktiv'", (u["id"],))
        open_h = 0.0
        for p in projects:
            planned = pl_hours_of(p, store)
            done = booked_hours(store, p["id"], u["username"])
            open_h += max(planned - done, 0)
        cap = max(u["capacity_hours_week"], 0.1) * horizon
        out.append({"user_id": u["id"], "username": u["username"], "name": u["display_name"],
                    "aktive_projekte": len(projects), "offene_pl_stunden": round(open_h, 1),
                    "kapazitaet_stunden": round(cap, 1), "auslastung_pct": round(open_h / cap * 100, 1)})
    out.sort(key=lambda r: (r["auslastung_pct"], r["aktive_projekte"], r["name"]))
    return out


def suggest_pl(store: Store, extra_hours: float = 0.0) -> dict | None:
    """Vorschlag: geringste Auslastung (unter Berücksichtigung des neuen Projekts)."""
    loads = pl_workload(store)
    if not loads:
        return None
    for r in loads:
        r["auslastung_mit_projekt_pct"] = round((r["offene_pl_stunden"] + extra_hours) / r["kapazitaet_stunden"] * 100, 1)
    loads.sort(key=lambda r: (r["auslastung_mit_projekt_pct"], r["aktive_projekte"]))
    return {"vorschlag": loads[0], "alle": loads}


# ============================================================== Magisches Dreieck
def _date(s: str) -> dt.date | None:
    try:
        return dt.date.fromisoformat(s[:10]) if s else None
    except ValueError:
        return None


def _ampel(v: float | None) -> str:
    if v is None:
        return "grau"
    return "gruen" if v >= 0.95 else "gelb" if v >= 0.85 else "rot"


def controlling(store: Store, p: dict, today: dt.date | None = None) -> dict:
    """Kennzahlen nach dem magischen Dreieck (Leistung – Zeit – Kosten) mit Earned-Value-Logik."""
    today = today or dt.date.today()
    pid = p["id"]
    budget_h = total_budget_hours(store, p)
    actual_h = booked_hours(store, pid)
    progress = max(0.0, min(p["progress_pct"], 100.0)) / 100.0
    rate = p["hourly_rate"]

    # Zeit
    s, e = _date(p["planned_start"]), _date(p["planned_end"])
    pv_frac = None
    if s and e and e > s:
        pv_frac = min(max((today - s).days / (e - s).days, 0.0), 1.0)
    spi = (progress / pv_frac) if pv_frac else None
    # Kosten (Stunden-basiert + Fremdkosten)
    ev_h = progress * budget_h
    cpi = (ev_h / actual_h) if actual_h and progress > 0 else None  # erst ab gemeldetem Fortschritt aussagekräftig
    eac_h = (actual_h / progress) if progress > 0 else None
    ext_costs = store.one("SELECT COALESCE(SUM(total),0) t FROM lists WHERE project_id=? AND kind='lieferantenrechnung' "
                          "AND status='freigegeben'", (pid,))["t"]
    po_costs = store.one("SELECT COALESCE(SUM(total),0) t FROM lists WHERE project_id=? AND kind IN "
                         "('bestellung_intern','bestellung_extern') AND status!='storniert'", (pid,))["t"]
    actual_cost = round(actual_h * rate + max(ext_costs, 0), 2)
    revenue = p["order_amount"] or p["budget_amount"]
    # Leistung (Umfang/Qualität)
    open_claims = store.one("SELECT COUNT(*) n FROM claims WHERE project_id=? AND status IN ('entwurf','an_kunde')",
                            (pid,))["n"]
    open_info = store.one("SELECT COUNT(*) n FROM info_requests WHERE project_id=? AND status!='erhalten'", (pid,))["n"]
    steps = store.steps(pid)
    from .workflow import STEPS, applicable
    relevant = [st for st in STEPS if applicable(st, p)]
    done = sum(1 for st in relevant if steps.get(st["key"], {}).get("status") in ("erledigt", "entfaellt"))
    leistung_idx = 1.0 - min(open_claims * 0.05 + open_info * 0.02, 0.3)

    consumption = (actual_h / budget_h) if budget_h else 0.0
    threshold = p["claim_threshold"]
    warnings = []
    if budget_h and consumption >= threshold:
        warnings.append(f"Stundenverbrauch {consumption*100:.0f} % ≥ Claiming-Schwelle {threshold*100:.0f} %")
    if spi is not None and spi < 0.85:
        warnings.append(f"Terminverzug (SPI {spi:.2f})")
    if cpi is not None and cpi < 0.85:
        warnings.append(f"Kostenüberschreitung (CPI {cpi:.2f})")
    if eac_h and budget_h and eac_h > budget_h * 1.05:
        warnings.append(f"Hochrechnung {eac_h:.0f} h > Budget {budget_h:.0f} h")
    return {
        "budget_stunden": budget_h, "ist_stunden": actual_h, "verbrauch_pct": round(consumption * 100, 1),
        "claim_schwelle_pct": round(threshold * 100, 1), "fortschritt_pct": round(progress * 100, 1),
        "plan_fortschritt_pct": round(pv_frac * 100, 1) if pv_frac is not None else None,
        "ev_stunden": round(ev_h, 1), "eac_stunden": round(eac_h, 1) if eac_h else None,
        "spi": round(spi, 2) if spi is not None else None, "cpi": round(cpi, 2) if cpi is not None else None,
        "ist_kosten": actual_cost, "bestellwert_einkauf": round(po_costs, 2), "erloes_plan": round(revenue, 2),
        "deckungsbeitrag": round(revenue - actual_cost - max(po_costs - ext_costs, 0), 2),
        "offene_claims": open_claims, "offene_kundeninfos": open_info,
        "schritte_erledigt": done, "schritte_gesamt": len(relevant),
        "dreieck": {
            "leistung": {"wert": round(leistung_idx, 2), "ampel": _ampel(leistung_idx),
                         "text": f"{done}/{len(relevant)} Schritte, {open_claims} offene Claims, {open_info} offene Kundeninfos"},
            "zeit": {"wert": round(spi, 2) if spi is not None else None, "ampel": _ampel(spi),
                     "text": "SPI = Fortschritt ÷ Plan-Fortschritt"},
            "kosten": {"wert": round(cpi, 2) if cpi is not None else None, "ampel": _ampel(cpi),
                       "text": "CPI = Earned Value ÷ Ist-Stunden"},
        },
        "warnungen": warnings,
    }


# ============================================================== Claiming
def check_claiming(store: Store, p: dict, actor: str = "system") -> dict | None:
    """Erzeugt einen Claim-Entwurf, sobald die Stunden-Schwelle (Standard 80 %) erreicht ist (einmal je Schwelle)."""
    budget_h = total_budget_hours(store, p)
    if not budget_h or p["status"] != "aktiv":
        return None
    actual = booked_hours(store, p["id"])
    if actual < budget_h * p["claim_threshold"]:
        return None
    dedup = f"claim-threshold:{p['id']}:{p['claim_threshold']}:{budget_h}"
    if not store.notify(f"Projekt {p['number']}: {actual:.1f} von {budget_h:.1f} h verbraucht "
                        f"(≥ {p['claim_threshold']*100:.0f} %). Claim-Entwurf wurde angelegt.",
                        project_id=p["id"], user_id=p["pl_user_id"], level="warnung", dedup=dedup):
        return None
    remaining_need = max(actual / max(p["progress_pct"] / 100, 0.01) - budget_h, 0) if p["progress_pct"] else 0
    cid = store.insert("claims", {
        "project_id": p["id"], "trigger": "schwelle",
        "description": (f"Automatisch: Stundenverbrauch {actual:.1f} h von {budget_h:.1f} h "
                        f"({actual/budget_h*100:.0f} %) hat die Claiming-Schwelle von {p['claim_threshold']*100:.0f} % "
                        "erreicht. Bitte Mehraufwand prüfen und beim Kunden claimen."),
        "hours": round(remaining_need, 1), "amount": round(remaining_need * p["hourly_rate"], 2),
        "status": "entwurf", "created_by": actor, "created_at": time.time()})
    store.audit(actor, "claim.auto", p["id"], claim_id=cid, actual=actual, budget=budget_h)
    return store.one("SELECT * FROM claims WHERE id=?", (cid,))


# ============================================================== Soll-Ist
def soll_ist(store: Store, p: dict) -> dict:
    pid = p["id"]
    order = store.latest_list(pid, "bestellung_kunde") or store.latest_list(pid, "angebot")
    soll = [i for i in (order["items"] if order else []) if i["typ"] != "stunden"]
    ist = []
    for kind in ("bestellung_intern", "bestellung_extern"):
        for lst in store.lists(pid, kind):
            if lst["status"] != "storniert":
                ist.extend(lst["items"])
    material = compare_items(soll, ist, check_price=False, label_soll="Soll", label_ist="Ist")
    budget_h = total_budget_hours(store, p)
    actual_h = booked_hours(store, pid)
    by_source = store.q("SELECT source, ROUND(SUM(hours),2) h FROM time_entries WHERE project_id=? GROUP BY source", (pid,))
    accepted = store.q("SELECT * FROM claims WHERE project_id=? AND status='angenommen'", (pid,))
    return {
        "material": material,
        "stunden": {"soll": budget_h, "ist": actual_h, "differenz": round(actual_h - budget_h, 2),
                    "nach_quelle": by_source},
        "nachtraege": {"anzahl": len(accepted), "betrag": round(sum(c["amount"] for c in accepted), 2)},
        "auftragswert": p["order_amount"],
        "abrechenbar": round(p["order_amount"] + sum(c["amount"] for c in accepted), 2),
    }


# ============================================================== Statusbericht
def status_text(store: Store, p: dict, kpi: dict | None = None) -> str:
    from .workflow import STEPS, PHASES
    kpi = kpi or controlling(store, p)
    steps = store.steps(p["id"])
    done = [s for s in STEPS if steps.get(s["key"], {}).get("status") == "erledigt"]
    last = done[-3:]
    open_info = store.q("SELECT item, due FROM info_requests WHERE project_id=? AND status!='erhalten'", (p["id"],))
    phase = PHASES.get(p["phase"], p["phase"])
    lines = [
        f"Sehr geehrte Damen und Herren,",
        "",
        f"anbei der aktuelle Projektstatus zu {p['number']} – {p['title']}.",
        "",
        f"Aktuelle Phase: {phase}",
        f"Fortschritt: {kpi['fortschritt_pct']:.0f} %"
        + (f" (Plan: {kpi['plan_fortschritt_pct']:.0f} %)" if kpi["plan_fortschritt_pct"] is not None else ""),
        f"Terminplan: {p['planned_start'] or '–'} bis {p['planned_end'] or '–'}",
        "",
        "Zuletzt erledigt:",
        *([f"  • {s['key']} {s['title']}" for s in last] or ["  • –"]),
    ]
    if open_info:
        lines += ["", "Von Ihrer Seite benötigen wir noch:"]
        lines += [f"  • {i['item']}" + (f" (bis {i['due']})" if i["due"] else "") for i in open_info]
    lines += ["", "Bei Rückfragen stehen wir Ihnen gerne zur Verfügung.", "", "Mit freundlichen Grüßen"]
    pl = store.user(p["pl_user_id"]) if p["pl_user_id"] else None
    if pl:
        lines.append(pl["display_name"])
    return "\n".join(lines)


def status_recipients(store: Store, p: dict) -> list[str]:
    rec = [c["email"] for c in store.q("SELECT email FROM contacts WHERE project_id=? AND receives_status=1 "
                                       "AND email!=''", (p["id"],))]
    if not rec and p["customer_email"]:
        rec = [p["customer_email"]]
    return rec


def create_status_draft(store: Store, p: dict, actor: str, body: str | None = None, ai: bool = False) -> int:
    to = status_recipients(store, p)
    oid = store.insert("outbox", {
        "project_id": p["id"], "kind": "statusbericht", "to_addrs": to, "cc_addrs": [],
        "subject": f"Projektstatus {p['number']} – {p['title']} ({dt.date.today():%d.%m.%Y})",
        "body": body or status_text(store, p), "status": "entwurf", "ai_generated": int(ai),
        "created_by": actor, "created_at": time.time()})
    store.update("projects", {"id": p["id"]},
                 {"status_next_due": time.time() + p["status_interval_days"] * 86400, "updated_at": time.time()})
    store.audit(actor, "status.draft", p["id"], outbox_id=oid, recipients=len(to))
    return oid


# ============================================================== Wiederkehrende Aufgaben
def run_jobs(store: Store, now: float | None = None) -> dict:
    """Vom internen Scheduler bzw. per Cron aufgerufen: Claiming prüfen, fällige Statusberichte vorbereiten,
    überfällige Kundeninformationen anmahnen."""
    now = now or time.time()
    res = {"claims": 0, "statusberichte": 0, "erinnerungen": 0}
    for p in store.q("SELECT * FROM projects WHERE status='aktiv'"):
        if check_claiming(store, p):
            res["claims"] += 1
        if p["phase"] in ("auftragsabwicklung", "projektcontrolling") and p["status_interval_days"] > 0:
            due = p["status_next_due"]
            if due is not None and due <= now:
                create_status_draft(store, p, "system")
                store.notify(f"Projekt {p['number']}: Statusbericht ist fällig – Entwurf liegt im Postausgang zur Freigabe.",
                             project_id=p["id"], user_id=p["pl_user_id"], dedup=f"status:{p['id']}:{int(due)}")
                res["statusberichte"] += 1
        for i in store.q("SELECT * FROM info_requests WHERE project_id=? AND status='angefordert' AND due!=''", (p["id"],)):
            d = _date(i["due"])
            if d and d < dt.date.fromtimestamp(now):
                if store.notify(f"Projekt {p['number']}: Kundeninformation „{i['item']}“ überfällig (fällig {i['due']}).",
                                project_id=p["id"], user_id=p["pl_user_id"], level="warnung",
                                dedup=f"info-overdue:{i['id']}"):
                    res["erinnerungen"] += 1
    return res
