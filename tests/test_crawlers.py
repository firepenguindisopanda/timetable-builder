"""
Crawlers are turned away from the pages that read the warehouse.

A crawl from Meta's network kept the database awake until its monthly compute
ran out (30 Dec 2026).
"""

from __future__ import annotations

from urllib.robotparser import RobotFileParser

import pytest
from fastapi.testclient import TestClient

import explore_router
import main
from timetable_extractor import crawlers

BULK = "meta-externalagent/1.1 (+https://developers.facebook.com/docs/sharing/webmasters/crawler)"
PREVIEW = "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)"
BROWSER = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/143.0 Safari/537.36"


@pytest.fixture
def queries(monkeypatch):
    """Every query attempted; each finds the warehouse unreachable."""
    asked = []

    def query(fn, *args):
        asked.append(fn.__name__)
        raise explore_router.ExplorerUnavailable("down")

    monkeypatch.setattr(explore_router, "query", query)
    explore_router.clear_cache()
    yield asked
    explore_router.clear_cache()


@pytest.fixture
def client():
    return TestClient(main.app)


def get(client, path, agent):
    return client.get(path, headers={"User-Agent": agent}, follow_redirects=False)


@pytest.mark.parametrize(
    "path",
    ["/explore", "/explore/course/COMP%201601", "/explore/staff/X?term=2026-27-s1",
     "/api/timetable/sessions?codes=COMP1601"],
)
def test_a_bulk_crawler_is_refused_without_touching_the_warehouse(client, queries, path):
    response = get(client, path, BULK)
    assert response.status_code == 403
    assert "x-request-id" in response.headers
    assert queries == []


def test_a_browser_is_not_refused(client, queries):
    assert get(client, "/explore/course/COMP%201601", BROWSER).status_code == 503
    assert "course_detail" in queries


def test_link_previews_work_until_they_become_a_crawl(client, queries):
    limit = crawlers.PREVIEW_FETCHES.limit
    codes = [get(client, "/explore/changes", PREVIEW).status_code for _ in range(limit)]
    assert 429 not in codes and 403 not in codes
    refused = get(client, "/explore/changes", PREVIEW)
    assert refused.status_code == 429
    assert int(refused.headers["retry-after"]) >= 1
    # The limit is the previewers' own; students are unaffected.
    assert get(client, "/explore/changes", BROWSER).status_code != 429


def test_the_refusal_names_the_crawler_in_the_message(client, queries, caplog):
    with caplog.at_level("INFO", logger="timetable.http"):
        get(client, "/explore", BULK)
    assert "crawler refused: meta-externalagent 403" in caplog.messages


def test_a_request_with_no_user_agent_is_served():
    assert crawlers.refusal(None, "/explore") is None


def test_robots_txt_says_what_the_code_does(client):
    response = client.get("/robots.txt")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    robots = RobotFileParser()
    robots.parse(response.text.splitlines())
    for name in crawlers.REFUSED_AGENTS:
        assert not robots.can_fetch(name, "/explore")
    assert robots.can_fetch("Googlebot", "/explore")
    assert robots.can_fetch("Googlebot", "/calendar")
    assert not robots.can_fetch("Googlebot", "/explore/staff/X")
    assert robots.can_fetch("facebookexternalhit", "/explore/course/X")
