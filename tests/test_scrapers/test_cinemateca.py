"""Tests for the Cinemateca Brasileira scraper. Network calls go through httpx.MockTransport
against saved fixtures reproducing the real API's shape."""

import json
from pathlib import Path

import httpx

import film_bot.scrapers.cinemateca as cinemateca_module
from film_bot.scrapers.cinemateca import EVENTS_API_URL, CinematecaScraper, SLUG, _parse_year

FIXTURES = Path(__file__).parent.parent / "fixtures"


def _read_json(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def _read_text(name: str) -> str:
    return (FIXTURES / name).read_text()


def test_groups_showtimes_and_excludes_non_screening_events():
    page = _read_json("cinemateca_events_page1.json")

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith(EVENTS_API_URL)
        return httpx.Response(200, content=json.dumps(page))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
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
        events = cinemateca_module._fetch_raw_events(client)

    assert {e["title"] for e in events} == {"BACALHAU", "A$UNTINA DAS AMÉRIKAS"}


def test_scraper_conforms_to_the_shared_interface():
    assert CinematecaScraper.slug == SLUG
    assert CinematecaScraper.name == "Cinemateca Brasileira"
    assert hasattr(CinematecaScraper(), "fetch_screenings")


def test_parse_year_extracts_a_four_digit_year():
    assert _parse_year("1926") == 1926
    assert _parse_year("") is None
    assert _parse_year("35mm") is None  # not a 4-digit year, shouldn't false-positive


def test_fetch_technical_sheet_extracts_year_and_original_title():
    detail_html = _read_text("cinemateca_detail_a_mae.html")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=detail_html)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        fields = cinemateca_module._fetch_technical_sheet(client, "https://cinemateca.org.br/exibicao/a-mae/")

    assert fields["ano"] == "1926"
    assert fields["título original"] == "Mat"


def test_fetch_screenings_enriches_with_the_technical_sheet(monkeypatch):
    """End-to-end: a bare, generic listing title ("A MÃE") gets its real year and original
    title from the detail page - the fix for a real false positive (see film_bot/tmdb.py)."""
    events_page = {
        "total_pages": 1,
        "events": [
            {
                "title": "A MÃE",
                "start_date": "2026-09-13 16:00:00",
                "url": "https://cinemateca.org.br/exibicao/a-mae/",
                "categories": [{"name": "Sessão"}],
            }
        ],
    }
    detail_html = _read_text("cinemateca_detail_a_mae.html")
    monkeypatch.setattr(cinemateca_module.time, "sleep", lambda _: None)

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(EVENTS_API_URL):
            return httpx.Response(200, content=json.dumps(events_page))
        return httpx.Response(200, text=detail_html)

    monkeypatch.setattr(cinemateca_module, "make_client", lambda: httpx.Client(transport=httpx.MockTransport(handler)))

    screenings = CinematecaScraper().fetch_screenings()

    assert len(screenings) == 1
    assert screenings[0].raw_title == "A MÃE"
    assert screenings[0].original_title == "Mat"
    assert screenings[0].film_year == 1926
