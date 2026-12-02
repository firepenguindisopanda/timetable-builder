"""
The comparison's measures (COMPARE-SPEC.md, phase 1).

Hand-built rows, one rule per test, so a change in how a class is counted
shows up as a named failure rather than as a figure on the page drifting.
"""

from __future__ import annotations

import pytest

from timetable_extractor.database import compare as cmp
from timetable_extractor.database import terms as tm

S1 = ("2026/2027", 1)
S2 = ("2026/2027", 2)


def row(id, *, course="COMP 1601", day="Monday", start=540, end=600, weeks=range(1, 13),
        room="FST C1", text=None, type="Lecture", faculty="Science & Technology", staff=False):
    return {
        "id": id, "course": course, "day": day, "start_min": start, "end_min": end,
        "weeks": list(weeks), "weeks_raw": None, "room": room, "raw_text": text,
        "activity_type": type, "stream_label": None, "faculty": faculty, "has_staff": staff,
    }


# Counting classes


def test_a_class_in_two_rooms_is_one_class_in_two_rooms():
    rows = [row(1, room="ENG MD3", text="block"), row(2, room="JFK AUD", text="block")]
    p = cmp.profile(rows, 12)
    assert p.rows == 2
    assert p.classes == 1
    assert p.classes_per_week == 1
    assert p.rooms_used == 2


def test_a_class_in_half_the_weeks_is_half_a_class_a_week():
    p = cmp.profile([row(1, weeks=range(1, 7))], 12)
    assert p.classes_per_week == 0.5
    assert p.class_hours_per_week == 0.5
    assert p.classes_by_week == (1,) * 6 + (0,) * 6


def test_week_13_counts_only_in_a_13_week_term():
    rows = [row(1, weeks=[13])]
    assert cmp.profile(rows, 12).classes_per_week == 0
    assert cmp.profile(rows, 13).classes_per_week == 1 / 13
    assert cmp.profile(rows, 13).classes_by_week[-1] == 1


def test_a_two_hour_class_is_two_class_hours():
    p = cmp.profile([row(1, start=540, end=660)], 12)
    assert p.classes_per_week == 1
    assert p.class_hours_per_week == 2


def test_remote_classes_count_but_stay_off_the_campus_grid():
    rows = [row(1, room="Remote Teaching"), row(2, room="FST C1", day="Tuesday")]
    p = cmp.profile(rows, 12)
    assert p.classes_per_week == 2
    assert p.remote_share == 0.5
    assert p.heat == {("Tuesday", 9): 1}
    assert p.busiest == ("Tuesday", 9, 1)
    assert p.day_load == {"Tuesday": 1}


def test_completeness_counts_rows():
    rows = [row(1, room=None), row(2, room="Venue to be advised", day="Tuesday"),
            row(3, staff=True, day="Wednesday"), row(4, day="Thursday")]
    p = cmp.profile(rows, 12)
    assert p.room_missing_share == 0.5
    assert p.staff_named_share == 0.25


def test_the_mix_names_six_types_then_other():
    types = ["Lecture", "Tutorial", "Lab", "Seminar", "Workshop", "Field Trip", "Meeting", "Reserved"]
    rows = [row(i, type=t, start=480 + 60 * i, end=540 + 60 * i) for i, t in enumerate(types)]
    rows.append(row(99, type="Lecture", day="Friday"))
    mix = cmp.profile(rows, 12).activity_mix
    assert len(mix) == 7
    assert mix["Lecture"] == 2
    assert mix["Other"] == 2


def test_courses_with_no_faculty_get_their_own_row():
    rows = [row(1, course="A 1", faculty=None), row(2, course="B 1", faculty=None, day="Tuesday"),
            row(3, course="C 1", day="Wednesday")]
    assert cmp.profile(rows, 12).faculties == {cmp.NO_FACULTY: 2, "Science & Technology": 1}


def test_the_index_faculty_named_none_is_no_faculty():
    """CELCAT files unassigned courses under a faculty literally called "[None]"."""
    rows = [row(1, course="A 1", faculty="[None]"), row(2, course="B 1", faculty=None, day="Tuesday")]
    assert cmp.profile(rows, 12).faculties == {cmp.NO_FACULTY: 2}


def test_an_empty_publication_does_not_divide_by_zero():
    p = cmp.profile([], 12)
    assert p.classes == 0 and p.busiest is None and p.room_missing_share == 0


# Comparing two


def test_courses_overlap_by_published_code():
    a = cmp.profile([row(1, course="COMP 1601"), row(2, course="MATH 1115", day="Tuesday")], 12)
    b = cmp.profile([row(1, course="COMP 1601"), row(2, course="ACCT 1002", day="Tuesday")], 13)
    c = cmp.compare(a, b, "Semester 1", "Semester 2", "first")
    assert c.in_both == {"COMP 1601"}
    assert c.a_only == {"MATH 1115"}
    assert c.b_only == {"ACCT 1002"}


def test_the_heat_difference_is_b_minus_a_cell_by_cell():
    a = cmp.profile([row(1, day="Monday"), row(2, day="Tuesday")], 12)
    b = cmp.profile([row(1, day="Tuesday"), row(2, day="Tuesday", room="FST C2"),
                     row(3, day="Friday")], 12)
    diff = cmp.compare(a, b, "A", "B", "first").heat_difference
    assert diff == {("Monday", 9): -1, ("Tuesday", 9): 1, ("Friday", 9): 1}


@pytest.mark.parametrize(
    ("a_week", "b_week", "expected"),
    [
        (2878, 2837, "Semester 2 runs about as many classes a week as Semester 1, each as first published."),
        (2771, 2837, "Semester 2 runs about as many classes a week as Semester 1, each as first published."),
        (1000, 1100, "Semester 2 runs about 10% more classes a week than Semester 1, each as first published."),
        (1000, 900, "Semester 2 runs about 10% fewer classes a week than Semester 1, each as first published."),
    ],
)
def test_the_headline_says_about_the_same_inside_five_percent(a_week, b_week, expected):
    change = (b_week - a_week) / a_week
    assert cmp.headline(change, "Semester 1", "Semester 2", "first") == expected


def test_the_headline_names_the_point():
    assert cmp.headline(0.0, "A", "B", "current").endswith("each as it stands.")


def test_compare_carries_the_changes():
    a = cmp.profile([row(1), row(2, day="Tuesday")], 12)
    b = cmp.profile([row(1), row(2, day="Tuesday"), row(3, day="Friday")], 12)
    c = cmp.compare(a, b, "A", "B", "current")
    assert c.classes_change == 0.5
    assert c.class_hours_change == 0.5
    assert "50% more" in c.headline


# Which publication a term is read at


class Cursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.statements.append((" ".join(str(sql).split()), params))

    def fetchone(self):
        return self.conn.row


class Connection:
    def __init__(self, row=None):
        self.statements = []
        self.row = row

    def cursor(self):
        return Cursor(self)


def test_first_is_the_terms_earliest_loaded_publication():
    conn = Connection((1, 1, None, "final"))
    assert tm.publication_for(conn, S1, "first") == {
        "id": 1, "load_revision": 1, "published_at": None, "stage": "final",
    }
    sql, params = conn.statements[0]
    assert "FROM (SELECT * FROM publications WHERE load_revision > 0) p" in sql
    assert "ORDER BY COALESCE(published_at, discovered_at), id LIMIT 1" in sql
    assert params == {"year": "2026/2027", "semester": 1}


def test_current_is_what_term_publication_serves():
    conn = Connection((21, 1, None, "inspection"))
    assert tm.publication_for(conn, S2, "current")["id"] == 21
    assert "FROM term_publication" in conn.statements[0][0]


def test_a_term_with_nothing_loaded_has_no_publication():
    assert tm.publication_for(Connection(None), S2, "first") is None


def test_an_unknown_point_is_refused():
    with pytest.raises(ValueError):
        tm.publication_for(Connection(), S1, "latest")


def test_term_publications_lists_every_loaded_publication_oldest_first():
    class ManyCursor(Cursor):
        def fetchall(self):
            return [(1, 1, None, "final"), (2, 1, None, "final")]

    class ManyConnection(Connection):
        def cursor(self):
            return ManyCursor(self)

    conn = ManyConnection()
    assert [p["id"] for p in tm.term_publications(conn, S1)] == [1, 2]
    sql, params = conn.statements[0]
    assert "WHERE load_revision > 0" in sql
    assert "ORDER BY COALESCE(published_at, discovered_at), id" in sql
    assert params == {"year": "2026/2027", "semester": 1}


def test_rows_are_read_by_publication_id():
    class RowsCursor(Cursor):
        description = ()

        def fetchall(self):
            return []

    conn = Connection()
    conn.cursor = lambda: RowsCursor(conn)
    assert cmp.publication_rows(conn, 16) == []
    sql, params = conn.statements[0]
    assert "WHERE s.publication_id = %s" in sql
    assert params == (16,)


# Shaped for the page


def test_the_difference_grid_bands_both_ways_against_the_widest():
    grid = cmp.difference_grid({("Monday", 9): 4, ("Tuesday", 10): -2, ("Friday", 8): 0})
    cells = {(r["day"], c["hour"]): c for r in grid["rows"] for c in r["cells"]}
    assert grid["widest"] == 4
    assert cells[("Monday", 9)] == {"hour": 9, "value": 4, "sign": "more", "level": 5}
    assert cells[("Tuesday", 10)]["sign"] == "fewer" and cells[("Tuesday", 10)]["level"] == 3
    assert cells[("Friday", 8)]["sign"] == "same" and cells[("Friday", 8)]["level"] == 0
    assert len(grid["rows"]) == 7 and grid["hours"][0] == 8


def test_week_bars_align_weeks_and_leave_a_missing_week_empty():
    bars = cmp.week_bars([50, 100], [100, 80, 40])
    assert bars[0] == {"week": 1, "a": 50, "b": 100, "a_pct": 50.0, "b_pct": 100.0}
    assert bars[2] == {"week": 3, "a": None, "b": 40, "a_pct": None, "b_pct": 40.0}


def test_side_by_side_puts_other_and_no_faculty_last():
    rows = cmp.side_by_side({"Lecture": 5, "Other": 50}, {"Lab": 9, cmp.NO_FACULTY: 99})
    # Both trailing rows come after every named one, larger first.
    assert [name for name, _, _ in rows] == ["Lab", "Lecture", cmp.NO_FACULTY, "Other"]
    assert rows[0] == ("Lab", 0, 9)
