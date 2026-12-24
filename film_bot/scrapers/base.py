"""Shared scraper infrastructure: a common interface plus a polite HTTP client.

Every venue scraper (and the Letterboxd module) should build its client with `make_client()`
so requests carry a descriptive User-Agent and a sane timeout, and should pace repeated
requests with `time.sleep(REQUEST_DELAY_SECONDS)` between pages — these are small, low-traffic
sites and hobby projects, so there's no reason to hit them any harder than a human clicking
through would.
"""

from __future__ import annotations

from typing import Protocol

import httpx

from film_bot.models import RawScreening

USER_AGENT = "film-bot/0.1 (personal project matching SP cinema listings to Letterboxd watchlists)"

REQUEST_DELAY_SECONDS = 0.5


def make_client(**kwargs: object) -> httpx.Client:
    """An httpx client with a descriptive User-Agent and a sane timeout."""
    return httpx.Client(
        headers={"User-Agent": USER_AGENT},
        timeout=20.0,
        follow_redirects=True,
        **kwargs,  # type: ignore[arg-type]
    )


class Unreadable(RuntimeError):
    """The venue's site answered, but its programme can't be read. The message goes into the operator's
    alert (health.py) as it is, so it should be a few plain words."""


class Scraper(Protocol):
    """Every venue scraper implements this.

    One whose venue really does go weeks with nothing on also sets `may_list_nothing = True`, and
    raises Unreadable when it can tell that something is wrong. For any other venue, an empty
    programme counts as a failure."""

    slug: str
    name: str

    def fetch_screenings(self) -> list[RawScreening]:
        """Return the venue's currently listed screenings, grouped into runs (see RawScreening)."""
        ...
