"""Tests for storage.py: how records are built, and the progress restore rule.

No database needed. The line-protocol tests use the real InfluxDB client
library (without a server), so they check the exact text sent to InfluxDB.
"""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from influxdb_client import Point, WritePrecision

from app import storage
from app.models import PiHealthIn, PressIn, ReadingIn
from conftest import make_press, utc


def line_protocol(record: dict) -> str:
    """The text the InfluxDB client would send for this record."""
    return Point.from_dict(record, write_precision=WritePrecision.S).to_line_protocol()



# Field types


def test_floats_and_ints_are_cast():
    fields = storage.clean_fields({"humidity_pct": 62, "tvoc_ppb": 120.0})
    assert fields == {"humidity_pct": 62.0, "tvoc_ppb": 120}
    assert isinstance(fields["humidity_pct"], float)
    assert isinstance(fields["tvoc_ppb"], int)


def test_null_fields_are_left_out():
    assert storage.clean_fields({"temperature_c": None, "light_pct": 71.3}) == {"light_pct": 71.3}


def test_unknown_field_is_an_error():
    # Protects against a new field being added without a type.
    with pytest.raises(ValueError):
        storage.clean_fields({"temp": 17.4})


def test_press_line_protocol_has_the_right_types():
    body = make_press("2026-11-20T11:42:05Z")
    body["humidity_pct"] = 62  # a whole number in the JSON
    record = storage.press_record(PressIn(**body), "accepted", 7, 10)
    line = line_protocol(record)

    # In line protocol, ints end with "i" and floats don't.
    assert line.startswith("presses,result=accepted,station_id=deusto-ria-01 ")
    assert "count=1i" in line
    assert "progress_count=7i" in line
    assert "tvoc_ppb=120i" in line
    assert "eco2_ppm=450i" in line
    assert "motion_count_10min=14i" in line
    assert "humidity_pct=62," in line  # float, not "62i"
    assert "temperature_c=17.4" in line
    # Time in seconds (precision S): 2026-11-20T11:42:05Z
    assert line.endswith(" 1795174925")


def test_rejected_press_record():
    record = storage.press_record(PressIn(**make_press("2026-11-20T11:42:05Z")), "daily_cap", 4, 10)
    assert record["measurement"] == "presses"
    assert record["tags"] == {"station_id": "deusto-ria-01", "result": "daily_cap"}
    assert record["fields"]["count"] == 1
    assert record["fields"]["progress_count"] == 4
    assert record["time"] == utc("2026-11-20T11:42:05Z")


ID_A = "3f6c2a9e-8b1d-4e7a-9c55-0d2b7e41a6f3"
ID_B = "9b2e7d14-5c3a-4f08-a1e6-7d9c0b3f52aa"


def test_press_id_is_a_string_field_not_a_tag():
    record = storage.press_record(PressIn(**make_press("2026-11-20T11:42:05Z", ID_A)), "accepted", 1, 10)
    assert record["fields"]["press_id"] == ID_A
    assert isinstance(record["fields"]["press_id"], str)
    assert "press_id" not in record["tags"]

    line = line_protocol(record)
    assert line.startswith("presses,result=accepted,station_id=deusto-ria-01 ")  # tags: no press_id
    assert f'press_id="{ID_A}"' in line  # string field (in quotes)


def test_press_without_press_id_has_no_press_id_field():
    record = storage.press_record(PressIn(**make_press("2026-11-20T11:42:05Z")), "accepted", 1, 10)
    assert "press_id" not in record["fields"]
    assert "press_id" not in line_protocol(record)


def test_press_record_without_sensors():
    # All sensors failed: the press is still stored (count + progress_count).
    press = PressIn(station_id="deusto-ria-01", timestamp="2026-11-20T11:42:05Z")
    assert storage.press_record(press, "accepted", 1, 10)["fields"] == {
        "count": 1, "progress_count": 1, "presses_per_plant": 10
    }


def test_press_record_has_the_round_target_as_int():
    record = storage.press_record(PressIn(**make_press("2026-11-20T11:42:05Z")), "accepted", 7, 10)
    assert record["fields"]["presses_per_plant"] == 10
    assert "presses_per_plant=10i" in line_protocol(record)


def test_empty_reading_gives_no_records():
    reading = ReadingIn(station_id="deusto-ria-01", timestamp="2026-11-20T11:45:00Z", light_pct=None)
    assert storage.reading_records(reading) == []


def test_interval_without_motion_count_gives_no_footfall():
    reading = ReadingIn(station_id="deusto-ria-01", timestamp="2026-11-20T11:45:00Z", interval_s=600)
    assert storage.reading_records(reading) == []



# Progress restore rule. newest = (progress_count, presses_per_plant of its
# round) of the newest press; the current setting is 5 here.


@pytest.mark.parametrize(
    "newest, expected",
    [
        (None, (0, 5)),  # no press stored yet: new round with the current setting
        ((0, 10), (0, 5)),  # count 0: no round started, current setting
        ((7, 10), (7, 10)),  # in the middle of a round: keeps ITS target (10, not 5)
        ((9, 10), (9, 10)),
        ((10, 10), (0, 5)),  # the press that earned a plant: next round, current setting
        ((5, 5), (0, 5)),  # plant of a round with target 5
        ((7, None), (0, 5)),  # old point without the field: current setting (7 >= 5)
        ((3, None), (3, 5)),  # old point, below the current setting
    ],
)
def test_restore_progress(newest, expected):
    assert storage.restore_progress(newest, current_presses_per_plant=5) == expected


def test_progress_is_restored_on_first_use_only(store):
    store.write([storage.press_record(PressIn(**make_press("2026-11-20T11:00:00Z")), "accepted", 2, 10)])
    assert storage.get_progress("deusto-ria-01") == (2, 10)

    # Later changes come from set_progress, not from the database.
    storage.set_progress("deusto-ria-01", 0, 3)
    assert storage.get_progress_count("deusto-ria-01") == 0


def test_restore_uses_newest_press_even_if_rejected(store):
    press = PressIn(**make_press("2026-11-20T11:00:00Z"))
    later = PressIn(**make_press("2026-11-20T11:00:05Z"))
    # Written in the wrong order on purpose: "newest" means newest timestamp.
    store.write([storage.press_record(later, "cooldown", 5, 10), storage.press_record(press, "accepted", 4, 10)])
    assert storage.get_progress_count("deusto-ria-01") == 5


def test_last_accepted_press_id_skips_rejected_presses(store):
    accepted = PressIn(**make_press("2026-11-20T11:00:00Z", ID_A))
    rejected = PressIn(**make_press("2026-11-20T11:00:05Z", ID_B))
    store.write([storage.press_record(accepted, "accepted", 1, 10), storage.press_record(rejected, "cooldown", 1, 10)])
    assert storage.get_last_accepted_press_id("deusto-ria-01") == ID_A


def test_last_accepted_press_id_is_none_without_ids(store):
    store.write([storage.press_record(PressIn(**make_press("2026-11-20T11:00:00Z")), "accepted", 1, 10)])
    assert storage.get_last_accepted_press_id("deusto-ria-01") is None


def test_reads_are_per_station(store):
    other = make_press("2026-11-20T11:00:00Z")
    other["station_id"] = "other-01"
    store.write([storage.press_record(PressIn(**other), "accepted", 6, 10)])

    assert storage.get_last_accepted_time("deusto-ria-01") is None
    assert storage.count_accepted_since("deusto-ria-01", utc("2026-11-20T00:00:00Z")) == 0
    assert storage.get_progress_count("deusto-ria-01") == 0
    assert storage.get_progress_count("other-01") == 6



# Flux query text (InfluxDB OSS has no query parameters, so values go into the text)


def test_flux_string_plain():
    assert storage.flux_string("deusto-ria-01") == '"deusto-ria-01"'


def test_flux_string_escapes_quote_and_backslash():
    # Python 'a"b\c'  ->  Flux "a\"b\\c"
    assert storage.flux_string('a"b\\c') == '"a\\"b\\\\c"'


def test_flux_string_backslash_before_quote():
    # A value ending in \" must not be able to close the string early:
    # \  -> \\   and   "  -> \"   gives  \\\"  (an escaped backslash + an escaped quote)
    assert storage.flux_string('x\\"') == '"x\\\\\\""'


def test_flux_string_escapes_interpolation():
    # In Flux, "${...}" inside a string would insert a value.
    assert storage.flux_string("${r._value}") == '"\\${r._value}"'


def test_flux_time_is_utc_with_z():
    madrid_midnight = datetime(2026, 11, 20, 0, 0, tzinfo=ZoneInfo("Europe/Madrid"))
    assert storage.flux_time(madrid_midnight) == "2026-11-19T23:00:00Z"


def test_flux_time_needs_a_time_zone():
    with pytest.raises(ValueError):
        storage.flux_time(datetime(2026, 11, 20))


ALL_QUERIES = {
    "last_accepted": storage.last_accepted_query("pollinator", "deusto-ria-01"),
    "count_since": storage.count_accepted_since_query(
        "pollinator", "deusto-ria-01", utc("2026-11-19T23:00:00Z")
    ),
    "last_press_id": storage.last_accepted_press_id_query("pollinator", "deusto-ria-01"),
}
# These keep _field (and source) too: they have no `result` tag in the answer either.
FIELD_QUERIES = {
    "newest_progress": storage.newest_progress_query("pollinator", "deusto-ria-01"),
    "newest_accepted_progress": storage.newest_progress_query(
        "pollinator", "deusto-ria-01", "accepted"
    ),
    "newest_settings": storage.newest_settings_query("pollinator", "deusto-ria-01"),
}


@pytest.mark.parametrize("name", sorted(FIELD_QUERIES))
def test_field_queries(name):
    query = FIELD_QUERIES[name]
    assert "params." not in query  # would fail on InfluxDB OSS
    assert 'from(bucket: "pollinator")' in query
    assert 'r.station_id == "deusto-ria-01"' in query
    steps = [line.strip() for line in query.strip().splitlines()]
    # newest row PER FIELD, and never the `result` tag in the answer
    assert steps[-5:-1] == [
        "|> last()",
        '|> group(columns: ["_field"])',
        '|> sort(columns: ["_time"])',
        "|> last()",
    ]
    assert steps[-1].startswith('|> keep(columns: ["_time", "_field", "_value"')
    assert '"result"' not in steps[-1]


def test_newest_progress_query_fields_and_result_filter():
    query = FIELD_QUERIES["newest_progress"]
    assert '(r._field == "progress_count" or r._field == "presses_per_plant")' in query
    assert "r.result" not in query  # any result: rejected presses carry the progress too
    assert 'r.result == "accepted"' in FIELD_QUERIES["newest_accepted_progress"]


def test_newest_settings_query_keeps_source():
    query = FIELD_QUERIES["newest_settings"]
    assert 'r._measurement == "settings"' in query
    assert query.strip().endswith('|> keep(columns: ["_time", "_field", "_value", "source"])')


@pytest.mark.parametrize("name", sorted(ALL_QUERIES))
def test_queries_use_no_params(name):
    query = ALL_QUERIES[name]
    assert "params." not in query  # would fail on InfluxDB OSS
    assert 'from(bucket: "pollinator")' in query
    assert 'r.station_id == "deusto-ria-01"' in query


@pytest.mark.parametrize("name", sorted(ALL_QUERIES))
def test_queries_return_only_time_and_value(name):
    # Our `result` tag must not reach the answer: it clashes with InfluxDB's
    # own `result` column ("duplicated names" warning on every query).
    lines = [line.strip() for line in ALL_QUERIES[name].strip().splitlines()]
    assert lines[-1] == '|> keep(columns: ["_time", "_value"])'  # the LAST step


def test_count_query_starts_at_the_given_time():
    query = ALL_QUERIES["count_since"]
    assert "range(start: 2026-11-19T23:00:00Z, stop: 2100-01-01T00:00:00Z)" in query
    assert 'r.result == "accepted"' in query


def test_strange_station_id_stays_inside_the_string():
    query = storage.last_accepted_query("pollinator", 'x" or r._measurement != "')
    assert 'r.station_id == "x\\" or r._measurement != \\""' in query


def test_pi_status_query():
    query = storage.latest_pi_status_query("pollinator", "deusto-ria-01")
    assert "params." not in query  # would fail on InfluxDB OSS
    assert 'from(bucket: "pollinator")' in query
    assert 'r._measurement == "pi_status"' in query
    assert 'r.station_id == "deusto-ria-01"' in query
    assert "|> last()" in query
    lines = [line.strip() for line in query.strip().splitlines()]
    assert lines[-1] == '|> keep(columns: ["_time", "_field", "_value"])'


def test_latest_pi_status_in_memory(store):
    assert storage.get_latest_pi_status("deusto-ria-01") is None
    for minute, temp in [(0, 52.3), (10, 54.0), (5, 53.1)]:
        storage.save_pi_health(PiHealthIn(
            station_id="deusto-ria-01", timestamp=f"2026-11-20T12:{minute:02d}:00Z",
            cpu_temp_c=temp, cpu_load_1m=0.5, disk_used_pct=24,
        ))
    latest = storage.get_latest_pi_status("deusto-ria-01")
    assert latest == {"time": utc("2026-11-20T12:10:00Z"), "cpu_temp_c": 54.0,
                      "cpu_load_1m": 0.5, "disk_used_pct": 24.0}


def test_last_press_id_query_text():
    query = ALL_QUERIES["last_press_id"]
    assert (
        'filter(fn: (r) => r._measurement == "presses" and r.station_id == "deusto-ria-01"'
        ' and r._field == "press_id" and r.result == "accepted")'
    ) in query
    assert "range(start: 1970-01-01T00:00:00Z, stop: 2100-01-01T00:00:00Z)" in query
    # newest row of all series: last() per series, then one table, then last()
    steps = [line.strip() for line in query.strip().splitlines()]
    assert steps[-5:] == [
        "|> last()",
        "|> group()",
        '|> sort(columns: ["_time"])',
        "|> last()",
        '|> keep(columns: ["_time", "_value"])',
    ]
