"""Numbers for the dashboard v2 charts

All hours and days are in local time (Europe/Madrid), like the daily cap.
Timestamps in the database are UTC.
"""

import math
from collections import Counter
from datetime import datetime
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Madrid")

# Width of one bin for each condition shown in the charts
BIN_WIDTH = {
    "temperature_c": 2,
    "humidity_pct": 10,
    "tvoc_ppb": 100,
    "eco2_ppm": 100,
}


def count_by_hour(times: Iterable[datetime]) -> list[dict]:
    """Presses per hour of the day (0-23), local time. Always 24 rows."""
    counts = Counter(t.astimezone(TZ).hour for t in times)
    return [{"hour": h, "count": counts.get(h, 0)} for h in range(24)]


def sum_by_hour(points: Iterable[tuple[datetime, int]]) -> list[dict]:
    """Add up (time, count) pairs per local hour, e.g. passers-by. Always 24 rows."""
    totals: Counter[int] = Counter()
    for t, n in points:
        totals[t.astimezone(TZ).hour] += int(n)
    return [{"hour": h, "count": totals.get(h, 0)} for h in range(24)]


def count_by_day(times: Iterable[datetime]) -> list[dict]:
    """Events per local day, oldest first. Days with none are left out."""
    counts = Counter(t.astimezone(TZ).date().isoformat() for t in times)
    return [{"date": d, "count": counts[d]} for d in sorted(counts)]


def bin_shares(
    press_values: Iterable[Optional[float]],
    reading_values: Iterable[Optional[float]],
    width: float,
) -> list[dict]:
    """% of presses and % of time (readings) in each bin of one condition.

    None values (a sensor that failed) are ignored. Bins with nothing in the
    middle are kept with 0 so the chart has no holes.
    """
    p = Counter(math.floor(v / width) for v in press_values if v is not None)
    r = Counter(math.floor(v / width) for v in reading_values if v is not None)
    keys = set(p) | set(r)
    if not keys:
        return []
    total_p = sum(p.values())
    total_r = sum(r.values())
    rows = []
    for k in range(min(keys), max(keys) + 1):
        rows.append({
            "bin": f"{k * width:g}-{(k + 1) * width:g}",
            "presses_pct": round(100 * p[k] / total_p, 1) if total_p else 0.0,
            "time_pct": round(100 * r[k] / total_r, 1) if total_r else 0.0,
        })
    return rows


def presses_per_100(press_count: int, passers_total: int) -> Optional[float]:
    """Sightings per 100 passers-by, or None if nobody was counted."""
    return round(100 * press_count / passers_total, 1) if passers_total else None