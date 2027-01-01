"""
`HIDDEN_PAGES=clashes` takes the clash pages off the site.

A scraper walking the clash grid from a new address each time was most of the
site's traffic on 1 Jan 2027. What matters is that refusing it costs the
database nothing.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import explore_router
import main
from test_explore_clash_links import client, warehouse  # noqa: F401
from timetable_extractor import hidden_pages as hp

CLASH_PATHS = [
    "/explore/clashes",
    "/explore/clashes/",
    "/explore/clashes?highlight=VART+1405&level=1&subject=VART&term=2026-27-s1",
    "/explore/clashes/rooms",
    "/explore/clashes/history",
]


@pytest.fixture
def hidden(monkeypatch):
    monkeypatch.setenv("HIDDEN_PAGES", "clashes")


def test_the_flag_reads_names_and_ignores_typos():
    assert hp.hidden_pages({}) == frozenset()
    assert hp.hidden_pages({"HIDDEN_PAGES": " Clashes ,"}) == {"clashes"}
    assert hp.hidden_pages({"HIDDEN_PAGES": "clash, rooms"}) == frozenset()


@pytest.mark.parametrize("path", CLASH_PATHS)
def test_a_hidden_page_is_404_without_touching_the_warehouse(client, warehouse, hidden, path):
    response = client.get(path, follow_redirects=False)
    assert response.status_code == 404
    assert 'href="/explore"' in response.text
    assert "x-request-id" in response.headers
    assert warehouse.calls == []


@pytest.mark.parametrize(
    "url", ["/explore", "/explore/course/COMP 2601", "/explore/room/FST 414", "/calendar"]
)
def test_no_page_links_to_a_hidden_one(client, hidden, url):
    response = client.get(url)
    assert response.status_code == 200
    assert "/explore/clashes" not in response.text
    assert "Free rooms" in response.text


def test_the_refusal_names_the_agent(client, hidden, caplog):
    with caplog.at_level("INFO"):
        client.get("/explore/clashes", headers={"User-Agent": "SomeBot/1.0"})
    assert any("SomeBot/1.0" in r.getMessage() for r in caplog.records)


def test_unset_leaves_the_pages_up(client, monkeypatch):
    monkeypatch.delenv("HIDDEN_PAGES", raising=False)
    assert client.get("/explore/clashes").status_code == 200


# POST /admin/refresh


def test_refresh_needs_the_admin_key():
    route = next(r for r in main.app.routes if getattr(r, "path", "") == "/admin/refresh")
    assert main.require_admin_key in [d.call for d in route.dependant.dependencies]


def test_refresh_makes_the_next_visit_read_again(client, warehouse):
    main.app.dependency_overrides[main.require_admin_key] = lambda: "key"
    try:
        client.get("/explore")
        seen = len(warehouse.asked("course_index"))
        client.get("/explore")
        assert len(warehouse.asked("course_index")) == seen
        assert client.post("/admin/refresh").json() == {"refreshed": True}
        client.get("/explore")
        assert len(warehouse.asked("course_index")) == seen + 1
    finally:
        main.app.dependency_overrides.pop(main.require_admin_key)
