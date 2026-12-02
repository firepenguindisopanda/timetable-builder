"""
The ways into the clash pages (CLASH-SPEC.md section 5.3, decision 2): from
the explorer index, from a course page to its subject and level with the
course picked out, and from a room page when the room is booked twice.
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


def row(id, course, room, day="Tuesday"):
    return {"id": id, "course": course, "activity_type": "Lab", "day": day,
            "start_min": 780, "end_min": 900, "weeks": list(range(1, 13)),
            "weeks_raw": None, "stream_label": None, "raw_text": f"block {id}", "room": room}


#: FST 414 holds two courses at once; FST C1 one.
ROWS = [row(1, "PHYS 2155", "FST 414"), row(2, "PHYS 2160", "FST 414"),
        row(3, "COMP 2601", "FST C1", day="Friday")]


def course(code):
    return {"code": code, "title": "A course", "faculty": None, "department": None,
            "sessions": [], "rooms": [], "staff": [], "contact_hours": 0, "weeks_mask": 0}


def room(code):
    return {"code": code, "courses": [], "sessions": [], "hours_per_week": 0, "weeks_mask": 0}


class FakeWarehouse:
    def __init__(self):
        self.calls: list[tuple[str, tuple]] = []

    def __call__(self, fn, *args):
        name = fn.__name__
        self.calls.append((name, args))
        if name == "held_terms":
            return [{"term": t, "publication_id": p["id"], "stage": p["stage"],
                     "published_at": NOV_12} for t, p in PUBLICATIONS.items()]
        if name == "publication_for":
            return PUBLICATIONS.get(args[0])
        if name == "clash_rows":
            return ROWS if args[0] == 16 else []
        if name == "term_publications":
            return [PUBLICATIONS[args[0]]]
        if name == "clash_rows_many":
            return {i: ROWS if i == 16 else [] for i in args[0]}
        if name == "course_detail":
            return course(args[1])
        if name == "room_detail":
            return room(args[1])
        if name == "freshness":
            return {"publication_id": 16, "published_at": NOV_12}
        if name in ("changes_for_page",):
            return None
        if name == "course_index":
            return []
        if name == "overview":
            return {"courses": 1, "sessions": 3, "rooms": 1, "staff": 0, "cross_confirmed": 0}
        if name == "campus_heat":
            return explore_router.eq.heat_grid({})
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


def test_the_index_offers_the_clash_pages(client):
    html = client.get("/explore").text
    assert 'href="/explore/clashes">Which courses clash</a>' in html


def test_a_course_page_opens_its_subject_and_level_with_the_course_picked_out(client):
    html = client.get("/explore/course/COMP 2601").text
    assert 'href="/explore/clashes?subject=COMP&amp;level=2&amp;highlight=COMP%202601"' in html
    assert "COMP 2000-level courses" in html


def test_a_course_link_stays_in_its_term(client):
    html = client.get("/explore/course/COMP 2601", params={"term": "2026-27-s2"}).text
    assert "highlight=COMP%202601&amp;term=2026-27-s2" in html


def test_a_code_without_a_subject_and_level_gets_no_link(client):
    assert "clash-way" not in client.get("/explore/course/WORKSHOP").text


def test_the_matrix_picks_out_the_highlighted_course(client):
    html = client.get("/explore/clashes",
                      params={"subject": "PHYS", "level": "2", "highlight": "PHYS 2155"}).text
    assert 'class="clash-here">PHYS 2155' in html


def test_a_room_booked_twice_links_to_its_double_bookings(client):
    html = client.get("/explore/room/FST 414").text
    assert 'href="/explore/clashes/rooms#room-FST414"' in html
    assert "Booked twice 1 time this term" in html


def test_a_room_booked_once_gets_no_link(client):
    assert "/explore/clashes/rooms" not in client.get("/explore/room/FST C1").text


def test_a_room_page_survives_the_clash_data_being_unavailable(client, monkeypatch):
    def down(term, at):
        raise explore_router.ExplorerUnavailable("down")
    monkeypatch.setattr(explore_router, "_compare_publication", down)
    response = client.get("/explore/room/FST 414")
    assert response.status_code == 200
    assert "/explore/clashes/rooms" not in response.text


# The site header


def test_every_explorer_page_offers_clashes_in_the_header(client):
    for url in ("/explore", "/explore/course/COMP 2601", "/explore/room/FST C1"):
        html = client.get(url).text
        header = html[html.index('class="masthead-nav"'):html.index("</nav>", html.index('class="masthead-nav"'))]
        assert '<a href="/explore/clashes" >Clashes</a>' in header, url


def test_the_header_keeps_the_term(client):
    html = client.get("/explore", params={"term": "2026-27-s2"}).text
    assert 'href="/explore/clashes?term=2026-27-s2"' in html


@pytest.mark.parametrize("url", ["/explore/clashes", "/explore/clashes/rooms", "/explore/clashes/history"])
def test_the_clash_pages_mark_clashes_as_the_current_section(client, url):
    html = client.get(url).text
    assert '<a href="/explore/clashes" aria-current="page">Clashes</a>' in html
    assert '<a href="/explore" aria-current="page">Courses</a>' not in html
