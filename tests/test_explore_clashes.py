"""
`/explore/clashes` (CLASH-SPEC.md, phase 2), with the warehouse faked.

The verdicts are tested in test_clashes.py; these pin what the route asks
for and what the page says: which publication, how codes resolve, when the
grid is refused, and that a publication is read once per revision.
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

#: Each term's current publication.
PUBLICATIONS = {
    S1: {"id": 16, "load_revision": 1, "published_at": NOV_12, "stage": "final"},
    S2: {"id": 21, "load_revision": 1, "published_at": NOV_12, "stage": "inspection"},
}


def row(id, course, *, type="Lecture", day="Monday", start=540, end=600, room="FST C1", text=None):
    return {
        "id": id, "course": course, "activity_type": type, "day": day,
        "start_min": start, "end_min": end, "weeks": list(range(1, 13)),
        "weeks_raw": "W1-W12", "stream_label": None, "raw_text": text, "room": room,
    }


#: COMP 2601 and 2602 cannot both be taken (Monday 9:00); 2604's lab clashes
#: with both on Monday but has a Wednesday option; 2603 is on Friday; 2605
#: and 2606 are one block taught together on Thursday. MATH 2401 has no
#: partner at its level, so it is not offered as a neighbourhood.
S1_ROWS = [
    row(1, "COMP 2601"),
    row(2, "COMP 2602"),
    row(3, "COMP 2603", day="Friday"),
    row(4, "COMP 2604", type="Lab"),
    row(5, "COMP 2604", type="Lab", day="Wednesday", room="FST CLC"),
    row(6, "COMP 2605", day="Thursday", text="COMP 2605/2606"),
    row(7, "COMP 2606", day="Thursday", text="COMP 2605/2606"),
    row(8, "MATH 2401", day="Tuesday"),
    row(9, "COMP 2607", type="Examination"),
]

#: What `find_published_code` answers. BIOL 3001 is published in another
#: term only: it resolves, but has no classes in semester 1.
RESOLVED = {"comp2601": "COMP 2601", "comp 2603": "COMP 2603", "biol 3001": "BIOL 3001"}


class FakeWarehouse:
    def __init__(self):
        self.calls: list[tuple[str, tuple]] = []
        self.rows = {16: S1_ROWS, 21: [row(1, "COMP 2601")]}

    def __call__(self, fn, *args):
        name = fn.__name__
        self.calls.append((name, args))
        if name == "held_terms":
            return [{"term": t, "publication_id": p["id"], "stage": p["stage"],
                     "published_at": NOV_12} for t, p in PUBLICATIONS.items()]
        if name == "publication_for":
            term, at = args
            assert at == "current"
            return PUBLICATIONS.get(term)
        if name == "clash_rows":
            (publication_id,) = args
            return self.rows[publication_id]
        if name == "term_publications":
            (term,) = args
            if term == S1:
                return [{**PUBLICATIONS[S1], "id": 15}, PUBLICATIONS[S1]]
            return [PUBLICATIONS[S2]]
        if name == "clash_rows_many":
            (ids,) = args
            return {i: self.rows[16 if i == 15 else i] for i in ids}
        if name == "resolve_codes":
            (raws,) = args
            return {raw: RESOLVED.get(raw.lower()) for raw in raws}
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
    # During semester 1's teaching, so semester 1 is the default term.
    monkeypatch.setattr(explore_router, "campus_today", lambda: date(2026, 10, 1))
    explore_router.clear_cache()
    yield fake
    explore_router.clear_cache()


@pytest.fixture
def client(warehouse):
    with TestClient(main.app) as test_client:
        yield test_client


URL = "/explore/clashes"


def cell(html, x, y):
    """The data-verdict on the grid cell for x and y."""
    marker = f'data-pair="{x}|{y}"'
    at = html.index(marker)
    start = html.rindex("<td", 0, at)
    tag = html[start:html.index(">", at)]
    return tag.split('data-verdict="')[1].split('"')[0]


# The picker


def test_no_choice_offers_each_subject_and_level_with_a_partner(client, warehouse):
    html = client.get(URL).text
    assert warehouse.asked("publication_for") == [(S1, "current")]
    assert 'href="/explore/clashes?subject=COMP&amp;level=2"' in html
    assert "subject=MATH" not in html
    assert 'name="courses"' in html


def test_the_picker_says_how_many_pairs_cannot_be_taken_together(client):
    html = client.get(URL).text
    # 2601/2602 only: 2604 can be worked around.
    assert "1 pair cannot be taken together" in html


# The grid


def test_a_subject_and_level_gets_a_grid_of_verdicts(client):
    html = client.get(URL, params={"subject": "COMP", "level": "2"}).text
    assert cell(html, "COMP 2601", "COMP 2602") == "unavoidable"
    assert cell(html, "COMP 2601", "COMP 2604") == "avoidable"
    assert cell(html, "COMP 2601", "COMP 2603") == "clear"
    assert cell(html, "COMP 2605", "COMP 2606") == "shared"
    # A course with only an examination is not on the grid.
    assert 'data-pair="COMP 2607' not in html
    assert "COMP 2607" in html and "no weekly classes" in html


def test_every_cell_says_its_verdict_in_words(client):
    html = client.get(URL, params={"subject": "comp", "level": "2"}).text
    assert 'aria-label="COMP 2601 and COMP 2602: cannot take both' in html
    assert '<span class="visually-hidden">COMP 2601 and COMP 2603: no clash</span>' in html


def test_a_clashing_cell_links_to_its_detail(client):
    html = client.get(URL, params={"subject": "COMP", "level": "2"}).text
    assert 'href="#pair-COMP2601-COMP2602"' in html
    assert 'id="pair-COMP2601-COMP2602"' in html
    assert 'id="pair-COMP2601-COMP2603"' not in html


def test_an_avoidable_pair_shows_a_way_to_take_both(client):
    html = client.get(URL, params={"subject": "COMP", "level": "2"}).text
    detail = html[html.index('id="pair-COMP2601-COMP2604"'):]
    detail = detail[:detail.index("</section>")]
    assert "One way to take both" in detail
    assert "Wednesday 09:00" in detail


def test_the_caveats_are_on_the_page(client):
    html = client.get(URL, params={"subject": "COMP", "level": "2"}).text
    assert "not necessarily taken together" in html
    assert "one lecture, lab and tutorial each" in html


def test_a_subject_and_level_with_no_courses_says_so(client):
    response = client.get(URL, params={"subject": "COMP", "level": "9"})
    assert response.status_code == 200
    assert "No COMP 9000-level courses" in response.text


# A list of codes


def test_a_list_of_codes_is_resolved_and_the_missing_ones_named(client, warehouse):
    html = client.get(URL, params={"courses": "comp2601, COMP 2603,MATH 9999, biol 3001"}).text
    assert warehouse.asked("resolve_codes") == [(("comp2601", "COMP 2603", "MATH 9999", "biol 3001"),)]
    assert cell(html, "COMP 2601", "COMP 2603") == "clear"
    not_offered = html[html.index("Not offered this term"):]
    assert "MATH 9999" in not_offered
    # Published in another term: resolves, but has nothing here.
    assert "BIOL 3001" in not_offered
    assert 'data-pair="BIOL 3001' not in html


def test_a_list_of_one_course_has_no_pairs(client):
    html = client.get(URL, params={"courses": "COMP 2601"}).text
    assert "at least two courses" in html


def test_more_than_forty_courses_asks_for_a_narrower_list(client, warehouse):
    warehouse.rows[16] = [row(i, f"COMP {2600 + i}", day="Friday", start=480 + i) for i in range(41)]
    html = client.get(URL, params={"subject": "COMP", "level": "2"}).text
    assert "41 courses" in html
    assert "data-pair=" not in html


# What history adds


def test_a_pair_unavoidable_in_every_publication_is_marked_unchanged(client):
    html = client.get(URL, params={"subject": "COMP", "level": "2"}).text
    assert 'data-unchanged' in html[html.index('data-pair="COMP 2601|COMP 2602"') - 200:html.index('data-pair="COMP 2601|COMP 2602"') + 200]
    assert "cannot take both, unchanged through every republish" in html


def test_a_grid_without_unavoidable_pairs_does_not_read_the_history(client, warehouse):
    client.get(URL)
    client.get(URL, params={"courses": "COMP 2601, COMP 2603"})
    assert warehouse.asked("term_publications") == []


def test_a_term_with_one_publication_marks_nothing(client):
    html = client.get(URL, params={"term": "2026-27-s2", "courses": "COMP 2601"}).text
    assert "data-unchanged" not in html


# Terms and caching


def test_the_term_named_is_the_term_read(client, warehouse):
    client.get(URL, params={"term": "2026-27-s2", "subject": "COMP", "level": "2"})
    assert warehouse.asked("clash_rows") == [(21,)]


def test_an_inspection_copy_carries_the_explorers_note(client):
    html = client.get(URL, params={"term": "2026-27-s2"}).text
    assert 'class="term-note"' in html


@pytest.mark.parametrize("term", ["2027-28-s1", "bogus"])
def test_unknown_terms_are_404(client, term):
    assert client.get(URL, params={"term": term}).status_code == 404


def test_a_hidden_term_is_404(client, monkeypatch):
    monkeypatch.setenv("HIDDEN_TERMS", "2026-27-s2")
    explore_router.clear_cache()
    assert client.get(URL, params={"term": "2026-27-s2"}).status_code == 404


def test_a_publication_is_read_once_per_revision(client, warehouse):
    client.get(URL)
    client.get(URL, params={"subject": "COMP", "level": "2"})
    client.get(URL, params={"courses": "COMP 2601, COMP 2603"})
    assert warehouse.asked("clash_rows") == [(16,)]


def test_a_new_revision_is_read_afresh(client, warehouse, monkeypatch):
    client.get(URL)
    monkeypatch.setitem(PUBLICATIONS, S1, {**PUBLICATIONS[S1], "load_revision": 2})
    explore_router.cache_put("publication:current:2026-27-s1", PUBLICATIONS[S1])
    client.get(URL)
    assert warehouse.asked("clash_rows") == [(16,), (16,)]
