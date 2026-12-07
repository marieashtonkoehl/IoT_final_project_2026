"""Tests for auth.py (issue #60): password hash, login check, sessions.

The endpoints (/login, /logout, ...) are tested in test_operations.py.

Run from the backend/ folder:  pytest -v tests/test_auth.py
"""

import logging
from dataclasses import replace
from datetime import timedelta

import pytest

from app import auth
from conftest import TEST_PASSWORD, TEST_PASSWORD_HASH, TEST_USERNAME

# Few iterations: fast tests. The format is the same as with 600000.
FAST = 1000


# Password hash


def test_hash_and_verify_round_trip():
    stored = auth.hash_password("correct horse", iterations=FAST)
    assert auth.verify_password("correct horse", stored) is True


def test_wrong_password_is_refused():
    stored = auth.hash_password("correct horse", iterations=FAST)
    assert auth.verify_password("wrong horse", stored) is False
    assert auth.verify_password("", stored) is False


def test_hash_format():
    algorithm, iterations, salt_hex, hash_hex = auth.hash_password("pw", iterations=FAST).split("$")
    assert (algorithm, iterations) == ("pbkdf2_sha256", str(FAST))
    assert len(bytes.fromhex(salt_hex)) == 16
    assert len(bytes.fromhex(hash_hex)) == 32  # SHA-256


def test_default_iterations_are_at_least_600000():
    assert auth.ITERATIONS >= 600_000


def test_same_password_gives_a_different_hash_each_time():
    # Random salt: equal passwords never have equal hashes.
    assert auth.hash_password("pw", iterations=FAST) != auth.hash_password("pw", iterations=FAST)


@pytest.mark.parametrize(
    "stored",
    [
        "",
        "not a hash",
        "pbkdf2_sha256$1000$abcd",  # a part missing
        "md5$1000$00ff$00ff",  # other algorithm
        "pbkdf2_sha256$many$00ff$00ff",  # iterations not a number
        "pbkdf2_sha256$0$00ff$00ff",  # 0 iterations
        "pbkdf2_sha256$1000$zz$00ff",  # salt not hex
        "pbkdf2_sha256$1000$$00ff",  # empty salt
        "pbkdf2_sha256$1000$00ff$",  # empty hash
        TEST_PASSWORD,  # the plain password pasted by mistake
    ],
)
def test_malformed_hash_is_false_not_an_error(stored):
    assert auth.verify_password(TEST_PASSWORD, stored) is False


# Login check (the shared login from .env; conftest sets the test login)


def test_right_username_and_password():
    assert auth.check_credentials(TEST_USERNAME, TEST_PASSWORD) is True


def test_wrong_username_or_password():
    assert auth.check_credentials("someone", TEST_PASSWORD) is False
    assert auth.check_credentials(TEST_USERNAME, "wrong") is False


@pytest.mark.parametrize(
    "username, password_hash",
    [(TEST_USERNAME, ""), ("", TEST_PASSWORD_HASH), (TEST_USERNAME, "broken")],
)
def test_login_disabled_without_username_or_valid_hash(monkeypatch, username, password_hash):
    monkeypatch.setattr(
        auth, "settings",
        replace(auth.settings, operator_username=username, operator_password_hash=password_hash),
    )
    assert auth.login_enabled() is False
    assert auth.check_credentials(username, TEST_PASSWORD) is False


def test_empty_hash_logs_an_error_at_start(monkeypatch, caplog):
    monkeypatch.setattr(auth, "settings", replace(auth.settings, operator_password_hash=""))
    with caplog.at_level(logging.ERROR):
        auth.check_login_config()
    [record] = caplog.records
    assert record.levelno == logging.ERROR
    assert "login disabled" in record.getMessage()


def test_malformed_hash_logs_an_error_at_start(monkeypatch, caplog):
    monkeypatch.setattr(auth, "settings", replace(auth.settings, operator_password_hash="broken"))
    with caplog.at_level(logging.ERROR):
        auth.check_login_config()
    assert "not a valid hash: login disabled" in caplog.text


def test_valid_login_config_logs_nothing(caplog):
    with caplog.at_level(logging.INFO):
        auth.check_login_config()
    assert caplog.records == []


def test_hash_is_never_shown_when_settings_are_printed():
    assert TEST_PASSWORD_HASH not in repr(auth.settings)


# Sessions


def test_session_lifecycle():
    token = auth.create_session()
    assert auth.is_logged_in(token) is True
    auth.end_session(token)
    assert auth.is_logged_in(token) is False


def test_unknown_or_missing_token_is_not_logged_in():
    assert auth.is_logged_in(None) is False
    assert auth.is_logged_in("") is False
    assert auth.is_logged_in("made-up-token") is False
    auth.end_session(None)  # no error
    auth.end_session("made-up-token")


def test_session_ends_after_8_hours(clock):
    start = clock["now"]
    token = auth.create_session()
    clock["now"] = start + timedelta(hours=7, minutes=59)
    assert auth.is_logged_in(token) is True
    clock["now"] = start + timedelta(hours=8)
    assert auth.is_logged_in(token) is False
    assert token not in auth._sessions  # expired tokens are removed


def test_every_session_has_its_own_token():
    assert auth.create_session() != auth.create_session()
