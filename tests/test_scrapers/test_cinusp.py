"""Tests for the CINUSP scraper, against real pages trimmed to what it reads: the mostras list,
one mostra's film list, and two film pages - Dr. Fantástico (sessions in both rooms, each named)
and Dreyer's A Travessia (sessions with no room given)."""

import ssl
from datetime import date, datetime, timedelta
from pathlib import Path

import certifi
import httpx

import film_bot.scrapers.cinusp as cinusp
from film_bot.scrapers.cinusp import CAMPUS, MARIA_ANTONIA, CinuspScraper, _parse_film_page, _recent_mostras

FIXTURES = Path(__file__).parent.parent / "fixtures"
MOSTRA = "/mostra/2026/09/contra_o_tempo"


def _read(name):
    return (FIXTURES / name).read_text()


def test_only_mostras_from_the_last_couple_of_months_are_read():
    assert _recent_mostras(_read("cinusp_mostras.html"), date(2026, 9, 18)) == [
        "/mostra/2026/08/nao_quero_ser_grande",
        "/mostra/2026/09/contra_o_tempo",
    ]


def test_film_page_gives_sessions_with_rooms_year_and_director():
    film = _parse_film_page(_read("cinusp_filme_dr_fantastico.html"))

    assert film["title"] == "Dr. Fantástico"
    assert film["sessions"] == [
        (datetime(2026, 9, 21, 16, 0), CAMPUS),  # "CINUSP - Nova Sala"
        (datetime(2026, 9, 26, 16, 0), MARIA_ANTONIA),
        (datetime(2026, 10, 2, 19, 0), CAMPUS),
    ]
    assert (film["year"], film["director"]) == (1964, "Stanley Kubrick")  # "Reino Unido, EUA, 1964, 95'"


def test_a_session_without_a_room_follows_the_weekday_pattern():
    # Both of A Travessia's sessions (a Wednesday and a Tuesday) name no room.
    film = _parse_film_page(_read("cinusp_filme_a_travessia.html"))

    assert film["sessions"] == [(datetime(2026, 9, 23, 16, 0), CAMPUS), (datetime(2026, 9, 29, 19, 0), CAMPUS)]
    assert (film["year"], film["director"]) == (1948, "Carl Theodor Dreyer")


def test_an_unknown_room_is_skipped_rather_than_guessed():
    html = _read("cinusp_filme_dr_fantastico.html").replace("Cinusp Maria Antônia", "Sala Nova Qualquer")

    rooms = [room for _, room in _parse_film_page(html)["sessions"]]

    assert rooms == [CAMPUS, CAMPUS]


def _serve(monkeypatch, requested: list[str] | None = None):
    pages = {
        "/mostras": "cinusp_mostras.html",
        f"{MOSTRA}/filmes": "cinusp_contra_o_tempo_filmes.html",
        f"{MOSTRA}/filme/dr_fantastico": "cinusp_filme_dr_fantastico.html",
        f"{MOSTRA}/filme/a_travessia": "cinusp_filme_a_travessia.html",
    }
    monkeypatch.setattr(cinusp.time, "sleep", lambda _: None)
    monkeypatch.setattr(cinusp, "_last_crawl", None)

    def handler(request: httpx.Request) -> httpx.Response:
        if requested is not None:
            requested.append(request.url.path)
        name = pages.get(request.url.path)
        return httpx.Response(200, text=_read(name)) if name else httpx.Response(200, text="<html></html>")

    monkeypatch.setattr(cinusp, "make_client", lambda **kw: httpx.Client(transport=httpx.MockTransport(handler), **kw))


def test_each_room_is_its_own_venue_with_only_its_sessions(monkeypatch):
    _serve(monkeypatch)
    today = date(2026, 9, 18)

    campus = {s.raw_title: s for s in CinuspScraper(CAMPUS, "cinusp-paulo-emilio", "CinUSP Paulo Emílio").fetch_screenings(today)}
    maria = {s.raw_title: s for s in CinuspScraper(MARIA_ANTONIA, "cinusp-maria-antonia", "CinUSP Maria Antônia").fetch_screenings(today)}

    assert campus["Dr. Fantástico"].showtimes == [datetime(2026, 9, 21, 16, 0), datetime(2026, 10, 2, 19, 0)]
    assert maria["Dr. Fantástico"].showtimes == [datetime(2026, 9, 26, 16, 0)]
    assert "A Travessia" in campus and "A Travessia" not in maria
    assert campus["Dr. Fantástico"].venue_slug == "cinusp-paulo-emilio"
    assert campus["Dr. Fantástico"].run_id == f"{MOSTRA}/filme/dr_fantastico"


def test_sessions_already_past_are_dropped(monkeypatch):
    _serve(monkeypatch)

    campus = CinuspScraper(CAMPUS, "cinusp-paulo-emilio", "CinUSP Paulo Emílio").fetch_screenings(date(2026, 9, 30))

    by_title = {s.raw_title: s for s in campus}
    assert by_title["Dr. Fantástico"].showtimes == [datetime(2026, 10, 2, 19, 0)]
    assert "A Travessia" not in by_title  # its last session was 29/09


def test_both_rooms_share_one_crawl(monkeypatch):
    requested = []
    _serve(monkeypatch, requested)
    today = date(2026, 9, 18)

    CinuspScraper(CAMPUS, "cinusp-paulo-emilio", "CinUSP Paulo Emílio").fetch_screenings(today)
    pages_per_crawl = len(requested)
    CinuspScraper(MARIA_ANTONIA, "cinusp-maria-antonia", "CinUSP Maria Antônia").fetch_screenings(today)

    assert pages_per_crawl > 0 and len(requested) == pages_per_crawl


def test_a_stale_crawl_is_not_reused(monkeypatch):
    requested = []
    _serve(monkeypatch, requested)
    scraper = CinuspScraper(CAMPUS, "cinusp-paulo-emilio", "CinUSP Paulo Emílio")

    scraper.fetch_screenings(date(2026, 9, 18))
    pages_per_crawl = len(requested)
    scraper.fetch_screenings(date(2026, 9, 19))  # a new day recrawls
    monkeypatch.setattr(cinusp, "CRAWL_REUSE_SECONDS", 0)
    scraper.fetch_screenings(date(2026, 9, 19))  # and so does an old crawl

    assert len(requested) == 3 * pages_per_crawl


def test_the_shipped_intermediate_is_the_right_ca_and_not_close_to_expiring():
    # The server has left this intermediate out since ~2026-09-24; cinusp.py supplies it. When it
    # nears expiry, fetch its successor from the site's certificate (AIA "CA Issuers" link).
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cinusp.INTERMEDIATE_CA)
    [ca] = context.get_ca_certs()
    subject = dict(pair for rdn in ca["subject"] for pair in rdn)
    assert subject["commonName"] == "RNP ICPEdu GR46 OV TLS CA 2025"
    expires = datetime.fromtimestamp(ssl.cert_time_to_seconds(ca["notAfter"]))
    assert expires - datetime.now() > timedelta(days=90)


def test_the_scraper_trusts_the_usual_roots_and_the_intermediate():
    roots = len(ssl.create_default_context(cafile=certifi.where()).get_ca_certs())
    assert len(cinusp.ssl_context().get_ca_certs()) == roots + 1
