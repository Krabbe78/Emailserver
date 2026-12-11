"""REST-API und Weboberfläche des ProjektHub."""
from __future__ import annotations

import logging
import secrets
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from . import actions as A
from . import logic as L
from . import workflow as W
from .ai import AIService
from .config import Settings, load_settings
from .db import Store
from .integrations import REGISTRY, Hub, IntegrationError
from .security import (DUMMY_HASH, PERMISSIONS, ROLES, SECURITY_HEADERS, has_perm, hash_password, new_token,
                       new_totp_secret, password_problems, token_hash, totp_uri, verify_password, verify_totp)

log = logging.getLogger("projekthub")
STATIC = Path(__file__).parent / "static"
COOKIE = "ph_session"
MAX_BODY = 2 * 1024 * 1024


# ----------------------------------------------------------------- Modelle
class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=256)
    totp: str = Field(default="", max_length=10)


class PasswordIn(BaseModel):
    old: str = Field(max_length=256)
    new: str = Field(min_length=1, max_length=256)


class CodeIn(BaseModel):
    code: str = Field(min_length=6, max_length=10)


class UserIn(BaseModel):
    username: str = Field(min_length=2, max_length=60, pattern=r"^[A-Za-z0-9._-]+$")
    display_name: str = Field(min_length=2, max_length=120)
    email: str = Field(default="", max_length=254)
    roles: list[str] = Field(default_factory=list)
    capacity_hours_week: float = Field(default=40, ge=0, le=80)
    password: str = Field(min_length=1, max_length=256)


class UserPatch(BaseModel):
    display_name: str | None = Field(default=None, max_length=120)
    email: str | None = Field(default=None, max_length=254)
    roles: list[str] | None = None
    capacity_hours_week: float | None = Field(default=None, ge=0, le=80)
    active: bool | None = None
    reset_password: str | None = Field(default=None, max_length=256)
    reset_totp: bool = False


class ProjectIn(BaseModel):
    number: str = Field(min_length=2, max_length=40, pattern=r"^[A-Za-z0-9._/-]+$")
    title: str = Field(min_length=2, max_length=200)
    customer: str = Field(min_length=2, max_length=200)
    customer_email: str = Field(default="", max_length=254)
    flags: dict[str, bool] = Field(default_factory=dict)
    hourly_rate: float = Field(default=95, ge=0, le=10000)


class ProjectPatch(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    customer: str | None = Field(default=None, max_length=200)
    customer_email: str | None = Field(default=None, max_length=254)
    flags: dict[str, bool] | None = None
    hourly_rate: float | None = Field(default=None, ge=0, le=10000)
    status: str | None = Field(default=None, pattern=r"^(aktiv|storniert)$")


class ActionIn(BaseModel):
    inputs: dict = Field(default_factory=dict)


class CompleteIn(BaseModel):
    note: str = Field(default="", max_length=4000)
    override_reason: str = Field(default="", max_length=2000)


class ReopenIn(BaseModel):
    reason: str = Field(min_length=5, max_length=2000)


class OutboxPatch(BaseModel):
    to: list[str] | None = None
    cc: list[str] | None = None
    subject: str | None = Field(default=None, max_length=998)
    body: str | None = Field(default=None, max_length=100_000)


class SendIn(BaseModel):
    ki_geprueft: bool = False


class IntegrationIn(BaseModel):
    enabled: bool
    mode: str = Field(pattern=r"^(simulation|live)$")
    config: dict = Field(default_factory=dict)
    secret: str | None = Field(default=None, max_length=4000, description="leer lassen = unverändert")


SETTING_KEYS = {"claim_threshold_default", "status_interval_default_days", "invoice_tolerance_pct",
                "pl_planning_horizon_weeks", "orderhandling_email", "service_email", "pxcc_email", "company_name",
                "planner_template", "mail_kanal"}


def create_app(settings: Settings, store: Store, hub: Hub | None = None, ai: AIService | None = None) -> FastAPI:
    hub = hub or Hub(store, settings)
    ai = ai or AIService(store, hub)
    attempts: dict[str, deque] = defaultdict(deque)
    stop = threading.Event()

    # ------------------------------------------------------------ Erststart
    if not store.one("SELECT 1 FROM users LIMIT 1"):
        pw = settings.bootstrap_admin_password or new_token(18)
        store.insert("users", {"username": "admin", "display_name": "Administrator", "roles": ["admin"],
                               "pw_hash": hash_password(pw), "must_change_pw": 1, "created_at": time.time()})
        store.audit("system", "bootstrap.admin")
        if not settings.bootstrap_admin_password:
            log.warning("Erststart: Benutzer 'admin' mit Einmalpasswort %s angelegt – sofort ändern!", pw)

    def scheduler():
        while not stop.wait(settings.scheduler_interval_seconds):
            try:
                L.run_jobs(store)
            except Exception:  # pragma: no cover
                log.exception("Scheduler-Fehler")

    @asynccontextmanager
    async def lifespan(app):
        t = None
        if settings.scheduler_interval_seconds > 0:
            t = threading.Thread(target=scheduler, daemon=True, name="projekthub-scheduler")
            t.start()
        yield
        stop.set()

    app = FastAPI(title="ProjektHub", version=__version__, lifespan=lifespan,
                  description="Projektmanagement vom Angebot bis zum Projektabschluss.",
                  docs_url="/api/docs", redoc_url=None, openapi_url="/api/openapi.json")

    @app.middleware("http")
    async def security_mw(request: Request, call_next):
        cl = request.headers.get("content-length")
        if cl and cl.isdigit() and int(cl) > MAX_BODY:
            return JSONResponse({"detail": "Anfrage zu groß"}, status_code=413)
        resp = await call_next(request)
        for k, v in SECURITY_HEADERS.items():
            resp.headers.setdefault(k, v)
        if settings.secure_cookies:
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return resp

    @app.exception_handler(PermissionError)
    async def perm_handler(request, exc):
        return JSONResponse({"detail": f"Keine Berechtigung ({exc})"}, status_code=403)

    # ------------------------------------------------------------ Auth
    def ip_of(request: Request) -> str:
        return request.client.host if request.client else "?"

    def session_user(request: Request, allow_restricted: bool = False) -> dict:
        token = request.cookies.get(COOKIE, "")
        via_cookie = bool(token)
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            token, via_cookie = auth[7:].strip(), False
        if not token:
            raise HTTPException(401, "Nicht angemeldet")
        s = store.one("SELECT * FROM sessions WHERE token_hash=?", (token_hash(token),))
        now = time.time()
        if not s or s["expires_at"] < now or now - s["last_seen"] > settings.session_idle_minutes * 60:
            if s:
                store.x("DELETE FROM sessions WHERE token_hash=?", (s["token_hash"],))
            raise HTTPException(401, "Sitzung abgelaufen")
        if via_cookie and request.method not in ("GET", "HEAD", "OPTIONS"):
            csrf = request.headers.get("x-csrf-token", "")
            if not csrf or token_hash(csrf) != s["csrf_hash"]:
                raise HTTPException(403, "CSRF-Prüfung fehlgeschlagen")
        u = store.user(s["user_id"])
        if not u or not u["active"]:
            raise HTTPException(401, "Benutzer deaktiviert")
        store.update("sessions", {"token_hash": s["token_hash"]}, {"last_seen": now})
        if not allow_restricted:
            if u["must_change_pw"]:
                raise HTTPException(403, "Passwortänderung erforderlich")
            if set(u["roles"]) & set(settings.require_2fa_roles) and not u["totp_enc"]:
                raise HTTPException(403, "Zwei-Faktor-Authentisierung muss eingerichtet werden")
        return u

    def user_dep(request: Request) -> dict:
        return session_user(request)

    def restricted_dep(request: Request) -> dict:
        return session_user(request, allow_restricted=True)

    def need(u: dict, perm: str) -> None:
        if not has_perm(u["roles"], perm):
            raise HTTPException(403, f"Keine Berechtigung ({perm})")

    def project_or_404(pid: int) -> dict:
        p = store.project(pid)
        if not p:
            raise HTTPException(404, "Projekt nicht gefunden")
        return p

    def ctx(u: dict) -> A.Ctx:
        return A.Ctx(store, hub, ai, u)

    @app.post("/api/auth/login", tags=["auth"])
    def login(body: LoginIn, request: Request, response: Response):
        ip = ip_of(request)
        q = attempts[ip]
        now = time.time()
        while q and now - q[0] > 300:
            q.popleft()
        if len(q) >= 20:
            raise HTTPException(429, "Zu viele Anmeldeversuche – bitte später erneut versuchen")
        q.append(now)
        u = store.user_by_name(body.username.strip())
        if not u:
            verify_password(body.password, DUMMY_HASH)
            store.audit("anonym", "login.fehlgeschlagen", ip=ip)
            raise HTTPException(401, "Benutzername oder Passwort falsch")
        if u["locked_until"] > now:
            store.audit(u["username"], "login.gesperrt", ip=ip)
            raise HTTPException(423, "Konto vorübergehend gesperrt")
        ok = u["active"] and verify_password(body.password, u["pw_hash"])
        if ok and u["totp_enc"]:
            if not body.totp:
                return {"totp_required": True}
            ok = verify_totp(store.crypto.dec(u["totp_enc"]), body.totp)
        if not ok:
            fails = u["failed_logins"] + 1
            upd = {"failed_logins": fails}
            if fails >= settings.max_failed_logins:
                upd.update(failed_logins=0, locked_until=now + settings.lockout_minutes * 60)
            store.update("users", {"id": u["id"]}, upd)
            store.audit(u["username"], "login.fehlgeschlagen", ip=ip, gesperrt="locked_until" in upd)
            raise HTTPException(401, "Benutzername, Passwort oder Code falsch")
        token, csrf = new_token(), new_token()
        store.x("DELETE FROM sessions WHERE expires_at < ?", (now,))
        store.insert("sessions", {"token_hash": token_hash(token), "user_id": u["id"], "csrf_hash": token_hash(csrf),
                                  "created_at": now, "last_seen": now,
                                  "expires_at": now + settings.session_max_hours * 3600, "ip": ip})
        store.update("users", {"id": u["id"]}, {"failed_logins": 0, "last_login": now})
        store.audit(u["username"], "login", ip=ip)
        response.set_cookie(COOKIE, token, httponly=True, secure=settings.secure_cookies, samesite="strict",
                            max_age=settings.session_max_hours * 3600, path="/")
        u = store.user(u["id"])
        return {"csrf": csrf, "user": store.public_user(u), **needs(u)}

    def needs(u: dict) -> dict:
        return {"must_change_pw": bool(u["must_change_pw"]),
                "must_setup_2fa": bool(set(u["roles"]) & set(settings.require_2fa_roles) and not u["totp_enc"])}

    @app.post("/api/auth/logout", tags=["auth"])
    def logout(request: Request, response: Response, u: dict = Depends(restricted_dep)):
        token = request.cookies.get(COOKIE) or request.headers.get("authorization", "")[7:]
        store.x("DELETE FROM sessions WHERE token_hash=?", (token_hash(token),))
        response.delete_cookie(COOKIE, path="/")
        store.audit(u["username"], "logout")
        return {"ok": True}

    @app.get("/api/auth/me", tags=["auth"])
    def me(u: dict = Depends(restricted_dep)):
        perms = sorted(p for p in PERMISSIONS if has_perm(u["roles"], p))
        return {"user": store.public_user(u), "permissions": perms, **needs(u)}

    @app.post("/api/auth/password", tags=["auth"])
    def change_pw(body: PasswordIn, u: dict = Depends(restricted_dep)):
        if not verify_password(body.old, u["pw_hash"]):
            raise HTTPException(400, "Altes Passwort falsch")
        probs = password_problems(body.new, u["username"])
        if body.new == body.old:
            probs.append("muss sich vom alten unterscheiden")
        if probs:
            raise HTTPException(422, "Passwort: " + "; ".join(probs))
        store.update("users", {"id": u["id"]}, {"pw_hash": hash_password(body.new), "must_change_pw": 0})
        store.audit(u["username"], "passwort.geaendert")
        return {"ok": True}

    @app.post("/api/auth/totp/setup", tags=["auth"])
    def totp_setup(u: dict = Depends(restricted_dep)):
        sec = new_totp_secret()
        store.set_setting(f"totp_pending:{u['id']}", store.crypto.enc(sec))
        return {"secret": sec, "uri": totp_uri(sec, u["username"])}

    @app.post("/api/auth/totp/confirm", tags=["auth"])
    def totp_confirm(body: CodeIn, u: dict = Depends(restricted_dep)):
        enc = store.setting(f"totp_pending:{u['id']}")
        sec = store.crypto.dec(enc) if enc else ""
        if not sec or not verify_totp(sec, body.code):
            raise HTTPException(400, "Code ungültig")
        store.update("users", {"id": u["id"]}, {"totp_enc": store.crypto.enc(sec)})
        store.x("DELETE FROM settings WHERE key=?", (f"totp_pending:{u['id']}",))
        store.audit(u["username"], "2fa.eingerichtet")
        return {"ok": True}

    # ------------------------------------------------------------ Meta / Health
    @app.get("/health", include_in_schema=False)
    def health():
        return {"ok": True}

    @app.get("/.well-known/security.txt", include_in_schema=False)
    def security_txt():
        contact = store.setting("security_contact") or "mailto:security@example.invalid"
        return PlainTextResponse(f"Contact: {contact}\nPreferred-Languages: de, en\n"
                                 f"Policy: {settings.base_url}/static/SECURITY.txt\n"
                                 "Expires: 2027-12-31T23:59:59Z\n")

    @app.get("/api/meta", tags=["meta"])
    def meta(u: dict = Depends(user_dep)):
        return {"version": __version__, "roles": ROLES, "phases": W.PHASES, "flags": W.FLAGS,
                "steps": [{k: s[k] for k in ("key", "title", "phase", "cond", "optional", "group", "continuous")}
                          for s in W.STEPS],
                "actions": {n: {"label": a["label"]} for n, a in A.ACTIONS.items()}}

    # ------------------------------------------------------------ Benutzer
    @app.get("/api/users", tags=["admin"])
    def users(u: dict = Depends(user_dep)):
        need(u, "admin.users")
        return [store.public_user(x) for x in store.q("SELECT * FROM users ORDER BY username")]

    @app.get("/api/users/directory", tags=["projekte"])
    def directory(u: dict = Depends(user_dep)):
        return [{"id": x["id"], "display_name": x["display_name"], "roles": x["roles"]}
                for x in store.q("SELECT * FROM users WHERE active=1 ORDER BY display_name")]

    @app.post("/api/users", status_code=201, tags=["admin"])
    def create_user(body: UserIn, u: dict = Depends(user_dep)):
        need(u, "admin.users")
        bad = set(body.roles) - set(ROLES)
        if bad:
            raise HTTPException(422, f"Unbekannte Rollen: {sorted(bad)}")
        probs = password_problems(body.password, body.username)
        if probs:
            raise HTTPException(422, "Passwort: " + "; ".join(probs))
        if store.user_by_name(body.username):
            raise HTTPException(409, "Benutzername existiert bereits")
        uid = store.insert("users", {"username": body.username, "display_name": body.display_name,
                                     "email": body.email, "roles": body.roles, "pw_hash": hash_password(body.password),
                                     "capacity_hours_week": body.capacity_hours_week, "must_change_pw": 1,
                                     "created_at": time.time()})
        store.audit(u["username"], "benutzer.angelegt", benutzer=body.username, rollen=body.roles)
        return store.public_user(store.user(uid))

    @app.patch("/api/users/{uid}", tags=["admin"])
    def patch_user(uid: int, body: UserPatch, u: dict = Depends(user_dep)):
        need(u, "admin.users")
        t = store.user(uid)
        if not t:
            raise HTTPException(404, "Benutzer nicht gefunden")
        upd = {k: v for k, v in body.model_dump().items()
               if v is not None and k in ("display_name", "email", "roles", "capacity_hours_week", "active")}
        if "roles" in upd and set(upd["roles"]) - set(ROLES):
            raise HTTPException(422, "Unbekannte Rolle")
        if uid == u["id"] and ("active" in upd and not upd["active"] or "roles" in upd and "admin" not in upd["roles"]):
            raise HTTPException(422, "Eigene Administratorrechte können nicht entzogen werden")
        if body.reset_password:
            probs = password_problems(body.reset_password, t["username"])
            if probs:
                raise HTTPException(422, "Passwort: " + "; ".join(probs))
            upd.update(pw_hash=hash_password(body.reset_password), must_change_pw=1, failed_logins=0, locked_until=0)
        if body.reset_totp:
            upd["totp_enc"] = ""
        if "active" in upd:
            upd["active"] = int(upd["active"])
        store.update("users", {"id": uid}, upd)
        if body.reset_password or body.reset_totp or upd.get("active") == 0:
            store.x("DELETE FROM sessions WHERE user_id=?", (uid,))
        store.audit(u["username"], "benutzer.geaendert", benutzer=t["username"],
                    felder=sorted(k for k in upd if k not in ("pw_hash", "totp_enc")),
                    passwort_reset=bool(body.reset_password), totp_reset=body.reset_totp)
        return store.public_user(store.user(uid))

    # ------------------------------------------------------------ Dashboard
    @app.get("/api/dashboard", tags=["projekte"])
    def dashboard(u: dict = Depends(user_dep)):
        need(u, "project.read")
        rows = []
        for p in store.q("SELECT * FROM projects ORDER BY status, updated_at DESC"):
            k = L.controlling(store, p)
            pl = store.user(p["pl_user_id"]) if p["pl_user_id"] else None
            rows.append({"id": p["id"], "number": p["number"], "title": p["title"], "customer": p["customer"],
                         "phase": p["phase"], "status": p["status"], "pl": pl["display_name"] if pl else "",
                         "verbrauch_pct": k["verbrauch_pct"], "fortschritt_pct": k["fortschritt_pct"],
                         "ampel": {d: v["ampel"] for d, v in k["dreieck"].items()}, "warnungen": k["warnungen"]})
        notes = store.q("SELECT n.*, p.number FROM notifications n LEFT JOIN projects p ON p.id=n.project_id "
                        "WHERE n.read_at IS NULL AND (n.user_id IS NULL OR n.user_id=?) ORDER BY n.id DESC LIMIT 50",
                        (u["id"],))
        outbox = store.one("SELECT COUNT(*) n FROM outbox WHERE status='entwurf'")["n"]
        return {"projekte": rows, "benachrichtigungen": notes, "postausgang": outbox, "auslastung": L.pl_workload(store)}

    @app.post("/api/notifications/{nid}/read", tags=["projekte"])
    def read_note(nid: int, u: dict = Depends(user_dep)):
        store.x("UPDATE notifications SET read_at=? WHERE id=? AND (user_id IS NULL OR user_id=?)",
                (time.time(), nid, u["id"]))
        return {"ok": True}

    @app.get("/api/pl/auslastung", tags=["projekte"])
    def workload(u: dict = Depends(user_dep)):
        need(u, "project.read")
        return L.pl_workload(store)

    # ------------------------------------------------------------ Projekte
    @app.post("/api/projects", status_code=201, tags=["projekte"])
    def create_project(body: ProjectIn, u: dict = Depends(user_dep)):
        need(u, "project.create")
        if store.one("SELECT 1 FROM projects WHERE number=?", (body.number,)):
            raise HTTPException(409, "Projektnummer existiert bereits")
        flags = {k: bool(v) for k, v in body.flags.items() if k in W.FLAGS and k != "mehrbedarf"}
        now = time.time()
        pid = store.insert("projects", {
            "number": body.number, "title": body.title, "customer": body.customer,
            "customer_email": body.customer_email, "flags": flags, "hourly_rate": body.hourly_rate,
            "claim_threshold": float(store.setting("claim_threshold_default") or 0.8),
            "status_interval_days": int(store.setting("status_interval_default_days") or 14),
            "created_by": u["username"], "created_at": now, "updated_at": now})
        store.audit(u["username"], "projekt.angelegt", pid, nummer=body.number)
        return detail(pid, u)

    @app.get("/api/projects/{pid}", tags=["projekte"])
    def detail(pid: int, u: dict = Depends(user_dep)):
        need(u, "project.read")
        p = project_or_404(pid)
        pl = store.user(p["pl_user_id"]) if p["pl_user_id"] else None
        return {
            "project": p, "pl": store.public_user(pl) if pl else None,
            "steps": W.overview(store, p), "controlling": L.controlling(store, p),
            "lists": [{k: x[k] for k in ("id", "kind", "title", "partner", "status", "version", "total", "created_by",
                                          "created_at", "approved_by", "items", "meta")} for x in store.lists(pid)],
            "documents": store.q("SELECT id, kind, title, ai_generated, ext_ref, created_by, created_at FROM documents "
                                 "WHERE project_id=? ORDER BY id DESC", (pid,)),
            "contacts": store.q("SELECT * FROM contacts WHERE project_id=? ORDER BY escalation, name", (pid,)),
            "infos": store.q("SELECT * FROM info_requests WHERE project_id=? ORDER BY id", (pid,)),
            "claims": store.q("SELECT * FROM claims WHERE project_id=? ORDER BY id DESC", (pid,)),
            "outbox": store.q("SELECT * FROM outbox WHERE project_id=? ORDER BY id DESC", (pid,)),
            "zeiten": store.q("SELECT * FROM time_entries WHERE project_id=? ORDER BY day DESC, id DESC LIMIT 200",
                              (pid,)),
        }

    @app.get("/api/projects", tags=["projekte"])
    def list_projects(u: dict = Depends(user_dep)):
        return dashboard(u)["projekte"]

    @app.patch("/api/projects/{pid}", tags=["projekte"])
    def patch_project(pid: int, body: ProjectPatch, u: dict = Depends(user_dep)):
        p = project_or_404(pid)
        if not (has_perm(u["roles"], "phase.angebot") or u["id"] == p["pl_user_id"]):
            raise HTTPException(403, "Keine Berechtigung")
        upd = {k: v for k, v in body.model_dump().items() if v is not None and k != "flags"}
        if body.flags is not None:
            upd["flags"] = dict(p["flags"], **{k: bool(v) for k, v in body.flags.items()
                                                if k in W.FLAGS and k != "mehrbedarf"})
        upd["updated_at"] = time.time()
        store.update("projects", {"id": pid}, upd)
        store.audit(u["username"], "projekt.geaendert", pid, felder=sorted(upd))
        return detail(pid, u)

    @app.get("/api/projects/{pid}/steps/{key}/actions/{name}", tags=["prozess"])
    def action_spec(pid: int, key: str, name: str, u: dict = Depends(user_dep)):
        p = project_or_404(pid)
        st = W.BY_KEY.get(key)
        if not st or name not in st["actions"]:
            raise HTTPException(404, "Aktion nicht gefunden")
        sp = A.spec(ctx(u), p, name)
        sp["erlaubt"] = has_perm(u["roles"], sp["perm"] or st["perm"])
        return sp

    @app.post("/api/projects/{pid}/steps/{key}/actions/{name}", tags=["prozess"])
    def run_action(pid: int, key: str, name: str, body: ActionIn, u: dict = Depends(user_dep)):
        p = project_or_404(pid)
        st = W.BY_KEY.get(key)
        if st and W.blockers(st, p, store.steps(pid)) and not st["continuous"]:
            raise HTTPException(409, {"message": "Vorgänger sind noch nicht abgeschlossen",
                                      "befunde": [{"text": b, "hard": True} for b in W.blockers(st, p, store.steps(pid))]})
        try:
            res = A.run(ctx(u), p, key, name, body.inputs)
        except A.ActionError as e:
            raise HTTPException(422, str(e))
        except PermissionError as e:
            raise HTTPException(403, f"Keine Berechtigung ({e})")
        sync_phase(pid)
        return res

    def sync_phase(pid: int) -> None:
        p = store.project(pid)
        ph = W.current_phase(p, store.steps(pid))
        upd = {}
        if ph != p["phase"]:
            upd["phase"] = ph
            store.audit("system", "phase.gewechselt", pid, von=p["phase"], nach=ph)
            if ph in ("auftragsabwicklung",) and p["status_next_due"] is None and p["status_interval_days"]:
                upd["status_next_due"] = time.time() + p["status_interval_days"] * 86400
        if ph == "abgeschlossen" and p["status"] == "aktiv":
            upd.update(status="abgeschlossen", closed_at=time.time())
            for st in W.STEPS:
                if st["continuous"]:
                    store.set_step(pid, st["key"], status="erledigt", done_by="system", done_at=time.time(),
                                   note="mit Projektabschluss geschlossen")
            store.audit("system", "projekt.abgeschlossen", pid)
        if upd:
            upd["updated_at"] = time.time()
            store.update("projects", {"id": pid}, upd)

    @app.post("/api/projects/{pid}/steps/{key}/complete", tags=["prozess"])
    def complete(pid: int, key: str, body: CompleteIn, u: dict = Depends(user_dep)):
        p = project_or_404(pid)
        st = W.BY_KEY.get(key)
        if not st:
            raise HTTPException(404, "Schritt nicht gefunden")
        if st["group"]:
            raise HTTPException(422, "Sammelschritte werden automatisch abgeschlossen, sobald alle Unterschritte erledigt sind")
        if p["status"] != "aktiv":
            raise HTTPException(422, "Projekt ist nicht aktiv")
        if not W.applicable(st, p):
            raise HTTPException(422, "Schritt entfällt für dieses Projekt")
        need(u, st["perm"])
        steps = store.steps(pid)
        if steps.get(key, {}).get("status") == "erledigt":
            raise HTTPException(409, "Schritt ist bereits erledigt")
        bl = W.blockers(st, p, steps)
        if bl:
            raise HTTPException(409, {"message": "Vorgänger sind noch nicht abgeschlossen",
                                      "befunde": [{"text": b, "hard": True} for b in bl]})
        findings = W.run_check(store, p, st)
        hard = [f for f in findings if f["hard"]]
        if hard:
            raise HTTPException(409, {"message": "Schritt kann noch nicht abgeschlossen werden", "befunde": findings})
        if findings:
            if len(body.override_reason.strip()) < 10:
                raise HTTPException(409, {"message": "Befunde vorhanden – zum Übersteuern bitte eine Begründung "
                                                     "(mind. 10 Zeichen) angeben", "befunde": findings,
                                          "uebersteuerbar": True})
            store.audit(u["username"], "schritt.uebersteuert", pid, schritt=key, befunde=[f["text"] for f in findings],
                        begruendung=body.override_reason)
        store.set_step(pid, key, status="erledigt", note=body.note or body.override_reason, done_by=u["username"],
                       done_at=time.time())
        store.audit(u["username"], "schritt.erledigt", pid, schritt=key)
        sync_phase(pid)
        return detail(pid, u)

    @app.post("/api/projects/{pid}/steps/{key}/reopen", tags=["prozess"])
    def reopen(pid: int, key: str, body: ReopenIn, u: dict = Depends(user_dep)):
        p = project_or_404(pid)
        st = W.BY_KEY.get(key)
        if not st or st["group"]:
            raise HTTPException(404, "Schritt nicht gefunden")
        need(u, st["perm"])
        if p["status"] != "aktiv":
            raise HTTPException(422, "Projekt ist nicht aktiv")
        store.set_step(pid, key, status="in_arbeit", done_by=None, done_at=None)
        store.audit(u["username"], "schritt.wiedereroeffnet", pid, schritt=key, grund=body.reason)
        sync_phase(pid)
        return detail(pid, u)

    @app.get("/api/projects/{pid}/documents/{did}", tags=["projekte"])
    def document(pid: int, did: int, u: dict = Depends(user_dep)):
        need(u, "project.read")
        d = store.one("SELECT * FROM documents WHERE id=? AND project_id=?", (did, pid))
        if not d:
            raise HTTPException(404, "Dokument nicht gefunden")
        store.audit(u["username"], "dokument.gelesen", pid, doc_id=did)
        return HTMLResponse(d["content"], headers={
            "Content-Security-Policy": "sandbox allow-modals; default-src 'none'; style-src 'unsafe-inline'",
            "Content-Disposition": f'inline; filename="{d["kind"]}_{did}.html"'})

    @app.delete("/api/projects/{pid}/contacts/{cid}", tags=["projekte"])
    def del_contact(pid: int, cid: int, u: dict = Depends(user_dep)):
        p = project_or_404(pid)
        if not (has_perm(u["roles"], "phase.auftragsabwicklung") or u["id"] == p["pl_user_id"]):
            raise HTTPException(403, "Keine Berechtigung")
        store.x("DELETE FROM contacts WHERE id=? AND project_id=?", (cid, pid))
        store.audit(u["username"], "kontakt.geloescht", pid, kontakt_id=cid)
        return {"ok": True}

    @app.get("/api/projects/{pid}/export", tags=["projekte"])
    def export(pid: int, u: dict = Depends(user_dep)):
        need(u, "project.read")
        d = detail(pid, u)
        d["audit"] = store.q("SELECT ts, actor, action, detail FROM audit WHERE project_id=? ORDER BY id", (pid,))
        store.audit(u["username"], "projekt.export", pid)
        return JSONResponse(d, headers={"Content-Disposition": f'attachment; filename="projekt_{pid}.json"'})

    # ------------------------------------------------------------ Postausgang
    @app.get("/api/outbox", tags=["postausgang"])
    def outbox(status: str = "entwurf", u: dict = Depends(user_dep)):
        need(u, "project.read")
        return store.q("SELECT o.*, p.number FROM outbox o LEFT JOIN projects p ON p.id=o.project_id "
                       "WHERE o.status=? ORDER BY o.id DESC LIMIT 200", (status,))

    def outbox_item(oid: int) -> dict:
        o = store.one("SELECT * FROM outbox WHERE id=?", (oid,))
        if not o:
            raise HTTPException(404, "Eintrag nicht gefunden")
        if o["status"] != "entwurf":
            raise HTTPException(409, "Eintrag ist bereits entschieden")
        return o

    @app.patch("/api/outbox/{oid}", tags=["postausgang"])
    def edit_outbox(oid: int, body: OutboxPatch, u: dict = Depends(user_dep)):
        need(u, "outbox.approve")
        outbox_item(oid)
        upd = {}
        if body.to is not None:
            upd["to_addrs"] = [a.strip() for a in body.to if a.strip()]
        if body.cc is not None:
            upd["cc_addrs"] = [a.strip() for a in body.cc if a.strip()]
        for k in ("subject", "body"):
            if getattr(body, k) is not None:
                upd[k] = getattr(body, k)
        store.update("outbox", {"id": oid}, upd)
        store.audit(u["username"], "mail.bearbeitet", None, outbox_id=oid)
        return store.one("SELECT * FROM outbox WHERE id=?", (oid,))

    @app.post("/api/outbox/{oid}/send", tags=["postausgang"])
    def send(oid: int, body: SendIn, u: dict = Depends(user_dep)):
        need(u, "outbox.approve")
        o = outbox_item(oid)
        if o["ai_generated"] and not body.ki_geprueft:
            raise HTTPException(422, "KI-generierter Entwurf: bitte bestätigen, dass der Text geprüft wurde")
        if not o["to_addrs"]:
            raise HTTPException(422, "Kein Empfänger angegeben")
        channel = store.setting("mail_kanal") or "manuell"
        info = "Bitte manuell aus dem eigenen Mailprogramm senden (Text kopieren)."
        if channel in ("mailhub", "m365") and hub.active(channel):
            try:
                res = hub.call(channel, "send_mail", actor=u["username"], project_id=o["project_id"], to=o["to_addrs"],
                               cc=o["cc_addrs"], subject=o["subject"], body=o["body"], kind=o["kind"])
            except IntegrationError as e:
                store.update("outbox", {"id": oid}, {"error": str(e)})
                raise HTTPException(502, str(e))
            info = res.get("hinweis") or f"Über {REGISTRY[channel]['label']} versendet."
        store.update("outbox", {"id": oid}, {"status": "gesendet", "decided_by": u["username"],
                                             "decided_at": time.time(), "error": None})
        store.audit(u["username"], "mail.freigegeben", o["project_id"], outbox_id=oid, kanal=channel,
                    empfaenger=len(o["to_addrs"]), ki=bool(o["ai_generated"]))
        return {"ok": True, "hinweis": info}

    @app.post("/api/outbox/{oid}/discard", tags=["postausgang"])
    def discard(oid: int, u: dict = Depends(user_dep)):
        need(u, "outbox.approve")
        o = outbox_item(oid)
        store.update("outbox", {"id": oid}, {"status": "verworfen", "decided_by": u["username"],
                                             "decided_at": time.time()})
        store.audit(u["username"], "mail.verworfen", o["project_id"], outbox_id=oid)
        return {"ok": True}

    # ------------------------------------------------------------ Administration
    @app.get("/api/admin/integrations", tags=["admin"])
    def integrations(u: dict = Depends(user_dep)):
        need(u, "admin.integrations")
        return {"integrationen": hub.describe(), "allowlist": settings.outbound_allowlist}

    @app.put("/api/admin/integrations/{name}", tags=["admin"])
    def save_integration(name: str, body: IntegrationIn, u: dict = Depends(user_dep)):
        need(u, "admin.integrations")
        if name not in REGISTRY:
            raise HTTPException(404, "Unbekannte Schnittstelle")
        base = body.config.get("base_url")
        if body.enabled and body.mode == "live" and base:
            try:
                hub.check_url(base)
            except IntegrationError as e:
                raise HTTPException(422, str(e))
        store.save_integration(name, body.enabled, body.mode, body.config, body.secret or None)
        store.audit(u["username"], "integration.konfiguriert", integration=name, aktiv=body.enabled, modus=body.mode,
                    secret_geaendert=bool(body.secret))
        return {"ok": True}

    @app.get("/api/admin/settings", tags=["admin"])
    def get_settings(u: dict = Depends(user_dep)):
        need(u, "admin.settings")
        s = store.all_settings()
        return {k: v for k, v in s.items() if k in SETTING_KEYS or k == "security_contact"}

    @app.put("/api/admin/settings", tags=["admin"])
    def put_settings(body: dict, u: dict = Depends(user_dep)):
        need(u, "admin.settings")
        for k, v in body.items():
            if k not in SETTING_KEYS | {"security_contact"}:
                raise HTTPException(422, f"Unbekannte Einstellung {k}")
            if k == "claim_threshold_default" and not (0.1 <= float(v) <= 1.5):
                raise HTTPException(422, "Claiming-Schwelle zwischen 0,1 und 1,5")
            if k == "mail_kanal" and v not in ("manuell", "mailhub", "m365"):
                raise HTTPException(422, "mail_kanal: manuell | mailhub | m365")
            if k == "planner_template" and not (isinstance(v, list) and all("title" in t for t in v)):
                raise HTTPException(422, "planner_template: Liste von {title, offset_days, anchor?, bucket?}")
            store.set_setting(k, v)
        store.audit(u["username"], "einstellungen.geaendert", schluessel=sorted(body))
        return get_settings(u)

    @app.get("/api/admin/audit", tags=["admin"])
    def audit(limit: int = 200, project_id: int | None = None, u: dict = Depends(user_dep)):
        need(u, "admin.audit")
        limit = max(1, min(limit, 2000))
        if project_id:
            return store.q("SELECT * FROM audit WHERE project_id=? ORDER BY id DESC LIMIT ?", (project_id, limit))
        return store.q("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,))

    @app.get("/api/admin/audit/verify", tags=["admin"])
    def audit_verify(u: dict = Depends(user_dep)):
        need(u, "admin.audit")
        return store.verify_audit()

    @app.post("/api/jobs/run", tags=["admin"])
    def jobs(u: dict = Depends(user_dep)):
        if not (has_perm(u["roles"], "admin.settings") or has_perm(u["roles"], "phase.controlling")):
            raise HTTPException(403, "Keine Berechtigung")
        res = L.run_jobs(store)
        store.audit(u["username"], "jobs.ausgefuehrt", **res)
        return res

    # ------------------------------------------------------------ Oberfläche
    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    app.state.store, app.state.hub, app.state.ai = store, hub, ai
    return app


def build_from_env() -> FastAPI:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = load_settings()
    return create_app(settings, Store(settings.db_path, settings.secret_key))
