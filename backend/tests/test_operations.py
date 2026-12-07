"""Tests for the operations endpoints (issue #60): /login, /logout, /session,
POST /locker/unlock, GET /operator-actions, and the login on /settings.

The test login comes from conftest.py (TEST_USERNAME / TEST_PASSWORD).
`client` starts logged out; the `logged_in` fixture logs it in.
No InfluxDB or broker needed (MemoryStore and FakeBroker from conftest.py).

Run from the backend/ folder:  pytest -v tests/test_operations.py
"""

import logging
from dataclasses import replace
from datetime import timedelta

import pytest

from app import auth, storage
from conftest import TEST_PASSWORD, TEST_USERNAME, make_press, stored, utc

STATION = "deusto-ria-01"


def login(client, username=TEST_USERNAME, password=TEST_PASSWORD):
    return client.post("/login", json={"username": username, "password": password})


# POST /login


def test_login_ok_sets_the_session_cookie(client):
    response = login(client)
    assert response.status_code == 200
    assert response.json() == {"logged_in": True}
    assert client.get("/session").json() == {"logged_in": True}


def test_cookie_flags(client):
    cookie = login(client).headers["set-cookie"]
    parts = [part.strip().lower() for part in cookie.split(";")]
    name, token = parts[0].split("=", 1)
    assert name == "session"
    assert len(token) >= 40  # token_urlsafe(32): 43 characters
    assert "httponly" in parts
    assert "samesite=strict" in parts
    assert "path=/" in parts
    assert f"max-age={8 * 3600}" in parts
    assert "secure" not in parts  # plain http (see set_session_cookie)


@pytest.mark.parametrize(
    "username, password",
    [("someone", TEST_PASSWORD), (TEST_USERNAME, "wrong"), ("", ""), (TEST_PASSWORD, TEST_USERNAME)],
)
def test_wrong_login_is_401_with_one_message(client, caplog, username, password):
    with caplog.at_level(logging.WARNING):
        response = login(client, username, password)
    assert response.status_code == 401
    # Same message for a wrong username and a wrong password.
    assert response.json() == {"detail": "Wrong username or password"}
    assert "set-cookie" not in response.headers
    assert client.get("/session").json() == {"logged_in": False}
    assert "Login failed" in caplog.text
    assert TEST_PASSWORD not in caplog.text  # never the password in the log


def test_login_disabled_with_empty_hash(client, monkeypatch):
    monkeypatch.setattr(auth, "settings", replace(auth.settings, operator_password_hash=""))
    response = login(client)
    assert response.status_code == 401
    assert response.json() == {"detail": "Wrong username or password"}


def test_login_needs_both_fields(client):
    assert client.post("/login", json={"username": TEST_USERNAME}).status_code == 422


def test_login_writes_nothing_to_the_database(client, store):
    login(client)
    login(client, password="wrong")
    assert store.records == []


# POST /logout, GET /session


def test_logout_ends_the_session(logged_in, store):
    response = logged_in.post("/logout")
    assert response.status_code == 200
    assert response.json() == {"logged_in": False}
    # The browser is told to delete the cookie...
    cookie = response.headers["set-cookie"].lower()
    assert cookie.startswith("session=") and "max-age=0" in cookie
    assert logged_in.get("/session").json() == {"logged_in": False}
    assert logged_in.get("/settings").status_code == 401
    assert auth._sessions == {}  # ...and the back end forgot the token


def test_old_token_is_useless_after_logout(client):
    token = login(client).cookies["session"]
    client.post("/logout")
    client.cookies.set("session", token)  # someone kept a copy of the cookie
    assert client.get("/settings").status_code == 401


def test_logout_without_login_is_ok(client):
    response = client.post("/logout")
    assert response.status_code == 200
    assert response.json() == {"logged_in": False}


def test_session_without_login(client):
    assert client.get("/session").json() == {"logged_in": False}


def test_expired_session_is_401(logged_in, clock):
    clock["now"] = clock["now"] + timedelta(hours=8, seconds=1)
    response = logged_in.get("/settings")
    assert response.status_code == 401
    assert response.json() == {"detail": "Login required"}
    assert logged_in.get("/session").json() == {"logged_in": False}


def test_made_up_cookie_is_401(client):
    client.cookies.set("session", "made-up-token")
    assert client.get("/settings").status_code == 401


def test_restart_logs_everyone_out(logged_in):
    auth.forget_sessions()  # what a back end restart does (sessions are in memory)
    assert logged_in.get("/settings").status_code == 401


# Login required on /settings


def test_get_settings_needs_login(client, store):
    response = client.get("/settings")
    assert response.status_code == 401
    assert response.json() == {"detail": "Login required"}
    assert store.records == []  # not even the first-use env point


def test_put_settings_needs_login(client, store, broker):
    response = client.put("/settings", json={"presses_per_plant": 5})
    assert response.status_code == 401
    assert response.json() == {"detail": "Login required"}
    assert store.records == []
    assert broker.published == []


def test_settings_work_with_login(logged_in):
    assert logged_in.get("/settings").status_code == 200
    response = logged_in.put("/settings", json={"cooldown_s": 60})
    assert response.status_code == 200
    assert response.json()["cooldown_s"] == 60


@pytest.mark.parametrize("path", ["/health", "/status", "/conditions", "/api/dashboard", "/pi-status"])
def test_read_endpoints_stay_open(client, path):
    assert client.get(path).status_code == 200


# POST /locker/unlock


def test_unlock_needs_login(client, broker, store):
    response = client.post("/locker/unlock")
    assert response.status_code == 401
    assert broker.published == []  # nothing opened
    assert store.records == []


def test_unlock_sends_the_command_and_logs_the_action(logged_in, broker, store):
    response = logged_in.post("/locker/unlock")
    assert response.status_code == 200

    [(name, command)] = broker.commands()
    assert name == "unlock"
    assert command["trigger"] == "manual"
    assert response.json() == {"sent": True, "command_id": command["command_id"]}

    [action] = stored(store, "operator_actions")
    assert action["tags"] == {"station_id": STATION, "action": "locker_unlock"}
    assert action["fields"] == {"detail": "manual unlock"}
    assert action["time"] == utc("2026-12-01T12:00:00Z")


def test_unlock_does_not_change_the_progress(logged_in, client, broker):
    client.post("/presses", json=make_press("2026-11-20T11:00:00Z"))  # count 1 of 3
    broker.published.clear()
    logged_in.post("/locker/unlock")
    assert client.get("/status").json()["count"] == 1
    assert [name for name, _ in broker.commands()] == ["unlock"]  # no LED command


def test_unlock_when_broker_is_down_is_503(logged_in, broker, store, caplog):
    broker.connected = False
    with caplog.at_level(logging.WARNING):
        response = logged_in.post("/locker/unlock")
    assert response.status_code == 503
    assert response.json() == {"detail": "Broker not connected, unlock not sent"}
    assert stored(store, "operator_actions") == []  # nothing was done
    assert "Manual unlock not sent" in caplog.text


def test_unlock_is_200_when_the_database_is_down(logged_in, broker, store, monkeypatch, caplog):
    def write_fails(records):
        raise storage.StorageUnavailable("Database not available (test)")

    monkeypatch.setattr(store, "write", write_fails)
    with caplog.at_level(logging.ERROR):
        response = logged_in.post("/locker/unlock")

    # The cupboard was already opened: answer 200, one ERROR per lost point
    # (rewards, #111, and operator_actions).
    assert response.status_code == 200
    assert response.json()["sent"] is True
    assert [name for name, _ in broker.commands()] == ["unlock"]
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 2
    assert "sent but rewards point not saved" in errors[0]
    assert "not logged in operator_actions" in errors[1]


# GET /operator-actions


def test_operator_actions_need_login(client):
    response = client.get("/operator-actions")
    assert response.status_code == 401
    assert response.json() == {"detail": "Login required"}


def test_operator_actions_empty(logged_in):
    assert logged_in.get("/operator-actions").json() == []


def test_operator_actions_newest_first(logged_in, clock):
    logged_in.put("/settings", json={"cooldown_s": 60})  # 12:00:01 (1 s after the env point)
    clock["now"] = utc("2026-12-01T12:05:00Z")
    logged_in.post("/locker/unlock")

    assert logged_in.get("/operator-actions").json() == [
        {"timestamp": "2026-12-01T12:05:00Z", "action": "locker_unlock", "detail": "manual unlock"},
        {
            "timestamp": "2026-12-01T12:00:01Z",
            "action": "settings_change",
            "detail": "cooldown_s=60 (was 10)",
        },
    ]


def test_operator_actions_limit(logged_in, clock):
    for minute in range(5):
        clock["now"] = utc(f"2026-12-01T13:0{minute}:00Z")
        logged_in.post("/locker/unlock")

    actions = logged_in.get("/operator-actions", params={"limit": 2}).json()
    assert [a["timestamp"] for a in actions] == ["2026-12-01T13:04:00Z", "2026-12-01T13:03:00Z"]
    assert len(logged_in.get("/operator-actions").json()) == 5  # default 20


@pytest.mark.parametrize("limit", [0, 101, -1, "many"])
def test_operator_actions_limit_out_of_range_is_422(logged_in, limit):
    assert logged_in.get("/operator-actions", params={"limit": limit}).status_code == 422


def test_operator_actions_only_of_this_station(logged_in, store, clock):
    store.write([storage.operator_action_record("other-01", "locker_unlock", "x", clock["now"])])
    assert logged_in.get("/operator-actions").json() == []


def test_operator_actions_503_when_database_is_down(logged_in):
    storage.use_store(
        storage.InfluxStore(
            url="http://127.0.0.1:9", token="test", org="test", bucket="test", timeout_ms=1000
        )
    )
    response = logged_in.get("/operator-actions")
    assert response.status_code == 503
    assert "Database not available" in response.json()["detail"]


def test_operator_actions_query_text():
    query = storage.operator_actions_query("pollinator", STATION, 20)
    assert "params." not in query  # would fail on InfluxDB OSS
    assert 'r._measurement == "operator_actions"' in query
    assert f'r.station_id == "{STATION}"' in query
    steps = [line.strip() for line in query.strip().splitlines()]
    assert steps[-4:] == [
        "|> group()",
        '|> sort(columns: ["_time"], desc: true)',
        "|> limit(n: 20)",
        '|> keep(columns: ["_time", "_value", "action"])',
    ]
