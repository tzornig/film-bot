"""Scraping public Letterboxd watchlists and resolving films to TMDB ids.

No login or official API is used — watchlists are public HTML pages, and each film's Letterboxd
page links out to its TMDB entry. Markup verified directly against letterboxd.com in September
2026; if Letterboxd changes their templates, `_extract_entries` and `resolve_tmdb_id` are the two
functions to fix.
"""

from __future__ import annotations

import re
import time

import httpx
from bs4 import BeautifulSoup

from film_bot.models import LetterboxdEntry, Watchlist
from film_bot.scrapers.base import REQUEST_DELAY_SECONDS, make_client

LETTERBOXD_BASE = "https://letterboxd.com"

# e.g. data-item-name="Little Women (2019)" -> ("Little Women", 2019)
_TITLE_YEAR_RE = re.compile(r"^(.*)\s\((\d{4})\)$")
_TMDB_ID_RE = re.compile(r'data-tmdb-id="(\d+)"')
# The whole watchlist's size, stated on every page of it (verified live in December 2026)
_TOTAL_RE = re.compile(r'data-num-entries="(\d+)"')


class LetterboxdError(RuntimeError):
    """Raised when a Letterboxd page can't be fetched or parsed as expected."""


def _split_title_year(item_name: str) -> tuple[str, int | None]:
    match = _TITLE_YEAR_RE.match(item_name.strip())
    if match:
        return match.group(1).strip(), int(match.group(2))
    return item_name.strip(), None


def _extract_entries(html: str) -> list[LetterboxdEntry]:
    soup = BeautifulSoup(html, "html.parser")
    entries = []
    for poster in soup.select('li.griditem div[data-component-class="LazyPoster"]'):
        slug = poster.get("data-item-slug")
        if not slug:
            continue
        title, year = _split_title_year(poster.get("data-item-name", ""))
        entries.append(LetterboxdEntry(slug=slug, title=title, year=year))
    return entries


def fetch_watchlist(
    username: str, client: httpx.Client | None = None, max_pages: int = 500
) -> Watchlist:
    """Scrape a public Letterboxd watchlist, paginating until a page has no films left."""
    owns_client = client is None
    client = client or make_client()
    entries: list[LetterboxdEntry] = []
    total = None
    try:
        page = 1
        while page <= max_pages:
            url = f"{LETTERBOXD_BASE}/{username}/watchlist/page/{page}/"
            resp = client.get(url)
            if resp.status_code == 404:
                if page == 1:
                    raise LetterboxdError(
                        f"Letterboxd user '{username}' not found, or their watchlist is private"
                    )
                break
            resp.raise_for_status()
            stated = _TOTAL_RE.search(resp.text)
            total = int(stated.group(1)) if stated else None
            page_entries = _extract_entries(resp.text)
            if not page_entries:
                break
            entries.extend(page_entries)
            page += 1
            time.sleep(REQUEST_DELAY_SECONDS)
    finally:
        if owns_client:
            client.close()
    return Watchlist(entries, total)


def resolve_tmdb_id(slug: str, client: httpx.Client | None = None) -> int | None:
    """Fetch a film's Letterboxd page and read its TMDB id.

    Returns None for TV mini-series (Letterboxd lists some of these too, but venues only screen
    films) and for anything Letterboxd hasn't linked to TMDB.
    """
    owns_client = client is None
    client = client or make_client()
    try:
        resp = client.get(f"{LETTERBOXD_BASE}/film/{slug}/")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        match = _TMDB_ID_RE.search(resp.text)
        return int(match.group(1)) if match else None
    finally:
        if owns_client:
            client.close()


def fetch_watchlist_with_tmdb_ids(username: str) -> list[tuple[LetterboxdEntry, int | None]]:
    """Convenience for manual checks: fetch a watchlist and resolve every entry's TMDB id.

    The real sync pipeline should check the `films` cache before calling `resolve_tmdb_id` for
    an entry it has already resolved — this helper always resolves everything, which is fine for
    a one-off sanity check but wasteful to call on every scheduled run.
    """
    with make_client() as client:
        entries = fetch_watchlist(username, client=client).entries
        results = []
        for entry in entries:
            tmdb_id = resolve_tmdb_id(entry.slug, client=client)
            results.append((entry, tmdb_id))
            time.sleep(REQUEST_DELAY_SECONDS)
        return results
