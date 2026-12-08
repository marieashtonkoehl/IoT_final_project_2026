"""Tests for the outdoor weather from Open-Meteo (issue #36).

No test calls the real internet: Open-Meteo's answer comes from
weather_sample.json (a hand-made answer in Open-Meteo's format), served by a
fake urlopen. conftest.py's `no_internet` fails any request we forgot to fake.
"""

import io
import json
import logging
from datetime import timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

from app import storage, weather
from conftest import make_press, stored, utc

SAMPLE_FILE = Path(__file__).parent / "weather_sample.json"

# The sample's current.time is 12:45 Madrid time (winter, UTC+1).
SAMPLE_OBSERVED_AT = utc("2026-12-01T11:45:00Z")


def sample() -> dict:
    """A fresh copy of the sample answer (tests may change it)."""
    return json.loads(SAMPLE_FILE.read_text(encoding="utf-8"))


def answer_with(body: bytes):
    """A fake urlopen that answers `body` and records the URLs asked for."""

    def fake_urlopen(request, timeout=None):
        fake_urlopen.urls.append(request.full_url)
        fake_urlopen.timeouts.append(timeout)
        return io.BytesIO(body)  # has read() and works in a with-block, like a response

    fake_urlopen.urls = []
    fake_urlopen.timeouts = []
    return fake_urlopen


def failing_with(error: Exception):
    """A fake urlopen that raises `error` (no network, HTTP 5xx, ...)."""

    def fake_urlopen(request, timeout=None):
        raise error

    return fake_urlopen


def sample_weather(observed_at=SAMPLE_OBSERVED_AT) -> weather.Weather:
    return weather.Weather(
        temp_c=13.2,
        humidity_pct=81.0,
        precipitation_mm=0.3,
        wind_kmh=11.5,
        cloud_cover_pct=92.0,
        weather_code=61,
        is_day=True,
        observed_at=observed_at,
    )



# Parsing the answer (no network at all)


def test_parse_sample_answer():
    value = weather.parse_current(sample())
    assert value == sample_weather()
    # Types and units as in the field names: floats in °C, %, mm, km/h.
    assert isinstance(value.humidity_pct, float)  # 81 in the JSON
    assert isinstance(value.cloud_cover_pct, float)  # 92 in the JSON
    assert isinstance(value.weather_code, int)
    assert value.is_day is True


def test_observed_at_is_utc():
    # 12:45 local time in winter (UTC+1) = 11:45 UTC.
    value = weather.parse_current(sample())
    assert value.observed_at == SAMPLE_OBSERVED_AT
    assert value.observed_at.utcoffset() == timedelta(0)


def test_observed_at_in_summer_time():
    data = sample()
    data["current"]["time"] = "2026-07-01T12:45"
    data["utc_offset_seconds"] = 7200  # CEST
    assert weather.parse_current(data).observed_at == utc("2026-07-01T10:45:00Z")


def test_night_is_false():
    data = sample()
    data["current"]["is_day"] = 0
    assert weather.parse_current(data).is_day is False


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.pop("current"),
        lambda d: d.update(current="not an object"),
        lambda d: d["current"].pop("temperature_2m"),
        lambda d: d["current"].update(temperature_2m=None),
        lambda d: d["current"].update(wind_speed_10m="windy"),
        lambda d: d["current"].update(precipitation=True),
        lambda d: d["current"].update(weather_code=61.5),
        lambda d: d["current"].update(is_day=2),
        lambda d: d["current"].pop("time"),
        lambda d: d["current"].update(time="yesterday"),
        lambda d: d.pop("utc_offset_seconds"),
        lambda d: d["current_units"].update(wind_speed_10m="m/s"),
        lambda d: d["current_units"].update(temperature_2m="°F"),
        lambda d: d.update(error=True, reason="Latitude must be in range of -90 to 90°."),
    ],
)
def test_bad_answer_raises_weather_unavailable(change):
    data = sample()
    change(data)
    with pytest.raises(weather.WeatherUnavailable):
        weather.parse_current(data)


@pytest.mark.parametrize("data", [None, [], "text", 42])
def test_answer_that_is_not_an_object(data):
    with pytest.raises(weather.WeatherUnavailable):
        weather.parse_current(data)



# Fetching (fake urlopen)


def test_fetch_asks_open_meteo_for_the_right_values(monkeypatch):
    fake = answer_with(SAMPLE_FILE.read_bytes())
    monkeypatch.setattr(weather, "urlopen", fake)
    assert weather.fetch_current(43.271, -2.939) == sample_weather()
    url = fake.urls[0]
    assert url.startswith("https://api.open-meteo.com/v1/forecast?")
    assert "latitude=43.271" in url and "longitude=-2.939" in url
    assert (
        "current=temperature_2m%2Crelative_humidity_2m%2Cprecipitation%2C"
        "wind_speed_10m%2Ccloud_cover%2Cweather_code%2Cis_day" in url
    )
    assert "timezone=Europe%2FMadrid" in url
    assert fake.timeouts == [5]


@pytest.mark.parametrize("body", [b"", b"<html>Bad gateway</html>", b"{\"current\":", b"\xff\xfe"])
def test_fetch_bad_json(monkeypatch, body):
    monkeypatch.setattr(weather, "urlopen", answer_with(body))
    with pytest.raises(weather.WeatherUnavailable):
        weather.fetch_current(43.271, -2.939)


def test_fetch_missing_current(monkeypatch):
    data = sample()
    del data["current"]
    monkeypatch.setattr(weather, "urlopen", answer_with(json.dumps(data).encode()))
    with pytest.raises(weather.WeatherUnavailable):
        weather.fetch_current(43.271, -2.939)


@pytest.mark.parametrize(
    "error",
    [
        HTTPError("https://api.open-meteo.com", 503, "Service Unavailable", None, io.BytesIO(b"")),
        HTTPError("https://api.open-meteo.com", 400, "Bad Request", None, io.BytesIO(b"")),
        URLError("Name or service not known"),  # no DNS / no internet
        TimeoutError("timed out"),
        ConnectionResetError(),
    ],
)
def test_fetch_http_and_network_errors(monkeypatch, error):
    monkeypatch.setattr(weather, "urlopen", failing_with(error))
    with pytest.raises(weather.WeatherUnavailable):
        weather.fetch_current(43.271, -2.939)



# Cache: fresh or older than 1 hour


def test_cache_is_empty_at_start():
    assert weather.latest() is None


def test_cache_keeps_value_and_fetch_time(clock):
    weather.remember(sample_weather(), clock["now"])
    assert weather.latest() == (sample_weather(), clock["now"])


def test_fresh_is_younger_than_one_hour(clock):
    now = clock["now"]
    assert weather.is_fresh(now - timedelta(minutes=59, seconds=59), now) is True
    assert weather.is_fresh(now - timedelta(hours=1), now) is False
    assert weather.is_fresh(now - timedelta(hours=3), now) is False



# Weather stored with a press


def press_at(client, timestamp: str):
    response = client.post("/presses", json=make_press(timestamp))
    assert response.status_code == 200
    return response.json()


WEATHER_PRESS_FIELDS = {
    "weather_temp_c",
    "weather_precipitation_mm",
    "weather_wind_kmh",
    "weather_code",
}


def test_press_gets_fresh_weather(client, store, clock):
    # Fetched 10 min ago, press now (12:00, observed 11:45).
    weather.remember(sample_weather(), clock["now"] - timedelta(minutes=10))
    press_at(client, "2026-12-01T12:00:00Z")
    fields = stored(store, "presses")[0]["fields"]
    assert fields["weather_temp_c"] == 13.2
    assert fields["weather_precipitation_mm"] == 0.3
    assert fields["weather_wind_kmh"] == 11.5
    assert fields["weather_code"] == 61
    assert isinstance(fields["weather_temp_c"], float)
    assert isinstance(fields["weather_code"], int)
    # Only these four: humidity, cloud cover, day/night are only in `weather`.
    assert "cloud_cover_pct" not in fields and "is_day" not in fields


def test_press_without_weather_is_unchanged(client, store):
    # Nothing fetched yet (e.g. no internet since the start).
    answer = press_at(client, "2026-12-01T12:00:00Z")
    assert answer == {"result": "accepted", "count": 1, "presses_per_plant": 3}
    fields = stored(store, "presses")[0]["fields"]
    assert not WEATHER_PRESS_FIELDS & fields.keys()
    assert fields["temperature_c"] == 17.4  # the station's own sensors as always


def test_press_ignores_weather_older_than_one_hour(client, store, clock):
    weather.remember(sample_weather(), clock["now"] - timedelta(hours=1, minutes=1))
    answer = press_at(client, "2026-12-01T12:00:00Z")
    assert answer["result"] == "accepted"
    assert not WEATHER_PRESS_FIELDS & stored(store, "presses")[0]["fields"].keys()


def test_late_press_does_not_get_todays_weather(client, store, clock):
    # A press sent hours late from the offline buffer (#83): the weather of
    # now is not the weather at that press.
    weather.remember(sample_weather(), clock["now"])
    press_at(client, "2026-11-30T08:00:00Z")
    assert not WEATHER_PRESS_FIELDS & stored(store, "presses")[0]["fields"].keys()


def test_rejected_press_gets_weather_too(client, store, clock):
    # Every press is stored, so every press gets the weather.
    weather.remember(sample_weather(), clock["now"])
    press_at(client, "2026-12-01T11:59:50Z")
    press_at(client, "2026-12-01T11:59:55Z")  # inside the 10 s cooldown
    presses = stored(store, "presses")
    assert presses[1]["tags"]["result"] == "cooldown"
    assert presses[1]["fields"]["weather_temp_c"] == 13.2


def test_press_never_calls_open_meteo(client, store, monkeypatch):
    # Even with an empty cache a press must not fetch (conftest's
    # no_internet would raise; this makes the promise explicit).
    calls = []
    monkeypatch.setattr(weather, "urlopen", lambda *a, **k: calls.append(a))
    press_at(client, "2026-12-01T12:00:00Z")
    assert calls == []



# GET /weather


def test_get_weather_before_first_fetch(client):
    response = client.get("/weather")
    assert response.status_code == 200
    assert response.json() == {
        "temp_c": None,
        "humidity_pct": None,
        "precipitation_mm": None,
        "wind_kmh": None,
        "cloud_cover_pct": None,
        "weather_code": None,
        "is_day": None,
        "observed_at": None,
        "fetched_at": None,
        "stale": True,
        "source": "Open-Meteo",
        "attribution": "Weather data by Open-Meteo.com",
        "attribution_url": "https://open-meteo.com/",
    }


def test_get_weather_with_fresh_value(client, clock):
    weather.remember(sample_weather(), utc("2026-12-01T11:52:10Z"))
    response = client.get("/weather")
    assert response.status_code == 200
    assert response.json() == {
        "temp_c": 13.2,
        "humidity_pct": 81.0,
        "precipitation_mm": 0.3,
        "wind_kmh": 11.5,
        "cloud_cover_pct": 92.0,
        "weather_code": 61,
        "is_day": True,
        "observed_at": "2026-12-01T11:45:00Z",
        "fetched_at": "2026-12-01T11:52:10Z",
        "stale": False,
        "source": "Open-Meteo",
        "attribution": "Weather data by Open-Meteo.com",
        "attribution_url": "https://open-meteo.com/",
    }


def test_get_weather_old_value_is_stale(client, clock):
    weather.remember(sample_weather(), clock["now"] - timedelta(hours=2))
    body = client.get("/weather").json()
    assert body["stale"] is True
    assert body["temp_c"] == 13.2  # still shown, the page decides how


def test_get_weather_needs_no_login(client):
    # `client` is not logged in.
    assert client.get("/weather").status_code == 200



# Refresher: one step, no real thread, no network


def test_refresh_writes_a_weather_point(monkeypatch, store, clock):
    monkeypatch.setattr(weather, "urlopen", answer_with(SAMPLE_FILE.read_bytes()))
    assert weather.refresh_once() is True
    assert weather.latest() == (sample_weather(), clock["now"])
    assert stored(store, "weather") == [
        {
            "measurement": "weather",
            "tags": {"station_id": "deusto-ria-01"},
            "fields": {
                "temp_c": 13.2,
                "humidity_pct": 81.0,
                "precipitation_mm": 0.3,
                "wind_kmh": 11.5,
                "cloud_cover_pct": 92.0,
                "weather_code": 61,
                "is_day": True,
            },
            "time": SAMPLE_OBSERVED_AT,  # observed by Open-Meteo, not fetched
        }
    ]


def test_refresh_error_keeps_the_old_value(monkeypatch, store, clock):
    old_fetch = clock["now"] - timedelta(minutes=15)
    weather.remember(sample_weather(), old_fetch)
    monkeypatch.setattr(weather, "urlopen", failing_with(URLError("no internet")))
    assert weather.refresh_once() is False
    assert weather.latest() == (sample_weather(), old_fetch)
    assert stored(store, "weather") == []


def test_refresh_warns_once_per_failure_streak(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="app.weather")
    monkeypatch.setattr(weather, "urlopen", failing_with(URLError("no internet")))
    weather.refresh_once()
    weather.refresh_once()
    weather.refresh_once()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1

    # Works again: one INFO line, and the next failure warns again.
    monkeypatch.setattr(weather, "urlopen", answer_with(SAMPLE_FILE.read_bytes()))
    weather.refresh_once()
    assert "Weather fetched" in caplog.text
    monkeypatch.setattr(weather, "urlopen", failing_with(URLError("no internet")))
    weather.refresh_once()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2


def test_refresh_logs_recovery(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="app.weather")
    monkeypatch.setattr(weather, "urlopen", answer_with(SAMPLE_FILE.read_bytes()))
    weather.refresh_once()  # first value
    monkeypatch.setattr(weather, "urlopen", failing_with(URLError("no internet")))
    weather.refresh_once()
    monkeypatch.setattr(weather, "urlopen", answer_with(SAMPLE_FILE.read_bytes()))
    weather.refresh_once()
    assert "Weather available again" in caplog.text


def test_refresh_with_database_down_still_updates_the_cache(monkeypatch, store, clock, caplog):
    def database_down(records):
        raise storage.StorageUnavailable("Database not available")

    monkeypatch.setattr(store, "write", database_down)
    monkeypatch.setattr(weather, "urlopen", answer_with(SAMPLE_FILE.read_bytes()))
    assert weather.refresh_once() is True  # no exception
    assert weather.latest() == (sample_weather(), clock["now"])
    weather.refresh_once()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1  # once per streak, not every 15 min



# Start / stop


def test_disabled_starts_no_thread_and_sends_no_request(monkeypatch):
    # conftest sets WEATHER_ENABLED=false; no_internet would fail any request.
    assert weather.settings.weather_enabled is False
    weather.start()
    assert weather._thread is None
    weather.stop()  # nothing to stop, no error
