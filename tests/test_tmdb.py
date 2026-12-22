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
    # Both candidates share a title close enough to the query to pass the similarity check, so
    # this isolates year-preference specifically, separate from title-similarity filtering.
    response = {
        "results": [
            {"id": 331482, "title": "Adoráveis Mulheres", "original_title": "Little Women", "release_date": "2019-12-25"},
            {"id": 4488, "title": "Adoráveis Mulheres", "original_title": "Little Women", "release_date": "1994-12-21"},
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps(response))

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


def test_resolve_best_match_prefers_the_closest_title_over_tmdbs_ranking(with_fake_api_key):
    # Real case from a Sesc listing with no year: TMDB ranks a more popular, merely similar title
    # first, while the exact title (Ozon's film) sits below it.
    response = {
        "results": [
            {"id": 641934, "title": "Está Tudo Bem Comigo?", "original_title": "X", "release_date": "2024-01-01"},
            {"id": 735726, "title": "Está Tudo Bem", "original_title": "Tout s'est bien passé", "release_date": "2022-01-01"},
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps(response))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        match = resolve_best_match("Está tudo bem", client=client)

    assert match is not None
    assert match.tmdb_id == 735726


def test_resolve_best_match_rejects_an_unrelated_top_result(with_fake_api_key):
    # Reproduces a real false positive hit live against Cinemateca Brasileira: "LOST, LOST,
    # LOST" (Jonas Mekas, 1976) isn't well-indexed on TMDB, so its search returned "Lost
    # Highway" as the top "relevant" result purely by sharing the word "Lost" - a completely
    # different film. This must resolve to None (unresolved, safe to log/skip), not a mismatch.
    response = {
        "results": [
            {"id": 638, "title": "A Estrada Perdida", "original_title": "Lost Highway", "release_date": "1997-01-01"},
            {
                "id": 572802,
                "title": "Aquaman 2: O Reino Perdido",
                "original_title": "Aquaman and the Lost Kingdom",
                "release_date": "2023-01-01",
            },
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps(response))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert resolve_best_match("LOST, LOST, LOST", client=client) is None


def test_resolve_best_match_rejects_incidental_word_overlap_on_a_repetitive_title(with_fake_api_key):
    # A second real false positive found live: after fixing the "Lost Highway" case, "LOST,
    # LOST, LOST" still matched "The Lost Bus" - character-ratio alone is fooled by a
    # short/repetitive query sharing one word with a longer title. Word-overlap (Jaccard) must
    # also agree, not just character similarity.
    response = {
        "results": [
            {"id": 1236470, "title": "O Ônibus Perdido", "original_title": "The Lost Bus", "release_date": "2025-01-01"},
            {"id": 1547, "title": "Os Garotos Perdidos", "original_title": "The Lost Boys", "release_date": "1987-01-01"},
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps(response))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert resolve_best_match("LOST, LOST, LOST", client=client) is None


def test_resolve_best_match_still_finds_a_heavily_retitled_brazilian_release(with_fake_api_key):
    # A creative (not literal) Brazilian retitling should still match via the pt-BR `title`
    # field, even though it shares almost no words with the original title.
    response = {
        "results": [
            {
                "id": 1,
                "title": "Se Beber, Não Case!",
                "original_title": "The Hangover",
                "release_date": "2009-06-05",
            }
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps(response))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        match = resolve_best_match("Se Beber, Não Case!", client=client)

    assert match is not None
    assert match.tmdb_id == 1


def test_resolve_best_match_returns_none_when_no_results(with_fake_api_key):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps({"results": []}))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert resolve_best_match("Some Obscure Title", client=client) is None


def test_a_read_timeout_is_raised_as_tmdb_error_not_raw_httpx(with_fake_api_key, monkeypatch):
    """A raw httpx.ReadTimeout escaping search_movie aborted a whole scheduled run on 2026-09-17 -
    callers catch TMDBError, so every transport failure has to arrive as one."""
    monkeypatch.setattr(tmdb_module.time, "sleep", lambda _s: None)
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        raise httpx.ReadTimeout("The read operation timed out", request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(TMDBError):
            search_movie("Adoráveis Mulheres", client=client)

    assert len(attempts) == tmdb_module.TMDB_MAX_ATTEMPTS


def test_a_transient_timeout_is_retried_and_then_succeeds(with_fake_api_key, monkeypatch):
    monkeypatch.setattr(tmdb_module.time, "sleep", lambda _s: None)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ReadTimeout("The read operation timed out", request=request)
        return httpx.Response(200, content=json.dumps(SEARCH_RESPONSE))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        results = search_movie("Adoráveis Mulheres", client=client)

    assert calls["n"] == 2
    assert len(results) == 2


def test_a_client_error_is_not_retried(with_fake_api_key, monkeypatch):
    """A bad key or malformed query fails identically every time - retrying just wastes the run."""
    monkeypatch.setattr(tmdb_module.time, "sleep", lambda _s: None)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(401, content=json.dumps({"status_message": "Invalid API key"}))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(TMDBError):
            search_movie("Adoráveis Mulheres", client=client)

    assert calls["n"] == 1


def test_a_server_error_is_retried(with_fake_api_key, monkeypatch):
    monkeypatch.setattr(tmdb_module.time, "sleep", lambda _s: None)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503, content="upstream unavailable")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(TMDBError):
            search_movie("Adoráveis Mulheres", client=client)

    assert calls["n"] == tmdb_module.TMDB_MAX_ATTEMPTS


# Reproduces the live Larisa Shepitko retrospective at IMS: a generic title with no year resolved
# to a same-titled film from a different decade. The venue's director must rule that out.
DESPEDIDA_SEARCH = {
    "results": [
        {"id": 286052, "title": "A Despedida", "original_title": "A Despedida", "release_date": "2014-01-01"},
        {"id": 139169, "title": "A Despedida", "original_title": "Прощание", "release_date": "1983-01-01"},
    ]
}
DIRECTORS = {286052: "Marcelo Galvão", 139169: "Elem Klimov"}


def _despedida_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/search/movie"):
        return httpx.Response(200, content=json.dumps(DESPEDIDA_SEARCH))
    tmdb_id = int(request.url.path.split("/")[-2])
    crew = [{"name": DIRECTORS[tmdb_id], "job": "Director"}, {"name": "Someone Else", "job": "Writer"}]
    return httpx.Response(200, content=json.dumps({"crew": crew}))


def test_resolve_best_match_skips_a_same_titled_film_by_another_director(with_fake_api_key):
    with httpx.Client(transport=httpx.MockTransport(_despedida_handler)) as client:
        match = resolve_best_match("A Despedida", director="Elem Klimov", client=client)

    assert match is not None
    assert match.tmdb_id == 139169


def test_resolve_best_match_accepts_any_one_of_several_listed_directors(with_fake_api_key):
    with httpx.Client(transport=httpx.MockTransport(_despedida_handler)) as client:
        match = resolve_best_match("A Despedida", director="Larisa Shepitko, Elem Klimov", client=client)

    assert match is not None
    assert match.tmdb_id == 139169


def test_resolve_best_match_returns_none_when_no_candidate_has_the_director(with_fake_api_key):
    with httpx.Client(transport=httpx.MockTransport(_despedida_handler)) as client:
        assert resolve_best_match("A Despedida", director="Larisa Shepitko", client=client) is None


def test_resolve_best_match_retries_without_the_year_when_the_filtered_search_finds_nothing(with_fake_api_key):
    # IMS lists Papaya as 2025; TMDB has it as 2026, and its search treats `year` as a hard filter.
    def handler(request: httpx.Request) -> httpx.Response:
        if "year" in request.url.params:
            return httpx.Response(200, content=json.dumps({"results": []}))
        return httpx.Response(200, content=json.dumps(
            {"results": [{"id": 1534205, "title": "Papaya", "original_title": "Papaya", "release_date": "2026-01-01"}]}
        ))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        match = resolve_best_match("Papaya", year=2025, client=client)

    assert match is not None
    assert match.tmdb_id == 1534205


def test_fetch_film_details_collects_titles_and_every_spelling_of_the_director(with_fake_api_key):
    # The Ascent: TMDB credits name the director in Cyrillic; her person record has the Latin
    # spelling a venue prints. Without it the director check can never agree.
    tmdb_module._person_names_cache.clear()
    movie = {
        "title": "A Ascensão",
        "original_title": "Восхождение",
        "release_date": "1977-04-02",
        "alternative_titles": {"titles": [
            {"iso_3166_1": "BR", "title": "Ascensão"},
            {"iso_3166_1": "DE", "title": "Die Erhöhung"},  # not a country venues here use
        ]},
        "translations": {"translations": [
            {"iso_639_1": "en", "data": {"title": "The Ascent"}},
            {"iso_639_1": "fr", "data": {"title": "L'Ascension"}},
        ]},
        "credits": {"crew": [{"id": 86689, "name": "Лариса Шепитько", "job": "Director"},
                             {"id": 1, "name": "Someone", "job": "Writer"}]},
    }
    person = {"name": "Лариса Шепитько", "also_known_as": ["Larisa Shepitko", "Larissa Schepitko"]}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/movie/12345"):
            return httpx.Response(200, content=json.dumps(movie))
        if request.url.path.endswith("/person/86689"):
            return httpx.Response(200, content=json.dumps(person))
        raise AssertionError(f"unexpected request {request.url}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        details = tmdb_module.fetch_film_details(12345, client=client)

    # normalize_title keeps only Latin letters/digits, so the Cyrillic original drops out - fine,
    # since no São Paulo venue prints it - and German/French aren't collected at all.
    assert details.titles == {"a ascensao", "ascensao", "the ascent"}
    assert details.year == 1977
    assert {"larisa shepitko", "larissa schepitko"} <= details.directors


def test_resolve_best_match_accepts_a_candidate_tmdb_has_no_director_for(with_fake_api_key):
    # Missing credits (common for obscure Brazilian films) are missing evidence, not a conflict.
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search/movie"):
            return httpx.Response(200, content=json.dumps(
                {"results": [{"id": 5, "title": "Caiçara", "original_title": "Caiçara", "release_date": "1950-01-01"}]}
            ))
        return httpx.Response(200, content=json.dumps({"crew": []}))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        match = resolve_best_match("Caiçara", director="Adolfo Celi", client=client)

    assert match is not None
    assert match.tmdb_id == 5


def test_split_director_names_handles_co_directors_and_asides():
    from film_bot.tmdb import split_director_names
    assert split_director_names("Larisa Shepitko e Elem Klimov") == {"larisa shepitko", "elem klimov"}
    assert {"marcelo motta", "jose mojica marins"} <= split_director_names(
        "Marcelo Motta (direção não-creditada: José Mojica Marins)"
    )
    assert split_director_names(None) == set()


def test_directors_agree_tolerates_spelling_variants_but_not_different_people():
    from film_bot.tmdb import directors_agree
    assert directors_agree({"silvio back"}, {"sylvio back"})
    assert not directors_agree({"marcelo caetano"}, {"marcelo gomes"})


def test_a_director_less_candidate_must_not_contradict_the_venues_year(with_fake_api_key):
    # "A Divina Comédia" (Ali Asgari, 2025): Oliveira's 1991 film is ruled out by the director, and
    # a bare TMDB entry with no director *and* no year must not win by default either.
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search/movie"):
            return httpx.Response(200, content=json.dumps({"results": [
                {"id": 104482, "title": "A Divina Comédia", "original_title": "A Divina Comédia", "release_date": "1991-01-01"},
                {"id": 1331067, "title": "A Divina Comédia", "original_title": "A Divina Comédia", "release_date": ""},
            ]}))
        tmdb_id = int(request.url.path.split("/")[-2])
        crew = [{"name": "Manoel de Oliveira", "job": "Director"}] if tmdb_id == 104482 else []
        return httpx.Response(200, content=json.dumps({"crew": crew}))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert resolve_best_match("A Divina Comédia", year=2025, director="Ali Asgari", client=client) is None


def test_a_film_card_has_the_directors_in_latin_letters_runtime_and_poster(monkeypatch):
    import dataclasses

    import film_bot.tmdb as tmdb

    monkeypatch.setattr(tmdb, "settings", dataclasses.replace(tmdb.settings, tmdb_api_key="k"))

    def handler(request):
        if "/person/9" in request.url.path:
            return httpx.Response(200, json={"name": "Лариса Шепитько", "also_known_as": ["Лариса Ш.", "Larisa Shepitko"]})
        return httpx.Response(200, json={"runtime": 0, "poster_path": "/a.jpg", "credits": {"crew": [
            {"job": "Director", "id": 9, "name": "Лариса Шепитько"}, {"job": "Writer", "id": 8, "name": "Someone"},
            {"job": "Director", "id": 7, "name": "Joel Coen"}]}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        card = tmdb.fetch_film_card(1, client=client)

    assert (card.directors, card.runtime, card.poster_path) == ("Larisa Shepitko, Joel Coen", None, "/a.jpg")
