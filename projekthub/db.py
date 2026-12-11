"""SQLite-Speicher des ProjektHub."""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .security import Crypto, audit_hash

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name TEXT NOT NULL,
    email TEXT NOT NULL DEFAULT '',
    roles TEXT NOT NULL DEFAULT '[]',
    pw_hash TEXT NOT NULL,
    totp_enc TEXT NOT NULL DEFAULT '',
    capacity_hours_week REAL NOT NULL DEFAULT 40,
    active INTEGER NOT NULL DEFAULT 1,
    must_change_pw INTEGER NOT NULL DEFAULT 0,
    failed_logins INTEGER NOT NULL DEFAULT 0,
    locked_until REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    last_login REAL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf_hash TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_seen REAL NOT NULL,
    expires_at REAL NOT NULL,
    ip TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    number TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    customer TEXT NOT NULL,
    customer_email TEXT NOT NULL DEFAULT '',
    phase TEXT NOT NULL DEFAULT 'angebot',
    status TEXT NOT NULL DEFAULT 'aktiv',          -- aktiv | abgeschlossen | storniert
    pl_user_id INTEGER REFERENCES users(id),
    flags TEXT NOT NULL DEFAULT '{}',
    budget_hours REAL NOT NULL DEFAULT 0,
    budget_amount REAL NOT NULL DEFAULT 0,
    order_amount REAL NOT NULL DEFAULT 0,
    hourly_rate REAL NOT NULL DEFAULT 95,
    planned_start TEXT NOT NULL DEFAULT '',
    planned_end TEXT NOT NULL DEFAULT '',
    progress_pct REAL NOT NULL DEFAULT 0,
    claim_threshold REAL NOT NULL DEFAULT 0.8,
    status_interval_days INTEGER NOT NULL DEFAULT 14,
    status_next_due REAL,
    data TEXT NOT NULL DEFAULT '{}',
    created_by TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    closed_at REAL
);
CREATE TABLE IF NOT EXISTS steps (
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'offen',          -- offen | in_arbeit | erledigt | entfaellt
    note TEXT NOT NULL DEFAULT '',
    data TEXT NOT NULL DEFAULT '{}',
    done_by TEXT,
    done_at REAL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (project_id, key)
);
CREATE TABLE IF NOT EXISTS lists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    partner TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'entwurf',
    version INTEGER NOT NULL DEFAULT 1,
    items TEXT NOT NULL DEFAULT '[]',
    meta TEXT NOT NULL DEFAULT '{}',
    total REAL NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    approved_by TEXT,
    approved_at REAL
);
CREATE INDEX IF NOT EXISTS lists_project ON lists(project_id, kind);
CREATE TABLE IF NOT EXISTS time_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    person TEXT NOT NULL,
    day TEXT NOT NULL,
    hours REAL NOT NULL,
    activity TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'manuell',        -- manuell | psi_stundenbogen | service
    ext_id TEXT UNIQUE,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    trigger TEXT NOT NULL,                         -- schwelle | aenderung | ergaenzung | bedarf
    description TEXT NOT NULL,
    hours REAL NOT NULL DEFAULT 0,
    amount REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'entwurf',        -- entwurf | an_kunde | angenommen | abgelehnt
    offer_list_id INTEGER,
    created_by TEXT NOT NULL,
    created_at REAL NOT NULL,
    decided_at REAL
);
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    ai_generated INTEGER NOT NULL DEFAULT 0,
    ext_ref TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    company TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL DEFAULT 'E-Mail',
    escalation INTEGER NOT NULL DEFAULT 1,
    receives_status INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS info_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    item TEXT NOT NULL,
    due TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'offen',          -- offen | angefordert | erhalten
    note TEXT NOT NULL DEFAULT '',
    requested_at REAL,
    received_at REAL
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER REFERENCES projects(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    to_addrs TEXT NOT NULL DEFAULT '[]',
    cc_addrs TEXT NOT NULL DEFAULT '[]',
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'entwurf',        -- entwurf | gesendet | verworfen | fehler
    ai_generated INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL,
    created_at REAL NOT NULL,
    decided_by TEXT,
    decided_at REAL,
    error TEXT
);
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER REFERENCES projects(id) ON DELETE CASCADE,
    user_id INTEGER,
    level TEXT NOT NULL DEFAULT 'info',            -- info | warnung | kritisch
    text TEXT NOT NULL,
    dedup TEXT UNIQUE,
    created_at REAL NOT NULL,
    read_at REAL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS integrations (
    name TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 0,
    mode TEXT NOT NULL DEFAULT 'simulation',       -- simulation | live
    config TEXT NOT NULL DEFAULT '{}',
    secret_enc TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    project_id INTEGER,
    detail TEXT NOT NULL DEFAULT '{}',
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL
);
"""

TABLES = {"users", "sessions", "projects", "steps", "lists", "time_entries", "claims", "documents", "contacts",
          "info_requests", "outbox", "notifications", "settings", "integrations", "audit"}
IDENT = re.compile(r"[a-z_][a-z0-9_]{0,40}")

JSON_COLS = {"roles", "flags", "data", "items", "meta", "to_addrs", "cc_addrs", "value", "config", "detail"}

DEFAULT_SETTINGS = {
    "claim_threshold_default": 0.8,
    "status_interval_default_days": 14,
    "invoice_tolerance_pct": 2.0,
    "pl_planning_horizon_weeks": 12,
    "orderhandling_email": "",
    "service_email": "",
    "pxcc_email": "",
    "company_name": "",
    "planner_template": [
        {"title": "Kick-off durchführen", "offset_days": 0, "bucket": "Start"},
        {"title": "Projektinformationen vom Kunden einholen", "offset_days": 5, "bucket": "Start"},
        {"title": "Wareneingang prüfen", "anchor": "liefertermin", "offset_days": 0, "bucket": "Beschaffung"},
        {"title": "Montage / Installation", "anchor": "liefertermin", "offset_days": 3, "bucket": "Ausführung"},
        {"title": "Inbetriebnahme", "anchor": "liefertermin", "offset_days": 10, "bucket": "Ausführung"},
        {"title": "Abnahme mit Abnahmeprotokoll", "anchor": "liefertermin", "offset_days": 14, "bucket": "Abschluss"},
        {"title": "Abschlussbericht (ASB) & Rechnung", "anchor": "liefertermin", "offset_days": 18, "bucket": "Abschluss"},
    ],
}


def _row(r: sqlite3.Row | None) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    for k in list(d):
        if k in JSON_COLS and isinstance(d[k], str):
            try:
                d[k] = json.loads(d[k])
            except ValueError:
                pass
    return d


class Store:
    def __init__(self, path: str, secret_key: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self.crypto = Crypto(secret_key)
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL") if path != ":memory:" else None
            self._db.executescript(SCHEMA)

    # ------------------------------------------------------------ Basis
    def q(self, sql: str, args: tuple | list = ()) -> list[dict]:
        with self._lock:
            return [_row(r) for r in self._db.execute(sql, args).fetchall()]

    def one(self, sql: str, args: tuple | list = ()) -> dict | None:
        with self._lock:
            return _row(self._db.execute(sql, args).fetchone())

    def x(self, sql: str, args: tuple | list = ()) -> int:
        with self._lock:
            cur = self._db.execute(sql, args)
            return cur.lastrowid if sql.lstrip().upper().startswith("INSERT") else cur.rowcount

    @staticmethod
    def _val(v: Any) -> Any:
        return json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v

    @staticmethod
    def _ident(*names: str) -> None:
        """Tabellen-/Spaltennamen stammen ausschließlich aus dem Code; zusätzlich hart geprüft."""
        for n in names:
            if n not in TABLES and not IDENT.fullmatch(n):
                raise ValueError(f"Ungültiger Bezeichner: {n!r}")

    def insert(self, table: str, data: dict) -> int:
        cols = list(data)
        if table not in TABLES:
            raise ValueError(f"Unbekannte Tabelle: {table!r}")
        self._ident(*cols)
        return self.x(f"INSERT INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",  # nosec B608
                      [self._val(data[c]) for c in cols])

    def update(self, table: str, where: dict, data: dict) -> int:
        if not data:
            return 0
        if table not in TABLES:
            raise ValueError(f"Unbekannte Tabelle: {table!r}")
        self._ident(*data, *where)
        sets = ",".join(f"{c}=?" for c in data)
        cond = " AND ".join(f"{c}=?" for c in where)
        return self.x(f"UPDATE {table} SET {sets} WHERE {cond}",  # nosec B608
                      [self._val(v) for v in data.values()] + list(where.values()))

    # ------------------------------------------------------------ Einstellungen
    def setting(self, key: str):
        r = self.one("SELECT value FROM settings WHERE key=?", (key,))
        return r["value"] if r else DEFAULT_SETTINGS.get(key)

    def all_settings(self) -> dict:
        s = dict(DEFAULT_SETTINGS)
        for r in self.q("SELECT key, value FROM settings"):
            s[r["key"]] = r["value"]
        return s

    def set_setting(self, key: str, value) -> None:
        self.x("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, json.dumps(value, ensure_ascii=False)))

    # ------------------------------------------------------------ Benutzer
    def user(self, uid: int) -> dict | None:
        return self.one("SELECT * FROM users WHERE id=?", (uid,))

    def user_by_name(self, name: str) -> dict | None:
        return self.one("SELECT * FROM users WHERE username=?", (name,))

    @staticmethod
    def public_user(u: dict) -> dict:
        return {k: u[k] for k in ("id", "username", "display_name", "email", "roles", "capacity_hours_week",
                                  "active", "must_change_pw", "last_login")} | {"totp": bool(u.get("totp_enc"))}

    # ------------------------------------------------------------ Projekte
    def project(self, pid: int) -> dict | None:
        return self.one("SELECT * FROM projects WHERE id=?", (pid,))

    def steps(self, pid: int) -> dict[str, dict]:
        return {s["key"]: s for s in self.q("SELECT * FROM steps WHERE project_id=?", (pid,))}

    def set_step(self, pid: int, key: str, **fields) -> None:
        fields["updated_at"] = time.time()
        if not self.one("SELECT 1 FROM steps WHERE project_id=? AND key=?", (pid, key)):
            self.insert("steps", {"project_id": pid, "key": key, **fields})
        else:
            self.update("steps", {"project_id": pid, "key": key}, fields)

    def step_data(self, pid: int, key: str) -> dict:
        r = self.one("SELECT data FROM steps WHERE project_id=? AND key=?", (pid, key))
        return r["data"] if r else {}

    def merge_step_data(self, pid: int, key: str, data: dict) -> dict:
        cur = self.step_data(pid, key)
        cur.update(data)
        self.set_step(pid, key, data=cur)
        return cur

    def merge_project_data(self, pid: int, data: dict) -> None:
        p = self.project(pid)
        cur = p["data"]
        cur.update(data)
        self.update("projects", {"id": pid}, {"data": cur, "updated_at": time.time()})

    # ------------------------------------------------------------ Listen
    def lists(self, pid: int, kind: str | None = None) -> list[dict]:
        if kind:
            return self.q("SELECT * FROM lists WHERE project_id=? AND kind=? ORDER BY id", (pid, kind))
        return self.q("SELECT * FROM lists WHERE project_id=? ORDER BY id", (pid,))

    def latest_list(self, pid: int, kind: str) -> dict | None:
        return self.one("SELECT * FROM lists WHERE project_id=? AND kind=? ORDER BY version DESC, id DESC LIMIT 1",
                        (pid, kind))

    def get_list(self, lid: int) -> dict | None:
        return self.one("SELECT * FROM lists WHERE id=?", (lid,))

    # ------------------------------------------------------------ Benachrichtigungen
    def notify(self, text: str, project_id: int | None = None, user_id: int | None = None,
               level: str = "info", dedup: str | None = None) -> bool:
        try:
            self.insert("notifications", {"project_id": project_id, "user_id": user_id, "level": level,
                                          "text": text, "dedup": dedup, "created_at": time.time()})
            return True
        except sqlite3.IntegrityError:
            return False  # bereits gemeldet

    # ------------------------------------------------------------ Integrationen
    def integration(self, name: str) -> dict:
        r = self.one("SELECT * FROM integrations WHERE name=?", (name,))
        if not r:
            return {"name": name, "enabled": 0, "mode": "simulation", "config": {}, "secret": ""}
        r["secret"] = self.crypto.dec(r.pop("secret_enc"))
        return r

    def save_integration(self, name: str, enabled: bool, mode: str, config: dict, secret: str | None) -> None:
        cur = self.one("SELECT secret_enc FROM integrations WHERE name=?", (name,))
        secret_enc = cur["secret_enc"] if cur and secret is None else self.crypto.enc(secret or "")
        self.x("INSERT INTO integrations(name, enabled, mode, config, secret_enc, updated_at) VALUES(?,?,?,?,?,?) "
               "ON CONFLICT(name) DO UPDATE SET enabled=excluded.enabled, mode=excluded.mode, "
               "config=excluded.config, secret_enc=excluded.secret_enc, updated_at=excluded.updated_at",
               (name, int(enabled), mode, json.dumps(config), secret_enc, time.time()))

    # ------------------------------------------------------------ Audit (manipulationssichere Kette)
    def audit(self, actor: str, action: str, project_id: int | None = None, **detail) -> None:
        with self._lock:
            last = self._db.execute("SELECT hash FROM audit ORDER BY id DESC LIMIT 1").fetchone()
            prev = last["hash"] if last else "0" * 64
            ts = time.time()
            h = audit_hash(prev, ts, actor, action, project_id, detail)
            self._db.execute("INSERT INTO audit(ts, actor, action, project_id, detail, prev_hash, hash) "
                             "VALUES (?,?,?,?,?,?,?)",
                             (ts, actor, action, project_id, json.dumps(detail, ensure_ascii=False, default=str),
                              prev, h))

    def verify_audit(self) -> dict:
        prev = "0" * 64
        n = 0
        for r in self.q("SELECT * FROM audit ORDER BY id"):
            n += 1
            calc = audit_hash(prev, r["ts"], r["actor"], r["action"], r["project_id"], r["detail"])
            if r["prev_hash"] != prev or r["hash"] != calc:
                return {"ok": False, "entries": n, "broken_at": r["id"]}
            prev = r["hash"]
        return {"ok": True, "entries": n, "head": prev}
