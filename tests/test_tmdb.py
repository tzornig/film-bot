"""Tests for TMDB title resolution. All network calls go through httpx.MockTransport."""

import dataclasses
import json

import httpx
import pytest

import film_bot.tmdb as tmdb_module
from film_bot.tmdb import TMDBError, resolve_best_match, search_movie

SEARCH_RESPONSE = {
    "results": [
        {
            "id": 331482,
            "title": "Adoráveis Mulheres",
            "original_title": "Little Women",
            "release_date": "2019-12-25",
        },
        {
            "id": 4488,
            "title": "Mulherzinhas",
            "original_title": "Little Women",
            "release_date": "1994-12-21",
        },
    ]
}


@pytest.fixture
def with_fake_api_key(monkeypatch):
    monkeypatch.setattr(tmdb_module, "settings", dataclasses.replace(tmdb_module.settings, tmdb_api_key="fake-key"))


def test_search_movie_raises_without_an_api_key(monkeypatch):
    # Force an empty key regardless of whatever's in the local .env.
    monkeypatch.setattr(tmdb_module, "settings", dataclasses.replace(tmdb_module.settings, tmdb_api_key=""))
    with pytest.raises(TMDBError):
        search_movie("Adoráveis Mulheres")


def test_search_movie_parses_results(with_fake_api_key):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["query"] == "Adoráveis Mulheres"
        assert request.url.params["language"] == "pt-BR"
        assert request.url.params["region"] == "BR"
        return httpx.Response(200, content=json.dumps(SEARCH_RESPONSE))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        results = search_movie("Adoráveis Mulheres", client=client)

    assert len(results) == 2
    assert results[0].tmdb_id == 331482
    assert results[0].original_title == "Little Women"
    assert results[0].release_year == 2019


def test_resolve_best_match_prefers_matching_year(with_fake_api_key):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps(SEARCH_RESPONSE))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        match = resolve_best_match("Adoráveis Mulheres", year=1994, client=client)

    # Without the year hint the 2019 version (first/most relevant result) would win instead.
    assert match is not None
    assert match.tmdb_id == 4488


def test_resolve_best_match_allows_a_one_year_regional_release_lag(with_fake_api_key):
    # The correct film (release_year 2020, e.g. a Brazilian release lagging the original by a
    # year) is deliberately NOT first, so this only passes if the +/-1 fallback actually runs —
    # not because it happens to already be TMDB's top result.
    response = {
        "results": [
            {"id": 1, "title": "Unrelated Film", "original_title": "Unrelated Film", "release_date": "1968-01-01"},
            {"id": 2, "title": "Adoráveis Mulheres", "original_title": "Little Women", "release_date": "2020-01-09"},
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps(response))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        match = resolve_best_match("Adoráveis Mulheres", year=2019, client=client)

    assert match is not None
    assert match.tmdb_id == 2


def test_resolve_best_match_falls_back_to_top_result_without_a_year(with_fake_api_key):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps(SEARCH_RESPONSE))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        match = resolve_best_match("Adoráveis Mulheres", client=client)

    assert match is not None
    assert match.tmdb_id == 331482


def test_resolve_best_match_returns_none_when_no_results(with_fake_api_key):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps({"results": []}))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert resolve_best_match("Some Obscure Title", client=client) is None
