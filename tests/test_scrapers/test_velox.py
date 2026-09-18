"""Tests for the Velox Tickets scraper. Network calls go through httpx.MockTransport against two
real CineSala date pages, trimmed to the date links and the embedded programme JSON."""

from datetime import date, datetime
from pathlib import Path

import httpx

import film_bot.scrapers.velox as velox_module
from film_bot.scrapers.velox import VeloxScraper, _embedded_events

FIXTURES = Path(__file__).parent.parent / "fixtures"
PLACE_URL = "https://www.veloxtickets.com/Portal/Local/Cinema/Sao-Paulo/CINESALA/CSL"


def _cinesala():
    return VeloxScraper("cinesala", "CineSala", "Sao-Paulo", "CINESALA", "CSL", "https://www.cinesala.com.br/em-cartaz")


def _serve(monkeypatch, pages: dict[str, str], landing: str):
    """`pages`: date -> fixture file; `landing` is served for the dateless URL."""
    monkeypatch.setattr(velox_module.time, "sleep", lambda _: None)
    requested = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested.append(url)
        if url == PLACE_URL:
            return httpx.Response(200, text=(FIXTURES / landing).read_text())
        day = url.rsplit("/", 1)[-1]
        if day in pages:
            return httpx.Response(200, text=(FIXTURES / pages[day]).read_text())
        return httpx.Response(200, text="<html>Sem programação</html>")

    monkeypatch.setattr(velox_module, "make_client", lambda **kw: httpx.Client(transport=httpx.MockTransport(handler)))
    return requested


def test_groups_each_films_sessions_across_dates_into_one_run(monkeypatch):
    _serve(
        monkeypatch,
        {"2026-09-20": "velox_cinesala_2026-09-20.html", "2026-09-21": "velox_cinesala_2026-09-21.html"},
        landing="velox_cinesala_2026-09-20.html",
    )

    by_title = {s.raw_title: s for s in _cinesala().fetch_screenings()}

    apego = by_title["O Apego"]
    assert apego.showtimes == [datetime(2026, 9, 20, 16, 30), datetime(2026, 9, 21, 16, 30)]
    assert (apego.run_start_date, apego.run_end_date) == (date(2026, 9, 20), date(2026, 9, 21))
    assert apego.original_title == "L'Attachement"
    assert apego.venue_slug == "cinesala"
    assert apego.detail_url == "https://www.cinesala.com.br/em-cartaz"
    # Only on the 21st:
    assert by_title["O Grande Arco de Paris"].showtimes == [datetime(2026, 9, 21, 14, 0)]


def test_a_run_is_keyed_on_veloxs_film_id_so_it_survives_the_start_date_moving(monkeypatch):
    _serve(monkeypatch, {"2026-09-21": "velox_cinesala_2026-09-21.html"}, landing="velox_cinesala_2026-09-21.html")

    [convite] = [s for s in _cinesala().fetch_screenings() if s.raw_title == "O Convite"]

    assert convite.run_id
    assert convite.dedup_key().endswith(f"id={convite.run_id}")


def test_the_brazilian_release_date_is_not_used_as_the_films_year(monkeypatch):
    # Akira's relançamento carries a 2026 releaseDate on Velox.
    _serve(monkeypatch, {"2026-09-20": "velox_cinesala_2026-09-20.html"}, landing="velox_cinesala_2026-09-20.html")

    [akira] = [s for s in _cinesala().fetch_screenings() if s.raw_title.startswith("Akira")]

    assert akira.film_year is None
    assert akira.original_title == "Akira"


def test_every_date_on_sale_is_fetched(monkeypatch):
    requested = _serve(monkeypatch, {}, landing="velox_cinesala_2026-09-20.html")

    _cinesala().fetch_screenings()

    fetched_days = sorted(url.rsplit("/", 1)[-1] for url in requested if url != PLACE_URL)
    assert fetched_days == [f"2026-09-{d}" for d in range(18, 24)]


def test_a_date_with_no_programme_has_no_events():
    assert _embedded_events("<html>Sem programação</html>") == []
