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


def test_weather_defaults(monkeypatch):
    for name in ("WEATHER_LAT", "WEATHER_LON", "WEATHER_REFRESH_SECONDS", "WEATHER_ENABLED"):
        monkeypatch.setenv(name, "")
    loaded = config.load_settings()
    assert (loaded.weather_lat, loaded.weather_lon) == (43.2710, -2.9455)  # station in stations.geojson
    assert loaded.weather_refresh_seconds == 900
    assert loaded.weather_enabled is True


def test_weather_from_env(monkeypatch):
    monkeypatch.setenv("WEATHER_LAT", "43.2627")
    monkeypatch.setenv("WEATHER_LON", "-2.9253")
    monkeypatch.setenv("WEATHER_REFRESH_SECONDS", "10")  # too small: at least 60
    monkeypatch.setenv("WEATHER_ENABLED", "False")
    loaded = config.load_settings()
    assert (loaded.weather_lat, loaded.weather_lon) == (43.2627, -2.9253)
    assert loaded.weather_refresh_seconds == 60
    assert loaded.weather_enabled is False


def test_weather_enabled_typo_is_an_error(monkeypatch):
    import pytest

    monkeypatch.setenv("WEATHER_ENABLED", "flase")
    with pytest.raises(ValueError, match="WEATHER_ENABLED"):
        config.load_settings()
