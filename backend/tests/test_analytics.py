"""Tests for analytics.py (#44): the statistics of GET /report, with hand-made rows.

No database and no app needed: build_report only gets lists of rows (UTC
times, as storage.get_report_rows returns them).

Madrid is UTC+1 in winter and UTC+2 in summer: 16:00Z in December is 17:00 local.
"""

from datetime import date

from app import analytics, storage
from conftest import utc


def presses(*rows):
    """presses_hourly rows from (UTC time text, count) pairs."""
    return [{"time": utc(t), "value": n} for t, n in rows]


def footfall(*rows):
    return [{"time": utc(t), "value": n} for t, n in rows]


def report(now, range_name="30d", presses_hourly=(), environment=(), footfall_rows=(), rewards=()):
    return analytics.build_report(
        range_name,
        utc(now),
        presses_hourly=list(presses_hourly),
        environment_daily=list(environment),
        footfall_daily=list(footfall_rows),
        rewards_daily=list(rewards),
    )


def day_entry(body, day: str) -> dict:
    return next(d for d in body["daily"] if d["date"] == date.fromisoformat(day))


# The report window


def test_window_is_the_last_local_days_today_included():
    # 1 Dec 13:00 local. 7 days: 25 Nov to 1 Dec. Start = local midnight 25 Nov.
    from_date, to_date, start = analytics.report_window(utc("2026-12-01T12:00:00Z"), 7)
    assert (from_date, to_date) == (date(2026, 11, 25), date(2026, 12, 1))
    assert start == utc("2026-11-24T23:00:00Z")  # winter, UTC+1


def test_window_start_in_summer_time():
    _, _, start = analytics.report_window(utc("2026-07-10T12:00:00Z"), 7)
    assert start == utc("2026-07-03T22:00:00Z")  # summer, UTC+2


def test_window_uses_the_local_date_just_after_midnight():
    # 23:30Z on 1 Dec is already 00:30 on 2 Dec in Madrid.
    _, to_date, _ = analytics.report_window(utc("2026-12-01T23:30:00Z"), 7)
    assert to_date == date(2026, 12, 2)


def test_24h_window_is_today_only():
    # #114: "24h" = 1 local day: from = to = today, start = local midnight.
    assert analytics.REPORT_RANGES["24h"] == 1
    from_date, to_date, start = analytics.report_window(utc("2026-12-01T12:00:00Z"), 1)
    assert from_date == to_date == date(2026, 12, 1)
    assert start == utc("2026-11-30T23:00:00Z")


def test_24h_window_just_after_local_midnight():
    # 23:30Z on 1 Dec is 00:30 on 2 Dec in Madrid: today is already 2 Dec.
    from_date, to_date, start = analytics.report_window(utc("2026-12-01T23:30:00Z"), 1)
    assert from_date == to_date == date(2026, 12, 2)
    assert start == utc("2026-12-01T23:00:00Z")


def test_24h_window_at_the_summer_time_changes():
    # Sun 29 Mar 2026: clocks go 02:00 CET -> 03:00 CEST. Midnight was still CET.
    from_date, to_date, start = analytics.report_window(utc("2026-03-29T12:00:00Z"), 1)
    assert from_date == to_date == date(2026, 3, 29)
    assert start == utc("2026-03-28T23:00:00Z")
    # The day after: 00:30 CEST on 30 Mar, midnight is UTC+2 now.
    from_date, _, start = analytics.report_window(utc("2026-03-29T22:30:00Z"), 1)
    assert from_date == date(2026, 3, 30)
    assert start == utc("2026-03-29T22:00:00Z")
    # Sun 25 Oct 2026: 03:00 CEST -> 02:00 CET. Midnight was still CEST.
    from_date, _, start = analytics.report_window(utc("2026-10-25T12:00:00Z"), 1)
    assert from_date == date(2026, 10, 25)
    assert start == utc("2026-10-24T22:00:00Z")


def test_environment_fields_match_storage():
    assert analytics.ENVIRONMENT_FIELDS == storage.ENVIRONMENT_FIELDS


# Empty data


def test_empty_data_gives_zeros_and_nulls():
    body = report("2026-12-01T12:00:00Z")
    assert body["first_day"] is None
    assert body["days_counted"] == 0
    assert body["presses"] == {
        "total": 0, "average_per_day": None, "median_per_day": None, "best_day": None
    }
    assert len(body["by_hour"]) == 24
    assert all(h["median"] is None and h["average"] is None for h in body["by_hour"])
    assert body["daily"] == [] and body["weekly"] == []
    assert set(body["environment_averages"].values()) == {None}
    assert body["plants"] == {"total_target": 0, "total_manual": 0}


# Per hour: "median presses per hour"


def test_by_hour_fills_missing_hours_with_zero():
    # Now: Thu 3 Dec 21:00 local. Presses at 17:00 local on 1 Dec (2) and 3 Dec (4),
    # none on 2 Dec. Days counted: 1, 2, 3 Dec.
    body = report(
        "2026-12-03T20:00:00Z",
        presses_hourly=presses(("2026-12-01T16:00:00Z", 2), ("2026-12-03T16:00:00Z", 4)),
    )
    hour_17 = body["by_hour"][17]
    assert hour_17 == {"hour": 17, "median": 2, "average": 2.0}  # [2, 0, 4]
    assert body["by_hour"][9] == {"hour": 9, "median": 0, "average": 0.0}  # [0, 0, 0]


def test_by_hour_leaves_out_hours_that_have_not_started_today():
    # Now 21:00 local on 3 Dec: 22:00 today has not happened yet, so hour 22
    # only uses 1 and 2 Dec. A press at 22:00 on 2 Dec -> [0, 3] -> 1.5.
    body = report(
        "2026-12-03T20:00:00Z",
        presses_hourly=presses(("2026-12-01T10:00:00Z", 1), ("2026-12-02T21:00:00Z", 3)),
    )
    assert body["by_hour"][22] == {"hour": 22, "median": 1.5, "average": 1.5}


def test_rounding_to_one_decimal():
    # Hour 11 local over 3 days: [1, 0, 0] -> average 0.333... -> 0.3
    body = report("2026-12-03T20:00:00Z", presses_hourly=presses(("2026-12-01T10:00:00Z", 1)))
    assert body["by_hour"][11]["average"] == 0.3


# Per day


def test_days_start_at_the_first_day_with_data():
    # 7d range on 3 Dec = 27 Nov to 3 Dec, but data only from 2 Dec: an empty
    # week before the station started must not pull the average down.
    body = report(
        "2026-12-03T20:00:00Z",
        "7d",
        presses_hourly=presses(("2026-12-02T10:00:00Z", 4), ("2026-12-03T10:00:00Z", 2)),
    )
    assert (body["from"], body["to"]) == (date(2026, 11, 27), date(2026, 12, 3))
    assert body["first_day"] == date(2026, 12, 2)
    assert body["days_counted"] == 2
    assert body["presses"]["average_per_day"] == 3.0  # not 6 / 7


def test_first_day_can_come_from_any_measurement():
    # Footfall on 1 Dec, the first press only on 3 Dec: 1 Dec counts, with 0 presses.
    body = report(
        "2026-12-03T20:00:00Z",
        presses_hourly=presses(("2026-12-03T10:00:00Z", 6)),
        footfall_rows=footfall(("2026-11-30T23:00:00Z", 20)),  # local midnight 1 Dec
    )
    assert body["first_day"] == date(2026, 12, 1)
    assert [d["presses"] for d in body["daily"]] == [0, 0, 6]
    assert body["presses"]["median_per_day"] == 0  # [0, 0, 6]
    assert body["presses"]["average_per_day"] == 2.0


def test_best_day_is_the_earliest_on_a_tie():
    body = report(
        "2026-12-03T20:00:00Z",
        presses_hourly=presses(
            ("2026-12-01T10:00:00Z", 1),
            ("2026-12-02T10:00:00Z", 5),
            ("2026-12-03T10:00:00Z", 5),
        ),
    )
    assert body["presses"]["best_day"] == {"date": date(2026, 12, 2), "count": 5}
    assert body["presses"]["total"] == 11


def test_daily_sums_the_hours_of_a_day():
    body = report(
        "2026-12-03T20:00:00Z",
        presses_hourly=presses(("2026-12-02T08:00:00Z", 2), ("2026-12-02T15:00:00Z", 3)),
    )
    assert day_entry(body, "2026-12-02")["presses"] == 5


def test_presses_per_100_passersby():
    body = report(
        "2026-12-03T20:00:00Z",
        presses_hourly=presses(("2026-12-02T10:00:00Z", 3), ("2026-12-03T10:00:00Z", 3)),
        footfall_rows=footfall(("2026-12-02T23:00:00Z", 12)),  # local midnight 3 Dec
    )
    assert day_entry(body, "2026-12-02")["passersby"] == 0
    assert day_entry(body, "2026-12-02")["presses_per_100_passersby"] is None  # not a division by 0
    assert day_entry(body, "2026-12-03")["presses_per_100_passersby"] == 25.0


def test_missing_sensor_data_is_null_not_zero():
    environment = [
        {"time": utc("2026-12-01T23:00:00Z"), "field": "temperature_c", "value": 10.0},  # 2 Dec
        {"time": utc("2026-12-02T23:00:00Z"), "field": "temperature_c", "value": 21.0},  # 3 Dec
        {"time": utc("2026-12-02T23:00:00Z"), "field": "humidity_pct", "value": 60.04},
    ]
    body = report("2026-12-03T20:00:00Z", environment=environment)
    assert day_entry(body, "2026-12-02")["humidity_pct"] is None
    assert day_entry(body, "2026-12-03")["humidity_pct"] == 60.0
    averages = body["environment_averages"]
    assert averages["temperature_c"] == 15.5  # average of the daily averages
    assert averages["humidity_pct"] == 60.0  # only the day that has it
    assert averages["tvoc_ppb"] is None  # never measured: null, not 0


def test_plants_per_day_by_trigger():
    rewards = [
        {"time": utc("2026-12-01T23:00:00Z"), "trigger": "target", "value": 2},
        {"time": utc("2026-12-01T23:00:00Z"), "trigger": "manual", "value": 1},
        {"time": utc("2026-12-02T23:00:00Z"), "trigger": "target", "value": 1},
    ]
    body = report("2026-12-03T20:00:00Z", rewards=rewards)
    day = day_entry(body, "2026-12-02")
    assert (day["plants_target"], day["plants_manual"]) == (2, 1)
    assert body["plants"] == {"total_target": 3, "total_manual": 1}


def test_rows_outside_the_range_are_ignored():
    # 7d on 3 Dec = 27 Nov to 3 Dec. 26 Nov is too old; 00:10 on 4 Dec (a
    # timestamp slightly ahead of the clock) is after today.
    body = report(
        "2026-12-03T22:55:00Z",  # 23:55 local
        "7d",
        presses_hourly=presses(
            ("2026-11-26T10:00:00Z", 9),
            ("2026-12-02T10:00:00Z", 1),
            ("2026-12-03T23:00:00Z", 9),  # 00:00 local on 4 Dec
        ),
    )
    assert body["presses"]["total"] == 1


# Summer-time change (last Sunday of October: 25 Oct 2026, 03:00 CEST -> 02:00 CET)


def test_day_at_the_summer_time_change_gets_the_right_local_date():
    body = report(
        "2026-10-27T12:00:00Z",
        presses_hourly=presses(
            ("2026-10-24T22:00:00Z", 1),  # 00:00 CEST on 25 Oct
            ("2026-10-25T00:00:00Z", 1),  # 02:00 CEST
            ("2026-10-25T01:00:00Z", 1),  # 02:00 CET: the same clock hour again
            ("2026-10-25T22:00:00Z", 1),  # 23:00 CET on 25 Oct (with UTC+2 it would be 26 Oct)
            ("2026-10-25T23:00:00Z", 5),  # 00:00 CET on 26 Oct
        ),
        footfall_rows=footfall(("2026-10-25T23:00:00Z", 7)),  # local midnight of 26 Oct
    )
    assert body["first_day"] == date(2026, 10, 25)
    assert day_entry(body, "2026-10-25")["presses"] == 4
    assert day_entry(body, "2026-10-26")["presses"] == 5
    assert day_entry(body, "2026-10-26")["passersby"] == 7
    # 02:00 happened twice on 25 Oct: both hours count for clock hour 2. [2, 0, 0]
    assert body["by_hour"][2]["average"] == 0.7
    assert body["by_hour"][0]["average"] == 2.0  # [1, 5, 0]
    # 23:00 on 27 Oct has not started yet (now 13:00 local): [1, 0].
    assert body["by_hour"][23]["average"] == 0.5


# Weeks


def test_weeks_partial_weeks_and_change():
    # Now: Wed 9 Dec. Data from Sat 28 Nov (passers-by only, 0 presses).
    # Week of 23 Nov: 28-29 Nov (partial), 0 presses.
    # Week of 30 Nov: full, 10 presses -> change null (the week before is partial).
    # Week of 7 Dec:  7-9 Dec (partial, this week), 5 presses -> change null.
    body = report(
        "2026-12-09T12:00:00Z",
        presses_hourly=presses(("2026-12-01T10:00:00Z", 10), ("2026-12-08T10:00:00Z", 5)),
        footfall_rows=footfall(("2026-11-27T23:00:00Z", 5)),  # local midnight 28 Nov
        rewards=[
            {"time": utc("2026-12-07T23:00:00Z"), "trigger": "target", "value": 1},
            {"time": utc("2026-12-07T23:00:00Z"), "trigger": "manual", "value": 1},
        ],
    )
    assert body["weekly"] == [
        {"week_start": date(2026, 11, 23), "days": 2, "partial": True,
         "presses": 0, "passersby": 5, "plants_target": 0, "plants_manual": 0,
         "change_pct": None},
        {"week_start": date(2026, 11, 30), "days": 7, "partial": False,
         "presses": 10, "passersby": 0, "plants_target": 0, "plants_manual": 0,
         "change_pct": None},
        {"week_start": date(2026, 12, 7), "days": 3, "partial": True,
         "presses": 5, "passersby": 0, "plants_target": 1, "plants_manual": 1,
         "change_pct": None},
    ]


def test_week_change_between_two_full_weeks():
    # Now: Sun 13 Dec. Weeks of 30 Nov and 7 Dec are both full: 10 -> 15 = +50 %.
    body = report(
        "2026-12-13T12:00:00Z",
        presses_hourly=presses(("2026-11-30T10:00:00Z", 10), ("2026-12-07T10:00:00Z", 15)),
    )
    assert [w["partial"] for w in body["weekly"]] == [False, False]
    assert [w["change_pct"] for w in body["weekly"]] == [None, 50.0]


def test_week_change_is_null_when_this_week_is_partial():
    # Now: Wed 9 Dec. Weeks of 23 Nov and 30 Nov are full (4 -> 6 = +50 %),
    # the week of 7 Dec is partial (this week): no change, even with more presses.
    body = report(
        "2026-12-09T12:00:00Z",
        presses_hourly=presses(
            ("2026-11-23T10:00:00Z", 4),
            ("2026-11-30T10:00:00Z", 6),
            ("2026-12-08T10:00:00Z", 9),
        ),
    )
    assert [w["partial"] for w in body["weekly"]] == [False, False, True]
    assert [w["change_pct"] for w in body["weekly"]] == [None, 50.0, None]


def test_week_change_is_null_when_the_week_before_is_partial():
    # Now: Sun 6 Dec. Data from Wed 25 Nov: the week of 23 Nov is partial,
    # the week of 30 Nov is full. 4 -> 6 is not compared.
    body = report(
        "2026-12-06T12:00:00Z",
        presses_hourly=presses(("2026-11-25T10:00:00Z", 4), ("2026-12-01T10:00:00Z", 6)),
    )
    assert [w["partial"] for w in body["weekly"]] == [True, False]
    assert [w["change_pct"] for w in body["weekly"]] == [None, None]


def test_weekly_plants_target_and_manual_are_counted_separately():
    # A manual unlock is not a plant earned by presses (#113): two fields, not one sum.
    rewards = [
        {"time": utc("2026-11-30T23:00:00Z"), "trigger": "target", "value": 2},  # 1 Dec
        {"time": utc("2026-12-01T23:00:00Z"), "trigger": "target", "value": 1},  # 2 Dec
        {"time": utc("2026-12-01T23:00:00Z"), "trigger": "manual", "value": 3},  # 2 Dec
    ]
    body = report("2026-12-03T20:00:00Z", rewards=rewards)
    week = body["weekly"][0]
    assert (week["plants_target"], week["plants_manual"]) == (3, 3)
    assert "plants" not in week


# range=24h: today only (#114)


def test_24h_report_counts_only_today():
    # Now Thu 3 Dec 21:00 local. Presses yesterday are left out; today 09:00 (2)
    # and 17:00 (3) local. One counted day, one partial week.
    body = report(
        "2026-12-03T20:00:00Z",
        "24h",
        presses_hourly=presses(
            ("2026-12-02T10:00:00Z", 9),  # yesterday
            ("2026-12-03T08:00:00Z", 2),
            ("2026-12-03T16:00:00Z", 3),
        ),
        footfall_rows=footfall(("2026-12-02T23:00:00Z", 40)),  # local midnight of 3 Dec
    )
    assert body["range"] == "24h"
    assert body["from"] == body["to"] == body["first_day"] == date(2026, 12, 3)
    assert body["days_counted"] == 1
    assert body["presses"] == {
        "total": 5,
        "average_per_day": 5.0,
        "median_per_day": 5,
        "best_day": {"date": date(2026, 12, 3), "count": 5},
    }
    assert [d["passersby"] for d in body["daily"]] == [40]
    # one day: median = average = the presses in that hour today
    assert body["by_hour"][9] == {"hour": 9, "median": 2, "average": 2.0}
    assert body["by_hour"][17] == {"hour": 17, "median": 3, "average": 3.0}
    assert body["by_hour"][10] == {"hour": 10, "median": 0, "average": 0.0}
    assert body["by_hour"][22] == {"hour": 22, "median": None, "average": None}  # not yet
    assert [(w["week_start"], w["days"], w["partial"], w["change_pct"]) for w in body["weekly"]] == [
        (date(2026, 11, 30), 1, True, None)
    ]


def test_24h_report_right_after_local_midnight():
    # 00:30 local on 2 Dec: the presses of 1 Dec (23:00 local) are yesterday.
    body = report(
        "2026-12-01T23:30:00Z",
        "24h",
        presses_hourly=presses(("2026-12-01T22:00:00Z", 4), ("2026-12-01T23:00:00Z", 1)),
    )
    assert body["from"] == body["to"] == date(2026, 12, 2)
    assert body["presses"]["total"] == 1
    assert body["by_hour"][0] == {"hour": 0, "median": 1, "average": 1.0}
    assert body["by_hour"][1]["median"] is None  # 01:00 has not started yet


def test_24h_report_on_the_day_the_clock_goes_back():
    # Sun 25 Oct 2026, now 12:00 CET. 02:00 happened twice: both count for hour 2.
    body = report(
        "2026-10-25T11:00:00Z",
        "24h",
        presses_hourly=presses(
            ("2026-10-24T21:00:00Z", 7),  # 23:00 CEST on 24 Oct: yesterday
            ("2026-10-24T22:00:00Z", 1),  # 00:00 CEST on 25 Oct
            ("2026-10-25T00:00:00Z", 1),  # 02:00 CEST
            ("2026-10-25T01:00:00Z", 1),  # 02:00 CET
        ),
    )
    assert body["from"] == body["to"] == date(2026, 10, 25)
    assert body["presses"]["total"] == 3
    assert body["by_hour"][2] == {"hour": 2, "median": 2, "average": 2.0}
