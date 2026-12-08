"""Shared setup for all tests (pytest loads this file automatically).

We set small, fixed settings BEFORE the app is imported, so the tests
don't depend on what is in your own .env (config.py never overrides
values that are already in the environment).

The tests do NOT need InfluxDB: every test gets an empty MemoryStore
(see storage.py). Only test_influx_integration.py uses a real InfluxDB,
and it skips itself when none is reachable.

The tests do NOT need an MQTT broker either: every test gets a FakeBroker
that records the commands the back end sends (see `broker` below). Only
test_mqtt_integration.py uses a real Mosquitto, and it skips itself too.

The tests NEVER call the real internet: WEATHER_ENABLED=false (no weather
thread, also when a test runs the lifespan), and `no_internet` below makes
every Open-Meteo request fail. Weather tests put a fake urlopen in place.

Login (#60): every test has the test login below (TEST_USERNAME /
TEST_PASSWORD) and no sessions. Use the `logged_in` fixture for endpoints
that need the login.
"""

import os

os.environ["STATION_ID"] = "deusto-ria-01"
os.environ["PRESS_COOLDOWN_SECONDS"] = "10"
os.environ["DAILY_PRESS_CAP"] = "5"
os.environ["PRESSES_PER_PLANT"] = "3"
os.environ["MAX_FUTURE_SKEW_SECONDS"] = "300"
# Large: the test presses are days older than TEST_NOW and must still unlock.
# test_rewards.py sets a small value for the late-press tests.
os.environ["MAX_UNLOCK_DELAY_SECONDS"] = "10000000"
# No weather thread, no requests to Open-Meteo (#36).
os.environ["WEATHER_ENABLED"] = "false"
# Alerts off (#42): wins over the real topic in your own .env.
os.environ["ALERT_TARGET"] = ""

import json  # noqa: E402  (imports after the settings on purpose)
from dataclasses import replace  # noqa: E402
from datetime import datetime, timezone  # noqa: E402
from typing import Optional  # noqa: E402

import paho.mqtt.client as paho  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import alerts, auth, logging_setup, main, mqtt, storage, weather  # noqa: E402
from app.main import app  # noqa: E402

# The "server time" in the tests. Later than every timestamp the tests use
# (2026-11-20 ...), so the future-timestamp check never gets in the way,
# however late you run the tests. Tests that need another time change it.
TEST_NOW = "2026-12-01T12:00:00Z"

# The shared login in the tests. Hashed with few iterations: the real 600000
# would make every login in the tests take a noticeable time.
TEST_USERNAME = "operator"
TEST_PASSWORD = "test-password"
TEST_PASSWORD_HASH = auth.hash_password(TEST_PASSWORD, iterations=1000)

# (address, port) the test client seems to come from: the Pi itself.
LOCAL_CLIENT = ("127.0.0.1", 50000)


def utc(text: str) -> datetime:
    """Turn '2026-11-20T11:42:05Z' into an aware UTC datetime."""
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)


@pytest.fixture(autouse=True)
def store():
    """Every test starts with an empty in-memory store (autouse = runs for every test).

    Tests can look at `store.records` to see what would be written to InfluxDB.
    """
    memory = storage.MemoryStore()
    storage.use_store(memory)
    yield memory
    storage.use_store(None)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """Replace the server clock with a fixed time (TEST_NOW).

    A test can move it:  clock["now"] = utc("2026-11-20T12:00:00Z")
    """
    fake = {"now": utc(TEST_NOW)}
    monkeypatch.setattr(main, "now_utc", lambda: fake["now"])
    monkeypatch.setattr(mqtt, "now_utc", lambda: fake["now"])  # MQTT checks the same clock
    monkeypatch.setattr(storage, "now_utc", lambda: fake["now"])  # dashboard range cutoffs
    monkeypatch.setattr(auth, "now_utc", lambda: fake["now"])  # session expiry
    monkeypatch.setattr(weather, "now_utc", lambda: fake["now"])  # weather age
    return fake


@pytest.fixture(autouse=True)
def no_log_files(monkeypatch):
    """Tests never write logs/backend.log (a test using `with TestClient(app)`
    would run the lifespan, and with it setup_logging)."""
    monkeypatch.setattr(logging_setup, "setup_logging", lambda: None)


@pytest.fixture(autouse=True)
def operator_login(monkeypatch):
    """Every test has the test login (not the one in your .env) and no sessions."""
    monkeypatch.setattr(
        auth,
        "settings",
        replace(auth.settings, operator_username=TEST_USERNAME, operator_password_hash=TEST_PASSWORD_HASH),
    )
    auth.forget_sessions()
    yield
    auth.forget_sessions()


@pytest.fixture(autouse=True)
def no_internet(monkeypatch):
    """No weather in the cache, and any request to Open-Meteo fails.

    A safety net: a test that forgot its fake urlopen gets an error, never
    the real internet. Weather tests replace weather.urlopen themselves.
    """

    def refuse(*args, **kwargs):
        raise AssertionError("A test tried to call Open-Meteo (real internet)")

    monkeypatch.setattr(weather, "urlopen", refuse)
    weather.forget()
    yield
    weather.forget()


@pytest.fixture(autouse=True)
def no_alerts(monkeypatch):
    """No alert states from other tests, and any request to ntfy.sh fails.

    A safety net like no_internet: alerts are off (ALERT_TARGET empty), and
    even a test that turns them on never reaches the real ntfy.sh.
    """

    def refuse(*args, **kwargs):
        raise AssertionError("A test tried to call ntfy.sh (real internet)")

    monkeypatch.setattr(alerts, "urlopen", refuse)
    alerts.reset()
    yield
    alerts.reset()
    

class FakeBroker:
    """Stands in for the paho client: records what would be published.

    `connected = False` makes it behave like a broker that is down.
    """

    class _Info:  # what paho's publish() returns (only .rc is used)
        rc = paho.MQTT_ERR_SUCCESS

    def __init__(self) -> None:
        self.connected = True
        self.published = []  # list of (topic, payload dict, qos, retain)

    def is_connected(self) -> bool:
        return self.connected

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, json.loads(payload), qos, retain))
        return self._Info()

    def commands(self) -> list:
        """Short form for asserts: [("led", payload), ("unlock", payload), ...]."""
        return [(topic.rsplit("/", 1)[-1], payload) for topic, payload, _, _ in self.published]


@pytest.fixture(autouse=True)
def broker(monkeypatch):
    """Every test gets a connected FakeBroker and no station status yet."""
    fake = FakeBroker()
    monkeypatch.setattr(mqtt, "_client", fake)
    mqtt.forget_station_status()
    yield fake
    mqtt.forget_station_status()


@pytest.fixture
def client():
    """A fake HTTP client that calls the app directly, no server needed.

    Not used as `with TestClient(app)`, so the lifespan (mqtt.start) does
    not run: the tests never connect to a real broker.

    It looks like a program on the Pi itself (127.0.0.1), like the device
    script: POST /presses and /readings refuse other addresses (403).
    Without `client=`, TestClient's address would be "testclient".
    """
    return TestClient(app, client=LOCAL_CLIENT)


@pytest.fixture
def logged_in(client):
    """The same `client`, logged in (it keeps the session cookie)."""
    response = client.post("/login", json={"username": TEST_USERNAME, "password": TEST_PASSWORD})
    assert response.status_code == 200
    return client


def make_press(timestamp: str, press_id: Optional[str] = None) -> dict:
    """A valid press body with the given timestamp (sensor values from data-model.md).

    press_id is only in the body if given: without it, the press looks like
    one from old device code (never treated as a resend).
    """
    body = {
        "station_id": "deusto-ria-01",
        "timestamp": timestamp,
        "temperature_c": 17.4,
        "humidity_pct": 62.0,
        "light_pct": 71.3,
        "pressure_hpa": 1016.8,
        "soil_moisture_pct": 38.5,
        "tvoc_ppb": 120,
        "eco2_ppm": 450,
        "motion_count_10min": 14,
    }
    if press_id is not None:
        body["press_id"] = press_id
    return body


def stored(store, measurement: str) -> list:
    """The records of one measurement in the store, oldest first."""
    return sorted(
        (r for r in store.records if r["measurement"] == measurement),
        key=lambda r: r["time"],
    )
