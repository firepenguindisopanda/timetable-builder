"""
Which automated visitors the site turns away.

On 30 Dec 2026 the warehouse used its whole month of database compute. 81% of
requests came from Meta's network, walking every course, room and lecturer
page a few seconds apart, so the database never had the five idle minutes it
needs to go to sleep. `robots.txt` asks crawlers to stay off those pages, but
a crawler may hold an old copy for a day or ignore it, so Meta's bulk
crawlers are refused as well.

Its link-preview fetcher is a separate visitor. A student who shares a page
on Facebook wants the preview, so it is limited rather than refused.
"""

from __future__ import annotations

from timetable_extractor.rate_limit import SlidingWindow

#: Meta's crawlers that collect pages in bulk, as named in their User-Agent.
REFUSED_AGENTS = ("meta-externalagent", "meta-webindexer", "facebookbot")

#: Fetchers that make link previews. `meta-externalfetcher` opens a page
#: because a person asked for it.
PREVIEW_AGENTS = ("facebookexternalhit", "facebookcatalog", "meta-externalfetcher")

#: Where both rules apply: the pages and API that read the warehouse.
GUARDED_PREFIXES = ("/explore", "/api/timetable")

#: Preview fetches allowed in five minutes, all previewers together. Far more
#: than students share, far fewer than a walk of 1,800 pages needs.
PREVIEW_FETCHES = SlidingWindow(limit=30, seconds=300)

_PREVIEWS = "previews"

ROBOTS_TXT = """\
# The explorer has thousands of pages and reads a small database.
# The two starting pages are open; please leave the rest.

User-agent: meta-externalagent
User-agent: meta-webindexer
User-agent: FacebookBot
Disallow: /

User-agent: facebookexternalhit
User-agent: WhatsApp
User-agent: Twitterbot
Disallow: /api/

User-agent: *
Disallow: /explore/
Disallow: /api/
Disallow: /admin
"""


def refusal(user_agent: str | None, path: str) -> tuple[int, str, int | None] | None:
    """
    (status, crawler name, seconds to wait) for a request to turn away, else None.

    A User-Agent is only a claim, which is enough: this saves compute from
    crawlers that say who they are, and protects nothing secret.
    """
    if not path.startswith(GUARDED_PREFIXES):
        return None
    agent = (user_agent or "").lower()
    for name in REFUSED_AGENTS:
        if name in agent:
            return 403, name, None
    for name in PREVIEW_AGENTS:
        if name in agent and not PREVIEW_FETCHES.hit(_PREVIEWS):
            return 429, name, max(1, PREVIEW_FETCHES.retry_after(_PREVIEWS))
    return None
