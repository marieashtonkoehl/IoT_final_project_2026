"""Tests for config.py: reading settings from the environment."""

from app import config


def test_cooldown_0_becomes_1(monkeypatch):
    # InfluxDB keeps whole seconds: two accepted presses in the same second
    # would become one point, so the cooldown is at least 1 s.
    monkeypatch.setenv("PRESS_COOLDOWN_SECONDS", "0")
    assert config.load_settings().press_cooldown_seconds == 1


def test_negative_cooldown_becomes_1(monkeypatch):
    monkeypatch.setenv("PRESS_COOLDOWN_SECONDS", "-5")
    assert config.load_settings().press_cooldown_seconds == 1


def test_cooldown_from_env_is_kept(monkeypatch):
    monkeypatch.setenv("PRESS_COOLDOWN_SECONDS", "10")
    assert config.load_settings().press_cooldown_seconds == 10


def test_soil_dry_pct_default_and_env(monkeypatch):
    monkeypatch.setenv("SOIL_DRY_PCT", "")
    assert config.load_settings().soil_dry_pct == 20
    monkeypatch.setenv("SOIL_DRY_PCT", "35")
    assert config.load_settings().soil_dry_pct == 35
