"""Push alerts to the team's phones with ntfy (issue #42).

Why ntfy: no bot and no account. Every alert is one HTTPS POST to
https://ntfy.sh/<ALERT_TARGET>; everyone who subscribed to that topic in the
ntfy app gets a notification. The topic name is secret (anyone who knows it
can read the alerts), so it lives only in .env, never in the repo.

How it works:
- ALERT_TARGET empty = alerts off (tests, laptops without the topic).
- An alert is sent when a problem STARTS (e.g. soil wet -> dry), not on
  every reading. The same alert is sent at most once per
  ALERT_COOLDOWN_SECONDS (default 3600), so a value going up and down
  around a limit does not flood the phones.
- Sending runs in its own thread: a slow or unreachable ntfy.sh never
  delays POST /presses (the device waits at most 5 s) or the MQTT thread.
- An error while sending is logged, never raised.

Only the standard library (urllib.request), no extra package.
"""

import logging
import threading
import time
from typing import Optional
from urllib.request import Request, urlopen

from app.config import settings

log = logging.getLogger(__name__)

NTFY_URL = "https://ntfy.sh"
TIMEOUT_S = 5

# Limits for the Pi health alerts. The Pi 5 slows itself down at 85 C,
# so 75 C is an early warning.
PI_HOT_C = 75
DISK_FULL_PCT = 90

# Written by the MQTT thread and by web requests, so always use the lock.
_lock = threading.Lock()
_states: dict = {}  # key -> last known state (True = problem)
_last_sent: dict = {}  # key -> time.monotonic() of the last alert


def is_enabled() -> bool:
    return bool(settings.alert_target)


def log_config() -> None:
    """One line at start-up: are alerts on or off? (called from the lifespan)."""
    if is_enabled():
        log.info("Alerts on: ntfy (cooldown %d s)", settings.alert_cooldown_seconds)
    else:
        log.info("Alerts off (ALERT_TARGET empty in .env)")


# Small pure functions (easy to test, like rules.py)


def is_new_problem(old_state: Optional[bool], new_state: bool) -> bool:
    """True if a problem STARTS now: unknown/False -> True."""
    return new_state and old_state is not True


def cooldown_over(now: float, last_sent: Optional[float], cooldown_s: int) -> bool:
    """True if this alert was never sent, or the last one is old enough."""
    return last_sent is None or now - last_sent >= cooldown_s


# Used by main.py and mqtt.py


def on_state(key: str, problem: bool, title: str, message: str,
             priority: str = "default", tags: str = "warning") -> bool:
    """Remember the state of `key` and alert only when the problem starts.

    Returns True if an alert was started.
    """
    with _lock:
        old = _states.get(key)
        _states[key] = problem
    if not is_new_problem(old, problem):
        return False
    return send_alert(key, title, message, priority, tags)


def send_alert(key: str, title: str, message: str,
               priority: str = "default", tags: str = "bee") -> bool:
    """Send one alert in the background (if on and not in its cooldown).

    priority: min, low, default, high or urgent (ntfy).
    tags: emoji names, comma-separated, e.g. "bee,tada".
    Returns True if the alert was started.
    """
    if not is_enabled():
        return False
    now = time.monotonic()
    with _lock:
        if not cooldown_over(now, _last_sent.get(key), settings.alert_cooldown_seconds):
            log.info("Alert '%s' skipped (cooldown)", key)
            return False
        _last_sent[key] = now
    _send_in_background(title, message, priority, tags)
    return True


def _send_in_background(title: str, message: str, priority: str, tags: str) -> None:
    """Own thread, so the caller never waits for ntfy. Tests replace this."""
    threading.Thread(
        target=post, args=(title, message, priority, tags), name="alert", daemon=True
    ).start()


def post(title: str, message: str, priority: str, tags: str) -> bool:
    """The HTTP request itself. Never raises: logs and returns False on an error."""
    request = Request(
        f"{NTFY_URL}/{settings.alert_target}",
        data=message.encode("utf-8"),
        method="POST",
    )
    request.add_header("Title", title)  # HTTP header: ASCII only
    request.add_header("Priority", priority)
    request.add_header("Tags", tags)
    if settings.alert_token:
        request.add_header("Authorization", f"Bearer {settings.alert_token}")
    try:
        with urlopen(request, timeout=TIMEOUT_S):
            pass
    except Exception as error:  # never crash the back end because of an alert
        log.error("Alert not sent (%s): %s", title, error)
        return False
    log.info("Alert sent: %s", title)
    return True


def known_state(key: str) -> Optional[bool]:
    """Last known state of `key`, None = nothing seen since the back end started."""
    with _lock:
        return _states.get(key)
    

def reset() -> None:
    """Forget all states and cooldowns (for the tests)."""
    with _lock:
        _states.clear()
        _last_sent.clear()