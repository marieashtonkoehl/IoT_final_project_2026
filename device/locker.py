"""Locker latch (#41): open on an unlock command, lock again after a time.

The back end sends MQTT cmd/unlock when a plant is earned (or on the manual
unlock button, #60). The device script then:
1. moves the servo to "open" and reports locker: open (station status)
2. after LATCH_RELOCK_SECONDS moves it back to "locked" and reports locker: locked

The servo moves in this class's own thread, so the move (~0.6 s) and the wait
never block the main loop (button!) or the MQTT thread.

Rules (docs/data-model.md, MQTT commands):
- at start the latch is always moved to "locked" first, so the locker can't
  stay open after a crash or power loss
- an unlock while the locker is already open does nothing (the relock time is
  not extended)
- a repeated command_id is filtered out before this class (StatusPublisher)
- when the script stops, an open latch is locked again

No hardware here: the servo is passed in (sensors.Latch, or a fake in the
unit tests), so it can be tested on the laptop (device/unit_tests).
"""

import logging
import threading
import time

log = logging.getLogger("station")

OPEN = "open"
LOCKED = "locked"


class Locker:
    def __init__(self, latch, relock_seconds, on_change=None, retry_seconds=5):
        self.latch = latch                  # sensors.Latch, or None if the servo is missing
        self.relock_seconds = relock_seconds
        self.retry_seconds = retry_seconds  # after a servo error: try to lock again after this
        self.on_change = on_change          # called with "open" / "locked" (station status)
        self.state = LOCKED
        self._cond = threading.Condition()
        self._open_requested = False
        self._relock_at = None              # time.monotonic() when to lock again
        self._stopping = False
        self._thread = None

    def start(self):
        """Lock the latch (always, at start), then start the thread."""
        if self.latch is None:
            log.warning("No servo: the locker can't be opened by the script.")
        try:
            self._move(LOCKED)
        except Exception:
            log.exception("Servo error while locking at start")
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def unlock(self):
        """cmd/unlock arrived. Returns True if the latch will open."""
        with self._cond:
            if self.latch is None:
                log.error("Unlock command, but the servo is not working: locker stays closed. "
                          "Open it by hand.")
                return False
            if self.state == OPEN or self._open_requested:
                log.info("Unlock command while the locker is already open: ignored.")
                return False
            self._open_requested = True
            self._cond.notify()
            return True

    def stop(self):
        """Stop the thread and lock the latch if it is open."""
        with self._cond:
            self._stopping = True
            self._cond.notify()
        if self._thread:
            self._thread.join(timeout=5)
        if self.state == OPEN:
            try:
                self._move(LOCKED)
            except Exception:
                log.exception("Servo error while locking at stop")

    def _run(self):
        while True:
            with self._cond:
                while not (self._stopping or self._open_requested or self._relock_due()):
                    timeout = None
                    if self._relock_at is not None:
                        timeout = max(0.0, self._relock_at - time.monotonic())
                    self._cond.wait(timeout)
                if self._stopping:
                    return
                if self._open_requested:
                    self._open_requested = False
                    target = OPEN
                else:
                    self._relock_at = None
                    target = LOCKED
            try:
                self._move(target)
            except Exception:
                log.exception("Servo error while moving to %s, locking again in %d s",
                              target, self.retry_seconds)
                # Always try to lock again: after a failed relock the state would
                # stay "open" for good (every later unlock ignored), and after a
                # failed open the latch may be half open.
                with self._cond:
                    self._relock_at = time.monotonic() + self.retry_seconds
                continue
            if target == OPEN:
                with self._cond:
                    self._relock_at = time.monotonic() + self.relock_seconds
                log.info("Locker open, locks again in %d s.", self.relock_seconds)

    def _relock_due(self):
        return self._relock_at is not None and time.monotonic() >= self._relock_at

    def _move(self, target):
        if self.latch is not None:
            self.latch.move(open_=(target == OPEN))
        self.state = target
        log.info("Latch %s.", target)
        if self.on_change:
            self.on_change(target)