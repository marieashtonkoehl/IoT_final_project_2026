"""Unit test for sensors.segments_for() (#93): how many LEDs of the bar light up.

Pure logic, no hardware: runs on the laptop. From the repo folder:
    python -m pytest device/unit_tests
"""

import pytest

from sensors import BAR_SEGMENTS, segments_for


@pytest.mark.parametrize(
    "level, maximum, expected",
    [
        (7, 10, 7),    # 10 per plant: one LED per press
        (3, 5, 6),     # 5 per plant: 2 LEDs per press
        (1, 20, 1),    # first press always lights at least one LED (rounds up)
        (9, 10, 9),    # one press before the plant: not full
        (19, 20, 9),   # 9.5 rounds up to 10, but the bar must not be full yet
        (1, 3, 4),     # 3.33 rounds up to 4
        (2, 3, 7),     # 6.67 rounds up to 7
    ],
)
def test_part_of_the_way(level, maximum, expected):
    assert segments_for(level, maximum) == expected


@pytest.mark.parametrize("maximum", [1, 3, 10, 20, 50])
def test_bar_is_full_only_at_the_maximum(maximum):
    assert segments_for(maximum, maximum) == BAR_SEGMENTS
    if maximum > 1:
        assert segments_for(maximum - 1, maximum) < BAR_SEGMENTS


def test_more_than_the_maximum_is_full():
    # e.g. presses_per_plant was lowered while the count was higher
    assert segments_for(12, 10) == BAR_SEGMENTS


@pytest.mark.parametrize(
    "level, maximum",
    [
        (0, 10),   # new cycle after a plant
        (-1, 10),  # never negative, but must not light anything
        (5, 0),    # broken setting: no division by zero
        (5, -3),
    ],
)
def test_nothing_lit(level, maximum):
    assert segments_for(level, maximum) == 0


@pytest.mark.parametrize("maximum", [3, 7, 10, 20])
def test_never_goes_down_while_pressing(maximum):
    lit = [segments_for(level, maximum) for level in range(maximum + 1)]
    assert lit == sorted(lit)
    assert all(0 <= n <= BAR_SEGMENTS for n in lit)