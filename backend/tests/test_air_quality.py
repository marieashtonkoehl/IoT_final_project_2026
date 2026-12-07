from __future__ import annotations

import json
from pathlib import Path
import pytest

from app import air_quality as aq

SAMPLE_PATH = Path(__file__).parent / "air_quality_sample.json"


@pytest.fixture(autouse=True)
def clean_aq_cache():
    aq.clear_cache()
    yield
    aq.clear_cache()


@pytest.fixture
def sample_raw() -> str:
    return SAMPLE_PATH.read_text(encoding="utf-8")


def test_parse_official_sample_buena_and_pollutants(sample_raw: str):
    parsed = aq.parse_official(sample_raw, "60")

    assert parsed["station"] == "MAZARREDO"
    assert parsed["level"] == "Buena"
    assert parsed["measured_at"] == "2026-12-07T08:00:00Z"
    assert parsed["pollutants"] == {
        "NO2": 23.0,
        "O3": 34.0,
        "PM10": 11.0,
        "PM2,5": 6.0,
    }


def test_parse_official_skips_sin_datos(sample_raw: str):
    parsed = aq.parse_official(sample_raw, "MAZARREDO")

    assert "SO2" not in parsed["pollutants"]


def test_parse_official_station_not_found_raises_value_error(sample_raw: str):
    with pytest.raises(ValueError):
        aq.parse_official(sample_raw, "999")


def test_get_official_air_quality_no_url_configured(monkeypatch):
    monkeypatch.delenv("OFFICIAL_AQ_URL", raising=False)

    def fake_fetcher(url: str, timeout: float = 8.0) -> str:
        raise AssertionError("fetcher should not be called when URL is missing")

    res = aq.get_official_air_quality(
        url="",
        station="60",
        fetcher=fake_fetcher,
        now=1000.0,
    )

    assert res["available"] is False
    assert res["cached"] is False
    assert res["stale"] is False
    assert "OFFICIAL_AQ_URL" in (res["error"] or "")


def test_get_official_air_quality_cache_hit_and_stale_fallback(sample_raw: str):
    calls = 0

    def fake_fetcher(url: str, timeout: float = 8.0) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return sample_raw
        raise RuntimeError("Open Data Euskadi unreachable")

    # 1. Initial fetch -> populates cache
    first = aq.get_official_air_quality(
        url="https://example.test/aq.json",
        station="60",
        cache_seconds=300,
        fetcher=fake_fetcher,
        now=1000.0,
    )
    assert first["available"] is True
    assert first["cached"] is False
    assert first["stale"] is False
    assert calls == 1

    # 2. Within TTL -> cache hit, fetcher not called again
    second = aq.get_official_air_quality(
        url="https://example.test/aq.json",
        station="60",
        cache_seconds=300,
        fetcher=fake_fetcher,
        now=1100.0,
    )
    assert second["available"] is True
    assert second["cached"] is True
    assert second["stale"] is False
    assert calls == 1

    # 3. Past TTL and fetch fails -> fallback to cached data with stale=True
    third = aq.get_official_air_quality(
        url="https://example.test/aq.json",
        station="60",
        cache_seconds=300,
        fetcher=fake_fetcher,
        now=2000.0,
    )
    assert third["available"] is True
    assert third["cached"] is True
    assert third["stale"] is True
    assert third["level"] == "Buena"
    assert calls == 2