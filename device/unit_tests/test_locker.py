"""Unit tests for the locker latch (#41): device/locker.py.

A fake servo instead of the real one: runs on the laptop. From the repo folder:
    python -m pytest device/unit_tests
"""

import time

from locker import Locker


class FakeLatch:
    """Remembers every move instead of turning a servo."""

    def __init__(self):
        self.moves = []

    def move(self, open_):
        self.moves.append("open" if open_ else "locked")


def wait_for(condition, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.01)
    return False


def new_locker(relock_seconds=0.3):
    latch, states = FakeLatch(), []
    locker = Locker(latch, relock_seconds, on_change=states.append)
    locker.start()
    return locker, latch, states


def test_start_always_locks():
    locker, latch, states = new_locker()
    assert latch.moves == ["locked"]
    assert states == ["locked"] and locker.state == "locked"
    locker.stop()


def test_unlock_opens_and_locks_again_after_the_time():
    locker, latch, states = new_locker(relock_seconds=0.3)
    assert locker.unlock() is True
    assert wait_for(lambda: locker.state == "open")
    time.sleep(0.1)
    assert locker.state == "open"                    # not locked again too early
    assert wait_for(lambda: locker.state == "locked")
    assert latch.moves == ["locked", "open", "locked"]
    assert states == ["locked", "open", "locked"]    # each change goes to the station status
    locker.stop()


def test_unlock_while_open_does_nothing():
    locker, latch, _ = new_locker(relock_seconds=0.3)
    locker.unlock()
    assert wait_for(lambda: locker.state == "open")
    assert locker.unlock() is False
    assert wait_for(lambda: locker.state == "locked")
    assert latch.moves == ["locked", "open", "locked"]   # opened only once
    locker.stop()


def test_three_unlocks_in_a_row():
    locker, latch, _ = new_locker(relock_seconds=0.1)
    for _ in range(3):
        assert locker.unlock() is True
        assert wait_for(lambda: latch.moves[-1] == "open")
        assert wait_for(lambda: locker.state == "locked")
    assert latch.moves == ["locked"] + ["open", "locked"] * 3
    locker.stop()


def test_stop_locks_an_open_latch():
    locker, latch, states = new_locker(relock_seconds=60)
    locker.unlock()
    assert wait_for(lambda: locker.state == "open")
    locker.stop()
    assert latch.moves[-1] == "locked" and states[-1] == "locked"


def test_no_servo_never_reports_open():
    states = []
    locker = Locker(None, 0.1, on_change=states.append)
    locker.start()
    assert locker.unlock() is False
    time.sleep(0.2)
    assert states == ["locked"]
    locker.stop()