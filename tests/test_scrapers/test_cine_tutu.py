"""Tests for the Cine Tutu scraper, against two real pages of its Squarespace "Em cartaz" JSON,
trimmed to the posts and fields it reads: Mostra and regular sessions, one film on three days, a
double bill, a co-directed film, a past day with two sessions, an untagged template post, and a
post whose URL names a different day from its tag."""

from datetime import date, datetime
from pathlib import Path

import httpx

import film_bot.scrapers.cine_tutu as tutu
from film_bot.scrapers.cine_tutu import CineTutuScraper, _parse_post, _post_day

FIXTURES = Path(__file__).parent.parent / "fixtures"
TODAY = date(2026, 10, 24)


def _read(name):
    return (FIXTURES / name).read_text()


def _fetch(monkeypatch, today=TODAY):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url)
        page = "p2" if request.url.params.get("offset") else "p1"
        assert request.url.params.get("format") == "json"
        return httpx.Response(200, text=_read(f"cine_tutu_em-cartaz_{page}.json"))

    monkeypatch.setattr(tutu.time, "sleep", lambda _: None)
    monkeypatch.setattr(tutu, "make_client", lambda **kw: httpx.Client(transport=httpx.MockTransport(handler)))
    return {s.raw_title: s for s in CineTutuScraper().fetch_screenings(today=today)}, requests


def test_every_page_is_read_and_each_film_is_one_run(monkeypatch):
    by_title, requests = _fetch(monkeypatch)

    assert len(requests) == 2
    assert requests[1].params["offset"] == "1792432806563"
    sex = by_title["I WANT YOUR SEX"]
    assert sex.showtimes == [datetime(2026, 10, 24, 21, 10), datetime(2026, 10, 26, 21, 10), datetime(2026, 10, 28, 21, 10)]
    assert (sex.run_start_date, sex.run_end_date) == (date(2026, 10, 24), date(2026, 10, 28))
    assert (sex.director, sex.film_year, sex.run_id) == ("GREGG ARAKI", 2026, "i-want-your-sex")
    assert sex.detail_url == "https://www.cinetutu.com.br/em-cartaz/i-want-your-sex-sab-24-10"
    assert sex.venue_slug == "cine-tutu"


def test_past_days_and_template_posts_are_left_out(monkeypatch):
    by_title, _ = _fetch(monkeypatch)

    assert set(by_title) == {"ÓPERA MESTIÇA", "I WANT YOUR SEX", "GILDO", "NASCIDO NA SELVA", "A LUZ É GRANDE"}


def test_the_run_id_survives_its_first_day_passing(monkeypatch):
    # The run key mustn't change as days drop off the front, or the film would be re-alerted.
    yesterday, _ = _fetch(monkeypatch, today=date(2026, 10, 24))
    today, _ = _fetch(monkeypatch, today=date(2026, 10, 25))

    assert yesterday["I WANT YOUR SEX"].dedup_key() == today["I WANT YOUR SEX"].dedup_key()
    assert today["I WANT YOUR SEX"].run_start_date == date(2026, 10, 26)


def test_a_double_bill_is_split_with_each_films_director_and_year(monkeypatch):
    by_title, _ = _fetch(monkeypatch)

    selva, luz = by_title["NASCIDO NA SELVA"], by_title["A LUZ É GRANDE"]
    assert (selva.director, selva.film_year) == ("EDMUNDS JANSONS", 2026)
    assert (luz.director, luz.film_year) == ("MARKUS DUFFNER", 2025)
    assert selva.showtimes == luz.showtimes == [datetime(2026, 10, 24, 11, 0)]
    assert selva.dedup_key() != luz.dedup_key()


def test_co_directors_are_comma_separated(monkeypatch):
    by_title, _ = _fetch(monkeypatch)

    assert by_title["GILDO"].director == "THOMAS LARSON, CESAR CABRAL"


def test_a_post_with_two_sessions_gives_both():
    post = {
        "title": "DIGGER",
        "urlId": "digger-ter-13-10",
        "fullUrl": "/em-cartaz/digger-ter-13-10",
        "tags": ["ter-13/10"],
        "excerpt": "<p>ALEJANDRO G. IÑÁRRITU | 14 ANOS | 129 MIN | 2026</p><p>14h00 :: <a>x</a></p><p>20h30 :: <a>y</a></p>",
    }

    assert _parse_post(post, TODAY)["showtimes"] == [datetime(2026, 10, 13, 14, 0), datetime(2026, 10, 13, 20, 30)]


def test_the_day_comes_from_the_tag_and_its_year_from_today():
    assert _post_day({"tags": ["qui-8/10"], "urlId": "ran-dom-4-10"}, TODAY) == date(2026, 10, 8)
    # Late in the year, January posts are next year's.
    assert _post_day({"tags": ["sex-8/1"]}, date(2026, 12, 20)) == date(2027, 1, 8)
    assert _post_day({"tags": []}, TODAY) is None
