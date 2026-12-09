"""Tests for the ntfy alerts (#42).

No test ever reaches the real ntfy.sh: conftest.py sets ALERT_TARGET="" and
makes alerts.urlopen fail. Tests that need alerts ON use the `sent` fixture:
it turns them on with a fake topic and records each alert instead of sending.
"""

import json
from dataclasses import replace

import pytest

from app import alerts, mqtt
from conftest import make_press

STATUS_TOPIC = "pollinator/deusto-ria-01/status"
HEALTH_TOPIC = "pollinator/deusto-ria-01/pi_health"
ONLINE = {"station_id": "deusto-ria-01", "timestamp": "2026-12-01T11:00:00Z",
          "online": True, "locker": "locked"}
LAST_WILL = {"station_id": "deusto-ria-01", "online": False}


def reading(soil_pct):
    return {"station_id": "deusto-ria-01", "timestamp": "2026-12-01T11:00:00Z",
            "soil_moisture_pct": soil_pct}


def health(cpu_temp_c=50.0, disk_used_pct=40.0):
    return {"station_id": "deusto-ria-01", "timestamp": "2026-12-01T11:00:00Z",
            "cpu_temp_c": cpu_temp_c, "cpu_load_1m": 0.3, "disk_used_pct": disk_used_pct}


def send(topic, body):
    mqtt.handle_message(topic, json.dumps(body).encode())


@pytest.fixture
def sent(monkeypatch):
    """Alerts on (fake topic), and every alert is recorded instead of sent."""
    monkeypatch.setattr(alerts, "settings", replace(alerts.settings, alert_target="test-topic"))
    titles = []
    monkeypatch.setattr(alerts, "_send_in_background", lambda title, *rest: titles.append(title))
    return titles


# Pure functions


def test_is_new_problem():
    assert alerts.is_new_problem(None, True)  # first value is a problem
    assert alerts.is_new_problem(False, True)  # ok -> problem
    assert not alerts.is_new_problem(True, True)  # still the same problem
    assert not alerts.is_new_problem(True, False)  # problem solved
    assert not alerts.is_new_problem(None, False)


def test_cooldown_over():
    assert alerts.cooldown_over(100.0, None, 3600)
    assert not alerts.cooldown_over(100.0, 50.0, 3600)
    assert alerts.cooldown_over(4000.0, 50.0, 3600)


# On / off


def test_no_alert_when_target_empty(monkeypatch):
    calls = []
    monkeypatch.setattr(alerts, "_send_in_background", lambda *args: calls.append(args))
    assert not alerts.send_alert("x", "Title", "Message")
    assert calls == []


def test_cooldown_blocks_same_key(sent):
    assert alerts.send_alert("x", "First", "m")
    assert not alerts.send_alert("x", "Second", "m")
    assert alerts.send_alert("y", "Other key", "m")
    assert sent == ["First", "Other key"]


# The HTTP request itself


def test_post_builds_ntfy_request(monkeypatch):
    monkeypatch.setattr(alerts, "settings", replace(alerts.settings, alert_target="test-topic"))
    requests = []

    class Answer:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout):
        requests.append(request)
        return Answer()

    monkeypatch.setattr(alerts, "urlopen", fake_urlopen)
    assert alerts.post("Pi too hot", "CPU 80 C", "high", "fire")
    request = requests[0]
    assert request.full_url == "https://ntfy.sh/test-topic"
    assert request.data == b"CPU 80 C"
    assert request.get_header("Title") == "Pi too hot"
    assert request.get_header("Priority") == "high"
    assert request.get_header("Authorization") is None  # no token set


    

# Station status and Pi health (MQTT)


def test_station_offline_alerts_once(sent):
    send(STATUS_TOPIC, ONLINE)
    send(STATUS_TOPIC, LAST_WILL)
    send(STATUS_TOPIC, LAST_WILL)
    assert sent == ["Station offline"]


def test_pi_hot_and_disk_full(sent):
    send(HEALTH_TOPIC, health())
    send(HEALTH_TOPIC, health(cpu_temp_c=80, disk_used_pct=95))
    assert sent == ["Pi too hot", "Pi disk almost full"]


    

# Soil (POST /readings)


def test_dry_soil_alerts_once(client, sent):
    client.post("/readings", json=reading(10))
    client.post("/readings", json=reading(12))  # still dry: no second alert
    assert sent == ["Please water the plants"]


def test_soil_dry_again_after_wet(client, sent, monkeypatch):
    monkeypatch.setattr(alerts, "settings", replace(alerts.settings, alert_cooldown_seconds=0))
    client.post("/readings", json=reading(10))
    client.post("/readings", json=reading(40))  # watered
    client.post("/readings", json=reading(10))  # dry again
    assert sent == ["Please water the plants", "Please water the plants"]


def test_no_soil_value_no_alert(client, sent):
    client.post("/readings", json=reading(None))
    assert sent == []


def test_failed_send_does_not_break_reading(client, monkeypatch):
    monkeypatch.setattr(alerts, "settings", replace(alerts.settings, alert_target="test-topic"))
    monkeypatch.setattr(alerts, "_send_in_background", lambda *args: alerts.post(*args))
    # conftest makes urlopen fail: the alert is lost, the reading is not.
    response = client.post("/readings", json=reading(10))
    assert response.status_code == 200


# Plant earned (POST /presses)


def test_plant_earned_alert(client, sent):
    # conftest: 3 presses per plant, cooldown 10 s
    for second in ("00", "20", "40"):
        client.post("/presses", json=make_press(f"2026-11-20T11:00:{second}Z"))
    assert sent == ["Plant earned!"]


def test_unlock_failed_alert(client, sent, broker):
    # Broker down: the plant is earned, but the unlock can't be sent.
    broker.connected = False
    for second in ("00", "20", "40"):
        client.post("/presses", json=make_press(f"2026-11-20T11:00:{second}Z"))
    assert sent == ["Unlock failed!"]


def test_offline_right_after_start_says_pi_was_down(sent):
    send(STATUS_TOPIC, LAST_WILL)  # first status since the back end started
    assert sent == ["Warning: the Pi was down"]