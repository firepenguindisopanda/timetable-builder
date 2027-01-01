"""
Explorer sections that `HIDDEN_PAGES` takes off the site.

On 1 Jan 2027 181 of 265 logged requests were one scraper working through the
clash grid's highlighted links, each from a different address, so there was
no name and no address to refuse. Setting `HIDDEN_PAGES=clashes` removes what
it came for. The pages answer 404 before anything reads the warehouse, and
the links to them go, so no other crawler collects them.
"""

from __future__ import annotations

import os
from typing import Mapping

from timetable_extractor.observability import get_logger

logger = get_logger("hidden_pages")

HIDDEN_PAGES_VAR = "HIDDEN_PAGES"

#: Sections that can be hidden, and the path each lives under. A section added
#: here also needs its links wrapped in `page_hidden`.
SECTIONS = {"clashes": "/explore/clashes"}


def hidden_pages(environ: Mapping[str, str] | None = None) -> frozenset[str]:
    """
    The sections `HIDDEN_PAGES` names, comma-separated.

    Read on each call, like `terms.hidden_terms`. An unknown name is logged
    and skipped: a typo should leave a page showing, not take the site down.
    """
    raw = (os.environ if environ is None else environ).get(HIDDEN_PAGES_VAR, "")
    named = {part.strip().lower() for part in raw.split(",") if part.strip()}
    for name in sorted(named - SECTIONS.keys()):
        logger.warning(
            "hidden_pages.unknown",
            extra={"event": "hidden_pages.unknown", "value": name},
        )
    return frozenset(named & SECTIONS.keys())


def page_hidden(name: str) -> bool:
    """Whether a section is hidden; templates ask this before linking to it."""
    return name in hidden_pages()


def hidden_section(path: str) -> str | None:
    """The hidden section a request path falls in, else None."""
    for name in hidden_pages():
        prefix = SECTIONS[name]
        if path == prefix or path.startswith(prefix + "/"):
            return name
    return None
