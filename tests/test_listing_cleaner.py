"""Tests for the LLM listing cleaner. The LLM itself is stubbed: these check what the cleaner does
with its answers - above all, that nothing the listing doesn't print gets through."""

from __future__ import annotations

from datetime import date, datetime

import pytest

import film_bot.listing_cleaner as cleaner
from film_bot.models import RawScreening


def _raw(title, context=None, **kw):
    return RawScreening(
        venue_slug="sesc", raw_title=title, showtimes=[datetime(2026, 9, 26, 18, 0)],
        detail_url="https://example.org/x", run_start_date=date(2026, 9, 26), run_end_date=date(2026, 9, 26),
        context=context, **kw,
    )


@pytest.fixture
def llm_answers(monkeypatch):
    """Set `films` to what the LLM should answer."""
    answer = {"films": []}
    monkeypatch.setattr(cleaner.llm, "extract_json", lambda instructions, text, schema: answer)
    return answer


def test_a_wrapped_title_is_cleaned_but_the_printed_title_is_kept(llm_answers):
    llm_answers["films"] = [{"title": "Zarafa", "year": 2013, "director": "Jean-Christophe Lie", "original_title_hint": "Zarafa"}]

    [screening] = cleaner.clean(_raw("Cineclubinho: Zarafa", context="Dir. Jean-Christophe Lie & Rémi Bezançon, França, 2013."))

    assert screening.raw_title == "Cineclubinho: Zarafa"
    assert screening.search_title == "Zarafa"
    assert (screening.film_year, screening.director) == (2013, "Jean-Christophe Lie")
    assert screening.original_title_hint == "Zarafa"


def test_a_year_or_director_the_listing_does_not_print_is_dropped(llm_answers):
    llm_answers["films"] = [{"title": "Selvagens", "year": 2024, "director": "Claude Barras"}]

    [screening] = cleaner.clean(_raw("Selvagens"))

    assert screening.search_title == "Selvagens"
    assert (screening.film_year, screening.director) == (None, None)


def test_a_title_the_listing_does_not_print_is_rejected(llm_answers):
    # e.g. the model "helpfully" translating or swapping in a film it knows
    llm_answers["films"] = [{"title": "Don't Worry Darling"}]
    raw = _raw("O Convite")

    assert cleaner.clean(raw) == [raw]


def test_the_venues_own_tech_sheet_beats_the_listing_text(llm_answers):
    llm_answers["films"] = [{"title": "Limite", "year": 1931}]

    [screening] = cleaner.clean(_raw("Limite", context="1931", film_year=1930, director="Mario Peixoto"))

    assert (screening.film_year, screening.director) == (1930, "Mario Peixoto")


def test_a_bundle_becomes_one_screening_per_film(llm_answers):
    llm_answers["films"] = [
        {"title": "A Praga", "original_title_hint": None},
        {"title": "A última praga de mojica", "original_title_hint": None},
    ]

    screenings = cleaner.clean(_raw("A Praga e A última praga de mojica", original_title="ignored", film_year=1980))

    assert [s.raw_title for s in screenings] == ["A Praga", "A última praga de mojica"]
    assert [s.search_title for s in screenings] == ["A Praga", "A última praga de mojica"]
    assert all(s.original_title is None and s.film_year is None for s in screenings)


def test_not_a_film_leaves_the_listing_as_it_was(llm_answers):
    raw = _raw("O Melhor da Mostra Sesc de Cinema: Região Sul")

    assert cleaner.clean(raw) == [raw]


def test_an_unavailable_llm_leaves_the_listing_as_it_was(monkeypatch):
    def unavailable(*a, **kw):
        raise cleaner.llm.LLMError("no model answered")

    monkeypatch.setattr(cleaner.llm, "extract_json", unavailable)
    raw = _raw("Cineclubinho: Zarafa")

    assert cleaner.clean(raw) == [raw]
