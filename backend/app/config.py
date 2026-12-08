"""Settings for the back end, read from the `.env` file in the repo root.

`.env` is never committed (see CONTRIBUTING.md § 8). Copy `.env.example`
to `.env` and fill it in. If a value is missing, the default below is used.

The press rule values (cooldown, daily cap, presses per plant) are only
*start* values (issue #27). The current values come from the newest point
of the InfluxDB measurement `settings` (changed with PUT /settings). `.env`
is only used when there is no settings point yet (very first start, or an
emptied bucket); then storage.get_current_settings stores these values with
source=env. Changing them in `.env` later has no effect: InfluxDB wins.
"""

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

# backend/app/config.py -> parents[0] = app, [1] = backend, [2] = repo root
REPO_ROOT = Path(__file__).resolve().parents[2]

# Load the variables from .env into os.environ. Variables already set in the environment win (override=False).
# This lets the tests set their own values before the app is imported.
load_dotenv(REPO_ROOT / ".env", override=False)


def _get_int(name: str, default: int) -> int:
    """Read a whole number from the environment, or use the default.

    An empty value (e.g. `DAILY_PRESS_CAP=`) also uses the default.
    """
    value = os.getenv(name, "").strip()
    if value == "":
        return default
    return int(value)


def _get_str(name: str, default: str) -> str:
    """Read a text value from the environment, or use the default if empty."""
    return os.getenv(name, "").strip() or default


def _get_float(name: str, default: float) -> float:
    """Read a decimal number from the environment, or use the default if empty."""
    value = os.getenv(name, "").strip()
    if value == "":
        return default
    return float(value)


def _get_bool(name: str, default: bool) -> bool:
    """Read true / false from the environment, or use the default if empty.

    true, 1, yes, on = True; false, 0, no, off = False (any case).
    Anything else is a typo in .env: an error at start, not a silent guess.
    """
    value = os.getenv(name, "").strip().lower()
    if value == "":
        return default
    if value in ("true", "1", "yes", "on"):
        return True
    if value in ("false", "0", "no", "off"):
        return False
    raise ValueError(f"{name}={value!r} in .env: use true or false")


@dataclass(frozen=True)
class Settings:
    """All settings the back end needs, in one object."""

    station_id: str
    # Start values only (see above). Use storage.get_current_settings() for the current ones.
    press_cooldown_seconds: int  # min. time between two accepted presses
    daily_press_cap: int  # max. accepted presses per day (Europe/Madrid)
    presses_per_plant: int  # accepted presses needed to unlock one plant
    max_future_skew_seconds: int  # how far a timestamp may be ahead of the server clock
    max_unlock_delay_seconds: int  # an older press that earns a plant opens nothing (visitor gone)

    # Database (InfluxDB 2, runs in Docker on the Pi, see deploy/compose.yaml)
    db_url: str
    db_org: str
    db_bucket: str
    # repr=False: token is a secret, so it is never shown when the
    # settings are printed or appear in an error message.
    db_token: str = field(repr=False)

    # Server address, used by `python -m app` (app/__main__.py)
    api_host: str  # 0.0.0.0 = reachable from other computers on the network
    api_port: int
    # Folder for the log files (backend.log). See app/logging_setup.py.
    log_dir: Path

    # Web page login (#60): one shared login. Only the password HASH is in
    # .env (made with scripts/hash_password.py), never the password itself.
    # Empty = nobody can log in (app/auth.py logs an ERROR at start-up).
    # Already set on the Pi: don't replace it there (changes it for everyone).
    operator_username: str
    # repr=False, like db_token: never shown in logs or error messages.
    operator_password_hash: str = field(repr=False)

    # MQTT broker (Mosquitto, runs in Docker on the Pi, port bound to 127.0.0.1)
    broker_host: str = "localhost"
    broker_port: int = 1883

    # Soil moisture (%) below which the web page asks to water the plants (#43)
    soil_dry_pct: int = 20

    # Outdoor weather from Open-Meteo (#36), see app/weather.py.
    # Default: the station position from frontend/data/stations.geojson.
    weather_lat: float = 43.2710
    weather_lon: float = -2.9455
    weather_refresh_seconds: int = 900  # Open-Meteo updates "current" every 15 min
    weather_enabled: bool = True  # False = no thread, no requests (offline work, tests)

    # Official outdoor air quality from Open Data Euskadi (#47), see app/air_quality.py
    official_aq_url: str = "https://api.euskadi.eus/air-quality"
    official_aq_station: str = "60"  # MAZARREDO, Bilbao (next to the Guggenheim)
    aq_cache_seconds: int = 1800

    # Push alerts to the phones with ntfy (#42), see app/alerts.py.
    # Empty target = alerts off. repr=False: the topic name is a secret too
    # (anyone who knows it can read the alerts), like db_token.
    alert_target: str = field(default="", repr=False)
    alert_token: str = field(default="", repr=False)
    alert_cooldown_seconds: int = 3600  # the same alert at most once per hour


def _get_log_dir() -> Path:
    """LOG_DIR from .env. Empty = logs/ in the repo root; relative = from the repo root."""
    return REPO_ROOT / _get_str("LOG_DIR", "logs")


def load_settings() -> Settings:
    """Build a Settings object from the environment (and .env)."""
    return Settings(
        station_id=_get_str("STATION_ID", "deusto-ria-01"),
        # At least 1 s: InfluxDB keeps whole seconds, and two accepted presses
        # in the same second would become one point (see .env.example).
        press_cooldown_seconds=max(1, _get_int("PRESS_COOLDOWN_SECONDS", 300)),
        daily_press_cap=_get_int("DAILY_PRESS_CAP", 50),
        presses_per_plant=_get_int("PRESSES_PER_PLANT", 10),
        max_future_skew_seconds=_get_int("MAX_FUTURE_SKEW_SECONDS", 300),
        max_unlock_delay_seconds=_get_int("MAX_UNLOCK_DELAY_SECONDS", 120),
        db_url=_get_str("DB_URL", "http://localhost:8086"),
        db_org=_get_str("DB_ORG", "pollinator-station"),
        db_bucket=_get_str("DB_BUCKET", "pollinator"),
        # No default: the token only exists in .env on the Pi.
        db_token=_get_str("DB_TOKEN", ""),
        api_host=_get_str("API_HOST", "0.0.0.0"),
        api_port=_get_int("API_PORT", 8000),
        log_dir=_get_log_dir(),
        # No defaults: they only exist in .env on the Pi.
        operator_username=_get_str("OPERATOR_USERNAME", ""),
        operator_password_hash=_get_str("OPERATOR_PASSWORD_HASH", ""),
        broker_host=_get_str("BROKER_HOST", "localhost"),
        broker_port=_get_int("BROKER_PORT", 1883),
        soil_dry_pct=_get_int("SOIL_DRY_PCT", 20),
        weather_lat=_get_float("WEATHER_LAT", 43.2710),
        weather_lon=_get_float("WEATHER_LON", -2.9455),
        # At least 60 s: Open-Meteo is free, so don't ask it in a tight loop
        # (and 0 would never wait at all).
        weather_refresh_seconds=max(60, _get_int("WEATHER_REFRESH_SECONDS", 900)),
        weather_enabled=_get_bool("WEATHER_ENABLED", True),
        official_aq_url=_get_str("OFFICIAL_AQ_URL", "https://api.euskadi.eus/air-quality"),
        official_aq_station=_get_str("OFFICIAL_AQ_STATION", "60"),
        aq_cache_seconds=_get_int("AQ_CACHE_SECONDS", 1800),
        # No default topic: it only exists in .env (secret, see .env.example).
        alert_target=_get_str("ALERT_TARGET", ""),
        alert_token=_get_str("ALERT_TOKEN", ""),
        alert_cooldown_seconds=_get_int("ALERT_COOLDOWN_SECONDS", 3600),
    )


# One shared Settings object, created once when the app starts.
settings = load_settings()
