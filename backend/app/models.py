"""Pydantic models: the shape of the JSON the API receives and sends.

The fields follow docs/data-model.md exactly (snake_case, unit in the name).

FastAPI checks every request body against these classes.
If a field has the wrong type (e.g. "temperature_c": "warm"), FastAPI answers
with 422 Unprocessable Entity and a message saying which field is wrong,
before code runs. The same classes also build the /docs page.

Sensor fields are all optional and may be `null`: a sensor that fails sends
`null` (not 0), and a timed reading only contains the sensors read at that moment.
"""

from datetime import date, datetime, timezone
from typing import Dict, List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Example messages, copied from docs/data-model.md. Shown on the /docs page.
PRESS_EXAMPLE = {
    "station_id": "deusto-ria-01",
    "timestamp": "2026-11-20T11:42:05Z",
    "press_id": "3f6c2a9e-8b1d-4e7a-9c55-0d2b7e41a6f3",
    "temperature_c": 17.4,
    "humidity_pct": 62.0,
    "light_pct": 71.3,
    "pressure_hpa": 1016.8,
    "soil_moisture_pct": 38.5,
    "tvoc_ppb": 120,
    "eco2_ppm": 450,
    "motion_count_10min": 14,
}

READING_EXAMPLE = {
    "station_id": "deusto-ria-01",
    "timestamp": "2026-11-20T11:45:00Z",
    "temperature_c": 17.6,
    "humidity_pct": 61.5,
    "light_pct": 69.8,
    "pressure_hpa": 1016.7,
    "soil_moisture_pct": 38.4,
    "tvoc_ppb": 115,
    "eco2_ppm": 445,
    "motion_count": 9,
    "interval_s": 600,
}



# Messages in (device / Pi to back end, over REST or MQTT)


class StationMessage(BaseModel):
    """Fields EVERY incoming message has: station_id and timestamp.

    Not used on its own: the REST and MQTT messages below build on it, so the
    timestamp is turned into UTC in one place only.
    """

    # extra="forbid": an unknown field (e.g. a typo like "temp_c") is an error
    # instead of being silently ignored.
    model_config = ConfigDict(extra="forbid")

    station_id: str = Field(description="Station that sent the message.")
    timestamp: datetime = Field(
        description="When it happened. ISO 8601, UTC, with Z, e.g. 2026-11-20T11:42:05Z."
    )

    @field_validator("timestamp")
    @classmethod
    def timestamp_in_utc(cls, value: Optional[datetime]) -> Optional[datetime]:
        """Make every timestamp a UTC time.

        "...Z" already is UTC. A timestamp without a time zone is taken as UTC.
        One with another offset (e.g. +01:00) is converted to UTC.
        This way the rules can always compare timestamps safely.
        None only gets here for StationStatusIn (optional timestamp), kept as is.
        """
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class SensorMessage(StationMessage):
    """Fields shared by a press and a timed reading.

    Not used as a request body on its own: PressIn and ReadingIn build on it.
    """

    # Optional[float] = None means: a number, or null, or left out.
    temperature_c: Optional[float] = Field(None, description="Temperature, °C.")
    humidity_pct: Optional[float] = Field(None, description="Relative humidity, %.")
    light_pct: Optional[float] = Field(
        None, description="Light, % of sensor range (0 = dark, 100 = full sun)."
    )
    pressure_hpa: Optional[float] = Field(None, description="Air pressure, hPa.")
    soil_moisture_pct: Optional[float] = Field(
        None, description="Soil moisture, % (0 = dry, 100 = wet)."
    )
    tvoc_ppb: Optional[int] = Field(None, description="TVOC from the SGP30, ppb.")
    eco2_ppm: Optional[int] = Field(
        None, description="Estimated CO2 (eCO2) from the SGP30, ppm."
    )


class PressIn(SensorMessage):
    """Body of `POST /presses`: one button press with all readings."""

    model_config = ConfigDict(json_schema_extra={"examples": [PRESS_EXAMPLE]})

    # Optional: a press without press_id (old device code, curl) still works,
    # it just can't be recognised as a resend.
    press_id: Optional[UUID] = Field(
        None,
        description="Unique id of this press (UUID), made by the device. "
        "Kept the same when the device sends the press again, so the back end "
        "can recognise the resend.",
    )
    motion_count_10min: Optional[int] = Field(
        None, ge=0, description="Passers-by counted by the ultrasonic sensor in the last 10 minutes (#88)."
    )


class ReadingIn(SensorMessage):
    """Body of `POST /readings`: a timed sensor reading."""

    model_config = ConfigDict(json_schema_extra={"examples": [READING_EXAMPLE]})

    motion_count: Optional[int] = Field(
        None, ge=0, description="Passers-by counted by the ultrasonic sensor during the interval (#88)."
    )
    interval_s: Optional[int] = Field(
        None, ge=0, description="Length of the counting interval, seconds."
    )


# MQTT messages (checked by mqtt.py, not by FastAPI). Formats: docs/data-model.md.

LockerValue = Literal["locked", "open"]


class StationStatusIn(StationMessage):
    """Topic pollinator/<station_id>/status: device script online? locker open?

    Also the device script's MQTT last will: {"station_id", "online": false}
    only. The will is set once at connect time, so it has no timestamp and no
    locker. Both are optional here; mqtt.py fills them in (receive time, last
    known locker).
    """

    timestamp: Optional[datetime] = Field(
        None, description="When it happened (UTC). Missing in the last will."
    )
    online: bool
    locker: Optional[LockerValue] = None


class PiHealthIn(StationMessage):
    """Topic pollinator/<station_id>/pi_health: sent by the Pi status script (cron)."""

    # Required numbers: a Pi health message without them is useless.
    cpu_temp_c: float
    cpu_load_1m: float
    disk_used_pct: float



# Responses (back end to device script / web page)


# The three possible results of a press. Literal = only exact strings.
PressResultValue = Literal["accepted", "cooldown", "daily_cap"]


class PressOut(BaseModel):
    """Answer to `POST /presses`."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [{"result": "accepted", "count": 7, "presses_per_plant": 10}]
        }
    )

    result: PressResultValue = Field(
        description="accepted, or why the press did not count (cooldown / daily_cap)."
    )
    count: int = Field(
        description="Accepted presses in the current cycle, after this press. "
        "Equal to presses_per_plant on the press that unlocks a plant."
    )
    presses_per_plant: int = Field(description="Accepted presses needed for one plant.")


class ReadingOut(BaseModel):
    """Answer to `POST /readings`."""

    model_config = ConfigDict(json_schema_extra={"examples": [{"status": "received"}]})

    status: Literal["received"]


class StatusOut(BaseModel):
    """Answer to `GET /status`: progress toward the next plant, and station status.

    online / locker / status_time come from the newest MQTT status message.
    """

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "count": 7,
                    "presses_per_plant": 10,
                    "last_press": "2026-11-20T11:42:05Z",
                    "presses_today": 3,
                    "online": True,
                    "locker": "locked",
                    "status_time": "2026-11-20T11:58:13Z",
                }
            ]
        }
    )

    count: int = Field(description="Accepted presses in the current cycle.")
    presses_per_plant: int = Field(description="Accepted presses needed for one plant.")
    last_press: Optional[datetime] = Field(
        description="Time of the newest accepted press (UTC), or null if there is none yet."
    )
    presses_today: int = Field(
        description="Accepted presses since local midnight (Europe/Madrid). "
        "The same day as the daily cap."
    )
    online: Optional[bool] = Field(
        description="Device script online (from MQTT status), or null if no status "
        "has arrived yet since the back end started."
    )
    locker: Optional[LockerValue] = Field(
        description="Plant cupboard: locked / open, or null if no status yet."
    )
    status_time: Optional[datetime] = Field(
        description="Timestamp of the newest status message, or the time the back end "
        "received it if the message had none (e.g. the device's last will). "
        "UTC, or null if no status yet."
    )

class PiStatusOut(BaseModel):
    """Answer to `GET /pi-status`: the newest Pi health message (Pi status script, #38).

    All fields are null until the first message is stored.
    """

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "timestamp": "2026-11-20T12:00:00Z",
                    "cpu_temp_c": 52.3,
                    "cpu_load_1m": 0.41,
                    "disk_used_pct": 23.7,
                }
            ]
        }
    )

    timestamp: Optional[datetime] = Field(
        description="When the Pi measured the values (UTC), or null if none stored yet."
    )
    cpu_temp_c: Optional[float] = Field(description="CPU temperature, °C.")
    cpu_load_1m: Optional[float] = Field(
        description="Load average over 1 minute (running processes; the Pi 5 has 4 cores)."
    )
    disk_used_pct: Optional[float] = Field(description="SD card in use, %.")


class WeatherOut(BaseModel):
    """Answer to `GET /weather`: newest outdoor weather from Open-Meteo (#36).

    The values are null until the first fetch worked (then `stale` is true).
    """

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "temp_c": 13.2,
                    "humidity_pct": 81.0,
                    "precipitation_mm": 0.3,
                    "wind_kmh": 11.5,
                    "cloud_cover_pct": 92.0,
                    "weather_code": 61,
                    "is_day": True,
                    "observed_at": "2026-12-07T13:45:00Z",
                    "fetched_at": "2026-12-07T13:52:10Z",
                    "stale": False,
                    "source": "Open-Meteo",
                    "attribution": "Weather data by Open-Meteo.com",
                    "attribution_url": "https://open-meteo.com/",
                }
            ]
        }
    )

    temp_c: Optional[float] = Field(description="Air temperature at 2 m, °C.")
    humidity_pct: Optional[float] = Field(description="Relative humidity at 2 m, %.")
    precipitation_mm: Optional[float] = Field(
        description="Rain + showers + snow in the preceding 15 min, mm."
    )
    wind_kmh: Optional[float] = Field(description="Wind speed at 10 m, km/h.")
    cloud_cover_pct: Optional[float] = Field(description="Cloud cover, %.")
    weather_code: Optional[int] = Field(
        description="WMO weather code, e.g. 0 = clear sky, 3 = overcast, 61 = slight rain."
    )
    is_day: Optional[bool] = Field(description="True between sunrise and sunset.")
    observed_at: Optional[datetime] = Field(
        description="When Open-Meteo observed the values (UTC), or null if none fetched yet."
    )
    fetched_at: Optional[datetime] = Field(
        description="When the back end fetched them (UTC), or null if none fetched yet."
    )
    stale: bool = Field(
        description="True if the values are older than 1 hour, or none fetched yet."
    )
    source: Literal["Open-Meteo"] = Field(description="Where the weather comes from.")
    attribution: str = Field(description="Text the page must show next to the weather.")
    attribution_url: str = Field(description="Link for the attribution text.")

# Settings (#27): changed on the web page with PUT /settings

# The LED bar used in the MVP has 10 LEDs (docs/wiring.md, device/sensors.py BAR_SEGMENTS).
# The device could scale a larger target, but then some presses would light
# no new LED, and visitors would think the press did not count.
MAX_PRESSES_PER_PLANT = 10


class SettingsIn(BaseModel):
    """Body of `PUT /settings`: any of the three values (the others stay as they are)."""

    # extra="forbid": a typo like "cooldown" is a 422, not silently ignored.
    # strict=True on the fields below: only real whole numbers. Without it,
    # "5" or 5.0 would also be read as a number.
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"examples": [{"cooldown_s": 60}, {"presses_per_plant": 5}]},
    )

    cooldown_s: Optional[int] = Field(
        None,
        ge=1,
        strict=True,
        description="Min. seconds between two accepted presses. At least 1: InfluxDB "
        "keeps whole seconds, and the duplicate check (#81) relies on two accepted "
        "presses never being in the same second.",
    )
    daily_cap: Optional[int] = Field(
        None, ge=1, strict=True, description="Max. accepted presses per day (Europe/Madrid)."
    )
    presses_per_plant: Optional[int] = Field(
        None,
        ge=1,
        le=MAX_PRESSES_PER_PLANT,
        strict=True,
        description="Accepted presses for one plant, 1 to 10 (the LED bar has 10 LEDs). "
        "Applies from the next round.",
    )

    @model_validator(mode="after")
    def at_least_one_value(self) -> "SettingsIn":
        """An empty body ({}) changes nothing: refuse it (422) instead of storing a point."""
        if self.cooldown_s is None and self.daily_cap is None and self.presses_per_plant is None:
            raise ValueError("give at least one of cooldown_s, daily_cap, presses_per_plant")
        return self


class SettingsOut(BaseModel):
    """Answer to `GET /settings` and `PUT /settings`."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "cooldown_s": 300,
                    "daily_cap": 50,
                    "presses_per_plant": 5,
                    "presses_per_plant_active": 10,
                    "source": "web",
                    "changed_at": "2026-11-20T12:00:00Z",
                }
            ]
        }
    )

    cooldown_s: int = Field(description="Min. seconds between two accepted presses.")
    daily_cap: int = Field(description="Max. accepted presses per day (Europe/Madrid).")
    presses_per_plant: int = Field(
        description="Stored setting. Applies from the next round (next plant)."
    )
    presses_per_plant_active: int = Field(
        description="Target of the CURRENT round (what GET /status shows). Differs from "
        "presses_per_plant after a change in the middle of a round."
    )
    source: Literal["env", "web"] = Field(
        description="env = start values from .env (first start), web = changed on the web page."
    )
    changed_at: datetime = Field(description="When these settings were stored (UTC).")


class HealthOut(BaseModel):
    """Answer to `GET /health`."""

    model_config = ConfigDict(json_schema_extra={"examples": [{"status": "ok"}]})

    status: Literal["ok"]



# Operations (#60): login, manual unlock, action log


class LoginIn(BaseModel):
    """Body of `POST /login`: the shared login."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"examples": [{"username": "operator", "password": "your password"}]},
    )

    username: str
    password: str


class SessionOut(BaseModel):
    """Answer to `POST /login`, `POST /logout` and `GET /session`."""

    model_config = ConfigDict(json_schema_extra={"examples": [{"logged_in": True}]})

    logged_in: bool = Field(description="True if this browser has a valid session.")


class UnlockOut(BaseModel):
    """Answer to `POST /locker/unlock`."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [{"sent": True, "command_id": "c-8a7b6c5d4e3f42a1b0c9d8e7f6a5b4c3"}]
        }
    )

    sent: Literal[True] = Field(description="The unlock command was handed to the broker.")
    command_id: str = Field(description="ID of the MQTT unlock command (also in the device log).")


class OperatorActionOut(BaseModel):
    """One entry of `GET /operator-actions`."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "timestamp": "2026-11-20T12:00:00Z",
                    "action": "locker_unlock",
                    "detail": "manual unlock",
                }
            ]
        }
    )

    timestamp: datetime = Field(description="When it was done (UTC).")
    action: str = Field(description="`settings_change` or `locker_unlock`.")
    detail: str = Field(
        description="What exactly, e.g. `cooldown_s=60 (was 300)` or `manual unlock`."
    )


# Analytics report (#44): GET /report. Built by analytics.build_report.
# Dates are local days (Europe/Madrid), "YYYY-MM-DD". Floats have 1 decimal.
# Counts are 0 when nothing was counted; averages are null when there is no data.


class DayCountOut(BaseModel):
    """A day and its accepted presses (same names as presses_per_day in /api/dashboard)."""

    date: date
    count: int


class ReportPressesOut(BaseModel):
    """Accepted presses per day over the days counted."""

    total: int = Field(description="Accepted presses in the days counted.")
    average_per_day: Optional[float] = Field(
        description="total / days_counted. null if no day is counted."
    )
    median_per_day: Optional[float] = Field(
        description="Middle value of the daily presses (half the days had fewer, half more). "
        "null if no day is counted."
    )
    best_day: Optional[DayCountOut] = Field(
        description="Day with the most accepted presses (the earliest on a tie). null if total is 0."
    )


class ReportHourOut(BaseModel):
    """Accepted presses in one clock hour (e.g. 17 = 17:00-17:59 local), per counted day."""

    hour: int = Field(ge=0, le=23, description="Local clock hour, 0 to 23.")
    median: Optional[float] = Field(
        description="Median presses in this hour over the days counted (0 for a day without "
        "presses in it). null if no day is counted."
    )
    average: Optional[float] = Field(description="Average, same days as `median`.")


class ReportEnvironmentOut(BaseModel):
    """Average of each `environment` field. null = no reading."""

    temperature_c: Optional[float] = None
    humidity_pct: Optional[float] = None
    light_pct: Optional[float] = None
    pressure_hpa: Optional[float] = None
    soil_moisture_pct: Optional[float] = None
    tvoc_ppb: Optional[float] = None
    eco2_ppm: Optional[float] = None


class ReportDayOut(BaseModel):
    """One counted day: counts (0 if none) and the daily sensor averages (null if none)."""

    date: date
    presses: int = Field(description="Accepted presses.")
    passersby: int = Field(description="Passers-by counted (sum of footfall motion_count).")
    plants_target: int = Field(description="Plants earned by presses (rewards, trigger target).")
    plants_manual: int = Field(description="Manual unlocks (rewards, trigger manual).")
    presses_per_100_passersby: Optional[float] = Field(
        description="presses / passersby * 100. null if no passers-by were counted."
    )
    # Daily average of each sensor (same fields as ReportEnvironmentOut).
    temperature_c: Optional[float] = None
    humidity_pct: Optional[float] = None
    light_pct: Optional[float] = None
    pressure_hpa: Optional[float] = None
    soil_moisture_pct: Optional[float] = None
    tvoc_ppb: Optional[float] = None
    eco2_ppm: Optional[float] = None


class ReportWeekOut(BaseModel):
    """One Monday-to-Sunday local week (only the counted days in it)."""

    week_start: date = Field(description="The Monday.")
    days: int = Field(description="Counted days in this week, 1 to 7.")
    partial: bool = Field(
        description="True if fewer than 7 days are counted: the current week, or the first "
        "week of the range / of the data."
    )
    presses: int
    passersby: int
    plants_target: int = Field(description="Plants earned by presses (rewards, trigger target).")
    plants_manual: int = Field(description="Manual unlocks (rewards, trigger manual).")
    change_pct: Optional[float] = Field(
        description="Change in presses vs the week before, in %. Only for two full weeks: "
        "null if this week or the week before is partial (so also for the first week), "
        "or when the week before had 0 presses."
    )


class ReportPlantsOut(BaseModel):
    """Plants given out in the days counted."""

    total_target: int = Field(description="Earned by presses.")
    total_manual: int = Field(description="Manual unlocks on the web page.")


class ReportOut(BaseModel):
    """Answer to `GET /report`: averages, medians and trends (#44)."""

    range: Literal["24h", "7d", "30d"] = Field(
        description="24h = today only (local 00:00 until now), 7d / 30d = the last 7 / 30 local days."
    )
    # `from` is a Python keyword, so the field is from_ with the JSON name "from".
    from_: date = Field(alias="from", description="First day of the range (local).")
    to: date = Field(description="Last day of the range: today (local), so far.")
    first_day: Optional[date] = Field(
        description="First day with any data in the range; days are counted from here. "
        "null if there is no data."
    )
    days_counted: int = Field(description="Days from first_day to today, both included.")
    presses: ReportPressesOut
    by_hour: List[ReportHourOut] = Field(description="24 entries, hour 0 to 23.")
    daily: List[ReportDayOut] = Field(description="One entry per counted day, oldest first.")
    environment_averages: ReportEnvironmentOut = Field(
        description="Average of the daily averages (every day weighs the same)."
    )
    weekly: List[ReportWeekOut] = Field(description="Oldest first.")
    plants: ReportPlantsOut


# Official outdoor air quality (#47): GET /air-quality


class AirQualityOut(BaseModel):
    """Answer to `GET /air-quality`: newest official air quality from Open Data Euskadi."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "available": True,
                    "station": "MAZARREDO",
                    "level": "Muy buena",
                    "measured_at": "2026-12-07T14:00:00Z",
                    "pollutants": {"NO2": 26.0, "PM10": 11.0, "PM2,5": 9.0, "SO2": 5.0},
                    "cached": False,
                    "stale": False,
                    "error": None,
                    "disclaimer": "Official outdoor air quality data provided by Open Data Euskadi ...",
                }
            ]
        }
    )

    available: bool = Field(description="True if there is a value (fresh or old).")
    station: Optional[str] = Field(default=None, description="Station name, e.g. MAZARREDO.")
    level: Optional[str] = Field(
        default=None, description="Official level of the station, in Spanish (e.g. Muy buena, Buena, Regular)."
    )
    measured_at: Optional[str] = Field(default=None, description="Hour of the value (UTC), as sent by Open Data Euskadi.")
    pollutants: Dict[str, float] = Field(default_factory=dict, description="Pollutant name -> value (µg/m3, CO in mg/m3).")
    cached: bool = Field(default=False, description="True if the answer comes from the cache.")
    stale: bool = Field(default=False, description="True if the newest fetch failed and an older value is shown.")
    error: Optional[str] = Field(default=None, description="Why there is no fresh value, else null.")
    disclaimer: str = Field(description="Text the page should show next to the value.")