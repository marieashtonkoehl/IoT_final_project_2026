"""Integration test against a REAL InfluxDB (e.g. on the Pi).

Skipped automatically when InfluxDB is not reachable or DB_TOKEN is not set
in .env, so `pytest` still passes on a laptop without the database.

It never touches the real `pollinator` bucket: it creates a temporary bucket
(pollinator_test_<random>), uses it, and deletes it at the end, also when a
test fails. That needs the admin token (DB_TOKEN in .env).

Run only this file, from backend/:  pytest -v tests/test_influx_integration.py
"""

import secrets

import pytest
from influxdb_client import InfluxDBClient

from app import storage
from app.config import settings
from app.models import PiHealthIn
from app.storage import flux_string, flux_time
from conftest import make_press, utc

# The day all test timestamps fall on, as a Flux range (OSS has no query
# parameters, so the values are written into the query text).
ONE_DAY = (
    f"|> range(start: {flux_time(utc('2026-11-20T00:00:00Z'))}, "
    f"stop: {flux_time(utc('2026-11-21T00:00:00Z'))})"
)


def _influx_reachable() -> bool:
    if not settings.db_token:
        return False
    try:
        with InfluxDBClient(url=settings.db_url, token=settings.db_token, timeout=2000) as client:
            return client.ping()
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _influx_reachable(), reason="InfluxDB not reachable (or DB_TOKEN not set in .env)"
)


@pytest.fixture
def influx_store():
    """A real InfluxStore on a temporary bucket. The bucket is deleted at the end."""
    client = InfluxDBClient(url=settings.db_url, token=settings.db_token, org=settings.db_org)
    bucket = client.buckets_api().create_bucket(
        bucket_name=f"pollinator_test_{secrets.token_hex(4)}", org=settings.db_org
    )
    store = storage.InfluxStore(
        url=settings.db_url, token=settings.db_token, org=settings.db_org, bucket=bucket.name
    )
    storage.use_store(store)
    try:
        yield store
    finally:
        # finally: runs even when the test fails, so no test buckets are left behind.
        store.close()
        client.buckets_api().delete_bucket(bucket)
        client.close()


def test_presses_and_restart_with_real_influxdb(client, influx_store):
    def press(time: str) -> dict:
        return client.post("/presses", json=make_press(time)).json()

    # Settings in the tests: cooldown 10 s, daily cap 5, 3 presses per plant.
    assert press("2026-11-20T11:00:00Z")["result"] == "accepted"
    assert press("2026-11-20T11:00:05Z")["result"] == "cooldown"  # stored too
    assert press("2026-11-20T11:00:20Z")["count"] == 2

    # Restart in the middle of a cycle: progress comes back from InfluxDB.
    storage.use_store(storage.InfluxStore(
        url=settings.db_url, token=settings.db_token, org=settings.db_org, bucket=influx_store.bucket
    ))
    assert client.get("/status").json() == {
        "count": 2,
        "presses_per_plant": 3,
        "last_press": "2026-11-20T11:00:20Z",
        # 0: the server clock (TEST_NOW) is 1 Dec, these presses are from 20 Nov.
        "presses_today": 0,
        # no MQTT status received yet (see test_mqtt.py)
        "online": None,
        "locker": None,
        "status_time": None,
    }
    # Cooldown still applies after the restart (last accepted press read from InfluxDB).
    assert press("2026-11-20T11:00:25Z")["result"] == "cooldown"

    # 3 of 3: plant earned. Stored with progress_count=3 -> restored as 0.
    assert press("2026-11-20T11:00:40Z")["count"] == 3
    storage.use_store(influx_store)  # restart again
    assert client.get("/status").json()["count"] == 0

    assert storage.count_accepted_since("deusto-ria-01", utc("2026-11-20T00:00:00Z")) == 3
    rows = influx_store.query(
        f"from(bucket: {flux_string(influx_store.bucket)}) {ONE_DAY}"
        ' |> filter(fn: (r) => r._measurement == "presses" and r.result == "cooldown"'
        ' and r._field == "count")'
    )
    assert len(rows) == 2  # both rejected presses were stored


def test_resend_by_press_id_with_real_influxdb(client, influx_store):
    id_a = "3f6c2a9e-8b1d-4e7a-9c55-0d2b7e41a6f3"
    id_b = "9b2e7d14-5c3a-4f08-a1e6-7d9c0b3f52aa"

    def press(time: str, press_id: str) -> dict:
        return client.post("/presses", json=make_press(time, press_id)).json()

    assert press("2026-11-20T11:00:00Z", id_a)["result"] == "accepted"
    # Real second press in the same second (other id): cooldown, stored.
    assert press("2026-11-20T11:00:00Z", id_b)["result"] == "cooldown"
    # The newest ACCEPTED press_id is read back from InfluxDB (string field).
    assert storage.get_last_accepted_press_id("deusto-ria-01") == id_a
    # Resend of the accepted press: same answer, nothing stored.
    assert press("2026-11-20T11:00:00Z", id_a) == {
        "result": "accepted", "count": 1, "presses_per_plant": 3
    }
    rows = influx_store.query(
        f"from(bucket: {flux_string(influx_store.bucket)}) {ONE_DAY}"
        ' |> filter(fn: (r) => r._measurement == "presses" and r._field == "press_id")'
        ' |> group() |> keep(columns: ["_time", "_value"])'
    )
    assert sorted(row.get_value() for row in rows) == sorted([id_a, id_b])


def test_settings_with_real_influxdb(logged_in, client, influx_store):
    # First use: the start values (conftest: 10 s, cap 5, 3 per plant) are stored, source=env.
    assert client.get("/settings").json()["source"] == "env"
    # 3 per plant, at count 0 -> 5 applies at once. Then 2 presses: count 2 of 5.
    assert client.put("/settings", json={"presses_per_plant": 5, "daily_cap": 40}).status_code == 200
    assert client.post("/presses", json=make_press("2026-11-20T11:00:00Z")).json()["count"] == 1
    assert client.post("/presses", json=make_press("2026-11-20T11:00:20Z")).json()["count"] == 2
    # Change in the middle of the round: stored, but the round keeps 5.
    assert client.put("/settings", json={"presses_per_plant": 8}).json()["presses_per_plant_active"] == 5

    # Restart: the newest settings point (web, not env) and the round's target come back.
    storage.use_store(storage.InfluxStore(
        url=settings.db_url, token=settings.db_token, org=settings.db_org, bucket=influx_store.bucket
    ))
    body = client.get("/settings").json()
    assert (body["cooldown_s"], body["daily_cap"], body["presses_per_plant"]) == (10, 40, 8)
    assert (body["source"], body["presses_per_plant_active"]) == ("web", 5)
    status = client.get("/status").json()
    assert (status["count"], status["presses_per_plant"]) == (2, 5)

    rows = influx_store.query(
        f"from(bucket: {flux_string(influx_store.bucket)})"
        " |> range(start: 1970-01-01T00:00:00Z, stop: 2100-01-01T00:00:00Z)"
        ' |> filter(fn: (r) => r._measurement == "operator_actions")'
    )
    assert [row.values["action"] for row in rows] == ["settings_change", "settings_change"]

    # GET /operator-actions (#60): the same two, newest first, and the limit works.
    actions = client.get("/operator-actions").json()
    assert [a["detail"] for a in actions] == [
        "presses_per_plant=8 (was 5)",
        "daily_cap=40 (was 5), presses_per_plant=5 (was 3)",
    ]
    assert len(client.get("/operator-actions", params={"limit": 1}).json()) == 1


def test_reading_with_real_influxdb(client, influx_store):
    body = {
        "station_id": "deusto-ria-01",
        "timestamp": "2026-11-20T11:45:00Z",
        "humidity_pct": 61,  # int in the JSON, must arrive as a float
        "temperature_c": None,
        "motion_count": 9,
        "interval_s": 600,
    }
    assert client.post("/readings", json=body).status_code == 200

    rows = influx_store.query(f"from(bucket: {flux_string(influx_store.bucket)}) {ONE_DAY}")
    values = {(r.get_measurement(), r.get_field()): r.get_value() for r in rows}
    assert values == {
        ("environment", "humidity_pct"): 61.0,
        ("footfall", "motion_count"): 9,
        ("footfall", "interval_s"): 600,
    }
    assert isinstance(values[("environment", "humidity_pct")], float)



def test_report_with_real_influxdb(client, influx_store):
    """GET /report (#44): the four report queries give the right LOCAL days and hours.

    Server clock (conftest): Tue 1 Dec 12:00Z = 13:00 Madrid. Settings: cooldown
    10 s, 3 presses per plant, so the 3rd accepted press earns a plant and
    stores a `rewards` point (trigger target) at the server time (1 Dec).
    """
    for time in ["2026-11-30T10:00:00Z", "2026-11-30T10:00:05Z",  # 2nd: cooldown, not counted
                 "2026-11-30T10:00:20Z", "2026-11-30T10:00:40Z"]:
        client.post("/presses", json=make_press(time))
    for time, temp, passersby in [("2026-11-30T09:00:00Z", 10.0, 4), ("2026-11-30T15:00:00Z", 20.0, 6)]:
        body = {"station_id": "deusto-ria-01", "timestamp": time,
                "temperature_c": temp, "motion_count": passersby, "interval_s": 600}
        assert client.post("/readings", json=body).status_code == 200
    # 23:30Z on 29 Nov is already 30 Nov in Madrid: same local day as the rest.
    client.post("/readings", json={"station_id": "deusto-ria-01", "timestamp": "2026-11-29T23:30:00Z",
                                   "motion_count": 2})

    report = client.get("/report", params={"range": "7d"}).json()
    assert (report["first_day"], report["days_counted"]) == ("2026-11-30", 2)
    nov_30, dec_1 = report["daily"]
    assert nov_30["date"] == "2026-11-30"
    assert (nov_30["presses"], nov_30["passersby"]) == (3, 12)
    assert nov_30["temperature_c"] == 15.0
    assert nov_30["presses_per_100_passersby"] == 25.0
    assert (dec_1["presses"], dec_1["plants_target"]) == (0, 1)
    # 10:00Z = 11:00 local: 3 on 30 Nov, 0 on 1 Dec.
    assert report["by_hour"][11] == {"hour": 11, "median": 1.5, "average": 1.5}
    assert report["plants"] == {"total_target": 1, "total_manual": 0}


def test_pi_status_with_real_influxdb(client, influx_store):
    assert client.get("/pi-status").json()["cpu_temp_c"] is None  # empty bucket
    for timestamp, temp in [("2026-11-20T12:00:00Z", 52.3), ("2026-11-20T12:05:00Z", 53.0)]:
        storage.save_pi_health(PiHealthIn(
            station_id="deusto-ria-01", timestamp=timestamp,
            cpu_temp_c=temp, cpu_load_1m=0.41, disk_used_pct=24,
        ))

    assert client.get("/pi-status").json() == {
        "timestamp": "2026-11-20T12:05:00Z",
        "cpu_temp_c": 53.0,
        "cpu_load_1m": 0.41,
        "disk_used_pct": 24.0,
    }