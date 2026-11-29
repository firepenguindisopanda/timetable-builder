"""
`/explore/compare` (COMPARE-SPEC.md, phase 2), with the warehouse faked.

The measures are tested in test_compare.py; these pin what the route asks
for: which terms, at which point, and that a profile is read once per
publication and revision however it is reached.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient

import explore_router
import main

S1 = ("2026/2027", 1)
S2 = ("2026/2027", 2)
AUG_6 = datetime(2026, 8, 6, 12, 0, tzinfo=timezone.utc)
NOV_27 = datetime(2026, 11, 27, 12, 46, tzinfo=timezone.utc)

#: (term, point) to the publication `publication_for` answers.
PUBLICATIONS = {
    (S1, "first"): {"id": 1, "load_revision": 1, "published_at": AUG_6, "stage": "final"},
    (S1, "current"): {"id": 16, "load_revision": 1, "published_at": NOV_27, "stage": "final"},
    (S2, "first"): {"id": 21, "load_revision": 1, "published_at": NOV_27, "stage": "inspection"},
    (S2, "current"): {"id": 21, "load_revision": 1, "published_at": NOV_27, "stage": "inspection"},
}


def rows(n):
    """`n` one-hour classes on weekday mornings, every week."""
    return [
        {"id": i, "course": f"COMP {1000 + i}", "day": "Monday",
         "start_min": 480 + 60 * (i % 5), "end_min": 540 + 60 * (i % 5),
         "weeks": list(range(1, 13)), "weeks_raw": None, "room": f"R{i}",
         "raw_text": None, "activity_type": "Lecture", "stream_label": None,
         "faculty": "Engineering", "has_staff": False}
        for i in range(n)
    ]


#: Rows by publication. Semester 2 has 13 weeks and its classes run 12 of
#: them, so 110 classes is 110 * 12 / 13 = 101.5 a week against semester 1's
#: first 100: inside the 5% band.
ROWS = {1: rows(100), 16: rows(95), 21: rows(110)}


class FakeWarehouse:
    def __init__(self):
        self.calls: list[tuple[str, tuple]] = []
        self.held = [S1, S2]

    def __call__(self, fn, *args):
        name = fn.__name__
        self.calls.append((name, args))
        if name == "held_terms":
            return [{"term": t, "publication_id": PUBLICATIONS[(t, "current")]["id"],
                     "stage": PUBLICATIONS[(t, "current")]["stage"], "published_at": NOV_27}
                    for t in self.held]
        if name == "publication_for":
            term, at = args
            return PUBLICATIONS.get((term, at)) if term in self.held else None
        if name == "publication_rows":
            (publication_id,) = args
            return ROWS[publication_id]
        if name == "freshness":
            return {"publication_id": 21, "published_at": NOV_27}
        if name == "changes_for_page":
            return None
        raise AssertionError(f"unexpected query {name}")

    def asked(self, name):
        return [args for called, args in self.calls if called == name]


@pytest.fixture
def warehouse(monkeypatch):
    fake = FakeWarehouse()
    monkeypatch.setattr(explore_router, "query", fake)
    # After semester 1's teaching, so semester 2 is the default term.
    monkeypatch.setattr(explore_router, "campus_today", lambda: date(2026, 11, 27))
    explore_router.clear_cache()
    yield fake
    explore_router.clear_cache()


@pytest.fixture
def client(warehouse):
    with TestClient(main.app) as test_client:
        yield test_client


URL = "/explore/compare"
FIRST_HEADLINE = (
    "Semester 2 2026/27 runs about as many classes a week as Semester 1 2026/27, "
    "each as first published."
)


def test_no_terms_named_compares_the_previous_term_with_the_default_as_first_published(client, warehouse):
    html = client.get(URL).text
    assert {(S1, "first"), (S2, "first")} <= set(warehouse.asked("publication_for"))
    assert warehouse.asked("publication_rows") == [(1,), (21,)]
    assert "Semester 1 2026/27 and Semester 2 2026/27" in html
    assert FIRST_HEADLINE in html


def test_current_compares_the_current_publications(client, warehouse):
    html = client.get(URL, params={"at": "current"}).text
    assert warehouse.asked("publication_rows") == [(16,), (21,)]
    # 95 against 101.5 a week: 7% more in semester 2.
    assert "runs about 7% more classes a week than Semester 1 2026/27, each as it stands." in html


def test_the_page_offers_the_other_point_and_says_which_term_reads_the_same(client):
    html = client.get(URL).text
    assert 'href="/explore/compare?a=2026-27-s1&amp;b=2026-27-s2&amp;at=current"' in html
    assert "Semester 2 2026/27 has one publication so far" in html


def test_a_draft_on_either_side_is_said_once(client):
    html = client.get(URL).text
    assert html.count("One side is UWI") == 1
    # The explorer's own inspection note is not repeated on top of it.
    assert 'class="term-note"' not in html


def test_a_profile_is_read_once_per_publication_and_revision(client, warehouse):
    client.get(URL)
    client.get(URL, params={"at": "current"})
    client.get(URL, params={"a": "2026-27-s1", "b": "2026-27-s2"})
    # Publication 21 is semester 2 at both points: read once.
    assert warehouse.asked("publication_rows") == [(1,), (21,), (16,)]


@pytest.mark.parametrize("params", [{"a": "2027-28-s1"}, {"b": "bogus"}, {"at": "latest"}])
def test_unknown_terms_and_points_are_404(client, params):
    assert client.get(URL, params=params).status_code == 404


def test_one_term_held_has_nothing_to_compare(client, warehouse):
    warehouse.held = [S1]
    html = client.get(URL).text
    assert "Nothing to compare yet" in html
    assert warehouse.asked("publication_rows") == []


def test_the_same_term_twice_has_nothing_to_compare(client):
    html = client.get(URL, params={"a": "2026-27-s2", "b": "2026-27-s2"}).text
    assert "Nothing to compare yet" in html


def test_a_hidden_term_is_not_compared(client, monkeypatch):
    monkeypatch.setenv("HIDDEN_TERMS", "2026-27-s2")
    assert "Nothing to compare yet" in client.get(URL).text
    assert client.get(URL, params={"b": "2026-27-s2"}).status_code == 404


def test_the_tables_and_the_difference_grid_render(client):
    html = client.get(URL).text
    assert "Classes by teaching week" in html
    assert 'class="heat-cell heat-cell--static diff-cell" data-sign="more"' in html
    assert "Courses by faculty" in html and "Classes by type" in html
    assert "How complete each timetable is" in html


def test_no_term_switch_on_the_page(client):
    assert 'class="term-switch"' not in client.get(URL).text
