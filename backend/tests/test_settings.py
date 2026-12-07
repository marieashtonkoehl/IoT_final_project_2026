"""Tests for the settings (issue #27): GET / PUT /settings and their effect.

Start values in these tests (conftest.py, like .env):
cooldown 10 s, daily cap 5, presses per plant 3.

No InfluxDB or broker needed (MemoryStore and FakeBroker from conftest.py).
Every test here is logged in (see `log_in` below); the login itself is
tested in test_operations.py.

Run from the backend/ folder:  pytest -v tests/test_settings.py
"""

import json
from dataclasses import replace

import pytest

from app import mqtt, storage
from conftest import TEST_NOW, make_press, stored, utc

STATION = "deusto-ria-01"

# A press ID for the plant press in the #81 test below.
ID_PLANT = "c41f0e6b-2d7a-4b95-8e13-f6a2d90c7b11"


@pytest.fixture(autouse=True)
def log_in(logged_in):
    """GET / PUT /settings need the login (#60): log `client` in for every test."""


def press(client, minute: int, press_id=None) -> dict:
    """One press at 2026-11-20 10:<minute>:00Z (1 min apart = never in the cooldown)."""
    return client.post("/presses", json=make_press(f"2026-11-20T10:{minute:02d}:00Z", press_id)).json()


def restart_back_end(store):
    """Like a restart: same database, but settings and progress in memory are gone."""
    storage.use_store(store)


@pytest.fixture
def round_of_10(client, broker):
    """Target 10 (set at count 0, so active at once), daily cap high enough,
    then 7 accepted presses: count 7 of 10. The commands so far are cleared."""
    assert client.put("/settings", json={"presses_per_plant": 10, "daily_cap": 50}).status_code == 200
    for minute in range(7):
        assert press(client, minute)["result"] == "accepted"
    assert client.get("/status").json()["count"] == 7
    broker.published.clear()


# First use: start values from .env


def test_first_use_writes_env_settings_once(client, store):
    assert stored(store, "settings") == []  # nothing at start-up

    first = client.get("/settings").json()
    assert first == {
        "cooldown_s": 10,
        "daily_cap": 5,
        "presses_per_plant": 3,
        "presses_per_plant_active": 3,
        "source": "env",
        "changed_at": TEST_NOW,
    }
    [point] = stored(store, "settings")
    assert point["tags"] == {"station_id": STATION, "source": "env"}
    assert point["fields"] == {"cooldown_s": 10, "daily_cap": 5, "presses_per_plant": 3}
    assert all(type(value) is int for value in point["fields"].values())
    assert stored(store, "operator_actions") == []  # not a web page action

    # Second use (and a press, and a restart): no second env point.
    client.get("/settings")
    press(client, 0)
    restart_back_end(store)
    assert client.get("/settings").json()["source"] == "env"
    assert len(stored(store, "settings")) == 1


def test_first_use_also_happens_on_a_press(client, store):
    press(client, 0)
    assert len(stored(store, "settings")) == 1


# GET / PUT


def test_get_after_put_returns_new_values(client):
    response = client.put("/settings", json={"cooldown_s": 60, "daily_cap": 40, "presses_per_plant": 5})
    assert response.status_code == 200
    expected = {
        "cooldown_s": 60,
        "daily_cap": 40,
        "presses_per_plant": 5,
        "presses_per_plant_active": 5,  # count 0: applies at once
        "source": "web",
        # 1 s after the env point written on first use (same fixed test clock)
        "changed_at": "2026-12-01T12:00:01Z",
    }
    assert response.json() == expected
    assert client.get("/settings").json() == expected


def test_partial_put_keeps_the_other_values(client):
    client.put("/settings", json={"daily_cap": 40})
    body = client.put("/settings", json={"cooldown_s": 60}).json()
    assert (body["cooldown_s"], body["daily_cap"], body["presses_per_plant"]) == (60, 40, 3)


def test_put_writes_one_settings_point_with_all_values(client, store):
    client.put("/settings", json={"cooldown_s": 60})
    web = [p for p in stored(store, "settings") if p["tags"]["source"] == "web"]
    assert len(web) == 1
    assert web[0]["fields"] == {"cooldown_s": 60, "daily_cap": 5, "presses_per_plant": 3}


def test_put_writes_an_operator_action(client, store):
    client.put("/settings", json={"cooldown_s": 60, "daily_cap": 5})  # daily_cap unchanged
    [action] = stored(store, "operator_actions")
    assert action["tags"] == {"station_id": STATION, "action": "settings_change"}
    assert action["fields"] == {"detail": "cooldown_s=60 (was 10)"}
    # Same time as the settings point it belongs to.
    assert action["time"] == stored(store, "settings")[-1]["time"]


def test_put_with_same_values_stores_and_logs_nothing(client, store):
    before = client.get("/settings").json()  # first use: the env point
    settings_points = len(stored(store, "settings"))

    response = client.put("/settings", json={"cooldown_s": 10, "daily_cap": 5, "presses_per_plant": 3})

    assert response.status_code == 200
    assert response.json() == before  # same as GET: source and changed_at unchanged
    assert len(stored(store, "settings")) == settings_points
    assert client.get("/operator-actions").json() == []


def test_real_change_after_no_change_is_still_logged(client):
    client.put("/settings", json={"cooldown_s": 60})
    client.put("/settings", json={"cooldown_s": 60})  # same again: not logged

    actions = client.get("/operator-actions").json()
    assert [(a["action"], a["detail"]) for a in actions] == [
        ("settings_change", "cooldown_s=60 (was 10)")
    ]


def test_new_settings_point_is_always_newer_than_the_previous(client, store):
    # Fixed test clock: the env point and both web points would share a second.
    client.put("/settings", json={"cooldown_s": 60})
    client.put("/settings", json={"cooldown_s": 70})
    times = [p["time"] for p in stored(store, "settings")]
    assert times == [utc(TEST_NOW), utc("2026-12-01T12:00:01Z"), utc("2026-12-01T12:00:02Z")]


# The new values are used right away


def test_press_uses_new_cooldown_right_after_put(client):
    assert press(client, 0)["result"] == "accepted"
    client.put("/settings", json={"cooldown_s": 300})
    assert press(client, 2)["result"] == "cooldown"  # 2 min < 300 s
    assert press(client, 5)["result"] == "accepted"  # 5 min = 300 s


def test_press_uses_new_daily_cap_right_after_put(client):
    press(client, 0)
    press(client, 1)
    client.put("/settings", json={"daily_cap": 2})
    assert press(client, 2)["result"] == "daily_cap"
    client.put("/settings", json={"daily_cap": 3})
    assert press(client, 3)["result"] == "accepted"


# presses_per_plant: applies from the NEXT round


def test_change_at_count_0_applies_at_once(client, broker):
    response = client.put("/settings", json={"presses_per_plant": 5})
    assert response.json()["presses_per_plant_active"] == 5
    assert client.get("/status").json()["presses_per_plant"] == 5

    # The bar is told the new max right away (#28).
    [(name, led)] = broker.commands()
    assert name == "led"
    assert (led["level"], led["max"]) == (0, 5)

    assert press(client, 0) == {"result": "accepted", "count": 1, "presses_per_plant": 5}


def test_lowering_in_the_middle_of_a_round_waits_for_the_next_round(client, broker, store, round_of_10):
    body = client.put("/settings", json={"presses_per_plant": 5}).json()
    assert (body["presses_per_plant"], body["presses_per_plant_active"]) == (5, 10)
    assert broker.published == []  # nothing changes on the bar now
    assert client.get("/status").json()["presses_per_plant"] == 10  # still the old round

    # Count 7 is above the new 5, but no plant: the round goes on to 10.
    assert press(client, 7) == {"result": "accepted", "count": 8, "presses_per_plant": 10}
    assert press(client, 8)["count"] == 9
    assert press(client, 9) == {"result": "accepted", "count": 10, "presses_per_plant": 10}

    # Plant at 10: full bar of the old round, unlock, then level 0 with the NEW max.
    commands = broker.commands()
    assert [c[0] for c in commands] == ["led", "led", "led", "unlock", "led"]
    assert (commands[2][1]["level"], commands[2][1]["max"]) == (10, 10)
    assert commands[3][1]["trigger"] == "target"
    assert (commands[4][1]["level"], commands[4][1]["max"]) == (0, 5)

    # The next round has target 5.
    status = client.get("/status").json()
    assert (status["count"], status["presses_per_plant"]) == (0, 5)
    assert press(client, 10) == {"result": "accepted", "count": 1, "presses_per_plant": 5}

    # Every press of the old round was stored with its round's target.
    targets = [p["fields"]["presses_per_plant"] for p in stored(store, "presses")]
    assert targets == [10] * 10 + [5]


def test_raising_in_the_middle_of_a_round_waits_for_the_next_round(client, broker):
    client.put("/settings", json={"presses_per_plant": 5, "daily_cap": 50})
    for minute in range(2):
        press(client, minute)  # count 2 of 5
    broker.published.clear()

    body = client.put("/settings", json={"presses_per_plant": 10}).json()
    assert (body["presses_per_plant"], body["presses_per_plant_active"]) == (10, 5)
    assert broker.published == []

    for minute in range(2, 5):
        answer = press(client, minute)
    assert answer == {"result": "accepted", "count": 5, "presses_per_plant": 5}  # plant at 5
    last_led = broker.commands()[-1][1]
    assert (last_led["level"], last_led["max"]) == (0, 10)  # next round: new max
    assert press(client, 5) == {"result": "accepted", "count": 1, "presses_per_plant": 10}


def test_change_in_the_middle_of_a_round_survives_a_restart(client, store, round_of_10):
    client.put("/settings", json={"presses_per_plant": 5})
    restart_back_end(store)

    # The round's target comes from the newest press (10), not from the setting (5).
    status = client.get("/status").json()
    assert (status["count"], status["presses_per_plant"]) == (7, 10)
    body = client.get("/settings").json()
    assert (body["presses_per_plant"], body["presses_per_plant_active"]) == (5, 10)
    assert press(client, 7) == {"result": "accepted", "count": 8, "presses_per_plant": 10}


def test_led_resend_on_online_uses_the_round_target(client, broker, round_of_10):
    client.put("/settings", json={"presses_per_plant": 5})
    # The device script comes online (MQTT status, as in test_mqtt.py).
    status = {"station_id": STATION, "timestamp": "2026-11-20T11:58:13Z", "online": True, "locker": "locked"}
    mqtt.handle_message(f"pollinator/{STATION}/status", json.dumps(status).encode())
    [(name, led)] = broker.commands()
    assert (name, led["level"], led["max"]) == ("led", 7, 10)  # never 7 of 5


def test_resend_of_plant_press_after_change_answers_like_the_first_time(client, broker, round_of_10):
    client.put("/settings", json={"presses_per_plant": 5})
    press(client, 7)
    press(client, 8)
    first = press(client, 9, ID_PLANT)
    assert first == {"result": "accepted", "count": 10, "presses_per_plant": 10}
    broker.published.clear()

    # The device resends the plant press (#81): same answer, although the
    # count is 0 now and the next round has target 5.
    assert press(client, 9, ID_PLANT) == first
    # No second unlock; the LED gets the level the normal path ended with.
    [(name, led)] = broker.commands()
    assert (name, led["level"], led["max"]) == ("led", 0, 5)


def test_changing_other_values_sends_no_led(client, broker):
    client.put("/settings", json={"cooldown_s": 60, "daily_cap": 40})
    assert broker.published == []


# Validation: 422, nothing stored


@pytest.mark.parametrize(
    "body",
    [
        {"cooldown_s": 0},  # the #81 duplicate check needs >= 1
        {"cooldown_s": -5},
        {"daily_cap": 0},
        {"daily_cap": -1},
        {"presses_per_plant": 0},
        {"presses_per_plant": 11},  # the LED bar has 10 LEDs
        {"presses_per_plant": 5, "daily_cap": 0},  # one bad value: nothing changes
        {"cooldown_s": "60"},  # text, not a number
        {"cooldown_s": 60.5},
        {"cooldown": 60},  # typo: unknown field
        {},  # nothing to change
    ],
)
def test_bad_values_are_refused_and_nothing_is_stored(client, store, broker, body):
    response = client.put("/settings", json=body)
    assert response.status_code == 422
    assert [p for p in stored(store, "settings") if p["tags"]["source"] == "web"] == []
    assert stored(store, "operator_actions") == []
    assert broker.published == []
    assert client.get("/settings").json()["source"] == "env"  # still the start values


def test_limits_are_allowed(client):
    response = client.put("/settings", json={"cooldown_s": 1, "daily_cap": 1, "presses_per_plant": 10})
    assert response.status_code == 200
    response = client.put("/settings", json={"presses_per_plant": 1})
    assert response.status_code == 200


# InfluxDB down -> 503


@pytest.fixture
def database_down():
    storage.use_store(
        storage.InfluxStore(
            url="http://127.0.0.1:9", token="test", org="test", bucket="test", timeout_ms=1000
        )
    )


def test_get_settings_answers_503_when_database_is_down(client, database_down):
    response = client.get("/settings")
    assert response.status_code == 503
    assert "Database not available" in response.json()["detail"]


def test_put_settings_answers_503_when_database_is_down(client, database_down, broker):
    assert client.put("/settings", json={"presses_per_plant": 5}).status_code == 503
    assert broker.published == []


def test_failed_write_keeps_the_old_settings(client, store, monkeypatch):
    client.get("/settings")  # env values in memory

    def write_fails(records):
        raise storage.StorageUnavailable("Database not available (test)")

    # context(): undo only this change (undo() would also undo conftest's
    # test login and clock, and the session would end).
    with monkeypatch.context() as patch:
        patch.setattr(store, "write", write_fails)
        assert client.put("/settings", json={"cooldown_s": 60}).status_code == 503
    assert client.get("/settings").json()["cooldown_s"] == 10


# Restart: InfluxDB wins over .env


def test_settings_survive_a_restart_and_env_is_ignored(client, store, monkeypatch):
    client.put("/settings", json={"cooldown_s": 60, "daily_cap": 40, "presses_per_plant": 5})

    # Restart with OTHER start values in .env: they are ignored.
    monkeypatch.setattr(
        storage, "settings",
        replace(storage.settings, press_cooldown_seconds=999, daily_press_cap=999, presses_per_plant=9),
    )
    restart_back_end(store)

    body = client.get("/settings").json()
    assert (body["cooldown_s"], body["daily_cap"], body["presses_per_plant"]) == (60, 40, 5)
    assert body["source"] == "web"
    assert body["changed_at"] == "2026-12-01T12:00:01Z"
    assert len(stored(store, "settings")) == 2  # env + web, no new env point
    assert press(client, 0) == {"result": "accepted", "count": 1, "presses_per_plant": 5}


def test_empty_database_uses_env_again(client, monkeypatch):
    # A new (empty) bucket has no settings point: the .env values are used again.
    monkeypatch.setattr(storage, "settings", replace(storage.settings, daily_press_cap=7))
    storage.use_store(storage.MemoryStore())
    assert client.get("/settings").json()["daily_cap"] == 7
