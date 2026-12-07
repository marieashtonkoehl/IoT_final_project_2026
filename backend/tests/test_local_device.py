"""Tests for require_local_device: POST /presses and /readings only from the Pi itself.

The back end listens on 0.0.0.0, so the web page is reachable on the network.
The device endpoints must not be: otherwise anyone on the same Wi-Fi could
send presses and earn plants (#87 review, #60).

The normal `client` (conftest.py) comes from 127.0.0.1. Here we also make
clients that seem to come from other addresses.

Run from the backend/ folder:  pytest -v tests/test_local_device.py
"""

import logging

import pytest
from fastapi.testclient import TestClient

from app import auth
from app.main import app
from conftest import TEST_PASSWORD, TEST_USERNAME, make_press, stored

NETWORK = "192.168.1.50"  # e.g. a phone on the same Wi-Fi

READING = {"station_id": "deusto-ria-01", "timestamp": "2026-11-20T11:45:00Z", "light_pct": 69.8}


def client_from(host: str) -> TestClient:
    """A test client whose requests seem to come from `host`."""
    return TestClient(app, client=(host, 50000))


# The device endpoints


def test_press_from_the_network_is_refused(store, broker, caplog):
    with caplog.at_level(logging.WARNING):
        response = client_from(NETWORK).post("/presses", json=make_press("2026-11-20T11:00:00Z"))
    assert response.status_code == 403
    assert response.json() == {"detail": "Only the device on the Pi may send this"}
    assert store.records == []  # nothing stored
    assert broker.published == []  # no LED, no unlock
    assert f"from {NETWORK}" in caplog.text


def test_reading_from_the_network_is_refused(store):
    response = client_from(NETWORK).post("/readings", json=READING)
    assert response.status_code == 403
    assert response.json() == {"detail": "Only the device on the Pi may send this"}
    assert store.records == []


@pytest.mark.parametrize("host", ["127.0.0.1", "::1"])
def test_press_and_reading_from_the_pi_itself_work(store, host):
    client = client_from(host)
    assert client.post("/presses", json=make_press("2026-11-20T11:00:00Z")).status_code == 200
    assert client.post("/readings", json=READING).status_code == 200
    assert len(stored(store, "presses")) == 1
    assert len(stored(store, "environment")) == 1


# Everything else stays reachable from the network


def test_status_works_from_the_network():
    assert client_from(NETWORK).get("/status").status_code == 200


def test_login_works_from_the_network():
    client = client_from(NETWORK)
    response = client.post("/login", json={"username": TEST_USERNAME, "password": TEST_PASSWORD})
    assert response.status_code == 200
    assert client.get("/settings").status_code == 200  # with the session cookie


# The address check itself


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.1.1", "::1"])
def test_loopback_addresses_are_local(host):
    assert auth.is_local_address(host) is True


@pytest.mark.parametrize(
    "host",
    [NETWORK, "10.0.0.7", "0.0.0.0", "fe80::1", "testclient", "localhost", "", None],
)
def test_other_addresses_are_not_local(host):
    # "localhost" is a name, not an IP: not trusted (the server always gets an IP).
    assert auth.is_local_address(host) is False
