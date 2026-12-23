"""When UWI published, read in campus time and shown on the campus day."""

from __future__ import annotations

from datetime import datetime, timezone

from explore_router import long_date
from timetable_extractor.database.loader import parse_published_at

FOOTER = "<footer>Published {} - University of the West Indies St. Augustine</footer>"


def test_the_footer_is_campus_time():
    """
    The footer names no zone, and stored as UTC every publication showed four
    hours early: this one read 09:56 in Trinidad.
    """
    published = parse_published_at(FOOTER.format("18-Dec-26 1:56:36 PM"))
    assert published == datetime(2026, 12, 18, 17, 56, 36, tzinfo=timezone.utc)
    assert (published.day, published.hour) == (18, 13)


def test_an_evening_publication_keeps_its_own_day():
    published = parse_published_at(FOOTER.format("18-Dec-26 9:15:00 PM"))
    from_the_database = published.astimezone(timezone.utc)
    assert from_the_database.day == 19
    assert long_date(from_the_database) == "18 December 2026"
