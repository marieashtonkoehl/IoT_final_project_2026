"""GET /report (#44): the endpoint with the in-memory store, and the report queries.

The statistics themselves are tested in test_analytics.py. Here: the answer's
shape, the range parameter, empty data, InfluxDB down, and that the
MemoryStore rows give the same local days as the Flux queries would.

Server clock (conftest TEST_NOW): Tue 1 Dec 2026, 12:00 UTC = 13:00 in Madrid.
"""

import pytest

from app import storage
from conftest import make_press, utc


def reading(timestamp: str, **values) -> dict:
    return {"station_id": "deusto-ria-01", "timestamp": timestamp, **values}


@pytest.fixture
def some_data(client):
    """Mon 30 Nov: 2 accepted presses at 11:00 local, 1 cooldown, two readings.
    Tue 1 Dec (today): one manual unlock. Fri 20 Nov: passers-by only (only in 30d)."""
    client.post("/readings", json=reading("2026-11-20T10:00:00Z", motion_count=3))
    client.post("/presses", json=make_press("2026-11-30T10:00:00Z"))
    client.post("/presses", json=make_press("2026-11-30T10:00:05Z"))  # cooldown: not counted
    client.post("/presses", json=make_press("2026-11-30T10:00:20Z"))
    client.post("/readings", json=reading("2026-11-30T09:00:00Z", temperature_c=10.0, motion_count=4))
    client.post("/readings", json=reading("2026-11-30T15:00:00Z", temperature_c=20.0, motion_count=6))
    storage.save_reward("deusto-ria-01", "manual", 0, 3)  # time = TEST_NOW


def test_report_shape(client, some_data):
    response = client.get("/report", params={"range": "7d"})
    assert response.status_code == 200
    body = response.json()
    assert list(body) == [
        "range", "from", "to", "first_day", "days_counted", "presses", "by_hour",
        "daily", "environment_averages", "weekly", "plants",
    ]
    assert (body["range"], body["from"], body["to"]) == ("7d", "2026-11-25", "2026-12-01")
    assert (body["first_day"], body["days_counted"]) == ("2026-11-30", 2)
    assert body["presses"] == {
        "total": 2,
        "average_per_day": 1.0,
        "median_per_day": 1.0,
        "best_day": {"date": "2026-11-30", "count": 2},
    }
    # 11:00 local: 2 on 30 Nov, 0 on 1 Dec.
    assert body["by_hour"][11] == {"hour": 11, "median": 1.0, "average": 1.0}
    assert len(body["by_hour"]) == 24
    assert body["daily"][0] == {
        "date": "2026-11-30",
        "presses": 2,
        "passersby": 10,
        "plants_target": 0,
        "plants_manual": 0,
        "presses_per_100_passersby": 20.0,
        "temperature_c": 15.0,
        "humidity_pct": None,
        "light_pct": None,
        "pressure_hpa": None,
        "soil_moisture_pct": None,
        "tvoc_ppb": None,
        "eco2_ppm": None,
    }
    assert body["daily"][1]["plants_manual"] == 1
    assert body["daily"][1]["temperature_c"] is None  # no reading today: null, not 0
    assert body["environment_averages"]["temperature_c"] == 15.0
    assert body["weekly"] == [
        {"week_start": "2026-11-30", "days": 2, "partial": True, "presses": 2,
         "passersby": 10, "plants_target": 0, "plants_manual": 1, "change_pct": None},
    ]
    assert body["plants"] == {"total_target": 0, "total_manual": 1}


def test_report_default_range_is_30d(client, some_data):
    body = client.get("/report").json()
    assert (body["range"], body["from"], body["to"]) == ("30d", "2026-11-02", "2026-12-01")
    assert body["first_day"] == "2026-11-20"  # the reading of 20 Nov is inside 30 days
    assert body["days_counted"] == 12
    first = body["daily"][0]
    assert (first["date"], first["presses"], first["passersby"]) == ("2026-11-20", 0, 3)
    assert body["presses"]["total"] == 2
    assert body["presses"]["median_per_day"] == 0  # 11 of the 12 days have no presses


def test_report_7d_leaves_out_older_days(client, some_data):
    body = client.get("/report?range=7d").json()
    assert "2026-11-20" not in [d["date"] for d in body["daily"]]


def test_report_24h_is_today_only(client, some_data):
    # #114: today (Tue 1 Dec) since local midnight. Two presses today at 09:00 and
    # 11:00 local; the presses of 30 Nov are left out. The first press today is
    # the 3rd in the round (PRESSES_PER_PLANT=3 in conftest): one plant earned today.
    client.post("/presses", json=make_press("2026-12-01T08:00:00Z"))
    client.post("/presses", json=make_press("2026-12-01T10:00:00Z"))
    response = client.get("/report", params={"range": "24h"})
    assert response.status_code == 200
    body = response.json()
    assert (body["range"], body["from"], body["to"]) == ("24h", "2026-12-01", "2026-12-01")
    assert (body["first_day"], body["days_counted"]) == ("2026-12-01", 1)
    assert body["presses"] == {
        "total": 2,
        "average_per_day": 2.0,
        "median_per_day": 2.0,
        "best_day": {"date": "2026-12-01", "count": 2},
    }
    assert [d["date"] for d in body["daily"]] == ["2026-12-01"]
    # one day: median = average = the presses in that hour today
    assert body["by_hour"][9] == {"hour": 9, "median": 1.0, "average": 1.0}
    assert body["by_hour"][12] == {"hour": 12, "median": 0, "average": 0.0}
    assert body["by_hour"][14] == {"hour": 14, "median": None, "average": None}  # not started yet
    assert body["weekly"] == [
        {"week_start": "2026-11-30", "days": 1, "partial": True, "presses": 2,
         "passersby": 0, "plants_target": 1, "plants_manual": 1, "change_pct": None},
    ]
    assert body["plants"] == {"total_target": 1, "total_manual": 1}


def test_report_24h_without_data_today(client):
    # Data only yesterday: today has nothing to count yet.
    client.post("/presses", json=make_press("2026-11-30T10:00:00Z"))
    body = client.get("/report?range=24h").json()
    assert (body["from"], body["to"]) == ("2026-12-01", "2026-12-01")
    assert (body["first_day"], body["days_counted"]) == (None, 0)
    assert body["presses"]["total"] == 0


@pytest.mark.parametrize("bad", ["1d", "24H", "1y", "7", ""])
def test_report_rejects_other_ranges(client, bad):
    assert client.get("/report", params={"range": bad}).status_code == 422


def test_report_with_no_data(client):
    response = client.get("/report")
    assert response.status_code == 200
    body = response.json()
    assert (body["first_day"], body["days_counted"]) == (None, 0)
    assert body["presses"]["total"] == 0
    assert body["presses"]["best_day"] is None
    assert body["daily"] == [] and body["weekly"] == []
    assert body["by_hour"][0] == {"hour": 0, "median": None, "average": None}


def test_report_needs_no_login(client):
    # `client` is not logged in.
    assert client.get("/report").status_code == 200


def test_report_answers_503_when_database_is_down(client, monkeypatch):
    def down(*args, **kwargs):
        raise storage.StorageUnavailable("test")

    monkeypatch.setattr(storage, "get_report_rows", down)
    assert client.get("/report").status_code == 503


# The Flux queries (text only, no database)

@pytest.mark.parametrize(
    "build",
    [
        storage.report_presses_per_hour_query,
        storage.report_environment_per_day_query,
        storage.report_footfall_per_day_query,
        storage.report_rewards_per_day_query,
    ],
)
def test_report_queries_use_local_time_and_start(build):
    query = build("pollinator", "deusto-ria-01", utc("2026-11-24T23:00:00Z"))
    assert 'timezone.location(name: "Europe/Madrid")' in query
    assert "range(start: 2026-11-24T23:00:00Z" in query
    assert "createEmpty: false" in query
    assert 'timeSrc: "_start"' in query


def test_report_presses_query_sums_accepted_per_hour():
    query = storage.report_presses_per_hour_query("pollinator", "deusto-ria-01", utc("2026-11-24T23:00:00Z"))
    assert 'r.result == "accepted"' in query
    assert "aggregateWindow(every: 1h, fn: sum" in query
    # Our `result` tag must not reach the answer (see KEEP_USED_COLUMNS).
    lines = [line.strip() for line in query.strip().splitlines()]
    assert lines[-1] == '|> keep(columns: ["_time", "_value"])'


def test_report_rewards_query_keeps_the_trigger():
    query = storage.report_rewards_per_day_query("pollinator", "deusto-ria-01", utc("2026-11-24T23:00:00Z"))
    assert "aggregateWindow(every: 1d, fn: count" in query
    assert 'keep(columns: ["_time", "_value", "trigger"])' in query
