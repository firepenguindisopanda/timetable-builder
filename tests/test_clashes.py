"""
The clash measures (CLASH-SPEC.md, phase 1).

Hand-built rows, one rule per test, so a change in what counts as a clash
shows up as a named failure rather than as a cell on the matrix changing
colour.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from timetable_extractor.database import clashes as cl

ROOT = Path(__file__).resolve().parent.parent
OVERLAP_CASES = json.loads((ROOT / "tests" / "fixtures" / "overlap_cases.json").read_text())


def row(id, *, course="COMP 2601", type="Lecture", day="Monday", start=540, end=600,
        weeks=range(1, 13), room="FST C1", text=None, stream=None):
    return {
        "id": id, "course": course, "activity_type": type, "day": day,
        "start_min": start, "end_min": end, "weeks": list(weeks), "weeks_raw": None,
        "room": room, "raw_text": text, "stream_label": None if stream is None else stream,
    }


def minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def verdict(rows, x="COMP 2601", y="COMP 2602"):
    groups = cl.sittings(rows)
    return cl.pair_verdict(groups.get(x, []), groups.get(y, []))


# Overlap, shared with the builder


@pytest.mark.parametrize("case", OVERLAP_CASES, ids=[c["name"] for c in OVERLAP_CASES])
def test_overlap_agrees_with_the_builders_fixture(case):
    def sitting(side, id):
        return row(id, day=side["day"], start=minutes(side["start"]),
                   end=minutes(side["end"]), weeks=side["weeks"])

    [[a]] = cl.sittings([sitting(case["a"], 1)])["COMP 2601"]
    [[b]] = cl.sittings([sitting(case["b"], 2)])["COMP 2601"]
    assert cl.overlaps(a, b) is case["collide"]
    assert cl.overlaps(b, a) is case["collide"]


def test_the_dated_types_match_the_builders():
    """
    The builder leaves these off its weekly grid; so must the matrix, or COMP
    2602's week-8 test is an "unavoidable clash" again. Read from the script
    itself so the two lists cannot drift.
    """
    source = (ROOT / "assets" / "js" / "option-groups.js").read_text()
    block = re.search(r"const DATED_TYPES = new Set\(\[(.*?)\]\)", source, re.S).group(1)
    assert set(re.findall(r"'([^']+)'", block)) == cl.DATED_TYPES


# Sittings


def test_rows_of_one_block_are_one_sitting_with_every_room():
    rows = [row(1, room="ENG MD3", text="block"), row(2, room="JFK AUD", text="block")]
    [[s]] = cl.sittings(rows)["COMP 2601"]
    assert s.rooms == ("ENG MD3", "JFK AUD")


def test_rows_without_block_text_never_merge():
    rows = [row(1), row(2)]
    assert len(cl.sittings(rows)["COMP 2601"][0]) == 2


def test_dated_and_non_teaching_types_are_not_weekly_classes():
    rows = [
        row(1, type="Examination"), row(2, type="Lecture Make-up"),
        row(3, type="Help Desk"), row(4, type="Meeting"), row(5, type="Lecture"),
    ]
    groups = cl.sittings(rows)["COMP 2601"]
    assert [g[0].type for g in groups] == ["Lecture"]


def test_a_course_with_only_an_examination_has_no_weekly_classes():
    assert "COMP 2601" not in cl.sittings([row(1, type="Examination")])


def test_a_missing_type_is_unspecified_as_in_the_builder():
    [[s]] = cl.sittings([row(1, type=None)])["COMP 2601"]
    assert s.type == "Unspecified"


def test_groups_are_one_per_activity_type_in_a_stable_order():
    rows = [row(1, type="Tutorial"), row(2, type="Lab"), row(3, type="Lecture"),
            row(4, type="Lab", day="Tuesday")]
    groups = cl.sittings(list(reversed(rows)))["COMP 2601"]
    assert [g[0].type for g in groups] == ["Lab", "Lecture", "Tutorial"]
    assert len(groups[0]) == 2


# Pair verdicts


def test_courses_that_never_meet_are_clear():
    rows = [row(1), row(2, course="COMP 2602", day="Tuesday")]
    assert verdict(rows) == cl.CLEAR


def test_one_block_listing_both_courses_is_shared():
    rows = [row(1, text="COMP 2601/COMP 2602 lecture"),
            row(2, course="COMP 2602", text="COMP 2601/COMP 2602 lecture")]
    assert verdict(rows) == cl.SHARED


def test_same_time_and_room_from_different_blocks_is_a_clash_not_shared():
    """PHYS 2155 and 3160 in FST 414 on Tuesday at 13:00 are two classes."""
    rows = [row(1, room="FST 414", text="PHYS 2155 lab"),
            row(2, course="COMP 2602", room="FST 414", text="PHYS 3160 lab")]
    assert verdict(rows) == cl.UNAVOIDABLE


def test_a_clash_with_one_option_of_a_menu_is_avoidable():
    rows = [
        row(1),                                            # X lecture Mon 9
        row(2, course="COMP 2602", type="Lab"),            # Y lab option A, Mon 9
        row(3, course="COMP 2602", type="Lab", day="Wednesday"),  # option B
    ]
    assert verdict(rows) == cl.AVOIDABLE


def test_a_clash_hidden_across_two_groups_is_unavoidable():
    """
    No single pair of groups overlaps in full: X's lecture blocks lab A and
    X's tutorial blocks lab B. The cheap test calls this avoidable; it is not.
    """
    rows = [
        row(1, type="Lecture", day="Monday"),
        row(2, type="Tutorial", day="Wednesday"),
        row(3, course="COMP 2602", type="Lab", day="Monday"),
        row(4, course="COMP 2602", type="Lab", day="Wednesday"),
    ]
    assert verdict(rows) == cl.UNAVOIDABLE


def test_a_courses_own_internal_clash_does_not_count_against_the_pair():
    """
    COMP 2601's lecture and lab collide with each other; that is the course's
    own business and the builder shows it. It says nothing about COMP 2602.
    """
    rows = [
        row(1, type="Lecture"), row(2, type="Lab"),
        row(3, course="COMP 2602", day="Monday", start=600, end=660),
    ]
    assert verdict(rows) == cl.CLEAR


def test_different_weeks_at_the_same_time_are_clear():
    rows = [row(1, weeks=range(1, 7)), row(2, course="COMP 2602", weeks=range(7, 13))]
    assert verdict(rows) == cl.CLEAR


def test_remote_classes_still_clash():
    rows = [row(1, room="Remote Teaching"), row(2, course="COMP 2602", room="Remote Teaching")]
    assert verdict(rows) == cl.UNAVOIDABLE


def test_an_avoidable_pair_comes_with_a_clash_free_choice():
    rows = [
        row(1),
        row(2, course="COMP 2602", type="Lab"),
        row(3, course="COMP 2602", type="Lab", day="Wednesday"),
    ]
    groups = cl.sittings(rows)
    choice = cl.clash_free_choice(groups["COMP 2601"], groups["COMP 2602"])
    assert sorted(s.ids for s in choice) == [(1,), (3,)]


def test_an_unavoidable_pair_has_no_clash_free_choice():
    groups = cl.sittings([row(1), row(2, course="COMP 2602")])
    assert cl.clash_free_choice(groups["COMP 2601"], groups["COMP 2602"]) is None


def test_a_large_menu_is_decided_without_trying_every_combination():
    """
    BIOL 0100 has 6,300 one-per-group combinations. With the clash at the
    smallest group, the search must give up after that group, not walk them.
    """
    x = [row(1)]
    y = [row(10 + i, course="COMP 2602", type=t, day="Tuesday", start=420 + 60 * i)
         for t in ("Lab", "Tutorial", "Seminar") for i in range(20)]
    y.append(row(99, course="COMP 2602", type="Lecture"))      # the lone, clashing group
    assert verdict(x + y) == cl.UNAVOIDABLE


# Neighbourhoods and the matrix


def test_subject_and_level_come_from_the_published_code():
    assert cl.subject_level("COMP 2601") == ("COMP", "2")
    assert cl.subject_level("FOUN 1001 (FULL & PART-TIME)") == ("FOUN", "1")
    assert cl.subject_level("Workshop") is None


def test_neighbourhoods_group_codes_by_subject_and_level():
    hoods = cl.neighbourhoods(["COMP 2602", "COMP 2601", "COMP 3601", "MATH 2401", "X"])
    assert hoods == {
        ("COMP", "2"): ["COMP 2601", "COMP 2602"],
        ("COMP", "3"): ["COMP 3601"],
        ("MATH", "2"): ["MATH 2401"],
    }


def test_the_matrix_judges_each_pair_once_and_lists_courses_without_classes():
    rows = [row(1), row(2, course="COMP 2602"), row(3, course="COMP 2603", day="Friday"),
            row(4, course="COMP 2604", type="Examination")]
    m = cl.matrix(cl.sittings(rows), ["COMP 2603", "COMP 2601", "COMP 2602", "COMP 2604"])
    assert m.codes == ("COMP 2601", "COMP 2602", "COMP 2603")
    assert m.without_classes == ("COMP 2604",)
    assert m.verdicts == {
        ("COMP 2601", "COMP 2602"): cl.UNAVOIDABLE,
        ("COMP 2601", "COMP 2603"): cl.CLEAR,
        ("COMP 2602", "COMP 2603"): cl.CLEAR,
    }
    assert m.verdict("COMP 2602", "COMP 2601") == cl.UNAVOIDABLE


def test_counts_tally_verdicts_over_every_neighbourhood():
    rows = [row(1), row(2, course="COMP 2602"), row(3, course="MATH 2401"),
            row(4, course="MATH 2402", day="Friday")]
    assert cl.neighbourhood_verdicts(cl.sittings(rows)) == {
        ("COMP 2601", "COMP 2602"): cl.UNAVOIDABLE,
        ("MATH 2401", "MATH 2402"): cl.CLEAR,
    }


# Rooms


def test_two_courses_in_one_real_room_at_once_are_double_booked():
    rows = [row(1, room="FST CLC", start=540, end=660), row(2, course="BIOL 1262", room="FST CLC", start=600, end=720)]
    [booking] = cl.room_double_bookings(rows)
    assert booking.room == "FST CLC"
    assert {booking.a.course, booking.b.course} == {"COMP 2601", "BIOL 1262"}


def test_identical_times_from_different_blocks_are_still_double_booked():
    rows = [row(1, room="FST 414", text="a"), row(2, course="PHYS 3160", room="FST 414", text="b")]
    assert len(cl.room_double_bookings(rows)) == 1


def test_a_block_taught_together_is_not_double_booked():
    rows = [row(1, room="FST 414", text="a"), row(2, course="PHYS 3160", room="FST 414", text="a")]
    assert cl.room_double_bookings(rows) == []


@pytest.mark.parametrize("room", ["Remote Teaching", "Venue to be advised", None, "TBA"])
def test_remote_and_placeholder_rooms_are_not_rooms(room):
    rows = [row(1, room=room), row(2, course="PHYS 3160", room=room)]
    assert cl.room_double_bookings(rows) == []


def test_one_course_in_its_own_room_twice_is_not_a_double_booking():
    assert cl.room_double_bookings([row(1), row(2, type="Lab")]) == []


def test_dated_one_offs_do_not_book_rooms():
    rows = [row(1, room="FST CLC"), row(2, course="PHYS 3160", room="FST CLC", type="Examination")]
    assert cl.room_double_bookings(rows) == []


def test_overlaps_outside_real_rooms_are_tallied_not_listed():
    rows = [
        row(1, room="Remote Teaching"), row(2, course="PHYS 3160", room="Remote Teaching"),
        row(3, room="Venue to be advised", day="Friday"),
        row(4, course="PHYS 3160", room="Venue to be advised", day="Friday"),
        row(5, room=None, day="Tuesday"), row(6, course="PHYS 3160", room=None, day="Tuesday"),
        row(7, room="FST CLC", day="Thursday"), row(8, course="PHYS 3160", room="FST CLC", day="Thursday"),
    ]
    assert cl.unplaced_overlaps(rows) == {"remote": 1, "placeholder": 2}


def test_shared_weeks_name_the_weeks_both_classes_meet():
    rows = [row(1, room="FST CLC", weeks=range(1, 7)),
            row(2, course="PHYS 3160", room="FST CLC", weeks=range(5, 13))]
    [booking] = cl.room_double_bookings(rows)
    assert booking.weeks == frozenset({5, 6})


def test_shared_weeks_with_no_weeks_on_one_side_are_the_others():
    rows = [row(1, room="FST CLC", weeks=[]), row(2, course="PHYS 3160", room="FST CLC", weeks=[3])]
    assert cl.room_double_bookings(rows)[0].weeks == frozenset({3})


# Slot pressure


def test_slot_pressure_counts_a_clashing_pair_once_in_each_hour_it_touches():
    rows = [row(1, start=540, end=660),                     # Mon 9-11
            row(2, course="COMP 2602", start=600, end=720),  # Mon 10-12
            row(3, course="COMP 2602", start=600, end=660, type="Lab")]  # Mon 10-11
    groups = cl.sittings(rows)
    pressure = cl.slot_pressure(groups, cl.neighbourhood_verdicts(groups))
    assert pressure == {("Monday", 10): 1}


def test_slot_pressure_reaches_the_evening():
    rows = [row(1, start=19 * 60, end=21 * 60), row(2, course="COMP 2602", start=20 * 60, end=21 * 60)]
    groups = cl.sittings(rows)
    assert cl.slot_pressure(groups, cl.neighbourhood_verdicts(groups)) == {("Monday", 20): 1}


def test_shared_and_clear_pairs_add_no_pressure():
    rows = [row(1, text="t"), row(2, course="COMP 2602", text="t"),
            row(3, course="COMP 2603", day="Friday")]
    groups = cl.sittings(rows)
    assert cl.slot_pressure(groups, cl.neighbourhood_verdicts(groups)) == {}


# Detail


def test_overlapping_lists_each_touching_pair_in_timetable_order():
    rows = [row(1, day="Wednesday"), row(2, type="Lab"),
            row(3, course="COMP 2602"), row(4, course="COMP 2602", day="Wednesday")]
    groups = cl.sittings(rows)
    pairs = cl.overlapping(groups["COMP 2601"], groups["COMP 2602"])
    assert [(a.ids, b.ids) for a, b in pairs] == [((2,), (3,)), ((1,), (4,))]


# History


def test_history_says_what_each_republish_introduced_and_resolved():
    p1, p2, p3 = ({"id": i} for i in (1, 2, 3))
    a, b, c, d = ("A 1", "A 2"), ("B 1", "B 2"), ("C 1", "C 2"), ("D 1", "D 2")
    h = cl.history([(p1, frozenset({a, b, c})), (p2, frozenset({a, c})), (p3, frozenset({a, c, d}))])
    assert [(s.publication["id"], s.introduced, s.resolved) for s in h.steps] == [
        (2, (), (b,)),
        (3, (d,), ()),
    ]
    assert h.resolved == (b,)
    assert h.introduced == (d,)
    assert h.unchanged == (a, c)


def test_a_pair_that_lapses_and_returns_is_not_unchanged():
    a = ("A 1", "A 2")
    h = cl.history([({"id": 1}, frozenset({a})), ({"id": 2}, frozenset()), ({"id": 3}, frozenset({a}))])
    assert h.unchanged == ()
    assert h.resolved == () and h.introduced == ()


def test_one_publication_has_no_history_to_tell():
    h = cl.history([({"id": 21}, frozenset({("A 1", "A 2")}))])
    assert h.steps == ()
    assert h.unchanged == (("A 1", "A 2"),)


def test_unavoidable_pairs_are_picked_from_the_verdicts():
    verdicts = {("A", "B"): cl.UNAVOIDABLE, ("A", "C"): cl.AVOIDABLE, ("B", "C"): cl.SHARED}
    assert cl.unavoidable_pairs(verdicts) == frozenset({("A", "B")})


# Reading


def test_codes_resolve_as_typed(monkeypatch):
    class Connection:
        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(cl, "find_published_code",
                        lambda cur, raw: {"comp2601": "COMP 2601"}.get(raw.lower()))
    assert cl.resolve_codes(Connection(), ["COMP2601", "NOPE 1"]) == {
        "COMP2601": "COMP 2601", "NOPE 1": None,
    }


def test_many_publications_are_read_in_one_query_and_split():
    class Cursor:
        description = [type("C", (), {"name": n})() for n in ("publication_id", "id", "course")]

        def __init__(self, log):
            self.log = log

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            self.log.append((" ".join(sql.split()), params))

        def fetchall(self):
            return [(1, 10, "A"), (2, 20, "B"), (1, 11, "C")]

    class Connection:
        def __init__(self):
            self.log = []

        def cursor(self):
            return Cursor(self.log)

    conn = Connection()
    found = cl.clash_rows_many(conn, [1, 2, 3])
    assert len(conn.log) == 1
    assert "s.publication_id = ANY(%s)" in conn.log[0][0]
    assert [r["id"] for r in found[1]] == [10, 11]
    assert [r["id"] for r in found[2]] == [20]
    assert found[3] == []


def test_rows_are_read_by_publication_id():
    class Cursor:
        description = ()

        def __init__(self, log):
            self.log = log

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            self.log.append((" ".join(sql.split()), params))

        def fetchall(self):
            return []

    class Connection:
        def __init__(self):
            self.log = []

        def cursor(self):
            return Cursor(self.log)

    conn = Connection()
    assert cl.clash_rows(conn, 16) == []
    sql, params = conn.log[0]
    assert "WHERE s.publication_id = %s" in sql
    assert params == (16,)
