"""
The saved logs of the live site, and what they say woke the database.

The sample lines are the platform's own shape on 1 Jan 2027: uvicorn's line
wrapped at 80 columns and split into separate entries.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import explore_router
import main
from timetable_extractor import observability
from timetable_extractor import site_logs as sl

START = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)


def entry(seconds, message):
    at = START + timedelta(seconds=seconds)
    return {"timestamp": at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "message": message, "level": "info"}


def access(seconds, client, target, status=200):
    return entry(seconds, f'      INFO   {client}:0 - "GET {target} HTTP/1.1" {status}')


def told(seconds, path, status=200, reads=0, agent="Chrome", ms=12.0):
    return entry(seconds, json.dumps({
        "event": "request", "path": path, "status": status, "db_reads": reads,
        "user_agent": agent, "duration_ms": ms,
    }))


def visit(minutes, reads=1, client="1.1.1.1", path="/explore"):
    return sl.Visit(at=START + timedelta(minutes=minutes), path=path, status=200,
                    client=client, db_reads=reads)


# Reading


def test_a_wrapped_line_is_put_back_together():
    seen = sl.visits([
        entry(0, "INFO    timetable.explore explore.query"),
        entry(0.1, "INFO    timetable.http request"),
        entry(0.2, '      INFO   196.189.25.18:0 - "GET                                            '),
        entry(0.2001, "             /explore/clashes?highlight=VART+1803&level=1&subject=VART&term=2026"),
        entry(0.2002, '             -27-s1 HTTP/1.1" 200'),
    ])
    assert len(seen) == 1
    assert seen[0].client == "196.189.25.18"
    assert seen[0].path == "/explore/clashes?highlight=VART+1803&level=1&subject=VART&term=2026-27-s1"
    assert seen[0].status == 200
    assert seen[0].db_reads is None and seen[0].used_database


def test_an_ipv6_address_is_read_whole():
    assert sl.visits([access(0, "2803:1500:1c03:146::1", "/explore")])[0].client == "2803:1500:1c03:146::1"


def test_the_apps_line_is_joined_to_uvicorns():
    seen = sl.visits([
        told(0, "/explore/staff/CHIN,Tricia", reads=2, agent="SomeBot"),
        access(0.01, "1.1.1.1", "/explore/staff/CHIN%2CTricia?term=2026-27-s1"),
    ])
    assert len(seen) == 1
    assert (seen[0].client, seen[0].agent, seen[0].db_reads) == ("1.1.1.1", "SomeBot", 2)


def test_overlapping_requests_keep_their_own_details():
    seen = sl.visits([
        told(0, "/a", reads=1), told(0.01, "/b", reads=0),
        access(0.02, "2.2.2.2", "/b"), access(0.03, "1.1.1.1", "/a"),
    ])
    assert {(v.client, v.db_reads) for v in seen} == {("1.1.1.1", 1), ("2.2.2.2", 0)}


def test_a_request_without_uvicorns_line_still_counts():
    assert [v.path for v in sl.visits([told(0, "/explore", reads=1)])] == ["/explore"]


def test_a_count_of_no_reads_beats_a_slow_read_nearby():
    seen = sl.visits([
        entry(0, json.dumps({"event": "explore.query", "slow": True})),
        told(0.1, "/health", reads=0), access(0.11, "1.1.1.1", "/health"),
    ])
    assert not seen[0].used_database


# What woke it


def test_a_wake_needs_five_idle_minutes_before_it():
    seen = [visit(0), visit(3), visit(7, reads=0), visit(8), visit(30)]
    assert [v.at.minute for v in sl.wakes(seen)] == [0, 8, 30]


def test_awake_time_runs_five_minutes_past_the_last_read():
    assert sl.awake_seconds([]) == 0
    assert sl.awake_seconds([visit(0)]) == 300
    assert sl.awake_seconds([visit(0), visit(3), visit(60)]) == 180 + 300 + 300


def test_a_scraper_with_a_new_address_each_time_is_noticed():
    scraper = [visit(i, client=f"10.0.0.{i}", path=f"/explore/clashes?highlight=C{i}") for i in range(20)]
    assert "20 requests for /explore/clashes?highlight from 20 addresses" in sl.suspects(scraper)[0]


def test_people_loading_whole_pages_are_not_suspects():
    people = []
    for i in range(20):
        people += [visit(i, client=f"10.0.0.{i}"),
                   visit(i, client=f"10.0.0.{i}", path="/assets/js/explore.js")]
    assert sl.suspects(people) == []


def test_one_address_walking_the_site_is_noticed():
    assert "from 9.9.9.9" in sl.suspects([visit(i, client="9.9.9.9", path=f"/p{i}") for i in range(60)])[0]


def test_the_report_names_the_visit_that_woke_it():
    text = sl.report([visit(0, path="/explore/staff/X")], START + timedelta(minutes=20))
    assert "woken 1 times" in text and "20 min ago" in text and "/explore/staff/X" in text
    assert "Too short a period" in text
    assert "judged by slow reads" not in text


def test_a_visitors_name_cannot_control_the_terminal():
    seen = [sl.Visit(at=START, path="/x", status=200, agent="a\x1b[2Jb")]
    assert "\x1b" not in sl.report(seen, START) + sl.listing(seen, "/x")


# Keeping


def test_saving_twice_adds_nothing(tmp_path):
    lines = [access(0, "1.1.1.1", "/explore"), access(86_400, "1.1.1.1", "/explore")]
    assert sl.save(tmp_path / "logs", lines) == (2, False)
    assert sl.save(tmp_path / "logs", lines) == (0, False)
    assert sl.load(tmp_path / "logs") == lines
    assert sl.load(tmp_path / "logs", START + timedelta(hours=1)) == lines[1:]


def test_a_full_fetch_that_does_not_reach_back_says_lines_were_missed(tmp_path, monkeypatch):
    monkeypatch.setattr(sl, "MAX_LINES", 2)
    sl.save(tmp_path, [access(0, "1.1.1.1", "/a")])
    assert sl.save(tmp_path, [access(50, "1.1.1.1", "/b"), access(60, "1.1.1.1", "/c")]) == (2, True)
    assert sl.save(tmp_path, [access(60, "1.1.1.1", "/c"), access(70, "1.1.1.1", "/d")]) == (1, False)


def test_pruning_takes_only_old_day_files(tmp_path):
    for name in ("2026-11-01.jsonl", "2026-12-31.jsonl", "2026-11-01-notes.txt"):
        (tmp_path / name).write_text("")
    assert sl.prune(tmp_path, START) == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == ["2026-11-01-notes.txt", "2026-12-31.jsonl"]


def test_a_failed_fetch_says_how_to_sign_in(monkeypatch):
    class Done:
        stdout, stderr = "", "Not logged in"
    monkeypatch.setattr(sl.subprocess, "run", lambda *a, **k: Done)
    with pytest.raises(sl.FetchFailed, match="fastapi login"):
        sl.fetch()


# What the app records


class FakePool:
    def connection(self):
        return self

    def __enter__(self):
        return object()

    def __exit__(self, *exc):
        return False


def test_a_request_logs_its_reads_and_its_browser(monkeypatch, caplog):
    def no_rows(conn, *args):
        return None

    monkeypatch.setattr(explore_router, "get_pool", lambda: FakePool())
    monkeypatch.setattr(
        explore_router, "held_terms", lambda: explore_router.query(no_rows) or []
    )
    explore_router.clear_cache()
    with caplog.at_level(logging.INFO):
        client = TestClient(main.app, raise_server_exceptions=False)
        client.get("/explore/clashes?term=2026-27-s1", headers={"User-Agent": "SomeBot/1.0"})
        client.get("/health", headers={"User-Agent": "x" * 500})
    explore_router.clear_cache()
    lines = [r for r in caplog.records if getattr(r, "event", "") == "request"]
    assert lines[0].db_reads >= 1 and lines[0].user_agent == "SomeBot/1.0"
    assert lines[1].db_reads == 0 and len(lines[1].user_agent) == 200


def test_reads_outside_a_request_are_not_counted():
    with observability.database_read():
        pass
    with observability.database_use() as use:
        with pytest.raises(ValueError), observability.database_read():
            raise ValueError
    assert use.reads == 1
