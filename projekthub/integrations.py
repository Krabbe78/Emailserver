"""Optionale Schnittstellen (alle standardmäßig AUS).

Modi je Schnittstelle:
  * aus          – Schritt wird manuell erledigt, ProjektHub dokumentiert nur
  * simulation   – deterministische Testdaten (Schulung, Demo, Abnahmetests)
  * live         – echter Aufruf; nur HTTPS und nur an Hosts aus PROJEKTHUB_OUTBOUND_ALLOWLIST
                   (Default: leere Liste ⇒ keinerlei ausgehende Verbindungen)

Die Live-Anbindungen an PSI Penta, PSI Stundenbogen, Evidanza, die Konfiguratoren und PxCC erfolgen
über eine konfigurierbare REST-Fassade (Pfade je Operation einstellbar, da diese Systeme kundenspezifisch
bereitgestellt werden). SAP S/4HANA nutzt die Standard-OData-API API_PURCHASEORDER_PROCESS_SRV,
MS Planner und Microsoft 365 die Microsoft Graph API (Client-Credentials-Flow).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
from urllib.parse import quote, urlparse

import httpx

from .config import Settings
from .db import Store

log = logging.getLogger("projekthub.integrations")

REGISTRY: dict[str, dict] = {
    "konfigurator_tab": {"label": "TAB-Konfigurator (Website)", "kategorie": "Angebot",
                         "ops": {"get_configuration": ("GET", "/configurations/{config_id}")}},
    "konfigurator_mod": {"label": "Konfigurator MOD", "kategorie": "Angebot",
                         "ops": {"get_bom": ("POST", "/bom")}},
    "konfigurator_tab_schrank": {"label": "Konfigurator TAB-Schrank (Arealnetz)", "kategorie": "Angebot",
                                 "ops": {"configure": ("POST", "/configure")}},
    "konfigurator_dl": {"label": "Dienstleistungskonfigurator", "kategorie": "Angebot",
                        "ops": {"get_services": ("POST", "/services")}},
    "pxcc": {"label": "PxCC Angebotsanfrage", "kategorie": "Angebot",
             "ops": {"request_quote": ("POST", "/quote-requests")}},
    "psi_penta": {"label": "PSI Penta (Auftragsabwicklung, Rechnung)", "kategorie": "ERP",
                  "ops": {"create_order": ("POST", "/orders"),
                          "create_work_positions": ("POST", "/orders/{order_no}/work-positions"),
                          "send_asb": ("POST", "/orders/{order_no}/completion-report"),
                          "create_invoice": ("POST", "/orders/{order_no}/invoices")}},
    "sap_s4hana": {"label": "SAP S/4HANA (interne Bestellungen)", "kategorie": "ERP",
                   "ops": {"create_purchase_order": ("POST",
                           "/sap/opu/odata/sap/API_PURCHASEORDER_PROCESS_SRV/A_PurchaseOrder")}},
    "ms_planner": {"label": "Microsoft Planner (Projektabwicklung)", "kategorie": "Microsoft 365",
                   "ops": {"create_plan": None, "list_tasks": None, "complete_tasks": None}},
    "evidanza": {"label": "Evidanza (Projektcontrolling)", "kategorie": "Controlling",
                 "ops": {"push_kpis": ("POST", "/projects/{project_no}/kpis")}},
    "psi_stundenbogen": {"label": "PSI Stundenbogen (Stundenbuchung)", "kategorie": "Controlling",
                         "ops": {"fetch_hours": ("GET", "/timesheets?project={project_no}&since={since}")}},
    "m365": {"label": "Microsoft 365 (Ablage, E-Mail, Berichte)", "kategorie": "Microsoft 365",
             "ops": {"upload_document": None, "send_mail": None, "file_emails": None}},
    "mailhub": {"label": "MailHub (E-Mail-Versand & Ablage)", "kategorie": "E-Mail",
                "ops": {"send_mail": None, "file_emails": None}},
    "ki": {"label": "KI-Assistent (Claude, Anthropic API)", "kategorie": "KI",
           "ops": {"complete": None}},
}

CONFIG_HELP = {
    "_rest": ["base_url", "auth (bearer|basic|header:<Name>)", "paths (JSON: Operation → Pfad, optional)"],
    "sap_s4hana": ["base_url", "company_code", "purchasing_org", "purchasing_group", "supplier", "plant",
                   "material_group", "auth = basic (Secret „user:passwort“)"],
    "ms_planner": ["tenant_id", "client_id", "group_id (Besitzergruppe der Pläne)", "Secret = Client-Secret"],
    "m365": ["tenant_id", "client_id", "drive_id (SharePoint-Dokumentbibliothek)", "mailbox (Postfach)",
             "folder (Ablageordner, z. B. Projekte)", "Secret = Client-Secret"],
    "mailhub": ["base_url", "account_id (Absenderkonto)", "folder_prefix (z. B. Projekte)", "Secret = Bot-Schlüssel"],
    "ki": ["model (Standard claude-opus-5-5)", "max_tokens", "Secret = API-Schlüssel",
           "Host api.anthropic.com muss in der Allowlist stehen"],
}


class IntegrationError(Exception):
    pass


class Hub:
    def __init__(self, store: Store, settings: Settings, transport: httpx.BaseTransport | None = None):
        self.store, self.settings, self.transport = store, settings, transport

    # ---------------------------------------------------------------- Status
    def describe(self) -> list[dict]:
        out = []
        for name, meta in REGISTRY.items():
            cfg = self.store.integration(name)
            out.append({"name": name, "label": meta["label"], "kategorie": meta["kategorie"],
                        "enabled": bool(cfg["enabled"]), "mode": cfg["mode"], "config": cfg["config"],
                        "secret_gesetzt": bool(cfg["secret"]), "operationen": list(meta["ops"]),
                        "konfiguration": CONFIG_HELP.get(name, CONFIG_HELP["_rest"])})
        return out

    def active(self, name: str) -> bool:
        return bool(self.store.integration(name)["enabled"])

    def mode(self, name: str) -> str:
        cfg = self.store.integration(name)
        return "aus" if not cfg["enabled"] else cfg["mode"]

    # ---------------------------------------------------------------- Aufruf
    def call(self, name: str, op: str, actor: str = "system", project_id: int | None = None, **kw) -> dict:
        cfg = self.store.integration(name)
        if not cfg["enabled"]:
            raise IntegrationError(f"Schnittstelle „{REGISTRY[name]['label']}“ ist nicht aktiviert")
        try:
            if cfg["mode"] == "simulation":
                res = SIM.get((name, op), lambda h, c, **k: {"ok": True})(self, cfg, **kw)
            else:
                res = self._live(name, op, cfg, **kw)
        except IntegrationError as e:
            self.store.audit(actor, "integration.fehler", project_id, integration=name, op=op, fehler=str(e)[:300])
            raise
        except httpx.HTTPError as e:
            self.store.audit(actor, "integration.fehler", project_id, integration=name, op=op, fehler=type(e).__name__)
            raise IntegrationError(f"{REGISTRY[name]['label']}: Verbindungsfehler ({type(e).__name__})") from e
        self.store.audit(actor, "integration.aufruf", project_id, integration=name, op=op, modus=cfg["mode"])
        return res

    def try_call(self, name: str, op: str, **kw) -> tuple[dict | None, str]:
        """Für optionale Anbindungen: (Ergebnis, Hinweis). Bei deaktivierter Schnittstelle → manuell."""
        if not self.active(name):
            return None, f"{REGISTRY[name]['label']} nicht angebunden – bitte manuell erledigen."
        try:
            return self.call(name, op, **kw), f"{REGISTRY[name]['label']} ({self.mode(name)}) erfolgreich."
        except IntegrationError as e:
            return None, str(e)

    # ---------------------------------------------------------------- HTTP (abgesichert)
    def check_url(self, url: str) -> None:
        u = urlparse(url)
        if u.scheme != "https" and not (self.settings.allow_insecure_http and u.scheme == "http"):
            raise IntegrationError("Nur HTTPS-Verbindungen sind erlaubt")
        host = (u.hostname or "").lower()
        if not host or host not in self.settings.outbound_allowlist:
            raise IntegrationError(f"Ziel-Host „{host}“ ist nicht in PROJEKTHUB_OUTBOUND_ALLOWLIST freigegeben")
        if u.username or u.password:
            raise IntegrationError("Zugangsdaten in URLs sind nicht erlaubt")

    def http(self, method: str, url: str, **kw) -> httpx.Response:
        self.check_url(url)
        with httpx.Client(timeout=20, follow_redirects=False, transport=self.transport,
                          headers={"User-Agent": "ProjektHub/1.0"}) as c:
            r = c.request(method, url, **kw)
        if r.status_code >= 400:
            raise IntegrationError(f"Gegenstelle antwortet mit HTTP {r.status_code}")
        return r

    def _auth_headers(self, cfg: dict) -> tuple[dict, tuple | None]:
        auth = (cfg["config"].get("auth") or "bearer").lower()
        secret = cfg["secret"]
        if not secret:
            return {}, None
        if auth == "basic":
            user, _, pw = secret.partition(":")
            return {}, (user, pw)
        if auth.startswith("header:"):
            return {cfg["config"]["auth"].split(":", 1)[1]: secret}, None
        return {"Authorization": f"Bearer {secret}"}, None

    def _live(self, name: str, op: str, cfg: dict, **kw) -> dict:
        if name in ("ms_planner", "m365"):
            return GraphClient(self, cfg).run(name, op, **kw)
        if name == "mailhub":
            return self._mailhub(op, cfg, **kw)
        if name == "sap_s4hana":
            return self._sap_po(cfg, **kw)
        if name == "ki":
            raise IntegrationError("KI-Aufrufe laufen über projekthub.ai")
        method, path = REGISTRY[name]["ops"][op]
        path = (cfg["config"].get("paths") or {}).get(op, path)
        base = (cfg["config"].get("base_url") or "").rstrip("/")
        if not base:
            raise IntegrationError("base_url fehlt")
        url = base + path.format(**{k: quote(str(v), safe="") for k, v in kw.items() if isinstance(v, (str, int, float))})
        headers, auth = self._auth_headers(cfg)
        body = {k: v for k, v in kw.items()}
        r = self.http(method, url, headers=headers, auth=auth, json=body if method != "GET" else None)
        try:
            return r.json() if r.content else {"ok": True}
        except ValueError:
            raise IntegrationError("Antwort ist kein gültiges JSON")

    # ---------------------------------------------------------------- SAP S/4HANA OData
    def _sap_po(self, cfg: dict, items: list[dict], reference: str = "", **_) -> dict:
        c = cfg["config"]
        base = (c.get("base_url") or "").rstrip("/")
        url = base + REGISTRY["sap_s4hana"]["ops"]["create_purchase_order"][1]
        headers, auth = self._auth_headers(dict(cfg, config=dict(c, auth=c.get("auth", "basic"))))
        self.check_url(url)
        with httpx.Client(timeout=30, follow_redirects=False, transport=self.transport) as cl:
            t = cl.get(url, params={"$top": "0"}, headers=dict(headers, **{"x-csrf-token": "fetch"}), auth=auth)
            if t.status_code >= 400:
                raise IntegrationError(f"SAP CSRF-Abruf fehlgeschlagen (HTTP {t.status_code})")
            payload = {
                "CompanyCode": c.get("company_code", ""), "PurchaseOrderType": c.get("po_type", "NB"),
                "Supplier": c.get("supplier", ""), "PurchasingOrganization": c.get("purchasing_org", ""),
                "PurchasingGroup": c.get("purchasing_group", ""),
                "to_PurchaseOrderItem": {"results": [{
                    "PurchaseOrderItem": str((i + 1) * 10), "Material": it["artikel"], "Plant": c.get("plant", ""),
                    "OrderQuantity": f"{it['menge']:g}", "PurchaseOrderItemText": it["text"][:40],
                    "NetPriceAmount": f"{it['preis']:.2f}", "MaterialGroup": c.get("material_group", ""),
                    "RequirementTracking": reference[:10]} for i, it in enumerate(items)]},
            }
            r = cl.post(url, json=payload, auth=auth,  # Sitzungs-Cookies hält der Client selbst
                        headers=dict(headers, **{"x-csrf-token": t.headers.get("x-csrf-token", ""),
                                                 "Accept": "application/json"}))
        if r.status_code >= 400:
            raise IntegrationError(f"SAP lehnt Bestellung ab (HTTP {r.status_code})")
        d = r.json().get("d", {})
        return {"bestell_nr": d.get("PurchaseOrder", "")}

    # ---------------------------------------------------------------- MailHub
    def _mailhub(self, op: str, cfg: dict, **kw) -> dict:
        c = cfg["config"]
        base = (c.get("base_url") or "").rstrip("/")
        h = {"Authorization": f"Bearer {cfg['secret']}"}
        if op == "send_mail":
            r = self.http("POST", f"{base}/api/outbox", headers=h, json={
                "account_id": c.get("account_id", ""), "to": kw["to"], "cc": kw.get("cc", []),
                "subject": kw["subject"], "body": kw["body"],
                "note": f"Aus ProjektHub freigegeben ({kw.get('kind', '')})"})
            return {"mailhub_id": r.json().get("id"), "hinweis": "Liegt im MailHub-Postausgang zur Versandfreigabe."}
        if op == "file_emails":
            folder = f"{c.get('folder_prefix', 'Projekte')}/{kw['project_no']}"
            moved = 0
            r = self.http("GET", f"{base}/api/messages", headers=h, params={"q": kw["project_no"], "limit": 200})
            by_acc: dict[str, list[int]] = {}
            for m in r.json().get("messages", []):
                if m.get("folder", "INBOX") == "INBOX":
                    by_acc.setdefault(m["account_id"], []).append(m["uid"])
            for acc, uids in by_acc.items():
                try:
                    self.http("POST", f"{base}/api/accounts/{quote(acc)}/folders", headers=h, json={"name": folder})
                except IntegrationError:
                    pass  # Ordner existiert bereits
                self.http("POST", f"{base}/api/accounts/{quote(acc)}/move", headers=h,
                          json={"uids": uids, "target": folder, "folder": "INBOX"})
                moved += len(uids)
            return {"verschoben": moved, "ordner": folder}
        raise IntegrationError(f"Unbekannte Operation {op}")


# =================================================================== Microsoft Graph
class GraphClient:
    GRAPH = "https://graph.microsoft.com/v1.0"

    def __init__(self, hub: Hub, cfg: dict):
        self.hub, self.cfg, self.c = hub, cfg, cfg["config"]
        self._token = None

    def token(self) -> str:
        if self._token:
            return self._token
        url = f"https://login.microsoftonline.com/{quote(self.c.get('tenant_id', ''), safe='')}/oauth2/v2.0/token"
        r = self.hub.http("POST", url, data={"client_id": self.c.get("client_id", ""),
                                             "client_secret": self.cfg["secret"],
                                             "scope": "https://graph.microsoft.com/.default",
                                             "grant_type": "client_credentials"})
        self._token = r.json()["access_token"]
        return self._token

    def req(self, method: str, path: str, **kw) -> httpx.Response:
        headers = dict(kw.pop("headers", {}), Authorization=f"Bearer {self.token()}")
        return self.hub.http(method, self.GRAPH + path, headers=headers, **kw)

    def run(self, name: str, op: str, **kw) -> dict:
        return getattr(self, f"{name}_{op}")(**kw)

    # Planner
    def ms_planner_create_plan(self, title: str, tasks: list[dict], **_) -> dict:
        plan = self.req("POST", "/planner/plans", json={"owner": self.c.get("group_id", ""), "title": title}).json()
        buckets: dict[str, str] = {}
        ids = []
        for t in tasks:
            b = t.get("bucket") or "Allgemein"
            if b not in buckets:
                buckets[b] = self.req("POST", "/planner/buckets",
                                      json={"name": b, "planId": plan["id"], "orderHint": " !"}).json()["id"]
            body = {"planId": plan["id"], "bucketId": buckets[b], "title": t["title"][:255]}
            if t.get("due"):
                body["dueDateTime"] = f"{t['due']}T16:00:00Z"
            ids.append(self.req("POST", "/planner/tasks", json=body).json()["id"])
        return {"plan_id": plan["id"], "task_ids": ids}

    def ms_planner_list_tasks(self, plan_id: str, **_) -> dict:
        tasks = self.req("GET", f"/planner/plans/{quote(plan_id)}/tasks").json().get("value", [])
        return {"tasks": [{"id": t["id"], "title": t["title"], "percent": t.get("percentComplete", 0),
                           "etag": t.get("@odata.etag", "")} for t in tasks]}

    def ms_planner_complete_tasks(self, plan_id: str, **_) -> dict:
        n = 0
        for t in self.ms_planner_list_tasks(plan_id)["tasks"]:
            if t["percent"] < 100:
                self.req("PATCH", f"/planner/tasks/{quote(t['id'])}", headers={"If-Match": t["etag"]},
                         json={"percentComplete": 100})
                n += 1
        return {"abgeschlossen": n}

    # Microsoft 365
    def m365_upload_document(self, path: str, content: str, **_) -> dict:
        folder = self.c.get("folder", "Projekte").strip("/")
        p = quote(f"{folder}/{path}")
        r = self.req("PUT", f"/drives/{quote(self.c.get('drive_id', ''))}/root:/{p}:/content",
                     content=content.encode(), headers={"Content-Type": "text/html"})
        return {"url": r.json().get("webUrl", "")}

    def m365_send_mail(self, to: list[str], subject: str, body: str, cc: list[str] | None = None, **_) -> dict:
        mb = quote(self.c.get("mailbox", ""))
        self.req("POST", f"/users/{mb}/sendMail", json={"message": {
            "subject": subject, "body": {"contentType": "Text", "content": body},
            "toRecipients": [{"emailAddress": {"address": a}} for a in to],
            "ccRecipients": [{"emailAddress": {"address": a}} for a in (cc or [])]}, "saveToSentItems": True})
        return {"ok": True}

    def m365_file_emails(self, project_no: str, **_) -> dict:
        mb = quote(self.c.get("mailbox", ""))
        root_name = self.c.get("folder", "Projekte")
        folders = self.req("GET", f"/users/{mb}/mailFolders", params={"$filter": f"displayName eq '{root_name}'"}
                           ).json().get("value", [])
        root = folders[0]["id"] if folders else self.req("POST", f"/users/{mb}/mailFolders",
                                                         json={"displayName": root_name}).json()["id"]
        subs = self.req("GET", f"/users/{mb}/mailFolders/{root}/childFolders",
                        params={"$filter": f"displayName eq '{project_no}'"}).json().get("value", [])
        target = subs[0]["id"] if subs else self.req("POST", f"/users/{mb}/mailFolders/{root}/childFolders",
                                                     json={"displayName": project_no}).json()["id"]
        msgs = self.req("GET", f"/users/{mb}/mailFolders/inbox/messages",
                        params={"$search": f'"{project_no}"', "$top": "200"}).json().get("value", [])
        for m in msgs:
            self.req("POST", f"/users/{mb}/messages/{m['id']}/move", json={"destinationId": target})
        return {"verschoben": len(msgs), "ordner": f"{root_name}/{project_no}"}


# =================================================================== Simulation
def _h(*parts) -> int:
    return int(hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:8], 16)


def _sim_tab(hub, cfg, config_id: str = "", **_):
    base = [
        {"artikel": "TAB-100", "text": "TAB-Grundgerät", "menge": 1, "preis": 1850.0, "typ": "material"},
        {"artikel": "TAB-210", "text": "Zählerfeld", "menge": 2, "preis": 420.0, "typ": "material"},
        {"artikel": "TAB-330", "text": "Überspannungsschutz", "menge": 1, "preis": 260.0, "typ": "material"},
        {"artikel": "DL-MONT", "text": "Montage TAB", "menge": 1, "preis": 680.0, "typ": "dienstleistung"},
        {"artikel": "DL-IBN", "text": "Inbetriebnahme", "menge": 1, "preis": 450.0, "typ": "dienstleistung"},
    ]
    if _h(config_id) % 2:
        base.append({"artikel": "TAB-415", "text": "Kommunikationsmodul", "menge": 1, "preis": 310.0, "typ": "material"})
    return {"config_id": config_id, "items": base}


def _sim_planner_create(hub, cfg, title: str, tasks: list[dict], project_id: int = 0, **_):
    plan_id = f"sim-plan-{project_id}-{_h(title) % 10000}"
    state = [{"id": f"{plan_id}-t{i+1}", "title": t["title"], "percent": 0, "due": t.get("due", "")}
             for i, t in enumerate(tasks)]
    hub.store.set_setting(f"sim_planner:{plan_id}", state)
    return {"plan_id": plan_id, "task_ids": [t["id"] for t in state]}


def _sim_planner_list(hub, cfg, plan_id: str, **_):
    return {"tasks": hub.store.setting(f"sim_planner:{plan_id}") or []}


def _sim_planner_complete(hub, cfg, plan_id: str, **_):
    tasks = hub.store.setting(f"sim_planner:{plan_id}") or []
    n = sum(1 for t in tasks if t["percent"] < 100)
    for t in tasks:
        t["percent"] = 100
    hub.store.set_setting(f"sim_planner:{plan_id}", tasks)
    return {"abgeschlossen": n}


SIM = {
    ("konfigurator_tab", "get_configuration"): _sim_tab,
    ("konfigurator_mod", "get_bom"): lambda h, c, items=(), **_: {
        "items": [i for i in items if i.get("typ") == "material"]},
    ("konfigurator_dl", "get_services"): lambda h, c, items=(), **_: {
        "items": [i for i in items if i.get("typ") == "dienstleistung"]},
    ("konfigurator_tab_schrank", "configure"): lambda h, c, **_: {"items": [
        {"artikel": "TS-AN-01", "text": "TAB-Schrank Arealnetz (Freiluft)", "menge": 1, "preis": 3200.0, "typ": "material"},
        {"artikel": "TS-AN-SOCK", "text": "Betonsockel", "menge": 1, "preis": 540.0, "typ": "material"}]},
    ("pxcc", "request_quote"): lambda h, c, project_no="", **_: {"anfrage_id": f"PXCC-SIM-{_h(project_no) % 100000}"},
    ("psi_penta", "create_order"): lambda h, c, project_no="", **_: {"auftrag_nr": f"PA-{project_no}"},
    ("psi_penta", "create_work_positions"): lambda h, c, positions=(), order_no="", **_: {
        "positionen": [f"{order_no}-AP{i+1:02d}" for i in range(len(positions))]},
    ("psi_penta", "send_asb"): lambda h, c, **_: {"ok": True},
    ("psi_penta", "create_invoice"): lambda h, c, order_no="", **_: {"rechnung_nr": f"RE-{order_no}-{dt.date.today():%y%m}"},
    ("sap_s4hana", "create_purchase_order"): lambda h, c, reference="", items=(), **_: {
        "bestell_nr": f"45{_h(reference, len(items)) % 100000000:08d}"},
    ("ms_planner", "create_plan"): _sim_planner_create,
    ("ms_planner", "list_tasks"): _sim_planner_list,
    ("ms_planner", "complete_tasks"): _sim_planner_complete,
    ("evidanza", "push_kpis"): lambda h, c, **_: {"ok": True},
    ("psi_stundenbogen", "fetch_hours"): lambda h, c, project_no="", **_: {"entries": [
        {"id": f"SB-{project_no}-1", "person": "Monteur A", "day": str(dt.date.today()), "hours": 6.5,
         "activity": "Montage"}]},
    ("m365", "upload_document"): lambda h, c, path="", **_: {"url": f"sim://sharepoint/{path}"},
    ("m365", "send_mail"): lambda h, c, **_: {"ok": True},
    ("m365", "file_emails"): lambda h, c, project_no="", **_: {"verschoben": 0, "ordner": f"Projekte/{project_no}"},
    ("mailhub", "send_mail"): lambda h, c, **_: {"mailhub_id": 0, "hinweis": "Simulation"},
    ("mailhub", "file_emails"): lambda h, c, project_no="", **_: {"verschoben": 0, "ordner": f"Projekte/{project_no}"},
}


def jdump(x) -> str:
    return json.dumps(x, ensure_ascii=False)
