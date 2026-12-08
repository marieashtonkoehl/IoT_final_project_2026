"""Backend keeps data in InfluxDB 2 (bucket `pollinator`).

Measurements, tags, fields and field types: docs/data-model.md.

main.py only calls the functions at the bottom of this file
(get_last_accepted_time, save_press, ...). Inside, they use a "store":

- InfluxStore: the real database. Used when the back end runs.
- MemoryStore: a list in memory. Used by the tests, so they run without
  InfluxDB. It answers the same questions in the same way.

Both stores get the same "records" (built by press_record / reading_records),
so the tests check exactly what is written to InfluxDB.

A record is a plain dict, the format the InfluxDB client understands:
    {"measurement": "presses",
     "tags": {"station_id": "deusto-ria-01", "result": "accepted"},
     "fields": {"count": 1, "progress_count": 7, "press_id": "3f6c2a9e-...", ...},
     "time": datetime(2026, 11, 20, 11, 42, 5, tzinfo=timezone.utc)}
"""

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from influxdb_client import InfluxDBClient, Point, WritePrecision
from influxdb_client.client.exceptions import InfluxDBError
from influxdb_client.client.write_api import SYNCHRONOUS
from influxdb_client.rest import ApiException
from urllib3.exceptions import HTTPError

from app.config import settings
from app.models import PiHealthIn, PressIn, ReadingIn
from app.rules import LOCAL_TZ  # the "day" of the daily cap: Europe/Madrid
from app.rules import start_of_local_day_utc

log = logging.getLogger(__name__)


def now_utc() -> datetime:
    """Server clock. A function so the tests can replace it (conftest `clock`)."""
    return datetime.now(timezone.utc)


class StorageUnavailable(Exception):
    """The database could not be reached, or refused the request.

    main.py turns this into a 503 answer instead of a crash (500).
    """



# Field types (from docs/data-model.md)

# InfluxDB fixes the type of a field the first time it is written. If the
# same field later arrives as another type (e.g. humidity 62 as an int after
# 61.5 as a float), the whole write is rejected. So we always cast.
FLOAT_FIELDS = {
    "temperature_c",
    "humidity_pct",
    "light_pct",
    "pressure_hpa",
    "soil_moisture_pct",
    "cpu_temp_c",
    "cpu_load_1m",
    "disk_used_pct",
    # `weather` (#36)
    "temp_c",
    "precipitation_mm",
    "wind_kmh",
    "cloud_cover_pct",
    # weather stored with a press (#36)
    "weather_temp_c",
    "weather_precipitation_mm",
    "weather_wind_kmh",
}
INT_FIELDS = {
    "tvoc_ppb",
    "eco2_ppm",
    "motion_count_10min",
    "motion_count",
    "interval_s",
    "count",
    "progress_count",
    # `presses` (target of the round) and `settings`
    "presses_per_plant",
    "cooldown_s",
    "daily_cap",
    # `rewards` (#41)
    "presses_in_cycle",
    # `weather` and `presses` (#36): WMO weather code, e.g. 61 = slight rain
    "weather_code",
}
BOOL_FIELDS = {
    "is_day",  # `weather` (#36)
}

# The two ways a plant can be earned (tag `trigger` of `rewards`).
REWARD_TRIGGERS = {"target", "manual"}

# The three editable settings (#27), in the order they are shown.
SETTINGS_FIELDS = ["cooldown_s", "daily_cap", "presses_per_plant"]

# Sensor values that go to `environment` (from a timed reading).
ENVIRONMENT_FIELDS = [
    "temperature_c",
    "humidity_pct",
    "light_pct",
    "pressure_hpa",
    "soil_moisture_pct",
    "tvoc_ppb",
    "eco2_ppm",
]
FOOTFALL_FIELDS = ["motion_count", "interval_s"]

# Sensor values stored with every press (all environment ones + PIR count).
PRESS_SENSOR_FIELDS = ENVIRONMENT_FIELDS + ["motion_count_10min"]

# Pi health values (from MQTT) that go to `pi_status`.
PI_STATUS_FIELDS = ["cpu_temp_c", "cpu_load_1m", "disk_used_pct"]

# Outdoor weather from Open-Meteo (#36) that goes to `weather`.
# Same names as the attributes of weather.Weather.
WEATHER_FIELDS = [
    "temp_c",
    "humidity_pct",
    "precipitation_mm",
    "wind_kmh",
    "cloud_cover_pct",
    "weather_code",
    "is_day",
]

# Weather stored with a press (#36): field on `presses` -> weather.Weather attribute.
# Only the values useful to compare with pollinator activity.
PRESS_WEATHER_FIELDS = {
    "weather_temp_c": "temp_c",
    "weather_precipitation_mm": "precipitation_mm",
    "weather_wind_kmh": "wind_kmh",
    "weather_code": "weather_code",
}



# Building records (no database needed, easy to test)


def clean_fields(values: Dict[str, object]) -> Dict[str, object]:
    """Leave out null values and give every field its fixed type.

    InfluxDB can't store null, so a failed sensor (None) is simply missing
    from the point. The other fields are written as usual.
    """
    fields: Dict[str, object] = {}
    for name, value in values.items():
        if value is None:
            continue
        if name in FLOAT_FIELDS:
            fields[name] = float(value)  # 62 -> 62.0
        elif name in INT_FIELDS:
            fields[name] = int(value)
        elif name in BOOL_FIELDS:
            fields[name] = bool(value)
        else:
            # A field that is not in the tables above is a bug in this file.
            raise ValueError(f"No type known for field '{name}'")
    return fields


def press_record(
    press: PressIn, result: str, progress_count: int, presses_per_plant: int, weather=None
) -> dict:
    """The `presses` point for one press. Written for EVERY press,
    accepted or rejected (the `result` tag says which).

    progress_count = accepted presses in the cycle after this press. On the
    press that earns a plant this is presses_per_plant (e.g. 10).
    presses_per_plant = the target of the round this press belongs to. A
    change on the web page only applies from the next round, so after a
    restart the back end needs to know the target of the CURRENT round,
    not the newest setting (see restore_progress).
    weather = a weather.Weather to add as weather_* fields (#36), or None
    (no fresh weather): then the point is exactly as without weather.
    """
    values = {name: getattr(press, name) for name in PRESS_SENSOR_FIELDS}
    values["count"] = 1  # always 1, so InfluxDB can sum presses per hour/day
    values["progress_count"] = progress_count
    values["presses_per_plant"] = presses_per_plant
    if weather is not None:
        for field_name, attribute in PRESS_WEATHER_FIELDS.items():
            values[field_name] = getattr(weather, attribute)
    fields = clean_fields(values)
    # press_id is a FIELD, not a tag: it is different for every press, and
    # every new tag value starts a new series (one series per press would make
    # InfluxDB slow). Stored as text; left out if the device sent none.
    if press.press_id is not None:
        fields["press_id"] = str(press.press_id)
    return {
        "measurement": "presses",
        "tags": {"station_id": press.station_id, "result": result},
        "fields": fields,
        "time": press.timestamp,
    }


def reading_records(reading: ReadingIn) -> List[dict]:
    """The points for one timed reading: `environment` and/or `footfall`.

    A measurement is skipped when it would have no fields (e.g. a reading
    with only a PIR count gives no `environment` point). InfluxDB can't
    store a point without fields.
    """
    records = []
    for measurement, names in [
        ("environment", ENVIRONMENT_FIELDS),
        ("footfall", FOOTFALL_FIELDS),
    ]:
        fields = clean_fields({name: getattr(reading, name) for name in names})
        if measurement == "footfall" and "motion_count" not in fields:
            # interval_s alone means nothing without a count.
            continue
        if fields:
            records.append(
                {
                    "measurement": measurement,
                    "tags": {"station_id": reading.station_id},
                    "fields": fields,
                    "time": reading.timestamp,
                }
            )
    return records


def pi_status_record(health: PiHealthIn) -> dict:
    """The `pi_status` point for one Pi health message (MQTT, every 5 min)."""
    return {
        "measurement": "pi_status",
        "tags": {"station_id": health.station_id},
        "fields": clean_fields({name: getattr(health, name) for name in PI_STATUS_FIELDS}),
        "time": health.timestamp,
    }


def weather_record(station_id: str, weather) -> dict:
    """The `weather` point for one Open-Meteo value (#36), every 15 min.

    weather = a weather.Weather. Time = when Open-Meteo observed it
    (observed_at), not when we fetched it: fetching the same value twice
    writes the same point again, not a second one.
    """
    return {
        "measurement": "weather",
        "tags": {"station_id": station_id},
        "fields": clean_fields({name: getattr(weather, name) for name in WEATHER_FIELDS}),
        "time": weather.observed_at,
    }


def settings_record(
    station_id: str, values: Dict[str, int], source: str, time: datetime
) -> dict:
    """The `settings` point: always all three values (the newest point is the
    current setting). source: "env" (start values from .env) or "web"."""
    return {
        "measurement": "settings",
        "tags": {"station_id": station_id, "source": source},
        "fields": clean_fields({name: values[name] for name in SETTINGS_FIELDS}),
        "time": time,
    }


def operator_action_record(station_id: str, action: str, detail: str, time: datetime) -> dict:
    """The `operator_actions` point: what was done and when (not who, the login is shared)."""
    return {
        "measurement": "operator_actions",
        "tags": {"station_id": station_id, "action": action},
        # Text field, like press_id: not in INT_FIELDS / FLOAT_FIELDS on purpose.
        "fields": {"detail": detail},
        "time": time,
    }


def reward_record(
    station_id: str, trigger: str, presses_in_cycle: int, presses_per_plant: int, time: datetime
) -> dict:
    """The `rewards` point: one unlock command sent (#41).

    trigger: "target" (count reached) or "manual" (unlock button, #60).
    Any other value is a bug in the caller: it would start a new tag value
    (a new series) that no query looks for.
    """
    if trigger not in REWARD_TRIGGERS:
        raise ValueError(f"Unknown reward trigger '{trigger}' (expected target or manual)")
    return {
        "measurement": "rewards",
        "tags": {"station_id": station_id, "trigger": trigger},
        "fields": clean_fields(
            {"presses_in_cycle": presses_in_cycle, "presses_per_plant": presses_per_plant}
        ),
        "time": time,
    }


@dataclass(frozen=True)
class CurrentSettings:
    """The current editable settings of one station (newest `settings` point)."""

    cooldown_s: int
    daily_cap: int
    presses_per_plant: int
    source: str  # "env" or "web"
    changed_at: datetime  # time of the settings point (UTC)


def restore_progress(
    newest: Optional[Tuple[int, Optional[int]]], current_presses_per_plant: int
) -> Tuple[int, int]:
    """(count, target of the round) to start with, from the newest stored press.

    newest = (progress_count, presses_per_plant) of that press, or None if no
    press is stored yet. Its presses_per_plant is None for presses stored
    before this field existed: then the current setting is used.

    The press that earns a plant is stored with progress_count equal to its
    round's presses_per_plant (e.g. 10 of 10), and the next round starts at 0.
    So progress_count >= the round's target means "new round at 0", and a new
    round always gets the CURRENT setting.
    """
    if newest is None:  # no press stored yet
        return 0, current_presses_per_plant
    progress_count, round_target = newest
    if round_target is None:  # old point without the field
        round_target = current_presses_per_plant
    # Count 0 (e.g. a rejected press before the first accepted one) means no
    # round has started yet, so it also gets the current setting.
    if progress_count == 0 or progress_count >= round_target:
        return 0, current_presses_per_plant
    return progress_count, round_target



# Store 1: in memory (for the tests)


class MemoryStore:
    """Keeps the records in a list. Lost on restart, so only for the tests."""

    def __init__(self) -> None:
        self.records: List[dict] = []

    def write(self, records: List[dict]) -> None:
        self.records.extend(records)

    def _presses(self, station_id: str, result: Optional[str] = None) -> List[dict]:
        """Stored presses of one station (optionally only one result), oldest first."""
        presses = [
            r
            for r in self.records
            if r["measurement"] == "presses"
            and r["tags"]["station_id"] == station_id
            and (result is None or r["tags"]["result"] == result)
        ]
        return sorted(presses, key=lambda r: r["time"])

    def last_accepted_time(self, station_id: str) -> Optional[datetime]:
        accepted = self._presses(station_id, "accepted")
        return accepted[-1]["time"] if accepted else None

    def last_accepted_press_id(self, station_id: str) -> Optional[str]:
        # Same as the Flux query: newest accepted press that HAS a press_id.
        with_id = [r for r in self._presses(station_id, "accepted") if "press_id" in r["fields"]]
        return with_id[-1]["fields"]["press_id"] if with_id else None

    def count_accepted_since(self, station_id: str, since_utc: datetime) -> int:
        return len([r for r in self._presses(station_id, "accepted") if r["time"] >= since_utc])

    def newest_press_progress(
        self, station_id: str, result: Optional[str] = None
    ) -> Optional[Tuple[int, Optional[int]]]:
        # Same as the Flux query: (progress_count, presses_per_plant) of the
        # newest press (optionally only accepted ones). presses_per_plant is
        # None for old points without it.
        presses = self._presses(station_id, result)
        if not presses:
            return None
        fields = presses[-1]["fields"]
        return fields["progress_count"], fields.get("presses_per_plant")

    def newest_settings(self, station_id: str) -> Optional[dict]:
        points = [
            r
            for r in self.records
            if r["measurement"] == "settings" and r["tags"]["station_id"] == station_id
        ]
        if not points:
            return None
        # sorted() keeps the write order for equal times, so [-1] is the newest.
        newest = sorted(points, key=lambda r: r["time"])[-1]
        return {
            **newest["fields"],
            "source": newest["tags"]["source"],
            "changed_at": newest["time"],
        }

    def latest_environment(self, station_id: str) -> Dict[str, object]:
        latest: Dict[str, object] = {}
        env_rows = sorted(
            [
                r for r in self.records
                if r.get("measurement") == "environment"
                and r.get("tags", {}).get("station_id") == station_id
            ],
            key=lambda r: r["time"],
        )
        for row in env_rows:
            for field in ENVIRONMENT_FIELDS:
                if field in row.get("fields", {}):
                    latest[field] = row["fields"][field]
        if env_rows:
            latest["timestamp"] = env_rows[-1]["time"]
        return latest

    def environment_series(self, station_id: str, range_str: str = "24h") -> Dict[str, List[dict]]:
        norm = normalize_range(range_str)
        hours = {"24h": 24, "7d": 24 * 7, "30d": 24 * 30}[norm]
        cutoff = now_utc().timestamp() - hours * 3600
        series: Dict[str, List[dict]] = {field: [] for field in ENVIRONMENT_FIELDS}

        rows = sorted(
            [
                r for r in self.records
                if r.get("measurement") == "environment"
                and r.get("tags", {}).get("station_id") == station_id
                and r["time"].timestamp() >= cutoff
            ],
            key=lambda r: r["time"],
        )
        for row in rows:
            t_str = row["time"].astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M")
            for field in ENVIRONMENT_FIELDS:
                if field in row.get("fields", {}):
                    series[field].append({"time": t_str, "value": row["fields"][field]})
        return series

    def presses_per_day(self, station_id: str, range_str: str = "24h") -> List[dict]:
        norm = normalize_range(range_str)
        days = {"24h": 1, "7d": 7, "30d": 30}[norm]
        cutoff = now_utc().timestamp() - days * 86400
        totals: Dict[str, int] = {}

        rows = [
            r for r in self.records
            if r.get("measurement") == "presses"
            and r.get("tags", {}).get("station_id") == station_id
            and r.get("tags", {}).get("result") == "accepted"
            and r["time"].timestamp() >= cutoff
        ]
        for row in rows:
            day_key = row["time"].astimezone(LOCAL_TZ).strftime("%Y-%m-%d")
            val = int(row.get("fields", {}).get("count", 1))
            totals[day_key] = totals.get(day_key, 0) + val

        return [{"date": d, "count": totals[d]} for d in sorted(totals.keys())]

    # Report (#44): the same rows as the four report queries below.

    def _since(self, measurement: str, station_id: str, start_utc: datetime) -> List[dict]:
        """Records of one measurement and station at or after `start_utc`."""
        return [
            r
            for r in self.records
            if r["measurement"] == measurement
            and r["tags"]["station_id"] == station_id
            and r["time"] >= start_utc
        ]

    def presses_per_hour(self, station_id: str, start_utc: datetime) -> List[dict]:
        totals: Dict[datetime, int] = {}
        for r in self._since("presses", station_id, start_utc):
            if r["tags"]["result"] == "accepted":
                # Start of the hour, like aggregateWindow(every: 1h).
                hour = r["time"].replace(minute=0, second=0, microsecond=0)
                totals[hour] = totals.get(hour, 0) + int(r["fields"]["count"])
        return [{"time": t, "value": totals[t]} for t in sorted(totals)]

    def environment_per_day(self, station_id: str, start_utc: datetime) -> List[dict]:
        values: Dict[Tuple[datetime, str], List[float]] = {}
        for r in self._since("environment", station_id, start_utc):
            # Local midnight in UTC, like aggregateWindow(every: 1d) with the Madrid location.
            day = start_of_local_day_utc(r["time"])
            for field, value in r["fields"].items():
                values.setdefault((day, field), []).append(value)
        return [
            {"time": day, "field": field, "value": sum(v) / len(v)}
            for (day, field), v in sorted(values.items())
        ]

    def footfall_per_day(self, station_id: str, start_utc: datetime) -> List[dict]:
        totals: Dict[datetime, int] = {}
        for r in self._since("footfall", station_id, start_utc):
            day = start_of_local_day_utc(r["time"])
            totals[day] = totals.get(day, 0) + int(r["fields"]["motion_count"])
        return [{"time": t, "value": totals[t]} for t in sorted(totals)]

    def rewards_per_day(self, station_id: str, start_utc: datetime) -> List[dict]:
        totals: Dict[Tuple[datetime, str], int] = {}
        for r in self._since("rewards", station_id, start_utc):
            key = (start_of_local_day_utc(r["time"]), r["tags"]["trigger"])
            totals[key] = totals.get(key, 0) + 1
        return [
            {"time": day, "trigger": trigger, "value": count}
            for (day, trigger), count in sorted(totals.items())
        ]

    def latest_pi_status(self, station_id: str) -> Optional[dict]:
        points = [
            r
            for r in self.records
            if r["measurement"] == "pi_status" and r["tags"]["station_id"] == station_id
        ]
        if not points:
            return None
        newest = max(points, key=lambda r: r["time"])
        return {"time": newest["time"], **newest["fields"]}

    def operator_actions(self, station_id: str, limit: int) -> List[dict]:
        points = [
            r
            for r in self.records
            if r["measurement"] == "operator_actions" and r["tags"]["station_id"] == station_id
        ]
        # Oldest first (equal times keep the write order), then reversed: newest first.
        newest_first = list(reversed(sorted(points, key=lambda r: r["time"])))
        return [
            {"timestamp": r["time"], "action": r["tags"]["action"], "detail": r["fields"]["detail"]}
            for r in newest_first[:limit]
        ]


# Building Flux queries (plain text, no database needed, easy to test)

# InfluxDB OSS 2.x has no query parameters (`params.xxx` only works in
# InfluxDB Cloud). So values have to go INTO the query text. To keep a
# strange value (e.g. a station_id with a " in it) from changing the query
# itself ("injection"), every text value goes through flux_string(), and
# every time through flux_time().


def flux_string(value: str) -> str:
    """A Python string as a safe Flux string literal, with the quotes.

    Order matters: backslashes first (otherwise we would double the
    backslashes we add for the quotes), then double quotes. Flux also treats
    "${...}" inside a string as a placeholder, so "${" is escaped too.
        flux_string('a"b')  -> "a\"b"
    """
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("${", "\\${")
    return f'"{escaped}"'


def flux_time(moment: datetime) -> str:
    """A datetime as a Flux time literal, e.g. 2026-11-19T23:00:00Z (no quotes).

    Built by our own code from a datetime object, never copied from input
    text, so only digits, "-", ":", "T" and "Z" can end up in the query.
    """
    if moment.tzinfo is None:
        raise ValueError("flux_time needs a datetime with a time zone (UTC)")
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# Flux's range() needs a start and stops at "now" by default. We use fixed,
# wide limits instead. The stop must be later than "now", because a message
# timestamp may be a little ahead of the Pi clock (up to MAX_FUTURE_SKEW_SECONDS).
RANGE_START = datetime(1970, 1, 1, tzinfo=timezone.utc)
RANGE_STOP = datetime(2100, 1, 1, tzinfo=timezone.utc)


# Careful with the `result` tag of `presses`: InfluxDB adds its own column
# called `result` (the name of the query result) to every answer. If our tag
# is in the answer too, a row has two columns named "result": the client
# warns "duplicated names" on every query, and record.values["result"] gives
# only one of them (not always ours).
# So every query below ends with KEEP_USED_COLUMNS: it returns only the
# columns we read (_time, _value), and our tag never reaches the answer.
# The filter on the tag still works: it runs before keep().
# If you ever need the tag in Python: rename it in Flux first, e.g.
#   |> rename(columns: {result: "press_result"})
# and add the new name to keep(), or read it by position from record.row.
KEEP_USED_COLUMNS = '|> keep(columns: ["_time", "_value"])'


def _presses_filter(station_id: str, field: str, result: Optional[str] = None) -> str:
    """The filter for one field of `presses` of one station (optionally one result)."""
    condition = (
        f"r._measurement == {flux_string('presses')}"
        f" and r.station_id == {flux_string(station_id)}"
        f" and r._field == {flux_string(field)}"
    )
    if result is not None:
        condition += f" and r.result == {flux_string(result)}"
    return condition


def _newest_row_query(bucket: str, condition: str) -> str:
    """Query for the newest row that matches `condition`.

    last() gives the newest row of each series (one series per tag
    combination, e.g. result=accepted / result=cooldown). group() puts
    them into one table, and sort + last() picks the newest of those.
    """
    return f"""
from(bucket: {flux_string(bucket)})
  |> range(start: {flux_time(RANGE_START)}, stop: {flux_time(RANGE_STOP)})
  |> filter(fn: (r) => {condition})
  |> last()
  |> group()
  |> sort(columns: ["_time"])
  |> last()
  {KEEP_USED_COLUMNS}
"""


def last_accepted_query(bucket: str, station_id: str) -> str:
    """Query: newest accepted press of the station."""
    return _newest_row_query(bucket, _presses_filter(station_id, "count", "accepted"))


def last_accepted_press_id_query(bucket: str, station_id: str) -> str:
    """Query: press_id of the newest accepted press of the station.

    Filters on the press_id field, so presses stored without one (old
    device code) are skipped: the answer is the newest accepted press that
    has a press_id. Fine as long as one device doesn't mix both kinds.
    """
    return _newest_row_query(bucket, _presses_filter(station_id, "press_id", "accepted"))


def count_accepted_since_query(bucket: str, station_id: str, since_utc: datetime) -> str:
    """Query: number of accepted presses of the station at or after `since_utc`."""
    return f"""
from(bucket: {flux_string(bucket)})
  |> range(start: {flux_time(since_utc)}, stop: {flux_time(RANGE_STOP)})
  |> filter(fn: (r) => {_presses_filter(station_id, "count", "accepted")})
  |> group()
  |> count()
  {KEEP_USED_COLUMNS}
"""


def newest_progress_query(bucket: str, station_id: str, result: Optional[str] = None) -> str:
    """Query: progress_count and presses_per_plant of the newest press.

    result=None: newest press of ANY result (a rejected press also carries
    the current progress), used to restore the progress after a restart.
    result="accepted": newest accepted press, used to answer a resent press
    exactly like the first time (#81).

    Like _newest_row_query, but the newest row PER FIELD (group by _field),
    so one row for progress_count and one for presses_per_plant. Old points
    have no presses_per_plant: then that row may come from an older press,
    so InfluxStore only uses it when its time is the same (same point).
    `_field` is kept as well; the `result` tag is still dropped.
    """
    condition = (
        f"r._measurement == {flux_string('presses')}"
        f" and r.station_id == {flux_string(station_id)}"
        f" and (r._field == {flux_string('progress_count')}"
        f" or r._field == {flux_string('presses_per_plant')})"
    )
    if result is not None:
        condition += f" and r.result == {flux_string(result)}"
    return f"""
from(bucket: {flux_string(bucket)})
  |> range(start: {flux_time(RANGE_START)}, stop: {flux_time(RANGE_STOP)})
  |> filter(fn: (r) => {condition})
  |> last()
  |> group(columns: ["_field"])
  |> sort(columns: ["_time"])
  |> last()
  |> keep(columns: ["_time", "_field", "_value"])
"""


def newest_settings_query(bucket: str, station_id: str) -> str:
    """Query: the newest `settings` point of the station (all three values + source).

    There is one series per source (env / web) and field. last() per series,
    then one table per field, then the newest row of each. Every point holds
    all three fields, so the three rows come from the same (newest) point.
    `source` is kept: we need it, and unlike `result` it clashes with nothing.
    """
    condition = (
        f"r._measurement == {flux_string('settings')}"
        f" and r.station_id == {flux_string(station_id)}"
    )
    return f"""
from(bucket: {flux_string(bucket)})
  |> range(start: {flux_time(RANGE_START)}, stop: {flux_time(RANGE_STOP)})
  |> filter(fn: (r) => {condition})
  |> last()
  |> group(columns: ["_field"])
  |> sort(columns: ["_time"])
  |> last()
  |> keep(columns: ["_time", "_field", "_value", "source"])
"""


RANGE_DURATIONS = {
    "24h": "24h",
    "7d": "7d",
    "30d": "30d",
}
# Charts: one averaged point per window, so 30 days stay small for the Pi
# (about 150 points per sensor instead of tens of thousands).
SERIES_WINDOWS = {
    "24h": "10m",
    "7d": "1h",
    "30d": "6h",
}


def normalize_range(range_str: Optional[str]) -> str:
    """Return a supported range ('24h', '7d', '30d'), defaulting to '24h'."""
    if range_str in RANGE_DURATIONS:
        return range_str
    return "24h"


def latest_environment_query(bucket: str, station_id: str) -> str:
    """Query: newest value of each field in `environment` for `station_id`."""
    fields_expr = " or ".join(
        f"r._field == {flux_string(f)}" for f in ENVIRONMENT_FIELDS
    )
    return f"""
from(bucket: {flux_string(bucket)})
  |> range(start: {flux_time(RANGE_START)}, stop: {flux_time(RANGE_STOP)})
  |> filter(fn: (r) => r._measurement == {flux_string("environment")} and r.station_id == {flux_string(station_id)} and ({fields_expr}))
  |> last()
"""


def environment_series_query(bucket: str, station_id: str, range_str: str) -> str:
    """Query: time series for `environment` fields over `range_str`, averaged per window."""
    norm = normalize_range(range_str)
    window = RANGE_DURATIONS[norm]
    every = SERIES_WINDOWS[norm]
    fields_expr = " or ".join(
        f"r._field == {flux_string(f)}" for f in ENVIRONMENT_FIELDS
    )
    return f"""
from(bucket: {flux_string(bucket)})
  |> range(start: -{window}, stop: {flux_time(RANGE_STOP)})
  |> filter(fn: (r) => r._measurement == {flux_string("environment")} and r.station_id == {flux_string(station_id)} and ({fields_expr}))
  |> sort(columns: ["_time"])
  |> aggregateWindow(every: {every}, fn: mean, createEmpty: false, timeSrc: "_start")
"""


def presses_per_day_query(bucket: str, station_id: str, range_str: str) -> str:
    """Query: accepted presses per local day (Europe/Madrid, like the daily cap).

    timeSrc "_start": each day is labelled with its own date (the default
    "_stop" would label it with the next day's midnight).
    """
    window = RANGE_DURATIONS[normalize_range(range_str)]
    return f"""
import "timezone"

option location = timezone.location(name: "Europe/Madrid")

from(bucket: {flux_string(bucket)})
  |> range(start: -{window}, stop: {flux_time(RANGE_STOP)})
  |> filter(fn: (r) => r._measurement == {flux_string("presses")} and r.station_id == {flux_string(station_id)} and r.result == {flux_string("accepted")} and r._field == {flux_string("count")})
  |> aggregateWindow(every: 1d, fn: sum, createEmpty: false, timeSrc: "_start")
  |> sort(columns: ["_time"])
  {KEEP_USED_COLUMNS}
"""


# Report (#44): four simple queries, the statistics are done in analytics.py.
# All start at `start_utc` (local midnight of the report's first day, see
# analytics.report_window). Windows of 1d start at local midnight thanks to
# the Madrid location (like presses_per_day_query); 1h windows are the same
# in UTC and local time (Madrid is a whole number of hours from UTC).
# createEmpty: false: no row for an empty hour/day; analytics.py fills in
# 0 for counts and leaves sensor averages empty (null).

REPORT_QUERY_START = """import "timezone"

option location = timezone.location(name: "Europe/Madrid")
"""


def report_presses_per_hour_query(bucket: str, station_id: str, start_utc: datetime) -> str:
    """Query: accepted presses summed per hour since `start_utc`."""
    return f"""
{REPORT_QUERY_START}
from(bucket: {flux_string(bucket)})
  |> range(start: {flux_time(start_utc)}, stop: {flux_time(RANGE_STOP)})
  |> filter(fn: (r) => {_presses_filter(station_id, "count", "accepted")})
  |> aggregateWindow(every: 1h, fn: sum, createEmpty: false, timeSrc: "_start")
  |> sort(columns: ["_time"])
  {KEEP_USED_COLUMNS}
"""


def report_environment_per_day_query(bucket: str, station_id: str, start_utc: datetime) -> str:
    """Query: average of each `environment` field per local day since `start_utc`."""
    fields_expr = " or ".join(f"r._field == {flux_string(f)}" for f in ENVIRONMENT_FIELDS)
    return f"""
{REPORT_QUERY_START}
from(bucket: {flux_string(bucket)})
  |> range(start: {flux_time(start_utc)}, stop: {flux_time(RANGE_STOP)})
  |> filter(fn: (r) => r._measurement == {flux_string("environment")} and r.station_id == {flux_string(station_id)} and ({fields_expr}))
  |> aggregateWindow(every: 1d, fn: mean, createEmpty: false, timeSrc: "_start")
  |> keep(columns: ["_time", "_field", "_value"])
"""


def report_footfall_per_day_query(bucket: str, station_id: str, start_utc: datetime) -> str:
    """Query: passers-by (`footfall` motion_count) summed per local day since `start_utc`."""
    return f"""
{REPORT_QUERY_START}
from(bucket: {flux_string(bucket)})
  |> range(start: {flux_time(start_utc)}, stop: {flux_time(RANGE_STOP)})
  |> filter(fn: (r) => r._measurement == {flux_string("footfall")} and r.station_id == {flux_string(station_id)} and r._field == {flux_string("motion_count")})
  |> aggregateWindow(every: 1d, fn: sum, createEmpty: false, timeSrc: "_start")
  {KEEP_USED_COLUMNS}
"""


def report_rewards_per_day_query(bucket: str, station_id: str, start_utc: datetime) -> str:
    """Query: plants (`rewards` points) counted per local day and trigger since `start_utc`.

    One series per trigger (target / manual), so count() runs per trigger.
    `trigger` is kept: we need it, and it clashes with nothing.
    """
    return f"""
{REPORT_QUERY_START}
from(bucket: {flux_string(bucket)})
  |> range(start: {flux_time(start_utc)}, stop: {flux_time(RANGE_STOP)})
  |> filter(fn: (r) => r._measurement == {flux_string("rewards")} and r.station_id == {flux_string(station_id)} and r._field == {flux_string("presses_in_cycle")})
  |> aggregateWindow(every: 1d, fn: count, createEmpty: false, timeSrc: "_start")
  |> keep(columns: ["_time", "_value", "trigger"])
"""



def latest_pi_status_query(bucket: str, station_id: str) -> str:
    """Query: the newest value of each Pi health field of the station (#38).

    One series per field (cpu_temp_c, cpu_load_1m, disk_used_pct), so last()
    gives the newest value of each. `pi_status` has no `result` tag (see
    KEEP_USED_COLUMNS above), so _field can be kept as well.
    """
    condition = (
        f"r._measurement == {flux_string('pi_status')}"
        f" and r.station_id == {flux_string(station_id)}"
    )
    return f"""
from(bucket: {flux_string(bucket)})
  |> range(start: {flux_time(RANGE_START)}, stop: {flux_time(RANGE_STOP)})
  |> filter(fn: (r) => {condition})
  |> last()
  |> keep(columns: ["_time", "_field", "_value"])
"""


def operator_actions_query(bucket: str, station_id: str, limit: int) -> str:
    """Query: the newest `limit` operator actions of the station, newest first (#60).

    One series per action (tag), so group() first to sort all of them
    together. `action` is kept: we need it, and it clashes with nothing.
    `limit` goes into the text as a number: int() makes sure it is one.
    """
    condition = (
        f"r._measurement == {flux_string('operator_actions')}"
        f" and r.station_id == {flux_string(station_id)}"
        f" and r._field == {flux_string('detail')}"
    )
    return f"""
from(bucket: {flux_string(bucket)})
  |> range(start: {flux_time(RANGE_START)}, stop: {flux_time(RANGE_STOP)})
  |> filter(fn: (r) => {condition})
  |> group()
  |> sort(columns: ["_time"], desc: true)
  |> limit(n: {int(limit)})
  |> keep(columns: ["_time", "_value", "action"])
"""

# Store 2: InfluxDB (main one)


class InfluxStore:
    """Writes to and reads from InfluxDB 2 with the official client."""

    def __init__(self, url: str, token: str, org: str, bucket: str, timeout_ms: int = 5000) -> None:
        self.url = url
        self.bucket = bucket
        # Creating the client does not connect yet. It connects on the first
        # write or query, so the back end can start before InfluxDB is up.
        self.client = InfluxDBClient(url=url, token=token, org=org, timeout=timeout_ms)
        # SYNCHRONOUS: write() waits for InfluxDB's answer, so a failed write
        # raises an error right away (and the press gets a 503, not a
        # silent "accepted" that was never saved).
        self.write_api = self.client.write_api(write_options=SYNCHRONOUS)
        self.query_api = self.client.query_api()

    def close(self) -> None:
        self.client.close()

    def _fail(self, error: Exception) -> StorageUnavailable:
        """Turn any client error into one StorageUnavailable with a short reason."""
        if isinstance(error, ApiException):
            reason = f"InfluxDB answered {error.status} {error.reason}"
            if error.status == 401:
                reason += " (check DB_TOKEN in .env)"
        else:
            reason = f"{type(error).__name__}"
        return StorageUnavailable(
            f"Database not available (InfluxDB at {self.url}): {reason}. "
            "Is Docker running (deploy/compose.yaml) and are DB_* set in .env?"
        )

    def write(self, records: List[dict]) -> None:
        if not records:
            return
        points = [Point.from_dict(r, write_precision=WritePrecision.S) for r in records]
        try:
            self.write_api.write(
                bucket=self.bucket, record=points, write_precision=WritePrecision.S
            )
        except (ApiException, InfluxDBError, HTTPError, OSError) as error:
            raise self._fail(error) from error

    def query(self, query: str) -> list:
        """Run a Flux query and return all rows (FluxRecords) in one list.

        Build `query` only with the functions above (flux_string, flux_time).
        """
        try:
            tables = self.query_api.query(query)
        except (ApiException, InfluxDBError, HTTPError, OSError) as error:
            raise self._fail(error) from error
        return [row for table in tables for row in table.records]

    def last_accepted_time(self, station_id: str) -> Optional[datetime]:
        rows = self.query(last_accepted_query(self.bucket, station_id))
        if not rows:
            return None
        return rows[-1].get_time().astimezone(timezone.utc)

    def last_accepted_press_id(self, station_id: str) -> Optional[str]:
        rows = self.query(last_accepted_press_id_query(self.bucket, station_id))
        return str(rows[-1].get_value()) if rows else None

    def count_accepted_since(self, station_id: str, since_utc: datetime) -> int:
        rows = self.query(count_accepted_since_query(self.bucket, station_id, since_utc))
        # No accepted press in that time = no rows at all.
        return int(rows[0].get_value()) if rows else 0

    def newest_press_progress(
        self, station_id: str, result: Optional[str] = None
    ) -> Optional[Tuple[int, Optional[int]]]:
        rows = self.query(newest_progress_query(self.bucket, station_id, result))
        by_field = {row.get_field(): row for row in rows}
        progress = by_field.get("progress_count")
        if progress is None:  # no press stored yet
            return None
        target = by_field.get("presses_per_plant")
        # Only from the SAME point: an old press without the field would
        # otherwise get the presses_per_plant of an even older press.
        if target is None or target.get_time() != progress.get_time():
            return int(progress.get_value()), None
        return int(progress.get_value()), int(target.get_value())

    def newest_settings(self, station_id: str) -> Optional[dict]:
        rows = self.query(newest_settings_query(self.bucket, station_id))
        if not rows:  # no settings point yet (first start)
            return None
        newest = max(rows, key=lambda row: row.get_time())
        values = {row.get_field(): int(row.get_value()) for row in rows}
        return {
            **{name: values[name] for name in SETTINGS_FIELDS},
            "source": newest.values["source"],
            "changed_at": newest.get_time().astimezone(timezone.utc),
        }

    def latest_environment(self, station_id: str) -> Dict[str, object]:
        rows = self.query(latest_environment_query(self.bucket, station_id))
        result: Dict[str, object] = {}
        for row in rows:
            field = row.get_field()
            if field in ENVIRONMENT_FIELDS and row.get_value() is not None:
                result[field] = row.get_value()
        if rows:
            result["timestamp"] = max(row.get_time() for row in rows).astimezone(timezone.utc)
        return result

    def environment_series(self, station_id: str, range_str: str = "24h") -> Dict[str, List[dict]]:
        rows = self.query(environment_series_query(self.bucket, station_id, range_str))
        series: Dict[str, List[dict]] = {field: [] for field in ENVIRONMENT_FIELDS}
        for row in rows:
            field = row.get_field()
            val = row.get_value()
            t = row.get_time()
            if field in series and val is not None and t is not None:
                # Local time: the page shows this text as-is, like "Last reading".
                t_str = t.astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M")
                series[field].append({"time": t_str, "value": val})
        return series

    def presses_per_day(self, station_id: str, range_str: str = "24h") -> List[dict]:
        rows = self.query(presses_per_day_query(self.bucket, station_id, range_str))
        by_day: Dict[str, int] = {}
        for row in rows:
            t = row.get_time()
            val = row.get_value()
            if t is not None and val is not None:
                day_key = t.astimezone(LOCAL_TZ).strftime("%Y-%m-%d")
                by_day[day_key] = by_day.get(day_key, 0) + int(val)
        return [{"date": d, "count": by_day[d]} for d in sorted(by_day.keys())]

    # Report (#44). Times stay UTC here; analytics.py turns them into local days / hours.

    def _time_value_rows(self, query: str) -> List[dict]:
        """[{"time": UTC datetime, "value": number}] of a query that keeps _time and _value."""
        return [
            {"time": row.get_time().astimezone(timezone.utc), "value": row.get_value()}
            for row in self.query(query)
            if row.get_value() is not None
        ]

    def presses_per_hour(self, station_id: str, start_utc: datetime) -> List[dict]:
        return self._time_value_rows(
            report_presses_per_hour_query(self.bucket, station_id, start_utc)
        )

    def environment_per_day(self, station_id: str, start_utc: datetime) -> List[dict]:
        rows = self.query(report_environment_per_day_query(self.bucket, station_id, start_utc))
        return [
            {
                "time": row.get_time().astimezone(timezone.utc),
                "field": row.get_field(),
                "value": row.get_value(),
            }
            for row in rows
            if row.get_value() is not None
        ]

    def footfall_per_day(self, station_id: str, start_utc: datetime) -> List[dict]:
        return self._time_value_rows(
            report_footfall_per_day_query(self.bucket, station_id, start_utc)
        )

    def rewards_per_day(self, station_id: str, start_utc: datetime) -> List[dict]:
        rows = self.query(report_rewards_per_day_query(self.bucket, station_id, start_utc))
        return [
            {
                "time": row.get_time().astimezone(timezone.utc),
                "trigger": row.values["trigger"],
                "value": row.get_value(),
            }
            for row in rows
            if row.get_value() is not None
        ]

    def latest_pi_status(self, station_id: str) -> Optional[dict]:
        rows = self.query(latest_pi_status_query(self.bucket, station_id))
        if not rows:  # no Pi health message stored yet
            return None
        latest = {row.get_field(): row.get_value() for row in rows}
        # All three fields come from the same message, so they share one time.
        latest["time"] = max(row.get_time() for row in rows).astimezone(timezone.utc)
        return latest

    def operator_actions(self, station_id: str, limit: int) -> List[dict]:
        rows = self.query(operator_actions_query(self.bucket, station_id, limit))
        # The query already sorts newest first; sort again to be safe (cheap, max 100 rows).
        rows = sorted(rows, key=lambda row: row.get_time(), reverse=True)
        return [
            {
                "timestamp": row.get_time().astimezone(timezone.utc),
                "action": row.values["action"],
                "detail": str(row.get_value()),
            }
            for row in rows
        ]


# The functions main.py uses

# The store in use. Created on first use (see _store()), or set by the tests.
_current_store = None

# Progress per station, kept in memory while the back end runs:
# (count, target of the current round). Missing = not restored from the
# database yet. The target only matters while count > 0: at count 0 no round
# has started, so the current setting applies (see get_progress).
_progress: Dict[str, Tuple[int, int]] = {}

# Two threads use _progress: web requests (POST /presses, GET /status) and
# the MQTT thread (sends the LED level again when the device comes online).
# The lock makes sure only one of them reads or changes it at a time, so the
# count is never restored twice or read halfway through a change.
# RLock: the same thread may take it again (get inside a with-block is fine).
_progress_lock = threading.RLock()

# Current settings per station (newest `settings` point), kept in memory so
# a normal press needs no extra query. Missing = not read from the database
# yet. Same two threads as above, so it has its own lock.
_settings: Dict[str, CurrentSettings] = {}
_settings_lock = threading.RLock()

# LOCK ORDER: when a function needs both, it takes _settings_lock FIRST and
# _progress_lock second, never the other way round. (Two threads that each
# hold one lock and wait for the other would wait forever: a "deadlock".)
# In practice get_progress reads the settings before it takes _progress_lock.


def use_store(store) -> None:
    """Switch to another store (the tests use a fresh MemoryStore per test).

    Also forgets the progress and the settings in memory, so they are read
    again from the new store. Like a restart of the back end.
    """
    global _current_store
    _current_store = store
    with _settings_lock:
        _settings.clear()
    with _progress_lock:
        _progress.clear()


def _store():
    """The store in use. The first time: connect to InfluxDB with the .env values."""
    global _current_store
    if _current_store is None:
        _current_store = InfluxStore(
            url=settings.db_url,
            token=settings.db_token,
            org=settings.db_org,
            bucket=settings.db_bucket,
        )
    return _current_store


def close() -> None:
    """Close the database connection (when the back end stops)."""
    if isinstance(_current_store, InfluxStore):
        _current_store.close()


def get_last_accepted_time(station_id: str) -> Optional[datetime]:
    """Time of the last accepted press, or None if there is none yet."""
    return _store().last_accepted_time(station_id)


def get_last_accepted_press_id(station_id: str) -> Optional[str]:
    """press_id of the last accepted press (that had one), or None.

    Used to recognise a press the device sent again (see rules.is_resent_press).
    """
    return _store().last_accepted_press_id(station_id)


def count_accepted_since(station_id: str, since_utc: datetime) -> int:
    """How many presses were accepted at or after `since_utc`.

    main.py passes local midnight (converted to UTC), so this is
    "accepted presses today".
    """
    return _store().count_accepted_since(station_id, since_utc)


def get_current_settings(station_id: str) -> CurrentSettings:
    """Cooldown, daily cap and presses per plant in use now (#27).

    Read from the newest `settings` point the first time it is needed, then
    kept in memory (PUT /settings updates it). InfluxDB wins over .env: the
    .env start values are only used when the station has NO settings point
    yet (first start, or an emptied bucket). Then they are written as a
    point with source=env, so from then on InfluxDB has the current values.

    On first use, not at start-up (like the progress count): the back end
    still starts while InfluxDB is down. If it is down here, this raises
    StorageUnavailable (-> 503), nothing is remembered, and the next call
    tries again.
    """
    with _settings_lock:
        if station_id not in _settings:
            newest = _store().newest_settings(station_id)
            if newest is None:
                newest = {
                    "cooldown_s": settings.press_cooldown_seconds,
                    "daily_cap": settings.daily_press_cap,
                    "presses_per_plant": settings.presses_per_plant,
                    "source": "env",
                    # Whole seconds: InfluxDB keeps seconds (WritePrecision.S).
                    "changed_at": now_utc().replace(microsecond=0),
                }
                _store().write(
                    [settings_record(station_id, newest, "env", newest["changed_at"])]
                )
                log.info("No settings stored yet: start values from .env saved %s", newest)
            _settings[station_id] = CurrentSettings(**newest)
        return _settings[station_id]


def change_settings(
    station_id: str,
    cooldown_s: Optional[int] = None,
    daily_cap: Optional[int] = None,
    presses_per_plant: Optional[int] = None,
) -> CurrentSettings:
    """Store new settings (source=web) and log the change in `operator_actions`.

    None = keep the current value (partial update). The values must already
    be checked (models.SettingsIn does that). Returns the new settings.

    If no value actually changes, nothing is written (no settings point, no
    operator action) and the current settings are returned unchanged: the
    action log only shows real changes, and `source` / `changed_at` keep
    pointing at the last real change.

    FIRST write, THEN update memory: if InfluxDB is down this raises
    (-> 503) and the old settings stay in use.
    """
    with _settings_lock:
        # Held during the write on purpose: a press arriving meanwhile waits
        # and then gets the new values, never a mix of old and new.
        old = get_current_settings(station_id)
        new_values = {
            "cooldown_s": old.cooldown_s if cooldown_s is None else cooldown_s,
            "daily_cap": old.daily_cap if daily_cap is None else daily_cap,
            "presses_per_plant": (
                old.presses_per_plant if presses_per_plant is None else presses_per_plant
            ),
        }
        if all(new_values[name] == getattr(old, name) for name in SETTINGS_FIELDS):
            log.info("Settings sent from the web page are the same as the current ones: nothing stored")
            return old
        # At least 1 s after the previous point. Why: the env point and a web
        # point are in different series (tag source). If both had the same
        # second (e.g. the very first request is a PUT), "newest" would be a
        # tie and the env values could win after a restart.
        time = max(now_utc().replace(microsecond=0), old.changed_at + timedelta(seconds=1))
        detail = _change_detail(old, new_values)
        # ONE write with both points: either both are stored or neither.
        _store().write([
            settings_record(station_id, new_values, "web", time),
            operator_action_record(station_id, "settings_change", detail, time),
        ])
        new = CurrentSettings(**new_values, source="web", changed_at=time)
        _settings[station_id] = new
    log.info("Settings changed on the web page: %s", detail)
    return new


def save_operator_action(station_id: str, action: str, detail: str) -> None:
    """Log one web page action in `operator_actions` (e.g. "locker_unlock"), time = now.

    Whole seconds, like every point. Two actions with the SAME action tag in
    the same second would become one point in InfluxDB (same series and
    time); for a double click on "unlock" that loses nothing.
    """
    time = now_utc().replace(microsecond=0)
    _store().write([operator_action_record(station_id, action, detail, time)])
    log.info("Operator action logged: %s (%s)", action, detail)


def get_operator_actions(station_id: str, limit: int) -> List[dict]:
    """The newest `limit` operator actions, newest first.

    [{"timestamp": datetime (UTC), "action": "locker_unlock", "detail": "manual unlock"}, ...]
    """
    return _store().operator_actions(station_id, limit)


def _change_detail(old: CurrentSettings, new_values: Dict[str, int]) -> str:
    """Text for operator_actions, e.g. "cooldown_s=60 (was 300), daily_cap=40 (was 50)".

    Only called when at least one value changed (see change_settings).
    """
    changes = [
        f"{name}={new_values[name]} (was {getattr(old, name)})"
        for name in SETTINGS_FIELDS
        if new_values[name] != getattr(old, name)
    ]
    return ", ".join(changes)


def get_progress(station_id: str) -> Tuple[int, int]:
    """(count, presses_per_plant of the current round).

    count = accepted presses since the last unlock. The target of a round is
    fixed when its first press is accepted: a change on the web page applies
    from the NEXT round, never in the middle of one (visitors would see the
    bar jump). At count 0 no round has started, so the current setting is
    the target.

    Restored from the newest stored press the first time it is needed (not at
    start-up): if the Pi starts the back end before InfluxDB is ready, the
    back end still starts, and the count is restored on the first request.
    """
    # Settings FIRST, outside the progress lock (see LOCK ORDER above).
    current = get_current_settings(station_id).presses_per_plant
    with _progress_lock:
        if station_id not in _progress:
            # If InfluxDB is down this raises, nothing is remembered, and the
            # next call tries again.
            newest = _store().newest_press_progress(station_id)
            _progress[station_id] = restore_progress(newest, current)
        count, round_target = _progress[station_id]
    return count, (round_target if count > 0 else current)


def get_progress_count(station_id: str) -> int:
    """Accepted presses since the last unlock (see get_progress)."""
    return get_progress(station_id)[0]


def set_progress(station_id: str, count: int, round_target: int) -> None:
    """Remember a new progress (e.g. +1, or 0 after an unlock) and the round's target.

    Only in memory: the database already has both in the press that was
    just saved.
    """
    with _progress_lock:
        _progress[station_id] = (count, round_target)


def get_newest_accepted_progress(station_id: str) -> Optional[Tuple[int, Optional[int]]]:
    """(progress_count, presses_per_plant) stored with the newest accepted press.

    Used to answer a resent press exactly like the first time (#81), also
    when the settings changed in between. presses_per_plant is None for
    presses stored before this field existed.
    """
    return _store().newest_press_progress(station_id, "accepted")


def forget_progress_count(station_id: str) -> None:
    """Forget the progress count in memory, so the next request reads it again
    from the database (see get_progress_count).

    Used when saving a press failed: we can't know if the point was saved
    or not (a timeout can happen AFTER InfluxDB wrote it), so the database
    is the only safe answer.
    """
    with _progress_lock:
        _progress.pop(station_id, None)


def save_press(
    press: PressIn, result: str, progress_count: int, presses_per_plant: int, weather=None
) -> None:
    """Write one press (accepted or rejected) to `presses`.

    presses_per_plant = target of the round this press belongs to.
    weather = cached weather.Weather to store with it (#36), or None.
    """
    _store().write([press_record(press, result, progress_count, presses_per_plant, weather)])


def save_reward(
    station_id: str, trigger: str, presses_in_cycle: int, presses_per_plant: int
) -> None:
    """Write one `rewards` point: the back end has just sent an unlock command.

    trigger: "target" (POST /presses) or "manual" (POST /locker/unlock, #60).
    presses_in_cycle = accepted presses in the round that ended (e.g. 10),
    presses_per_plant = that round's target. For "manual": the count at the
    moment of the unlock (can be 0 or less than the target; the round goes
    on) and the current round's target. Time = now, whole seconds
    (InfluxDB keeps seconds, WritePrecision.S).
    """
    time = now_utc().replace(microsecond=0)
    _store().write(
        [reward_record(station_id, trigger, presses_in_cycle, presses_per_plant, time)]
    )


def save_reading(reading: ReadingIn) -> None:
    """Write one timed reading to `environment` and/or `footfall`."""
    _store().write(reading_records(reading))


def save_pi_health(health: PiHealthIn) -> None:
    """Write one Pi health message to `pi_status`."""
    _store().write([pi_status_record(health)])


def save_weather(station_id: str, weather) -> None:
    """Write one Open-Meteo value (a weather.Weather) to `weather` (#36)."""
    _store().write([weather_record(station_id, weather)])


def get_latest_environment(station_id: str) -> Dict[str, object]:
    """Latest environment sensor values from the active store."""
    return _store().latest_environment(station_id)


def get_environment_series(station_id: str, range_str: str = "24h") -> Dict[str, List[dict]]:
    """Historical environment time series for `range_str` ('24h', '7d', '30d')."""
    return _store().environment_series(station_id, range_str)


def get_presses_per_day(station_id: str, range_str: str = "24h") -> List[dict]:
    """Daily press counts for `range_str` ('24h', '7d', '30d')."""
    return _store().presses_per_day(station_id, range_str)


def get_report_rows(station_id: str, start_utc: datetime) -> Dict[str, List[dict]]:
    """The rows the analytics report (#44) needs, since `start_utc`. Times in UTC.

    {"presses_hourly":    [{"time", "value"}],           accepted presses per hour
     "environment_daily": [{"time", "field", "value"}],  average per local day and field
     "footfall_daily":    [{"time", "value"}],           passers-by per local day
     "rewards_daily":     [{"time", "trigger", "value"}]} plants per local day and trigger

    No row for an hour / day without data. analytics.build_report does the rest.
    """
    store = _store()
    return {
        "presses_hourly": store.presses_per_hour(station_id, start_utc),
        "environment_daily": store.environment_per_day(station_id, start_utc),
        "footfall_daily": store.footfall_per_day(station_id, start_utc),
        "rewards_daily": store.rewards_per_day(station_id, start_utc),
    }


def get_latest_pi_status(station_id: str) -> Optional[dict]:
    """Newest Pi health values, or None if none is stored yet.

    {"time": datetime (UTC), "cpu_temp_c": 52.3, "cpu_load_1m": 0.41, "disk_used_pct": 23.7}
    """
    return _store().latest_pi_status(station_id)
