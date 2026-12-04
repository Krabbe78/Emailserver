"""Konfiguration: Konten aus YAML, Einstellungen aus Umgebungsvariablen.

Passwörter stehen NIE in der YAML-Datei, sondern werden über `password_env`
aus Umgebungsvariablen gelesen.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

# Voreinstellungen gängiger Anbieter (Host, Port, Verschlüsselung).
PROVIDERS: dict[str, dict] = {
    "icloud": {
        "imap_host": "imap.mail.me.com", "imap_port": 993,
        "smtp_host": "smtp.mail.me.com", "smtp_port": 587, "smtp_security": "starttls",
        "save_sent": True,
    },
    "gmail": {
        "imap_host": "imap.gmail.com", "imap_port": 993,
        "smtp_host": "smtp.gmail.com", "smtp_port": 465, "smtp_security": "ssl",
        "save_sent": False,  # Gmail legt gesendete Mails selbst ab
    },
    "gmx": {
        "imap_host": "imap.gmx.net", "imap_port": 993,
        "smtp_host": "mail.gmx.net", "smtp_port": 587, "smtp_security": "starttls",
        "save_sent": True,
    },
    "webde": {
        "imap_host": "imap.web.de", "imap_port": 993,
        "smtp_host": "smtp.web.de", "smtp_port": 587, "smtp_security": "starttls",
        "save_sent": True,
    },
    "tonline": {
        "imap_host": "secureimap.t-online.de", "imap_port": 993,
        "smtp_host": "securesmtp.t-online.de", "smtp_port": 465, "smtp_security": "ssl",
        "save_sent": True,
    },
    "ionos": {
        "imap_host": "imap.ionos.de", "imap_port": 993,
        "smtp_host": "smtp.ionos.de", "smtp_port": 465, "smtp_security": "ssl",
        "save_sent": True,
    },
    "posteo": {
        "imap_host": "posteo.de", "imap_port": 993,
        "smtp_host": "posteo.de", "smtp_port": 587, "smtp_security": "starttls",
        "save_sent": True,
    },
}

ACCOUNT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")


@dataclass
class Account:
    id: str
    email: str
    name: str = ""
    username: str = ""
    password_env: str = ""
    imap_host: str = ""
    imap_port: int = 993
    imap_ssl: bool = True
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_security: str = "starttls"  # ssl | starttls | none
    smtp_auth: bool = True
    save_sent: bool = True
    sent_folder: str | None = None
    trash_folder: str | None = None
    aliases: list[str] = field(default_factory=list)
    provider: str = ""
    secret: str = field(default="", repr=False)   # Passwort aus der Weboberfläche (verschlüsselt gespeichert)
    source: str = "file"                          # file | web

    @property
    def password(self) -> str:
        if self.secret:
            return self.secret
        value = os.environ.get(self.password_env, "")
        if not value:
            raise RuntimeError(
                f"Passwort für Konto '{self.id}' fehlt (Umgebungsvariable {self.password_env})"
            )
        return value

    @property
    def addresses(self) -> list[str]:
        return [self.email.lower()] + [a.lower() for a in self.aliases]

    def public(self) -> dict:
        return {
            "id": self.id,
            "email": self.email,
            "name": self.name,
            "aliases": list(self.aliases),
        }

    def admin_view(self) -> dict:
        d = {k: getattr(self, k) for k in Account.__dataclass_fields__ if k != "secret"}
        d["has_password"] = bool(self.secret or os.environ.get(self.password_env))
        return d


@dataclass
class Settings:
    admin_token: str
    db_path: str
    accounts_file: str
    allow_registration: bool = True
    max_pending_registrations: int = 20
    notify_webhook_url: str = ""
    public_url: str = ""
    secret_key: str = ""


def build_account(raw: dict, secret: str = "", source: str = "file") -> Account:
    """Kontoeintrag prüfen und mit Anbieter-Voreinstellungen ergänzen."""
    provider = raw.pop("provider", None) or ""
    merged: dict = {}
    if provider:
        if provider not in PROVIDERS:
            raise ValueError(f"Unbekannter Anbieter '{provider}'. Bekannt: {', '.join(PROVIDERS)}")
        merged.update(PROVIDERS[provider])
    merged.update({k: v for k, v in raw.items() if v not in (None, "")})
    acc_id = str(merged.get("id", "")).strip()
    if not ACCOUNT_ID_RE.match(acc_id):
        raise ValueError(f"Ungültige Konto-ID '{acc_id}' (erlaubt: a-z, 0-9, _ und -)")
    if not merged.get("email") or "@" not in str(merged["email"]):
        raise ValueError(f"Konto '{acc_id}': gültige 'email' fehlt")
    merged.setdefault("username", merged["email"])
    merged.setdefault("password_env", f"MAILHUB_PW_{acc_id.upper().replace('-', '_')}")
    if not merged.get("imap_host") or not merged.get("smtp_host"):
        raise ValueError(f"Konto '{acc_id}': imap_host/smtp_host fehlen (oder 'provider' angeben)")
    if merged.get("smtp_security", "starttls") not in ("ssl", "starttls", "none"):
        raise ValueError(f"Konto '{acc_id}': smtp_security muss ssl, starttls oder none sein")
    known = set(Account.__dataclass_fields__) - {"secret", "source", "provider"}
    unknown = set(merged) - known
    if unknown:
        raise ValueError(f"Konto '{acc_id}': unbekannte Felder {sorted(unknown)}")
    merged["aliases"] = [str(a).strip() for a in merged.get("aliases") or [] if str(a).strip()]
    return Account(**merged, provider=provider, secret=secret, source=source)


def load_accounts(path: str, inline_yaml: str | None = None) -> dict[str, Account]:
    """Konten laden – aus inline_yaml (z. B. Cloud-Secret MAILHUB_ACCOUNTS_YAML) oder Datei."""
    if inline_yaml:
        text = inline_yaml
    else:
        p = Path(path)
        if not p.exists():
            return {}
        text = p.read_text(encoding="utf-8")
    data = yaml.safe_load(text) or {}
    accounts: dict[str, Account] = {}
    for raw in data.get("accounts", []) or []:
        acc = build_account(dict(raw))
        if acc.id in accounts:
            raise ValueError(f"Konto-ID '{acc.id}' ist doppelt vergeben")
        accounts[acc.id] = acc
    return accounts


def load_settings() -> Settings:
    token = os.environ.get("MAILHUB_ADMIN_TOKEN", "")
    if len(token) < 24:
        raise RuntimeError(
            "MAILHUB_ADMIN_TOKEN muss gesetzt sein (mind. 24 Zeichen). "
            "Erzeugen z. B. mit: python -c 'import secrets; print(secrets.token_urlsafe(32))'"
        )
    return Settings(
        admin_token=token,
        db_path=os.environ.get("MAILHUB_DB", "data/mailhub.sqlite3"),
        accounts_file=os.environ.get("MAILHUB_ACCOUNTS", "config/accounts.yaml"),
        allow_registration=os.environ.get("MAILHUB_ALLOW_REGISTRATION", "true").lower() in ("1", "true", "yes"),
        max_pending_registrations=int(os.environ.get("MAILHUB_MAX_PENDING_REGISTRATIONS", "20")),
        notify_webhook_url=os.environ.get("MAILHUB_NOTIFY_WEBHOOK", ""),
        public_url=os.environ.get("MAILHUB_PUBLIC_URL", "").rstrip("/"),
        secret_key=os.environ.get("MAILHUB_SECRET_KEY", "") or token,
    )
