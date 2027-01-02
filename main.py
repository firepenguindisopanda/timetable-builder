"""
CELCAT Timetable Extraction - FastAPI Server

Exposes the timetable extraction, download, and evaluation workflows
as HTTP endpoints. The existing timetable_extractor package provides
all core logic; this module only wires it up to FastAPI.

Run with:
    uvicorn app:app --reload --port 8000
    # or using uv:
    uv run uvicorn main:app --reload --port 8000

Interactive docs:
    http://localhost:8000/docs
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import List, Optional

import logging
import os
import re
import secrets
import time
from collections import Counter
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exception_handlers import http_exception_handler
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from schemas import (
    ActivateConfigRequest,
    ActivateConfigResponse,
    BatchExtractRequest,
    CalibrateRequest,
    CalibrateResponse,
    ConfigListResponse,
    ConfigSummary,
    DownloadRequest,
    DownloadResponse,
    EvaluateRequest,
    EvaluateResponse,
    ExtractResponse,
    HealthResponse,
    SessionListResponse,
    SessionSummary,
    TimetableResult,
)
from timetable_extractor import extract_timetable, observability
from timetable_extractor import crawlers
from timetable_extractor import hidden_pages
from timetable_extractor.rate_limit import SlidingWindow

import explore_router
from timetable_extractor.database import terms as tm
import static_version

# --- Admin Auth ---

class AdminVerifyRequest(BaseModel):
    api_key: str


def get_admin_settings():
    from timetable_extractor.config.db import AdminSettings

    return AdminSettings()


def reset_rate_limits() -> None:
    """Forget every count; tests start each case from nothing."""
    for window in (
        KEY_FAILURES, UPLOADS_PER_CALLER, UPLOADS_OVERALL, crawlers.PREVIEW_FETCHES
    ):
        window.reset()


def get_dev_settings():
    from timetable_extractor.config.db import DevToolsSettings

    return DevToolsSettings()


async def require_dev_tools(settings=Depends(get_dev_settings)):
    """
    Close the corpus-building tools outside development.

    /batch, /download and /evaluate exist to build the corpus, which happens
    on a dev machine; the deployed site only reads the warehouse. Their
    actions were already behind the admin key, but the pages themselves
    answered anyone, which advertised tooling the deployment does not use.

    404 rather than 403, and before the admin key is even looked at: a tool
    that is not offered should be indistinguishable from one that does not
    exist, valid key or not.
    """
    if not settings.dev_tools:
        raise HTTPException(status_code=404, detail="Not Found")


#: Read once at startup for what cannot be per-request: whether the dev-only
#: routes appear in the OpenAPI schema and the masthead. The routes
#: themselves are gated per request by require_dev_tools, which tests can
#: override.
DEV_TOOLS_ENABLED = get_dev_settings().dev_tools


def admin_key_matches(supplied: str, configured: str) -> bool:
    """
    Compare the two keys in constant time.

    `==` on a string stops at the first differing byte, so how long the
    comparison takes depends on how much of the key was right. Over enough
    requests that recovers the key one character at a time. It costs nothing
    to close, so it is closed.

    Both sides are encoded first because `compare_digest` refuses a `str`
    holding anything outside ASCII, and the configured key comes from an
    environment variable that someone can paste anything into. UTF-8 rather
    than ASCII, so an unusual character makes a key wrong rather than making
    the request raise.

    Length is still observable, which `compare_digest` does not hide and no
    practical scheme does. Knowing the length of a random key is not what
    breaks one.
    """
    return secrets.compare_digest(
        supplied.encode("utf-8"), configured.encode("utf-8")
    )


async def require_admin_key(
    x_api_key: str | None = Header(None),
    settings = Depends(get_admin_settings),
):
    """
    Check the X-API-Key header against ADMIN_API_KEY.

    With no key configured the admin surface is closed rather than open: a
    deployment that never sets one simply cannot reach these endpoints. That
    is reported as 503 and not 500, because an intentionally disabled feature
    is not a server fault, and a deployment serving only the public timetable
    is expected to leave the key unset.
    """
    if not settings.admin_api_key:
        raise HTTPException(
            status_code=503,
            detail=(
                "Admin endpoints are disabled on this deployment. "
                "Set ADMIN_API_KEY to enable them."
            ),
        )
    if not x_api_key:
        raise HTTPException(
            status_code=401,
            detail="Missing X-API-Key header. Log in at /admin/login first.",
        )
    if not guarded_key_matches(x_api_key, settings.admin_api_key):
        raise HTTPException(status_code=403, detail="Invalid API key")
    return x_api_key


#: Wrong admin keys allowed in any five minutes, across every caller, before
#: every key check answers 429 until the window clears. Counted overall
#: rather than per address because behind the platform's proxy callers may
#: share one, and a guessing script should not get a fresh allowance by
#: changing address. The cost: a flood of wrong keys also makes the right
#: one wait out the window.
KEY_FAILURES = SlidingWindow(limit=20, seconds=300)

#: The one key KEY_FAILURES counts under.
_EVERYONE = "everyone"


def too_many_requests(window: SlidingWindow, key: str, what: str) -> HTTPException:
    """A 429 that says when to come back."""
    wait = max(1, window.retry_after(key))
    return HTTPException(
        status_code=429,
        detail=f"Too many {what}. Try again in {wait} seconds.",
        headers={"Retry-After": str(wait)},
    )


def guarded_key_matches(supplied: str, configured: str) -> bool:
    """
    `admin_key_matches`, behind a limit on wrong guesses.

    Found on 2 Dec 2026: `/admin/verify` and every admin endpoint compared
    any key sent, as often as it was sent, so the key's only protection was
    its length. A right key never uses up the allowance; once 20 wrong ones
    land in five minutes, every check is refused before it is compared.
    """
    if KEY_FAILURES.full(_EVERYONE):
        logger.warning("admin.key_guessing_limited", extra={"event": "admin.key_guessing_limited"})
        raise too_many_requests(KEY_FAILURES, _EVERYONE, "wrong admin keys")
    if admin_key_matches(supplied, configured):
        return True
    KEY_FAILURES.hit(_EVERYONE)
    return False


observability.configure_logging()
logger = observability.get_logger("timetable.http")

# Static assets are logged at debug: they are numerous, uninteresting when
# healthy, and would bury the request events that matter.
QUIET_PATH_PREFIXES = ("/assets", "/favicon")

#: The largest PDF an upload may be. UWI's biggest timetable PDF is about
#: 75 KB, so this is generous for real files and still stops one request
#: from filling memory and disk.
MAX_UPLOAD_BYTES = 5 * 1024 * 1024

#: Used when an upload's name has nothing left once its folders are removed.
FALLBACK_UPLOAD_NAME = "timetable.pdf"

_UPLOAD_CHUNK_BYTES = 64 * 1024


def safe_upload_name(filename: str | None) -> str:
    """
    The last part of an upload's filename, with no folders in it.

    The multipart filename is whatever the client sends. `/extract` is public
    and used to join it onto its temp folder as it came: an absolute name
    replaced the folder and `../` climbed out of it, so anyone could write a
    file anywhere the server's user can. Found by the 21 Nov 2026 audit.

    The name is kept rather than replaced because extraction reports it back
    as `source_file`. Both separators are split on, since a Windows client
    sends backslashes and the server may be either.
    """
    name = re.split(r"[\\/]", filename or "")[-1].strip()
    if name in {"", ".", ".."} or any(ord(ch) < 32 for ch in name):
        return FALLBACK_UPLOAD_NAME
    return name


async def save_upload(upload: UploadFile, directory: Path) -> Path:
    """
    Write an upload into `directory` and return its path.

    Refuses a file over MAX_UPLOAD_BYTES with 413, reading in chunks so an
    oversized upload is never held in memory whole.
    """
    dest = directory / safe_upload_name(upload.filename)
    # Belt and braces: safe_upload_name already leaves no separators.
    if dest.resolve().parent != directory.resolve():
        raise HTTPException(status_code=400, detail="Invalid file name")

    written = 0
    with open(dest, "wb") as out:
        while chunk := await upload.read(_UPLOAD_CHUNK_BYTES):
            written += len(chunk)
            if written > MAX_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"File is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB",
                )
            out.write(chunk)
    return dest


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Hold the explorer's read-only connection pool for the process lifetime."""
    logger.info("server_start", extra={"event": "server_start", "version": "1.0.0"})
    yield
    explore_router.close_pool()
    logger.info("server_stop", extra={"event": "server_stop"})


app = FastAPI(
    title="CELCAT Timetable Extraction API",
    description=(
        "Extract structured class data (day, times, course, staff, room) "
        "from CELCAT-generated timetable PDFs."
    ),
    version="1.0.0",
    lifespan=lifespan,
    # Served by the routes below, and only on a dev machine. The live site
    # published a map of every endpoint, the admin ones included, to anyone
    # who opened /docs (found 2 Dec 2026). The timetable API stays public;
    # it just is not advertised.
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.get("/openapi.json", include_in_schema=False, dependencies=[Depends(require_dev_tools)])
async def openapi_schema():
    return JSONResponse(app.openapi())


@app.get("/docs", include_in_schema=False, dependencies=[Depends(require_dev_tools)])
async def swagger_docs():
    return get_swagger_ui_html(openapi_url="/openapi.json", title=f"{app.title} - docs")


@app.get("/redoc", include_in_schema=False, dependencies=[Depends(require_dev_tools)])
async def redoc_docs():
    return get_redoc_html(openapi_url="/openapi.json", title=f"{app.title} - ReDoc")

def cors_origins(environ=os.environ) -> list[str]:
    """
    The other sites allowed to call this one from their visitors' browsers.

    None by default. Every page that calls the API is served from this site,
    so same-origin requests need no CORS at all, and calendar apps fetch the
    subscription feed server to server. The default was `*` until 2 Dec 2026,
    which let any website use the API through its visitors' browsers. A
    client on another origin (myAdvisor, if it calls from a browser) is
    allowed by naming it: CORS_ALLOW_ORIGINS=https://one.example,... .
    Credentials are never allowed: nothing here authenticates by cookie.
    """
    return [o.strip() for o in environ.get("CORS_ALLOW_ORIGINS", "").split(",") if o.strip()]


CORS_ALLOW_ORIGINS = cors_origins()

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOW_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-API-Key"],
)

# The explorer's course index is ~380 KB of JSON that compresses to a fraction
# of that, and it is fetched on every visit to /explore.
app.add_middleware(GZipMiddleware, minimum_size=1024)

@app.middleware("http")
async def turn_crawlers_away(request: Request, call_next):
    """
    Refuse bulk crawlers before a page reads the warehouse (`crawlers.py`).

    Declared before `request_telemetry`, which puts it inside: a refusal is
    still timed, logged and given a request id. The crawler is named in the
    message itself because the platform's log view shows only the message,
    which is why the December crawl could be traced to a network but not to
    a User-Agent.
    """
    refused = crawlers.refusal(request.headers.get("user-agent"), request.url.path)
    if refused is None:
        return await call_next(request)
    status, name, wait = refused
    logger.info(
        "crawler refused: %s %s", name, status,
        extra={"event": "crawler_refused", "crawler": name, "status": status},
    )
    return PlainTextResponse(
        "Automated crawling of these pages is not allowed. See /robots.txt.\n",
        status_code=status,
        headers={"Retry-After": str(wait)} if wait else None,
    )


#: Plain on purpose: the explorer's own 404 page reads the warehouse for its
#: header, and this answer exists so that nothing does.
HIDDEN_PAGE_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Page not available</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex"></head>
<body><h1>This page is not available</h1>
<p>It has been taken off the site. <a href="/explore">Go to the timetable</a></p>
</body></html>
"""


@app.middleware("http")
async def turn_hidden_pages_away(request: Request, call_next):
    """
    Answer 404 for a section `HIDDEN_PAGES` names, before its route runs.

    The User-Agent goes in the message itself, as above: it is how a scraper
    still asking for the page can be told apart from a reader's old bookmark.
    """
    section = hidden_pages.hidden_section(request.url.path)
    if section is None:
        return await call_next(request)
    agent = request.headers.get("user-agent", "")[:200]
    logger.info(
        "hidden page refused: %s agent=%r", section, agent,
        extra={"event": "hidden_page_refused", "section": section},
    )
    return HTMLResponse(HIDDEN_PAGE_HTML, status_code=404)


@app.middleware("http")
async def request_telemetry(request: Request, call_next):
    """
    Give every request an id, time it, and log the outcome.

    The id goes out on the response so a student reporting "this page was
    slow" can quote something that finds the exact request in the logs.
    """
    incoming = request.headers.get("x-request-id")
    with observability.correlated(incoming) as request_id, observability.database_use() as database:
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            logger.exception(
                "request_failed",
                extra={
                    "event": "request_failed",
                    "method": request.method,
                    "path": request.url.path,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                },
            )
            raise

        duration_ms = round((time.perf_counter() - started) * 1000, 1)
        response.headers["x-request-id"] = request_id

        quiet = request.url.path.startswith(QUIET_PATH_PREFIXES)
        # Route template, not the raw path: a per-course path would make
        # aggregation useless and, in a metrics backend, unbounded.
        route = request.scope.get("route")
        level = (
            logging.DEBUG
            if quiet and response.status_code < 400
            else logging.WARNING
            if response.status_code >= 500
            else logging.INFO
        )
        logger.log(
            level,
            "request",
            extra={
                "event": "request",
                "method": request.method,
                "path": request.url.path,
                "route": getattr(route, "path", request.url.path),
                "status": response.status_code,
                "duration_ms": duration_ms,
                "db_reads": database.reads,
                "db_ms": round(database.ms, 1),
                # What a scraper calls itself, and the only trace of one that
                # changes address with every request.
                "user_agent": request.headers.get("user-agent", "")[:200],
            },
        )
        return response


app.include_router(explore_router.router)
# Public and read-only, and deliberately from the same module as /explore so
# both share one connection pool and one cache over the warehouse.
app.include_router(explore_router.api_router)


@app.exception_handler(StarletteHTTPException)
async def explorer_aware_http_exception(request: Request, exc: StarletteHTTPException):
    """
    Render explorer errors as pages; everything else keeps the JSON default.

    The builder too: its only 404 is an unknown `?term=`, and a student who
    followed a stale link should land on a page, not a JSON body.
    """
    if request.url.path.startswith("/explore") or request.url.path == "/calendar":
        return explore_router.error_page(request, exc.status_code, str(exc.detail))
    return await http_exception_handler(request, exc)

templates = Jinja2Templates(directory=Path(__file__).resolve().parent / "templates")
# Every asset URL carries this, so a deploy that changes a script changes the
# URL asking for it and no browser can pair new HTML with stale JavaScript.
templates.env.globals["asset_version"] = static_version.asset_version()
templates.env.globals["dev_tools_enabled"] = DEV_TOOLS_ENABLED
templates.env.globals["page_hidden"] = hidden_pages.page_hidden


def _page_context(request: Request, active: str) -> dict:
    """
    The context every tool page shares.

    The explorer's update notice is site-wide, so these pages need the same
    banner summary the explorer computes. These pages also work without a
    warehouse at all (upload and extraction predate it), so a database that
    is down or empty must cost them the banner, never the page.
    """
    try:
        changes_banner = explore_router.changes_banner_context(explore_router.default_term())
    except Exception:
        changes_banner = None
    return {
        "request": request,
        "active": active,
        "version": "1.0.0",
        "changes_banner": changes_banner,
    }

# Serve static files from assets folder
assets_dir = Path(__file__).resolve().parent / "assets"
if assets_dir.exists():
    app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")


@app.api_route("/robots.txt", methods=["GET", "HEAD"], include_in_schema=False)
async def robots():
    """Which pages crawlers may read (`crawlers.py`)."""
    return PlainTextResponse(
        crawlers.ROBOTS_TXT, headers={"Cache-Control": "public, max-age=3600"}
    )


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    """
    Browsers ask for this at the root whatever the page says, so serve it there
    rather than letting every visit log a 404.
    """
    icon = assets_dir / "favicon.ico"
    if not icon.exists():
        raise HTTPException(status_code=404, detail="No favicon")
    return FileResponse(
        icon,
        media_type="image/x-icon",
        headers={"Cache-Control": "public, max-age=86400"},
    )


def _build_extract_response(results: list[dict]) -> ExtractResponse:
    """Convert raw extraction dicts into a typed ExtractResponse."""
    typed_results = [TimetableResult(**r) for r in results]
    total_entries = sum(len(r.entries) for r in typed_results)

    # Roll the per-file findings up, so a caller can tell at a glance whether
    # this batch parsed cleanly without walking every result.
    findings: Counter[str] = Counter()
    corrupting = 0
    for result in typed_results:
        if result.diagnostics:
            findings.update(result.diagnostics.findings)
            corrupting += result.diagnostics.corrupting

    return ExtractResponse(
        results=typed_results,
        total_files=len(typed_results),
        total_entries=total_entries,
        findings=dict(findings),
        corrupting=corrupting,
    )


@app.get("/", include_in_schema=False)
async def index():
    """
    Send visitors to the explorer.

    `/` was a dashboard of extraction tools, which nobody arriving from UWI
    needs: a student wants their classes (REDESIGN-SPEC.md, decision R2).
    The tools are listed on `/admin`. Temporary rather than permanent, so a
    browser does not hold on to it if `/` becomes a page again.
    """
    return RedirectResponse("/explore", status_code=307)


@app.get("/health", response_model=HealthResponse)
async def health():
    """Liveness check."""
    return HealthResponse(version="1.0.0")


# --- Admin Authentication Pages ---


@app.get("/admin/login", include_in_schema=False)
async def admin_login_page(request: Request):
    """Serve the admin login page."""
    return templates.TemplateResponse(
        request=request,
        name="admin_login.html",
        context=_page_context(request, "admin"),
    )


@app.get("/admin", include_in_schema=False)
async def admin_dashboard_page(request: Request):
    """Serve the admin dashboard page."""
    return templates.TemplateResponse(
        request=request,
        name="admin.html",
        context=_page_context(request, "admin"),
    )


@app.post("/admin/verify")
async def admin_verify_key(request: AdminVerifyRequest, settings=Depends(get_admin_settings)):
    """Check if the provided API key matches the configured admin key."""
    if not settings.admin_api_key:
        raise HTTPException(status_code=500, detail="Admin API key not configured on server")
    if guarded_key_matches(request.api_key, settings.admin_api_key):
        return {"valid": True, "message": "Key verified"}
    raise HTTPException(status_code=403, detail="Invalid API key")


@app.post("/admin/refresh")
async def admin_refresh(_: str = Depends(require_admin_key)):
    """
    Forget the cached pages, so a timetable just loaded shows at once.

    The site asks the warehouse whether it has changed only every six hours,
    to let the database sleep. Run this after `database.cli load`. Reads
    nothing itself; it clears the process that answers, which is all of them
    while the deployment runs one.
    """
    explore_router.clear_cache(keep_publications=True)
    return {"refreshed": True}


#: The most PDFs one upload may carry. A student uploads their own one or two;
#: before 2 Dec 2026 there was no limit, so one request could hand the server
#: any number of 5 MB files to extract.
MAX_FILES_PER_UPLOAD = 10

#: Uploads one caller may make in a minute.
UPLOADS_PER_CALLER = SlidingWindow(limit=10, seconds=60)

#: Uploads the site takes in a minute from everyone together, which holds
#: even if the proxy makes every caller look like one address.
UPLOADS_OVERALL = SlidingWindow(limit=60, seconds=60)


def caller_of(request: Request) -> str:
    """The address a request came from, as the server sees it."""
    return request.client.host if request.client else "unknown"


@app.post("/extract", response_model=ExtractResponse)
async def extract_from_upload(request: Request, files: List[UploadFile] = File(...)):
    """
    Upload one or more CELCAT timetable PDFs and receive structured
    extraction results as JSON. At most `MAX_FILES_PER_UPLOAD` files, and a
    few uploads a minute per caller.
    """
    if not files:
        raise HTTPException(status_code=400, detail="No files uploaded")
    if len(files) > MAX_FILES_PER_UPLOAD:
        raise HTTPException(
            status_code=413,
            detail=f"Upload at most {MAX_FILES_PER_UPLOAD} PDFs at a time.",
        )
    caller = caller_of(request)
    if UPLOADS_OVERALL.full(_EVERYONE):
        raise too_many_requests(UPLOADS_OVERALL, _EVERYONE, "uploads right now")
    if not UPLOADS_PER_CALLER.hit(caller):
        raise too_many_requests(UPLOADS_PER_CALLER, caller, "uploads")
    UPLOADS_OVERALL.hit(_EVERYONE)

    tmp_dir = tempfile.mkdtemp(prefix="celcat_")
    try:
        results: list[dict] = []
        for upload in files:
            if not upload.filename:
                continue

            dest = await save_upload(upload, Path(tmp_dir))

            # Run extraction
            try:
                result = extract_timetable(str(dest))
                results.append(result)
            except Exception as e:
                raise HTTPException(
                    status_code=422,
                    detail=f"Failed to extract '{upload.filename}': {e}",
                )

        return _build_extract_response(results)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@app.post(
    "/extract/batch",
    response_model=ExtractResponse,
    dependencies=[Depends(require_dev_tools)],
    include_in_schema=DEV_TOOLS_ENABLED,
)
async def extract_from_disk(
    request: BatchExtractRequest,
    _: str = Depends(require_admin_key),
):
    """
    Extract timetables from PDF files already present on disk.
    Provide the directory path containing the PDFs.

    Admin only: the caller names a directory on the server and learns whether
    it exists and what parses out of it, which is not something a public
    deployment should answer for arbitrary paths.
    """
    pdf_dir = Path(request.pdf_dir)
    if not pdf_dir.exists():
        raise HTTPException(
            status_code=404, detail=f"Directory not found: {request.pdf_dir}"
        )
    if not pdf_dir.is_dir():
        raise HTTPException(
            status_code=400, detail=f"Path is not a directory: {request.pdf_dir}"
        )

    pdf_files = sorted(pdf_dir.glob("*.pdf"))
    if not pdf_files:
        raise HTTPException(
            status_code=404,
            detail=f"No PDF files found in: {request.pdf_dir}",
        )

    results: list[dict] = []
    for pdf_path in pdf_files:
        try:
            result = extract_timetable(str(pdf_path))
            results.append(result)
        except Exception as e:
            raise HTTPException(
                status_code=422,
                detail=f"Failed to extract '{pdf_path.name}': {e}",
            )

    return _build_extract_response(results)


@app.get("/download", include_in_schema=False, dependencies=[Depends(require_dev_tools)])
async def download_page(request: Request):
    """Serve the download page."""
    return templates.TemplateResponse(
        request=request,
        name="download.html",
        context=_page_context(request, "download"),
    )


@app.get("/evaluate", include_in_schema=False, dependencies=[Depends(require_dev_tools)])
async def evaluate_page(request: Request):
    """Serve the evaluate page."""
    return templates.TemplateResponse(
        request=request,
        name="evaluate.html",
        context=_page_context(request, "evaluate"),
    )


@app.get("/extract", include_in_schema=False)
async def extract_page(request: Request):
    """Serve the extraction page."""
    return templates.TemplateResponse(
        request=request,
        name="extract.html",
        context=_page_context(request, "extract"),
    )


@app.get("/batch", include_in_schema=False, dependencies=[Depends(require_dev_tools)])
async def batch_page(request: Request):
    """Serve the batch extraction page."""
    return templates.TemplateResponse(
        request=request,
        name="batch.html",
        context=_page_context(request, "batch"),
    )


@app.get("/calendar", include_in_schema=False)
async def calendar_page(request: Request):
    """
    Serve the calendar page, without the site-wide update notice.

    The calendar has its own notice, about the student's courses only, and
    only once their saved timetable is behind. The site-wide one counted every
    class on campus ("83 classes moved"), so it showed to a student with an
    empty timetable, and beside the calendar's own notice it said the same
    thing twice.
    """
    context = _page_context(request, "calendar")
    context["changes_banner"] = None

    # One term per page (SEMESTERS-SPEC.md 7.4): switching term is a link to
    # `/calendar?term=...`, and each term keeps its own saved timetable.
    # Without `?term=` the page opens the default term, and the page's
    # script moves a returning student on to the term they last used.
    named = request.query_params.get("term")
    term = explore_router.resolve_term(named)
    context["term"] = tm.slug(term)
    context["term_label"] = tm.label(term)
    context["term_explicit"] = bool(named)
    try:
        context["terms"] = explore_router.term_switch(request, term, explicit=True)
        context["term_stage"] = explore_router.term_stage(term)
        held = explore_router.held_terms()
        context["held_terms"] = [tm.slug(entry["term"]) for entry in held]
        # Which term a timetable saved before terms belongs to, from the
        # publication it was built on.
        context["publication_terms"] = {
            str(pid): tm.slug(t) for pid, t in explore_router.publication_terms().items()
        }
    except Exception:
        context["terms"] = None
        context["term_stage"] = None
        context["held_terms"] = [tm.slug(term)]
        context["publication_terms"] = {}

    # Dates for the teaching weeks. Like the banner, never worth the page:
    # without them the calendar shows the undated week it always did.
    try:
        context["teaching_calendar"] = explore_router.teaching_calendar_context(term)
    except Exception:
        context["teaching_calendar"] = None
    # The explorer's freshness line, so a student sees where the classes
    # came from and how recently, on the page they actually build from.
    try:
        context["freshness"] = explore_router.freshness_context(term)
    except Exception:
        context["freshness"] = None
    return templates.TemplateResponse(
        request=request,
        name="calendar.html",
        context=context,
    )


@app.post(
    "/download",
    response_model=DownloadResponse,
    dependencies=[Depends(require_dev_tools)],
    include_in_schema=DEV_TOOLS_ENABLED,
)
async def download_timetables_endpoint(
    request: DownloadRequest,
    _: str = Depends(require_admin_key),
):
    """
    Download timetable PDFs from UWI's CELCAT server.
    Supports filtering by faculty, department, or course codes.

    Admin only: this makes the server fetch up to 1,600 files from UWI and
    write them to disk, which is not a thing a stranger should be able to
    trigger.
    """
    from timetable_extractor import download_timetables

    try:
        summary = download_timetables(
            faculty=request.faculty,
            dept=request.dept,
            codes=request.codes,
            res_type=request.res_type,
            all_resources=request.all_resources,
            limit=request.limit,
            dry_run=request.dry_run,
        )
        return DownloadResponse(**summary)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post(
    "/evaluate",
    response_model=EvaluateResponse,
    dependencies=[Depends(require_dev_tools)],
    include_in_schema=DEV_TOOLS_ENABLED,
)
async def evaluate_headers_endpoint(
    request: EvaluateRequest,
    _: str = Depends(require_admin_key),
):
    """
    Evaluate time-header consistency across all PDFs in a directory.
    Reports discrepancies, missing headers, and read errors.

    Admin only: like batch extraction, it reads a caller-supplied path on the
    server.
    """
    from timetable_extractor import evaluate_headers

    try:
        result = evaluate_headers(request.pdf_dir, tolerance=request.tolerance)
        return EvaluateResponse(**result)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# --- Calibration Endpoints ---

@app.post("/admin/calibrate", response_model=CalibrateResponse)
async def admin_calibrate(
    request: CalibrateRequest,
    file: UploadFile = File(...),
    _: str = Depends(require_admin_key),
):
    """
    Upload a course timetable PDF and run LLM calibration.
    Generates a course-specific extraction config.
    """
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file uploaded")

    tmp_dir = tempfile.mkdtemp(prefix="calibrate_")
    try:
        dest = await save_upload(file, Path(tmp_dir))

        from timetable_extractor.calibration.orchestrator import CalibrationOrchestrator
        from timetable_extractor.calibration.providers.nemotron import NemotronProvider

        provider = NemotronProvider()
        orchestrator = CalibrationOrchestrator(provider=provider)

        try:
            result = await orchestrator.calibrate(str(dest), request.course_code)
        except Exception as e:
            raise HTTPException(
                status_code=500,
                detail=f"Calibration failed: {e}",
            )

        return CalibrateResponse(
            session_id=result["session_id"],
            course_code=result["course_code"],
            config_id=result["config_id"],
            confidence=result["confidence"],
            entries_count=result["entries_count"],
            report=result["report"],
        )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@app.get("/admin/sessions", response_model=SessionListResponse)
async def admin_list_sessions(
    course_code: str | None = None,
    limit: int = 20,
    _: str = Depends(require_admin_key),
):
    """List calibration sessions, optionally filtered by course code."""
    from timetable_extractor.calibration.orchestrator import CalibrationOrchestrator
    from timetable_extractor.calibration.providers.nemotron import NemotronProvider

    provider = NemotronProvider()
    orchestrator = CalibrationOrchestrator(provider=provider)

    sessions = await orchestrator.list_sessions(course_code=course_code, limit=limit)

    summaries = [
        SessionSummary(
            session_id=str(s.get("_id", "")),
            course_code=s.get("course_code", ""),
            status=s.get("status", ""),
            confidence=s.get("confidence"),
            config_id=s.get("config_id"),
            created_at=str(s.get("created_at", "")),
        )
        for s in sessions
    ]

    return SessionListResponse(sessions=summaries, total=len(summaries))


@app.get("/admin/sessions/{session_id}")
async def admin_get_session(
    session_id: str,
    _: str = Depends(require_admin_key),
):
    """Get details of a specific calibration session."""
    from timetable_extractor.calibration.orchestrator import CalibrationOrchestrator
    from timetable_extractor.calibration.providers.nemotron import NemotronProvider

    provider = NemotronProvider()
    orchestrator = CalibrationOrchestrator(provider=provider)

    session = await orchestrator.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    return session


@app.get("/admin/configs", response_model=ConfigListResponse)
async def admin_list_configs(
    course_code: str | None = None,
    status: str | None = None,
    _: str = Depends(require_admin_key),
):
    """List course configs, optionally filtered by course code or status."""
    import asyncio

    from timetable_extractor.config.loader import list_configs

    loop = asyncio.get_event_loop()
    configs = await loop.run_in_executor(None, list_configs, status, course_code)

    summaries = []
    for c in configs:
        config_data = c.get("config", {})
        summaries.append(
            ConfigSummary(
                config_id=str(c.get("_id", "")),
                course_code=c.get("course_code", ""),
                status=c.get("status", ""),
                generated_by=c.get("generated_by", ""),
                version=c.get("version", 1),
                confidence=config_data.get("confidence", 0.0),
                created_at=str(c.get("created_at", "")),
            )
        )

    return ConfigListResponse(configs=summaries, total=len(summaries))


@app.post("/admin/configs/{config_id}/activate", response_model=ActivateConfigResponse)
async def admin_activate_config(
    config_id: str,
    _: str = Depends(require_admin_key),
):
    """Activate a draft course config."""
    import asyncio

    from bson import ObjectId

    from timetable_extractor.config.db import get_collection
    from timetable_extractor.config.loader import activate_config

    # Look up config to get course_code before activation
    doc = get_collection("course_configs").find_one({"_id": ObjectId(config_id)})
    if not doc:
        raise HTTPException(status_code=404, detail=f"Config {config_id} not found")

    course_code = doc.get("course_code", "")

    loop = asyncio.get_event_loop()
    try:
        success = await loop.run_in_executor(None, activate_config, config_id)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    if not success:
        raise HTTPException(status_code=500, detail=f"Failed to activate config {config_id}")

    return ActivateConfigResponse(
        config_id=config_id,
        course_code=course_code,
        status="active",
        message=f"Config {config_id} activated for course {course_code}",
    )
