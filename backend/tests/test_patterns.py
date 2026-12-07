from datetime import datetime, timezone
from app import patterns


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def test_hour_is_local_time():
    # December: Madrid is UTC+1, so 10:30 UTC is 11:30 local
    rows = patterns.count_by_hour([utc(2026, 12, 4, 10, 30)])
    assert len(rows) == 24
    assert rows[11]["count"] == 1 and rows[10]["count"] == 0


def test_day_changes_at_local_midnight():
    # 23:30 UTC is already 00:30 on the next day in Madrid
    assert patterns.count_by_day([utc(2026, 12, 4, 23, 30)]) == [
        {"date": "2026-12-05", "count": 1}
    ]


def test_bin_shares():
    rows = patterns.bin_shares([17.1, 17.5, 19.0], [17.0, 17.9, 18.5, 19.5], 2)
    assert rows[0] == {"bin": "16-18", "presses_pct": 66.7, "time_pct": 50.0}
    assert rows[1]["bin"] == "18-20"


def test_bin_shares_ignores_none_and_empty():
    assert patterns.bin_shares([None], [], 2) == []


def test_presses_per_100():
    assert patterns.presses_per_100(10, 200) == 5.0
    assert patterns.presses_per_100(10, 0) is None