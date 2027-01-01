"""
The page cache lasts until the warehouse changes.

Everything used to expire every five minutes, which is also how long Neon
waits before putting an idle database to sleep: any steady trickle of visits
kept it awake all month (30 Dec 2026).
"""

from __future__ import annotations

import pytest

import explore_router as er
from timetable_extractor.database import terms as tm


class Clock:
    def __init__(self):
        self.now = 1_000.0

    def monotonic(self):
        return self.now

    def perf_counter(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    fake = Clock()
    monkeypatch.setattr(er, "time", fake)
    er.clear_cache()
    yield fake
    monkeypatch.undo()
    er.clear_cache()


@pytest.fixture
def warehouse(monkeypatch):
    """Counts stamp checks; set `stamp`, or `down`, to change what it says."""
    class Warehouse:
        stamp = ("v1",)
        down = False
        checks = 0

    state = Warehouse()

    def query(fn, *args):
        assert fn is tm.warehouse_stamp
        state.checks += 1
        if state.down:
            raise er.ExplorerUnavailable("down")
        return state.stamp

    monkeypatch.setattr(er, "query", query)
    return state


def settle(clock):
    """Past the first check, which always empties the cache."""
    clock.now += er.WAREHOUSE_CHECK_SECONDS
    er.refresh_cache()


def test_hits_ask_the_warehouse_once_per_interval(clock, warehouse):
    settle(clock)
    er.cached("k", lambda: "first")
    before = warehouse.checks
    for _ in range(144):  # twelve hours of a visit every five minutes
        clock.now += 300
        assert er.cached("k", lambda: "second") == "first"
    assert warehouse.checks - before == 2


def test_a_reload_empties_the_cache(clock, warehouse):
    settle(clock)
    er.cached("k", lambda: "old")
    warehouse.stamp = ("v2",)
    clock.now += er.WAREHOUSE_CHECK_SECONDS
    assert er.cached("k", lambda: "new") == "new"


def test_a_miss_notices_a_reload_within_five_minutes(clock, warehouse):
    """So a course read after a reload is not paired with older answers."""
    settle(clock)
    er.cached("old", lambda: "old")
    warehouse.stamp = ("v2",)
    clock.now += er.CACHE_TTL_SECONDS
    er.cached("other", lambda: "x")
    assert er.cached("old", lambda: "new") == "new"


def test_answers_survive_the_warehouse_being_down(clock, warehouse):
    settle(clock)
    er.cached("k", lambda: "kept")
    warehouse.down = True
    clock.now += er.WAREHOUSE_CHECK_SECONDS
    assert er.cached("k", lambda: "lost") == "kept"
    checks = warehouse.checks
    assert er.cached("k", lambda: "lost") == "kept"
    assert warehouse.checks == checks


def test_an_answer_read_before_an_emptying_is_not_stored_after_it(clock, warehouse):
    settle(clock)

    def slow():
        er.clear_cache()
        return "from before"

    assert er.cached("k", slow) == "from before"
    assert er.cached("k", lambda: "fresh") == "fresh"


def test_nothing_outlives_a_day(clock, warehouse):
    settle(clock)
    er.cached("k", lambda: "old")
    clock.now += er.CACHE_MAX_AGE_SECONDS
    assert er.cached("k", lambda: "new") == "new"


def test_the_least_recently_used_entry_goes_first(clock, warehouse, monkeypatch):
    monkeypatch.setattr(er, "CACHE_MAX_ENTRIES", 2)
    er.cached("a", lambda: 1)
    er.cached("b", lambda: 1)
    er.cached("a", lambda: 2)
    er.cached("c", lambda: 1)
    assert er.cached("a", lambda: 2) == 1
    assert er.cached("b", lambda: 2) == 2


def test_none_is_an_answer(clock, warehouse):
    er.cached("missing course", lambda: None)
    assert er.cached("missing course", lambda: "asked again") is None
