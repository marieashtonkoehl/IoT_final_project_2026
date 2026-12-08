"""SGP30 baseline: save it to a file and restore it after a restart (#86).

The SGP30 compares the air with what it has learned as "normal air" (its
baseline). After every start it has to learn that again, which takes up to
12 hours. So the device script saves the learned baseline in a small file and
gives it back to the sensor after the next start.

Rules (Sensirion SGP30 datasheet / driver integration guide):
- restore a saved baseline right after IAQ_INIT, but only if it is not older
  than 7 days (MAX_AGE)
- a baseline was restored: save the current one about once per hour
- no baseline restored (first start, file missing or too old): the sensor
  learns from zero, so only save after 12 hours of running (FIRST_SAVE_NEW),
  then once per hour. Earlier it would save a half-learned value.

No hardware here: only the file and the timing, so it can be tested on the
laptop (device/unit_tests).
"""

import json
import logging
import os
import time
from pathlib import Path

log = logging.getLogger("station")

MAX_AGE = 7 * 24 * 3600          # s: an older saved baseline is not used
FIRST_SAVE_NEW = 12 * 3600       # s: first save when the sensor learned from zero
SAVE_EVERY = 3600                # s: then every hour (also after a restore)


def load_baseline(path, now=None):
    """The saved baseline (eco2_base, tvoc_base), or None if there is none,
    the file is broken, or it is older than MAX_AGE."""
    now = time.time() if now is None else now
    path = Path(path)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        eco2_base, tvoc_base = int(data["eco2_base"]), int(data["tvoc_base"])
        saved_at = float(data["saved_at"])
    except (OSError, ValueError, KeyError, TypeError) as err:
        log.warning("SGP30 baseline file %s can't be read (%s), not used.", path, err)
        return None
    age = now - saved_at
    if age > MAX_AGE:
        log.info("SGP30 baseline in %s is %.1f days old (more than 7), not used.",
                 path, age / 86400)
        return None
    if not (0 < eco2_base <= 0xFFFF and 0 < tvoc_base <= 0xFFFF):
        log.warning("SGP30 baseline in %s has impossible values, not used.", path)
        return None
    return eco2_base, tvoc_base


def save_baseline(path, eco2_base, tvoc_base, now=None):
    """Write the baseline: temp file first, then replace (a power cut can't
    leave half a file)."""
    now = time.time() if now is None else now
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "eco2_base": eco2_base,
        "tvoc_base": tvoc_base,
        "saved_at": now,
        "saved_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
    }
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class SaveSchedule:
    """When may the baseline be saved next? Times are time.monotonic() seconds."""

    def __init__(self, restored, started, first_save=FIRST_SAVE_NEW):
        # Restored baseline: reliable right away, save after 1 h.
        # Learned from zero: wait first_save seconds (default 12 h, from .env
        # SGP30_FIRST_SAVE_MINUTES) before the first save.
        self.next_save = started + (SAVE_EVERY if restored else first_save)

    def due(self, now):
        return now >= self.next_save

    def saved(self, now):
        self.next_save = now + SAVE_EVERY