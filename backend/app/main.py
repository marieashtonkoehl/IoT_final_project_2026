"""The FastAPI app: creates the app and defines the endpoints.

Start it (from the backend/ folder):  python -m app
(host and port from API_HOST / API_PORT in .env, see app/__main__.py).
For development:  uvicorn app.main:app --port 8000 --reload
Then open http://localhost:8000/docs for the interactive API docs.

This file only connects the pieces:
- models.py : shape of the JSON in and out
- rules.py  : cooldown / daily cap / presses-per-plant decisions
- storage.py: reading and writing the database (InfluxDB)
- mqtt.py   : station status, Pi health and commands (MQTT broker)
- weather.py: outdoor weather from Open-Meteo (background refresh + cache)
- auth.py   : login for the web page (password hash, sessions)
- config.py : settings from .env
"""

import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Literal, Optional

from fastapi import Cookie, Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app import air_quality, alerts, analytics, auth, logging_setup, mqtt, rules, storage, weather
from app.config import REPO_ROOT, settings
from app.models import (
    AirQualityOut,
    HealthOut,
    LoginIn,
    OperatorActionOut,
    PiStatusOut,
    PressIn,
    PressOut,
    ReadingIn,
    ReadingOut,
    ReportOut,
    SettingsIn,
    SessionOut,
    SettingsOut,
    StatusOut,
    UnlockOut,
    WeatherOut,
)
from app.conditions import air_quality_level, pollinator_level, soil_is_dry

log = logging.getLogger(__name__)

FRONTEND_DIR: Path = REPO_ROOT / "frontend"

def get_latest_reading():
    """Newest value of every sensor, plus `timestamp` of the newest reading.

    Empty dict if nothing is stored yet. If InfluxDB is down,
    StorageUnavailable goes up to the handler (503): never fake values.
    """
    return storage.get_latest_environment(settings.station_id)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Runs around the whole life of the server.

    Start: connect to the MQTT broker in the background (mqtt.start never
    blocks or crashes, so the back end also starts while the broker is down).
    Start the weather refresher thread (weather.start, also never blocks;
    nothing with WEATHER_ENABLED=false, as in the tests).
    No database work at start-up on purpose: the settings and the progress
    count are read on the first request (see storage.get_current_settings
    and storage.get_progress).
    End: stop the weather thread, disconnect from the broker, close the database.
    """
    # Here and not at import: runs after uvicorn set up its own loggers,
    # and the tests (no server start) don't write log files.
    logging_setup.setup_logging()
    auth.check_login_config()  # ERROR in the log if nobody can log in
    mqtt.start()
    weather.start()
    alerts.log_config()  # INFO: alerts on or off (#42)
    yield
    weather.stop()
    mqtt.stop()
    storage.close()


app = FastAPI(
    title="Pollinator Station API",
    description=(
        "Back end of the Pollinator Station. The device script sends button "
        "presses and sensor readings here; the web page reads data from here.\n\n"
        "Message formats: `docs/data-model.md`. Endpoints: `docs/architecture.md`."
    ),
    version="1.0.0",
    lifespan=lifespan,
)


@app.exception_handler(storage.StorageUnavailable)
async def database_unavailable(request: Request, error: storage.StorageUnavailable):
    """InfluxDB is down or refused the request: answer 503 instead of crashing (500).

    503 = "try again later". The device script can keep the message and send it again.
    """
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"detail": str(error)},
    )


def now_utc() -> datetime:
    """The server's current time in UTC.

    A separate function so the tests can replace it with a fixed time.
    """
    return datetime.now(timezone.utc)


def check_station_id(station_id: str) -> None:
    """Refuse messages from another station (answer 400 Bad Request)."""
    if station_id != settings.station_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown station_id '{station_id}'. "
            f"This back end serves '{settings.station_id}'.",
        )


def _format_duration(seconds: float) -> str:
    """Seconds as short text, e.g. 11520 -> '3h12m', 360 -> '6m0s'."""
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h{minutes}m"
    if minutes:
        return f"{minutes}m{secs}s"
    return f"{secs}s"


def check_not_in_future(timestamp: datetime) -> None:
    """Refuse a timestamp too far ahead of the server clock (answer 422).

    Why: the rules use the timestamp in the message. One accepted press dated
    in the future would put every later press into cooldown, and because the
    press is stored in the database, a restart would not fix it.

    Timestamps in the past are normal. When the back
    end is down, the device script keeps presses and sends them later (oldest
    first) with their original time. A small margin
    (MAX_FUTURE_SKEW_SECONDS) allows for clocks that are slightly apart.
    """
    seconds_ahead = rules.seconds_ahead(timestamp, now_utc())
    if seconds_ahead > settings.max_future_skew_seconds:
        raise HTTPException(
            # 422 = "the message is well-formed but its content can't be used".
            # (The name of this constant differs between FastAPI versions, so a plain number.)
            status_code=422,
            detail=f"timestamp {timestamp.strftime('%Y-%m-%dT%H:%M:%SZ')} is "
            f"{_format_duration(seconds_ahead)} ahead of server time "
            f"(max {settings.max_future_skew_seconds} s)",
        )


# Shown on /docs for endpoints that can answer 400.
UNKNOWN_STATION_RESPONSE = {
    400: {
        "description": "The station_id is not the one in STATION_ID (.env).",
        "content": {
            "application/json": {
                "example": {
                    "detail": "Unknown station_id 'other-01'. "
                    "This back end serves 'deusto-ria-01'."
                }
            }
        },
    }
}

# Shown on /docs for endpoints that use the database.
DATABASE_DOWN_RESPONSE = {
    503: {
        "description": "InfluxDB is not reachable (or refused the request). Nothing was stored.",
        "content": {
            "application/json": {
                "example": {
                    "detail": "Database not available (InfluxDB at http://localhost:8086): "
                    "NewConnectionError. Is Docker running (deploy/compose.yaml) "
                    "and are DB_* set in .env?"
                }
            }
        },
    }
}

# Shown on /docs for the device endpoints (/presses, /readings).
LOCAL_DEVICE_ONLY_RESPONSE = {
    403: {
        "description": "Not sent from the Pi itself (127.0.0.1 / ::1). Nothing was stored.",
        "content": {
            "application/json": {"example": {"detail": "Only the device on the Pi may send this"}}
        },
    }
}

# Text for /docs, shared by /presses and /readings.
LOCAL_DEVICE_ONLY_TEXT = (
    "**Only from the Pi itself (127.0.0.1).** From any other address → 403, "
    "nothing stored. The device script uses `API_URL=http://localhost:8000`. "
    "Through an SSH tunnel to the Pi it works too.\n\n"
)

# Shown on /docs for endpoints that need the login (#60).
LOGIN_REQUIRED_RESPONSE = {
    401: {
        "description": "Not logged in, or the session ended (8 h, or a back end "
        "restart). Log in again with `POST /login`.",
        "content": {"application/json": {"example": {"detail": "Login required"}}},
    }
}

# Text for /docs, shared by /presses and /readings.
TIMESTAMP_CHECK_TEXT = (
    "A `timestamp` more than `MAX_FUTURE_SKEW_SECONDS` (default 300 s) ahead of "
    "the server clock is refused with 422 and nothing is stored. Timestamps in "
    "the past are always allowed (buffered messages). "
    "**Try it out:** replace the example timestamp with the current UTC time."
)



# Endpoints

@app.get(
    "/health",
    response_model=HealthOut,
    tags=["system"],
    summary="Check that the back end is running",
    description="Always answers `{\"status\": \"ok\"}` while the server is up. "
    "No login needed.",
)
def health() -> HealthOut:
    return HealthOut(status="ok")


@app.post(
    "/presses",
    response_model=PressOut,
    tags=["device"],
    summary="Send one button press",
    description=(
        "Sent by the device script on every press, with all sensor readings.\n\n"
        + LOCAL_DEVICE_ONLY_TEXT
        + "The back end decides if the press counts. Checks, in this order:\n"
        "1. less than `cooldown_s` since the last accepted press → `cooldown`\n"
        "2. `daily_cap` accepted presses already today (day = midnight to "
        "midnight Europe/Madrid) → `daily_cap`\n"
        "3. otherwise → `accepted`, and `count` goes up by 1\n\n"
        "`cooldown_s` and `daily_cap` are the current settings (`GET /settings`).\n\n"
        "Every press (accepted or not) is stored in InfluxDB, measurement `presses`. "
        "If the back end has outdoor weather younger than 1 h (Open-Meteo, #36), "
        "it is added as `weather_*` fields; Open-Meteo is never called during a press.\n\n"
        "When `count` reaches `presses_per_plant`, the back end sends the unlock "
        "command (MQTT `cmd/unlock`) and stores a `rewards` point "
        "(`trigger: target`). The answer shows the full count "
        "(e.g. 10 of 10) and the count then starts again at 0. `presses_per_plant` "
        "is the target of the current round: a change applies from the next round.\n\n"
        "A press with the same `press_id` as the last accepted press is a "
        "resend by the device (its first try timed out): it gets `accepted` and "
        "the current count again (`presses_per_plant` if it earned the plant). "
        "Nothing is stored and no unlock is sent; only the LED level is sent "
        "again. A press without `press_id` is never treated as a resend.\n\n"
        "The rules use the `timestamp` in the message, not the server clock. "
        + TIMESTAMP_CHECK_TEXT
    ),
    responses={**LOCAL_DEVICE_ONLY_RESPONSE, **UNKNOWN_STATION_RESPONSE, **DATABASE_DOWN_RESPONSE},
    dependencies=[Depends(auth.require_local_device)],
)
def post_press(press: PressIn) -> PressOut:
    check_station_id(press.station_id)
    check_not_in_future(press.timestamp)
    station_id = press.station_id
    # Current cooldown / daily cap (#27): from memory, read from the newest
    # `settings` point on first use. No extra query on a normal press.
    current = storage.get_current_settings(station_id)
    last_accepted_time = storage.get_last_accepted_time(station_id)

    # 0. Duplicate: the device sent the last accepted press again (same
    #    press_id), because its first try timed out before our answer
    #    arrived (issue #81). The press was already counted, so answer like
    #    the first time: no second point, no +1, and never a second unlock
    #    for one plant. Only the LED level is sent again (see below).
    #    A press without press_id is never a duplicate, so the database is
    #    only asked when the press has one.
    #    Not covered (kept simple on purpose):
    #    - a resent REJECTED press is still stored twice (it affects statistics only).
    #    - if the resend arrives while the first request is still running
    #      (InfluxDB very slow), the first press isn't stored yet, so the
    #      resend is not recognised.
    press_id = str(press.press_id) if press.press_id is not None else None
    last_accepted_press_id = (
        storage.get_last_accepted_press_id(station_id) if press_id is not None else None
    )
    if rules.is_resent_press(press_id, last_accepted_press_id):
        log.info(
            "Duplicate press %s (%s) ignored (device resent it)",
            press_id,
            press.timestamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        count, active_target = storage.get_progress(station_id)
        # LED again: if the first try was saved but answered 503, it never
        # got to send_led, and the bar would stay one level behind. Same
        # level the normal path ends with: the count now, so 0 if this press
        # earned the plant (not the "10 of 10" of the answer below), with the
        # target of the round in progress now. A level is absolute, so
        # sending it twice does no harm. Broker down: mqtt logs it and we
        # still answer 200, like the normal path.
        mqtt.send_led(count, active_target)
        # Answer from the stored press itself, so it is exactly the first
        # answer: e.g. "10 of 10" if this press earned the plant, even if
        # presses_per_plant was changed since (the count is 0 now and the
        # next round may have another target).
        first = storage.get_newest_accepted_progress(station_id)
        stored_count, stored_target = first if first is not None else (None, None)
        if stored_target is None:
            # Press stored before the presses_per_plant field existed: the
            # old rule (count 0 right after it = it earned the plant).
            stored_target = active_target
            stored_count = count or active_target
        return PressOut(result="accepted", count=stored_count, presses_per_plant=stored_target)

    # 1. Gather what the rules need.
    start_of_today = rules.start_of_local_day_utc(press.timestamp)
    result = rules.decide_press(
        press_time=press.timestamp,
        last_accepted_time=last_accepted_time,
        accepted_today=storage.count_accepted_since(station_id, start_of_today),
        cooldown_seconds=current.cooldown_s,
        daily_cap=current.daily_cap,
    )

    # 2. New progress count (only accepted presses count).
    #    round_target = presses_per_plant of the round this press belongs
    #    to. At count 0 this is the current setting, so the first accepted
    #    press of a round fixes it; later changes wait for the next round.
    count, round_target = storage.get_progress(station_id)
    if result == "accepted":
        count += 1

    # 3. Save the press, accepted or rejected. FIRST save, THEN remember the
    #    new count: if the database is down, this raises (-> 503) and the
    #    count stays as it was. The round's target is saved with it, so a
    #    restart knows it (see storage.restore_progress).
    #    The cached outdoor weather goes with it if it is fresh (#36). Only
    #    memory is read here, never Open-Meteo: the press stays fast and
    #    works offline. None = no weather fields, nothing else changes.
    press_weather = weather.for_press(press.timestamp)
    try:
        storage.save_press(press, result, count, round_target, press_weather)
    except storage.StorageUnavailable:
        # A timeout does not prove that nothing was saved: InfluxDB may have
        # written the point anyway. So forget the count in memory; the next
        # request reads it from the database, and the device's resend is then
        # answered with the right count (step 0).
        # Known gap: if this press earned a plant, the unlock is not sent
        # (the resend only sends the LED level, never an unlock). The
        # manual unlock (#60) covers that.
        storage.forget_progress_count(station_id)
        raise  # -> 503, the device sends the press again
    storage.set_progress(station_id, count, round_target)

    # Commands are sent AFTER saving: the press is stored first. If the
    # broker is down, mqtt logs a warning and we answer normally (200): the
    # press itself worked. The LED gets the right level again with the next
    # press, or when the device script reports "online": true.
    # Rejected presses (cooldown / daily_cap) send nothing: the level is the same.
    if result == "accepted":
        mqtt.send_led(count, round_target)

    # 4. Answer, so it still shows the full count (e.g. 10 of 10).
    answer = PressOut(result=result, count=count, presses_per_plant=round_target)

    # 5. Plant reached, then cycle starts again at 0 (after the answer above).
    #    The database keeps progress_count=10 for this press; storage turns
    #    that into 0 when it restores the count after a restart.
    if rules.is_plant_earned(count, round_target):
        # A press can arrive minutes or hours late (offline buffer, #83). Then
        # the visitor has left, so the cupboard must not open for nobody.
        press_age_s = -rules.seconds_ahead(press.timestamp, now_utc())
        if press_age_s > settings.max_unlock_delay_seconds:
            log.warning(
                "Plant earned by a press %.0f s old (sent late): no unlock, no reward.",
                press_age_s,
            )
        elif mqtt.send_unlock("target"):
            # A `rewards` point for every unlock command SENT (#41), so none
            # when the broker is down (no unlock happened). count is the full
            # count of the round that just ended (e.g. 10 of 10).
            # Alert (#42): nice for the demo. Own key per plant, so the
            # cooldown never hides one.
            alerts.send_alert(
                f"plant-{press.timestamp.isoformat()}",
                "Plant earned!",
                f"{count} presses: the locker opens.",
                tags="bee,tada",
            )
            try:
                storage.save_reward(station_id, "target", count, round_target)
            except storage.StorageUnavailable as error:
                # The press is stored and the cupboard opens: only the
                # statistics miss this plant. So log it and answer 200, never
                # a 503 (the device would send the press again).
                log.error("Unlock sent but rewards point not saved: %s", error)
        else:
            # ERROR, not warning: the visitor earned a plant, but the cupboard
            # stays closed and the count still goes back to 0 below. An
            # operator can open it with the manual unlock (web page, #60).
            log.error(
                "Plant earned but unlock not sent: broker not connected. "
                "Use the manual unlock on the web page."
            )
            # Alert (#42): an operator has to open the cupboard by hand. ntfy
            # goes over HTTPS, not MQTT, so it still arrives with the broker down.
            alerts.send_alert(
                f"unlock-failed-{press.timestamp.isoformat()}",
                "Unlock failed!",
                "Plant earned, but the broker is down: use the manual unlock on the web page.",
                priority="high",
                tags="rotating_light",
            )
        # New round: its target is the CURRENT setting. A presses_per_plant
        # changed during the round that just ended becomes active here, and
        # the LED command already tells the device the new max.
        next_target = storage.get_current_settings(station_id).presses_per_plant
        storage.set_progress(station_id, 0, next_target)
        mqtt.send_led(0, next_target)

    return answer


@app.post(
    "/readings",
    response_model=ReadingOut,
    tags=["device"],
    summary="Send a timed sensor reading",
    description=(
        "Sent by the device script on a timer. Contains only the sensors read at "
        "that moment; all sensor fields are optional and may be `null` "
        "(a failed sensor sends `null`, not 0).\n\n"
        + LOCAL_DEVICE_ONLY_TEXT
        + "Stored in InfluxDB: sensor values in `environment`, `motion_count` and "
        "`interval_s` in `footfall` (only if `motion_count` is present). "
        "`null` fields are left out.\n\n"
        + TIMESTAMP_CHECK_TEXT
    ),
    responses={**LOCAL_DEVICE_ONLY_RESPONSE, **UNKNOWN_STATION_RESPONSE, **DATABASE_DOWN_RESPONSE},
    dependencies=[Depends(auth.require_local_device)],
)
def post_reading(reading: ReadingIn) -> ReadingOut:
    check_station_id(reading.station_id)
    check_not_in_future(reading.timestamp)

    storage.save_reading(reading)

    # Alert (#42) when the soil gets dry. Same rule as the icon on the web
    # page (#43), so the phone and the page always agree. No soil value
    # (None) = nothing changes.
    dry = soil_is_dry(reading.soil_moisture_pct, settings.soil_dry_pct)
    if dry is not None:
        alerts.on_state(
            "soil_dry",
            dry,
            "Please water the plants",
            f"Soil moisture {reading.soil_moisture_pct:.0f} % (limit {settings.soil_dry_pct} %).",
            tags="seedling",
        )

    return ReadingOut(status="received")


@app.get(
    "/status",
    response_model=StatusOut,
    tags=["web page"],
    summary="Progress toward the next plant and station status",
    description=(
        "Current `count` (accepted presses since the last unlock), "
        "`presses_per_plant` (target of the current round; a change on the "
        "settings applies from the next round), and `last_press` (time of the newest accepted "
        "press, or `null`). `presses_today`: accepted presses since local "
        "midnight (Europe/Madrid), the same day as the daily cap. "
        "Correct after a restart too: read from InfluxDB.\n\n"
        "Station status from the newest MQTT status message: `online` "
        "(`true` / `false`), `locker` (`locked` / `open`) and `status_time` "
        "(its timestamp). All three are `null` until a status has arrived. "
        "After a back end restart the broker sends the retained status again "
        "right after connecting.\n\n"
        "No login needed (read-only)."
    ),
    responses=DATABASE_DOWN_RESPONSE,
)
def get_status() -> StatusOut:
    # Same storage functions as POST /presses, so both always agree.
    station_id = settings.station_id
    station = mqtt.get_station_status()
    # "Today" = since local midnight, like the daily cap in POST /presses.
    # Here the server clock is used (there is no press message to take a time from).
    start_of_today = rules.start_of_local_day_utc(now_utc())
    count, active_target = storage.get_progress(station_id)
    return StatusOut(
        count=count,
        presses_per_plant=active_target,
        last_press=storage.get_last_accepted_time(station_id),
        presses_today=storage.count_accepted_since(station_id, start_of_today),
        online=station["online"],
        locker=station["locker"],
        status_time=station["timestamp"],
    )


@app.get(
    "/conditions",
    tags=["web page"],
    summary="Latest sensor values and good / fair / poor levels",
    description=(
        "`readings`: latest value of every sensor. Plus two levels: "
        "`pollinator_conditions` (temperature, light, humidity) and "
        "`air_quality` (TVOC, eCO2). Each level is `good`, `fair`, `poor` "
        "or `unknown`.\n\n"
        "`soil_dry`: `true` if the newest soil moisture is below `SOIL_DRY_PCT` "
        "(.env, default 20 %), so the web page asks to water the plants (#43). "
        "`false` if not, `null` if there is no soil value.\n\n"
        "No login needed (read-only)."
    ),
)
def get_conditions() -> dict:
    r = get_latest_reading() or {}
    return {
        "readings": r,
        "pollinator_conditions": pollinator_level(
            r.get("temperature_c"), r.get("light_pct"), r.get("humidity_pct")
        ),
        "air_quality": air_quality_level(r.get("tvoc_ppb"), r.get("eco2_ppm")),
        "soil_dry": soil_is_dry(r.get("soil_moisture_pct"), settings.soil_dry_pct),
    }


@app.get(
    "/api/dashboard",
    tags=["web page"],
    summary="Dashboard data: live readings, presses per day, and conditions over time",
    description=(
        "Returns `latest` sensor readings for live gauges, `presses_per_day`, "
        "and `conditions` time series for the selected `range` (`24h`, `7d`, `30d`).\n\n"
        "No login needed (read-only)."
    ),
    responses=DATABASE_DOWN_RESPONSE,
)
def get_dashboard(range: str = "24h") -> dict:
    if range not in {"24h", "7d", "30d"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid range. Use one of: 24h, 7d, 30d.",
        )

    # Database down: StorageUnavailable -> 503 (see the handler above),
    # so the page can show "database not answering" instead of empty charts.
    latest = get_latest_reading()
    presses_per_day = storage.get_presses_per_day(settings.station_id, range)
    conditions = storage.get_environment_series(settings.station_id, range)

    return {
        "range": range,
        "latest": latest,
        "presses_per_day": presses_per_day,
        "conditions": conditions,
    }


@app.get(
    "/report",
    response_model=ReportOut,
    tags=["web page"],
    summary="Analytics report: averages, medians and weekly trend",
    description=(
        "Report over the last `range` local days (Europe/Madrid), today included "
        "so far: `7d` or `30d` (default), or `24h` = today only (local 00:00 until "
        "now, one day: `from` = `to` = today; not the last 24 hours). Anything "
        "else → 422.\n\n"
        "Days are counted from `first_day`, the first day with any data in the "
        "range, so days before the station started don't pull the averages down.\n\n"
        "- `presses`: accepted presses: total, average and median per day, best day\n"
        "- `by_hour`: per local clock hour 0–23, median and average presses in that "
        "hour over the counted days (0 for a day without presses then; with `24h` "
        "median = average = the presses in that hour today, `null` for hours that "
        "have not started yet)\n"
        "- `daily`: per day presses, passers-by, plants (target / manual), presses "
        "per 100 passers-by and the daily average of every sensor\n"
        "- `environment_averages`: average of the daily sensor averages\n"
        "- `weekly`: Monday-start weeks with presses, passers-by, plants and "
        "`change_pct` (presses vs the week before; with `24h` only the current, "
        "partial week)\n"
        "- `plants`: totals by trigger\n\n"
        "Counts are 0 when nothing was counted; averages are `null` when there "
        "is no data. No uptime numbers: station status has no history.\n\n"
        "No login needed (read-only)."
    ),
    responses=DATABASE_DOWN_RESPONSE,
)
def get_report(
    report_range: Literal["24h", "7d", "30d"] = Query(
        analytics.DEFAULT_REPORT_RANGE, alias="range",
        description="24h (today since local midnight), 7d or 30d.",
    ),
) -> ReportOut:
    now = now_utc()
    _, _, start_utc = analytics.report_window(now, analytics.REPORT_RANGES[report_range])
    # Database down: StorageUnavailable -> 503 (see the handler above).
    rows = storage.get_report_rows(settings.station_id, start_utc)
    return ReportOut(**analytics.build_report(report_range, now, **rows))


@app.get(
    "/pi-status",
    response_model=PiStatusOut,
    tags=["web page"],
    summary="Latest Pi health: CPU temperature, load, disk",
    description=(
        "Newest values from the Pi status script (cron every 5 min, MQTT "
        "`pi_health`, stored in InfluxDB `pi_status`): `cpu_temp_c`, "
        "`cpu_load_1m`, `disk_used_pct` and their `timestamp`. All `null` "
        "until the first message is stored.\n\n"
        "No login needed (read-only)."
    ),
    responses=DATABASE_DOWN_RESPONSE,
)
def get_pi_status() -> PiStatusOut:
    latest = storage.get_latest_pi_status(settings.station_id) or {}
    return PiStatusOut(
        timestamp=latest.get("time"),
        cpu_temp_c=latest.get("cpu_temp_c"),
        cpu_load_1m=latest.get("cpu_load_1m"),
        disk_used_pct=latest.get("disk_used_pct"),
    )

@app.get(
    "/air-quality",
    response_model=AirQualityOut,
    tags=["web page"],
    summary="Official outdoor air quality near Deusto (Open Data Euskadi)",
    description=(
        "Newest hourly official air quality of the station `OFFICIAL_AQ_STATION` "
        "(default `60` = MAZARREDO, Bilbao) from Open Data Euskadi (#47): the "
        "station's level (e.g. `Muy buena`, `Buena`) and the pollutant values. "
        "Kept in memory for `AQ_CACHE_SECONDS` (default 1800).\n\n"
        "Open Data Euskadi down or slow: the last value with `stale: true`, or "
        "`available: false` with `error` if there is none yet. Still `200`: "
        "the official data is extra information. A failed fetch is not retried "
        "for 2 min.\n\n"
        "Official outdoor data, published hourly with a delay of a few hours: "
        "not directly comparable to the station's own sensor.\n\n"
        "No login needed (read-only)."
    ),
)
def get_air_quality() -> AirQualityOut:
    data = air_quality.get_official_air_quality(
        url=settings.official_aq_url,
        station=settings.official_aq_station,
        cache_seconds=settings.aq_cache_seconds,
    )
    return AirQualityOut(**data)


@app.get(
    "/weather",
    response_model=WeatherOut,
    tags=["web page"],
    summary="Outdoor weather from Open-Meteo (newest cached value)",
    description=(
        "Newest outdoor weather the back end fetched from Open-Meteo (#36): "
        "temperature, humidity, precipitation, wind, cloud cover, WMO weather "
        "code, day / night, `observed_at` and `fetched_at` (UTC). Refreshed in "
        "the background every `WEATHER_REFRESH_SECONDS` (default 15 min); this "
        "endpoint only reads the cache and never calls Open-Meteo.\n\n"
        "`stale`: `true` if the values are older than 1 hour. Nothing fetched "
        "yet (just started, no internet, or `WEATHER_ENABLED=false`): still "
        "200, all values `null` and `stale: true`. The weather is extra "
        "information, not a reason for an error.\n\n"
        "The page must show `attribution` (\"Weather data by Open-Meteo.com\") "
        "with a link to `attribution_url`.\n\n"
        "No login needed (read-only)."
    ),
)
def get_weather() -> WeatherOut:
    cached = weather.latest()
    attribution = {
        "source": weather.SOURCE,
        "attribution": weather.ATTRIBUTION,
        "attribution_url": weather.ATTRIBUTION_URL,
    }
    if cached is None:
        return WeatherOut(
            temp_c=None,
            humidity_pct=None,
            precipitation_mm=None,
            wind_kmh=None,
            cloud_cover_pct=None,
            weather_code=None,
            is_day=None,
            observed_at=None,
            fetched_at=None,
            stale=True,
            **attribution,
        )
    value, fetched_at = cached
    return WeatherOut(
        temp_c=value.temp_c,
        humidity_pct=value.humidity_pct,
        precipitation_mm=value.precipitation_mm,
        wind_kmh=value.wind_kmh,
        cloud_cover_pct=value.cloud_cover_pct,
        weather_code=value.weather_code,
        is_day=value.is_day,
        observed_at=value.observed_at,
        fetched_at=fetched_at,
        stale=not weather.is_fresh(fetched_at, weather.now_utc()),
        **attribution,
    )


# Operations (#60): login, manual unlock, action log

# Shown on /docs for login, logout and session.
SESSION_TEXT = (
    "One shared login for operators and partners (username + password hash "
    "in `.env`). After `POST /login` the browser keeps the cookie `session` "
    "(HttpOnly, SameSite=Strict, 8 h) and sends it with every request to "
    "this server: the page calls `fetch()` with `credentials: \"same-origin\"` "
    "(the default). Sessions are kept in memory: a back end restart logs "
    "everyone out."
)


@app.post(
    "/login",
    response_model=SessionOut,
    tags=["operations"],
    summary="Log in (shared login)",
    description=(
        "Body: `{\"username\": ..., \"password\": ...}`. Right → `{\"logged_in\": true}` "
        "and the cookie `session`. Wrong username or password → 401 with the "
        "same message for both.\n\n" + SESSION_TEXT
    ),
    responses={
        401: {
            "description": "Wrong username or password (or no login set up in `.env`).",
            "content": {"application/json": {"example": {"detail": "Wrong username or password"}}},
        }
    },
)
def login(credentials: LoginIn, response: Response) -> SessionOut:
    if not auth.check_credentials(credentials.username, credentials.password):
        # Neither the password nor the username in the log: someone may
        # have typed the password into the username field.
        log.warning("Login failed: wrong username or password")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Wrong username or password"
        )
    auth.set_session_cookie(response, auth.create_session())
    log.info("Login ok, new session started")
    return SessionOut(logged_in=True)


@app.post(
    "/logout",
    response_model=SessionOut,
    tags=["operations"],
    summary="Log out",
    description=(
        "Ends the session and deletes the cookie. Always 200 "
        "`{\"logged_in\": false}`, also when not logged in.\n\n" + SESSION_TEXT
    ),
)
def logout(response: Response, session: Optional[str] = Cookie(default=None)) -> SessionOut:
    auth.end_session(session)
    auth.clear_session_cookie(response)
    return SessionOut(logged_in=False)


@app.get(
    "/session",
    response_model=SessionOut,
    tags=["operations"],
    summary="Am I logged in?",
    description=(
        "`{\"logged_in\": true}` or `{\"logged_in\": false}`, so the page "
        "knows whether to show the login form. No login needed.\n\n" + SESSION_TEXT
    ),
)
def get_session(session: Optional[str] = Cookie(default=None)) -> SessionOut:
    return SessionOut(logged_in=auth.is_logged_in(session))


@app.post(
    "/locker/unlock",
    response_model=UnlockOut,
    tags=["operations"],
    summary="Open the plant cupboard (manual unlock)",
    description=(
        "Sends the MQTT unlock command (`cmd/unlock`, `trigger: manual`); the "
        "device opens the latch and locks it again after "
        "`LATCH_RELOCK_SECONDS` (default 60 s). Logged in "
        "`operator_actions` (`action: locker_unlock`), and stored as a "
        "`rewards` point (`trigger: manual`) with `presses_in_cycle` = the "
        "count at the moment of the unlock (can be 0 or less than the target) "
        "and `presses_per_plant` = the target of the current round.\n\n"
        "Does NOT change the progress toward the next plant (count stays as it is).\n\n"
        "503 if the MQTT broker is not connected (nothing sent, nothing stored). "
        "If the `rewards` point or the log entry cannot be written (InfluxDB "
        "down), the answer is still 200: the cupboard was already opened.\n\n"
        "**Login required** (`POST /login`), else 401."
    ),
    responses={
        **LOGIN_REQUIRED_RESPONSE,
        503: {
            "description": "MQTT broker not connected: the unlock was NOT sent.",
            "content": {
                "application/json": {
                    "example": {"detail": "Broker not connected, unlock not sent"}
                }
            },
        },
    },
    dependencies=[Depends(auth.require_login)],
)
def unlock_locker() -> UnlockOut:
    station_id = settings.station_id
    command_id = mqtt.send_unlock("manual")
    if not command_id:
        # Not queued (see mqtt._publish): a late unlock could open the
        # cupboard when nobody is there. The operator can try again.
        log.warning("Manual unlock not sent: broker not connected")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Broker not connected, unlock not sent",
        )
    log.info("Manual unlock sent (%s)", command_id)

    # A manual unlock is an operator action, not a plant earned by presses:
    # the progress count and the LED bar stay as they are.

    # A `rewards` point for every unlock command SENT (#41, #111), here with
    # trigger "manual". presses_in_cycle = the count at this moment (can be 0
    # or less than the target), presses_per_plant = the current round's target.
    # The cupboard is already opening, so a database problem never becomes an
    # error answer: log it and go on. get_progress is inside the try because
    # it reads InfluxDB the first time it is used (e.g. after a restart).
    try:
        count, round_target = storage.get_progress(station_id)
        storage.save_reward(station_id, "manual", count, round_target)
    except storage.StorageUnavailable as error:
        log.error("Manual unlock %s sent but rewards point not saved: %s", command_id, error)

    # Written even if the rewards point above failed: the two are independent.
    try:
        storage.save_operator_action(station_id, "locker_unlock", "manual unlock")
    except storage.StorageUnavailable as error:
        # The command is already sent and the cupboard opens: answering an
        # error now would make the operator press again. So log it and answer 200.
        log.error("Manual unlock %s sent, but not logged in operator_actions: %s", command_id, error)
    return UnlockOut(sent=True, command_id=command_id)


@app.get(
    "/operator-actions",
    response_model=List[OperatorActionOut],
    tags=["operations"],
    summary="Latest operator actions (settings changes, manual unlocks)",
    description=(
        "Newest first, from InfluxDB `operator_actions`: `timestamp` (UTC), "
        "`action` (`settings_change` / `locker_unlock`) and `detail`. "
        "`limit`: 1 to 100 (default 20), else 422. What and when only, not "
        "who (the login is shared).\n\n"
        "**Login required** (`POST /login`), else 401."
    ),
    responses={**LOGIN_REQUIRED_RESPONSE, **DATABASE_DOWN_RESPONSE},
    dependencies=[Depends(auth.require_login)],
)
def get_operator_actions(
    limit: int = Query(20, ge=1, le=100, description="How many actions, 1 to 100."),
) -> List[OperatorActionOut]:
    rows = storage.get_operator_actions(settings.station_id, limit)
    return [OperatorActionOut(**row) for row in rows]


# Settings (#27): cooldown, daily cap, presses per plant

# Shown on /docs for both settings endpoints.
SETTINGS_TEXT = (
    "Current values = newest point of the InfluxDB measurement `settings`. "
    "On the very first use the start values from `.env` are stored "
    "(`source: env`); after that InfluxDB wins and later changes to `.env` "
    "are ignored.\n\n"
    "`presses_per_plant` is the stored setting, `presses_per_plant_active` "
    "the target of the round in progress. A new `presses_per_plant` applies "
    "from the next round (after the next plant, or right away when the count "
    "is 0). `cooldown_s` and `daily_cap` apply to the next press.\n\n"
    "**Login required** (`POST /login`), else 401."
)


def _settings_out(station_id: str) -> SettingsOut:
    """The answer of GET and PUT /settings: stored setting + active target."""
    current = storage.get_current_settings(station_id)
    _, active_target = storage.get_progress(station_id)
    return SettingsOut(
        cooldown_s=current.cooldown_s,
        daily_cap=current.daily_cap,
        presses_per_plant=current.presses_per_plant,
        presses_per_plant_active=active_target,
        source=current.source,
        changed_at=current.changed_at,
    )


@app.get(
    "/settings",
    response_model=SettingsOut,
    tags=["operations"],
    summary="Current settings: cooldown, daily cap, presses per plant",
    description=SETTINGS_TEXT,
    responses={**LOGIN_REQUIRED_RESPONSE, **DATABASE_DOWN_RESPONSE},
    dependencies=[Depends(auth.require_login)],
)
def get_settings() -> SettingsOut:
    return _settings_out(settings.station_id)


@app.put(
    "/settings",
    response_model=SettingsOut,
    tags=["operations"],
    summary="Change cooldown, daily cap and/or presses per plant",
    description=(
        "Send any of the three values; the others stay as they are.\n\n"
        "Allowed: `cooldown_s` >= 1 (InfluxDB keeps whole seconds, and the "
        "duplicate check #81 needs accepted presses in different seconds), "
        "`daily_cap` >= 1, `presses_per_plant` 1 to 10 (the LED bar has 10 "
        "LEDs). Other values, an unknown field or an empty body → 422, "
        "nothing stored. A daily cap below today's accepted presses means "
        "every further press today gets `daily_cap`.\n\n"
        "Stores a new `settings` point (`source: web`) and an "
        "`operator_actions` point (`action: settings_change`). Answers with "
        "the new settings. If the values sent are the same as the current "
        "ones, nothing is stored and the answer is the same as GET. If the count is 0, a new `presses_per_plant` applies "
        "right away and the LED bar gets level 0 with the new max.\n\n"
        + SETTINGS_TEXT
    ),
    responses={**LOGIN_REQUIRED_RESPONSE, **DATABASE_DOWN_RESPONSE},
    dependencies=[Depends(auth.require_login)],
)
def put_settings(change: SettingsIn) -> SettingsOut:
    station_id = settings.station_id
    # Read settings and progress BEFORE writing: both may need the database
    # (first use). If it is down we answer 503 before anything is stored,
    # instead of storing the change and then failing.
    old = storage.get_current_settings(station_id)
    storage.get_progress(station_id)

    new = storage.change_settings(
        station_id,
        cooldown_s=change.cooldown_s,
        daily_cap=change.daily_cap,
        presses_per_plant=change.presses_per_plant,
    )

    answer = _settings_out(station_id)  # from memory now, no query
    # Count 0 = no round started: the new target is active at once. Tell
    # the device the new max (issue #28). Level 0 = the bar stays empty.
    # With count > 0 nothing changes on the bar until the plant is earned;
    # the LED 0 after that unlock carries the new max (see post_press).
    if new.presses_per_plant != old.presses_per_plant:
        count, active_target = storage.get_progress(station_id)
        if count == 0:
            mqtt.send_led(0, active_target)
    return answer


# Web page

# Serve the files in frontend/ at "/" (html=True: "/" shows index.html).
# AFTER endpoints above: FastAPI checks routes in order,
# and a mount at "/" would otherwise catch every request.
app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
