"""
Read-only queries backing the public timetable explorer.

Everything here reads one term's current publication, named by the caller
(`terms.py`), and never writes. The explorer is the student-facing view of the warehouse, so these
queries are shaped for display rather than analysis: they pre-join names,
pre-format times, and collapse a term's teaching weeks into a bitmask that
the front end can render as a week meter without shipping a boolean per week.

On the week bitmask: `weeks` in the database is SMALLINT[] holding week numbers
1-12 (1-13 in semester 2). On the wire that becomes a single integer where bit 0 is week 1, so
"W1-W7, W9-W12" is 0b111101111111. It keeps the course index payload small and
makes "does this run in week 8" a bit test in JavaScript.
"""

from __future__ import annotations

import statistics
from typing import Any, Iterable

import psycopg

from timetable_extractor.constants import DEFAULT_SOURCE
from timetable_extractor.database.terms import (
    IN_TERM,
    TERM_PUBLICATION,
    in_term,
    TermKey,
    params,
    total_weeks,
)

# Course-code matching lives with the rest of the course-code handling. It is
# re-exported below because the explorer and the timetable API both reach for
# it through this module.
from timetable_extractor.database.courses import (
    build_code_index,
    normalise_course_code,
    published_code_candidates,
    resolve_published_code,
)

#: Semester 1's teaching weeks, the bound before terms existed. A term's own
#: count is `terms.total_weeks(term)`; this stays for `explore.js`'s literal
#: and the callers that predate terms. CLAUDE.md, "TOTAL_WEEKS is 12".
TOTAL_WEEKS = 12

# Declaration order of the day_of_week enum, so Monday sorts first.
DAY_ORDER = [
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
]

# Earliest and latest hour any class starts or ends, from the corpus. Used to
# bound the campus heat grid so it does not render 24 mostly-empty rows.
DAY_START_HOUR = 8
DAY_END_HOUR = 20


def weeks_to_mask(weeks: list[int] | None, weeks_in_term: int = TOTAL_WEEKS) -> int:
    """
    Pack week numbers into a bitmask; bit 0 is week 1.

    Bounded by the term's weeks, so semester 2's week 13 is bit 12 and not
    dropped as noise, as it was when every term had 12.
    """
    if not weeks:
        return 0
    mask = 0
    for week in weeks:
        if 1 <= week <= weeks_in_term:
            mask |= 1 << (week - 1)
    return mask


def week_layout(sessions: list[dict[str, Any]]) -> dict[str, Any]:
    """
    Turn a list of sessions into a positioned week grid.

    Two things a naive hour-per-cell grid gets wrong, both of which matter on a
    timetable: a four-hour lab has to *look* four hours long, and parallel
    streams in different rooms have to sit side by side rather than on top of
    one another. So each session is given a vertical offset and height in
    minutes, and overlapping sessions are packed into lanes across the width of
    their day.
    """
    if not sessions:
        return {"days": [], "hours": [], "first_min": 0, "total_min": 0}

    first_min = min(s["start_min"] for s in sessions) // 60 * 60
    last_min = -(-max(s["end_min"] for s in sessions) // 60) * 60

    days = []
    for day in DAY_ORDER:
        in_day = sorted(
            (s for s in sessions if s["day"] == day),
            key=lambda s: (s["start_min"], s["end_min"]),
        )
        if not in_day:
            continue

        # Width is decided per cluster of overlapping classes, not per day.
        # Otherwise one crowded hour - five parallel lectures at 16:00 - would
        # narrow every other class that day down with it.
        placed: list[dict[str, Any]] = []
        cluster: list[dict[str, Any]] = []
        lane_ends: list[int] = []
        cluster_end = -1
        widest = 1

        def close_cluster() -> None:
            nonlocal widest
            if not cluster:
                return
            lanes = len(lane_ends)
            widest = max(widest, lanes)
            for entry in cluster:
                entry["left_pct"] = round(entry["lane"] * 100 / lanes, 4)
                entry["width_pct"] = round(100 / lanes, 4)
            placed.extend(cluster)

        for session in in_day:
            if session["start_min"] >= cluster_end:
                close_cluster()
                cluster, lane_ends, cluster_end = [], [], -1

            lane = next(
                (i for i, end in enumerate(lane_ends) if end <= session["start_min"]),
                len(lane_ends),
            )
            if lane == len(lane_ends):
                lane_ends.append(session["end_min"])
            else:
                lane_ends[lane] = session["end_min"]

            cluster.append(
                {
                    "session": session,
                    "lane": lane,
                    "top_min": session["start_min"] - first_min,
                    "height_min": session["end_min"] - session["start_min"],
                }
            )
            cluster_end = max(cluster_end, session["end_min"])

        close_cluster()
        days.append({"day": day, "lanes": widest, "blocks": placed})

    return {
        "days": days,
        "hours": list(range(first_min // 60, last_min // 60)),
        "first_min": first_min,
        "total_min": last_min - first_min,
    }


def course_codes(conn: psycopg.Connection, term: TermKey) -> list[str]:
    """Every course code in the term's current publication, as published."""
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT DISTINCT course_code
              FROM term_sessions
             WHERE {IN_TERM}
             ORDER BY course_code
            """,
            params(term),
        )
        return [row[0] for row in cur.fetchall()]


def _rows(cur: psycopg.Cursor) -> list[dict[str, Any]]:
    """Cursor rows as dicts, using the column names the query declared."""
    columns = [c.name for c in cur.description or ()]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


# Provenance


def freshness(conn: psycopg.Connection, term: TermKey) -> dict[str, Any]:
    """
    Everything needed to tell a student whether the timetable is current.

    Three timestamps matter and they mean different things:

    * `published_at`  - when UWI last republished the timetable
    * `imported_at`   - when we last loaded that publication into the warehouse
    * `checked_at`    - when we last asked the server whether anything changed

    A page that shows only the first cannot distinguish "UWI has not changed
    it" from "we stopped looking three weeks ago", which is exactly the failure
    a freshness indicator exists to prevent.

    For the term's current publication, and the checks of the source it came
    from: a change found in the inspection copy is not news about semester 1.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, published_at, http_last_modified,
                   discovered_at AS imported_at, resource_count, source, stage
              FROM term_publication
             WHERE academic_year = %(year)s AND semester = %(semester)s
            """,
            params(term),
        )
        publication = (_rows(cur) or [{}])[0]

        cur.execute(
            """
            SELECT started_at AS checked_at, index_changed, publication_id,
                   pdfs_changed, note
              FROM sync_runs
             WHERE source = %s
             ORDER BY started_at DESC
             LIMIT 1
            """,
            # The source this term's timetable comes from. Before sources
            # existed every check was root's. SEMESTERS-SPEC.md 7.1.
            (publication.get("source") or DEFAULT_SOURCE,),
        )
        last_check = (_rows(cur) or [{}])[0]

        cur.execute("SELECT count(*) FROM sync_runs")
        check_count = (cur.fetchone() or [0])[0]

        cur.execute("SELECT count(*) FROM publications")
        publication_count = (cur.fetchone() or [0])[0]

    # A check that saw a new index but did not attach a publication means the
    # site changed and we have not pulled it yet. Worth saying out loud: the
    # data on screen is provably behind.
    update_pending = bool(
        last_check.get("index_changed")
        and last_check.get("publication_id") != publication.get("id")
    )

    return {
        # The builder saves this alongside a student's timetable so it can tell
        # them the warehouse moved underneath it rather than silently serving
        # last semester's rooms.
        "publication_id": publication.get("id"),
        "published_at": publication.get("published_at"),
        "http_last_modified": publication.get("http_last_modified"),
        "imported_at": publication.get("imported_at"),
        "resource_count": publication.get("resource_count") or 0,
        "checked_at": last_check.get("checked_at"),
        "update_pending": update_pending,
        "check_count": check_count,
        "publication_count": publication_count,
        "stage": publication.get("stage"),
    }


def publication_identity(conn: psycopg.Connection, term: TermKey) -> dict[str, Any] | None:
    """
    Which publication is current, and which load of it.

    For `/api/timetable/publication`. A client keeping its own copy treats
    (publication_id, revision) as the identity of the data: `--replace`
    rewrites the sessions under the same id and bumps the revision.

    None when no publication has sessions yet. Read uncached by the route, so
    it reuses `freshness` for the sync fields rather than a second reading of
    "update pending".
    """
    fresh = freshness(conn, term)
    publication_id = fresh["publication_id"]
    if publication_id is None:
        return None
    with conn.cursor() as cur:
        cur.execute(
            "SELECT load_revision, loaded_at, stage FROM publications WHERE id = %s",
            (publication_id,),
        )
        revision, loaded_at, stage = cur.fetchone() or (None, None, None)
    return {
        "publication_id": publication_id,
        "revision": revision,
        "published_at": fresh["published_at"],
        "loaded_at": loaded_at,
        "resource_count": fresh["resource_count"],
        "checked_at": fresh["checked_at"],
        "update_pending": fresh["update_pending"],
        "stage": stage,
    }


def overview(conn: psycopg.Connection, term: TermKey) -> dict[str, Any]:
    """Headline counts for the term's current publication."""
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT count(*)                                    AS sessions,
                   count(DISTINCT course_code)                 AS courses,
                   count(DISTINCT room)  FILTER (WHERE room IS NOT NULL)
                                                               AS rooms,
                   count(DISTINCT faculty) FILTER (WHERE faculty IS NOT NULL)
                                                               AS faculties,
                   count(DISTINCT department) FILTER (WHERE department IS NOT NULL)
                                                               AS departments
              FROM term_sessions
             WHERE {IN_TERM}
            """,
            params(term),
        )
        stats = (_rows(cur) or [{}])[0]

        cur.execute(
            f"""
            SELECT count(DISTINCT st.name)
              FROM session_staff ss
              JOIN staff st ON st.id = ss.staff_id
              JOIN sessions s ON s.id = ss.session_id
             WHERE s.publication_id = {TERM_PUBLICATION}
            """,
            params(term),
        )
        stats["staff"] = (cur.fetchone() or [0])[0]

        # How many sessions more than one PDF agreed on. The merge across
        # course, room and staff timetables is what makes this dataset richer
        # than any single view of it, so it is worth surfacing.
        cur.execute(
            f"""
            SELECT count(*) FROM (
                SELECT ss.session_id
                  FROM session_sources ss
                  JOIN sessions s ON s.id = ss.session_id
                 WHERE s.publication_id = {TERM_PUBLICATION}
                 GROUP BY ss.session_id
                HAVING count(*) > 1
            ) t
            """,
            params(term),
        )
        stats["cross_confirmed"] = (cur.fetchone() or [0])[0]

    return stats


#: A weekday carrying this many times the median weekday's classes is not a
#: busy Tuesday, it is a parsing fault. Calibrated against the "deW" bug, where
#: unrecognised Wednesday labels pushed that day's classes onto Tuesday and
#: produced a ratio of 2.3.
DAY_SKEW_THRESHOLD = 1.8


def day_distribution(conn: psycopg.Connection, term: TermKey) -> dict[str, Any]:
    """
    Classes per weekday, with a skew check.

    This is the cheapest possible smoke test for the failure mode that hurt
    most: a day label the parser does not recognise leaves no row for that day,
    and every class in it silently lands on the day above. The counts stay
    plausible per-PDF and only the corpus-wide histogram gives it away.
    """
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT day::text AS day, count(*) AS sessions
              FROM term_sessions
             WHERE {IN_TERM}
             GROUP BY day
             ORDER BY day
            """,
            params(term),
        )
        counts = {r["day"]: r["sessions"] for r in _rows(cur)}

    weekdays = DAY_ORDER[:5]
    weekday_counts = sorted(counts.get(d, 0) for d in weekdays)
    median = weekday_counts[len(weekday_counts) // 2] if weekday_counts else 0

    busiest = max(weekdays, key=lambda d: counts.get(d, 0), default=None)
    quietest = min(weekdays, key=lambda d: counts.get(d, 0), default=None)
    ratio = round(counts.get(busiest, 0) / median, 2) if median else None

    return {
        "counts": {day: counts.get(day, 0) for day in DAY_ORDER},
        "weekday_median": median,
        "busiest_weekday": busiest,
        "quietest_weekday": quietest,
        "skew_ratio": ratio,
        "skewed": bool(ratio and ratio > DAY_SKEW_THRESHOLD),
    }


#: CELCAT writes an online class's venue as "Remote Teaching". It is not on
#: campus, so the heat grid leaves it out. A class with no published room is
#: kept: its venue is unknown, not elsewhere.
REMOTE_ROOM_PREFIX = "remote"


def heat_class_key(row: dict[str, Any]) -> tuple:
    """
    One teaching event, however many rows store it.

    The loader writes a block that lists several courses as one row per
    course, and one that lists several rooms as one row per room, so a single
    lab could be ten rows. Rows from the same block at the same time are one
    class: the rule `merge_block_rooms` already applies for the builder. A row
    with no block text never merges. Public so `compare.py` counts a class
    exactly as the heat grid does.
    """
    if not row.get("raw_text"):
        return ("row", row["id"])
    return (
        row["day"], row["start_min"], row["end_min"], row.get("activity_type"),
        row.get("stream_label"), row.get("weeks_raw"), row["raw_text"],
    )


def heat_matrix(
    rows: Iterable[dict[str, Any]], weeks_in_term: int = TOTAL_WEEKS
) -> dict[tuple[str, int], int]:
    """
    Distinct classes on campus per (day, hour) in a typical teaching week.

    The grid used to count stored rows across the whole semester, and on
    publication 12 it said "peak 190 at once" for Monday 5pm when 126 classes
    run then in a typical week and the room timetables show 128 rooms in use
    (HEATMAP-VALIDATION-SPEC.md). It counted a shared lecture once per course
    code and a class once per room, counted a week-8 exam as if it ran every
    week, and counted Remote Teaching as campus.

    So rows collapse to classes, remote classes are dropped, each teaching
    week is counted on its own, and a cell is the median over the weeks,
    rounded half up. The median needs no list of exam-like types: a one-off
    runs in one week and falls out, and two labs alternating weeks fill one
    slot every week. A class counts in every hour it overlaps, within
    DAY_START_HOUR to DAY_END_HOUR. The median runs over the term's own
    weeks, 13 in semester 2.
    """
    classes: dict[tuple, dict[str, Any]] = {}
    for row in rows:
        room = (row.get("room") or "").strip().lower()
        if room.startswith(REMOTE_ROOM_PREFIX):
            continue
        classes.setdefault(heat_class_key(row), row)

    weeks = range(1, weeks_in_term + 1)
    per_week: dict[int, dict[tuple[str, int], int]] = {w: {} for w in weeks}
    for cls in classes.values():
        first = max(cls["start_min"] // 60, DAY_START_HOUR)
        last = min((cls["end_min"] - 1) // 60, DAY_END_HOUR)
        for week in set(cls.get("weeks") or ()):
            if week not in per_week:
                continue
            counts = per_week[week]
            for hour in range(first, last + 1):
                cell = (cls["day"], hour)
                counts[cell] = counts.get(cell, 0) + 1

    cells = {cell for counts in per_week.values() for cell in counts}
    matrix = {}
    for cell in cells:
        median = statistics.median(per_week[w].get(cell, 0) for w in weeks)
        typical = int(median + 0.5)
        if typical:
            matrix[cell] = typical
    return matrix


def heat_grid(matrix: dict[tuple[str, int], int]) -> dict[str, Any]:
    """
    The page's day x hour grid from `heat_matrix`, dense so the template
    renders it without filling gaps, with each cell's shading band.
    """
    hours = list(range(DAY_START_HOUR, DAY_END_HOUR + 1))
    peak = max(matrix.values(), default=0)

    # Five discrete bands rather than a continuous ramp, so a reader can
    # compare two slots by eye instead of guessing at a gradient.
    def level(value: int) -> int:
        if not value or not peak:
            return 0
        return max(1, min(5, -(-value * 5 // peak)))

    rows = [
        {
            "day": day,
            "cells": [
                {"hour": hour, "count": matrix.get((day, hour), 0),
                 "level": level(matrix.get((day, hour), 0))}
                for hour in hours
            ],
        }
        for day in DAY_ORDER
    ]
    return {"days": DAY_ORDER, "hours": hours, "rows": rows, "peak": peak}


def campus_heat(conn: psycopg.Connection, term: TermKey) -> dict[str, Any]:
    """Classes on campus per weekday hour in a typical week (`heat_matrix`)."""
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT s.id, s.day::text AS day, s.start_min, s.end_min,
                   s.activity_type, s.stream_label, s.weeks_raw, s.weeks,
                   s.raw_text, r.code AS room
              FROM sessions s
              LEFT JOIN rooms r ON r.id = s.room_id
             WHERE s.publication_id = {TERM_PUBLICATION}
            """,
            params(term),
        )
        rows = _rows(cur)
    return heat_grid(heat_matrix(rows, total_weeks(term)))


# Course index and detail


def course_index(conn: psycopg.Connection, term: TermKey) -> list[dict[str, Any]]:
    """
    Every course with the aggregates the explorer filters and searches on.

    The whole index is small enough (about 1,100 rows) to ship to the browser
    once, which is why searching and filtering the list needs no server round
    trip. Rooms and staff are included so one search box can match a course
    code, a room, or a lecturer's name.
    """
    publication = TERM_PUBLICATION
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT c.code,
                   c.title,
                   f.name AS faculty,
                   d.name AS department,
                   count(s.id)                                   AS sessions,
                   array_agg(DISTINCT s.day::text)               AS days,
                   array_remove(array_agg(DISTINCT s.activity_type), NULL)
                                                                 AS types,
                   array_remove(array_agg(DISTINCT r.code), NULL) AS rooms,
                   min(s.start_min)                              AS first_start,
                   max(s.end_min)                                AS last_end,
                   COALESCE((
                       SELECT array_agg(DISTINCT w ORDER BY w)
                         FROM sessions sw, unnest(sw.weeks) AS w
                        WHERE sw.course_id = c.id
                          AND sw.publication_id = {publication}
                   ), '{{}}')                                    AS weeks,
                   COALESCE((
                       SELECT array_agg(DISTINCT st.name ORDER BY st.name)
                         FROM sessions ss2
                         JOIN session_staff sst ON sst.session_id = ss2.id
                         JOIN staff st         ON st.id = sst.staff_id
                        WHERE ss2.course_id = c.id
                          AND ss2.publication_id = {publication}
                   ), '{{}}')                                    AS staff,
                   -- Every (day, hour) the course occupies, packed as
                   -- day_index * 24 + hour. Lets the campus heat grid filter
                   -- to an exact slot without a second request.
                   COALESCE((
                       SELECT array_agg(DISTINCT
                                  (array_position(enum_range(NULL::day_of_week),
                                                  s3.day) - 1) * 24 + h)
                         FROM sessions s3,
                              generate_series(s3.start_min / 60,
                                              (s3.end_min - 1) / 60) AS h
                        WHERE s3.course_id = c.id
                          AND s3.publication_id = {publication}
                   ), '{{}}')                                    AS slots
              FROM courses c
              JOIN sessions s        ON s.course_id = c.id
                                    AND s.publication_id = {publication}
              LEFT JOIN rooms r      ON r.id = s.room_id
              LEFT JOIN departments d ON d.id = c.department_id
              LEFT JOIN faculties f   ON f.id = c.faculty_id
             GROUP BY c.id, c.code, c.title, f.name, d.name
             ORDER BY c.code
            """,
            params(term),
        )
        courses = _rows(cur)

    weeks_in_term = total_weeks(term)
    for course in courses:
        course["weeks"] = weeks_to_mask(course.pop("weeks"), weeks_in_term)
        # Keep days in timetable order rather than the arbitrary order
        # array_agg(DISTINCT ...) produces.
        course["days"] = [d for d in DAY_ORDER if d in (course["days"] or [])]
    return courses


def course_detail(
    conn: psycopg.Connection, term: TermKey, code: str
) -> dict[str, Any] | None:
    """
    A course, its sessions in the term, and who teaches them.

    Found across terms, since a course is one row whichever term listed it,
    so a semester 1 course opened in semester 2 shows with no classes rather
    than as a mistyped code.
    """
    with conn.cursor() as cur:
        # Resolved rather than normalised: normalising alone 404s "WW101" and
        # "FOUN 1001 (FULL & PART-TIME)", which are published courses. The
        # match is folded into this query rather than done by
        # `find_published_code` first, so a course page still costs two round
        # trips and not three.
        course = None
        for key in published_code_candidates(code):
            cur.execute(
                """
                SELECT c.code, c.title, f.name AS faculty, d.name AS department
                  FROM courses c
                  LEFT JOIN departments d ON d.id = c.department_id
                  LEFT JOIN faculties f   ON f.id = c.faculty_id
                 WHERE upper(regexp_replace(c.code, '\\s', '', 'g')) = %s
                 ORDER BY c.code
                 LIMIT 1
                """,
                (key,),
            )
            course = (_rows(cur) or [None])[0]
            if course is not None:
                break
        if course is None:
            return None
        code = course["code"]

        cur.execute(
            f"""
            SELECT id, day::text AS day, start_time, end_time,
                   start_min, end_min, activity_type, stream_label,
                   room, staff, weeks, weeks_raw, notes, source_count
              FROM term_sessions
             WHERE {IN_TERM} AND course_code = %(code)s
             ORDER BY day, start_min, end_min
            """,
            params(term, code=code),
        )
        sessions = _rows(cur)

    weeks_in_term = total_weeks(term)
    for session in sessions:
        session["weeks_mask"] = weeks_to_mask(session["weeks"], weeks_in_term)
        session["staff"] = list(session["staff"] or [])

    course["sessions"] = sessions
    course["weeks_mask"] = weeks_to_mask(
        sorted({w for s in sessions for w in (s["weeks"] or [])}), weeks_in_term
    )
    course["rooms"] = sorted({s["room"] for s in sessions if s["room"]})
    course["staff"] = sorted({name for s in sessions for name in s["staff"]})
    course["contact_hours"] = round(
        sum((s["end_min"] - s["start_min"]) / 60 for s in sessions), 1
    )
    return course


def current_semester(conn: psycopg.Connection, term: TermKey) -> str | None:
    """
    The semester label the term's current publication is filed under.

    The most common one, not the first: one PDF in a corpus of 1,631 has
    carried no label (PHPP 0301's Inspection Copy, 30 Sep 2026), and a
    stray must not decide which semester's dates the calendar shows.
    """
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT semester
              FROM term_sessions
             WHERE {IN_TERM} AND semester IS NOT NULL
             GROUP BY semester
             ORDER BY count(*) DESC, semester
             LIMIT 1
            """,
            params(term),
        )
        row = cur.fetchone()
    return row[0] if row else None


def sessions_for_courses(
    conn: psycopg.Connection, term: TermKey, codes: list[str]
) -> list[dict[str, Any]]:
    """
    Sessions for many courses at once, shaped for the timetable builder.

    Two queries regardless of how many codes are asked for. The builder's usual
    request is a whole semester's worth of courses at once, and a per-course
    round trip would make adding six courses six times slower than adding one
    for no reason.

    Field names are camelCase here and nowhere else in this module, because
    these rows are handed to `computeStreamId` in the browser unchanged. A
    class picked from the warehouse and the same class extracted from a PDF
    have to compute the same stream id or they become two courses.

    `codes` must already be resolved to published spellings by
    `resolve_published_code`; anything unrecognised is the caller's to report.
    """
    if not codes:
        return []

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.code, c.title, f.name AS faculty, d.name AS department
              FROM courses c
              LEFT JOIN departments d ON d.id = c.department_id
              LEFT JOIN faculties f   ON f.id = c.faculty_id
             WHERE c.code = ANY(%s)
             ORDER BY c.code
            """,
            (codes,),
        )
        courses = _rows(cur)

        cur.execute(
            f"""
            SELECT cs.id            AS "sessionId",
                   cs.course_code,
                   cs.activity_type AS type,
                   cs.day::text     AS day,
                   cs.start_time    AS "startTime",
                   cs.end_time      AS "endTime",
                   cs.room,
                   cs.staff,
                   cs.stream_label  AS "streamLabel",
                   cs.weeks,
                   cs.weeks_raw     AS "weeksRaw",
                   cs.source_count  AS "sourceCount",
                   -- What the PDF printed beside the class: "Bring a laptop",
                   -- a venue warning. 517 of 3,794 sessions carry one, and
                   -- the explorer showed them while the builder did not.
                   cs.notes,
                   -- Only to tell one block's rooms apart from parallel
                   -- classes; merge_block_rooms drops it before returning.
                   s.raw_text       AS "rawText"
              FROM term_sessions cs
              JOIN sessions s ON s.id = cs.id
             WHERE {in_term("cs")}
               AND cs.course_code = ANY(%(codes)s)
             -- Qualified so it sorts on the day_of_week enum and lands Monday
             -- first. A bare "day" would bind to the ::text output column
             -- instead and order the week alphabetically, starting on Friday.
             ORDER BY cs.course_code, cs.day, cs.start_min, cs.end_min, cs.id
            """,
            params(term, codes=codes),
        )
        rows = _rows(cur)

    by_code: dict[str, list[dict[str, Any]]] = {c["code"]: [] for c in courses}
    for row in rows:
        session = dict(row)
        code = session.pop("course_code")
        session["staff"] = list(session["staff"] or [])
        session["weeks"] = list(session["weeks"] or [])
        by_code.setdefault(code, []).append(session)

    for course in courses:
        course["sessions"] = merge_block_rooms(by_code.get(course["code"], []))
    return courses


def publication_slots(
    conn: psycopg.Connection, codes: list[str], publication_id: int
) -> dict[str, list[dict[str, Any]]]:
    """
    Where these courses' classes sat in one past publication, by code.

    A calendar subscription carries a student's choices as slot hashes made
    against the publication they built on (subscription.py). Once UWI
    republishes, a hash that no longer matches has to be looked up where it
    was made to recover which class it meant, and only then followed to where
    that class went. Sessions are kept per publication, so the old ones are
    still here.

    Only the fields a slot is made of, with rooms merged by block exactly as
    `sessions_for_courses` merges them, or the hashes would not match. Unknown
    publications simply return nothing.
    """
    if not codes:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.code,
                   s.id                AS "sessionId",
                   s.activity_type     AS type,
                   s.day::text         AS day,
                   to_char(make_interval(mins => s.start_min), 'HH24:MI') AS "startTime",
                   to_char(make_interval(mins => s.end_min),   'HH24:MI') AS "endTime",
                   r.code              AS room,
                   s.stream_label      AS "streamLabel",
                   s.weeks,
                   s.weeks_raw         AS "weeksRaw",
                   s.raw_text          AS "rawText"
              FROM sessions s
              JOIN courses c    ON c.id = s.course_id
              LEFT JOIN rooms r ON r.id = s.room_id
             WHERE s.publication_id = %s
               AND c.code = ANY(%s)
             ORDER BY c.code, s.day, s.start_min, s.end_min, s.id
            """,
            (publication_id, codes),
        )
        rows = _rows(cur)

    by_code: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        session = dict(row)
        code = session.pop("code")
        session["weeks"] = list(session["weeks"] or [])
        session["staff"] = []
        by_code.setdefault(code, []).append(session)
    return {code: merge_block_rooms(sessions) for code, sessions in by_code.items()}


def publication_ids(conn: psycopg.Connection) -> list[int]:
    """Every publication the warehouse holds, so a link cannot name others."""
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM publications ORDER BY id")
        return [row[0] for row in cur.fetchall()]


#: How CELCAT itself separates the rooms of one block ("Rooms: ENG MD3; JFK
#: AUD"), so a merged class reads the way an uploaded PDF of it already does.
ROOM_SEPARATOR = "; "


def merge_block_rooms(sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    One class held in several rooms at once, as one session.

    The loader stores a block that lists several rooms as one session per
    room (`records.py`), which room pages need: each room is busy. The builder
    then offered those rooms as alternatives to choose between. It told a
    student sitting the MATH 0100 exam, published as "Rooms: ENG MD3; JFK AUD",
    to drag it to the room they preferred. In publication 11 that was 138
    classes.

    Only rooms from the same block merge. Another 57 classes publish the same
    course, type, time and weeks in *separate* blocks. Those are parallel
    groups a student chooses between, such as ECON 1005's Tuesday 3pm
    tutorials in FSS 101 E or FSS 102 E, and merging them would hide real
    choices. A block's raw text names all its rooms, so equal text at the same
    time is one block and different text is not. A session with no raw text
    never merges.

    The first session in the order given keeps its id, and `room` lists every
    room, sorted. `rawText` is dropped from every session: it is not part of
    the API.
    """
    merged: list[dict[str, Any]] = []
    blocks: dict[tuple, dict[str, Any]] = {}
    rooms_of: dict[int, list[str]] = {}

    for row in sessions:
        session = dict(row)
        raw_text = session.pop("rawText", None)
        key = (
            session.get("type"), session.get("day"), session.get("startTime"),
            session.get("endTime"), session.get("weeksRaw"),
            session.get("streamLabel"), raw_text,
        ) if raw_text else None

        first = blocks.get(key) if key else None
        if first is None:
            merged.append(session)
            rooms_of[id(session)] = [session["room"]] if session.get("room") else []
            if key:
                blocks[key] = session
            continue

        rooms = rooms_of[id(first)]
        if session.get("room") and session["room"] not in rooms:
            rooms.append(session["room"])
        for name in session.get("staff") or []:
            if name not in first["staff"]:
                first["staff"].append(name)
        first["sourceCount"] = max(first.get("sourceCount") or 0, session.get("sourceCount") or 0)

    for session in merged:
        rooms = sorted(rooms_of[id(session)])
        if len(rooms) > 1:
            session["room"] = ROOM_SEPARATOR.join(rooms)
    return merged


# Rooms


def room_index(conn: psycopg.Connection, term: TermKey) -> list[dict[str, Any]]:
    """Every room that has something booked in it, with how heavily it is used."""
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT room                                AS code,
                   count(*)                            AS sessions,
                   count(DISTINCT course_code)         AS courses,
                   array_agg(DISTINCT day::text)       AS days,
                   round(sum((end_min - start_min) / 60.0), 1) AS hours_per_week
              FROM term_sessions
             WHERE {IN_TERM} AND room IS NOT NULL
             GROUP BY room
             ORDER BY room
            """,
            params(term),
        )
        rooms = _rows(cur)

    for room in rooms:
        room["days"] = [d for d in DAY_ORDER if d in (room["days"] or [])]
    return rooms


def room_detail(
    conn: psycopg.Connection, term: TermKey, code: str
) -> dict[str, Any] | None:
    """What is booked in a room in the term, across every course that uses it."""
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT id, course_code, course_title, day::text AS day,
                   start_time, end_time, start_min, end_min,
                   activity_type, stream_label, staff, weeks, weeks_raw,
                   faculty, source_count
              FROM term_sessions
             WHERE {IN_TERM} AND room = %(code)s
             ORDER BY day, start_min
            """,
            params(term, code=code),
        )
        sessions = _rows(cur)

    if not sessions:
        return None

    weeks_in_term = total_weeks(term)
    for session in sessions:
        session["weeks_mask"] = weeks_to_mask(session["weeks"], weeks_in_term)
        session["staff"] = list(session["staff"] or [])

    return {
        "code": code,
        "sessions": sessions,
        "courses": sorted({s["course_code"] for s in sessions}),
        "hours_per_week": round(
            sum((s["end_min"] - s["start_min"]) / 60 for s in sessions), 1
        ),
        "weeks_mask": weeks_to_mask(
            sorted({w for s in sessions for w in (s["weeks"] or [])}), weeks_in_term
        ),
    }


# Staff


def staff_index(conn: psycopg.Connection, term: TermKey) -> list[dict[str, Any]]:
    """
    Every member of staff with a class this semester.

    Staff names come mostly from the room and staff PDFs; course PDFs usually
    omit them. This list therefore only exists because the three views were
    merged.
    """
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT st.name,
                   count(*)                                   AS sessions,
                   count(DISTINCT c.code)                     AS courses,
                   array_agg(DISTINCT s.day::text)            AS days,
                   round(sum((s.end_min - s.start_min) / 60.0), 1)
                                                              AS hours_per_week,
                   array_remove(array_agg(DISTINCT f.name), NULL) AS faculties
              FROM sessions s
              JOIN session_staff ss ON ss.session_id = s.id
              JOIN staff st         ON st.id = ss.staff_id
              JOIN courses c        ON c.id = s.course_id
              LEFT JOIN faculties f ON f.id = c.faculty_id
             WHERE s.publication_id = {TERM_PUBLICATION}
             GROUP BY st.name
             ORDER BY st.name
            """,
            params(term),
        )
        people = _rows(cur)

    for person in people:
        person["days"] = [d for d in DAY_ORDER if d in (person["days"] or [])]
    return people


def staff_detail(
    conn: psycopg.Connection, term: TermKey, name: str
) -> dict[str, Any] | None:
    """One lecturer's teaching week in the term."""
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT cs.id, cs.course_code, cs.course_title, cs.day::text AS day,
                   cs.start_time, cs.end_time, cs.start_min, cs.end_min,
                   cs.activity_type, cs.stream_label, cs.room, cs.weeks,
                   cs.weeks_raw, cs.faculty, cs.source_count
              FROM term_sessions cs
              JOIN session_staff ss ON ss.session_id = cs.id
              JOIN staff st         ON st.id = ss.staff_id
             WHERE {in_term("cs")}
               AND st.name = %(name)s
             ORDER BY cs.day, cs.start_min
            """,
            params(term, name=name),
        )
        sessions = _rows(cur)

    if not sessions:
        return None

    weeks_in_term = total_weeks(term)
    for session in sessions:
        session["weeks_mask"] = weeks_to_mask(session["weeks"], weeks_in_term)

    return {
        "name": name,
        "sessions": sessions,
        "courses": sorted({s["course_code"] for s in sessions}),
        "rooms": sorted({s["room"] for s in sessions if s["room"]}),
        "hours_per_week": round(
            sum((s["end_min"] - s["start_min"]) / 60 for s in sessions), 1
        ),
        "weeks_mask": weeks_to_mask(
            sorted({w for s in sessions for w in (s["weeks"] or [])}), weeks_in_term
        ),
    }


__all__ = [
    "TOTAL_WEEKS",
    "DAY_ORDER",
    "DAY_SKEW_THRESHOLD",
    "day_distribution",
    "DAY_START_HOUR",
    "DAY_END_HOUR",
    "weeks_to_mask",
    "normalise_course_code",
    "resolve_published_code",
    "build_code_index",
    "freshness",
    "overview",
    "campus_heat",
    "heat_grid",
    "heat_matrix",
    "heat_class_key",
    "course_index",
    "course_codes",
    "course_detail",
    "sessions_for_courses",
    "room_index",
    "room_detail",
    "staff_index",
    "staff_detail",
]
