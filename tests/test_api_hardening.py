"""
What an outsider who finds the API can do with it.

The timetable endpoints stay public: the builder calls them from students'
browsers, and anything a browser fetches without signing in, a script can
too. What these tests pin is the rest, found on 2 Dec 2026 by probing the
live site: the API docs mapped every endpoint including the admin ones,
any website could call the API from its visitors' browsers (`*` CORS), one
upload could carry any number of PDFs for the server to extract, and the
admin key could be guessed as fast as a script could ask.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import main

VALID_KEY = "test-admin-key"


class FakeSettings:
    admin_api_key = VALID_KEY


class DevToolsOn:
    dev_tools = True


class DevToolsOff:
    dev_tools = False


def make_client(dev_tools):
    main.app.dependency_overrides[main.get_admin_settings] = lambda: FakeSettings()
    main.app.dependency_overrides[main.get_dev_settings] = lambda: dev_tools
    return TestClient(main.app)


@pytest.fixture
def deployed():
    """The deployment: DEV_TOOLS unset."""
    with make_client(DevToolsOff()) as client:
        yield client
    main.app.dependency_overrides.clear()


@pytest.fixture
def dev_machine():
    with make_client(DevToolsOn()) as client:
        yield client
    main.app.dependency_overrides.clear()


# The API docs


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_the_deployment_does_not_publish_its_api_docs(deployed, path):
    assert deployed.get(path).status_code == 404


@pytest.mark.parametrize("path", ["/docs", "/redoc"])
def test_a_dev_machine_still_has_them(dev_machine, path):
    response = dev_machine.get(path)
    assert response.status_code == 200
    assert "/openapi.json" in response.text


def test_the_dev_machine_schema_lists_the_api(dev_machine):
    paths = dev_machine.get("/openapi.json").json()["paths"]
    assert "/api/timetable/sessions" in paths


def test_the_extractor_header_links_the_docs_only_where_they_exist():
    page = main.templates.env.from_string(
        '{% from "_components/nav.html" import nav with context %}{{ nav("extract", "1.0.0") }}'
    )
    assert 'href="/docs"' not in page.render(dev_tools_enabled=False)
    assert 'href="/docs"' in page.render(dev_tools_enabled=True)


# Cross-origin calls


def test_cors_allows_no_other_site_unless_configured():
    assert main.cors_origins({}) == []
    assert main.cors_origins({"CORS_ALLOW_ORIGINS": " https://a.example, ,https://b.example "}) == [
        "https://a.example", "https://b.example",
    ]
    assert main.cors_origins({"CORS_ALLOW_ORIGINS": "*"}) == ["*"]


def test_another_site_gets_no_permission_to_read_the_api(deployed):
    response = deployed.get("/health", headers={"Origin": "https://evil.example"})
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers
    assert "access-control-allow-credentials" not in response.headers


def test_another_sites_preflight_is_refused(deployed):
    response = deployed.options(
        "/health",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
    )
    assert "access-control-allow-origin" not in response.headers


# Uploads


def pdf(name="t.pdf"):
    return ("files", (name, b"%PDF-1.4 not really", "application/pdf"))


def test_one_upload_carries_at_most_ten_pdfs(deployed, monkeypatch):
    extracted = []
    monkeypatch.setattr(main, "extract_timetable", lambda path: extracted.append(path) or {})
    response = deployed.post("/extract", files=[pdf(f"{i}.pdf") for i in range(11)])
    assert response.status_code == 413
    assert "10" in response.json()["detail"]
    assert extracted == []


def test_uploads_are_limited_per_caller(deployed, monkeypatch):
    monkeypatch.setattr(main, "UPLOADS_PER_CALLER", main.SlidingWindow(limit=2, seconds=60))
    monkeypatch.setattr(main, "extract_timetable", lambda path: {})
    monkeypatch.setattr(main, "_build_extract_response",
                        lambda results: {"results": [], "total_files": 0, "total_entries": 0})
    codes = [deployed.post("/extract", files=[pdf()]).status_code for _ in range(3)]
    assert codes[:2] != [429, 429] and codes[2] == 429


def test_a_refused_upload_says_when_to_try_again(deployed, monkeypatch):
    monkeypatch.setattr(main, "UPLOADS_PER_CALLER", main.SlidingWindow(limit=0, seconds=60))
    response = deployed.post("/extract", files=[pdf()])
    assert response.status_code == 429
    assert int(response.headers["retry-after"]) >= 1


def test_uploads_are_limited_overall_whoever_sends_them(deployed, monkeypatch):
    """Behind a proxy every caller may share one address; the overall cap holds regardless."""
    monkeypatch.setattr(main, "UPLOADS_OVERALL", main.SlidingWindow(limit=0, seconds=60))
    assert deployed.post("/extract", files=[pdf()]).status_code == 429


# Guessing the admin key


def test_wrong_keys_are_limited_and_then_even_the_right_one_waits(deployed, monkeypatch):
    monkeypatch.setattr(main, "KEY_FAILURES", main.SlidingWindow(limit=3, seconds=300))
    for _ in range(3):
        assert deployed.post("/admin/verify", json={"api_key": "guess"}).status_code == 403
    refused = deployed.post("/admin/verify", json={"api_key": VALID_KEY})
    assert refused.status_code == 429
    assert "retry-after" in refused.headers


def test_guesses_through_an_admin_endpoint_count_too(deployed, monkeypatch):
    monkeypatch.setattr(main, "KEY_FAILURES", main.SlidingWindow(limit=2, seconds=300))
    for _ in range(2):
        assert deployed.get("/admin/configs", headers={"X-API-Key": "guess"}).status_code == 403
    assert deployed.post("/admin/verify", json={"api_key": "guess"}).status_code == 429


def test_the_right_key_does_not_use_up_the_allowance(deployed, monkeypatch):
    monkeypatch.setattr(main, "KEY_FAILURES", main.SlidingWindow(limit=1, seconds=300))
    for _ in range(5):
        assert deployed.post("/admin/verify", json={"api_key": VALID_KEY}).status_code == 200
    assert deployed.post("/admin/verify", json={"api_key": "guess"}).status_code == 403


# What stays open


@pytest.mark.parametrize("path", [
    "/health", "/calendar", "/extract",
])
def test_the_student_facing_routes_stay_open(deployed, path):
    assert deployed.get(path).status_code == 200
