"""Tests for the endpoints.

Settings in these tests (see conftest.py):
cooldown 10 s, daily cap 5, presses per plant 3.

Run from the backend/ folder:  pytest
"""

from dataclasses import replace

import pytest

from app import main, storage
from app.models import PiHealthIn
from conftest import make_press, stored, utc


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_first_press_is_accepted(client):
    response = client.post("/presses", json=make_press("2026-11-20T11:42:05Z"))
    assert response.status_code == 200
    assert response.json() == {"result": "accepted", "count": 1, "presses_per_plant": 3}


def test_press_inside_cooldown(client):
    client.post("/presses", json=make_press("2026-11-20T11:42:00Z"))

    # 5 s later: inside the 10 s cooldown -> does not count
    response = client.post("/presses", json=make_press("2026-11-20T11:42:05Z"))
    assert response.json() == {"result": "cooldown", "count": 1, "presses_per_plant": 3}

    # 10 s after the first (accepted) press: cooldown is over
    response = client.post("/presses", json=make_press("2026-11-20T11:42:10Z"))
    assert response.json()["result"] == "accepted"
    assert response.json()["count"] == 2


def test_daily_cap(client):
    # 5 accepted presses, 1 minute apart (cap = 5)
    for minute in range(5):
        response = client.post("/presses", json=make_press(f"2026-11-20T10:0{minute}:00Z"))
        assert response.json()["result"] == "accepted"

    # 6th press the same day -> daily cap
    response = client.post("/presses", json=make_press("2026-11-20T12:00:00Z"))
    assert response.json()["result"] == "daily_cap"

    # 23:30Z on 20 Nov is 00:30 on 21 Nov in Madrid (UTC+1): a new day
    response = client.post("/presses", json=make_press("2026-11-20T23:30:00Z"))
    assert response.json()["result"] == "accepted"


def test_count_resets_after_presses_per_plant(client):
    # 3 presses per plant: the answers show 1, 2, 3 ...
    counts = []
    for second in ["00", "20", "40"]:
        response = client.post("/presses", json=make_press(f"2026-11-20T11:00:{second}Z"))
        counts.append(response.json()["count"])
    assert counts == [1, 2, 3]

    # ... and the next accepted press starts a new cycle at 1
    response = client.post("/presses", json=make_press("2026-11-20T11:01:00Z"))
    assert response.json() == {"result": "accepted", "count": 1, "presses_per_plant": 3}


def test_reading_with_nulls_and_missing_fields(client):
    body = {
        "station_id": "deusto-ria-01",
        "timestamp": "2026-11-20T11:45:00Z",
        "temperature_c": None,  # failed sensor
        "light_pct": 69.8,
        # the other sensors were not read this time: left out
    }
    response = client.post("/readings", json=body)
    assert response.status_code == 200
    assert response.json() == {"status": "received"}


def test_reading_with_wrong_type_is_rejected(client):
    body = {
        "station_id": "deusto-ria-01",
        "timestamp": "2026-11-20T11:45:00Z",
        "temperature_c": "warm",
    }
    response = client.post("/readings", json=body)
    assert response.status_code == 422  # Pydantic validation error


def test_unknown_station_is_rejected(client):
    body = make_press("2026-11-20T11:42:05Z")
    body["station_id"] = "other-01"
    response = client.post("/presses", json=body)
    assert response.status_code == 400


def test_frontend_is_served(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "Pollinator Station" in response.text


# What is stored (InfluxDB is replaced by the MemoryStore, see conftest.py)


def test_every_press_is_stored_with_its_result(client, store):
    client.post("/presses", json=make_press("2026-11-20T11:42:00Z"))  # accepted
    client.post("/presses", json=make_press("2026-11-20T11:42:05Z"))  # cooldown

    presses = stored(store, "presses")
    assert [p["tags"]["result"] for p in presses] == ["accepted", "cooldown"]
    assert all(p["tags"]["station_id"] == "deusto-ria-01" for p in presses)
    # The rejected press keeps the current progress (1), it does not add to it.
    assert [p["fields"]["progress_count"] for p in presses] == [1, 1]
    assert all(p["fields"]["count"] == 1 for p in presses)
    # Point time = the timestamp from the message.
    assert presses[1]["time"] == utc("2026-11-20T11:42:05Z")


def test_daily_cap_press_is_stored(client, store):
    for minute in range(5):
        client.post("/presses", json=make_press(f"2026-11-20T10:0{minute}:00Z"))
    client.post("/presses", json=make_press("2026-11-20T12:00:00Z"))

    assert stored(store, "presses")[-1]["tags"]["result"] == "daily_cap"


def test_press_with_null_sensor_is_stored_without_it(client, store):
    body = make_press("2026-11-20T11:42:05Z")
    body["temperature_c"] = None  # failed sensor
    response = client.post("/presses", json=body)
    assert response.json()["result"] == "accepted"

    fields = stored(store, "presses")[0]["fields"]
    assert "temperature_c" not in fields
    assert fields["humidity_pct"] == 62.0


def test_reading_is_split_into_environment_and_footfall(client, store):
    body = {
        "station_id": "deusto-ria-01",
        "timestamp": "2026-11-20T11:45:00Z",
        "temperature_c": None,  # failed sensor: left out
        "humidity_pct": 61,  # sent as a whole number: must be stored as a float
        "tvoc_ppb": 115,
        "motion_count": 9,
        "interval_s": 600,
    }
    client.post("/readings", json=body)

    environment = stored(store, "environment")
    footfall = stored(store, "footfall")
    assert len(environment) == 1 and len(footfall) == 1
    assert environment[0]["fields"] == {"humidity_pct": 61.0, "tvoc_ppb": 115}
    assert isinstance(environment[0]["fields"]["humidity_pct"], float)
    assert footfall[0]["fields"] == {"motion_count": 9, "interval_s": 600}
    assert footfall[0]["tags"] == {"station_id": "deusto-ria-01"}


def test_reading_without_pir_count_writes_no_footfall(client, store):
    body = {"station_id": "deusto-ria-01", "timestamp": "2026-11-20T11:45:00Z", "light_pct": 69.8}
    client.post("/readings", json=body)
    assert len(stored(store, "environment")) == 1
    assert stored(store, "footfall") == []


def test_reading_with_only_pir_count_writes_no_environment(client, store):
    body = {"station_id": "deusto-ria-01", "timestamp": "2026-11-20T11:45:00Z", "motion_count": 3}
    client.post("/readings", json=body)
    assert stored(store, "environment") == []
    assert stored(store, "footfall")[0]["fields"] == {"motion_count": 3}



# Progress after a restart


def restart_back_end(store):
    """Like a restart: same database, but the progress count in memory is gone."""
    storage.use_store(store)


def test_progress_is_restored_after_restart(client, store):
    client.post("/presses", json=make_press("2026-11-20T11:00:00Z"))
    client.post("/presses", json=make_press("2026-11-20T11:00:20Z"))
    restart_back_end(store)

    response = client.post("/presses", json=make_press("2026-11-20T11:00:40Z"))
    assert response.json() == {"result": "accepted", "count": 3, "presses_per_plant": 3}


def test_progress_starts_at_zero_after_restart_right_after_a_plant(client, store):
    # 3 of 3: plant earned, stored with progress_count=3
    for second in ["00", "20", "40"]:
        client.post("/presses", json=make_press(f"2026-11-20T11:00:{second}Z"))
    assert stored(store, "presses")[-1]["fields"]["progress_count"] == 3
    restart_back_end(store)

    response = client.post("/presses", json=make_press("2026-11-20T11:01:00Z"))
    assert response.json()["count"] == 1


def test_cooldown_still_works_after_restart(client, store):
    client.post("/presses", json=make_press("2026-11-20T11:42:00Z"))
    restart_back_end(store)

    response = client.post("/presses", json=make_press("2026-11-20T11:42:05Z"))
    assert response.json()["result"] == "cooldown"



# Database down -> 503


@pytest.fixture
def database_down():
    """A real InfluxStore pointing at a port where nothing listens."""
    storage.use_store(
        storage.InfluxStore(
            url="http://127.0.0.1:9", token="test", org="test", bucket="test", timeout_ms=1000
        )
    )


def test_press_answers_503_when_database_is_down(client, database_down):
    response = client.post("/presses", json=make_press("2026-11-20T11:42:05Z"))
    assert response.status_code == 503
    assert "Database not available" in response.json()["detail"]


def test_reading_answers_503_when_database_is_down(client, database_down):
    body = {"station_id": "deusto-ria-01", "timestamp": "2026-11-20T11:45:00Z", "light_pct": 69.8}
    response = client.post("/readings", json=body)
    assert response.status_code == 503


def test_status_answers_503_when_database_is_down(client, database_down):
    assert client.get("/status").status_code == 503



# Timestamps in the future (TEST_NOW is replaced by the `clock` fixture)


def test_press_6_minutes_in_the_future_is_rejected(client, store, clock):
    clock["now"] = utc("2026-11-20T12:00:00Z")
    response = client.post("/presses", json=make_press("2026-11-20T12:06:00Z"))
    assert response.status_code == 422
    assert response.json()["detail"] == (
        "timestamp 2026-11-20T12:06:00Z is 6m0s ahead of server time (max 300 s)"
    )
    assert store.records == []  # nothing stored


def test_press_4_minutes_in_the_future_is_accepted(client, clock):
    clock["now"] = utc("2026-11-20T12:00:00Z")
    response = client.post("/presses", json=make_press("2026-11-20T12:04:00Z"))
    assert response.status_code == 200
    assert response.json()["result"] == "accepted"


def test_press_2_hours_in_the_past_is_accepted(client, clock):
    # e.g. a press the device script kept while the back end was down
    clock["now"] = utc("2026-11-20T12:00:00Z")
    response = client.post("/presses", json=make_press("2026-11-20T10:00:00Z"))
    assert response.status_code == 200
    assert response.json()["result"] == "accepted"


def test_reading_in_the_future_is_rejected(client, store, clock):
    clock["now"] = utc("2026-11-20T12:00:00Z")
    body = {"station_id": "deusto-ria-01", "timestamp": "2026-11-20T15:12:00Z", "light_pct": 69.8}
    response = client.post("/readings", json=body)
    assert response.status_code == 422
    assert "3h12m ahead" in response.json()["detail"]
    assert store.records == []


def test_rules_use_message_time_not_arrival_time(client, monkeypatch):
    # Like buffered presses sent after an outage: they arrive at the same
    # moment, but their timestamps are 10 minutes apart (cooldown 300 s).
    monkeypatch.setattr(main, "settings", replace(main.settings, press_cooldown_seconds=300))

    first = client.post("/presses", json=make_press("2026-11-20T10:00:00Z"))
    second = client.post("/presses", json=make_press("2026-11-20T10:10:00Z"))
    assert first.json()["result"] == "accepted"
    assert second.json()["result"] == "accepted"
    assert second.json()["count"] == 2


# GET /status


def test_status_with_no_presses(client):
    response = client.get("/status")
    assert response.status_code == 200
    assert response.json() == {
        "count": 0,
        "presses_per_plant": 3,
        "last_press": None,
        "presses_today": 0,
        # no MQTT status received yet (see test_mqtt.py)
        "online": None,
        "locker": None,
        "status_time": None,
    }


def test_status_after_presses(client):
    client.post("/presses", json=make_press("2026-11-20T11:00:00Z"))  # accepted
    client.post("/presses", json=make_press("2026-11-20T11:00:20Z"))  # accepted
    client.post("/presses", json=make_press("2026-11-20T11:00:25Z"))  # cooldown

    assert client.get("/status").json() == {
        "count": 2,
        "presses_per_plant": 3,
        "last_press": "2026-11-20T11:00:20Z",  # newest ACCEPTED press
        # 0: the server clock (TEST_NOW) is 1 Dec, these presses are from 20 Nov.
        # presses_today has its own tests below.
        "presses_today": 0,
        "online": None,
        "locker": None,
        "status_time": None,
    }


# presses_today: "today" = midnight to midnight Europe/Madrid (UTC+1 in November),
# the same day as the daily cap. In these tests the server clock is moved to
# 20 Nov 12:00Z, so "today" starts at 2026-11-19T23:00:00Z.


def test_presses_today_counts_accepted_presses(client, clock):
    clock["now"] = utc("2026-11-20T12:00:00Z")
    client.post("/presses", json=make_press("2026-11-20T11:00:00Z"))  # accepted
    client.post("/presses", json=make_press("2026-11-20T11:00:20Z"))  # accepted

    assert client.get("/status").json()["presses_today"] == 2


def test_presses_today_does_not_count_rejected_presses(client, clock):
    clock["now"] = utc("2026-11-20T12:00:00Z")
    client.post("/presses", json=make_press("2026-11-20T11:00:00Z"))  # accepted
    response = client.post("/presses", json=make_press("2026-11-20T11:00:05Z"))
    assert response.json()["result"] == "cooldown"  # stored, but rejected

    assert client.get("/status").json()["presses_today"] == 1


def test_presses_today_does_not_count_yesterday_local_time(client, clock):
    clock["now"] = utc("2026-11-20T12:00:00Z")
    results = [
        # 22:50Z on 19 Nov = 23:50 on 19 Nov in Madrid: yesterday -> not counted
        client.post("/presses", json=make_press("2026-11-19T22:50:00Z")).json()["result"],
        # 23:30Z on 19 Nov = 00:30 on 20 Nov in Madrid: today -> counted
        client.post("/presses", json=make_press("2026-11-19T23:30:00Z")).json()["result"],
        client.post("/presses", json=make_press("2026-11-20T11:00:00Z")).json()["result"],
    ]
    assert results == ["accepted", "accepted", "accepted"]  # all three accepted ...

    assert client.get("/status").json()["presses_today"] == 2  # ... but only two today


def test_status_after_restart(client, store):
    client.post("/presses", json=make_press("2026-11-20T11:00:00Z"))
    client.post("/presses", json=make_press("2026-11-20T11:00:20Z"))
    restart_back_end(store)
    assert client.get("/status").json()["count"] == 2


def test_status_is_zero_after_a_plant_also_after_restart(client, store):
    for second in ["00", "20", "40"]:
        client.post("/presses", json=make_press(f"2026-11-20T11:00:{second}Z"))
    assert client.get("/status").json()["count"] == 0

    restart_back_end(store)
    assert client.get("/status").json()["count"] == 0




# GET /pi-status (#38)


def store_pi_health(timestamp: str, cpu_temp_c: float, station_id: str = "deusto-ria-01") -> None:
    """Store one Pi health message, as the MQTT handler does."""
    storage.save_pi_health(
        PiHealthIn(
            station_id=station_id,
            timestamp=timestamp,
            cpu_temp_c=cpu_temp_c,
            cpu_load_1m=0.41,
            disk_used_pct=23.7,
        )
    )


def test_pi_status_with_no_data(client):
    response = client.get("/pi-status")
    assert response.status_code == 200
    assert response.json() == {
        "timestamp": None,
        "cpu_temp_c": None,
        "cpu_load_1m": None,
        "disk_used_pct": None,
    }


def test_pi_status_shows_the_newest_message(client):
    store_pi_health("2026-11-20T12:05:00Z", 53.0)
    store_pi_health("2026-11-20T12:00:00Z", 52.3)  # older, arrives later: not shown
    assert client.get("/pi-status").json() == {
        "timestamp": "2026-11-20T12:05:00Z",
        "cpu_temp_c": 53.0,
        "cpu_load_1m": 0.41,
        "disk_used_pct": 23.7,
    }


def test_pi_status_ignores_other_stations(client):
    store_pi_health("2026-11-20T12:00:00Z", 60.0, station_id="other-01")
    assert client.get("/pi-status").json()["cpu_temp_c"] is None


def test_pi_status_answers_503_when_database_is_down(client, database_down):
    assert client.get("/pi-status").status_code == 503



# Duplicate presses: the device resends a press after a timeout (issue #81).
# Recognised by press_id (same id = same press), never by the timestamp.

ID_A = "3f6c2a9e-8b1d-4e7a-9c55-0d2b7e41a6f3"
ID_B = "9b2e7d14-5c3a-4f08-a1e6-7d9c0b3f52aa"
ID_C = "c41f0e6b-2d7a-4b95-8e13-f6a2d90c7b11"


def test_same_press_id_sent_twice_is_stored_once(client, store, caplog):
    first = client.post("/presses", json=make_press("2026-11-20T11:42:05Z", ID_A))
    with caplog.at_level("INFO"):
        second = client.post("/presses", json=make_press("2026-11-20T11:42:05Z", ID_A))

    expected = {"result": "accepted", "count": 1, "presses_per_plant": 3}
    assert first.json() == expected
    assert second.json() == expected  # same answer as the first time
    assert len(stored(store, "presses")) == 1  # no second (cooldown) point
    assert f"Duplicate press {ID_A} (2026-11-20T11:42:05Z) ignored" in caplog.text
    assert client.get("/status").json()["count"] == 1  # count unchanged


def test_real_press_in_the_same_second_is_not_a_duplicate(client, store, caplog):
    # Hannah's case: a visitor presses twice within one second. The device
    # sends whole seconds, so both have the same timestamp, but each press
    # has its own press_id: the second one is a real press (cooldown).
    client.post("/presses", json=make_press("2026-11-20T11:42:05Z", ID_A))
    with caplog.at_level("INFO"):
        response = client.post("/presses", json=make_press("2026-11-20T11:42:05Z", ID_B))

    assert response.json() == {"result": "cooldown", "count": 1, "presses_per_plant": 3}
    presses = stored(store, "presses")
    assert [p["tags"]["result"] for p in presses] == ["accepted", "cooldown"]
    assert [p["fields"]["press_id"] for p in presses] == [ID_A, ID_B]
    assert "Duplicate press" not in caplog.text


def test_press_without_press_id_is_never_a_duplicate(client, store, caplog):
    # Old device code / curl: same body twice, no press_id -> normal rules.
    client.post("/presses", json=make_press("2026-11-20T11:42:05Z"))
    with caplog.at_level("INFO"):
        response = client.post("/presses", json=make_press("2026-11-20T11:42:05Z"))

    assert response.json() == {"result": "cooldown", "count": 1, "presses_per_plant": 3}
    assert [p["tags"]["result"] for p in stored(store, "presses")] == ["accepted", "cooldown"]
    assert "press_id" not in stored(store, "presses")[0]["fields"]
    assert "Duplicate press" not in caplog.text


def test_press_without_id_after_press_with_id_is_not_a_duplicate(client, store):
    client.post("/presses", json=make_press("2026-11-20T11:42:05Z", ID_A))
    response = client.post("/presses", json=make_press("2026-11-20T11:42:05Z"))
    assert response.json()["result"] == "cooldown"
    assert len(stored(store, "presses")) == 2


def test_press_id_of_a_rejected_press_is_not_a_duplicate(client, store):
    # Only the last ACCEPTED press counts: resending a cooldown press goes
    # the normal way (stored again, see "not covered" in main.py).
    client.post("/presses", json=make_press("2026-11-20T11:00:00Z", ID_A))
    client.post("/presses", json=make_press("2026-11-20T11:00:05Z", ID_B))  # cooldown
    response = client.post("/presses", json=make_press("2026-11-20T11:00:05Z", ID_B))
    assert response.json()["result"] == "cooldown"
    assert len(stored(store, "presses")) == 3


def test_press_id_with_capital_letters_is_detected(client, store):
    # A UUID is the same id in upper or lower case; pydantic reads both.
    client.post("/presses", json=make_press("2026-11-20T11:42:05Z", ID_A))
    response = client.post("/presses", json=make_press("2026-11-20T11:42:05Z", ID_A.upper()))
    assert response.json()["result"] == "accepted"
    assert len(stored(store, "presses")) == 1


def test_press_id_must_be_a_uuid(client, store):
    response = client.post("/presses", json=make_press("2026-11-20T11:42:05Z", "not-a-uuid"))
    assert response.status_code == 422
    assert stored(store, "presses") == []


def test_first_press_ever_is_not_a_duplicate(client, store):
    assert storage.get_last_accepted_press_id("deusto-ria-01") is None
    response = client.post("/presses", json=make_press("2026-11-20T11:42:05Z", ID_A))
    assert response.json() == {"result": "accepted", "count": 1, "presses_per_plant": 3}
    assert len(stored(store, "presses")) == 1


def test_duplicate_of_plant_press_answers_full_count(client, store):
    for second, press_id in [("00", ID_A), ("20", ID_B), ("40", ID_C)]:
        client.post("/presses", json=make_press(f"2026-11-20T11:00:{second}Z", press_id))

    response = client.post("/presses", json=make_press("2026-11-20T11:00:40Z", ID_C))
    # Same as the first answer (3 of 3), although the count is already back at 0.
    assert response.json() == {"result": "accepted", "count": 3, "presses_per_plant": 3}
    assert len(stored(store, "presses")) == 3
    assert client.get("/status").json()["count"] == 0


def test_duplicate_is_detected_after_restart(client, store):
    client.post("/presses", json=make_press("2026-11-20T11:00:00Z", ID_A))
    client.post("/presses", json=make_press("2026-11-20T11:00:20Z", ID_B))
    restart_back_end(store)

    response = client.post("/presses", json=make_press("2026-11-20T11:00:20Z", ID_B))
    assert response.json() == {"result": "accepted", "count": 2, "presses_per_plant": 3}
    assert len(stored(store, "presses")) == 2


class SavesButTimesOut(storage.MemoryStore):
    """Like InfluxDB answering too late: the point IS written, but we get an error."""

    def __init__(self, records):
        super().__init__()
        self.records = records
        self.fail_next_write = True

    def write(self, records):
        super().write(records)
        if self.fail_next_write:
            self.fail_next_write = False
            raise storage.StorageUnavailable("Database not available (timeout)")


def test_503_but_saved_then_resend_gets_the_right_count(client, store):
    client.post("/presses", json=make_press("2026-11-20T11:00:00Z", ID_A))  # count 1
    timing_out = SavesButTimesOut(store.records)
    storage._current_store = timing_out  # same records, no restart: count 1 stays in memory

    first = client.post("/presses", json=make_press("2026-11-20T11:00:20Z", ID_B))
    assert first.status_code == 503
    assert stored(timing_out, "presses")[-1]["fields"]["progress_count"] == 2  # saved anyway

    # The device sends the press again: duplicate, answered with the count from the database.
    resend = client.post("/presses", json=make_press("2026-11-20T11:00:20Z", ID_B))
    assert resend.json() == {"result": "accepted", "count": 2, "presses_per_plant": 3}
    assert len(stored(timing_out, "presses")) == 2
    assert client.get("/status").json()["count"] == 2
