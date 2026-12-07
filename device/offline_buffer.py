"""Offline buffer: presses and readings wait in a CSV file on the Pi (#83).

If the back end can't be reached, the device script must not lose button
presses or sensor readings. Every message is first written to this file and
only removed after the back end has answered. So the waiting messages are
still there after the script or the Pi restarts, and are sent later with
their original timestamp, oldest first.

How the file is written (so a power cut can't break it):
- adding a message: append one row, then flush + fsync
- removing a message: write the whole buffer to a temp file, then
  os.replace() it over the old file (all at once or not at all)
- at start (load): rows that can't be read (e.g. half written during a
  power cut) are skipped, then the file is written again cleanly

One row per message. Columns: timestamp (ISO 8601 UTC, the time of the press
or reading), kind (press / reading), then station_id, press_id and the
sensor values. An empty cell = null (the back end treats null and a missing
field the same way).

No hardware here, so it can be tested on the laptop (device/unit_tests).
The class is not thread-safe on its own: the caller (ApiSender in
station.py) holds its lock around every call.
"""

import csv
import logging
import os
from collections import deque
from datetime import datetime
from pathlib import Path

log = logging.getLogger("station")

# kind in the file <-> REST path
KIND_TO_PATH = {"press": "/presses", "reading": "/readings"}
PATH_TO_KIND = {path: kind for kind, path in KIND_TO_PATH.items()}

TEXT_FIELDS = ("station_id", "press_id")
FLOAT_FIELDS = ("temperature_c", "humidity_pct", "light_pct", "pressure_hpa",
                "soil_moisture_pct")
INT_FIELDS = ("tvoc_ppb", "eco2_ppm", "motion_count_10min", "motion_count",
              "interval_s")
COLUMNS = ["timestamp", "kind", *TEXT_FIELDS, *FLOAT_FIELDS, *INT_FIELDS]

TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def to_row(path, body):
    """(REST path, JSON body) -> one CSV row (dict). None becomes ''."""
    row = {"kind": PATH_TO_KIND[path]}
    for key, value in body.items():
        row[key] = "" if value is None else value
    return row


def from_row(row):
    """One CSV row -> (REST path, JSON body). ValueError if the row is broken.

    Empty cells are left out of the body: the back end reads a missing
    field as null, and a reading must not get press-only fields.
    """
    # A row with fewer cells than the header (cut off) has None values,
    # one with more cells has a None key.
    if None in row or any(value is None for value in row.values()):
        raise ValueError("wrong number of cells")
    datetime.strptime(row["timestamp"], TIMESTAMP_FORMAT)   # ValueError if broken
    if row["kind"] not in KIND_TO_PATH:
        raise ValueError(f"unknown kind {row['kind']!r}")
    if not row.get("station_id"):
        raise ValueError("no station_id")

    body = {"station_id": row["station_id"], "timestamp": row["timestamp"]}
    for key in COLUMNS[2:]:
        value = row.get(key, "")       # column missing in an older file = empty
        if key == "station_id" or value == "":
            continue
        if key in FLOAT_FIELDS:
            body[key] = float(value)
        elif key in INT_FIELDS:
            body[key] = int(value)
        else:
            body[key] = value
    return KIND_TO_PATH[row["kind"]], body


class OfflineBuffer:
    """Messages waiting to be sent, in memory AND in a CSV file.

    The memory copy is what the sender works with; the file is the copy that
    survives a restart. Both always hold the same messages, in the same order.
    """

    def __init__(self, path, max_rows):
        self.path = Path(path)
        self.max_rows = max_rows
        self._rows = deque()           # (path, body), oldest first
        self._file_ok = True           # False after a write error (logged once)
        self._unknown = set()          # body keys without a column (logged once)

    def __len__(self):
        return len(self._rows)

    def load(self):
        """Read the waiting messages from the file. Returns how many.

        Creates the file (and its folder) if it is missing. Rows that can't
        be read are skipped with a warning.
        """
        self._rows.clear()
        skipped = 0
        if self.path.exists():
            try:
                with open(self.path, newline="", encoding="utf-8") as f:
                    for row in csv.DictReader(f):
                        try:
                            self._rows.append(from_row(row))
                        except (ValueError, KeyError):
                            skipped += 1
            except csv.Error as err:   # e.g. a cut-off last line: keep what was read
                skipped += 1
                log.warning("Offline buffer: stopped reading %s (%s).", self.path, err)
            except OSError as err:
                log.error("Offline buffer: can't read %s (%s). Starting empty.", self.path, err)
        if skipped:
            log.warning("Offline buffer: skipped %d broken row(s) in %s.", skipped, self.path)
        while len(self._rows) > self.max_rows:
            self._rows.popleft()
        # Always write it again: creates a missing file, removes broken rows
        # and a cut-off last line, updates an old header.
        self._rewrite()
        return len(self._rows)

    def first(self):
        """The oldest waiting message (path, body), or None."""
        return self._rows[0] if self._rows else None

    def add(self, path, body):
        """Keep a new message. Returns True if the oldest one had to be dropped."""
        item = (path, body)
        unknown = set(body) - set(COLUMNS) - self._unknown
        if unknown:
            self._unknown |= unknown
            log.warning("Offline buffer: no column for %s, it is sent but not saved "
                        "in the file (add it to COLUMNS in offline_buffer.py).",
                        ", ".join(sorted(unknown)))
        if len(self._rows) >= self.max_rows:
            self._drop_oldest()
            self._rows.append(item)
            self._rewrite()             # the dropped row must leave the file too
            return True
        self._rows.append(item)
        if self.path.exists() and self._file_ok:
            self._append(item)
        else:      # file deleted while running, or the last write failed: write it all
            self._rewrite()
        return False

    def _drop_oldest(self):
        """Buffer full: drop the oldest reading. A press is only dropped
        when no reading is left to drop."""
        for i, (path, _) in enumerate(self._rows):
            if path == "/readings":
                del self._rows[i]
                return
        self._rows.popleft()

    def remove_first(self, item):
        """Remove `item` after the back end answered. Only if it is still the oldest
        (it may have been dropped meanwhile because the buffer was full)."""
        if self._rows and self._rows[0] is item:
            self._rows.popleft()
            self._rewrite()

    # File writing

    def _writer(self, f):
        return csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore", lineterminator="\n")

    def _append(self, item):
        try:
            with open(self.path, "a", newline="", encoding="utf-8") as f:
                self._writer(f).writerow(to_row(*item))
                f.flush()
                os.fsync(f.fileno())
            self._write_ok()
        except OSError as err:
            self._write_failed(err)

    def _rewrite(self):
        """Write all waiting messages to a temp file, then replace the old file."""
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", newline="", encoding="utf-8") as f:
                writer = self._writer(f)
                writer.writeheader()
                for item in self._rows:
                    writer.writerow(to_row(*item))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            self._write_ok()
        except OSError as err:
            self._write_failed(err)

    def _write_failed(self, err):
        # Disk full, no permission...: keep going with the memory copy only.
        if self._file_ok:
            self._file_ok = False
            log.error("Offline buffer: can't write %s (%s). Messages are only kept "
                      "in memory and are lost on restart.", self.path, err)

    def _write_ok(self):
        if not self._file_ok:
            self._file_ok = True
            log.info("Offline buffer: %s can be written again.", self.path)