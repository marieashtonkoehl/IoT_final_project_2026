"""The `rewards` measurement (issue #41): one point per unlock command sent.

Format of the point (no database needed), and when POST /presses
(trigger=target) and POST /locker/unlock (trigger=manual, #111) write it.
In the tests PRESSES_PER_PLANT is 3 (conftest.py), so the 3rd accepted
press earns a plant. Presses are 20 s apart (cooldown is 10 s).
"""

import dataclasses
import logging
from datetime import timedelta

import pytest
from influxdb_client import Point, WritePrecision

from app import main, storage
from conftest import TEST_NOW, make_press, stored, utc

# Three presses that earn one plant (presses_per_plant = 3 in the tests).
ONE_PLANT = ["2026-11-20T11:00:00Z", "2026-11-20T11:00:20Z", "2026-11-20T11:00:40Z"]


def line_protocol(record: dict) -> str:
    """The text the InfluxDB client would send for this record."""
    return Point.from_dict(record, write_precision=WritePrecision.S).to_line_protocol()


def earn_one_plant(client, timestamps=ONE_PLANT) -> list:
    """Send the presses of one round; returns the answers (all must be 200)."""
    answers = [client.post("/presses", json=make_press(t)) for t in timestamps]
    assert [a.status_code for a in answers] == [200] * len(timestamps)
    return answers



# The point itself


def test_reward_line_protocol():
    record = storage.reward_record("deusto-ria-01", "target", 10, 10, utc("2026-11-20T11:42:05Z"))
    line = line_protocol(record)
    # Tags station_id + trigger, int fields ("i"), time in seconds.
    assert line.startswith("rewards,station_id=deusto-ria-01,trigger=target ")
    assert "presses_in_cycle=10i" in line
    assert "presses_per_plant=10i" in line
    assert line.endswith(" 1795174925")


def test_reward_record_manual_trigger():
    # Used by the manual unlock (POST /locker/unlock, #111).
    record = storage.reward_record("deusto-ria-01", "manual", 4, 10, utc(TEST_NOW))
    assert record["tags"] == {"station_id": "deusto-ria-01", "trigger": "manual"}
    assert record["fields"] == {"presses_in_cycle": 4, "presses_per_plant": 10}


def test_reward_record_refuses_unknown_trigger():
    with pytest.raises(ValueError):
        storage.reward_record("deusto-ria-01", "button", 3, 3, utc(TEST_NOW))


def test_save_reward_writes_one_point_at_server_time(store):
    storage.save_reward("deusto-ria-01", "manual", 2, 3)
    [reward] = stored(store, "rewards")
    assert reward["tags"]["trigger"] == "manual"
    assert reward["fields"] == {"presses_in_cycle": 2, "presses_per_plant": 3}
    assert reward["time"] == utc(TEST_NOW)  # the fake server clock (conftest `clock`)



# POST /presses


def test_reward_written_when_target_reached(client, store):
    answers = earn_one_plant(client, ONE_PLANT[:2])
    assert stored(store, "rewards") == []  # not before the target

    answers = earn_one_plant(client, ONE_PLANT[2:])
    assert answers[0].json()["count"] == 3

    [reward] = stored(store, "rewards")
    assert reward["tags"] == {"station_id": "deusto-ria-01", "trigger": "target"}
    assert reward["fields"] == {"presses_in_cycle": 3, "presses_per_plant": 3}
    assert reward["time"] == utc(TEST_NOW)  # time of the unlock, not of the press


def test_no_reward_when_unlock_not_sent(client, store, broker):
    earn_one_plant(client, ONE_PLANT[:2])
    broker.connected = False  # send_unlock returns False

    earn_one_plant(client, ONE_PLANT[2:])

    assert stored(store, "rewards") == []
    assert len(stored(store, "presses")) == 3  # the press itself is stored


def test_press_still_answers_200_when_reward_write_fails(client, store, broker, monkeypatch, caplog):
    def database_down(*args, **kwargs):
        raise storage.StorageUnavailable("Database not available (test)")

    monkeypatch.setattr(storage, "save_reward", database_down)

    with caplog.at_level(logging.WARNING):
        answers = earn_one_plant(client)

    assert answers[-1].json() == {"result": "accepted", "count": 3, "presses_per_plant": 3}
    assert len(stored(store, "presses")) == 3
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "Unlock sent but rewards point not saved" in errors[0].getMessage()
    # The rest of the cycle still happens: unlock, LED 0, count back to 0.
    assert [c[0] for c in broker.commands()][-2:] == ["unlock", "led"]
    assert broker.commands()[-1][1]["level"] == 0
    assert client.get("/status").json()["count"] == 0


def test_three_plants_in_a_row(client, logged_in, store, broker):
    # Daily cap is 5 in the tests: raise it so 9 presses in one day count
    # (PUT /settings needs the login, #60; `logged_in` is the same client).
    assert logged_in.put("/settings", json={"daily_cap": 20}).status_code == 200
    timestamps = [f"2026-11-20T11:{minute:02d}:00Z" for minute in range(9)]

    earn_one_plant(client, timestamps)

    rewards = stored(store, "rewards")
    assert len(rewards) == 3
    assert all(r["tags"]["trigger"] == "target" for r in rewards)
    assert all(r["fields"] == {"presses_in_cycle": 3, "presses_per_plant": 3} for r in rewards)
    assert [c[0] for c in broker.commands()].count("unlock") == 3
    assert client.get("/status").json()["count"] == 0


def test_resend_of_plant_press_writes_no_second_reward(client, store):
    ids = ["3f6c2a9e-8b1d-4e7a-9c55-0d2b7e41a6f1", "3f6c2a9e-8b1d-4e7a-9c55-0d2b7e41a6f2",
           "3f6c2a9e-8b1d-4e7a-9c55-0d2b7e41a6f3"]
    for timestamp, press_id in zip(ONE_PLANT, ids):
        client.post("/presses", json=make_press(timestamp, press_id))

    # The device sends the plant press again (#81): same answer, no new unlock.
    again = client.post("/presses", json=make_press(ONE_PLANT[2], ids[2]))
    assert again.json()["count"] == 3

    assert len(stored(store, "rewards")) == 1



# Late press (offline buffer, #83)


def press_arrives_after(clock, monkeypatch, seconds):
    """Real limit of 120 s (conftest sets a large one), and the server clock
    `seconds` after the press that earns the plant."""
    monkeypatch.setattr(main, "settings", dataclasses.replace(main.settings, max_unlock_delay_seconds=120))
    clock["now"] = utc(ONE_PLANT[2]) + timedelta(seconds=seconds)


def test_late_plant_press_sends_no_unlock(client, store, broker, clock, monkeypatch, caplog):
    press_arrives_after(clock, monkeypatch, 600)  # 10 minutes old

    with caplog.at_level(logging.WARNING):
        answers = earn_one_plant(client)

    assert answers[-1].json() == {"result": "accepted", "count": 3, "presses_per_plant": 3}
    assert "unlock" not in [c[0] for c in broker.commands()]
    assert stored(store, "rewards") == []
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "Plant earned by a press 600 s old (sent late)" in warnings[0].getMessage()
    # The new round still starts: LED 0, count back to 0.
    assert broker.commands()[-1][0] == "led"
    assert broker.commands()[-1][1]["level"] == 0
    assert client.get("/status").json()["count"] == 0


def test_plant_press_just_under_limit_still_unlocks(client, store, broker, clock, monkeypatch):
    press_arrives_after(clock, monkeypatch, 60)

    earn_one_plant(client)

    assert [c[0] for c in broker.commands()].count("unlock") == 1
    [reward] = stored(store, "rewards")
    assert reward["fields"] == {"presses_in_cycle": 3, "presses_per_plant": 3}



# POST /locker/unlock (manual unlock, #111)


def database_down(*args, **kwargs):
    raise storage.StorageUnavailable("Database not available (test)")


def test_manual_unlock_writes_one_manual_reward(logged_in, store, broker):
    earn_one_plant(logged_in, ONE_PLANT[:2])  # count 2 of 3

    assert logged_in.post("/locker/unlock").status_code == 200

    # The count at the moment of the unlock (less than the target) and the target.
    [reward] = stored(store, "rewards")
    assert reward["tags"] == {"station_id": "deusto-ria-01", "trigger": "manual"}
    assert reward["fields"] == {"presses_in_cycle": 2, "presses_per_plant": 3}
    assert reward["time"] == utc(TEST_NOW)
    # A manual unlock is not a plant earned by presses: the round goes on.
    assert logged_in.get("/status").json()["count"] == 2
    assert [c[0] for c in broker.commands()][-1] == "unlock"  # no LED command after it


def test_manual_unlock_at_count_0(logged_in, store):
    assert logged_in.post("/locker/unlock").status_code == 200
    [reward] = stored(store, "rewards")
    assert reward["fields"] == {"presses_in_cycle": 0, "presses_per_plant": 3}


def test_manual_unlock_uses_the_round_target(logged_in, store):
    # The round started with 3; a change in the middle applies only to the
    # next round, so the reward has the target of the round in progress.
    earn_one_plant(logged_in, ONE_PLANT[:1])
    assert logged_in.put("/settings", json={"presses_per_plant": 8}).status_code == 200

    logged_in.post("/locker/unlock")

    [reward] = stored(store, "rewards")
    assert reward["fields"] == {"presses_in_cycle": 1, "presses_per_plant": 3}


def test_manual_unlock_then_target_gives_two_rewards(logged_in, store):
    earn_one_plant(logged_in, ONE_PLANT[:1])
    logged_in.post("/locker/unlock")
    earn_one_plant(logged_in, ONE_PLANT[1:])  # the round still ends at 3

    rewards = stored(store, "rewards")
    assert [r["tags"]["trigger"] for r in rewards] == ["manual", "target"]
    assert [r["fields"]["presses_in_cycle"] for r in rewards] == [1, 3]


def test_no_manual_reward_when_broker_is_down(logged_in, store, broker):
    broker.connected = False
    assert logged_in.post("/locker/unlock").status_code == 503
    assert stored(store, "rewards") == []  # nothing was sent


@pytest.mark.parametrize("failing", ["save_reward", "get_progress"])
def test_manual_unlock_is_200_when_reward_fails(logged_in, store, broker, monkeypatch, caplog, failing):
    monkeypatch.setattr(storage, failing, database_down)

    with caplog.at_level(logging.WARNING):
        response = logged_in.post("/locker/unlock")

    # The cupboard is already opening: 200, one ERROR, and the action log
    # is still written.
    assert response.status_code == 200
    assert response.json()["sent"] is True
    assert stored(store, "rewards") == []
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    message = errors[0].getMessage()
    assert "Manual unlock" in message and "sent but rewards point not saved" in message
    assert response.json()["command_id"] in message
    [action] = stored(store, "operator_actions")
    assert action["tags"]["action"] == "locker_unlock"


def test_manual_reward_written_when_action_log_fails(logged_in, store, monkeypatch, caplog):
    monkeypatch.setattr(storage, "save_operator_action", database_down)

    with caplog.at_level(logging.WARNING):
        response = logged_in.post("/locker/unlock")

    assert response.status_code == 200
    [reward] = stored(store, "rewards")
    assert reward["tags"]["trigger"] == "manual"
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "not logged in operator_actions" in errors[0].getMessage()
