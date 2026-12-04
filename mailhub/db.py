"""SQLite-Speicher für Bots (API-Schlüssel), Postausgang (Freigaben) und Audit-Log."""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import sqlite3
import threading
import time
from pathlib import Path

VALID_SCOPES = {"read", "manage", "delete_permanent", "draft"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS bots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    contact TEXT NOT NULL DEFAULT '',
    key_prefix TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'pending',      -- pending | active | revoked | rejected
    requested_scopes TEXT NOT NULL DEFAULT '[]',
    requested_accounts TEXT NOT NULL DEFAULT '[]',
    scopes TEXT NOT NULL DEFAULT '[]',
    accounts TEXT NOT NULL DEFAULT '[]',          -- Konto-IDs oder ["*"]
    created_at REAL NOT NULL,
    approved_at REAL,
    last_used_at REAL
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    from_addr TEXT NOT NULL,
    to_addrs TEXT NOT NULL,
    cc_addrs TEXT NOT NULL DEFAULT '[]',
    bcc_addrs TEXT NOT NULL DEFAULT '[]',
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    in_reply_to TEXT,
    references_hdr TEXT,
    reply_folder TEXT,
    reply_uid INTEGER,
    status TEXT NOT NULL DEFAULT 'pending',      -- pending | sending | sent | rejected | failed | cancelled
    created_by TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    error TEXT,
    created_at REAL NOT NULL,
    decided_at REAL,
    sent_at REAL,
    message_id TEXT
);
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    config TEXT NOT NULL,
    password_enc TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    account_id TEXT,
    details TEXT NOT NULL DEFAULT '{}'
);
"""


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


class Store:
    def __init__(self, path: str, secret_key: str = ""):
        self._fernet = None
        if secret_key:
            from cryptography.fernet import Fernet
            digest = hashlib.sha256(b"mailhub-account-passwords:" + secret_key.encode()).digest()
            self._fernet = Fernet(base64.urlsafe_b64encode(digest))
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        self._lock = threading.Lock()

    def _exec(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    # ---------------------------------------------------------------- Bots
    def create_bot(self, name: str, description: str, contact: str,
                   requested_scopes: list[str], requested_accounts: list[str]) -> tuple[dict, str]:
        key = "mh_" + secrets.token_urlsafe(32)
        cur = self._exec(
            "INSERT INTO bots (name, description, contact, key_prefix, key_hash, requested_scopes,"
            " requested_accounts, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (name, description, contact, key[:10], hash_key(key),
             json.dumps(requested_scopes), json.dumps(requested_accounts), time.time()),
        )
        return self.get_bot(cur.lastrowid), key

    def get_bot(self, bot_id: int) -> dict | None:
        row = self._exec("SELECT * FROM bots WHERE id=?", (bot_id,)).fetchone()
        return _bot(row) if row else None

    def bot_by_key(self, key: str) -> dict | None:
        row = self._exec("SELECT * FROM bots WHERE key_hash=?", (hash_key(key),)).fetchone()
        if not row:
            return None
        self._exec("UPDATE bots SET last_used_at=? WHERE id=?", (time.time(), row["id"]))
        return _bot(row)

    def list_bots(self) -> list[dict]:
        return [_bot(r) for r in self._exec("SELECT * FROM bots ORDER BY id DESC").fetchall()]

    def count_pending_bots(self) -> int:
        return self._exec("SELECT COUNT(*) FROM bots WHERE status='pending'").fetchone()[0]

    def set_bot_status(self, bot_id: int, status: str, scopes: list[str] | None = None,
                       accounts: list[str] | None = None) -> dict | None:
        if scopes is not None or accounts is not None:
            self._exec(
                "UPDATE bots SET status=?, scopes=?, accounts=?, approved_at=? WHERE id=?",
                (status, json.dumps(scopes or []), json.dumps(accounts or []), time.time(), bot_id),
            )
        else:
            self._exec("UPDATE bots SET status=? WHERE id=?", (status, bot_id))
        return self.get_bot(bot_id)

    def rotate_bot_key(self, bot_id: int) -> str:
        key = "mh_" + secrets.token_urlsafe(32)
        self._exec("UPDATE bots SET key_prefix=?, key_hash=? WHERE id=?", (key[:10], hash_key(key), bot_id))
        return key

    # -------------------------------------------------------------- Outbox
    def add_outbox(self, item: dict) -> dict:
        cur = self._exec(
            "INSERT INTO outbox (account_id, from_addr, to_addrs, cc_addrs, bcc_addrs, subject, body,"
            " in_reply_to, references_hdr, reply_folder, reply_uid, created_by, note, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (item["account_id"], item["from_addr"], json.dumps(item["to"]), json.dumps(item.get("cc", [])),
             json.dumps(item.get("bcc", [])), item["subject"], item["body"], item.get("in_reply_to"),
             item.get("references"), item.get("reply_folder"), item.get("reply_uid"),
             item["created_by"], item.get("note", ""), time.time()),
        )
        return self.get_outbox(cur.lastrowid)

    def get_outbox(self, item_id: int) -> dict | None:
        row = self._exec("SELECT * FROM outbox WHERE id=?", (item_id,)).fetchone()
        return _outbox(row) if row else None

    def list_outbox(self, status: str | None = None, created_by: str | None = None,
                    limit: int = 100) -> list[dict]:
        sql, params = "SELECT * FROM outbox WHERE 1=1", []
        if status:
            sql += " AND status=?"
            params.append(status)
        if created_by:
            sql += " AND created_by=?"
            params.append(created_by)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        return [_outbox(r) for r in self._exec(sql, tuple(params)).fetchall()]

    def update_outbox_content(self, item_id: int, fields: dict) -> bool:
        """Ändert Inhalt nur, solange der Eintrag noch auf Freigabe wartet."""
        allowed = {"to": "to_addrs", "cc": "cc_addrs", "bcc": "bcc_addrs", "subject": "subject",
                   "body": "body", "from_addr": "from_addr"}
        sets, params = [], []
        for k, col in allowed.items():
            if k in fields and fields[k] is not None:
                v = fields[k]
                sets.append(f"{col}=?")
                params.append(json.dumps(v) if isinstance(v, list) else v)
        if not sets:
            return True
        params.append(item_id)
        cur = self._exec(f"UPDATE outbox SET {', '.join(sets)} WHERE id=? AND status='pending'", tuple(params))
        return cur.rowcount == 1

    def transition_outbox(self, item_id: int, from_status: str, to_status: str, **extra) -> bool:
        """Atomarer Statuswechsel – verhindert doppeltes Versenden."""
        sets, params = ["status=?"], [to_status]
        for k, v in extra.items():
            sets.append(f"{k}=?")
            params.append(v)
        params += [item_id, from_status]
        cur = self._exec(f"UPDATE outbox SET {', '.join(sets)} WHERE id=? AND status=?", tuple(params))
        return cur.rowcount == 1

    # ------------------------------------------------------------- Konten
    def save_account(self, acc_id: str, config: dict, password: str | None) -> None:
        """Speichert ein in der Weboberfläche angelegtes Konto. password=None → altes behalten."""
        if password is not None and not self._fernet:
            raise RuntimeError("Kein Schlüssel zum Verschlüsseln von Passwörtern konfiguriert")
        enc = self._fernet.encrypt(password.encode()).decode() if password else None
        with self._lock:
            row = self._conn.execute("SELECT password_enc FROM accounts WHERE id=?", (acc_id,)).fetchone()
            if enc is None:
                enc = row["password_enc"] if row else ""
            self._conn.execute(
                "INSERT INTO accounts (id, config, password_enc, updated_at) VALUES (?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET config=excluded.config, password_enc=excluded.password_enc,"
                " updated_at=excluded.updated_at",
                (acc_id, json.dumps(config), enc, time.time()))

    def load_accounts(self) -> list[tuple[dict, str]]:
        """[(config, klartext-passwort)] – Passwort leer, falls nicht entschlüsselbar."""
        out = []
        for r in self._exec("SELECT * FROM accounts ORDER BY id").fetchall():
            pw = ""
            if r["password_enc"] and self._fernet:
                try:
                    pw = self._fernet.decrypt(r["password_enc"].encode()).decode()
                except Exception:
                    pw = ""  # Schlüssel geändert → Passwort muss neu eingegeben werden
            out.append((json.loads(r["config"]), pw))
        return out

    def delete_account(self, acc_id: str) -> bool:
        return self._exec("DELETE FROM accounts WHERE id=?", (acc_id,)).rowcount == 1

    # --------------------------------------------------------------- Audit
    def audit(self, actor: str, action: str, account_id: str | None = None, **details) -> None:
        self._exec(
            "INSERT INTO audit (ts, actor, action, account_id, details) VALUES (?,?,?,?,?)",
            (time.time(), actor, action, account_id, json.dumps(details, ensure_ascii=False, default=str)),
        )

    def list_audit(self, limit: int = 200) -> list[dict]:
        rows = self._exec("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{**dict(r), "details": json.loads(r["details"])} for r in rows]


def _bot(row: sqlite3.Row) -> dict:
    d = dict(row)
    for k in ("requested_scopes", "requested_accounts", "scopes", "accounts"):
        d[k] = json.loads(d[k])
    d.pop("key_hash", None)
    return d


def _outbox(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["to"] = json.loads(d.pop("to_addrs"))
    d["cc"] = json.loads(d.pop("cc_addrs"))
    d["bcc"] = json.loads(d.pop("bcc_addrs"))
    d["references"] = d.pop("references_hdr")
    return d
