"""Tests for the Mac side of the relay (scripts/relay_venues.py): one bad venue or connection
never costs the others their upload."""

import importlib.util
import subprocess
from datetime import date, datetime
from pathlib import Path

import pytest

from film_bot.models import RawScreening

_spec = importlib.util.spec_from_file_location(
    "relay_venues", Path(__file__).parent.parent / "scripts" / "relay_venues.py"
)
relay_venues = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(relay_venues)


class _Venue:
    """Each fetch takes the next outcome: an exception to raise, or the screenings."""

    def __init__(self, slug, *outcomes):
        self.slug, self.name, self.outcomes, self.fetches = slug, slug, list(outcomes), 0

    def fetch_screenings(self):
        self.fetches += 1
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _listing(slug):
    day = date(2026, 12, 23)
    return [RawScreening(venue_slug=slug, raw_title="A General", showtimes=[datetime(2026, 12, 23, 19)],
                         run_start_date=day, run_end_date=day)]


@pytest.fixture
def uploads(monkeypatch):
    """Paths uploaded; the first `uploads.resets` attempts have their connection reset."""

    class Uploads(list):
        resets = 0

    done = Uploads()

    def upload(host, path, payload):
        if done.resets:
            done.resets -= 1
            raise subprocess.CalledProcessError(255, ["ssh"])
        done.append(path.rsplit("/", 1)[1])

    monkeypatch.setattr(relay_venues, "_upload", upload)
    return done


def test_a_reset_upload_doesnt_stop_the_others_and_is_retried_without_scraping_again(uploads):
    uploads.resets = 1
    venues = [_Venue(slug, _listing(slug)) for slug in ("cinemateca", "belas-artes", "ims")]
    waits = []

    assert relay_venues.relay(venues, "host", sleep=waits.append) == []

    assert uploads == ["belas-artes.json", "ims.json", "cinemateca.json"]
    assert [v.fetches for v in venues] == [1, 1, 1]
    assert waits == [30]


def test_a_failed_scrape_is_retried(uploads):
    ims = _Venue("ims", OSError("nodename nor servname provided"), _listing("ims"))

    assert relay_venues.relay([ims], "host", sleep=lambda _: None) == []
    assert uploads == ["ims.json"] and ims.fetches == 2


def test_it_gives_up_after_the_last_wait_and_says_which(uploads):
    waits = []
    venues = [_Venue("ims", OSError("down")), _Venue("belas-artes", _listing("belas-artes"))]

    assert relay_venues.relay(venues, "host", sleep=waits.append) == ["ims"]
    assert uploads == ["belas-artes.json"] and waits == list(relay_venues.RETRY_WAITS)


def test_an_empty_listing_is_never_uploaded_nor_retried(uploads):
    waits = []

    assert relay_venues.relay([_Venue("cinemateca", [])], "host", sleep=waits.append) == ["cinemateca"]
    assert uploads == [] and waits == []


def test_the_newsletters_feed_is_relayed_as_it_comes(uploads, monkeypatch):
    monkeypatch.setattr(relay_venues.newsletter, "fetch_live", lambda: "<rss/>")

    assert relay_venues.relay([relay_venues.FEED, _Venue("ims", _listing("ims"))], "host", sleep=lambda _: None) == []
    assert uploads == ["newsletter.xml", "ims.json"]
