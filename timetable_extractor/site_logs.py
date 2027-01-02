"""
Keep the live site's logs, and say what woke the database.

Neon bills for time awake, and its dashboard says only that it was "active 20
minutes ago". On 1 Jan 2027 answering "by whom?" took a fresh throwaway script
each time, against logs the platform keeps for about a day. This saves them
under `logs/` and reports the wake-ups, the busiest pages and likely scrapers.

    uv run python -m timetable_extractor.site_logs            # fetch, then report
    uv run python -m timetable_extractor.site_logs --days 7   # over a week
    uv run python -m timetable_extractor.site_logs --no-fetch --find /explore/staff

It reads logs only and never connects to the database, so looking does not
wake it. The files hold visitors' IP addresses: `logs/` is ignored by git and
files older than `KEEP_DAYS` are deleted.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import unquote

from timetable_extractor.constants import CAMPUS_TZ

LOG_DIR = Path("logs")

#: Long enough to cover a billing month, no longer, since these are addresses.
KEEP_DAYS = 30

#: The most lines FastAPI Cloud returns at once. There is no way to ask for
#: the ones before them, so a busy stretch can only be caught by fetching often.
MAX_LINES = 1000

#: How long Neon waits after the last query before it sleeps.
IDLE_SECONDS = 300

#: Neon's smallest compute size. The estimate assumes it never scales up.
SMALLEST_CU = 0.25

#: How far apart the app's line and uvicorn's line for one request can be.
SAME_REQUEST_SECONDS = 2.0

_DAY_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.jsonl$")
_ACCESS = re.compile(r'(\S+):\d+ - "([A-Z]+)\s*(/.*?)\s*HTTP/[\d.]+"\s*(\d{3})')
#: uvicorn's lines are wrapped at 80 columns, and the rest arrives as separate
#: entries indented this far.
_WRAPPED = re.compile(r"^ {13}\S")
#: Pages with one address per thing, which are counted together.
_ONE_EACH = re.compile(r"^(/explore/(?:course|room|staff|faculty)/).+")


class FetchFailed(RuntimeError):
    """The platform's log command did not return logs."""


@dataclass
class Visit:
    """One request, from whichever of its log lines were found."""

    at: datetime
    path: str
    status: int
    client: str = ""
    agent: str | None = None
    duration_ms: float | None = None
    #: None when the app did not say, as before this was recorded.
    db_reads: int | None = None
    #: A read slow enough to be logged by itself, as one that wakes Neon is.
    slow_read: bool = False

    @property
    def used_database(self) -> bool:
        return self.slow_read if self.db_reads is None else self.db_reads > 0

    @property
    def is_asset(self) -> bool:
        return self.path.startswith(("/assets", "/favicon"))


# Fetching and keeping


def fetch(since: str = "1d") -> list[dict[str, Any]]:
    """The live site's latest log entries, oldest first."""
    try:
        done = subprocess.run(
            [sys.executable, "-m", "fastapi", "cloud", "logs", "--no-follow",
             "--json", "--tail", str(MAX_LINES), "--since", since],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            # No input, so an expired login fails instead of waiting at a prompt.
            stdin=subprocess.DEVNULL, timeout=90,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        entries = json.loads(done.stdout)["data"]["logs"]
    except subprocess.TimeoutExpired as exc:
        raise FetchFailed("FastAPI Cloud did not answer within 90 seconds.") from exc
    except (ValueError, KeyError, TypeError) as exc:
        said = (done.stderr or done.stdout).strip()[-500:]
        raise FetchFailed(
            f"Could not fetch the logs. If the login has expired, run "
            f"`uv run fastapi login`.\n{said}"
        ) from exc
    return sorted(entries, key=lambda entry: entry["timestamp"])


def load(directory: Path, since: datetime | None = None) -> list[dict[str, Any]]:
    """Every saved entry, oldest first, from `since` on."""
    entries = []
    for path in _day_files(directory):
        if since and path.stem < since.strftime("%Y-%m-%d"):
            continue
        with path.open(encoding="utf-8") as lines:
            entries += [json.loads(line) for line in lines if line.strip()]
    if since:
        entries = [e for e in entries if _when(e["timestamp"]) >= since]
    return sorted(entries, key=lambda entry: entry["timestamp"])


def save(directory: Path, entries: list[dict[str, Any]]) -> tuple[int, bool]:
    """
    Add entries to one file per UTC day, leaving out those already there.

    Returns how many were new, and whether lines were missed: a full fetch
    that starts after the newest saved line leaves a stretch nobody saw.
    """
    directory.mkdir(exist_ok=True)
    held = load(directory)
    seen = {(e["timestamp"], e["message"]) for e in held}
    missed = bool(
        held and len(entries) >= MAX_LINES
        and entries[0]["timestamp"] > held[-1]["timestamp"]
    )
    fresh: dict[str, list[str]] = defaultdict(list)
    for entry in entries:
        key = (entry["timestamp"], entry["message"])
        if key not in seen:
            seen.add(key)
            fresh[entry["timestamp"][:10]].append(json.dumps(entry, ensure_ascii=False))
    for day, lines in fresh.items():
        with (directory / f"{day}.jsonl").open("a", encoding="utf-8", newline="\n") as out:
            out.write("\n".join(lines) + "\n")
    return sum(map(len, fresh.values())), missed


def prune(directory: Path, now: datetime) -> int:
    """Delete day files past `KEEP_DAYS`. Only files this module names."""
    oldest = (now - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    old = [path for path in _day_files(directory) if path.stem < oldest]
    for path in old:
        path.unlink()
    return len(old)


def _day_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.iterdir() if _DAY_FILE.match(p.name))


def _when(timestamp: str) -> datetime:
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00"))


# Reading


def visits(entries: Iterable[dict[str, Any]]) -> list[Visit]:
    """
    The requests in the logs, each joined from up to three lines.

    uvicorn's line has the address and query; the app's own, when `LOG_FORMAT`
    is json, has the browser name, time taken and database reads; and a slow
    read is a line of its own just before them. Plain-text logs have only the
    first and a bare mention of the last, so what they lack stays None.
    """
    found: list[Visit] = []
    told: list[Visit] = []  # app lines still waiting for uvicorn's
    slow_at: datetime | None = None

    for at, message in _unwrapped(entries):
        event = _json_event(message)
        name = event.get("event") if event else None
        if name == "explore.query" or (event is None and message.endswith(" explore.query")):
            slow_at = at
            continue
        if name == "request":
            told.append(Visit(
                at=at, path=str(event.get("path", "")), status=int(event.get("status", 0)),
                agent=event.get("user_agent"), duration_ms=event.get("duration_ms"),
                db_reads=event.get("db_reads"),
            ))
            continue
        access = _ACCESS.search(message)
        if not access:
            continue
        client, _method, target, status = access.groups()
        visit = Visit(at=at, path=target, status=int(status), client=client)
        for waiting in told:
            if (waiting.status == visit.status
                    and waiting.path == unquote(target.split("?")[0])
                    and (at - waiting.at).total_seconds() <= SAME_REQUEST_SECONDS):
                visit.agent = waiting.agent
                visit.duration_ms = waiting.duration_ms
                visit.db_reads = waiting.db_reads
                told.remove(waiting)
                break
        if slow_at and not visit.is_asset:
            visit.slow_read = (at - slow_at).total_seconds() <= SAME_REQUEST_SECONDS
            slow_at = None
        found.append(visit)
    # An app line whose uvicorn line was cut off still counts as a request.
    return sorted(found + told, key=lambda visit: visit.at)


def _unwrapped(entries: Iterable[dict[str, Any]]) -> list[tuple[datetime, str]]:
    """Entries with uvicorn's wrapped lines put back together."""
    lines: list[tuple[datetime, str]] = []
    for entry in entries:
        message = entry["message"]
        if _WRAPPED.match(message) and lines:
            at, start = lines[-1]
            lines[-1] = (at, start + message.strip())
        else:
            lines.append((_when(entry["timestamp"]), message.strip()))
    return lines


def _json_event(message: str) -> dict[str, Any] | None:
    if not message.startswith("{"):
        return None
    try:
        event = json.loads(message)
    except ValueError:
        return None
    return event if isinstance(event, dict) else None


def wakes(seen: list[Visit]) -> list[Visit]:
    """The requests that found the database asleep: none in the five minutes before."""
    found, last = [], None
    for visit in seen:
        if not visit.used_database:
            continue
        if last is None or (visit.at - last).total_seconds() >= IDLE_SECONDS:
            found.append(visit)
        last = visit.at
    return found


def awake_seconds(seen: list[Visit]) -> float:
    """Time awake those requests account for, each holding it up five minutes."""
    times = [visit.at for visit in seen if visit.used_database]
    if not times:
        return 0.0
    gaps = ((b - a).total_seconds() for a, b in zip(times, times[1:]))
    return sum(min(gap, IDLE_SECONDS) for gap in gaps) + IDLE_SECONDS


def shape(path: str) -> str:
    """A request's kind: the page, and which parameters it named."""
    page, _, query = path.partition("?")
    page = _ONE_EACH.sub(r"\1*", page)
    names = sorted({part.split("=")[0] for part in query.split("&") if part})
    return page + (f"?{'&'.join(names)}" if names else "")


def suspects(seen: list[Visit]) -> list[str]:
    """
    Traffic that does not look like people, described.

    A browser loads a page's scripts and styles; a scraper reading the HTML
    does not. Rotating addresses defeat a count per address, so the first
    check looks for one kind of page asked for once each by many.
    """
    with_assets = {v.client for v in seen if v.is_asset}
    bare = [v for v in seen if v.client and not v.is_asset and v.client not in with_assets]
    found = []

    kinds: dict[str, list[Visit]] = defaultdict(list)
    for visit in bare:
        kinds[shape(visit.path)].append(visit)
    for kind, group in sorted(kinds.items(), key=lambda item: -len(item[1])):
        clients = {v.client for v in group}
        if len(clients) >= 15 and len(group) <= 2 * len(clients):
            found.append(f"{len(group)} requests for {kind} from {len(clients)} "
                         f"addresses, none loading scripts or styles")

    for client, count in Counter(v.client for v in bare).most_common(3):
        if count >= 60:
            found.append(f"{count} requests from {client}, none loading scripts or styles")
    return found


# The report


def report(seen: list[Visit], now: datetime) -> str:
    """The whole report as text. Times are campus time."""
    if not seen:
        return "No requests in the saved logs for this period."
    pages = [v for v in seen if not v.is_asset]
    hours = max((now - seen[0].at).total_seconds() / 3600, 1 / 60)
    out = [
        f"{_clock(seen[0].at)} to {_clock(now)}: {len(pages)} page requests from "
        f"{len({v.client for v in pages if v.client})} addresses",
        "",
    ]

    woke = wakes(seen)
    awake = awake_seconds(seen) / 3600
    monthly = awake / hours * 24 * 30 * SMALLEST_CU
    out.append(f"DATABASE: woken {len(woke)} times, awake about {awake:.1f} of {hours:.1f} hours")
    if hours >= 6:
        out.append(f"  About {monthly:.0f} CU-hours a month at this rate, at {SMALLEST_CU} CU")
    else:
        out.append("  Too short a period to estimate a month from")
    if any(v.db_reads is None for v in pages):
        out.append("  Some requests do not say whether they used the database, so "
                   "wake-ups there are judged by slow reads and awake time may be low")
    for visit in woke[-20:]:
        ago = int((now - visit.at).total_seconds() // 60)
        out.append(f"  {_clock(visit.at)}  {_ago(ago):>12}  {visit.client or '?':<39}  {visit.path[:90]}")
    if len(woke) > 20:
        out.append(f"  (the latest 20 of {len(woke)})")

    out += ["", "BUSIEST PAGES"]
    for kind, count in Counter(shape(v.path) for v in pages).most_common(10):
        out.append(f"  {count:>5}  {kind}")

    slow = sorted((v for v in pages if v.duration_ms), key=lambda v: -v.duration_ms)[:5]
    if slow:
        out += ["", "SLOWEST PAGES"]
        out += [f"  {v.duration_ms / 1000:>5.1f}s  {_clock(v.at)}  {v.path[:90]}" for v in slow]

    agents = Counter(v.agent for v in pages if v.agent)
    if agents:
        out += ["", "BROWSERS AND BOTS (by what they call themselves)"]
        out += [f"  {count:>5}  {_plain(agent)[:110]}" for agent, count in agents.most_common(8)]

    out += ["", "POSSIBLE SCRAPERS"]
    out += [f"  {line}" for line in suspects(seen)] or ["  None"]

    errors = Counter((v.status, shape(v.path)) for v in pages if v.status >= 500)
    if errors:
        out += ["", "ERRORS"]
        out += [f"  {count:>5}  {status} {kind}" for (status, kind), count in errors.most_common(10)]
    return "\n".join(out)


def listing(seen: list[Visit], text: str) -> str:
    """Every request whose path, address or browser name contains `text`."""
    wanted = text.lower()
    lines = []
    for v in seen:
        if wanted in f"{v.path} {unquote(v.path)} {v.client} {v.agent or ''}".lower():
            reads = "?" if v.db_reads is None else v.db_reads
            lines.append(f"{_clock(v.at)}  {v.status}  db reads {reads}  {v.client or '?'}  "
                         f"{v.path}  {_plain(v.agent or '')}".rstrip())
    return "\n".join(lines) or f"Nothing matches {text!r}."


def _clock(at: datetime) -> str:
    return at.astimezone(CAMPUS_TZ).strftime("%d %b %H:%M:%S")


def _ago(minutes: int) -> str:
    return f"{minutes} min ago" if minutes < 120 else f"{minutes // 60} h ago"


def _plain(text: str) -> str:
    """A visitor chose this text, so no control characters reach the terminal."""
    return "".join(ch if ch.isprintable() else "?" for ch in text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Save the live site's logs and report on them.")
    parser.add_argument("--days", type=float, default=1, help="how far back to report (default 1)")
    parser.add_argument("--no-fetch", action="store_true", help="use only the saved logs")
    parser.add_argument("--find", metavar="TEXT",
                        help="list requests whose path, address or browser name contains TEXT")
    parser.add_argument("--dir", type=Path, default=LOG_DIR, help="where logs are kept")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")

    if not args.no_fetch:
        try:
            added, missed = save(args.dir, fetch())
        except FetchFailed as exc:
            print(exc, file=sys.stderr)
            return 1
        print(f"Saved {added} new log lines to {args.dir}/")
        if missed:
            print(f"Some lines were missed: more than {MAX_LINES} since the last fetch.")
        prune(args.dir, datetime.now(timezone.utc))

    now = datetime.now(timezone.utc)
    seen = visits(load(args.dir, now - timedelta(days=args.days)))
    print()
    print(listing(seen, args.find) if args.find else report(seen, now))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
