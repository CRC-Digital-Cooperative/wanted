"""Family login: PIN hashing, sessions, and a simple failed-PIN rate limit.

Never log PINs, tokens, or passwords.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import threading
import time
from typing import Optional

from .logutil import log_warning

PIN_RE = re.compile(r"^\d{4,6}$")
PBKDF2_ITERATIONS = 120_000
SESSION_MAX_AGE = 180 * 24 * 3600  # 180 days: family members stay signed in on their phones
FAIL_LIMIT = 5
FAIL_WINDOW = 60  # seconds

_lock = threading.Lock()
_failures = {}  # (ip, name) -> [timestamps]


def valid_pin(pin: str, required: bool = False) -> bool:
    pin = str(pin or "")
    if not pin:
        return not required
    return bool(PIN_RE.fullmatch(pin))


def hash_pin(pin: str) -> str:
    pin = str(pin or "")
    if not pin:
        return ""
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_pin(pin: str, stored: Optional[str]) -> bool:
    pin = str(pin or "")
    stored = stored or ""
    if not stored:
        return pin == ""
    if not stored.startswith("pbkdf2_sha256$"):
        return False
    try:
        _kind, iter_s, salt_hex, hash_hex = stored.split("$", 3)
        iterations = int(iter_s)
        salt = bytes.fromhex(salt_hex)
    except (ValueError, TypeError):
        return False
    dk = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(dk.hex(), hash_hex)


def sign_session(user_id: int, secret: bytes, now: Optional[float] = None) -> str:
    ts = int(now if now is not None else time.time())
    payload = f"{int(user_id)}:{ts}"
    sig = hmac.new(secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return payload + "." + sig


def read_session(token: str, secret: bytes, now: Optional[float] = None) -> Optional[int]:
    if not token or "." not in token:
        return None
    payload, sig = token.rsplit(".", 1)
    expect = hmac.new(secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expect, sig):
        return None
    try:
        uid_s, ts_s = payload.split(":", 1)
        uid = int(uid_s)
        ts = int(ts_s)
    except (ValueError, TypeError):
        return None
    age = (now if now is not None else time.time()) - ts
    if age < 0 or age > SESSION_MAX_AGE:
        return None
    return uid


def session_cookie(token: str, clear: bool = False) -> str:
    if clear:
        return "wanted_session=; HttpOnly; Path=/; SameSite=Lax; Max-Age=0"
    return (
        f"wanted_session={token}; HttpOnly; Path=/; SameSite=Lax; "
        f"Max-Age={SESSION_MAX_AGE}"
    )


def parse_session_cookie(cookie_header: str) -> str:
    for part in (cookie_header or "").split(";"):
        part = part.strip()
        if part.startswith("wanted_session="):
            return part.split("=", 1)[1].strip()
    return ""


def _fail_key(ip: str, name: str) -> tuple:
    return ((ip or "").strip(), (name or "").strip().lower())


IP_FAIL_LIMIT = 20


def pin_is_limited(ip: str, name: str) -> bool:
    """True when this name (from this address) or this address overall failed too often."""
    now = time.time()
    with _lock:
        out = False
        for key, limit in ((_fail_key(ip, name), FAIL_LIMIT), (_fail_key(ip, "*"), IP_FAIL_LIMIT)):
            stamps = [t for t in _failures.get(key, []) if now - t < FAIL_WINDOW]
            _failures[key] = stamps
            if len(stamps) >= limit:
                out = True
        return out


def record_pin_failure(ip: str, name: str) -> None:
    now = time.time()
    with _lock:
        hit = False
        for key, limit in ((_fail_key(ip, name), FAIL_LIMIT), (_fail_key(ip, "*"), IP_FAIL_LIMIT)):
            stamps = [t for t in _failures.get(key, []) if now - t < FAIL_WINDOW]
            stamps.append(now)
            _failures[key] = stamps
            hit = hit or len(stamps) >= limit
        if hit:
            log_warning("Too many failed PIN attempts for a family login (rate limited).")


def clear_pin_failures(ip: str, name: str) -> None:
    key = _fail_key(ip, name)
    with _lock:
        _failures.pop(key, None)


def client_ip(headers, client_addr) -> str:
    # Bind is LAN-only by default; do not trust forwarded-for from the public internet.
    return (client_addr[0] if client_addr else "") or ""
