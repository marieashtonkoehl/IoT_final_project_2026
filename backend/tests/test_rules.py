"""Tests for rules.py: time-zone logic and resend detection (no HTTP needed)."""

from datetime import datetime, timezone

from app.rules import is_resent_press, start_of_local_day_utc


def utc(text: str) -> datetime:
    """Turn '2026-11-20T11:42:05' into an aware UTC datetime."""
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


def test_local_midnight_in_winter():
    # Madrid is UTC+1 in November: local midnight = 23:00Z the day before
    assert start_of_local_day_utc(utc("2026-11-20T11:42:05")) == utc("2026-11-19T23:00:00")


def test_local_midnight_in_summer():
    # Madrid is UTC+2 in July: local midnight = 22:00Z the day before
    assert start_of_local_day_utc(utc("2026-07-10T09:00:00")) == utc("2026-07-09T22:00:00")


def test_late_utc_evening_is_already_next_local_day():
    # 23:30Z on 20 Nov = 00:30 on 21 Nov in Madrid
    assert start_of_local_day_utc(utc("2026-11-20T23:30:00")) == utc("2026-11-20T23:00:00")


# Resend detection: by press_id, never by time

ID_A = "3f6c2a9e-8b1d-4e7a-9c55-0d2b7e41a6f3"
ID_B = "9b2e7d14-5c3a-4f08-a1e6-7d9c0b3f52aa"


def test_same_press_id_is_a_resend():
    assert is_resent_press(ID_A, ID_A) is True


def test_other_press_id_is_not_a_resend():
    # e.g. a real second press in the same second as the accepted one
    assert is_resent_press(ID_B, ID_A) is False


def test_press_without_id_is_never_a_resend():
    assert is_resent_press(None, ID_A) is False
    assert is_resent_press(None, None) is False


def test_no_accepted_press_with_id_yet_is_not_a_resend():
    assert is_resent_press(ID_A, None) is False
