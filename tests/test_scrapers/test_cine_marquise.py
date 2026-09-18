"""Tests for the Cine Marquise scraper, against real pages trimmed to what it reads: the programme
(two days of Antártida and one of King Kong, each with duplicate desktop/compact session lists) and
two film pages."""

from datetime import date, datetime
from pathlib import Path

import httpx

import film_bot.scrapers.cine_marquise as marquise
from film_bot.scrapers.cine_marquise import CineMarquiseScraper, _parse_film_page, _parse_programme

FIXTURES = Path(__file__).parent.parent / "fixtures"
KING_KONG = "https://www.cinemarquise.com.br/paulista/filme/17664/classicos-no-marquise-king-kong"
ANTARTIDA = "https://www.cinemarquise.com.br/paulista/filme/17410/antartida"


def _read(name):
    return (FIXTURES / name).read_text()


def test_each_films_sessions_are_merged_across_days_and_layouts():
    films = _parse_programme(_read("cine_marquise_programacao.html"))

    assert films[ANTARTIDA]["title"] == "Antártida"
    assert sorted(films[ANTARTIDA]["showtimes"]) == [
        datetime(2026, 9, 18, 20, 30),
        datetime(2026, 9, 19, 16, 15),
        datetime(2026, 9, 19, 18, 30),
        datetime(2026, 9, 19, 20, 40),
    ]
    assert films[KING_KONG]["title"] == "Clássicos no Marquise: King Kong"


def test_film_page_gives_original_title_year_and_director():
    assert _parse_film_page(_read("cine_marquise_filme_o-convite.html")) == {
        "original_title": "The Invite",
        "year": 2026,
        "director": "Olivia Wilde",
    }


def test_a_placeholder_year_falls_back_to_the_pages_title():
    # The title band says "King Kong, -0001"; the <title> says "(King Kong, 1933)".
    details = _parse_film_page(_read("cine_marquise_filme_classicos-no-marquise-king-kong.html"))

    assert details == {
        "original_title": "King Kong",
        "year": 1933,
        "director": "Merian C. Cooper, Ernest B. Schoedsack",
    }


def test_fetch_screenings_end_to_end(monkeypatch):
    pages = {
        marquise.PROGRAMME_URL: "cine_marquise_programacao.html",
        KING_KONG: "cine_marquise_filme_classicos-no-marquise-king-kong.html",
    }
    monkeypatch.setattr(marquise.time, "sleep", lambda _: None)

    def handler(request: httpx.Request) -> httpx.Response:
        name = pages.get(str(request.url))
        return httpx.Response(200, text=_read(name)) if name else httpx.Response(404)

    monkeypatch.setattr(marquise, "make_client", lambda **kw: httpx.Client(transport=httpx.MockTransport(handler)))

    by_title = {s.raw_title: s for s in CineMarquiseScraper().fetch_screenings()}

    kong = by_title["Clássicos no Marquise: King Kong"]
    assert (kong.original_title, kong.film_year) == ("King Kong", 1933)
    assert kong.run_id == "17664"
    assert kong.detail_url == KING_KONG
    assert kong.venue_slug == "cine-marquise"
    # A film page that fails to load only loses the enrichment, not the screening.
    antartida = by_title["Antártida"]
    assert (antartida.original_title, antartida.film_year, antartida.director) == (None, None, None)
    assert (antartida.run_start_date, antartida.run_end_date) == (date(2026, 9, 18), date(2026, 9, 19))
