"""
Which courses clash, which rooms are booked twice (CLASH-SPEC.md).

Pure functions over one publication's rows, so the pages, the tests and a
one-off script judge a clash the same way. The rows come by publication id
(`clash_rows`); the route resolves the id from a term, as `compare.py` does.

Three rules carry the weight, and each is here because a first count got it
wrong:

- **Weekly classes only.** The builder leaves dated one-offs off its weekly
  grid after COMP 2602's week-8 test was reported as a clash "that cannot be
  avoided" (`option-groups.js`, `DATED_TYPES`). Counted here, they made 2
  false unavoidable pairs in publication 1 and made 3 courses look as if
  they had weekly classes.
- **A class is a class however many rows store it.** Rows sharing a
  `heat_class_key` are one sitting, so a block listing two courses is one
  class taught together (`shared`), not a clash. Without this, 11 of the 13
  pairs that seemed to clash in both terms were cross-listed classes.
- **Same time and room is not the same class.** PHYS 2155, 3160, 3163 and
  3202 are in FST 414 on Tuesday at 13:00 from four different blocks. Calling
  that "taught together" hid real double bookings.

What is *not* here: which courses a student takes together. The publication
does not say. The neighbourhood is same subject and level (COMP 2xxx), and
the reader can name any list instead. The verdicts also assume one sitting
per activity type, the institutional rule in CLAUDE.md, which is not in the
data either.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import combinations
from typing import Any, Iterable, Mapping, Sequence

import psycopg

from timetable_extractor.database.courses import find_published_code
from timetable_extractor.database.explore_queries import heat_class_key
from timetable_extractor.database.free_rooms import is_study_space
from timetable_extractor.database.records import DAY_ORDER

#: The builder's dated one-offs (`option-groups.js`, `DATED_TYPES`), listed by
#: date rather than placed on the weekly grid. A test reads the script and
#: fails if the two lists differ.
DATED_TYPES = frozenset({
    "Examination",
    "Lecture Relocated",
    "Lecture Make-up",
    "Tutorial (make-up/relocated)",
})

#: Bookings CELCAT files under a course that nobody attends as a class: 23
#: rows in publication 16. Left in, each became a group a student "must"
#: attend, and its course a pair partner with no classes at all.
NON_TEACHING_TYPES = frozenset({"Help Desk", "Meeting", "Reserved", "Special Booking"})

#: The builder's stand-in for an activity type the publication left empty
#: (`option-groups.js`, `UNSPECIFIED_TYPE`): 10 rows in the semester 2 draft.
UNSPECIFIED_TYPE = "Unspecified"

#: Pair verdicts (CLASH-SPEC.md section 4).
CLEAR = "clear"
SHARED = "shared"
AVOIDABLE = "avoidable"
UNAVOIDABLE = "unavoidable"

#: Verdicts in which some choice of sittings clashes, the ones slot pressure
#: counts.
CLASHING = frozenset({AVOIDABLE, UNAVOIDABLE})

#: Slot pressure's hours, 08:00 to 21:00: the span classes really occupy in
#: both terms. The heat grid stops at 20:00 (`DAY_END_HOUR`), which would drop
#: evening clashes.
PRESSURE_START_HOUR = 8
PRESSURE_END_HOUR = 21

_SUBJECT_LEVEL = re.compile(r"^([A-Z]{4})\s*(\d)")
_DAY_INDEX = {day: i for i, day in enumerate(DAY_ORDER)}


@dataclass(frozen=True)
class Sitting:
    """One class of one course: every row a block stores it in, merged."""

    course: str
    type: str
    day: str
    start: int
    end: int
    #: Teaching weeks; empty means every week, the loader's convention for
    #: weeks it could not parse.
    weeks: frozenset[int]
    rooms: tuple[str, ...]
    #: The session ids merged into this sitting.
    ids: tuple[int, ...]
    #: `heat_class_key`: two sittings with the same key are one class.
    key: tuple = field(repr=False)

    def order(self) -> tuple:
        return (_DAY_INDEX.get(self.day, 99), self.start, self.end, self.rooms, self.ids)


@dataclass(frozen=True)
class Matrix:
    """Every pair of a list of courses, judged once (CLASH-SPEC.md section 5.1)."""

    #: Courses with weekly classes, in code order: the grid's axes.
    codes: tuple[str, ...]
    #: Courses asked for that have no weekly classes in this publication.
    without_classes: tuple[str, ...]
    #: (x, y) with x before y in `codes`, to a verdict.
    verdicts: dict[tuple[str, str], str]

    def verdict(self, x: str, y: str) -> str:
        return self.verdicts[(x, y) if x < y else (y, x)]


@dataclass(frozen=True)
class Step:
    """One republish: the unavoidable pairs it added and took away."""

    publication: Mapping[str, Any]
    introduced: tuple[tuple[str, str], ...]
    resolved: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class History:
    """A term's unavoidable pairs across its publications (CLASH-SPEC.md section 4)."""

    first: Mapping[str, Any]
    current: Mapping[str, Any]
    #: One per publication after the first, oldest first.
    steps: tuple[Step, ...]
    #: Unavoidable in the first publication and not in the current one.
    resolved: tuple[tuple[str, str], ...]
    #: Unavoidable in the current publication and not in the first.
    introduced: tuple[tuple[str, str], ...]
    #: Unavoidable in every publication. "Unchanged", not "deliberate": the
    #: data shows the first and cannot show the second.
    unchanged: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class DoubleBooking:
    """Two courses' classes in one real room at once."""

    room: str
    a: Sitting
    b: Sitting
    #: The teaching weeks both meet in; empty only when neither lists weeks,
    #: which means every week.
    weeks: frozenset[int] = frozenset()


def clash_rows(conn: psycopg.Connection, publication_id: int) -> list[dict[str, Any]]:
    """
    One publication's sessions with what the measures read.

    By publication id, because history reads every publication of a term,
    not only its current one. The id comes from the term in the route.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT s.id, c.code AS course, s.activity_type, s.day::text AS day,
                   s.start_min, s.end_min, s.weeks, s.weeks_raw, s.stream_label,
                   s.raw_text, r.code AS room
              FROM sessions s
              JOIN courses c    ON c.id = s.course_id
              LEFT JOIN rooms r ON r.id = s.room_id
             WHERE s.publication_id = %s
            """,
            (publication_id,),
        )
        columns = [c.name for c in cur.description or ()]
        return [dict(zip(columns, row)) for row in cur.fetchall()]


def resolve_codes(conn: psycopg.Connection, raws: Sequence[str]) -> dict[str, str | None]:
    """
    Each code as typed, to its published code or None (`find_published_code`).

    `find_published_code` searches every term's courses, so a code resolving
    here may still have no classes in the term asked about; the page checks
    that against the publication's sittings and says "not offered this term".
    """
    with conn.cursor() as cur:
        return {raw: find_published_code(cur, raw) for raw in raws}


def clash_rows_many(
    conn: psycopg.Connection, publication_ids: Sequence[int]
) -> dict[int, list[dict[str, Any]]]:
    """
    `clash_rows` for several publications in one query, split by publication.

    History reads every publication of a term, 16 for semester 1: one round
    trip for 58,000 rows took 1.6 seconds against the warehouse, where 16
    would each pay the latency again.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT s.publication_id, s.id, c.code AS course, s.activity_type,
                   s.day::text AS day, s.start_min, s.end_min, s.weeks,
                   s.weeks_raw, s.stream_label, s.raw_text, r.code AS room
              FROM sessions s
              JOIN courses c    ON c.id = s.course_id
              LEFT JOIN rooms r ON r.id = s.room_id
             WHERE s.publication_id = ANY(%s)
            """,
            (list(publication_ids),),
        )
        columns = [c.name for c in cur.description or ()]
        found: dict[int, list[dict[str, Any]]] = {pid: [] for pid in publication_ids}
        for values in cur.fetchall():
            row = dict(zip(columns, values))
            found.setdefault(row.pop("publication_id"), []).append(row)
        return found


def _weekly(row: Mapping[str, Any]) -> bool:
    kind = row.get("activity_type")
    return kind not in DATED_TYPES and kind not in NON_TEACHING_TYPES


def _merge(rows: Iterable[Mapping[str, Any]]) -> Sitting:
    """Rows already known to be one class, as one sitting."""
    rows = sorted(rows, key=lambda r: r["id"])
    first = rows[0]
    return Sitting(
        course=first["course"],
        type=first.get("activity_type") or UNSPECIFIED_TYPE,
        day=first["day"],
        start=first["start_min"],
        end=first["end_min"],
        weeks=frozenset(first.get("weeks") or ()),
        rooms=tuple(sorted({r["room"] for r in rows if r.get("room")})),
        ids=tuple(r["id"] for r in rows),
        key=heat_class_key(first),
    )


def sittings(rows: Iterable[Mapping[str, Any]]) -> dict[str, list[list[Sitting]]]:
    """
    Each course's weekly classes as option groups: one list per activity type.

    Groups are in type order and sittings in timetable order, so nothing
    depends on the order the database returned rows in. A course with no
    weekly classes is absent, never present with no groups.
    """
    by_class: dict[tuple[str, str, tuple], list[Mapping[str, Any]]] = defaultdict(list)
    for r in rows:
        if _weekly(r):
            kind = r.get("activity_type") or UNSPECIFIED_TYPE
            by_class[(r["course"], kind, heat_class_key(r))].append(r)

    grouped: dict[str, dict[str, list[Sitting]]] = defaultdict(lambda: defaultdict(list))
    for (course, kind, _), members in by_class.items():
        grouped[course][kind].append(_merge(members))
    return {
        course: [sorted(types[k], key=Sitting.order) for k in sorted(types)]
        for course, types in grouped.items()
    }


def overlaps(a: Sitting, b: Sitting) -> bool:
    """
    Same day, times intersect, and a teaching week in common.

    The builder's `eventsCollide`, checked against the same fixture
    (tests/fixtures/overlap_cases.json). No weeks means every week.
    """
    if a.day != b.day or not (a.start < b.end and b.start < a.end):
        return False
    return not a.weeks or not b.weeks or not a.weeks.isdisjoint(b.weeks)


def clashes(a: Sitting, b: Sitting) -> bool:
    """Overlapping and not the same class: a block taught together never clashes."""
    return a.key != b.key and overlaps(a, b)


def _flat(groups: Sequence[Sequence[Sitting]]) -> list[Sitting]:
    return [s for g in groups for s in g]


def clash_free_choice(
    x: Sequence[Sequence[Sitting]], y: Sequence[Sequence[Sitting]]
) -> list[Sitting] | None:
    """
    One sitting per group of both courses with no clash between them, or None.

    Only clashes between the two courses count: a course whose own lecture
    and lab collide has a problem the builder shows, and it says nothing about
    the other course.

    Exact, by backtracking. Groups with a sitting that clashes with nothing
    are settled first and leave the search; the rest are tried smallest
    domain first, and choosing a sitting strikes the other course's sittings
    it clashes with, so a dead end is found at the group that causes it.
    BIOL 0100 has 6,300 one-per-group combinations and is decided this way
    without walking them.
    """
    others = _flat(y)
    blocked: dict[int, set[int]] = defaultdict(set)
    for a in _flat(x):
        for b in others:
            if clashes(a, b):
                blocked[id(a)].add(id(b))
                blocked[id(b)].add(id(a))

    choice: list[Sitting] = []
    open_groups: list[list[Sitting]] = []
    for group in [*x, *y]:
        free = next((s for s in group if not blocked[id(s)]), None)
        if free is not None:
            choice.append(free)
        else:
            open_groups.append(list(group))

    def search(domains: list[list[Sitting]]) -> list[Sitting] | None:
        if not domains:
            return []
        i = min(range(len(domains)), key=lambda k: len(domains[k]))
        rest = domains[:i] + domains[i + 1:]
        for s in domains[i]:
            struck = blocked[id(s)]
            pruned = [[t for t in d if id(t) not in struck] for d in rest]
            if any(not d for d in pruned):
                continue
            found = search(pruned)
            if found is not None:
                return [s, *found]
        return None

    found = search(open_groups)
    if found is None:
        return None
    return choice + found


def overlapping(
    x: Sequence[Sequence[Sitting]], y: Sequence[Sequence[Sitting]]
) -> list[tuple[Sitting, Sitting]]:
    """Every pair of sittings, one from each course, that overlap, in timetable order."""
    pairs = [(a, b) for a in _flat(x) for b in _flat(y) if overlaps(a, b)]
    return sorted(pairs, key=lambda p: (p[0].order(), p[1].order()))


def pair_verdict(x: Sequence[Sequence[Sitting]], y: Sequence[Sequence[Sitting]]) -> str:
    """`clear`, `shared`, `avoidable` or `unavoidable` (CLASH-SPEC.md section 4)."""
    touching = overlapping(x, y)
    if not touching:
        return CLEAR
    if all(a.key == b.key for a, b in touching):
        return SHARED
    return AVOIDABLE if clash_free_choice(x, y) is not None else UNAVOIDABLE


def subject_level(code: str) -> tuple[str, str] | None:
    """`COMP 2601` is ("COMP", "2"); a code without a subject and level is None."""
    match = _SUBJECT_LEVEL.match(code)
    return match.groups() if match else None


def neighbourhoods(codes: Iterable[str]) -> dict[tuple[str, str], list[str]]:
    """Codes grouped by subject and level, the matrix's default neighbourhood."""
    hoods: dict[tuple[str, str], list[str]] = defaultdict(list)
    for code in sorted(set(codes)):
        key = subject_level(code)
        if key:
            hoods[key].append(code)
    return dict(hoods)


def matrix(groups: Mapping[str, Sequence[Sequence[Sitting]]], codes: Iterable[str]) -> Matrix:
    """Every pair of `codes` judged once; codes without weekly classes listed apart."""
    asked = sorted(set(codes))
    present = tuple(c for c in asked if c in groups)
    return Matrix(
        codes=present,
        without_classes=tuple(c for c in asked if c not in groups),
        verdicts={(x, y): pair_verdict(groups[x], groups[y]) for x, y in combinations(present, 2)},
    )


def neighbourhood_verdicts(
    groups: Mapping[str, Sequence[Sequence[Sitting]]],
) -> dict[tuple[str, str], str]:
    """Every same-subject-and-level pair in a publication, judged."""
    verdicts: dict[tuple[str, str], str] = {}
    for codes in neighbourhoods(groups).values():
        verdicts.update(matrix(groups, codes).verdicts)
    return verdicts


def room_double_bookings(rows: Iterable[Mapping[str, Any]]) -> list[DoubleBooking]:
    """
    Two courses' weekly classes clashing in one real room.

    Real rooms are `free_rooms.is_study_space`: remote teaching and
    placeholder venues are not rooms anyone can be double-booked into, and
    they were over 1,400 of semester 1's overlaps. Identical times count
    when the classes are different blocks.
    """
    by_room: dict[str, dict[tuple, list[Mapping[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for r in rows:
        if _weekly(r) and is_study_space(r.get("room")):
            by_room[r["room"]][(r["course"], heat_class_key(r))].append(r)

    bookings: list[DoubleBooking] = []
    for room in sorted(by_room):
        held = sorted((_merge(m) for m in by_room[room].values()), key=lambda s: (s.order(), s.course))
        for a, b in combinations(held, 2):
            if a.course != b.course and clashes(a, b):
                bookings.append(DoubleBooking(room, a, b, _shared_weeks(a, b)))
    return bookings


def _shared_weeks(a: Sitting, b: Sitting) -> frozenset[int]:
    """The builder's `sharedWeeks`: no weeks on one side means the other's."""
    if not a.weeks or not b.weeks:
        return a.weeks or b.weeks
    return a.weeks & b.weeks


def unplaced_overlaps(rows: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """
    Different courses' weekly classes clashing where there is no real room:
    `remote` (Remote Teaching) and `placeholder` (no room, or a venue still to
    be advised). Counted so the rooms page can say how many it left out, not
    listed: over 1,400 of semester 1's overlaps were these, and none is a room
    anyone can be double-booked into.
    """
    by_place: dict[str, dict[tuple, list[Mapping[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for r in rows:
        room = r.get("room")
        if _weekly(r) and not is_study_space(room):
            by_place[(room or "").strip()][(r["course"], heat_class_key(r))].append(r)

    counts = {"remote": 0, "placeholder": 0}
    for place, classes in by_place.items():
        kind = "remote" if place.lower().startswith("remote") else "placeholder"
        held = [_merge(m) for m in classes.values()]
        counts[kind] += sum(
            1 for a, b in combinations(held, 2) if a.course != b.course and clashes(a, b)
        )
    return {kind: n for kind, n in counts.items() if n}


def slot_pressure(
    groups: Mapping[str, Sequence[Sequence[Sitting]]],
    verdicts: Mapping[tuple[str, str], str],
) -> dict[tuple[str, int], int]:
    """
    Clashing pairs per weekday hour: where in the week clashes come from.

    A pair counts once in every hour one of its clashes touches, however many
    of its sittings clash there. Only `avoidable` and `unavoidable` pairs
    count; `shared` is a class taught together.
    """
    pressure: dict[tuple[str, int], int] = defaultdict(int)
    for (x, y), verdict in verdicts.items():
        if verdict not in CLASHING:
            continue
        cells: set[tuple[str, int]] = set()
        for a in _flat(groups[x]):
            for b in _flat(groups[y]):
                if not clashes(a, b):
                    continue
                lo, hi = max(a.start, b.start), min(a.end, b.end)
                first = max(lo // 60, PRESSURE_START_HOUR)
                last = min(-(-hi // 60), PRESSURE_END_HOUR)
                cells.update((a.day, hour) for hour in range(first, last))
        for cell in cells:
            pressure[cell] += 1
    return dict(pressure)


def unavoidable_pairs(verdicts: Mapping[tuple[str, str], str]) -> frozenset[tuple[str, str]]:
    """The pairs that can never both be taken."""
    return frozenset(pair for pair, verdict in verdicts.items() if verdict == UNAVOIDABLE)


def history(
    publications: Sequence[tuple[Mapping[str, Any], frozenset[tuple[str, str]]]],
) -> History:
    """
    What a term's republishes did to its unavoidable pairs.

    `publications` is every loaded publication of the term, oldest first,
    each with its unavoidable pairs. Semester 1 2026/27, first to current:
    27 resolved, 18 introduced, 97 unchanged through all 16 publications.
    A pair that lapses and comes back is neither resolved nor unchanged.
    """
    if not publications:
        raise ValueError("a history needs at least one publication")
    steps = tuple(
        Step(publication=now, introduced=tuple(sorted(after - before)),
             resolved=tuple(sorted(before - after)))
        for (_, before), (now, after) in zip(publications, publications[1:])
    )
    first, current = publications[0][1], publications[-1][1]
    return History(
        first=publications[0][0],
        current=publications[-1][0],
        steps=steps,
        resolved=tuple(sorted(first - current)),
        introduced=tuple(sorted(current - first)),
        unchanged=tuple(sorted(frozenset.intersection(*(pairs for _, pairs in publications)))),
    )
