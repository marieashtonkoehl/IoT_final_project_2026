"""Outdoor weather from Open-Meteo (issue #36, user story #10 "Open data for context").

Why: to compare pollinator sightings (button presses) with the outdoor
temperature, rain and wind later.

Why Open-Meteo: no API key and no registration, free for non-commercial use.
(Euskalmet needs a registration and a key.) Attribution: "Weather data by
Open-Meteo.com" (CC BY 4.0), shown by GET /weather so the page can show it.

How it works:
- A background thread (start / stop, called from the lifespan in main.py)
  fetches the current weather every WEATHER_REFRESH_SECONDS (default 900 =
  15 min, Open-Meteo's own update step). Each good value goes into a small
  cache in memory AND into InfluxDB (measurement `weather`).
- POST /presses and GET /weather only read the cache. They NEVER call
  Open-Meteo: a press must stay fast and work without internet.
- On an error (no internet, Open-Meteo down, strange answer) the old value
  stays in the cache and the thread tries again next time. One WARNING per
  failure streak, one INFO when it works again (no log line every 15 min).

Only the standard library (urllib.request + json), no extra package.
"""

import json
import logging
import math
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from typing import Optional, Tuple
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from app import storage
from app.config import settings

log = logging.getLogger(__name__)

API_URL = "https://api.open-meteo.com/v1/forecast"
SOURCE = "Open-Meteo"
ATTRIBUTION = "Weather data by Open-Meteo.com"
ATTRIBUTION_URL = "https://open-meteo.com/"

# The values we ask for (Open-Meteo names), in the order of the URL.
CURRENT_VARIABLES = [
    "temperature_2m",
    "relative_humidity_2m",
    "precipitation",
    "wind_speed_10m",
    "cloud_cover",
    "weather_code",
    "is_day",
]

# Open-Meteo's default units, which our field names promise (temp_c,
# wind_kmh, ...). If the answer says another unit, the value is refused.
EXPECTED_UNITS = {
    "temperature_2m": "°C",
    "relative_humidity_2m": "%",
    "precipitation": "mm",
    "wind_speed_10m": "km/h",
    "cloud_cover": "%",
}

TIMEOUT_S = 5
# A normal answer is well under 1 kB. More than this is not a weather answer.
MAX_ANSWER_BYTES = 100_000
# A cached value older than this is "stale": GET /weather says so, and
# presses no longer get it.
MAX_AGE = timedelta(hours=1)
# Generic name, no personal data (Open-Meteo does not need any).
USER_AGENT = "pollinator-station-backend"


class WeatherUnavailable(Exception):
    """Open-Meteo could not be reached or sent an answer we can't use.

    fetch_current and parse_current raise only this, never anything else.
    """


@dataclass(frozen=True)
class Weather:
    """Current weather at the station. Units are in the names."""

    temp_c: float
    humidity_pct: float
    precipitation_mm: float  # in the preceding 15 min (Open-Meteo "current")
    wind_kmh: float  # at 10 m height
    cloud_cover_pct: float
    weather_code: int  # WMO code, e.g. 0 = clear sky, 61 = slight rain
    is_day: bool
    observed_at: datetime  # UTC, from Open-Meteo (not when we fetched it)


def now_utc() -> datetime:
    """Server clock. A function so the tests can replace it (conftest `clock`)."""
    return datetime.now(timezone.utc)



# Fetching and parsing


def build_url(lat: float, lon: float) -> str:
    """The Open-Meteo URL for the current weather at (lat, lon)."""
    query = urlencode(
        {
            "latitude": lat,
            "longitude": lon,
            "current": ",".join(CURRENT_VARIABLES),
            "timezone": "Europe/Madrid",
        }
    )
    return f"{API_URL}?{query}"


def fetch_current(lat: float, lon: float, timeout: float = TIMEOUT_S) -> Weather:
    """Ask Open-Meteo for the current weather. Raises WeatherUnavailable on any problem."""
    request = Request(build_url(lat, lon), headers={"User-Agent": USER_AGENT})
    try:
        # urlopen raises HTTPError (a URLError, so an OSError) for 4xx / 5xx.
        with urlopen(request, timeout=timeout) as response:
            body = response.read(MAX_ANSWER_BYTES + 1)
        if len(body) > MAX_ANSWER_BYTES:
            raise WeatherUnavailable("Open-Meteo answer too large")
        data = json.loads(body)
    except WeatherUnavailable:
        raise
    # OSError: no network, DNS, timeout, HTTP error status (URLError / HTTPError).
    # HTTPException: connection closed halfway etc.
    # ValueError: not JSON, or not UTF-8.
    except (OSError, HTTPException, ValueError) as error:
        raise WeatherUnavailable(f"Open-Meteo not reachable: {type(error).__name__}: {error}") from error
    return parse_current(data)


def _number(current: dict, name: str) -> float:
    """One numeric value from `current`; WeatherUnavailable if missing or not a number."""
    value = current.get(name)
    # bool is a subclass of int in Python, so refuse it explicitly.
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise WeatherUnavailable(f"Open-Meteo answer: '{name}' missing or not a number ({value!r})")
    return value


def _observed_at(data: dict, current: dict) -> datetime:
    """current.time as a UTC datetime.

    With timezone=Europe/Madrid, Open-Meteo sends local time without an
    offset (e.g. "2026-12-07T14:45") and the offset in `utc_offset_seconds`
    (3600 in winter, 7200 in summer). That offset is exact, also in the
    hour when the clocks go back (local time alone is ambiguous there).
    """
    text = current.get("time")
    offset = data.get("utc_offset_seconds")
    if not isinstance(text, str):
        raise WeatherUnavailable(f"Open-Meteo answer: 'current.time' missing ({text!r})")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as error:
        raise WeatherUnavailable(f"Open-Meteo answer: bad 'current.time' {text!r}") from error
    if moment.tzinfo is None:
        if isinstance(offset, bool) or not isinstance(offset, int):
            raise WeatherUnavailable(f"Open-Meteo answer: 'utc_offset_seconds' missing ({offset!r})")
        moment = moment.replace(tzinfo=timezone(timedelta(seconds=offset)))
    return moment.astimezone(timezone.utc)


def parse_current(data: object) -> Weather:
    """Turn the decoded Open-Meteo JSON into a Weather. No network: easy to test.

    Strict on purpose: every value must be there. Half a weather point
    would make the comparisons later harder, and the next fetch is only
    15 min away. Raises WeatherUnavailable for anything unexpected.
    """
    if not isinstance(data, dict):
        raise WeatherUnavailable("Open-Meteo answer is not a JSON object")
    if data.get("error"):
        # Open-Meteo answers e.g. {"error": true, "reason": "Latitude must be ..."}
        raise WeatherUnavailable(f"Open-Meteo error: {data.get('reason')}")
    current = data.get("current")
    if not isinstance(current, dict):
        raise WeatherUnavailable("Open-Meteo answer has no 'current' values")

    units = data.get("current_units")
    if isinstance(units, dict):
        for name, expected in EXPECTED_UNITS.items():
            if name in units and units[name] != expected:
                raise WeatherUnavailable(
                    f"Open-Meteo answer: '{name}' in {units[name]!r}, expected {expected!r}"
                )

    code = _number(current, "weather_code")
    is_day = _number(current, "is_day")
    if code != int(code) or is_day not in (0, 1):
        raise WeatherUnavailable(f"Open-Meteo answer: bad weather_code / is_day ({code!r}, {is_day!r})")

    return Weather(
        temp_c=float(_number(current, "temperature_2m")),
        humidity_pct=float(_number(current, "relative_humidity_2m")),
        precipitation_mm=float(_number(current, "precipitation")),
        wind_kmh=float(_number(current, "wind_speed_10m")),
        cloud_cover_pct=float(_number(current, "cloud_cover")),
        weather_code=int(code),
        is_day=bool(is_day),
        observed_at=_observed_at(data, current),
    )



# Cache in memory (read by web requests, written by the refresher thread)

_cache_lock = threading.Lock()
_cached: Optional[Tuple[Weather, datetime]] = None  # (value, fetched_at UTC)


def remember(value: Weather, fetched_at: datetime) -> None:
    """Keep `value` as the newest good weather, fetched at `fetched_at` (UTC)."""
    global _cached
    with _cache_lock:
        _cached = (value, fetched_at)


def latest() -> Optional[Tuple[Weather, datetime]]:
    """(newest good weather, when it was fetched), or None if none yet."""
    with _cache_lock:
        return _cached


def is_fresh(fetched_at: datetime, now: datetime) -> bool:
    """True if a value fetched at `fetched_at` is younger than 1 hour at `now`."""
    return now - fetched_at < MAX_AGE


def for_press(press_time: datetime) -> Optional[Weather]:
    """The cached weather to store with a press, or None. Never calls Open-Meteo.

    Only a fresh value (fetched less than 1 h ago), and only if it was
    observed within 1 h of the press: a press sent hours late from the
    offline buffer (#83) must not get the weather of now.
    """
    cached = latest()
    if cached is None:
        return None
    value, fetched_at = cached
    if not is_fresh(fetched_at, now_utc()):
        return None
    if abs(press_time - value.observed_at) >= MAX_AGE:
        return None
    return value


def forget() -> None:
    """Empty the cache and the failure flags (for the tests: like a restart)."""
    global _cached, _fetch_failing, _save_failing
    with _cache_lock:
        _cached = None
    _fetch_failing = False
    _save_failing = False



# Background refresher

# True while fetching (or saving) keeps failing: log only the first failure
# of a streak, and once more when it works again. Only the refresher thread
# changes them.
_fetch_failing = False
_save_failing = False

_thread: Optional[threading.Thread] = None
_stop_event = threading.Event()


def refresh_once() -> bool:
    """One refresh step: fetch, cache, write a `weather` point. True if fetched.

    Never raises for a weather or database problem: the old cached value
    stays, and the next step tries again. Called by the thread below; the
    tests call it directly (with a fake urlopen, no real network).
    """
    global _fetch_failing, _save_failing
    try:
        value = fetch_current(settings.weather_lat, settings.weather_lon)
    except WeatherUnavailable as error:
        if not _fetch_failing:
            log.warning("Weather not updated, keeping the last value: %s", error)
            _fetch_failing = True
        return False

    first = latest() is None
    remember(value, now_utc())
    if first or _fetch_failing:
        log.info(
            "Weather %s: %.1f °C, %.1f mm, wind %.1f km/h, code %d (observed %s)",
            "fetched" if first else "available again",
            value.temp_c,
            value.precipitation_mm,
            value.wind_kmh,
            value.weather_code,
            value.observed_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
    _fetch_failing = False

    # The cache is updated even if InfluxDB is down: presses still get it.
    # Same observed_at twice (Open-Meteo had no newer value yet) = same
    # point in InfluxDB, simply written again.
    try:
        storage.save_weather(settings.station_id, value)
    except storage.StorageUnavailable as error:
        if not _save_failing:
            log.warning("Weather point not saved in InfluxDB: %s", error)
            _save_failing = True
    else:
        if _save_failing:
            log.info("Weather points are saved in InfluxDB again")
        _save_failing = False
    return True


def _run() -> None:
    """The thread: one refresh now, then every WEATHER_REFRESH_SECONDS until stop()."""
    while not _stop_event.is_set():
        try:
            refresh_once()
        except Exception:  # a bug must not end the thread silently
            log.exception("Weather refresh failed unexpectedly")
        # wait() instead of sleep(): stop() wakes it at once.
        _stop_event.wait(settings.weather_refresh_seconds)


def start() -> None:
    """Start the refresher thread (from main.lifespan). Never blocks.

    WEATHER_ENABLED=false: no thread and no requests at all (working offline,
    and the tests).
    """
    global _thread
    if not settings.weather_enabled:
        log.info("Weather off (WEATHER_ENABLED=false): no requests to Open-Meteo")
        return
    if _thread is not None:
        return
    _stop_event.clear()
    # daemon=True: never keeps the process alive on its own.
    _thread = threading.Thread(target=_run, name="weather-refresher", daemon=True)
    _thread.start()
    log.info(
        "Weather: Open-Meteo every %d s for %.4f, %.4f",
        settings.weather_refresh_seconds,
        settings.weather_lat,
        settings.weather_lon,
    )


def stop() -> None:
    """Stop the refresher thread (when the back end stops)."""
    global _thread
    if _thread is None:
        return
    _stop_event.set()
    # A fetch in progress ends after at most TIMEOUT_S.
    _thread.join(timeout=TIMEOUT_S + 2)
    _thread = None
