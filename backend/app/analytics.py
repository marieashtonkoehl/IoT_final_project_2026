"""Statistics for the analytics report, `GET /report` (#44).

Pure functions only, like rules.py: they get the rows that storage.py has
already read from InfluxDB and return plain dicts and numbers. No database
code here, so the tests can feed hand-made rows.

The InfluxDB queries stay simple (sums / averages per hour or per day). The
statistics (medians, averages, weeks, trends) are done here in Python, with
the standard library `statistics` module.

Local time: days and hours are Europe/Madrid (like the daily cap). The rows
come with UTC times and are turned into local dates and hours HERE, with
zoneinfo, so a day at the summer-time change still gets the right date.

Missing data:
- Counts (presses, passers-by, plants): a missing hour or day is 0. No row
  means nothing was counted.
- Sensor averages: a missing day stays None (null in the JSON). No row means
  no reading, and 0 °C or 0 % would be a wrong value.
- Days are counted only from the FIRST day with any data in the range (any
  measurement). Before that day the station was not running yet: counting
  those days as 0 presses would pull the averages and medians down.
"""

import statistics
from datetime import date, datetime, time, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from app.rules import LOCAL_TZ

# ?range= of GET /report -> number of local days, today included.
# "24h" = today only (#114): the current local day from 00:00 until now, not the
# last 24 hours, so it uses the same day logic (1 counted day, from = to = today).
REPORT_RANGES = {"24h": 1, "7d": 7, "30d": 30}
DEFAULT_REPORT_RANGE = "30d"

# The `environment` fields averaged per day. Same list as
# storage.ENVIRONMENT_FIELDS (a test checks this); copied, so this module
# does not import the database code.
ENVIRONMENT_FIELDS = [
    "temperature_c",
    "humidity_pct",
    "light_pct",
    "pressure_hpa",
    "soil_moisture_pct",
    "tvoc_ppb",
    "eco2_ppm",
]

REWARD_TRIGGERS = ["target", "manual"]


def round1(value: Optional[float]) -> Optional[float]:
    """Round to 1 decimal for the answer; None stays None."""
    return None if value is None else round(value, 1)


def report_window(now_utc: datetime, days: int) -> Tuple[date, date, datetime]:
    """(first local date, last local date, start in UTC) of the report.

    The last `days` local days, today included (today only so far).
    Example: 7 days on Mon 7 Dec -> Tue 1 Dec to Mon 7 Dec, start = local
    midnight of 1 Dec in UTC (2026-11-30T23:00:00Z in winter).
    """
    to_date = now_utc.astimezone(LOCAL_TZ).date()
    from_date = to_date - timedelta(days=days - 1)
    # Midnight always exists in Madrid (the clock changes at 02:00 / 03:00).
    start_local = datetime.combine(from_date, time(0), tzinfo=LOCAL_TZ)
    return from_date, to_date, start_local.astimezone(timezone.utc)


def _local_date(moment: datetime) -> date:
    """The local (Europe/Madrid) date of a UTC time."""
    return moment.astimezone(LOCAL_TZ).date()


def _mean(values: List[float]) -> Optional[float]:
    return statistics.mean(values) if values else None


def _median(values: List[float]) -> Optional[float]:
    return statistics.median(values) if values else None


def _change_pct(current: int, previous: Optional[int]) -> Optional[float]:
    """Change in % from `previous` to `current`; None if there is no previous or it is 0.

    build_report only calls it for two full weeks (a partial week gives None).
    """
    if not previous:  # None (no previous week) or 0 (would divide by 0)
        return None
    return round1((current - previous) / previous * 100)


def build_report(
    range_name: str,
    now_utc: datetime,
    presses_hourly: List[dict],
    environment_daily: List[dict],
    footfall_daily: List[dict],
    rewards_daily: List[dict],
) -> dict:
    """The whole report as a dict in the shape of models.ReportOut.

    Rows (all times UTC, as storage.get_report_rows returns them):
    - presses_hourly:    [{"time", "value"}]  accepted presses per hour (start of the hour)
    - environment_daily: [{"time", "field", "value"}]  average per local day and field
    - footfall_daily:    [{"time", "value"}]  passers-by per local day
    - rewards_daily:     [{"time", "trigger", "value"}]  plants per local day and trigger

    Rows outside the range (e.g. a timestamp a few minutes after midnight
    tomorrow, see MAX_FUTURE_SKEW_SECONDS) are ignored.
    """
    from_date, to_date, _ = report_window(now_utc, REPORT_RANGES[range_name])
    now_local = now_utc.astimezone(LOCAL_TZ)

    def in_range(day: date) -> bool:
        return from_date <= day <= to_date

    days_with_data = set()

    # 1. Rows -> counts per local (date, hour) / per local date.
    presses_per_hour: Dict[Tuple[date, int], int] = {}
    for row in presses_hourly:
        local = row["time"].astimezone(LOCAL_TZ)
        if in_range(local.date()):
            # += : at the end of summer time the clock shows 02:00 twice,
            # so two UTC hours fall on the same local hour.
            key = (local.date(), local.hour)
            presses_per_hour[key] = presses_per_hour.get(key, 0) + int(row["value"])
            days_with_data.add(local.date())

    def per_day(rows: List[dict]) -> Dict[date, int]:
        totals: Dict[date, int] = {}
        for row in rows:
            day = _local_date(row["time"])
            if in_range(day):
                totals[day] = totals.get(day, 0) + int(row["value"])
                days_with_data.add(day)
        return totals

    passersby_per_day = per_day(footfall_daily)
    plants_per_day = {
        trigger: per_day([row for row in rewards_daily if row["trigger"] == trigger])
        for trigger in REWARD_TRIGGERS
    }

    environment: Dict[str, Dict[date, float]] = {field: {} for field in ENVIRONMENT_FIELDS}
    for row in environment_daily:
        day = _local_date(row["time"])
        if in_range(day) and row["field"] in environment and row["value"] is not None:
            environment[row["field"]][day] = float(row["value"])
            days_with_data.add(day)

    # 2. The days counted: from the first day with data until today.
    first_day = min(days_with_data) if days_with_data else None
    days: List[date] = []
    if first_day is not None:
        days = [first_day + timedelta(days=i) for i in range((to_date - first_day).days + 1)]

    # 3. One entry per day. Counts: missing = 0. Sensors: missing = None.
    daily = []
    for day in days:
        presses = sum(presses_per_hour.get((day, hour), 0) for hour in range(24))
        passersby = passersby_per_day.get(day, 0)
        entry = {
            "date": day,
            "presses": presses,
            "passersby": passersby,
            "plants_target": plants_per_day["target"].get(day, 0),
            "plants_manual": plants_per_day["manual"].get(day, 0),
            "presses_per_100_passersby": (
                round1(presses / passersby * 100) if passersby else None
            ),
        }
        for field in ENVIRONMENT_FIELDS:
            entry[field] = round1(environment[field].get(day))
        daily.append(entry)

    # 4. Presses per day: total, average, median, best day.
    counts = [entry["presses"] for entry in daily]
    total = sum(counts)
    best_day = None
    if total > 0:
        # max() keeps the first of equal values, so a tie gives the earliest day.
        best = max(daily, key=lambda entry: entry["presses"])
        best_day = {"date": best["date"], "count": best["presses"]}

    # 5. Per clock hour: presses in that hour on each counted day (0 if none).
    #    Hours that have not started yet today are left out, otherwise every
    #    report made in the morning would pull the evening hours down.
    by_hour = []
    for hour in range(24):
        values = [
            presses_per_hour.get((day, hour), 0)
            for day in days
            if not (day == to_date and hour > now_local.hour)
        ]
        by_hour.append(
            {"hour": hour, "median": round1(_median(values)), "average": round1(_mean(values))}
        )

    # 6. Monday-start local weeks. A week with fewer than 7 counted days
    #    (this week, or the first week of the range / of the data) is partial.
    #    change_pct only compares two full weeks: None if this week or the
    #    week before is partial (the first week has no week before: None too).
    weeks: Dict[date, List[dict]] = {}
    for entry in daily:
        monday = entry["date"] - timedelta(days=entry["date"].weekday())
        weeks.setdefault(monday, []).append(entry)
    weekly = []
    previous_presses: Optional[int] = None
    previous_partial = True  # no week before the first one
    for monday in sorted(weeks):
        entries = weeks[monday]
        presses = sum(entry["presses"] for entry in entries)
        partial = len(entries) < 7
        weekly.append(
            {
                "week_start": monday,
                "days": len(entries),
                "partial": partial,
                "presses": presses,
                "passersby": sum(entry["passersby"] for entry in entries),
                "plants_target": sum(entry["plants_target"] for entry in entries),
                "plants_manual": sum(entry["plants_manual"] for entry in entries),
                "change_pct": (
                    None if partial or previous_partial
                    else _change_pct(presses, previous_presses)
                ),
            }
        )
        previous_presses = presses
        previous_partial = partial

    # 7. Sensor averages over the range: the average of the daily averages,
    #    so every day weighs the same (a day with many readings does not count more).
    environment_averages = {
        field: round1(_mean(list(environment[field][day] for day in days if day in environment[field])))
        for field in ENVIRONMENT_FIELDS
    }

    return {
        "range": range_name,
        "from": from_date,
        "to": to_date,
        "first_day": first_day,
        "days_counted": len(days),
        "presses": {
            "total": total,
            "average_per_day": round1(_mean(counts)),
            "median_per_day": round1(_median(counts)),
            "best_day": best_day,
        },
        "by_hour": by_hour,
        "daily": daily,
        "environment_averages": environment_averages,
        "weekly": weekly,
        "plants": {
            "total_target": sum(plants_per_day["target"].values()),
            "total_manual": sum(plants_per_day["manual"].values()),
        },
    }
