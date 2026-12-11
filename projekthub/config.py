"""Einstellungen des ProjektHub (ausschließlich über Umgebungsvariablen, sichere Voreinstellungen)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "ja", "on"}


def _list(name: str, default: str = "") -> list[str]:
    return [x.strip().lower() for x in os.environ.get(name, default).split(",") if x.strip()]


@dataclass
class Settings:
    db_path: str = "data/projekthub.sqlite3"
    secret_key: str = ""                      # Pflicht: verschlüsselt Integrations-Secrets & TOTP
    bootstrap_admin_password: str = ""        # nur für den allerersten Start
    session_idle_minutes: int = 30
    session_max_hours: int = 10
    max_failed_logins: int = 5
    lockout_minutes: int = 15
    require_2fa_roles: list[str] = field(default_factory=lambda: ["admin"])
    outbound_allowlist: list[str] = field(default_factory=list)  # Hosts für Schnittstellen/KI
    allow_insecure_http: bool = False         # nur für Tests/Entwicklung
    secure_cookies: bool = True
    scheduler_interval_seconds: int = 300     # 0 = kein interner Scheduler
    base_url: str = ""


def load_settings() -> Settings:
    key = os.environ.get("PROJEKTHUB_SECRET_KEY", "")
    if len(key) < 32:
        raise SystemExit("PROJEKTHUB_SECRET_KEY fehlt oder ist kürzer als 32 Zeichen.")
    return Settings(
        db_path=os.environ.get("PROJEKTHUB_DB", "data/projekthub.sqlite3"),
        secret_key=key,
        bootstrap_admin_password=os.environ.get("PROJEKTHUB_BOOTSTRAP_ADMIN_PASSWORD", ""),
        session_idle_minutes=int(os.environ.get("PROJEKTHUB_SESSION_IDLE_MINUTES", "30")),
        session_max_hours=int(os.environ.get("PROJEKTHUB_SESSION_MAX_HOURS", "10")),
        max_failed_logins=int(os.environ.get("PROJEKTHUB_MAX_FAILED_LOGINS", "5")),
        lockout_minutes=int(os.environ.get("PROJEKTHUB_LOCKOUT_MINUTES", "15")),
        require_2fa_roles=_list("PROJEKTHUB_REQUIRE_2FA_ROLES", "admin"),
        outbound_allowlist=_list("PROJEKTHUB_OUTBOUND_ALLOWLIST"),
        allow_insecure_http=_bool("PROJEKTHUB_ALLOW_INSECURE_HTTP", False),
        secure_cookies=_bool("PROJEKTHUB_SECURE_COOKIES", True),
        scheduler_interval_seconds=int(os.environ.get("PROJEKTHUB_SCHEDULER_SECONDS", "300")),
        base_url=os.environ.get("PROJEKTHUB_BASE_URL", ""),
    )
