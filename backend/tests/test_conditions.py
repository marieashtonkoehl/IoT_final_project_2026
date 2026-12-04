"""Tests for the good / fair / poor levels. Run from backend/:  python -m pytest -q"""

from app.conditions import pollinator_level, air_quality_level, soil_is_dry


def test_pollinator():
    assert pollinator_level(24, 80, 50) == "good"
    assert pollinator_level(24, 25, 50) == "fair"    # shade
    assert pollinator_level(24, 5, 50) == "poor"     # dark
    assert pollinator_level(24, 80, 25) == "fair"    # dry air
    assert pollinator_level(24, 80, 10) == "poor"    # very dry air
    assert pollinator_level(None, None, None) == "unknown"


def test_pollinator_humidity_high():
    assert pollinator_level(24, 80, 75) == "good"    # normal humid day in Bilbao
    assert pollinator_level(24, 80, 85) == "fair"
    assert pollinator_level(24, 80, 95) == "poor"    # fog or rain


def test_pollinator_temperature():
    assert pollinator_level(15, 80, 50) == "fair"    # between 13 and 17 C
    assert pollinator_level(11, 80, 50) == "poor"    # too cold
    assert pollinator_level(40, 80, 50) == "poor"    # too hot


def test_pollinator_boundaries():
    assert pollinator_level(17, 80, 50) == "good"    # exactly at the limit
    assert pollinator_level(13, 80, 50) == "fair"
    assert pollinator_level(12.9, 80, 50) == "poor"


def test_pollinator_missing_values():
    assert pollinator_level(None, 80, 50) == "unknown"   # no temperature: cannot judge
    assert pollinator_level(24) == "good"                # light and humidity optional


def test_air_quality():
    assert air_quality_level(100, 600) == "good"
    assert air_quality_level(100, 900) == "fair"
    assert air_quality_level(100, 1200) == "poor"
    assert air_quality_level(1000, 600) == "poor"


def test_air_quality_missing_values():
    assert air_quality_level() == "unknown"
    assert air_quality_level(100, None) == "good"        # one value is enough


def test_conditions_endpoint(client):
    client.post("/readings", json={
        "station_id": "deusto-ria-01", "timestamp": "2026-11-20T11:45:00Z",
        "temperature_c": 24.0, "humidity_pct": 50.0, "light_pct": 80.0,
        "tvoc_ppb": 100, "eco2_ppm": 600,
    })
    # Fails with 404 if the route is below app.mount("/") in main.py.
    response = client.get("/conditions")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"readings", "pollinator_conditions", "air_quality", "soil_dry"}
    # Wrong key names (not as in docs/data-model.md) would give "unknown".
    assert body["pollinator_conditions"] != "unknown"
    assert body["air_quality"] != "unknown"
    assert body["readings"]["temperature_c"] == 24.0
    assert body["readings"]["timestamp"] == "2026-11-20T11:45:00Z"


def test_conditions_without_readings_are_unknown(client):
    # No fake values: nothing stored yet -> empty readings, levels "unknown".
    body = client.get("/conditions").json()
    assert body["readings"] == {}
    assert body["pollinator_conditions"] == "unknown"


def test_soil_is_dry():
    assert soil_is_dry(12.0, 20) is True       # dry: please water
    assert soil_is_dry(19.9, 20) is True
    assert soil_is_dry(20.0, 20) is False      # exactly at the limit: still ok
    assert soil_is_dry(45.0, 20) is False
    assert soil_is_dry(None, 20) is None       # no value: no reminder


def test_conditions_endpoint_soil_dry(client):
    client.post("/readings", json={
        "station_id": "deusto-ria-01", "timestamp": "2026-11-20T11:45:00Z",
        "soil_moisture_pct": 5.0,
    })
    assert client.get("/conditions").json()["soil_dry"] is True


def test_conditions_without_soil_value_is_null(client):
    assert client.get("/conditions").json()["soil_dry"] is None