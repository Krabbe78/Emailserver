"""Sicherheitsbausteine: Passwort-Hashing, TOTP (2FA), Verschlüsselung, Rollen & Rechte, Audit-Kette.

Orientierung: ISO/IEC 27001:2022 Anhang A (5.15 Zugriffssteuerung, 5.17 Authentisierung,
8.5 sichere Authentisierung, 8.15 Protokollierung, 8.24 Kryptographie) und
Cyber Resilience Act Anhang I (sichere Voreinstellungen, Schutz vor unbefugtem Zugriff,
Vertraulichkeit/Integrität der Daten, Protokollierung sicherheitsrelevanter Ereignisse).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import struct
import time

from cryptography.fernet import Fernet, InvalidToken

# --------------------------------------------------------------------------- Rollen
ROLES = {
    "admin": "Administration (Benutzer, Schnittstellen, Sicherheit)",
    "vertrieb": "Vertrieb / Angebotserstellung",
    "projektleiter": "Projektleitung",
    "einkauf": "Einkauf / Bestellwesen",
    "controlling": "Projektcontrolling",
    "orderhandling": "Orderhandling / Fakturierung",
    "service": "Service / Inbetriebnahme",
    "leser": "Nur lesen",
}

# Recht -> Rollen (Least Privilege; admin bekommt fachliche Rechte NICHT automatisch,
# außer 'admin.*'. Fachliche Arbeit braucht eine Fachrolle – Funktionstrennung).
PERMISSIONS: dict[str, set[str]] = {
    "project.read": {"admin", "vertrieb", "projektleiter", "einkauf", "controlling", "orderhandling", "service", "leser"},
    "project.create": {"vertrieb", "projektleiter"},
    "phase.angebot": {"vertrieb", "projektleiter"},
    "phase.auftragseingang": {"vertrieb", "projektleiter", "orderhandling"},
    "phase.auftragsabwicklung": {"projektleiter"},
    "phase.einkauf": {"einkauf", "projektleiter"},
    "phase.controlling": {"projektleiter", "controlling"},
    "phase.rechnung": {"projektleiter", "orderhandling"},
    "time.book": {"projektleiter", "service", "controlling"},
    "invoice.approve": {"projektleiter", "einkauf", "controlling"},
    "pl.assign": {"vertrieb", "projektleiter", "controlling"},
    "outbox.approve": {"projektleiter", "vertrieb", "orderhandling"},
    "ai.use": {"vertrieb", "projektleiter", "controlling"},
    "admin.users": {"admin"},
    "admin.integrations": {"admin"},
    "admin.settings": {"admin"},
    "admin.audit": {"admin", "controlling"},
}


def has_perm(roles: list[str] | set[str], perm: str) -> bool:
    return bool(set(roles) & PERMISSIONS.get(perm, set()))


# --------------------------------------------------------------------------- Passwörter
PW_MIN = 12


def password_problems(pw: str, username: str = "") -> list[str]:
    probs = []
    if len(pw) < PW_MIN:
        probs.append(f"mindestens {PW_MIN} Zeichen")
    classes = sum(bool(re.search(p, pw)) for p in (r"[a-z]", r"[A-Z]", r"\d", r"[^A-Za-z0-9]"))
    if classes < 3:
        probs.append("mindestens drei Zeichenarten (klein, groß, Ziffer, Sonderzeichen)")
    if username and username.lower() in pw.lower():
        probs.append("darf den Benutzernamen nicht enthalten")
    if pw.lower() in {"passwort12345", "password1234", "projekthub123"}:
        probs.append("zu einfach")
    return probs


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    n, r, p = 2 ** 14, 8, 1
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, dk = stored.split("$")
        if algo != "scrypt":
            return False
        calc = hashlib.scrypt(pw.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                              dklen=len(base64.b64decode(dk)))
        return hmac.compare_digest(calc, base64.b64decode(dk))
    except (ValueError, TypeError):
        return False


DUMMY_HASH = hash_password(secrets.token_urlsafe(16))  # gegen Benutzernamen-Enumeration per Timing


# --------------------------------------------------------------------------- Tokens
def new_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# --------------------------------------------------------------------------- TOTP (RFC 6238)
def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def totp(secret: str, at: float | None = None, step: int = 30, digits: int = 6) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    counter = int((at if at is not None else time.time()) // step)
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    o = mac[-1] & 0x0F
    code = (struct.unpack(">I", mac[o:o + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def verify_totp(secret: str, code: str, window: int = 1) -> bool:
    code = (code or "").strip().replace(" ", "")
    now = time.time()
    return any(hmac.compare_digest(totp(secret, now + i * 30), code) for i in range(-window, window + 1))


def totp_uri(secret: str, username: str, issuer: str = "ProjektHub") -> str:
    return f"otpauth://totp/{issuer}:{username}?secret={secret}&issuer={issuer}&digits=6&period=30"


# --------------------------------------------------------------------------- Verschlüsselung
class Crypto:
    def __init__(self, secret_key: str):
        digest = hashlib.sha256(b"projekthub-secrets:" + secret_key.encode()).digest()
        self._f = Fernet(base64.urlsafe_b64encode(digest))

    def enc(self, value: str) -> str:
        return self._f.encrypt(value.encode()).decode() if value else ""

    def dec(self, value: str) -> str:
        if not value:
            return ""
        try:
            return self._f.decrypt(value.encode()).decode()
        except InvalidToken:
            return ""


# --------------------------------------------------------------------------- Audit-Hashkette
def audit_hash(prev: str, ts: float, actor: str, action: str, project_id, detail: dict) -> str:
    payload = json.dumps([prev, round(ts, 6), actor, action, project_id, detail],
                         sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


# --------------------------------------------------------------------------- Sicherheits-Header
SECURITY_HEADERS = {
    "Content-Security-Policy": ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                                "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; "
                                "object-src 'none'"),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cache-Control": "no-store",
}
