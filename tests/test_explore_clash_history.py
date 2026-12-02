"""
`/explore/clashes/history` (CLASH-SPEC.md, phase 4), with the warehouse faked.

The history measure is tested in test_clashes.py; these pin which
publications the page reads, what it says about each term, and that a
publication's verdicts are worked out once however often it is asked for.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient

import explore_router
import main

S1 = ("2026/2027", 1)
S2 = ("2026/2027", 2)


def pub(id, day, stage="final"):
    return {"id": id, "load_revision": 1, "stage": stage,
            "published_at": datetime(2026, 8, day, tzinfo=timezone.utc)}


#: Each term's loaded publications, oldest first.
TERM_PUBLICATIONS = {
    S1: [pub(1, 6), pub(2, 14), pub(3, 21)],
    S2: [pub(21, 27, "inspection")],
}


def clash(id, x, y, day):
    """Two courses whose only lectures meet at 9:00 on `day`: unavoidable."""
    def row(i, code):
        return {"id": i, "course": code, "activity_type": "Lecture", "day": day,
                "start_min": 540, "end_min": 600, "weeks": list(range(1, 13)),
                "weeks_raw": None, "stream_label": None, "raw_text": None, "room": "R1"}
    return [row(id, x), row(id + 1, y)]


#: Semester 1: COMP 2603/2604 resolved by publication 2 (2604 moved to
#: Friday afternoon); COMP 2607/2608 introduced in publication 3; COMP
#: 2601/2602 and COMP 2605/2606 unavoidable throughout.
STEADY = clash(1, "COMP 2601", "COMP 2602", "Monday") + clash(3, "COMP 2605", "COMP 2606", "Wednesday")
MOVED = [{**r, "day": "Friday", "start_min": 900, "end_min": 960} if r["course"] == "COMP 2604" else r
         for r in clash(5, "COMP 2603", "COMP 2604", "Tuesday")]
ROWS = {
    1: STEADY + clash(5, "COMP 2603", "COMP 2604", "Tuesday"),
    2: STEADY + MOVED,
    3: STEADY + MOVED + clash(7, "COMP 2607", "COMP 2608", "Thursday"),
    21: clash(1, "COMP 2601", "COMP 2602", "Monday"),
}


class FakeWarehouse:
    def __init__(self):
        self.calls: list[tuple[str, tuple]] = []

    def __call__(self, fn, *args):
        name = fn.__name__
        self.calls.append((name, args))
        if name == "held_terms":
            return [{"term": t, "publication_id": p[-1]["id"], "stage": p[-1]["stage"],
                     "published_at": p[-1]["published_at"]} for t, p in TERM_PUBLICATIONS.items()]
        if name == "term_publications":
            return TERM_PUBLICATIONS[args[0]]
        if name == "publication_for":
            term, at = args
            pubs = TERM_PUBLICATIONS[term]
            return pubs[0] if at == "first" else pubs[-1]
        if name == "clash_rows_many":
            return {i: ROWS[i] for i in args[0]}
        if name == "clash_rows":
            return ROWS[args[0]]
        if name == "freshness":
            return {"publication_id": 21, "published_at": None}
        if name == "changes_for_page":
            return None
        raise AssertionError(f"unexpected query {name}")

    def asked(self, name):
        return [args for called, args in self.calls if called == name]


@pytest.fixture
def warehouse(monkeypatch):
    fake = FakeWarehouse()
    monkeypatch.setattr(explore_router, "query", fake)
    monkeypatch.delenv("HIDDEN_TERMS", raising=False)
    # After semester 1's teaching, so semester 2 is the default term.
    monkeypatch.setattr(explore_router, "campus_today", lambda: date(2026, 11, 27))
    explore_router.clear_cache()
    yield fake
    explore_router.clear_cache()


@pytest.fixture
def client(warehouse):
    with TestClient(main.app) as test_client:
        yield test_client


URL = "/explore/clashes/history"


def section(html, slug):
    start = html.index(f'id="history-{slug}"')
    return html[start:html.index("</section>", start)]


def test_a_term_says_what_its_republishes_resolved_and_introduced(client):
    s1 = section(client.get(URL).text, "2026-27-s1")
    assert "From publication 1 to publication 3: 1 resolved, 1 introduced, 2 unchanged through every republish." in s1
    resolved = s1[s1.index("Resolved"):s1.index("Introduced")]
    assert "COMP 2603 and COMP 2604" in resolved
    assert "COMP 2607 and COMP 2608" in s1[s1.index("Introduced"):]


def test_each_republish_gets_its_own_row(client):
    s1 = section(client.get(URL).text, "2026-27-s1")
    assert s1.count('class="history-step"') == 2


def test_a_term_with_one_publication_says_so(client):
    s2 = section(client.get(URL).text, "2026-27-s2")
    assert "one publication so far" in s2


def test_both_terms_are_set_side_by_side_as_first_published(client, warehouse):
    html = client.get(URL).text
    assert warehouse.asked("clash_rows") == [(1,), (21,)]
    both = html[html.index("Unavoidable in both terms"):]
    assert "COMP 2601 and COMP 2602" in both
    assert html.count('class="heat-grid"') == 3


def test_current_sets_the_current_publications_side_by_side(client, warehouse):
    client.get(URL, params={"at": "current"})
    assert warehouse.asked("clash_rows") == [(3,), (21,)]


def test_one_term_held_shows_its_history_and_nothing_to_compare(client, monkeypatch):
    monkeypatch.setenv("HIDDEN_TERMS", "2026-27-s2")
    explore_router.clear_cache()
    html = client.get(URL).text
    assert 'id="history-2026-27-s1"' in html
    assert 'id="history-2026-27-s2"' not in html
    assert "Only one term" in html


def test_a_publications_verdicts_are_worked_out_once(client, warehouse):
    client.get(URL)
    client.get(URL, params={"at": "current"})
    explore_router.clear_cache(keep_publications=True)
    client.get(URL)
    assert warehouse.asked("clash_rows_many") == [([1, 2, 3],), ([21],)]


@pytest.mark.parametrize("params", [{"a": "2027-28-s1"}, {"b": "bogus"}, {"at": "latest"}])
def test_unknown_terms_and_points_are_404(client, params):
    assert client.get(URL, params=params).status_code == 404


def test_the_matrix_links_to_the_history(client):
    assert 'href="/explore/clashes/history' in client.get("/explore/clashes").text
