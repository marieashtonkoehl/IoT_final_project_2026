"""Login for the web page (issue #60): one shared login for operators and partners.

- The username and a password HASH are in .env (OPERATOR_USERNAME,
  OPERATOR_PASSWORD_HASH). Never the plain password. Make the hash with
  scripts/hash_password.py. On the Pi they are already set and the password
  was shared privately within the team: don't make a new one there (it
  would change the password for everyone).
- POST /login checks them and starts a session: a random token, kept in
  memory here, and sent to the browser as the cookie `session`.
- Endpoints that need a login use the FastAPI dependency `require_login`.
- The device endpoints (POST /presses, /readings) use `require_local_device`
  instead: only programs on the Pi itself may call them.

Sessions live only in memory (a dict), so they are lost when the back end
restarts: everyone has to log in again. Fine for the MVP (one station, a few
users). They also end after SESSION_SECONDS (8 h).

Password hash format (one line, safe to keep in .env):
    pbkdf2_sha256$<iterations>$<salt hex>$<hash hex>
PBKDF2 with SHA-256 from Python's standard library (hashlib), with a random
salt per hash, so two equal passwords never give the same hash.
"""

import hashlib
import hmac
import ipaddress
import logging
import secrets
import threading
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional

from fastapi import Cookie, HTTPException, Request, Response, status

from app.config import settings

log = logging.getLogger(__name__)

# OWASP advice for PBKDF2-SHA256: at least 600000 rounds. Makes every guess
# slow (a fraction of a second each), so trying many passwords takes long.
ITERATIONS = 600_000
SALT_BYTES = 16
ALGORITHM = "pbkdf2_sha256"

COOKIE_NAME = "session"
SESSION_SECONDS = 8 * 3600  # one working day; then log in again


def now_utc() -> datetime:
    """Server clock. A function so the tests can replace it (conftest `clock`)."""
    return datetime.now(timezone.utc)



# Password hashing


def hash_password(plain: str, iterations: int = ITERATIONS) -> str:
    """Hash a password for .env: "pbkdf2_sha256$<iterations>$<salt hex>$<hash hex>".

    `iterations` can be lowered only in the tests (speed). The number is
    stored in the hash, so verify_password always uses the right one.
    """
    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt, iterations)
    return f"{ALGORITHM}${iterations}${salt.hex()}${digest.hex()}"


def _parse_hash(stored: str):
    """(iterations, salt, hash) from a stored hash, or None if it is malformed."""
    try:
        algorithm, iterations, salt_hex, hash_hex = stored.split("$")
        if algorithm != ALGORITHM or int(iterations) < 1:
            return None
        salt, expected = bytes.fromhex(salt_hex), bytes.fromhex(hash_hex)
    except ValueError:  # wrong number of parts, not a number, not hex
        return None
    if not salt or not expected:
        return None
    return int(iterations), salt, expected


def verify_password(plain: str, stored: str) -> bool:
    """True if `plain` matches the stored hash. An empty or malformed hash -> False."""
    parsed = _parse_hash(stored or "")
    if parsed is None:
        return False
    iterations, salt, expected = parsed
    digest = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt, iterations)
    # compare_digest takes the same time wherever the first difference is,
    # so the answer time tells an attacker nothing about the hash.
    return hmac.compare_digest(digest, expected)


def login_enabled() -> bool:
    """True if .env has a username and a well-formed password hash."""
    return bool(settings.operator_username) and _parse_hash(settings.operator_password_hash) is not None


def check_login_config() -> None:
    """Log an ERROR at start-up if nobody can log in (called once, from main.lifespan)."""
    if not settings.operator_username or not settings.operator_password_hash:
        log.error(
            "OPERATOR_USERNAME or OPERATOR_PASSWORD_HASH is empty in .env: login disabled. "
            "On the Pi: restore the team's lines in .env (don't make a new password). "
            "Elsewhere: make a hash with scripts/hash_password.py"
        )
    elif _parse_hash(settings.operator_password_hash) is None:
        log.error(
            "OPERATOR_PASSWORD_HASH in .env is not a valid hash: login disabled. "
            "Check that the line was pasted whole, in single quotes"
        )


def check_credentials(username: str, password: str) -> bool:
    """True if username AND password are right (the one shared login from .env)."""
    if not login_enabled():
        return False
    username_ok = hmac.compare_digest(
        username.encode("utf-8"), settings.operator_username.encode("utf-8")
    )
    # Always check the password, also when the username is wrong: then the
    # answer takes as long either way, and the time does not tell which was wrong.
    password_ok = verify_password(password, settings.operator_password_hash)
    return username_ok and password_ok



# Sessions (in memory)

# token -> expiry time (UTC). Web requests run in several threads, so only
# touch it while holding the lock.
_sessions: Dict[str, datetime] = {}
_sessions_lock = threading.Lock()


def _remove_expired(now: datetime) -> None:
    """Drop expired tokens (caller holds the lock)."""
    for token in [t for t, expires in _sessions.items() if expires <= now]:
        del _sessions[token]


def create_session() -> str:
    """Start a session: a new random token, valid for SESSION_SECONDS."""
    token = secrets.token_urlsafe(32)
    now = now_utc()
    with _sessions_lock:
        _remove_expired(now)
        _sessions[token] = now + timedelta(seconds=SESSION_SECONDS)
    return token


def is_logged_in(token: Optional[str]) -> bool:
    """True if `token` belongs to a session that has not expired."""
    if not token:
        return False
    with _sessions_lock:
        _remove_expired(now_utc())
        return token in _sessions


def end_session(token: Optional[str]) -> None:
    """End a session (logout). Unknown or missing token: nothing happens."""
    if token:
        with _sessions_lock:
            _sessions.pop(token, None)


def forget_sessions() -> None:
    """End all sessions, like a restart (used by the tests)."""
    with _sessions_lock:
        _sessions.clear()


def set_session_cookie(response: Response, token: str) -> None:
    """Send the session token to the browser as cookie `session`.

    HttpOnly: the page's JavaScript cannot read it (so a script injected
    into the page cannot steal it). SameSite=Strict: the browser sends it only
    with requests from our own page, never from another site.
    Not Secure, because we use plain http (a Secure cookie is only sent over
    https, so the login would not work). Opened directly at
    http://<pi-ip>:8000 on the Wi-Fi, the login and this cookie are sent
    unencrypted: anyone on the same network could read them. Fine for the
    demo on our own network, not for a public network. An SSH tunnel (or
    https) would encrypt it. Add secure=True if the page is ever served over https.
    """
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=SESSION_SECONDS,
        path="/",
        httponly=True,
        samesite="strict",
        secure=False,
    )


def clear_session_cookie(response: Response) -> None:
    """Tell the browser to delete the cookie (same path and flags as when set)."""
    response.delete_cookie(key=COOKIE_NAME, path="/", httponly=True, samesite="strict")


def require_login(
    session: Optional[str] = Cookie(
        default=None,
        description="Set by POST /login. The browser sends it on its own.",
    ),
) -> None:
    """FastAPI dependency: refuse the request (401) without a valid session.

    Use it like this:  @app.get(..., dependencies=[Depends(auth.require_login)])
    """
    if not is_logged_in(session):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Login required")



# Device endpoints: only from the Pi itself


def is_local_address(host: Optional[str]) -> bool:
    """True if `host` is a loopback address: 127.0.0.1 (any 127.x.x.x) or ::1.

    No address, or one that is not an IP (e.g. a name), counts as not local.
    """
    if not host:
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def require_local_device(request: Request) -> None:
    """FastAPI dependency: allow the request only from the Pi itself (loopback).

    Why: the back end listens on 0.0.0.0 (API_HOST), so the web page can be
    reached from the network. Without this check anyone on the same Wi-Fi
    could send POST /presses and earn plants (#87 review, #60).

    - The device script runs on the Pi and uses API_URL=http://localhost:8000,
      so its requests come from 127.0.0.1 (or ::1) and keep working.
    - Requests through an SSH tunnel also arrive from 127.0.0.1. That is fine:
      a tunnel needs an SSH login to the Pi.
    - The address is the one of the TCP connection, which the caller cannot
      fake. (Behind a proxy it would be the proxy's address; we use none.)

    Otherwise 403. Use it like this:
        @app.post(..., dependencies=[Depends(auth.require_local_device)])
    """
    host = request.client.host if request.client else None
    if not is_local_address(host):
        log.warning("Refused %s %s from %s: only the device on the Pi may send this",
                    request.method, request.url.path, host or "unknown address")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the device on the Pi may send this",
        )
