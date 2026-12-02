"""
`/explore/clashes/rooms` (CLASH-SPEC.md, phase 3), with the warehouse faked.

The double bookings themselves are tested in test_clashes.py; these pin the
page: real rooms listed most first, the rest as one line, and a publication
read once whichever clash page asks first.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient

import explore_router
import main

S1 = ("2026/2027", 1)
S2 = ("2026/2027", 2)
NOV_12 = datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc)

PUBLICATIONS = {
    S1: {"id": 16, "load_revision": 1, "published_at": NOV_12, "stage": "final"},
    S2: {"id": 21, "load_revision": 1, "published_at": NOV_12, "stage": "inspection"},
}


def row(id, course, room, *, day="Tuesday", start=780, end=900, text=None, weeks=range(1, 13)):
    return {
        "id": id, "course": course, "activity_type": "Lab", "day": day,
        "start_min": start, "end_min": end, "weeks": list(weeks), "weeks_raw": None,
        "stream_label": None, "raw_text": text or f"block {id}", "room": room,
    }


#: FST 414: four PHYS courses at Tuesday 13:00, six pairs. FST CLC: one pair,
#: in weeks 5 and 6 only. Remote and to-be-advised overlaps are tallied.
S1_ROWS = [
    row(1, "PHYS 2155", "FST 414"), row(2, "PHYS 3160", "FST 414"),
    row(3, "PHYS 3163", "FST 414"), row(4, "PHYS 3202", "FST 414"),
    row(5, "COMP 1601", "FST CLC", day="Friday", weeks=range(1, 7)),
    row(6, "BIOL 1262", "FST CLC", day="Friday", weeks=range(5, 13)),
    row(7, "COMP 2601", "Remote Teaching", day="Monday"),
    row(8, "COMP 2602", "Remote Teaching", day="Monday"),
    row(9, "MATH 1115", "Venue to be advised", day="Thursday"),
    row(10, "MATH 1141", "Venue to be advised", day="Thursday"),
    row(11, "COMP 2601", "FST 414", day="Monday", text="COMP 2601/2611"),
    row(12, "COMP 2611", "FST 414", day="Monday", text="COMP 2601/2611"),
]


class FakeWarehouse:
    def __init__(self):
        self.calls: list[tuple[str, tuple]] = []
        self.rows = {16: S1_ROWS, 21: [row(1, "COMP 2601", "FST 414")]}

    def __call__(self, fn, *args):
        name = fn.__name__
        self.calls.append((name, args))
        if name == "held_terms":
            return [{"term": t, "publication_id": p["id"], "stage": p["stage"],
                     "published_at": NOV_12} for t, p in PUBLICATIONS.items()]
        if name == "publication_for":
            return PUBLICATIONS.get(args[0])
        if name == "clash_rows":
            return self.rows[args[0]]
        if name == "freshness":
            return {"publication_id": 16, "published_at": NOV_12}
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
    monkeypatch.setattr(explore_router, "campus_today", lambda: date(2026, 10, 1))
    explore_router.clear_cache()
    yield fake
    explore_router.clear_cache()


@pytest.fixture
def client(warehouse):
    with TestClient(main.app) as test_client:
        yield test_client


URL = "/explore/clashes/rooms"


def test_real_rooms_are_listed_most_double_booked_first(client):
    html = client.get(URL).text
    assert "7 double bookings in 2 rooms" in html
    assert html.index("FST 414") < html.index("FST CLC")
    assert "6 double bookings" in html and "1 double booking" in html


def test_each_room_links_to_its_own_page(client):
    html = client.get(URL).text
    assert 'href="/explore/room/FST%20414"' in html


def test_a_pair_names_both_courses_the_time_and_the_weeks_they_share(client):
    html = client.get(URL).text
    clc = html[html.index('id="room-FSTCLC"'):]
    assert "COMP 1601" in clc and "BIOL 1262" in clc
    assert "Friday 13:00" in clc
    assert "W5-W6" in clc


def test_a_block_taught_together_is_not_a_double_booking(client):
    html = client.get(URL).text
    assert "COMP 2611" not in html


def test_remote_and_placeholder_overlaps_are_one_line(client):
    html = client.get(URL).text
    assert "1 overlap in remote teaching and 1 in unconfirmed venues" in html
    assert "Remote Teaching</a>" not in html


def test_a_term_with_no_double_bookings_says_so(client):
    html = client.get(URL, params={"term": "2026-27-s2"}).text
    assert "No real room is booked twice" in html


def test_an_inspection_copy_carries_the_explorers_note(client):
    assert 'class="term-note"' in client.get(URL, params={"term": "2026-27-s2"}).text


@pytest.mark.parametrize("term", ["2027-28-s1", "bogus"])
def test_unknown_terms_are_404(client, term):
    assert client.get(URL, params={"term": term}).status_code == 404


def test_both_clash_pages_read_a_publication_once(client, warehouse):
    client.get(URL)
    client.get("/explore/clashes")
    client.get(URL)
    assert warehouse.asked("clash_rows") == [(16,)]


def test_the_clash_pages_link_to_each_other(client):
    assert 'href="/explore/clashes/rooms"' in client.get("/explore/clashes").text
    assert 'href="/explore/clashes"' in client.get(URL).text
