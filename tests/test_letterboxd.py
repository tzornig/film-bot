"""Tests for Letterboxd watchlist scraping and TMDB resolution.

All network calls go through httpx.MockTransport against the fixtures in tests/fixtures/, so
these never touch the live site.
"""

from pathlib import Path

import httpx
import pytest

from film_bot.letterboxd import (
    LetterboxdError,
    _extract_entries,
    fetch_watchlist,
    resolve_tmdb_id,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _read(name: str) -> str:
    return (FIXTURES / name).read_text()


def test_extract_entries_parses_title_year_and_slug():
    entries = _extract_entries(_read("letterboxd_watchlist_page1.html"))

    assert len(entries) == 3
    assert entries[0].slug == "little-women-2019"
    assert entries[0].title == "Little Women"
    assert entries[0].year == 2019
    # a name with no parseable "(YYYY)" suffix should still be captured, with year=None
    assert entries[2].slug == "city-of-god"
    assert entries[2].title == "Cidade de Deus"
    assert entries[2].year is None


def test_fetch_watchlist_paginates_until_a_page_has_no_films():
    page1 = _read("letterboxd_watchlist_page1.html")
    empty = _read("letterboxd_watchlist_empty.html")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/testuser/watchlist/page/1/":
            return httpx.Response(200, text=page1)
        if request.url.path == "/testuser/watchlist/page/2/":
            return httpx.Response(200, text=empty)
        raise AssertionError(f"unexpected request to {request.url}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        watchlist = fetch_watchlist("testuser", client=client)

    assert {e.slug for e in watchlist.entries} == {"little-women-2019", "parasite-2019", "city-of-god"}
    assert watchlist.total == 3
    assert watchlist.complete


@pytest.mark.parametrize("second_page", ['<div data-num-entries="4"></div>', "<p>Just a moment...</p>"])
def test_a_watchlist_cut_short_is_not_complete(second_page):
    pages = {"/testuser/watchlist/page/1/": _read("letterboxd_watchlist_page1.html").replace('"3"', '"4"')}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=pages.get(request.url.path, second_page))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        watchlist = fetch_watchlist("testuser", client=client)

    assert len(watchlist.entries) == 3
    assert not watchlist.complete


def test_fetch_watchlist_raises_on_missing_or_private_user():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="not found")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(LetterboxdError):
            fetch_watchlist("nobody", client=client)


def test_resolve_tmdb_id_reads_the_id_for_a_movie():
    movie_html = _read("letterboxd_film_movie.html")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=movie_html)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert resolve_tmdb_id("little-women-2019", client=client) == 331482


def test_resolve_tmdb_id_returns_none_for_a_tv_series():
    tv_html = _read("letterboxd_film_tv.html")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=tv_html)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert resolve_tmdb_id("the-serpent-2021", client=client) is None
