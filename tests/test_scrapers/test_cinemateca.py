"""Tests for the Cinemateca Brasileira scraper. Network calls go through httpx.MockTransport
against saved fixtures reproducing the real API's shape."""

import json
from pathlib import Path

import httpx

from film_bot.scrapers.cinemateca import EVENTS_API_URL, CinematecaScraper, SLUG

FIXTURES = Path(__file__).parent.parent / "fixtures"


def _read_json(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def test_groups_showtimes_and_excludes_non_screening_events():
    page = _read_json("cinemateca_events_page1.json")

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith(EVENTS_API_URL)
        return httpx.Response(200, content=json.dumps(page))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        import film_bot.scrapers.cinemateca as cinemateca_module

        events = cinemateca_module._fetch_raw_events(client)
        screenings = cinemateca_module._group_into_screenings(events)

    by_title = {s.raw_title: s for s in screenings}

    # Two BACALHAU listings on different days should collapse into one run with two showtimes.
    assert len(by_title["BACALHAU"].showtimes) == 2
    assert by_title["BACALHAU"].venue_slug == SLUG

    assert "O ÚLTIMO PISTOLEIRO" in by_title

    # The masterclass is tagged "Evento"/"Cursos e debates", not "Sessão" - not a screening.
    assert "MASTERCLASS | ALÉM DA ÚLTIMA SESSÃO" not in by_title
    assert len(by_title) == 2


def test_fetch_raw_events_paginates_until_the_last_page():
    page1 = _read_json("cinemateca_events_multipage_p1.json")
    page2 = _read_json("cinemateca_events_page2.json")

    def handler(request: httpx.Request) -> httpx.Response:
        page_param = request.url.params.get("page")
        if page_param == "1":
            return httpx.Response(200, content=json.dumps(page1))
        if page_param == "2":
            return httpx.Response(200, content=json.dumps(page2))
        raise AssertionError(f"unexpected page requested: {page_param}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        import film_bot.scrapers.cinemateca as cinemateca_module

        events = cinemateca_module._fetch_raw_events(client)

    assert {e["title"] for e in events} == {"BACALHAU", "A$UNTINA DAS AMÉRIKAS"}


def test_scraper_conforms_to_the_shared_interface():
    assert CinematecaScraper.slug == SLUG
    assert CinematecaScraper.name == "Cinemateca Brasileira"
    assert hasattr(CinematecaScraper(), "fetch_screenings")
