from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Any

OFFICIAL_AQ_DISCLAIMER = (
    "Datos oficiales de calidad del aire exterior (Open Data Euskadi, "
    "publicación horaria con ~2-3 h de retardo); no comparables directamente "
    "con el sensor interior."
)

_CACHE_STORE: dict[str, dict[str, Any]] = {}


def _normalise(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).strip().lower().split())


def parse_official(raw: str, station: str) -> dict[str, Any]:
    """Pick our station out of the Open Data Euskadi hourly JSON response."""
    target = _normalise(station)
    if not target:
        raise ValueError("station is empty")

    if not raw or not str(raw).strip():
        raise ValueError("empty official air quality payload")

    try:
        payload = json.loads(raw)
    except Exception as err:
        raise ValueError(f"invalid official air quality JSON: {err}") from err

    if not isinstance(payload, list):
        raise ValueError("unexpected official air quality payload structure")

    candidates: list[tuple[str, str, str, dict[str, float]]] = []

    for entry in payload:
        if not isinstance(entry, dict):
            continue
        measured_at = entry.get("date")
        stations = entry.get("station")
        if not isinstance(stations, list):
            continue

        for st in stations:
            if not isinstance(st, dict):
                continue
            st_id = _normalise(st.get("id"))
            st_name = _normalise(st.get("name"))
            if target not in (st_id, st_name):
                continue

            level = str(st.get("airQualityStation") or "").strip()
            if not level or _normalise(level) in ("sin datos", "no disponible", "unknown"):
                continue

            pollutants: dict[str, float] = {}
            for m in st.get("measurements") or []:
                if not isinstance(m, dict):
                    continue
                p_name = str(m.get("name") or "").strip()
                p_val = m.get("value")
                p_aq = _normalise(m.get("airquality"))
                if p_name and p_aq != "sin datos" and isinstance(p_val, (int, float)):
                    pollutants[p_name] = float(p_val)

            candidates.append(
                (
                    str(measured_at or ""),
                    str(st.get("name") or st.get("id") or station).strip(),
                    level,
                    pollutants,
                )
            )

    if not candidates:
        raise ValueError(f"station '{station}' or valid air quality index not found")

    candidates.sort(key=lambda item: item[0])
    latest_date, st_label, level, pollutants = candidates[-1]

    return {
        "station": st_label,
        "level": level,
        "measured_at": latest_date or None,
        "pollutants": pollutants,
    }


def _fetch_raw_url(url: str, timeout: float = 8.0) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "deusto-air-dashboard/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def clear_cache() -> None:
    """Clear in-memory air quality cache (useful in tests)."""
    _CACHE_STORE.clear()


def get_official_air_quality(
    *,
    url: str | None = None,
    station: str | None = None,
    cache_seconds: int | None = None,
    timeout: float = 8.0,
    fetcher: Any = None,
    now: float | None = None,
) -> dict[str, Any]:
    """
    Fetch and parse official air quality data with TTL cache and stale fallback.
    """
    resolved_url = (
        url if url is not None else os.getenv("OFFICIAL_AQ_URL", "")
    ).strip()
    resolved_station = (
        station if station is not None else os.getenv("OFFICIAL_AQ_STATION", "60")
    ).strip()
    ttl = (
        cache_seconds
        if cache_seconds is not None
        else int(os.getenv("AQ_CACHE_SECONDS", "1800"))
    )
    current_time = time.time() if now is None else now
    fetch_fn = fetcher if fetcher is not None else _fetch_raw_url

    cache_key = f"{resolved_url}::{_normalise(resolved_station)}"
    cached = _CACHE_STORE.get(cache_key)

    # 1. Cache ancora valida
    if cached is not None and (current_time - cached["fetched_at"]) < max(0, ttl):
        result = dict(cached["data"])
        result["available"] = True
        result["cached"] = True
        result["stale"] = False
        result["disclaimer"] = OFFICIAL_AQ_DISCLAIMER
        return result

    # 2. Nessun URL configurato
    if not resolved_url:
        if cached is not None:
            result = dict(cached["data"])
            result["available"] = True
            result["cached"] = True
            result["stale"] = True
            result["error"] = "OFFICIAL_AQ_URL is not configured; serving cached data"
            result["disclaimer"] = OFFICIAL_AQ_DISCLAIMER
            return result
        return {
            "available": False,
            "cached": False,
            "stale": False,
            "station": resolved_station or "60",
            "level": None,
            "measured_at": None,
            "pollutants": {},
            "error": "OFFICIAL_AQ_URL is not configured",
            "disclaimer": OFFICIAL_AQ_DISCLAIMER,
        }

    # 3. Tentativo di fetch + parse
    try:
        raw = fetch_fn(resolved_url, timeout=timeout)
        parsed = parse_official(raw, resolved_station)
        _CACHE_STORE[cache_key] = {
            "fetched_at": current_time,
            "data": parsed,
        }
        return {
            **parsed,
            "available": True,
            "cached": False,
            "stale": False,
            "disclaimer": OFFICIAL_AQ_DISCLAIMER,
        }
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, Exception) as err:
        # 4. Fallback su dato in cache precedente se disponibile
        if cached is not None:
            result = dict(cached["data"])
            result["available"] = True
            result["cached"] = True
            result["stale"] = True
            result["error"] = f"Upstream fetch/parse failed ({err}); serving cached data"
            result["disclaimer"] = OFFICIAL_AQ_DISCLAIMER
            return result

        return {
            "available": False,
            "cached": False,
            "stale": False,
            "station": resolved_station or "60",
            "level": None,
            "measured_at": None,
            "pollutants": {},
            "error": str(err),
            "disclaimer": OFFICIAL_AQ_DISCLAIMER,
        }