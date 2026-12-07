"""Unit tests for the offline buffer (#83): device/offline_buffer.py.

Pure logic + a temp file, no hardware: runs on the laptop. From the repo folder:
    python -m pytest device/unit_tests
"""

from offline_buffer import COLUMNS, OfflineBuffer

PRESS = {
    "station_id": "deusto-ria-01", "timestamp": "2026-12-04T10:00:01Z",
    "press_id": "3f6c2a9e-1111-4c1e-9d2a-000000000001",
    "temperature_c": 14.2, "humidity_pct": 71.0, "light_pct": None,
    "pressure_hpa": 1013.4, "soil_moisture_pct": 38.5,
    "tvoc_ppb": 12, "eco2_ppm": 410, "motion_count_10min": 3,
}
READING = {
    "station_id": "deusto-ria-01", "timestamp": "2026-12-04T10:00:05Z",
    "light_pct": 45.0, "motion_count": 2, "interval_s": 600,
}


def new_buffer(tmp_path, max_rows=100):
    buffer = OfflineBuffer(tmp_path / "data" / "offline_buffer.csv", max_rows)
    buffer.load()
    return buffer


def without_none(body):
    return {k: v for k, v in body.items() if v is not None}


def test_load_creates_folder_and_file(tmp_path):
    buffer = new_buffer(tmp_path)
    assert len(buffer) == 0
    assert buffer.path.read_text(encoding="utf-8").strip() == ",".join(COLUMNS)


def test_messages_survive_a_restart_in_order(tmp_path):
    buffer = new_buffer(tmp_path)
    buffer.add("/presses", PRESS)
    buffer.add("/readings", READING)

    after_restart = new_buffer(tmp_path)
    assert len(after_restart) == 2
    path, body = after_restart.first()
    assert path == "/presses"
    # same values, original timestamp; the null field is left out (= null for the back end)
    assert body == without_none(PRESS)
    assert isinstance(body["tvoc_ppb"], int) and isinstance(body["temperature_c"], float)
    after_restart.remove_first(after_restart.first())
    assert after_restart.first() == ("/readings", READING)


def test_reading_gets_no_press_fields(tmp_path):
    buffer = new_buffer(tmp_path)
    buffer.add("/readings", READING)
    _, body = new_buffer(tmp_path).first()
    assert "press_id" not in body and "motion_count_10min" not in body


def test_removed_message_is_gone_after_restart(tmp_path):
    buffer = new_buffer(tmp_path)
    buffer.add("/presses", PRESS)
    buffer.add("/readings", READING)
    buffer.remove_first(buffer.first())
    assert new_buffer(tmp_path).first() == ("/readings", READING)
    assert not (tmp_path / "data" / "offline_buffer.csv.tmp").exists()


def test_remove_only_the_item_that_was_sent(tmp_path):
    buffer = new_buffer(tmp_path, max_rows=1)
    buffer.add("/presses", PRESS)
    sending = buffer.first()
    assert buffer.add("/readings", READING) is True   # full: oldest dropped
    buffer.remove_first(sending)                       # already dropped: nothing happens
    assert buffer.first() == ("/readings", READING)


def test_full_buffer_drops_the_oldest_in_the_file_too(tmp_path):
    buffer = new_buffer(tmp_path, max_rows=2)
    for second in range(3):
        buffer.add("/readings", dict(READING, timestamp=f"2026-12-04T10:00:0{second}Z"))
    after_restart = new_buffer(tmp_path, max_rows=2)
    assert len(after_restart) == 2
    assert after_restart.first()[1]["timestamp"] == "2026-12-04T10:00:01Z"


def test_cut_off_last_line_is_skipped_and_repaired(tmp_path):
    buffer = new_buffer(tmp_path)
    buffer.add("/presses", PRESS)
    # power cut while the next row was written: half a line, no newline
    with open(buffer.path, "a", encoding="utf-8") as f:
        f.write("2026-12-04T10:00:09Z,press,deusto-ria-01")

    after_restart = new_buffer(tmp_path)
    assert len(after_restart) == 1
    after_restart.add("/readings", READING)          # must start on its own line
    assert len(new_buffer(tmp_path)) == 2


def test_broken_rows_are_skipped(tmp_path):
    path = tmp_path / "data" / "offline_buffer.csv"
    path.parent.mkdir()
    good = "2026-12-04T10:00:05Z,reading,deusto-ria-01" + "," * (len(COLUMNS) - 3)
    path.write_text(
        ",".join(COLUMNS) + "\n"
        + good + "\n"
        + good.replace("2026-12-04T10:00:05Z", "yesterday") + "\n"   # bad timestamp
        + good.replace("reading", "unknown") + "\n",                 # bad kind
        encoding="utf-8",
    )
    buffer = OfflineBuffer(path, 100)
    assert buffer.load() == 1


def test_older_file_without_a_new_column_still_loads(tmp_path):
    path = tmp_path / "offline_buffer.csv"
    path.write_text("timestamp,kind,station_id,light_pct\n"
                    "2026-12-04T10:00:05Z,reading,deusto-ria-01,45.0\n", encoding="utf-8")
    buffer = OfflineBuffer(path, 100)
    assert buffer.load() == 1
    assert buffer.first()[1] == {"station_id": "deusto-ria-01",
                                 "timestamp": "2026-12-04T10:00:05Z", "light_pct": 45.0}
    # the file now has the current header
    assert path.read_text(encoding="utf-8").splitlines()[0] == ",".join(COLUMNS)


def test_full_buffer_drops_a_reading_before_a_press(tmp_path):
    buffer = new_buffer(tmp_path, max_rows=2)
    buffer.add("/presses", PRESS)
    buffer.add("/readings", READING)
    assert buffer.add("/readings", dict(READING, timestamp="2026-12-04T10:00:09Z")) is True
    after_restart = new_buffer(tmp_path, max_rows=2)
    assert after_restart.first()[0] == "/presses"      # the press is kept
    assert len(after_restart) == 2