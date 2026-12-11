"""Tests für den ProjektHub: kompletter Prozess, Sicherheit, Fachlogik."""
import time

import pytest
from fastapi.testclient import TestClient

from projekthub import logic as L
from projekthub.ai import Redactor, sanitize_output
from projekthub.api import create_app
from projekthub.config import Settings
from projekthub.db import Store
from projekthub.security import totp
from projekthub.workflow import STEPS

PW = "Sicheres-Passwort-2026!"


def make(tmp_path, **kw):
    s = Settings(db_path=str(tmp_path / "ph.sqlite3"), secret_key="k" * 40, bootstrap_admin_password="Admin-Start-2026!",
                 secure_cookies=False, scheduler_interval_seconds=0, require_2fa_roles=[], **kw)
    store = Store(s.db_path, s.secret_key)
    return create_app(s, store), store


class Session:
    def __init__(self, app, user, pw):
        self.c = TestClient(app)
        r = self.c.post("/api/auth/login", json={"username": user, "password": pw})
        assert r.status_code == 200, r.text
        self.csrf = r.json()["csrf"]

    def __getattr__(self, m):
        def call(url, **kw):
            h = kw.pop("headers", {})
            h["X-CSRF-Token"] = self.csrf
            return getattr(self.c, m)(url, headers=h, **kw)
        return call


@pytest.fixture
def env(tmp_path):
    app, store = make(tmp_path)
    adm = Session(app, "admin", "Admin-Start-2026!")
    assert adm.get("/api/users").status_code == 403  # Passwortwechsel erzwungen
    assert adm.post("/api/auth/password", json={"old": "Admin-Start-2026!", "new": PW}).status_code == 200
    users = {"vertrieb": ["vertrieb"], "pl1": ["projektleiter"], "pl2": ["projektleiter"],
             "einkauf": ["einkauf"], "einkauf2": ["einkauf"], "oh": ["orderhandling"], "ctrl": ["controlling"]}
    for name, roles in users.items():
        r = adm.post("/api/users", json={"username": name, "display_name": name.upper(), "roles": roles,
                                         "password": PW, "email": f"{name}@firma.example"})
        assert r.status_code == 201, r.text
        store.update("users", {"username": name}, {"must_change_pw": 0})
    for name in ("konfigurator_tab", "konfigurator_mod", "konfigurator_tab_schrank", "konfigurator_dl", "pxcc",
                 "psi_penta", "sap_s4hana", "ms_planner", "evidanza", "psi_stundenbogen", "m365", "mailhub", "ki"):
        assert adm.put(f"/api/admin/integrations/{name}",
                       json={"enabled": True, "mode": "simulation", "config": {}}).status_code == 200
    adm.put("/api/admin/settings", json={"mail_kanal": "mailhub", "orderhandling_email": "oh@firma.example"})
    S = {n: Session(app, n, PW) for n in users}
    S["admin"] = adm
    return app, store, S


def act(s, pid, key, action_name, **inputs):
    r = s.post(f"/api/projects/{pid}/steps/{key}/actions/{action_name}", json={"inputs": inputs})
    assert r.status_code == 200, (key, action_name, r.text)
    return r.json()


def done(s, pid, key, **kw):
    r = s.post(f"/api/projects/{pid}/steps/{key}/complete", json=kw)
    assert r.status_code == 200, (key, r.text)
    return r.json()


def test_full_process(env):
    app, store, S = env
    v, pl, ek, ek2, oh = S["vertrieb"], S["pl1"], S["einkauf"], S["einkauf2"], S["oh"]
    r = v.post("/api/projects", json={"number": "P-2026-001", "title": "Arealnetz Musterpark", "customer": "Stadtwerke X",
                                      "customer_email": "kunde@sw-x.example",
                                      "flags": {"arealnetz": True, "externe_dienstleister": True}})
    assert r.status_code == 201, r.text
    pid = r.json()["project"]["id"]
    assert r.json()["project"]["phase"] == "angebot"

    # Reihenfolge wird erzwungen
    r = v.post(f"/api/projects/{pid}/steps/1.2/complete", json={})
    assert r.status_code == 409

    # ---- 1 Angebot
    act(v, pid, "1.1", "tab_import", config_id="CFG-4711"); done(v, pid, "1.1")
    res = act(v, pid, "1.1.1", "mod_abgleich"); assert res["abgleich"]["ok"]; done(v, pid, "1.1.1")
    act(v, pid, "1.1.2", "tab_schrank", standort="Parkplatz Nord"); done(v, pid, "1.1.2")
    act(v, pid, "1.1.2.1", "pxcc_anfrage")
    r = v.post(f"/api/projects/{pid}/steps/1.1.2.1/complete", json={})
    assert r.status_code == 409 and r.json()["detail"]["uebersteuerbar"]  # Angebot noch nicht erhalten
    act(v, pid, "1.1.2.1", "pxcc_erhalten", angebot_nr="PX-1",
        items=[{"artikel": "TS-AN-01", "text": "TAB-Schrank", "menge": 1, "preis": 3000},
               {"artikel": "TS-AN-SOCK", "text": "Sockel", "menge": 1, "preis": 500}])
    done(v, pid, "1.1.2.1")
    act(v, pid, "1.1.3", "dl_abgleich"); done(v, pid, "1.1.3")
    act(v, pid, "1.1.4", "extern_angebot", partner="Tiefbau GmbH", email="tb@tiefbau.example",
        items=[{"artikel": "TB-1", "text": "Kabelgraben", "menge": 20, "preis": 50}])
    done(v, pid, "1.1.4")
    act(v, pid, "1.2", "angebot_erstellen", aufschlag_pct=10, items=[
        {"text": "Projektleitung", "rolle": "Projektleitung", "menge": 10, "preis": 110, "typ": "stunden"},
        {"text": "Technik", "rolle": "Technik", "menge": 30, "preis": 95, "typ": "stunden"}])
    d = done(v, pid, "1.2")
    assert d["project"]["phase"] == "auftragseingang"
    assert d["project"]["budget_hours"] == 40

    # ---- 2 Auftragseingang
    offer = store.latest_list(pid, "angebot")
    res = act(v, pid, "2.1", "bestellung_erfassen", bestell_nr="B-99")  # wie Angebot
    assert res["abgleich"]["ok"]
    done(v, pid, "2.1")
    assert "2.2" not in [s["key"] for s in d["steps"] if s["status"] == "offen"] or True
    # Verhandlungsprotokoll nicht vorhanden → 2.2 entfällt
    det = v.get(f"/api/projects/{pid}").json()
    assert {s["key"]: s["status"] for s in det["steps"]}["2.2"] == "entfaellt"
    act(v, pid, "2.4", "auftragsbestaetigung", planned_start="2026-12-01", planned_end="2027-03-31")
    d = done(v, pid, "2.4")
    assert d["project"]["phase"] == "auftragsabwicklung"
    assert store.step_data(pid, "2.4")["auftrag_nr"] == "PA-P-2026-001"

    # ---- 3 Auftragsabwicklung: PL nach Auslastung (pl2 hat schon ein Projekt)
    other = v.post("/api/projects", json={"number": "P-2026-000", "title": "Anderes", "customer": "Kunde Y"}).json()
    store.update("projects", {"id": other["project"]["id"]}, {"pl_user_id": store.user_by_name("pl2")["id"],
                                                             "budget_hours": 400})
    sug = L.suggest_pl(store)
    assert sug["vorschlag"]["username"] == "pl1"
    act(v, pid, "3.1", "pl_zuweisen")  # leer = Vorschlag
    assert store.project(pid)["pl_user_id"] == store.user_by_name("pl1")["id"]
    done(v, pid, "3.1")
    act(pl, pid, "3.2", "kickoff_termin", datum="2026-12-10T10:00", ort="Teams"); done(pl, pid, "3.2")
    order_items = store.latest_list(pid, "bestellung_kunde")["items"]
    bedarf = [dict(i) for i in order_items] + [{"artikel": "TAB-999", "text": "Zusätzlicher Zähler", "menge": 2,
                                                "preis": 400, "typ": "material"}]
    act(pl, pid, "3.2.1", "kickoff_protokoll", anforderungen="Zusätzliche Zähler", items=bedarf)
    done(pl, pid, "3.2.1")
    act(pl, pid, "3.2.2", "kontakt_hinzufuegen", name="Frau Kunde", email="kunde@sw-x.example", receives_status=True)
    act(pl, pid, "3.2.2", "kommunikation"); done(pl, pid, "3.2.2")
    res = act(pl, pid, "3.3", "bedarf_abgleich")
    assert "Mehrbedarf" in res["message"]
    done(pl, pid, "3.3", override_reason="Mehrbedarf wird über Nachtrag 3.4 abgedeckt")
    act(pl, pid, "3.4", "nachtrag", text="Zwei zusätzliche Zähler"); done(pl, pid, "3.4")
    act(ek, pid, "3.5.1", "bestellung_intern", wunschtermin="2027-01-15"); done(ek, pid, "3.5.1")
    assert store.latest_list(pid, "bestellung_intern")["meta"]["bestell_nr"].startswith("45")
    act(ek, pid, "3.5.2", "bestellung_extern"); done(ek, pid, "3.5.2")
    # Lieferantenrechnung mit Preisabweichung
    ext = store.latest_list(pid, "bestellung_extern")
    res = act(ek, pid, "3.5.3.1", "lieferantenrechnung", lieferant="Tiefbau GmbH", rechnungs_nr="TB-2026-1",
              bezug=str(ext["id"]), items=[{"artikel": "TB-1", "text": "Kabelgraben", "menge": 20, "preis": 60}])
    assert not res["abgleich"]["ok"]
    done(ek, pid, "3.5.3.1", override_reason="Preiserhöhung telefonisch vereinbart (Herr Bau)")
    inv_id = res["list_id"]
    # Vier-Augen-Prinzip: Erfasser darf nicht freigeben
    r = ek.post(f"/api/projects/{pid}/steps/3.5.3.2/actions/rechnung_freigeben",
                json={"inputs": {"list_id": inv_id, "entscheidung": "freigeben", "begruendung": "passt so weit"}})
    assert r.status_code == 422 and "Vier-Augen" in r.text
    act(ek2, pid, "3.5.3.2", "rechnung_freigeben", list_id=inv_id, entscheidung="freigeben",
        begruendung="Mehrpreis vereinbart, geprüft")
    done(ek2, pid, "3.5.3.2")
    act(pl, pid, "3.6", "erp_positionen"); done(pl, pid, "3.6")
    act(pl, pid, "3.7", "terminplan", liefertermin="2027-01-20", start="2026-12-01"); done(pl, pid, "3.7")
    plan_id = store.project(pid)["data"]["planner_plan_id"]
    assert plan_id.startswith("sim-plan")
    act(pl, pid, "3.8", "info_anfordern", punkte="Lageplan\nAnsprechpartner Netzbetreiber", frist="2026-12-20")
    for i in store.q("SELECT id FROM info_requests WHERE project_id=?", (pid,)):
        act(pl, pid, "3.8", "info_erhalten", id=i["id"])
    done(pl, pid, "3.8")
    act(pl, pid, "3.9", "inbetriebnahme", datum="2027-02-01", ergebnis="ok"); done(pl, pid, "3.9")
    act(pl, pid, "3.9.1", "service_anfrage", an="service@firma.example")
    act(pl, pid, "3.9.1", "service_rueckmeldung", stunden=8, person="Techniker T")
    done(pl, pid, "3.9.1")

    # ---- 4 Controlling: Claiming bei 80 %
    act(pl, pid, "4.1", "stunden_buchen", stunden=20)
    act(pl, pid, "4.1", "stunden_import")
    claims = store.q("SELECT * FROM claims WHERE project_id=? AND trigger='schwelle'", (pid,))
    assert len(claims) == 1  # 8 + 20 + 6.5 = 34.5 h ≥ 80 % von 40 h
    act(pl, pid, "4.1", "fortschritt", progress_pct=90)
    k = pl.get(f"/api/projects/{pid}").json()["controlling"]
    assert k["dreieck"]["kosten"]["wert"] is not None
    act(pl, pid, "4.1", "dreieck_snapshot")
    act(pl, pid, "4.2", "claim_status", claim_id=claims[0]["id"], status="an_kunde")
    act(pl, pid, "4.2", "claim_status", claim_id=claims[0]["id"], status="angenommen")
    nt = store.one("SELECT * FROM claims WHERE trigger='bedarf' AND project_id=?", (pid,))
    act(pl, pid, "4.2", "claim_status", claim_id=nt["id"], status="angenommen")
    act(pl, pid, "4.3", "status_einstellungen", intervall_tage=7)
    act(pl, pid, "4.3", "status_ki", hinweise="kurz")
    ki = store.one("SELECT * FROM outbox WHERE project_id=? AND ai_generated=1", (pid,))
    assert ki and "kunde@sw-x.example" in ki["to_addrs"]
    assert pl.post(f"/api/outbox/{ki['id']}/send", json={}).status_code == 422  # KI-Prüfung bestätigen
    assert pl.post(f"/api/outbox/{ki['id']}/send", json={"ki_geprueft": True}).status_code == 200
    act(pl, pid, "4.4", "abnahme", datum="2027-02-05", ergebnis="abgenommen", kunde="Frau Kunde")
    done(pl, pid, "4.4")

    # ---- 5 Rechnungsstellung
    act(pl, pid, "5.1", "soll_ist"); done(pl, pid, "5.1")
    act(pl, pid, "5.2", "asb", zusammenfassung="Projekt planmäßig abgeschlossen."); done(pl, pid, "5.2")
    act(oh, pid, "5.3", "rechnung_entwurf")
    r = oh.post(f"/api/projects/{pid}/steps/5.3/actions/rechnung_pruefen", json={"inputs": {"ok": True}})
    assert r.status_code == 422  # nur der Projektleiter
    act(pl, pid, "5.3", "rechnung_pruefen", ok=True)
    done(pl, pid, "5.3")
    act(oh, pid, "5.4", "rechnung_versenden"); done(oh, pid, "5.4")
    act(pl, pid, "5.5.1", "review", gut="Gute Abstimmung"); done(pl, pid, "5.5.1")
    act(pl, pid, "5.5.2", "mails_ablegen"); done(pl, pid, "5.5.2")
    act(pl, pid, "5.5.3", "planner_abschluss"); d = done(pl, pid, "5.5.3")
    assert d["project"]["status"] == "abgeschlossen"
    assert all(s["status"] in ("erledigt", "entfaellt") for s in d["steps"] if not s["optional"]), \
        [(s["key"], s["status"]) for s in d["steps"] if s["status"] not in ("erledigt", "entfaellt")]
    assert S["admin"].get("/api/admin/audit/verify").json()["ok"]


def test_security_basics(env, tmp_path):
    app, store, S = env
    c = TestClient(app)
    assert c.get("/api/dashboard").status_code == 401
    r = c.get("/")
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    # CSRF: Cookie-Sitzung ohne Token wird abgewiesen
    v = S["vertrieb"]
    assert v.c.post("/api/projects", json={"number": "X-1", "title": "abc", "customer": "abc"}).status_code == 403
    # Rollen: Einkauf darf kein Projekt anlegen, keine Admin-Funktionen
    assert S["einkauf"].post("/api/projects", json={"number": "X-2", "title": "abc", "customer": "abc"}).status_code == 403
    assert S["pl1"].get("/api/admin/integrations").status_code == 403
    # Admin hat keine fachlichen Rechte (Funktionstrennung)
    assert S["admin"].post("/api/projects", json={"number": "X-3", "title": "abc", "customer": "abc"}).status_code == 403
    # Kontosperre nach 5 Fehlversuchen
    for _ in range(5):
        c.post("/api/auth/login", json={"username": "ctrl", "password": "falsch"})
    assert c.post("/api/auth/login", json={"username": "ctrl", "password": PW}).status_code == 423
    # Schwache Passwörter werden abgelehnt
    r = S["admin"].post("/api/users", json={"username": "x", "display_name": "xx", "roles": [], "password": "kurz"})
    assert r.status_code == 422
    # Secrets werden verschlüsselt abgelegt und nicht ausgegeben
    S["admin"].put("/api/admin/integrations/psi_penta", json={"enabled": True, "mode": "live",
                                                             "config": {}, "secret": "geheim123"})
    raw = store.one("SELECT secret_enc FROM integrations WHERE name='psi_penta'")["secret_enc"]
    assert "geheim123" not in raw
    assert "geheim123" not in S["admin"].get("/api/admin/integrations").text
    # Live-Aufrufe nur an freigegebene Hosts
    r = S["admin"].put("/api/admin/integrations/psi_penta", json={"enabled": True, "mode": "live",
                                                                 "config": {"base_url": "https://penta.intern.example"}})
    assert r.status_code == 422 and "ALLOWLIST" in r.text
    # Audit-Manipulation wird erkannt
    store.x("UPDATE audit SET actor='mallory' WHERE id=2")
    assert not store.verify_audit()["ok"]


def test_totp_flow(tmp_path):
    s = Settings(db_path=str(tmp_path / "t.sqlite3"), secret_key="k" * 40, bootstrap_admin_password="Admin-Start-2026!",
                 secure_cookies=False, scheduler_interval_seconds=0, require_2fa_roles=["admin"])
    store = Store(s.db_path, s.secret_key)
    app = create_app(s, store)
    a = Session(app, "admin", "Admin-Start-2026!")
    a.post("/api/auth/password", json={"old": "Admin-Start-2026!", "new": PW})
    assert a.get("/api/users").status_code == 403  # 2FA Pflicht
    sec = a.post("/api/auth/totp/setup").json()["secret"]
    assert a.post("/api/auth/totp/confirm", json={"code": totp(sec)}).status_code == 200
    c = TestClient(app)
    assert c.post("/api/auth/login", json={"username": "admin", "password": PW}).json() == {"totp_required": True}
    r = c.post("/api/auth/login", json={"username": "admin", "password": PW, "totp": totp(sec)})
    assert r.status_code == 200
    assert c.get("/api/users").status_code == 200


def test_compare_and_surplus():
    a = L.norm_items([{"artikel": "A", "text": "x", "menge": 2, "preis": 10}, {"artikel": "B", "menge": 1, "preis": 5}])
    b = L.norm_items([{"artikel": "A", "text": "x", "menge": 3, "preis": 10.1}, {"artikel": "C", "menge": 1, "preis": 1}])
    r = L.compare_items(a, b, tolerance_pct=2)
    arten = sorted(d["art"] for d in r["abweichungen"])
    assert arten == ["fehlt", "menge", "zusaetzlich"]  # Preis innerhalb Toleranz
    s = L.surplus_items(b, a)
    assert {i["artikel"]: i["menge"] for i in s} == {"A": 1, "C": 1}


def test_status_job_and_claim(env):
    app, store, S = env
    v = S["vertrieb"]
    pid = v.post("/api/projects", json={"number": "P-J", "title": "Job", "customer": "Kunde Z",
                                        "customer_email": "z@z.example"}).json()["project"]["id"]
    store.update("projects", {"id": pid}, {"phase": "auftragsabwicklung", "status_next_due": time.time() - 10,
                                           "budget_hours": 10, "claim_threshold": 0.5})
    store.insert("time_entries", {"project_id": pid, "person": "a", "day": "2026-12-01", "hours": 6,
                                  "source": "manuell", "created_at": time.time()})
    r = L.run_jobs(store)
    assert r["statusberichte"] == 1 and r["claims"] == 1
    r = L.run_jobs(store)
    assert r["statusberichte"] == 0 and r["claims"] == 0  # nicht doppelt


def test_ai_redaction():
    red = Redactor(["Erika Muster"])
    t = red.redact("Erika Muster, erika@firma.de, Tel +49 170 1234567, IBAN DE89 3704 0044 0532 0130 00")
    assert "erika@firma.de" not in t and "Erika" not in t and "1234567" not in t and "DE89" not in t
    assert red.restore(t).startswith("Erika Muster")
    assert "http" not in sanitize_output("Siehe <b>hier</b> https://evil.example/x")


def test_steps_complete_list():
    keys = [s["key"] for s in STEPS]
    for k in ["1.1.1", "1.1.2.1", "1.1.4", "1.2", "2.2", "2.3", "2.4", "3.2.2", "3.4", "3.5.3.1", "3.5.3.2", "3.6",
              "3.7", "3.8", "3.9.1", "4.1", "4.2", "4.3", "4.4", "5.1", "5.2", "5.3", "5.4", "5.5.1", "5.5.2", "5.5.3"]:
        assert k in keys


def test_cpi_needs_progress(tmp_path):
    store = Store(":memory:", "k" * 40)
    pid = store.insert("projects", {"number": "C1", "title": "t", "customer": "c", "budget_hours": 10,
                                    "created_at": 0, "updated_at": 0})
    store.insert("time_entries", {"project_id": pid, "person": "a", "day": "2026-12-01", "hours": 2,
                                  "source": "manuell", "created_at": 0})
    k = L.controlling(store, store.project(pid))
    assert k["cpi"] is None and not any("Kosten" in w for w in k["warnungen"])
    store.update("projects", {"id": pid}, {"progress_pct": 10})
    assert L.controlling(store, store.project(pid))["cpi"] == 0.5


def test_ai_live_path_redacts_and_enforces_allowlist(tmp_path):
    from types import SimpleNamespace as NS
    from projekthub.ai import AIService
    from projekthub.integrations import Hub, IntegrationError
    sent = {}

    class FakeMessages:
        def __init__(self, stop="end_turn"):
            self.stop = stop

        def create(self, **kw):
            sent.update(kw)
            return NS(stop_reason=self.stop, content=[NS(type="text", text="Hallo [PERSON_1], siehe https://x.example")],
                      usage=NS(input_tokens=10, output_tokens=5))

    store = Store(":memory:", "k" * 40)
    store.save_integration("ki", True, "live", {}, "sk-test")
    data = "Ansprechpartner Max Mustermann, max@kunde.example"
    blocked = AIService(store, Hub(store, Settings(outbound_allowlist=[])),
                        client_factory=lambda k: NS(beta=NS(messages=FakeMessages())))
    with pytest.raises(IntegrationError):
        blocked.complete("t", "Schreibe", data, "u", None, ["Max Mustermann"])
    svc = AIService(store, Hub(store, Settings(outbound_allowlist=["api.anthropic.com"])),
                    client_factory=lambda k: NS(beta=NS(messages=FakeMessages())))
    out = svc.complete("t", "Schreibe", data, "u", None, ["Max Mustermann"])
    prompt = sent["messages"][0]["content"]
    assert "Mustermann" not in prompt and "max@kunde.example" not in prompt
    assert sent["model"] == "claude-opus-5-5" and sent["fallbacks"] == "default"
    assert out.startswith("Hallo Max Mustermann") and "https" not in out
    refusing = AIService(store, Hub(store, Settings(outbound_allowlist=["api.anthropic.com"])),
                         client_factory=lambda k: NS(beta=NS(messages=FakeMessages("refusal"))))
    with pytest.raises(IntegrationError):
        refusing.complete("t", "x", "y", "u", None)
    assert any(r["action"] == "ki.aufruf" for r in store.q("SELECT action FROM audit"))


def test_live_rest_integrations_mock_transport():
    import httpx
    from projekthub.integrations import Hub, IntegrationError
    calls = []

    def handler(req):
        calls.append((req.method, str(req.url), req.headers.get("authorization", ""), req.headers.get("x-csrf-token")))
        if "penta" in req.url.host:
            return httpx.Response(200, json={"auftrag_nr": "PA-1"})
        if req.method == "GET" and "API_PURCHASEORDER" in req.url.path:
            return httpx.Response(200, headers={"x-csrf-token": "tok"}, json={})
        if req.method == "POST" and "API_PURCHASEORDER" in req.url.path:
            return httpx.Response(201, json={"d": {"PurchaseOrder": "4500000001"}})
        if "login.microsoftonline.com" in req.url.host:
            return httpx.Response(200, json={"access_token": "g"})
        if req.url.path.endswith("/planner/plans"):
            return httpx.Response(201, json={"id": "plan1"})
        if req.url.path.endswith("/planner/buckets"):
            return httpx.Response(201, json={"id": "b1"})
        if req.url.path.endswith("/planner/tasks"):
            return httpx.Response(201, json={"id": "t1"})
        return httpx.Response(404)

    store = Store(":memory:", "k" * 40)
    s = Settings(outbound_allowlist=["penta.example", "sap.example", "graph.microsoft.com", "login.microsoftonline.com"])
    hub = Hub(store, s, transport=httpx.MockTransport(handler))
    store.save_integration("psi_penta", True, "live", {"base_url": "https://penta.example/api"}, "tkn")
    assert hub.call("psi_penta", "create_order", project_no="P1")["auftrag_nr"] == "PA-1"
    assert calls[-1][2] == "Bearer tkn" and calls[-1][1] == "https://penta.example/api/orders"
    store.save_integration("sap_s4hana", True, "live", {"base_url": "https://sap.example", "company_code": "1000"},
                           "user:pw")
    items = L.norm_items([{"artikel": "M1", "text": "Material", "menge": 2, "preis": 5}])
    assert hub.call("sap_s4hana", "create_purchase_order", items=items, reference="P1")["bestell_nr"] == "4500000001"
    assert calls[-1][3] == "tok"
    store.save_integration("ms_planner", True, "live", {"tenant_id": "t", "client_id": "c", "group_id": "g"}, "sec")
    r = hub.call("ms_planner", "create_plan", title="P1", tasks=[{"title": "A", "bucket": "Start", "due": "2027-01-01"}])
    assert r == {"plan_id": "plan1", "task_ids": ["t1"]}
    store.save_integration("evidanza", True, "live", {"base_url": "https://evil.example"}, "x")
    with pytest.raises(IntegrationError):
        hub.call("evidanza", "push_kpis", project_no="P1", kpis={})
    store.save_integration("evidanza", True, "live", {"base_url": "http://penta.example"}, "x")
    with pytest.raises(IntegrationError):  # kein HTTP
        hub.call("evidanza", "push_kpis", project_no="P1", kpis={})
