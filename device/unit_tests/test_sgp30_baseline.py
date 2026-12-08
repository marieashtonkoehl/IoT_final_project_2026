"""Unit tests for the SGP30 baseline and humidity compensation (#86):
device/sgp30_baseline.py and the helpers in device/sensors.py.

No sensor needed: runs on the laptop. From the repo folder:
    python -m pytest device/unit_tests
"""

import json

import sensors
from sgp30_baseline import (FIRST_SAVE_NEW, MAX_AGE, SAVE_EVERY, SaveSchedule,
                            load_baseline, save_baseline)

NOW = 1_800_000_000.0     # some fixed time (seconds since 1970)


# Baseline file

def test_save_and_load(tmp_path):
    path = tmp_path / "data" / "sgp30_baseline.json"
    save_baseline(path, 0x8A5C, 0x8D2B, now=NOW)
    assert load_baseline(path, now=NOW + 3600) == (0x8A5C, 0x8D2B)
    assert not (tmp_path / "data" / "sgp30_baseline.json.tmp").exists()


def test_no_file_means_no_baseline(tmp_path):
    assert load_baseline(tmp_path / "missing.json", now=NOW) is None


def test_baseline_older_than_7_days_is_not_used(tmp_path):
    path = tmp_path / "sgp30_baseline.json"
    save_baseline(path, 0x8A5C, 0x8D2B, now=NOW)
    assert load_baseline(path, now=NOW + MAX_AGE - 60) is not None
    assert load_baseline(path, now=NOW + MAX_AGE + 60) is None


def test_broken_file_is_not_used(tmp_path):
    path = tmp_path / "sgp30_baseline.json"
    path.write_text("{half a fil", encoding="utf-8")
    assert load_baseline(path, now=NOW) is None
    path.write_text(json.dumps({"eco2_base": 0, "tvoc_base": 5, "saved_at": NOW}),
                    encoding="utf-8")
    assert load_baseline(path, now=NOW) is None      # 0 is not a possible baseline


# When to save

def test_learned_from_zero_first_save_after_12_h_then_hourly():
    schedule = SaveSchedule(restored=False, started=0)
    assert not schedule.due(SAVE_EVERY)              # not after 1 h
    assert not schedule.due(FIRST_SAVE_NEW - 1)
    assert schedule.due(FIRST_SAVE_NEW)              # after 12 h
    schedule.saved(FIRST_SAVE_NEW)
    assert not schedule.due(FIRST_SAVE_NEW + SAVE_EVERY - 1)
    assert schedule.due(FIRST_SAVE_NEW + SAVE_EVERY)


def test_first_save_can_be_earlier():
    # SGP30_FIRST_SAVE_MINUTES=60 in .env
    schedule = SaveSchedule(restored=False, started=0, first_save=3600)
    assert not schedule.due(3599)
    assert schedule.due(3600)
    

def test_restored_baseline_saved_after_1_h():
    schedule = SaveSchedule(restored=True, started=0)
    assert not schedule.due(SAVE_EVERY - 1)
    assert schedule.due(SAVE_EVERY)


# Humidity compensation (sensors.py)

def test_absolute_humidity():
    # 25 C and 50 % relative humidity are about 11.5 g/m3
    assert abs(sensors.absolute_humidity(25.0, 50.0) - 11.5) < 0.1
    assert sensors.absolute_humidity(20.0, 0.0) == 0.0


def test_humidity_word_format():
    assert sensors.humidity_word(11.5) == 0x0B80     # 11 before the point, .5 = 0x80
    assert sensors.humidity_word(0.0) == 1           # never 0: that would turn it off
    assert sensors.humidity_word(1000.0) == 0xFFFF   # capped


def test_words_with_crc():
    # Example from the SGP30 datasheet: CRC of 0xBEEF is 0x92
    assert sensors._words_with_crc([0xBEEF]) == [0xBE, 0xEF, 0x92]