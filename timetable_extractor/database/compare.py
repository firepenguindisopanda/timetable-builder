"""
Two terms side by side: how busy each is and how they differ (COMPARE-SPEC.md).

The measures are pure functions over one publication's rows, so the page, the
tests and a one-off script count the same way. They count a class as the heat
grid does (`heat_class_key`): a block listing several courses or rooms is one
class however many rows store it. A term is read at a point (`first` or
`current`, `terms.publication_for`), and both sides of a comparison are read
at the same one: semester 1 as it stood in November against semester 2's
draft read semester 2 as 2% busier, and as first published 1.4% quieter.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any, Iterable

import psycopg

from timetable_extractor.database.explore_queries import (
    DAY_END_HOUR,
    DAY_ORDER,
    DAY_START_HOUR,
    REMOTE_ROOM_PREFIX,
    heat_class_key,
    heat_matrix,
)

#: Two terms whose typical weeks are within this share of each other are
#: "about the same". The semester 2 draft and semester 1 as first published
#: differ by 1.4%, inside what a draft's later edits move (decision 4).
SAME_BAND = 0.05

#: How many activity types the mix names before the rest become "other".
MIX_SIZE = 6

#: The faculty row for courses the index files under none: 88 of semester 1's
#: courses and 62 of semester 2's on 27 Nov 2026.
NO_FACULTY = "No faculty in the index"

#: How CELCAT's index names that faculty. It is a real `faculties` row (143
#: courses on 29 Nov 2026), so it would otherwise sit in the table as a
#: faculty called "[None]".
INDEX_NO_FACULTY = "[None]"

#: How the headline names the point both terms were read at.
POINT_WORDS = {"first": "each as first published", "current": "each as it stands"}


@dataclass(frozen=True)
class Profile:
    """One publication's measures (COMPARE-SPEC.md section 4)."""

    #: The term's teaching weeks, which every per-week figure divides by.
    weeks: int
    rows: int
    classes: int
    #: Classes running in a typical teaching week (mean over the term's weeks).
    classes_per_week: float
    #: The same, weighted by each class's length in hours.
    class_hours_per_week: float
    #: `heat_matrix`: classes on campus per (day, hour) in a typical week.
    heat: dict[tuple[str, int], int]
    #: (day, hour, classes) of the busiest heat cell, or None with no classes.
    busiest: tuple[str, int, int] | None
    #: Classes running in each teaching week, week 1 first.
    classes_by_week: tuple[int, ...]
    #: Heat summed by weekday, in timetable order.
    day_load: dict[str, int]
    courses: frozenset[str]
    #: Classes per activity type, the `MIX_SIZE` largest then "Other".
    activity_mix: dict[str, int]
    #: Courses per faculty, largest first, `NO_FACULTY` for the unfiled.
    faculties: dict[str, int]
    rooms_used: int
    #: Share of rows with no room or "Venue to be advised".
    room_missing_share: float
    #: Share of classes taught remotely.
    remote_share: float
    #: Share of rows naming a lecturer.
    staff_named_share: float


def publication_rows(conn: psycopg.Connection, publication_id: int) -> list[dict[str, Any]]:
    """
    One publication's sessions with what `profile` reads.

    By publication id rather than term, because a comparison reads a term's
    first publication as well as its current one. The id comes from
    `terms.publication_for`, so a caller still names the term.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT s.id, s.day::text AS day, s.start_min, s.end_min,
                   s.activity_type, s.stream_label, s.weeks_raw, s.weeks,
                   s.raw_text, r.code AS room, c.code AS course,
                   f.name AS faculty,
                   EXISTS (SELECT 1 FROM session_staff ss WHERE ss.session_id = s.id)
                                       AS has_staff
              FROM sessions s
              JOIN courses c         ON c.id = s.course_id
              LEFT JOIN rooms r      ON r.id = s.room_id
              LEFT JOIN faculties f  ON f.id = c.faculty_id
             WHERE s.publication_id = %s
            """,
            (publication_id,),
        )
        columns = [c.name for c in cur.description or ()]
        return [dict(zip(columns, row)) for row in cur.fetchall()]


def _is_remote(room: str | None) -> bool:
    return (room or "").strip().lower().startswith(REMOTE_ROOM_PREFIX)


def _room_missing(room: str | None) -> bool:
    return not room or "to be advised" in room.lower()


def _faculty(name: str | None) -> str:
    if not name or name.strip() == INDEX_NO_FACULTY:
        return NO_FACULTY
    return name


def _weeks_run(row: dict[str, Any], weeks: int) -> set[int]:
    return {w for w in (row.get("weeks") or ()) if 1 <= w <= weeks}


def profile(rows: Iterable[dict[str, Any]], weeks: int) -> Profile:
    """
    Every measure for one publication's rows, in a term of `weeks` weeks.

    A class running in weeks 1 to 6 of a 12-week term adds half a class to
    the typical week; in a 13-week term week 13 counts and a week-13 class
    adds a thirteenth. Remote classes count as classes but stay off the heat
    grid, which is about the campus.
    """
    rows = list(rows)
    classes: dict[tuple, dict[str, Any]] = {}
    for row in rows:
        classes.setdefault(heat_class_key(row), row)

    by_week: Counter[int] = Counter()
    class_weeks = 0
    class_hours = 0.0
    for cls in classes.values():
        run = _weeks_run(cls, weeks)
        by_week.update(run)
        class_weeks += len(run)
        class_hours += (cls["end_min"] - cls["start_min"]) / 60 * len(run)

    heat = heat_matrix(rows, weeks)
    busiest = max(heat.items(), key=lambda kv: kv[1], default=None)
    day_load: Counter[str] = Counter()
    for (day, _hour), count in heat.items():
        day_load[day] += count

    mix = Counter(cls.get("activity_type") or "Untyped" for cls in classes.values())
    named = dict(mix.most_common(MIX_SIZE))
    other = sum(mix.values()) - sum(named.values())
    if other:
        named["Other"] = other

    faculty_of = {row["course"]: _faculty(row.get("faculty")) for row in rows}
    faculties = Counter(faculty_of.values())

    total_rows = len(rows) or 1
    total_classes = len(classes) or 1
    return Profile(
        weeks=weeks,
        rows=len(rows),
        classes=len(classes),
        classes_per_week=class_weeks / weeks,
        class_hours_per_week=class_hours / weeks,
        heat=heat,
        busiest=(busiest[0][0], busiest[0][1], busiest[1]) if busiest else None,
        classes_by_week=tuple(by_week.get(w, 0) for w in range(1, weeks + 1)),
        day_load={day: day_load[day] for day in DAY_ORDER if day_load.get(day)},
        courses=frozenset(row["course"] for row in rows),
        activity_mix=named,
        faculties=dict(faculties.most_common()),
        rooms_used=len({row["room"] for row in rows if row.get("room")}),
        room_missing_share=sum(_room_missing(r.get("room")) for r in rows) / total_rows,
        remote_share=sum(_is_remote(c.get("room")) for c in classes.values()) / total_classes,
        staff_named_share=sum(bool(r.get("has_staff")) for r in rows) / total_rows,
    )


@dataclass(frozen=True)
class Comparison:
    """Term B against term A, both read at the same point."""

    a: Profile
    b: Profile
    #: B's typical week against A's, as a fraction: 0.02 is 2% more in B.
    classes_change: float | None
    class_hours_change: float | None
    in_both: frozenset[str]
    a_only: frozenset[str]
    b_only: frozenset[str]
    #: B minus A per heat cell, over every cell either term uses.
    heat_difference: dict[tuple[str, int], int]
    headline: str


def _change(a: float, b: float) -> float | None:
    return (b - a) / a if a else None


def headline(change: float | None, a_label: str, b_label: str, at: str) -> str:
    """
    The page's one sentence (decision 4).

    "About as many" inside `SAME_BAND`, else the rounded percentage and its
    direction, always naming the point both terms were read at.
    """
    point = POINT_WORDS.get(at, at)
    if change is None:
        return f"{a_label} has no classes to compare with {b_label} ({point})."
    if abs(change) < SAME_BAND:
        return f"{b_label} runs about as many classes a week as {a_label}, {point}."
    direction = "more" if change > 0 else "fewer"
    return (
        f"{b_label} runs about {round(abs(change) * 100)}% {direction} classes "
        f"a week than {a_label}, {point}."
    )


def compare(a: Profile, b: Profile, a_label: str, b_label: str, at: str) -> Comparison:
    """B against A: changes, course overlap, the heat difference, the headline."""
    change = _change(a.classes_per_week, b.classes_per_week)
    cells = set(a.heat) | set(b.heat)
    return Comparison(
        a=a,
        b=b,
        classes_change=change,
        class_hours_change=_change(a.class_hours_per_week, b.class_hours_per_week),
        in_both=a.courses & b.courses,
        a_only=a.courses - b.courses,
        b_only=b.courses - a.courses,
        heat_difference={cell: b.heat.get(cell, 0) - a.heat.get(cell, 0) for cell in cells},
        headline=headline(change, a_label, b_label, at),
    )


# Shaped for the page (COMPARE-SPEC.md section 5)


def difference_grid(difference: dict[tuple[str, int], int]) -> dict[str, Any]:
    """
    The heat difference as a dense day x hour grid, as `heat_grid` lays out
    one term's: each cell's B minus A, whether B has more or fewer, and a
    band from 1 to 5 scaled to the largest difference either way, so a
    reader compares cells by eye rather than by a gradient.
    """
    hours = list(range(DAY_START_HOUR, DAY_END_HOUR + 1))
    widest = max((abs(v) for v in difference.values()), default=0)

    def cell(day: str, hour: int) -> dict[str, Any]:
        value = difference.get((day, hour), 0)
        level = 0 if not value or not widest else max(1, min(5, -(-abs(value) * 5 // widest)))
        return {
            "hour": hour,
            "value": value,
            "sign": "more" if value > 0 else "fewer" if value < 0 else "same",
            "level": level,
        }

    rows = [{"day": day, "cells": [cell(day, h) for h in hours]} for day in DAY_ORDER]
    return {"hours": hours, "rows": rows, "widest": widest}


def week_bars(a: Iterable[int], b: Iterable[int]) -> list[dict[str, Any]]:
    """
    Classes by week for both terms, aligned on week number, each bar a share
    of the busiest week either term has. A week only one term has (semester
    2's week 13) shows the other as None rather than as an empty week.
    """
    a, b = list(a), list(b)
    tallest = max(a + b, default=0) or 1
    bars = []
    for week in range(1, max(len(a), len(b)) + 1):
        in_a = a[week - 1] if week <= len(a) else None
        in_b = b[week - 1] if week <= len(b) else None
        bars.append({
            "week": week,
            "a": in_a,
            "b": in_b,
            "a_pct": round(100 * in_a / tallest, 1) if in_a is not None else None,
            "b_pct": round(100 * in_b / tallest, 1) if in_b is not None else None,
        })
    return bars


#: Rows a side-by-side table keeps last, whatever their size.
TRAILING_ROWS = ("Other", NO_FACULTY)


def side_by_side(a: dict[str, int], b: dict[str, int]) -> list[tuple[str, int, int]]:
    """
    Two count tables as one: (name, in A, in B), largest first by the two
    together, with "Other" and the unfiled faculty last.
    """
    names = set(a) | set(b)
    ordered = sorted(
        names,
        key=lambda n: (n in TRAILING_ROWS, -(a.get(n, 0) + b.get(n, 0)), n),
    )
    return [(name, a.get(name, 0), b.get(name, 0)) for name in ordered]


__all__ = [
    "MIX_SIZE",
    "NO_FACULTY",
    "SAME_BAND",
    "Comparison",
    "Profile",
    "compare",
    "difference_grid",
    "headline",
    "profile",
    "publication_rows",
    "side_by_side",
    "week_bars",
]
