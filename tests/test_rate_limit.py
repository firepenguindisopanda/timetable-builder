"""
The sliding-window limiter behind the upload and admin-key limits.

A clock is passed in, so each test says exactly how much time has gone by
rather than sleeping.
"""

from __future__ import annotations

from timetable_extractor.rate_limit import SlidingWindow


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_allows_up_to_the_limit_then_refuses():
    window = SlidingWindow(limit=3, seconds=60, clock=Clock())
    assert [window.hit("a") for _ in range(4)] == [True, True, True, False]


def test_keys_are_counted_apart():
    window = SlidingWindow(limit=1, seconds=60, clock=Clock())
    assert window.hit("a") and window.hit("b")
    assert not window.hit("a")


def test_a_hit_leaves_the_window_once_its_time_has_passed():
    clock = Clock()
    window = SlidingWindow(limit=2, seconds=60, clock=clock)
    window.hit("a")
    clock.now += 30
    window.hit("a")
    assert not window.hit("a")
    clock.now += 31  # the first hit is now 61 seconds old
    assert window.hit("a")


def test_a_refused_hit_is_not_counted():
    """Hammering while refused must not push the reopening further away."""
    clock = Clock()
    window = SlidingWindow(limit=1, seconds=60, clock=clock)
    window.hit("a")
    for _ in range(50):
        window.hit("a")
    clock.now += 61
    assert window.hit("a")


def test_retry_after_says_when_the_oldest_hit_leaves():
    clock = Clock()
    window = SlidingWindow(limit=1, seconds=60, clock=clock)
    window.hit("a")
    clock.now += 20
    assert window.retry_after("a") == 40
    assert window.retry_after("unused") == 0


def test_full_checks_without_counting():
    window = SlidingWindow(limit=1, seconds=60, clock=Clock())
    assert not window.full("a")
    window.hit("a")
    assert window.full("a")
    assert window.full("a")  # looking twice did not count


def test_idle_keys_are_forgotten():
    """One entry per caller ever seen would grow without bound."""
    clock = Clock()
    window = SlidingWindow(limit=5, seconds=60, clock=clock)
    for i in range(100):
        window.hit(f"caller-{i}")
    clock.now += 120
    window.hit("new")
    assert window.tracked() == 1


def test_reset_forgets_everything():
    window = SlidingWindow(limit=1, seconds=60, clock=Clock())
    window.hit("a")
    window.reset()
    assert window.hit("a")
