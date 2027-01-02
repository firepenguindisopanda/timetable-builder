"""
The public, read-only timetable explorer.

Everything under `/explore` is a view of the warehouse and never writes to it.
Pages are server-rendered; the one large payload (the course index) is served
as JSON so the browser can search and filter 1,000-odd courses without a round
trip per keystroke.

Reference data changes at most once a day, when UWI republishes, so the
expensive aggregate queries sit behind a short in-process cache.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections import Counter, OrderedDict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from fastapi.templating import Jinja2Templates

import static_version
from timetable_extractor import ics
from timetable_extractor import observability
from timetable_extractor import subscription as sub
from timetable_extractor.constants import CAMPUS_TZ
from timetable_extractor.database import changes as cq
from timetable_extractor.database import clashes as cl
from timetable_extractor.hidden_pages import page_hidden
from timetable_extractor.database import compare as cmp
from timetable_extractor.database import explore_queries as eq
from timetable_extractor.database import free_rooms as fr
from timetable_extractor.database import terms as tm
from timetable_extractor.database.connection import DatabaseNotConfigured, database_url
from schemas import PublicationResponse
from timetable_extractor.database.weeks import TERMS, render_weeks
from timetable_extractor.observability import correlation_id, get_logger

router = APIRouter(prefix="/explore", tags=["explore"])

logger = get_logger("timetable.explore")

#: A query slower than this gets an info line rather than debug. The explorer's
#: aggregates all run well under 500ms against a warm database.
SLOW_QUERY_MS = 500.0


def long_date(value: datetime, year: bool = True) -> str:
    """Render a date as "11 September 2026", with no leading zero on the day.

    In campus time: the database returns UTC, where anything UWI publishes
    after 8pm already falls on the next day.

    The obvious spelling is ``strftime("%-d %B %Y")``, and that is what the
    changes page used until it was run on Windows. ``%-d`` is a glibc
    extension: it works on the Linux deployment and raises ``ValueError:
    Invalid format string`` on Windows' CRT, so every one of the 13
    `/explore/changes` tests failed on a developer machine while the live page
    rendered perfectly. Formatting the day separately is portable.
    """
    if value.tzinfo is not None:
        value = value.astimezone(CAMPUS_TZ)
    tail = value.strftime("%B %Y") if year else value.strftime("%B")
    return f"{value.day} {tail}"


templates = Jinja2Templates(directory=Path(__file__).resolve().parent / "templates")
templates.env.filters["urlpath"] = lambda value: quote(str(value), safe="")
templates.env.filters["long_date"] = long_date
templates.env.globals["asset_version"] = static_version.asset_version()
# Positioning a week grid is arithmetic, not markup, so the template calls into
# Python for it rather than doing minute maths in Jinja.
templates.env.globals["week_layout"] = eq.week_layout
templates.env.globals["page_hidden"] = page_hidden

#: How stale the cache may be when a request is about to read the warehouse
#: anyway. The database is awake for that, so asking whether it has changed
#: costs nothing extra, and it keeps new classes from being mixed with an old
#: publication's for longer than this.
CACHE_TTL_SECONDS = 300

#: How long answers already in memory are served before asking whether the
#: warehouse has changed. Neon bills for time awake and sleeps after five idle
#: minutes, so the old rule, everything expiring every five minutes, kept it
#: awake for as long as anyone was browsing: the project's 100 CU-hours were
#: gone by 30 Dec 2026. Half an hour was still too often: on 1 Jan 2027 a
#: scraper's visits set off 22 of the 26 checks that woke it in 16 hours. A
#: reload is live within six hours, or at once after `POST /admin/refresh`.
WAREHOUSE_CHECK_SECONDS = 21_600

#: Entries are dropped after a day even if the warehouse reports no change, in
#: case it is ever edited by hand in a way `warehouse_stamp` does not cover.
CACHE_MAX_AGE_SECONDS = 86_400

#: Entries held, least recently used dropped first. Two terms' course, room,
#: lecturer and session answers come to about 6,000, at 6 KB each on average
#: (rooms 20 KB), and a URL can name anything, so there has to be a bound.
CACHE_MAX_ENTRIES = 6_000


# Connection pool

_pool = None
_pool_lock = threading.Lock()


def get_pool():
    """
    Open the connection pool on first use.

    Built lazily so importing this module never touches the network, and so a
    server with no DATABASE_URL still starts and serves an honest error page.

    Managed Postgres (Neon, Supabase, RDS behind a proxy) hangs up on idle
    connections, and it does so without telling the client. A pooled connection
    that has been sitting unused since the last page view is therefore already
    dead when it is handed out, and the query fails with "SSL connection has
    been closed unexpectedly" - once. The next request gets a fresh connection
    and works, which is why the failure looked like it healed on refresh.

    `check` costs one round trip per checkout and removes the whole class of
    problem: the pool validates a connection before lending it and quietly
    replaces it if it is dead.
    """
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                from psycopg_pool import ConnectionPool

                _pool = ConnectionPool(
                    database_url(),
                    min_size=1,
                    max_size=4,
                    kwargs={"autocommit": True},
                    # Validate before lending. Without this the first visit
                    # after an idle spell always 503s.
                    check=ConnectionPool.check_connection,
                    # Retire connections before the server's own idle timeout
                    # can reach them, so `check` rarely has to do the work.
                    max_idle=120.0,
                    max_lifetime=1800.0,
                    timeout=10.0,
                    open=True,
                )
    return _pool


def close_pool() -> None:
    """Release pooled connections at shutdown."""
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


class ExplorerUnavailable(Exception):
    """
    The warehouse could not be reached.

    The message is rendered on a public page, so it must never carry the
    driver's own text: a psycopg connection error names the host, port and
    database user. The detail belongs in the log, tied to the request id the
    page asks the reader to quote.
    """


def query(fn: Callable[..., Any], *args: Any) -> Any:
    """
    Run a read-only query function against a pooled connection.

    Timed so "the page is slow" can be answered with "the database took 900ms"
    rather than a guess. Only slow queries are logged at info; the rest stay at
    debug so a busy page does not emit a line per query.
    """
    started = time.perf_counter()
    try:
        pool = get_pool()
    except DatabaseNotConfigured as exc:
        logger.error(
            "explore.db_unconfigured",
            extra={"event": "explore.db_unconfigured", "query": fn.__name__},
        )
        raise ExplorerUnavailable(
            "This server has no timetable database configured."
        ) from exc

    # One retry, because a connection can also be dropped *during* a query,
    # which no amount of checking beforehand can prevent. Every query here is
    # a read, so running it twice is safe.
    for attempt in (1, 2):
        try:
            with observability.database_read(), pool.connection() as conn:
                result = fn(conn, *args)
            break
        except psycopg.OperationalError as exc:
            if attempt == 1:
                logger.warning(
                    "explore.query_retry",
                    extra={
                        "event": "explore.query_retry",
                        "query": fn.__name__,
                        "error_type": type(exc).__name__,
                    },
                )
                continue
            logger.exception(
                "explore.query_failed",
                extra={
                    "event": "explore.query_failed",
                    "query": fn.__name__,
                    "error_type": type(exc).__name__,
                    "attempts": attempt,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                },
            )
            raise ExplorerUnavailable(
                "The timetable database did not respond."
            ) from exc
        except Exception as exc:  # pragma: no cover - depends on the database
            # The driver's message names the host and database user, so it is
            # logged and not raised onward.
            logger.exception(
                "explore.query_failed",
                extra={
                    "event": "explore.query_failed",
                    "query": fn.__name__,
                    "error_type": type(exc).__name__,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                },
            )
            raise ExplorerUnavailable(
                "The timetable database did not respond."
            ) from exc

    duration_ms = round((time.perf_counter() - started) * 1000, 1)
    logger.log(
        logging.INFO if duration_ms >= SLOW_QUERY_MS else logging.DEBUG,
        "explore.query",
        extra={
            "event": "explore.query",
            "query": fn.__name__,
            "duration_ms": duration_ms,
            "slow": duration_ms >= SLOW_QUERY_MS,
        },
    )
    return result


# Cache

_cache: OrderedDict[str, tuple[float, Any]] = OrderedDict()
_cache_lock = threading.Lock()

#: What the warehouse looked like when it was last asked, and when that was.
#: None until the first check, which therefore drops whatever was cached
#: before it: nothing says which state of the warehouse that came from.
_warehouse_stamp: Any = None
_warehouse_checked_at = time.monotonic()

#: Counts the times the cache was emptied. An answer read before an emptying
#: and stored after it would otherwise outlive the data it came from.
_cache_generation = 0


#: Hit and miss counts per key, so cache effectiveness is a question the logs
#: can answer rather than something to infer from latency.
_cache_stats: Counter[str] = Counter()


#: Sentinel for "not cached", so that a cached None still counts as a hit.
MISSING = object()


def refresh_cache(max_age: float = CACHE_TTL_SECONDS) -> None:
    """
    Empty the cache if the warehouse has changed, asking it only when the last
    answer is older than `max_age` seconds.

    With the warehouse unreachable the cache is kept: a page that was right
    an hour ago is better than an error, and the next attempt waits its turn
    rather than making every request sit through a connection timeout.
    """
    global _warehouse_stamp, _warehouse_checked_at, _cache_generation
    with _cache_lock:
        now = time.monotonic()
        if now - _warehouse_checked_at < max_age:
            return
        # Claimed before asking, so concurrent requests ask once.
        _warehouse_checked_at = now
    try:
        stamp = query(tm.warehouse_stamp)
    except ExplorerUnavailable:
        logger.warning(
            "explore.cache_kept_unchecked",
            extra={"event": "explore.cache_kept_unchecked"},
        )
        return
    with _cache_lock:
        if stamp == _warehouse_stamp:
            return
        _warehouse_stamp = stamp
        _cache.clear()
        _cache_generation += 1
    logger.info("explore.cache_expired", extra={"event": "explore.cache_expired"})


def _lookup(key: str) -> Any:
    """The live entry for `key`, marked as just used, or MISSING."""
    with _cache_lock:
        hit = _cache.get(key)
        if hit is None or time.monotonic() - hit[0] >= CACHE_MAX_AGE_SECONDS:
            return MISSING
        _cache.move_to_end(key)
        return hit[1]


def cache_get(key: str, stat: str | None = None) -> Any:
    """
    A cached value, or MISSING if it is absent or stale.

    `stat` names the bucket the hit or miss is counted under. It matters for
    per-course keys: counted under their own names, 1,082 course codes would
    bury the handful of aggregates the ops endpoint exists to report.
    """
    refresh_cache(WAREHOUSE_CHECK_SECONDS)
    value = _lookup(key)
    with _cache_lock:
        _cache_stats[f"{stat or key}.{'miss' if value is MISSING else 'hit'}"] += 1
    if value is MISSING:
        # The caller is about to read the warehouse, so check it now.
        refresh_cache(CACHE_TTL_SECONDS)
    return value


def cache_put(key: str, value: Any, generation: int | None = None) -> None:
    """
    Store a value. Given the `generation` it was read under, it is dropped
    instead if the cache has been emptied since.
    """
    with _cache_lock:
        if generation is not None and generation != _cache_generation:
            return
        _cache[key] = (time.monotonic(), value)
        _cache.move_to_end(key)
        while len(_cache) > CACHE_MAX_ENTRIES:
            _cache.popitem(last=False)


def cached(key: str, producer: Callable[[], Any], stat: str | None = None) -> Any:
    """Memoise a query result until the warehouse changes."""
    value = cache_get(key, stat)
    if value is not MISSING:
        return value

    generation = _cache_generation
    value = producer()
    cache_put(key, value, generation)

    logger.debug(
        "explore.cache_miss",
        extra={"event": "explore.cache_miss", "key": key},
    )
    return value


def cache_stats() -> dict[str, Any]:
    """Hit rate per cached key, for the ops endpoint."""
    keys = sorted({k.rsplit(".", 1)[0] for k in _cache_stats})
    out = {}
    for key in keys:
        hits = _cache_stats[f"{key}.hit"]
        misses = _cache_stats[f"{key}.miss"]
        total = hits + misses
        out[key] = {
            "hits": hits,
            "misses": misses,
            "hit_rate": round(hits / total, 3) if total else None,
        }
    return out


#: Answers fixed by a publication's id and revision, kept for the life of the
#: process, through every emptying of the cache above. A loaded publication
#: never changes and `--replace` bumps its revision, so these cannot go stale,
#: and clash history over semester 1's 16 publications took 3.7 seconds to
#: work out, which no reader should pay because an unrelated term was loaded. Bounded by the publications loaded, a few dozen.
_publication_store: dict[str, Any] = {}


def cached_for_publication(key: str, producer: Callable[[], Any]) -> Any:
    """Memoise an answer keyed by publication id and revision, without expiry."""
    stat = key.split(":")[0]
    with _cache_lock:
        if key in _publication_store:
            _cache_stats[f"{stat}.hit"] += 1
            return _publication_store[key]
    _cache_stats[f"{stat}.miss"] += 1
    value = producer()
    with _cache_lock:
        _publication_store[key] = value
    return value


def clear_cache(keep_publications: bool = False) -> None:
    """
    Drop every cached result; used after the warehouse is reloaded.
    `keep_publications` drops only what a reload drops anyway, as a test of
    what a reader sees after one.
    """
    global _warehouse_stamp, _warehouse_checked_at, _cache_generation
    with _cache_lock:
        _cache.clear()
        _cache_generation += 1
        _warehouse_stamp = None
        _warehouse_checked_at = time.monotonic()
        if not keep_publications:
            _publication_store.clear()
    logger.info("explore.cache_cleared", extra={"event": "explore.cache_cleared"})


# Terms
#
# Every page and API route answers for one term, `?term=2026-27-s2`, and the
# default term when none is named. SEMESTERS-SPEC.md section 7.


def term_key(name: str, term: tm.TermKey) -> str:
    """A cache key for one term's answer: "courses:2026-27-s2"."""
    return f"{name}:{tm.slug(term)}"


def held_terms() -> list[dict[str, Any]]:
    """
    Every term with a loaded publication the site shows, cached like the
    pages' queries.

    A term named in `HIDDEN_TERMS` is left out here and so everywhere: it is
    not in the switch, cannot become the default, and `?term=` to it is a
    404, while its publication stays loaded in the warehouse. Every page,
    route and the builder read their terms through this function.
    """
    hidden = tm.hidden_terms()
    held = cached("terms", lambda: query(tm.held_terms))
    return [entry for entry in held if entry["term"] not in hidden]


def publication_terms() -> dict[int, tm.TermKey]:
    """
    Every loaded publication's term, by id (`terms.publication_terms`),
    without hidden terms: a subscription or saved timetable from one is
    served the default term rather than a term the site does not show.
    """
    hidden = tm.hidden_terms()
    found = cached("publication_terms", lambda: query(tm.publication_terms))
    return {pid: term for pid, term in found.items() if term not in hidden}


def campus_today() -> date:
    """Today on campus, which decides the default term. Tests replace it."""
    return datetime.now(CAMPUS_TZ).date()


def default_term() -> tm.TermKey:
    """
    The term served when none is named (`terms.choose_default`).

    From the terms held, so a term in `TERMS` with nothing loaded is never
    the default. With the warehouse unreachable it is chosen from `TERMS`
    alone, which gives the same answer whenever every dated term is loaded,
    rather than failing a page that would only report the outage anyway.
    A hidden term is never the default, in either case.
    """
    today = campus_today()
    try:
        held = [entry["term"] for entry in held_terms()]
    except ExplorerUnavailable:
        held = []
    shown = [term for term in TERMS if term not in tm.hidden_terms()]
    return (
        tm.choose_default(held, today)
        or tm.choose_default(shown, today)
        or tm.LEGACY_TERM
    )


def resolve_term(value: str | None) -> tm.TermKey:
    """
    The term a `?term=` names, or the default term when it is absent.

    An unknown term is a 404, never the default term in its place: a link to
    semester 2 that quietly showed semester 1 would look right and be wrong.
    """
    if not value:
        return default_term()
    term = tm.parse_slug(value)
    if term is None:
        raise HTTPException(
            status_code=404,
            detail=(
                f"There is no term '{value}'. Terms are written like "
                f"{tm.slug(tm.LEGACY_TERM)}."
            ),
        )
    try:
        held = {entry["term"] for entry in held_terms()}
    except ExplorerUnavailable:
        # The page will say the warehouse is down; a 404 would blame the link.
        return term
    if term not in held:
        raise HTTPException(
            status_code=404, detail=f"No timetable is loaded for {tm.label(term)}."
        )
    return term


def term_param(
    term: str | None = Query(
        None,
        description=(
            "Which term, like 2026-27-s2. Omit for the default term: the "
            "earliest whose teaching has not ended. An unknown term is a 404."
        ),
    ),
) -> tm.TermKey:
    """`?term=` for any route, resolved by `resolve_term`."""
    return resolve_term(term)


def term_query(term: tm.TermKey, explicit: bool = False) -> str:
    """
    The query string a link carries to stay in a term.

    Empty for the default term, so explorer links follow the default when it
    moves on. `explicit` always names it: the builder opens a student's last
    term when none is named, so a link meant to change term has to say which.
    """
    if not explicit and term == default_term():
        return ""
    return f"?term={tm.slug(term)}"


def term_switch(
    request: Request, term: tm.TermKey, explicit: bool = False
) -> list[dict[str, Any]] | None:
    """
    The terms a page can switch between, each linking to this page in it.

    None while only one term is held, and when the warehouse is unreachable:
    a switch with one choice is not a switch.
    """
    try:
        held = held_terms()
    except ExplorerUnavailable:
        return None
    if len(held) < 2:
        return None
    return [
        {
            "label": tm.label(entry["term"], entry["stage"]),
            # Re-encoded: the path arrives decoded, and a course page's holds
            # "FOUN 1001 (FULL & PART-TIME)".
            "href": quote(request.url.path) + term_query(entry["term"], explicit),
            "current": entry["term"] == term,
            "slug": tm.slug(entry["term"]),
        }
        for entry in held
    ]


def previous_term(held: list[tm.TermKey], term: tm.TermKey) -> tm.TermKey | None:
    """
    The held term just before `term`, or just after it when it is the first:
    what `/explore/compare` sets against `b` when no `a` is named.
    """
    ordered = sorted(held)
    before = [t for t in ordered if t < term]
    after = [t for t in ordered if t > term]
    if before:
        return before[-1]
    return after[0] if after else None


def compare_link(term: tm.TermKey) -> dict[str, str] | None:
    """
    The way into `/explore/compare` from a page in `term`: that term against
    its neighbour, earlier term first, as the page orders them.

    None while one term is held (production, while `HIDDEN_TERMS` hides
    semester 2) and when the warehouse is unreachable, so the heat card and
    the switch strip offer no comparison that would say there is nothing to
    compare (COMPARE-SPEC.md, phase 3).
    """
    try:
        held = [entry["term"] for entry in held_terms()]
    except ExplorerUnavailable:
        return None
    other = previous_term(held, term) if term in held else None
    if other is None:
        return None
    a, b = sorted((other, term))
    return {
        "label": tm.label(other),
        "href": f"/explore/compare?a={tm.slug(a)}&b={tm.slug(b)}",
    }


def term_stage(term: tm.TermKey) -> str | None:
    """`inspection` while the term's current publication is UWI's draft."""
    try:
        held = held_terms()
    except ExplorerUnavailable:
        return None
    return next((entry["stage"] for entry in held if entry["term"] == term), None)


# Shared page context


def _iso(value: Any) -> str | None:
    return value.isoformat() if hasattr(value, "isoformat") else None


def freshness_context(term: tm.TermKey) -> dict[str, Any]:
    """
    The provenance banner every explorer page carries, for the term shown.

    Timestamps go to the template as ISO strings and are rendered relative in
    the browser, so a student in Trinidad sees local time rather than the
    server's.
    """
    data = cached(term_key("freshness", term), lambda: query(eq.freshness, term))
    checked_at = data.get("checked_at")

    age_hours = None
    if checked_at is not None:
        from datetime import datetime, timezone

        age_hours = (
            datetime.now(timezone.utc) - checked_at
        ).total_seconds() / 3600

    # Three distinct states, because "we have not looked recently" is a
    # different problem from "UWI changed it and we have not caught up".
    if data.get("update_pending"):
        status, label = "pending", "Update not yet imported"
    elif age_hours is None:
        status, label = "unknown", "Never checked"
    elif age_hours > 24 * 7:
        status, label = "stale", "Not checked in over a week"
    elif age_hours > 48:
        status, label = "ageing", "Last checked over 2 days ago"
    else:
        status, label = "current", "Up to date"

    return {
        "status": status,
        "status_label": label,
        # A saved timetable stores the publication it was built against, so it
        # can notice the warehouse moving underneath it and offer to catch up.
        # This is the cheapest way for it to ask which publication is current.
        "publication_id": data.get("publication_id"),
        "published_at": _iso(data.get("published_at")),
        "imported_at": _iso(data.get("imported_at")),
        "checked_at": _iso(checked_at),
        "resource_count": data.get("resource_count", 0),
        "check_count": data.get("check_count", 0),
        "publication_count": data.get("publication_count", 0),
        "stage": data.get("stage"),
    }


def changes_banner_context(term: tm.TermKey) -> dict[str, Any] | None:
    """
    The one-line summary that sits under the provenance rail.

    Deliberately derived from the same cached change set the page itself
    reads, rather than a count query of its own. A banner claiming 55 moved
    classes above a page listing 47 would be worse than no banner, and the
    two counts differ because "moved" is a reading of the stored change, not
    the stored change itself.

    Returns None when there is nothing to say: one publication, or a republish
    that changed nothing.
    """
    try:
        data = cached(term_key("changes", term), lambda: query(cq.changes_for_page, term))
    except ExplorerUnavailable:
        # The rail above already reports the warehouse being unreachable.
        # Repeating it here would say the same thing twice.
        return None

    if not data or not data.get("total"):
        return None

    counts = data["counts"]
    return {
        # A saved dismissal is keyed on this, so a later republish brings the
        # banner back rather than staying dismissed forever.
        "publication_id": data["to_id"],
        "published_at": _iso(data["to_published_at"]),
        "moved": counts.get(cq.CLASS_MOVED, 0),
        "weeks_changed": counts.get(cq.WEEKS_CHANGED, 0),
        "confirmed": counts.get(cq.CLASS_VENUE_CONFIRMED, 0),
        "courses_added": len(data["courses_added"]),
        "courses_dropped": len(data["courses_dropped"]),
        "total": data["total"],
    }


def teaching_calendar_context(term: tm.TermKey) -> dict[str, Any] | None:
    """
    What the timetable builder needs to put dates on teaching weeks.

    Week 1's Monday for the term, and how many weeks it has, from
    `weeks.TERMS`. None when the term is not there: the builder then shows
    an undated week, as it did before dates existed, rather than guessing
    one. Read from the term itself now that a page names one; it used to be
    read from the current publication's semester label.
    """
    dates = TERMS.get(term)
    if dates is None:
        return None
    return {"weekOne": dates.week_one.isoformat(), "totalWeeks": dates.teaching_weeks}


def page_context(
    request: Request, active: str, term: tm.TermKey, **extra: Any
) -> dict[str, Any]:
    """
    Base template context shared by every explorer page.

    `term_q` is appended to every explorer link so a reader stays in the
    term they chose; it is empty in the default term, so those links are
    unchanged.
    """
    context = {
        "request": request,
        "active": active,
        "term": tm.slug(term),
        "term_q": term_query(term),
        "terms": term_switch(request, term),
        "term_label": tm.label(term),
        "term_stage": term_stage(term),
        "compare_link": compare_link(term),
        "total_weeks": tm.total_weeks(term),
        "day_order": eq.DAY_ORDER,
        "freshness": freshness_context(term),
        "changes_banner": changes_banner_context(term),
        "unavailable": None,
    }
    context.update(extra)
    return context


def error_page(request: Request, status_code: int, detail: str):
    """
    Render an explorer error in the explorer's own shell.

    A student who mistypes a course code should land on a page that tells them
    how codes work, not on a JSON body.
    """
    headings = {
        404: "That is not in the timetable",
        503: "The timetable is not available right now",
    }
    try:
        # The default term's shell: the error may be the term itself.
        context = page_context(request, "explore", default_term())
    except ExplorerUnavailable:
        # The provenance rail needs the database too; without it, drop the rail
        # rather than turning a 404 into a 500.
        context = {
            "request": request,
            "active": "explore",
            "total_weeks": eq.TOTAL_WEEKS,
            "day_order": eq.DAY_ORDER,
            "freshness": None,
        }

    context.update(
        heading=headings.get(status_code, "Something went wrong"),
        detail=detail,
    )
    return templates.TemplateResponse(
        request=request,
        name="explore/error.html",
        context=context,
        status_code=status_code,
    )


def _unavailable(request: Request, active: str, message: str):
    """Render the shell with an explanation instead of failing with a 500."""
    return templates.TemplateResponse(
        request=request,
        name="explore/unavailable.html",
        context={
            "request": request,
            "active": active,
            "total_weeks": eq.TOTAL_WEEKS,
            "day_order": eq.DAY_ORDER,
            "freshness": None,
            "unavailable": message,
            # The only thing that ties this page to the logged cause.
            "request_id": correlation_id.get(),
        },
        status_code=503,
    )


# Pages


@router.get("", include_in_schema=False)
async def explore_index(request: Request, term: tm.TermKey = Depends(term_param)):
    """Landing page: campus heat, search, and the full course list."""
    try:
        stats = cached(term_key("overview", term), lambda: query(eq.overview, term))
        heat = cached(term_key("heat", term), lambda: query(eq.campus_heat, term))
        courses = cached(term_key("courses", term), lambda: query(eq.course_index, term))
    except ExplorerUnavailable as exc:
        return _unavailable(request, "explore", str(exc))

    faculties = sorted({c["faculty"] for c in courses if c["faculty"]})
    types = sorted({t for c in courses for t in (c["types"] or [])})

    return templates.TemplateResponse(
        request=request,
        name="explore/index.html",
        context=page_context(
            request,
            "explore",
            term,
            stats=stats,
            heat=heat,
            course_count=len(courses),
            faculties=faculties,
            activity_types=types,
        ),
    )


@router.get("/courses.json", include_in_schema=False)
async def courses_json(term: tm.TermKey = Depends(term_param)):
    """The whole course index, for client-side search and filtering."""
    try:
        courses = cached(term_key("courses", term), lambda: query(eq.course_index, term))
    except ExplorerUnavailable as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)

    return JSONResponse(
        {"courses": courses},
        headers={"Cache-Control": "public, max-age=300"},
    )


@router.get("/ops.json", tags=["ops"])
async def ops_health(term: tm.TermKey = Depends(term_param)):
    """
    Machine-readable data health, for monitoring rather than for students.

    Aggregates only - the timetable it summarises is already public. The
    `day_distribution.skewed` flag is the one worth alerting on: it is the
    symptom a student would feel (classes on the wrong day), not a cause.
    """
    try:
        fresh = freshness_context(term)
        days = cached(
            term_key("day_distribution", term), lambda: query(eq.day_distribution, term)
        )
        stats = cached(term_key("overview", term), lambda: query(eq.overview, term))
    except ExplorerUnavailable as exc:
        return JSONResponse(
            {"status": "unavailable", "detail": str(exc)}, status_code=503
        )

    problems = []
    if days["skewed"]:
        problems.append(
            f"{days['busiest_weekday']} has {days['skew_ratio']}x the median "
            "weekday's classes, which usually means a day label was not "
            "recognised and that day's classes landed on the day above"
        )
    if fresh["status"] in {"stale", "unknown"}:
        problems.append(f"freshness: {fresh['status_label'].lower()}")
    if fresh["status"] == "pending":
        problems.append("a republished timetable has not been imported yet")

    return JSONResponse(
        {
            "status": "degraded" if problems else "ok",
            "problems": problems,
            "freshness": fresh,
            "totals": stats,
            "day_distribution": days,
            "cache": cache_stats(),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/course/{code:path}", include_in_schema=False)
async def course_page(
    request: Request, code: str, term: tm.TermKey = Depends(term_param)
):
    """One course: its week pattern, its grid, and every session."""
    try:
        course = cached(
            term_key(f"course:{code}", term),
            lambda: query(eq.course_detail, term, code),
            stat="course",
        )
    except ExplorerUnavailable as exc:
        return _unavailable(request, "explore", str(exc))

    if course is None:
        raise HTTPException(
            status_code=404,
            detail=f"No course '{eq.normalise_course_code(code)}' in this timetable",
        )

    return templates.TemplateResponse(
        request=request,
        name="explore/course.html",
        context=page_context(request, "explore", term, course=course,
                             clash_way=_clash_way(course["code"], term)),
    )


def _clash_way(code: str, term: tm.TermKey) -> dict[str, str] | None:
    """
    The link from a course page to the clash grid for its subject and level,
    with the course picked out, in the same term. None for a code with no
    subject and level, which has no neighbourhood to show, and while the
    clash pages are hidden.
    """
    if page_hidden("clashes"):
        return None
    key = cl.subject_level(code)
    if key is None:
        return None
    subject, level = key
    stay = term_query(term).replace("?", "&")
    return {
        "label": f"{subject} {level}000-level courses",
        "href": f"/explore/clashes?subject={subject}&level={level}&highlight={quote(code)}{stay}",
    }


@router.get("/changes", include_in_schema=False)
async def changes_page(request: Request, term: tm.TermKey = Depends(term_param)):
    """
    What the last republish changed.

    One hop: the current publication against the one before it. A student two
    publications behind needs a different answer, and gets it from the builder
    rather than here - see CHANGES-FEED-SPEC.md section 4.5.
    """
    try:
        changes = cached(term_key("changes", term), lambda: query(cq.changes_for_page, term))
    except ExplorerUnavailable as exc:
        return _unavailable(request, "changes", str(exc))

    return templates.TemplateResponse(
        request=request,
        name="explore/changes.html",
        context=page_context(
            request,
            "changes",
            term,
            changes=changes,
            # An explicit parameter, not the referrer: the referrer is empty on
            # a hard refresh and absent under some privacy settings, so the
            # back link would come and go for reasons a student cannot see.
            from_calendar=request.query_params.get("from") == "calendar",
        ),
    )


def _compare_publication(term: tm.TermKey, at: str) -> dict[str, Any] | None:
    return cached(
        term_key(f"publication:{at}", term), lambda: query(tm.publication_for, term, at)
    )


def _compare_profile(term: tm.TermKey, publication: dict[str, Any]) -> cmp.Profile:
    """
    One publication's measures, cached by publication and revision: a term's
    first publication never changes and its current one changes only on a
    load, while `--replace` bumps the revision, so a stale profile cannot be
    served (COMPARE-SPEC.md section 6).
    """
    key = f"compare:{publication['id']}:{publication['load_revision']}"
    return cached(
        key,
        lambda: cmp.profile(
            query(cmp.publication_rows, publication["id"]), tm.total_weeks(term)
        ),
    )


@router.get("/compare", include_in_schema=False)
async def compare_page(
    request: Request,
    a: str | None = None,
    b: str | None = None,
    at: str = "first",
):
    """
    Two terms side by side: how busy each is and how they differ.

    Both read at the same point, `first` (as first published) unless `at`
    says `current`: semester 1 as it stood in November made the semester 2
    draft look 2% busier, and as first published it is 1.4% quieter
    (COMPARE-SPEC.md section 2). With one term held, which is production
    while `HIDDEN_TERMS` hides semester 2, the page says there is nothing to
    compare yet.
    """
    if at not in tm.POINTS:
        raise HTTPException(
            status_code=404,
            detail=(
                f"There is no comparison '{at}'. Compare 'first' (each term as "
                "first published) or 'current' (each as it stands)."
            ),
        )
    term_b = resolve_term(b)
    term_a = resolve_term(a) if a else None
    try:
        if term_a is None:
            term_a = previous_term([e["term"] for e in held_terms()], term_b)
        nothing = term_a is None or term_a == term_b
        if not nothing:
            pub_a = _compare_publication(term_a, at)
            pub_b = _compare_publication(term_b, at)
            nothing = pub_a is None or pub_b is None
        if not nothing:
            other = "current" if at == "first" else "first"
            other_a = _compare_publication(term_a, other)
            other_b = _compare_publication(term_b, other)
            profile_a = _compare_profile(term_a, pub_a)
            profile_b = _compare_profile(term_b, pub_b)
    except ExplorerUnavailable as exc:
        return _unavailable(request, "explore", str(exc))

    context: dict[str, Any] = {
        # The comparison names its own terms; a switch to one term would
        # take the reader off the page.
        "terms": None,
        "term_stage": None,
        "compare_link": None,
        "at": at,
        "nothing": nothing,
    }
    if not nothing:
        label_a, label_b = tm.label(term_a), tm.label(term_b)
        comparison = cmp.compare(profile_a, profile_b, label_a, label_b, at)

        def side(term, label, publication, other_publication):
            return {
                "label": label,
                "slug": tm.slug(term),
                "publication": publication,
                "one_publication": other_publication and other_publication["id"] == publication["id"],
                "courses_href": "/explore" + term_query(term),
            }

        sides = [side(term_a, label_a, pub_a, other_a), side(term_b, label_b, pub_b, other_b)]
        changes_at_other = not all(s["one_publication"] for s in sides)
        context.update(
            a=sides[0],
            b=sides[1],
            comparison=comparison,
            heat_a=eq.heat_grid(profile_a.heat),
            heat_b=eq.heat_grid(profile_b.heat),
            difference=cmp.difference_grid(comparison.heat_difference),
            bars=cmp.week_bars(profile_a.classes_by_week, profile_b.classes_by_week),
            mix=cmp.side_by_side(profile_a.activity_mix, profile_b.activity_mix),
            faculties=cmp.side_by_side(profile_a.faculties, profile_b.faculties),
            draft=any(s["publication"]["stage"] == "inspection" for s in sides),
            other_at=other,
            other_href=(
                f"/explore/compare?a={sides[0]['slug']}&b={sides[1]['slug']}&at={other}"
                if changes_at_other else None
            ),
        )

    return templates.TemplateResponse(
        request=request,
        name="explore/compare.html",
        context=page_context(request, "explore", term_b, **context),
    )


#: The most courses the clash grid draws. 40 is 780 cells, already a grid that
#: scrolls on a laptop; a list longer than that is a search, not a question
#: about which courses can be taken together.
CLASH_GRID_LIMIT = 40

#: The most codes a typed list is resolved for, so one request cannot ask the
#: database to resolve thousands.
CLASH_LIST_LIMIT = 60

#: How the page names each verdict, in a cell's label and a detail's heading.
CLASH_WORDS = {
    cl.CLEAR: "no clash",
    cl.SHARED: "taught together",
    cl.AVOIDABLE: "clash, can be worked around",
    cl.UNAVOIDABLE: "cannot take both",
}

#: Worst first, the order the details are listed in.
_CLASH_SEVERITY = {cl.UNAVOIDABLE: 0, cl.AVOIDABLE: 1, cl.SHARED: 2, cl.CLEAR: 3}


def _clash_sittings(publication: dict[str, Any]) -> dict[str, Any]:
    """
    A publication's weekly classes as option groups, and every course code it
    publishes, cached by publication and revision like a comparison's
    profile, so a `--replace` cannot serve stale verdicts (CLASH-SPEC.md
    section 6). The codes are kept because a course whose only rows are an
    examination has no groups, and the page still names it.
    """
    def read() -> dict[str, Any]:
        rows = query(cl.clash_rows, publication["id"])
        return {
            "groups": cl.sittings(rows),
            "codes": frozenset(r["course"] for r in rows),
            # The rooms page's answer too, so whichever clash page is opened
            # first, the publication is read once.
            "rooms": cl.room_double_bookings(rows),
            "unplaced": cl.unplaced_overlaps(rows),
        }

    key = f"clashes:{publication['id']}:{publication['load_revision']}"
    return cached_for_publication(key, read)


def _clash_verdicts(
    publication: dict[str, Any], groups: dict[str, list[list[cl.Sitting]]]
) -> dict[tuple[str, str], str]:
    key = f"clash-verdicts:{publication['id']}:{publication['load_revision']}"
    return cached_for_publication(key, lambda: cl.neighbourhood_verdicts(groups))


def _unavoidable_by_publication(
    publications: list[dict[str, Any]],
) -> list[frozenset[tuple[str, str]]]:
    """
    Each publication's unavoidable same-subject-and-level pairs, stored by
    publication and revision. Those not yet worked out are read together in
    one query (`clash_rows_many`).
    """
    def key(p: dict[str, Any]) -> str:
        return f"unavoidable:{p['id']}:{p['load_revision']}"

    with _cache_lock:
        missing = [p for p in publications if key(p) not in _publication_store]
    if missing:
        rows = query(cl.clash_rows_many, [p["id"] for p in missing])
        for p in missing:
            pairs = cl.unavoidable_pairs(
                cl.neighbourhood_verdicts(cl.sittings(rows.get(p["id"], [])))
            )
            cached_for_publication(key(p), lambda pairs=pairs: pairs)
    return [cached_for_publication(key(p), frozenset) for p in publications]


def _term_history(term: tm.TermKey) -> cl.History | None:
    """The term's clash history over its loaded publications, or None with none."""
    publications = cached(
        term_key("publications", term), lambda: query(tm.term_publications, term)
    )
    if not publications:
        return None
    return cl.history(list(zip(publications, _unavoidable_by_publication(publications))))


def _course_list(raw: str) -> list[str]:
    """Codes as typed, split on commas, semicolons or lines, each once."""
    seen: dict[str, None] = {}
    for part in raw.replace(";", ",").replace("\n", ",").split(","):
        code = " ".join(part.split())
        if code and code.upper() not in {c.upper() for c in seen}:
            seen[code] = None
    return list(seen)[:CLASH_LIST_LIMIT]


def _hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _sitting_view(s: cl.Sitting) -> dict[str, Any]:
    return {
        "course": s.course,
        "type": s.type,
        "when": f"{s.day} {_hhmm(s.start)}–{_hhmm(s.end)}",
        "weeks": render_weeks(s.weeks) or "every week",
        "rooms": list(s.rooms),
    }


def _pair_anchor(x: str, y: str) -> str:
    def bare(code: str) -> str:
        return "".join(ch for ch in code if ch.isalnum())
    return f"pair-{bare(x)}-{bare(y)}"


def _pair_details(groups, matrix: cl.Matrix) -> list[dict[str, Any]]:
    """Every pair that is not clear, worst first: what touches, and a way round."""
    details = []
    for (x, y), verdict in sorted(
        matrix.verdicts.items(), key=lambda kv: (_CLASH_SEVERITY[kv[1]], kv[0])
    ):
        if verdict == cl.CLEAR:
            continue
        touching = cl.overlapping(groups[x], groups[y])
        choice = cl.clash_free_choice(groups[x], groups[y]) if verdict == cl.AVOIDABLE else None
        details.append({
            "x": x,
            "y": y,
            "verdict": verdict,
            "words": CLASH_WORDS[verdict],
            "anchor": _pair_anchor(x, y),
            "clashes": [(_sitting_view(a), _sitting_view(b)) for a, b in touching if a.key != b.key],
            "shared": [_sitting_view(a) for a, b in touching if a.key == b.key],
            "choice": [
                _sitting_view(s) for s in sorted(choice, key=lambda s: (s.course, s.order()))
            ] if choice else None,
        })
    return details


@router.get("/clashes", include_in_schema=False)
async def clashes_page(
    request: Request,
    term: tm.TermKey = Depends(term_param),
    subject: str | None = None,
    level: str | None = None,
    courses: str | None = None,
    highlight: str | None = None,
):
    """
    Which courses clash: a grid of every pair in a subject and level, or in a
    list of codes the reader names (CLASH-SPEC.md section 5.1).

    The term's current publication, the one students build from. Same subject
    and level is only a stand-in for "taken together", which the publication
    does not record; the page says so, and takes any list instead.
    """
    try:
        publication = _compare_publication(term, "current")
        held = _clash_sittings(publication) if publication else {"groups": {}, "codes": frozenset()}
        groups = held["groups"]
        verdicts = _clash_verdicts(publication, groups) if publication else {}
        typed = _course_list(courses) if courses else []
        resolved = query(cl.resolve_codes, tuple(typed)) if typed else {}
    except ExplorerUnavailable as exc:
        return _unavailable(request, "explore", str(exc))

    context: dict[str, Any] = {
        "mode": "picker",
        "words": CLASH_WORDS,
        "anchor": _pair_anchor,
        # The course a course page sent the reader from, picked out on the
        # axes. Compared, never echoed into markup unescaped.
        "highlight": highlight,
        "grid_limit": CLASH_GRID_LIMIT,
        "courses_typed": ", ".join(typed),
    }
    codes: list[str] | None = None
    not_offered: list[str] = []
    if typed:
        context["mode"] = "list"
        codes = []
        for raw in typed:
            code = resolved.get(raw)
            if code and code in groups:
                codes.append(code)
            else:
                not_offered.append(code or raw)
        context["heading"] = f"Clashes between {len(typed)} courses"
    elif subject and level:
        context["mode"] = "neighbourhood"
        key = (subject.strip().upper(), level.strip())
        codes = cl.neighbourhoods(held["codes"]).get(key, [])
        context["heading"] = f"{key[0]} {key[1]}000-level clashes"
        context["neighbourhood"] = key
    else:
        hoods = []
        for (subj, lvl), members in sorted(cl.neighbourhoods(groups).items()):
            if len(members) < 2:
                continue
            pairs = [(x, y) for x, y in verdicts if cl.subject_level(x) == (subj, lvl)]
            hoods.append({
                "subject": subj,
                "level": lvl,
                "courses": len(members),
                "unavoidable": sum(1 for p in pairs if verdicts[p] == cl.UNAVOIDABLE),
            })
        context["hoods"] = hoods

    if codes is not None:
        unique = sorted(set(codes))
        context["not_offered"] = sorted(set(not_offered))
        with_classes = [c for c in unique if c in groups]
        context["course_count"] = len(with_classes)
        if len(with_classes) > CLASH_GRID_LIMIT:
            context["too_many"] = True
        elif len(with_classes) >= 2:
            matrix = cl.matrix(groups, unique)
            context["matrix"] = matrix
            # Only a grid with an unavoidable cell pays for the history, and
            # only a term with republishes has one to tell.
            if cl.UNAVOIDABLE in matrix.verdicts.values():
                try:
                    past = _term_history(term)
                except ExplorerUnavailable as exc:
                    return _unavailable(request, "explore", str(exc))
                if past is not None and past.steps:
                    context["unchanged"] = set(past.unchanged)
            context["details"] = _pair_details(groups, matrix)
            context["counts"] = Counter(matrix.verdicts.values())

    return templates.TemplateResponse(
        request=request,
        name="explore/clashes.html",
        context=page_context(request, "clashes", term, **context),
    )


def _room_anchor(room: str) -> str:
    return "room-" + "".join(ch for ch in room if ch.isalnum())


@router.get("/clashes/rooms", include_in_schema=False)
async def clash_rooms_page(request: Request, term: tm.TermKey = Depends(term_param)):
    """
    Real rooms booked for two courses at once (CLASH-SPEC.md section 5.2).

    The term's current publication. Remote teaching and venues still to be
    advised are one line, not rows: they are not rooms anyone can be
    double-booked into. Most useful on an inspection copy, which UWI
    publishes so that staff can find exactly this before it goes final.
    """
    try:
        publication = _compare_publication(term, "current")
        held = _clash_sittings(publication) if publication else {"rooms": [], "unplaced": {}}
    except ExplorerUnavailable as exc:
        return _unavailable(request, "explore", str(exc))

    by_room: dict[str, list[cl.DoubleBooking]] = {}
    for booking in held["rooms"]:
        by_room.setdefault(booking.room, []).append(booking)
    rooms = [
        {
            "room": room,
            "anchor": _room_anchor(room),
            "pairs": [
                {
                    "a": _sitting_view(b.a),
                    "b": _sitting_view(b.b),
                    "weeks": render_weeks(b.weeks) or "every week",
                }
                for b in bookings
            ],
        }
        for room, bookings in sorted(by_room.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    ]
    return templates.TemplateResponse(
        request=request,
        name="explore/clash_rooms.html",
        context=page_context(
            request, "clashes", term,
            rooms=rooms,
            total=len(held["rooms"]),
            unplaced=held["unplaced"],
        ),
    )


def _pair_words(pairs) -> list[str]:
    return [f"{x} and {y}" for x, y in pairs]


@router.get("/clashes/history", include_in_schema=False)
async def clash_history_page(
    request: Request,
    a: str | None = None,
    b: str | None = None,
    at: str = "first",
):
    """
    Where clashes come from (CLASH-SPEC.md section 5.3): what each term's
    republishes resolved and introduced, and two terms' clashes side by side.

    Terms are picked as on `/explore/compare`: `b` the default term, `a` the
    held term before it, both read at `at` for the side by side. With one
    term held, which is production while `HIDDEN_TERMS` hides semester 2,
    the page tells that term's history and says there is nothing to compare.
    """
    if at not in tm.POINTS:
        raise HTTPException(
            status_code=404,
            detail=f"There is no point '{at}'. Use 'first' or 'current'.",
        )
    term_b = resolve_term(b)
    term_a = resolve_term(a) if a else None
    try:
        if term_a is None:
            term_a = previous_term([e["term"] for e in held_terms()], term_b)
        ordered = sorted({term_b} | ({term_a} if term_a else set()))
        histories = []
        for term in ordered:
            past = _term_history(term)
            if past is not None:
                histories.append({
                    "term": term, "slug": tm.slug(term), "label": tm.label(term),
                    "history": past,
                })
        side = None
        if term_a is not None and term_a != term_b:
            first, second = sorted((term_a, term_b))
            pub_first = _compare_publication(first, at)
            pub_second = _compare_publication(second, at)
            if pub_first and pub_second:
                groups_first = _clash_sittings(pub_first)["groups"]
                groups_second = _clash_sittings(pub_second)["groups"]
                verdicts_first = _clash_verdicts(pub_first, groups_first)
                verdicts_second = _clash_verdicts(pub_second, groups_second)
                pressure_first = cl.slot_pressure(groups_first, verdicts_first)
                pressure_second = cl.slot_pressure(groups_second, verdicts_second)
                cells = set(pressure_first) | set(pressure_second)
                side = {
                    "a": {"label": tm.label(first), "publication": pub_first,
                          "grid": eq.heat_grid(pressure_first)},
                    "b": {"label": tm.label(second), "publication": pub_second,
                          "grid": eq.heat_grid(pressure_second)},
                    "difference": cmp.difference_grid(
                        {c: pressure_second.get(c, 0) - pressure_first.get(c, 0) for c in cells}
                    ),
                    "both": _pair_words(sorted(
                        cl.unavoidable_pairs(verdicts_first) & cl.unavoidable_pairs(verdicts_second)
                    )),
                    "other_at": "current" if at == "first" else "first",
                    "slugs": (tm.slug(first), tm.slug(second)),
                }
    except ExplorerUnavailable as exc:
        return _unavailable(request, "explore", str(exc))

    for entry in histories:
        past = entry["history"]
        entry["steps"] = [
            {"publication": step.publication,
             "introduced": _pair_words(step.introduced),
             "resolved": _pair_words(step.resolved)}
            for step in past.steps
        ]
        entry["widest"] = max(
            (max(len(st.introduced), len(st.resolved)) for st in past.steps), default=0
        )
        entry["resolved"] = _pair_words(past.resolved)
        entry["introduced"] = _pair_words(past.introduced)
        entry["unchanged"] = _pair_words(past.unchanged)

    return templates.TemplateResponse(
        request=request,
        name="explore/clash_history.html",
        context=page_context(
            request, "clashes", term_b,
            histories=histories, side=side, at=at,
            # The page names its own terms, as the comparison does.
            terms=None, term_stage=None, compare_link=None,
        ),
    )


@router.get("/rooms", include_in_schema=False)
async def rooms_page(request: Request, term: tm.TermKey = Depends(term_param)):
    """Every room with something booked in it."""
    try:
        rooms = cached(term_key("rooms", term), lambda: query(eq.room_index, term))
    except ExplorerUnavailable as exc:
        return _unavailable(request, "rooms", str(exc))

    return templates.TemplateResponse(
        request=request,
        name="explore/rooms.html",
        context=page_context(request, "rooms", term, rooms=rooms),
    )


def _clock(minutes: int | None) -> str:
    """ "2pm", "10:30am": the builder's time format, which students read."""
    if minutes is None:
        return ""
    hours, mins = divmod(minutes, 60)
    suffix = "am" if hours < 12 else "pm"
    hours = hours % 12 or 12
    return f"{hours}{suffix}" if mins == 0 else f"{hours}:{mins:02d}{suffix}"


@router.get("/free-rooms", include_in_schema=False)
async def free_rooms_page(
    request: Request,
    day: str | None = None,
    start: str | None = None,
    end: str | None = None,
    week: str | None = None,
    term: tm.TermKey = Depends(term_param),
):
    """
    Rooms with nothing timetabled in a window, for studying between classes.

    Opens on the hour starting now in this teaching week. The page states its
    caveats, because "not timetabled" is all the data can say: a room can be
    locked, booked outside CELCAT, or someone's lab (UX plan 3.4).
    """
    teaching = teaching_calendar_context(term)
    week_one = date.fromisoformat(teaching["weekOne"]) if teaching else None
    weeks_in_term = tm.total_weeks(term)
    default = fr.default_window(datetime.now(CAMPUS_TZ), week_one, weeks_in_term)
    window, refused = fr.window_from(default, weeks_in_term, day, start, end, week)

    try:
        # Keyed by term, day and week only, so the cache holds at most 7 x 13
        # entries a term however many windows students ask about.
        data = cached(
            term_key(f"free_rooms:{window.day}:{window.week}", term),
            lambda: query(fr.free_rooms_page, term, window.day, window.week),
        )
    except ExplorerUnavailable as exc:
        return _unavailable(request, "free-rooms", str(exc))

    free = fr.free_in_window(data["rooms"], data["bookings"], window.start_min, window.end_min)
    groups = [
        {
            "label": label,
            "on_campus": rooms[0].on_campus,
            "rooms": [
                {
                    "code": r.code,
                    "until": (
                        f"free until {_clock(r.free_until)}"
                        if r.free_until is not None
                        else "nothing else booked today"
                    ),
                }
                for r in rooms
            ],
        }
        for label, rooms in fr.group_by_building(free)
    ]
    date_label = None
    if week_one is not None:
        on = week_one + timedelta(days=(window.week - 1) * 7 + fr.DAYS.index(window.day))
        date_label = f"{on.day} {on.strftime('%b')}"

    return templates.TemplateResponse(
        request=request,
        name="explore/free_rooms.html",
        context=page_context(
            request,
            "free-rooms",
            term,
            window=window,
            refused=refused,
            start_label=_clock(window.start_min),
            end_label=_clock(window.end_min),
            start_value=f"{window.start_min // 60:02d}:{window.start_min % 60:02d}",
            end_value=f"{window.end_min // 60:02d}:{window.end_min % 60:02d}",
            date_label=date_label,
            days=fr.DAYS,
            weeks=range(1, weeks_in_term + 1),
            groups=groups,
            free_count=len(free),
            on_campus_count=sum(1 for r in free if r.on_campus),
            room_count=len(data["rooms"]),
        ),
    )


@router.get("/room/{code:path}", include_in_schema=False)
async def room_page(
    request: Request, code: str, term: tm.TermKey = Depends(term_param)
):
    """One room's week."""
    try:
        room = cached(
            term_key(f"room:{code}", term),
            lambda: query(eq.room_detail, term, code),
            stat="room",
        )
    except ExplorerUnavailable as exc:
        return _unavailable(request, "rooms", str(exc))

    if room is None:
        raise HTTPException(status_code=404, detail=f"Nothing booked in '{code}'")

    return templates.TemplateResponse(
        request=request,
        name="explore/room.html",
        context=page_context(
            request, "rooms", term, room=room,
            double_booked=_double_bookings_in(term, room["code"]),
            double_booked_anchor=_room_anchor(room["code"]),
        ),
    )


def _double_bookings_in(term: tm.TermKey, room: str) -> int:
    """
    How often the room is booked twice in the term's current publication.

    Zero when the clash answers cannot be read: the room's own week is the
    page, and a missing link is better than an error over it. Zero too while
    the clash pages are hidden, as there is nothing to link to.
    """
    if page_hidden("clashes"):
        return 0
    try:
        publication = _compare_publication(term, "current")
        bookings = _clash_sittings(publication)["rooms"] if publication else []
    except ExplorerUnavailable:
        return 0
    return sum(1 for b in bookings if b.room == room)


@router.get("/staff", include_in_schema=False)
async def staff_page(request: Request, term: tm.TermKey = Depends(term_param)):
    """Every lecturer with a class this semester."""
    try:
        people = cached(term_key("staff", term), lambda: query(eq.staff_index, term))
    except ExplorerUnavailable as exc:
        return _unavailable(request, "staff", str(exc))

    return templates.TemplateResponse(
        request=request,
        name="explore/staff_index.html",
        context=page_context(request, "staff", term, people=people),
    )


@router.get("/staff/{name:path}", include_in_schema=False)
async def staff_detail_page(
    request: Request, name: str, term: tm.TermKey = Depends(term_param)
):
    """One lecturer's teaching week."""
    try:
        person = cached(
            term_key(f"staff:{name}", term),
            lambda: query(eq.staff_detail, term, name),
            stat="staff",
        )
    except ExplorerUnavailable as exc:
        return _unavailable(request, "staff", str(exc))

    if person is None:
        raise HTTPException(status_code=404, detail=f"No classes listed for '{name}'")

    return templates.TemplateResponse(
        request=request,
        name="explore/staff.html",
        context=page_context(request, "staff", term, person=person),
    )


# The timetable builder API
#
# Public and read-only like the pages above, and sharing their pool and cache,
# but answering JSON to the calendar rather than rendering anything. It lives
# here rather than in main.py so that there is one connection pool and one
# cache over the warehouse instead of two.

api_router = APIRouter(prefix="/api/timetable", tags=["timetable"])


#: How many courses one request may ask about. A whole semester is six or
#: seven, so this is not a limit a student meets by hand. It is here so that a
#: pasted list of hundreds is batched by the caller instead of arriving as one
#: query for most of the campus.
MAX_CODES_PER_REQUEST = 40


def _split_codes(raw: str) -> list[str]:
    """
    Split the `codes` parameter on commas only.

    Not on whitespace: "FOUN 1001 (FULL & PART-TIME)" and "CAPE BIOL" are real
    course codes with spaces in them, and splitting those apart would turn one
    course into three unrecognised fragments.
    """
    return [part.strip() for part in raw.split(",") if part.strip()]


#: Bumped only for a breaking change to `/publication`: a field removed,
#: renamed or retyped. Adding a field is not breaking.
PUBLICATION_API_VERSION = 1


def _unavailable_json(detail: str) -> JSONResponse:
    return JSONResponse(
        {"status": "unavailable", "detail": detail},
        status_code=503,
        headers={"Cache-Control": "no-store"},
    )


@api_router.get(
    "/publication",
    response_model=PublicationResponse,
    responses={503: {"description": "No timetable loaded, or the database is unreachable."}},
)
async def timetable_publication(term: tm.TermKey = Depends(term_param)):
    """
    Which publication is current for a term, and which load of it.

    For clients that keep their own copy of the timetable: `(id, revision)`
    names the data, and a `--replace` reload bumps the revision under the same
    id. Read from the database on every request, never from the page cache,
    so a reload shows on the next call.

    `terms` lists every term held, so a client can offer a switch; the
    fields added for terms leave `apiVersion` at 1.
    """
    try:
        current = query(eq.publication_identity, term)
        # The database is awake for that query, so `terms` below may as well
        # be no older than it was when everything expired in five minutes.
        refresh_cache()
        # The label is shown, not used: the term itself dates the weeks, so
        # a cached label cannot make the id, the revision or the dates wrong.
        label = cached(term_key("semester", term), lambda: query(eq.current_semester, term))
        held = held_terms()
    except ExplorerUnavailable:
        return _unavailable_json("The timetable database is unavailable.")
    if current is None:
        return _unavailable_json("No timetable has been loaded yet.")

    dates = TERMS.get(term)
    default = default_term()
    body = PublicationResponse(
        apiVersion=PUBLICATION_API_VERSION,
        term=tm.slug(term),
        stage=current["stage"],
        terms=[
            {
                "term": tm.slug(entry["term"]),
                "label": tm.label(entry["term"], entry["stage"]),
                "academicYear": entry["term"][0],
                "number": entry["term"][1],
                "stage": entry["stage"],
                "publicationId": entry["publication_id"],
                "default": entry["term"] == default,
            }
            for entry in held
        ],
        publication={
            "id": current["publication_id"],
            "revision": current["revision"],
            "publishedAt": _iso(current["published_at"]),
            "loadedAt": _iso(current["loaded_at"]),
            "resourceCount": current["resource_count"],
        },
        semester={
            "label": label,
            "academicYear": term[0],
            "number": term[1],
            "weekOne": dates.week_one.isoformat() if dates else None,
            "totalWeeks": tm.total_weeks(term),
        },
        sync={
            "checkedAt": _iso(current["checked_at"]),
            "updatePending": current["update_pending"],
        },
    )
    return JSONResponse(body.model_dump(), headers={"Cache-Control": "no-store"})


@api_router.get("/sessions")
async def timetable_sessions(
    codes: str = Query(
        ...,
        description=(
            "Comma-separated course codes, with or without the space: "
            "COMP 1601,COMP2601. Unrecognised codes come back in notFound."
        ),
        examples=["COMP 1601,COMP 2601"],
    ),
    term: tm.TermKey = Depends(term_param),
):
    """
    Sessions for a set of courses in a term, shaped for the timetable builder.

    Unrecognised codes are reported in `notFound` rather than failing the
    request, because a list pasted off a registration screenshot is expected to
    be of mixed quality and the courses that did resolve are still worth
    having.
    """
    wanted = _split_codes(codes)
    if not wanted:
        raise HTTPException(
            status_code=400, detail="codes must name at least one course"
        )
    if len(wanted) > MAX_CODES_PER_REQUEST:
        raise HTTPException(
            status_code=400,
            detail=(
                f"{len(wanted)} codes requested; this endpoint takes at most "
                f"{MAX_CODES_PER_REQUEST} per request"
            ),
        )

    try:
        index = cached(
            term_key("code_index", term),
            lambda: eq.build_code_index(query(eq.course_codes, term)),
        )
        freshness = cached(term_key("freshness", term), lambda: query(eq.freshness, term))
        publication_id = freshness.get("publication_id")
        # The builder prints this on a student's timetable. The id alone is a
        # serial number and says nothing on paper; the date says how old the
        # data behind the page is.
        published_at = _iso(freshness.get("published_at"))

        # Resolved codes keep the caller's order and lose duplicates, so that
        # asking for the same course twice is one entry rather than two.
        resolved: dict[str, str] = {}
        not_found: list[str] = []
        for raw in wanted:
            published = eq.resolve_published_code(raw, index)
            if published is None:
                not_found.append(raw)
            else:
                resolved.setdefault(published, raw)

        # Sessions are cached per course, so overlapping requests share their
        # work: adding a seventh course does not re-fetch the other six.
        courses: dict[str, Any] = {}
        misses = []
        for code in resolved:
            hit = cache_get(term_key(f"sessions:{code}", term), stat="sessions")
            if hit is MISSING:
                misses.append(code)
            else:
                courses[code] = hit

        if misses:
            generation = _cache_generation
            for course in query(eq.sessions_for_courses, term, misses):
                cache_put(
                    term_key(f"sessions:{course['code']}", term), course, generation
                )
                courses[course["code"]] = course
    except ExplorerUnavailable as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)

    return JSONResponse(
        {
            "publicationId": publication_id,
            "publishedAt": published_at,
            "term": tm.slug(term),
            # "inspection" while the term's timetable is UWI's draft.
            "stage": freshness.get("stage"),
            "courses": [courses[code] for code in resolved if code in courses],
            "notFound": not_found,
        },
        headers={"Cache-Control": "public, max-age=300"},
    )


@api_router.get("/changes")
async def timetable_changes(
    codes: str = Query(
        ...,
        description=(
            "Comma-separated course codes, with or without the space. "
            "Unrecognised codes come back in notFound; recognised courses "
            "with nothing to report are simply absent from changes."
        ),
        examples=["ECCD 0110,FREN 3401"],
    ),
    since: int | None = Query(
        None,
        description=(
            "The publication the caller's timetable was built against. "
            "Omit for the previous publication, which is the right answer "
            "for someone who has not built one."
        ),
    ),
    term: tm.TermKey = Depends(term_param),
):
    """
    What changed for a set of courses, for the timetable builder.

    The answer depends on who is asking. A visitor wants the last republish;
    a student wants everything since the publication their timetable was
    built against, however many republishes ago that was. `since` is how they
    say which.

    That difference is computed as a direct diff between the two publications,
    never by replaying the hops between them: a class that moved and moved
    back would otherwise be reported as two changes when the honest answer is
    none. See CHANGES-FEED-SPEC.md section 4.5.
    """
    wanted = _split_codes(codes)
    if not wanted:
        raise HTTPException(
            status_code=400, detail="codes must name at least one course"
        )
    if len(wanted) > MAX_CODES_PER_REQUEST:
        raise HTTPException(
            status_code=400,
            detail=(
                f"{len(wanted)} codes requested; this endpoint takes at most "
                f"{MAX_CODES_PER_REQUEST} per request"
            ),
        )

    try:
        index = cached(
            term_key("code_index", term),
            lambda: eq.build_code_index(query(eq.course_codes, term)),
        )

        resolved: dict[str, str] = {}
        unresolved: list[str] = []
        for raw in wanted:
            published = eq.resolve_published_code(raw, index)
            if published is None:
                unresolved.append(raw)
            else:
                resolved.setdefault(published, raw)

        # Unresolved codes are asked about too, rather than dismissed here.
        # A code that stopped resolving is exactly the symptom of a rename,
        # and a saved timetable holding `EDMA 11**` needs to be told it is now
        # `EDMA 1142` - which is the one answer "not found" cannot give.
        asked = list(resolved) + unresolved

        # A returning student's page asks this on every visit. The cache is
        # bounded, so the many possible course combinations cannot fill it.
        result = (
            cached(
                term_key(f"changes_for:{since}:{','.join(asked)}", term),
                lambda: query(cq.changes_for_courses, term, asked, since),
                stat="changes_for",
            )
            if asked
            else None
        )
    except ExplorerUnavailable as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)

    # A code that came back as a rename is not missing; it moved.
    renamed_from = {
        change["previousCode"]
        for change in (result or {}).get("changes", [])
        if change.get("previousCode")
    }
    not_found = [code for code in unresolved if code not in renamed_from]

    if result is None:
        # One publication, or nothing resolved. Neither is an error: there is
        # simply nothing that changed.
        return JSONResponse(
            {
                "fromPublicationId": None,
                "toPublicationId": None,
                "publishedAt": None,
                "previousPublishedAt": None,
                "sinceUnavailable": False,
                "changes": [],
                "notFound": not_found,
            },
            headers={"Cache-Control": "public, max-age=300"},
        )

    return JSONResponse(
        {
            "fromPublicationId": result["from_id"],
            "toPublicationId": result["to_id"],
            "publishedAt": _iso(result["to_published_at"]),
            "previousPublishedAt": _iso(result["from_published_at"]),
            # True when the caller named a publication the warehouse no longer
            # holds, so the answer is the default hop rather than theirs.
            "sinceUnavailable": result["since_unavailable"],
            "changes": result["changes"],
            "notFound": not_found,
        },
        headers={"Cache-Control": "public, max-age=300"},
    )


#: How often a subscribed calendar is asked to fetch again. UWI republished
#: ten times in nine weeks, so a day is too slow; Google ignores the hint and
#: takes 8-24 hours whatever it says, which the page tells students.
FEED_REFRESH_HOURS = 6


def _short_date(value: datetime) -> str:
    """"9 Oct 2026", as the builder writes a publication date."""
    return f"{value.day} {value.strftime('%b %Y')}"


def _feed_error(status_code: int, message: str) -> PlainTextResponse:
    # Plain text, because the reader is a calendar app's error log or a
    # student who pasted the link into a browser, not a script.
    return PlainTextResponse(message, status_code=status_code, headers={"Cache-Control": "no-store"})


@api_router.api_route("/calendar.ics", methods=["GET", "HEAD"])
async def timetable_calendar(
    request: Request,
    t: str = Query(
        ...,
        description=(
            "The subscription token the timetable builder made: the student's "
            "courses and chosen classes, encoded. Nothing is stored server-side."
        ),
    ),
):
    """
    A student's timetable as a calendar their phone subscribes to.

    Fetched by Google, Apple or Outlook every few hours, so every republish
    reaches the student without a re-import. The link carries their choices
    (SUBSCRIPTION-FEED-SPEC.md), and each fetch resolves them against the
    current publication with the browser's own rules: the same class under a
    new id, a room change, a move that can be followed. What cannot be
    resolved is not guessed; it becomes a note in their calendar.

    Read-only and public, like the rest of this router: the link names
    courses, not a person.
    """
    try:
        token = sub.decode_token(t)
    except sub.TokenError:
        return _feed_error(
            400,
            "This is not a calendar link this site made, or it was cut short. "
            "Open your timetable and copy the subscription link again.",
        )

    # The token's publication names its term, so a semester 1 subscription
    # keeps serving semester 1 after the default moves on. A publication the
    # warehouse does not hold gives the default term. SEMESTERS-SPEC.md 7.3.
    try:
        term = publication_terms().get(token.publication_id) or default_term()
    except ExplorerUnavailable:
        return _feed_error(503, "The timetable is not reachable right now.")
    teaching = teaching_calendar_context(term)
    if teaching is None:
        return _feed_error(503, "The timetable's dates are not available right now.")

    try:
        index = cached(
            term_key("code_index", term),
            lambda: eq.build_code_index(query(eq.course_codes, term)),
        )
        freshness = cached(term_key("freshness", term), lambda: query(eq.freshness, term))
        publication_id = freshness.get("publication_id")

        published = {
            wanted.code: eq.resolve_published_code(wanted.code, index)
            for wanted in token.courses
        }
        current: dict[str, Any] = {}
        misses = []
        for code in {p for p in published.values() if p}:
            hit = cache_get(term_key(f"sessions:{code}", term), stat="sessions")
            if hit is MISSING:
                misses.append(code)
            else:
                current[code] = hit
        if misses:
            generation = _cache_generation
            for course in query(eq.sessions_for_courses, term, sorted(misses)):
                cache_put(
                    term_key(f"sessions:{course['code']}", term), course, generation
                )
                current[course["code"]] = course
        by_token_code = {
            code: current[p] for code, p in published.items() if p and p in current
        }

        # The old publication is read only when some choice no longer
        # matches, and only one the warehouse holds: a link cannot make the
        # server query publications that never existed.
        hashes = {
            sub.slot_hash(s)
            for course in by_token_code.values()
            for s in course.get("sessions") or []
        }
        stale = any(p not in hashes for wanted in token.courses for p in wanted.picks)
        previous = None
        if stale and token.publication_id != publication_id:
            known = cached("publication_ids", lambda: query(eq.publication_ids))
            if token.publication_id in known:
                codes = sorted({w.code for w in token.courses})
                previous = cached(
                    f"slots:{token.publication_id}:{','.join(codes)}",
                    lambda: query(eq.publication_slots, codes, token.publication_id),
                    stat="slots",
                )
    except ExplorerUnavailable:
        return _feed_error(503, "The timetable is not reachable right now.")

    plan = sub.plan_feed(token, by_token_code, previous)
    published_at = freshness.get("published_at")
    calendar = ics.build_calendar(
        plan.weekly,
        plan.dated,
        week_one=date.fromisoformat(teaching["weekOne"]),
        # The publication's own time, not the fetch's, so the same
        # publication always yields the same bytes and the ETag holds.
        now=published_at or datetime(1970, 1, 1, tzinfo=timezone.utc),
        publication_id=publication_id,
        published_label=_short_date(published_at.astimezone(CAMPUS_TZ)) if published_at else "",
        page_url=str(request.base_url).rstrip("/") + "/calendar",
        name="UWI timetable",
        refresh_hours=FEED_REFRESH_HOURS,
        notes=plan.notes,
        today=datetime.now(CAMPUS_TZ).date(),
    )

    # Counts only: the token is a course list, and logs are not the place
    # to keep students' course lists.
    logger.info(
        "timetable.feed",
        extra={
            "event": "timetable.feed",
            "courses": len(token.courses),
            "picks": sum(len(c.picks) for c in token.courses),
            "followed": plan.followed,
            "notes": len(plan.notes),
            "events": calendar.events,
            "behind": token.publication_id != publication_id,
        },
    )

    etag = '"' + hashlib.sha256(calendar.text.encode("utf-8")).hexdigest()[:24] + '"'
    headers = {
        "ETag": etag,
        "Cache-Control": f"public, max-age={FEED_REFRESH_HOURS * 3600}",
        "Content-Disposition": 'inline; filename="uwi-timetable.ics"',
    }
    if etag in request.headers.get("if-none-match", ""):
        return Response(status_code=304, headers=headers)
    return Response(
        content=calendar.text,
        media_type="text/calendar; charset=utf-8",
        headers=headers,
    )
