"""Tests for the Circuito Spcine scraper, against the real programme page trimmed to two days: the
films with CCSP sessions, plus one film showing only at other Spcine rooms."""

from datetime import date, datetime
from pathlib import Path

import httpx

import film_bot.scrapers.spcine as spcine
from film_bot.scrapers.spcine import SpcineScraper, _parse_programme

FIXTURES = Path(__file__).parent.parent / "fixtures"


def _html():
    return (FIXTURES / "spcine_programacao.html").read_text()


def test_only_the_units_own_sessions_are_kept():
    titles = {f["title"] for f in _parse_programme(_html(), "Spcine CCSP").values()}

    assert "Patrulha Canina: Uma Aventura Dino" not in titles  # other Spcine rooms only
    assert {"Furnas Fundas: Uma fábula gótica brasileira", "Quanto Mais Quente Melhor", "Refém por um fio"} <= titles


def test_a_films_sessions_are_merged_across_days():
    films = _parse_programme(_html(), "Spcine CCSP")
    [furnas] = [f for f in films.values() if f["title"].startswith("Furnas Fundas")]

    assert sorted(furnas["showtimes"]) == [datetime(2026, 9, 19, 18, 0), datetime(2026, 9, 22, 19, 0)]
    assert furnas["url"].startswith("https://circuitospcine.com.br/filme/")


def test_fetch_screenings_keys_runs_on_spcines_film_id(monkeypatch):
    monkeypatch.setattr(
        spcine, "make_client",
        lambda **kw: httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text=_html()))),
    )

    by_title = {s.raw_title: s for s in SpcineScraper("ccsp", "Centro Cultural São Paulo", "Spcine CCSP").fetch_screenings()}

    quanto = by_title["Quanto Mais Quente Melhor"]
    assert quanto.venue_slug == "ccsp"
    assert quanto.run_id == "900118"
    assert quanto.showtimes == [datetime(2026, 9, 19, 19, 0)]
    assert (quanto.run_start_date, quanto.run_end_date) == (date(2026, 9, 19), date(2026, 9, 19))
