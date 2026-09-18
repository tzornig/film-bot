"""Tests for the CineSesc scraper. Network calls go through httpx.MockTransport against a saved
fixture reproducing the real activities API's shape."""

import json
from datetime import date, datetime
from pathlib import Path

import httpx

import film_bot.scrapers.cinesesc as cinesesc_module
from film_bot.scrapers.cinesesc import ACTIVITIES_API_URL, CineSescScraper, SLUG, UNIT_ID, _fetch_activities, _split_titles

FIXTURES = Path(__file__).parent.parent / "fixtures"


def _read_json(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def test_excludes_non_film_activities_and_parses_run_dates(monkeypatch):
    payload = _read_json("cinesesc_activities.json")
    monkeypatch.setattr(cinesesc_module.time, "sleep", lambda _: None)

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(ACTIVITIES_API_URL):
            assert request.url.params["local"] == UNIT_ID
            return httpx.Response(200, content=json.dumps(payload))
        return httpx.Response(200, text="<html>no tech sheet on this page</html>")

    monkeypatch.setattr(cinesesc_module, "make_client", lambda **kw: httpx.Client(transport=httpx.MockTransport(handler)))

    screenings = CineSescScraper().fetch_screenings()

    by_title = {s.raw_title: s for s in screenings}

    # "Cursos e Oficinas" (a masterclass) isn't a film screening, unlike "Cinema"-tagged entries.
    assert "John Waters, O Mestre do Mau Gosto" not in by_title
    assert len(by_title) == 2

    para_vigo = by_title["Para Vigo Me Voy"]
    assert para_vigo.venue_slug == SLUG
    assert para_vigo.run_start_date == date(2026, 9, 16)
    assert para_vigo.run_end_date == date(2026, 9, 19)
    assert para_vigo.showtimes == [datetime(2026, 9, 16, 18, 0)]
    assert para_vigo.detail_url == "https://www.sescsp.org.br/programacao/para-vigo-me-voy"


def test_fetch_activities_paginates_until_every_result_is_collected():
    """The API's OPTIONS schema claims ppp defaults to 1000, but omitting it live actually
    returns only ~3 results regardless of how many exist - this must always page explicitly
    and keep going until it's collected everything `total.value` says exists."""
    page1 = {"atividade": [{"titulo": "Film A"}, {"titulo": "Film B"}], "total": {"value": 3}}
    page2 = {"atividade": [{"titulo": "Film C"}], "total": {"value": 3}}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["ppp"] == str(cinesesc_module.PAGE_SIZE)
        page_param = request.url.params.get("page")
        if page_param == "1":
            return httpx.Response(200, content=json.dumps(page1))
        if page_param == "2":
            return httpx.Response(200, content=json.dumps(page2))
        raise AssertionError(f"unexpected page requested: {page_param}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        activities = _fetch_activities(client)

    assert {a["titulo"] for a in activities} == {"Film A", "Film B", "Film C"}


def test_split_titles_leaves_an_ordinary_title_alone():
    assert _split_titles("Polyester") == ["Polyester"]


def test_split_titles_splits_a_sessao_dupla_on_e():
    assert _split_titles("SESSÃO DUPLA | FARTURA e BRANCO SAI, PRETO FICA") == [
        "FARTURA",
        "BRANCO SAI, PRETO FICA",
    ]


def test_split_titles_splits_a_plus_joined_bundle():
    assert _split_titles("Um Cão Andaluz + A Idade Do Ouro") == ["Um Cão Andaluz", "A Idade Do Ouro"]


def test_split_titles_does_not_split_on_a_bare_e_without_the_double_feature_marker():
    # "e" is an ordinary Portuguese word - only the explicit "SESSÃO DUPLA" prefix means "split
    # this on e", otherwise a real single-film title containing "e" must be left intact.
    assert _split_titles("Bacurau e Amor") == ["Bacurau e Amor"]


def test_split_titles_strips_a_live_score_credit_suffix():
    assert _split_titles("O Encouraçado Potemkin - Com Trilha Sonora de Pet Shop Boys") == [
        "O Encouraçado Potemkin"
    ]


def test_fetch_screenings_splits_a_double_feature_into_two_independent_screenings(monkeypatch):
    activities_payload = {
        "atividade": [
            {
                "titulo": "SESSÃO DUPLA | FARTURA e BRANCO SAI, PRETO FICA",
                "link": "/programacao/sessao-dupla-fartura",
                "dataPrimeiraSessao": "2026-09-20T19:00",
                "dataUltimaSessao": "2026-09-20T19:00",
                "tipos_linguagens": [{"titulo": "Cinema"}],
            }
        ]
    }
    monkeypatch.setattr(cinesesc_module.time, "sleep", lambda _: None)

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(ACTIVITIES_API_URL):
            return httpx.Response(200, content=json.dumps(activities_payload))
        return httpx.Response(200, text="<html>no tech sheet available</html>")

    detail_requests = []

    def counting_handler(request: httpx.Request) -> httpx.Response:
        if not str(request.url).startswith(ACTIVITIES_API_URL):
            detail_requests.append(str(request.url))
        return handler(request)

    monkeypatch.setattr(
        cinesesc_module, "make_client", lambda **kw: httpx.Client(transport=httpx.MockTransport(counting_handler))
    )

    screenings = CineSescScraper().fetch_screenings()

    assert [s.raw_title for s in screenings] == ["FARTURA", "BRANCO SAI, PRETO FICA"]
    # Both halves share one detail_url - the year lookup should only hit it once, not twice.
    assert len(detail_requests) == 1


def test_scraper_conforms_to_the_shared_interface():
    assert CineSescScraper.slug == SLUG
    assert CineSescScraper.name == "CineSesc"
    assert hasattr(CineSescScraper(), "fetch_screenings")


def test_fetch_screenings_enriches_with_the_year_from_the_detail_page(monkeypatch):
    """End-to-end: a bare title with no year gets one from the detail page's tech sheet - the
    same kind of fix Cinemateca needed, since TMDB resolution is far more reliable with a year."""
    activities_payload = {
        "atividade": [
            {
                "titulo": "Uma Mulher Sob Influência",
                "link": "/programacao/uma-mulher-sob-influencia",
                "dataPrimeiraSessao": "2026-09-20T19:00",
                "dataUltimaSessao": "2026-09-20T19:00",
                "tipos_linguagens": [{"titulo": "Cinema"}],
            }
        ]
    }
    detail_html = (FIXTURES / "cinesesc_detail_uma_mulher.html").read_text()
    monkeypatch.setattr(cinesesc_module.time, "sleep", lambda _: None)

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(ACTIVITIES_API_URL):
            return httpx.Response(200, content=json.dumps(activities_payload))
        return httpx.Response(200, text=detail_html)

    monkeypatch.setattr(cinesesc_module, "make_client", lambda **kw: httpx.Client(transport=httpx.MockTransport(handler)))

    screenings = CineSescScraper().fetch_screenings()

    assert len(screenings) == 1
    assert screenings[0].raw_title == "Uma Mulher Sob Influência"
    assert screenings[0].film_year == 1974


def test_another_sesc_unit_queries_its_own_unit_and_is_its_own_venue(monkeypatch):
    from film_bot.scrapers.cinesesc import SescScraper

    payload = _read_json("cinesesc_activities.json")
    monkeypatch.setattr(cinesesc_module.time, "sleep", lambda _: None)
    queried_units = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(ACTIVITIES_API_URL):
            queried_units.append(request.url.params["local"])
            return httpx.Response(200, content=json.dumps(payload))
        return httpx.Response(200, text="<html></html>")

    monkeypatch.setattr(cinesesc_module, "make_client", lambda **kw: httpx.Client(transport=httpx.MockTransport(handler)))

    scraper = SescScraper("sesc-consolacao", "Sesc Consolação", "53")
    screenings = scraper.fetch_screenings()

    assert queried_units == ["53"]
    assert screenings and {s.venue_slug for s in screenings} == {"sesc-consolacao"}
    assert (scraper.slug, scraper.name) == ("sesc-consolacao", "Sesc Consolação")


def test_each_half_of_a_double_bill_gets_its_own_tech_sheet(monkeypatch):
    """"A Mulher Sem Cabeça + Lucrécia": one page, two sheets in listing order. Both halves used to
    get the first sheet's year; the page's truncated og:description (a decoy "Direção:") is ignored,
    and a name split across tags ("Mar<span>tel</span>") is read whole."""
    activities_payload = {
        "atividade": [
            {
                "titulo": "A Mulher Sem Cabeça + Lucrécia",
                "link": "/programacao/a-mulher-sem-cabeca-lucrecia",
                "dataPrimeiraSessao": "2026-09-20T19:00",
                "dataUltimaSessao": "2026-09-20T19:00",
                "tipos_linguagens": [{"titulo": "Cinema"}],
            }
        ]
    }
    detail_html = (FIXTURES / "cinesesc_detail_double_bill.html").read_text()
    monkeypatch.setattr(cinesesc_module.time, "sleep", lambda _: None)

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(ACTIVITIES_API_URL):
            return httpx.Response(200, content=json.dumps(activities_payload))
        return httpx.Response(200, text=detail_html)

    monkeypatch.setattr(cinesesc_module, "make_client", lambda **kw: httpx.Client(transport=httpx.MockTransport(handler)))

    screenings = CineSescScraper().fetch_screenings()

    assert [(s.raw_title, s.film_year, s.director) for s in screenings] == [
        ("A Mulher Sem Cabeça", 2008, "Lucrecia Martel"),
        ("Lucrécia", 2007, "Cristiano Burlan"),
    ]


def test_a_director_given_only_as_initials_is_left_out():
    # "LK" can't match TMDB's credits for the film, and a mismatched director rejects the right film.
    from film_bot.scrapers.cinesesc import _tech_sheets

    html = "<body><p>Direção: LK<br />País: Brasil<br />Ano: 2026<br />Duração: 9min</p></body>"

    assert _tech_sheets(html) == [{"director": None, "year": 2026}]


def test_the_uma_mulher_detail_page_yields_its_director_too():
    from film_bot.scrapers.cinesesc import _tech_sheets

    sheets = _tech_sheets((FIXTURES / "cinesesc_detail_uma_mulher.html").read_text())

    assert sheets == [{"director": "John Cassavetes", "year": 1974}]
