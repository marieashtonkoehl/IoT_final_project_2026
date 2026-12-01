"""GET /api/dashboard (#33)."""

from datetime import timedelta

import pytest

from app import storage
from conftest import TEST_NOW, make_press, stored, utc


def iso(moment) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


NOW = utc(TEST_NOW)  # the fake server clock of the tests


def test_dashboard_with_no_data(client):
    body = client.get("/api/dashboard").json()
    assert body["latest"] == {}  # no fake values
    assert body["presses_per_day"] == []


def test_dashboard_latest_has_values_and_timestamp(client):
    client.post("/readings", json={"station_id": "deusto-ria-01", "timestamp": iso(NOW - timedelta(minutes=5)),
                                   "temperature_c": 18.0, "light_pct": 40.0})
    client.post("/readings", json={"station_id": "deusto-ria-01", "timestamp": iso(NOW),
                                   "temperature_c": 19.5})
    latest = client.get("/api/dashboard").json()["latest"]
    assert latest["temperature_c"] == 19.5
    assert latest["light_pct"] == 40.0  # newest value of each sensor
    assert latest["timestamp"] == iso(NOW)


def test_dashboard_counts_only_accepted_presses(client, store):
    # 1 accepted + 2 cooldown in the same second
    for _ in range(3):
        client.post("/presses", json=make_press(iso(NOW)))
    assert len(stored(store, "presses")) >= 2
    days = client.get("/api/dashboard?range=7d").json()["presses_per_day"]
    assert [d["count"] for d in days] == [1]


def test_dashboard_chart_times_are_local(client):
    # 11:00 UTC is 12:00 in Madrid in December (UTC+1).
    client.post("/readings", json={"station_id": "deusto-ria-01", "timestamp": "2026-12-01T11:00:00Z",
                                   "temperature_c": 18.0})
    conditions = client.get("/api/dashboard").json()["conditions"]
    assert conditions["temperature_c"] == [{"time": "2026-12-01 12:00", "value": 18.0}]


def test_dashboard_rejects_unknown_range(client):
    assert client.get("/api/dashboard?range=1y").status_code == 400


def test_dashboard_answers_503_when_database_is_down(client, monkeypatch):
    def down(*args, **kwargs):
        raise storage.StorageUnavailable("test")

    monkeypatch.setattr(storage, "get_latest_environment", down)
    assert client.get("/api/dashboard").status_code == 503
    assert client.get("/conditions").status_code == 503


@pytest.mark.parametrize("range_str, every", [("24h", "10m"), ("7d", "1h"), ("30d", "6h")])
def test_series_query_is_averaged(range_str, every):
    query = storage.environment_series_query("pollinator", "deusto-ria-01", range_str)
    assert f"aggregateWindow(every: {every}, fn: mean" in query


def test_presses_per_day_query_counts_accepted_local_days():
    query = storage.presses_per_day_query("pollinator", "deusto-ria-01", "7d")
    assert 'r.result == "accepted"' in query
    assert 'timezone.location(name: "Europe/Madrid")' in query
    assert 'timeSrc: "_start"' in query
    # Our `result` tag must not reach the answer (see KEEP_USED_COLUMNS).
    lines = [line.strip() for line in query.strip().splitlines()]
    assert lines[-1] == '|> keep(columns: ["_time", "_value"])'  # the LAST step
