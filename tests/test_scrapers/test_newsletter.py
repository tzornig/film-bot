"""Tests for the newsletter reader, on a made-up feed laid out like the real one (checked against 20
real issues on 2026-12-21), and for how the pipeline leans on it."""

import html
import sqlite3
from datetime import date, datetime, timedelta

import httpx
import pytest

import film_bot.pipeline as pipeline_module
from film_bot.db import get_connection, init_db
from film_bot.models import NEWSLETTER, RawScreening
from film_bot.scrapers import newsletter as nl
from film_bot.scrapers.newsletter import Newsletter, NewsletterSilent, NewsletterVenue
from film_bot.scrapers.newsletter import _fetch_feed as real_fetch_feed  # conftest.py stubs it
from film_bot.tmdb import TMDBResult

NOW = datetime(2026, 12, 14, 10, 0)


def _film(heading, *lines):
    items = "".join(f"<p>{line}</p>" for line in lines)
    return f"<h4><em><strong>{heading}</strong></em></h4><ul><li>{items}</li></ul>"


ISSUE = (
    "<h2><strong>SEGUNDA-FEIRA (14/12)</strong></h2><h2>CINE DESCONHECIDO</h2>"
    + _film("Um Filme Alheio (2001) | 15h", "Brasil, 80’", "Direção: Alguém")
    + "<h2><strong>CINESESC</strong></h2><p>R. Augusta, 2075</p><h5>EM CARTAZ</h5>"
    + _film("Cria Corvos (1976) | 16h30", "Cría cuervos<br>Espanha, 107’", "Direção: Carlos Saura")
    + _film("Filme da Manhã (2026) | 9h", "Brasil, 80’", "Direção: Ana Silva e Bia Souza")
    + "<h2>TERÇA-FEIRA (15/12)</h2><h2>CINESESC</h2>"
    + _film("Cria Corvos (1976)* | 20h/22h15 - 35mm", "Cría cuervos<br>Espanha, 107’", "Direção: Carlos Saura", "*Com debate.")
    + "<h2>CINEMATECA BRASILEIRA</h2>"
    + _film("Curta Tal + Longa Qual | 17h", "Curta Tal (1968) - 35mm", "Brasil, 11’", "Direção: Fulano",
            "Longa Qual (1933/1965)", "Long Which", "França, 90’,", "Direção: Beltrana")
    + _film("Sessão de curtas | 19h", "Um Curta (Jem Autor, 1996, EUA, 37’)", "Sem Ano, 15’;")
    + _film("Filme (XXXX) | XXhXX", "País, XX’", "Direção: XXXXXX")
)


def _feed(issue=ISSUE, published="Mon, 14 Dec 2026 11:31:23 GMT"):
    return (
        "<rss><channel><item><title>Programação</title><guid>https://cinemaemsp.substack.com/p/x</guid>"
        f"<pubDate>{published}</pubDate><content:encoded>{html.escape(issue)}</content:encoded></item></channel></rss>"
    )


def _newsletter(monkeypatch, **kwargs):
    monkeypatch.setattr(nl, "_fetch_feed", lambda: _feed(**kwargs))
    return Newsletter()


def test_a_film_on_several_days_is_one_run_with_its_details(monkeypatch):
    films = {s.raw_title: s for s in _newsletter(monkeypatch).screenings("cinesesc", NOW)}

    assert set(films) == {"Cria Corvos"}  # the 9h session is over
    film = films["Cria Corvos"]
    assert film.showtimes == [datetime(2026, 12, 14, 16, 30), datetime(2026, 12, 15, 20, 0), datetime(2026, 12, 15, 22, 15)]
    assert (film.film_year, film.original_title, film.director) == (1976, "Cría cuervos", "Carlos Saura")
    assert (film.run_start_date, film.run_end_date) == (date(2026, 12, 14), date(2026, 12, 15))
    assert film.source == NEWSLETTER and film.detail_url == "https://cinemaemsp.substack.com/p/x"


def test_each_film_of_a_double_bill_or_shorts_programme_is_its_own(monkeypatch):
    films = _newsletter(monkeypatch).screenings("cinemateca-brasileira", NOW)

    assert [(f.raw_title, f.film_year, f.original_title, f.director) for f in films] == [
        ("Curta Tal", 1968, None, "Fulano"),
        ("Longa Qual", 1933, "Long Which", "Beltrana"),
        ("Um Curta", 1996, None, "Jem Autor"),
    ]


def test_two_directors_are_split_and_a_day_across_new_year_gets_the_right_year(monkeypatch):
    issue = "<h2>SEXTA-FEIRA (01/01)</h2><h2>CCSP</h2>" + _film("Dupla (2026) | 9h", "Brasil, 80’", "Direção: Ana Silva e Bia Souza")
    [film] = _newsletter(monkeypatch, issue=issue, published="Thu, 31 Dec 2026 12:00:00 GMT").screenings("ccsp", datetime(2026, 12, 31, 12))

    assert film.showtimes == [datetime(2027, 1, 1, 9, 0)] and film.director == "Ana Silva, Bia Souza"


def test_a_newsletter_gone_quiet_is_an_error_not_an_empty_programme(monkeypatch, tmp_path):
    monkeypatch.setattr(nl, "RELAYED_FEED", tmp_path / "newsletter.xml")
    nl.RELAYED_FEED.write_text("<rss/>")
    with pytest.raises(NewsletterSilent, match="no newsletter since 14/12; Mac relay running"):
        _newsletter(monkeypatch).screenings("cinesesc", NOW + timedelta(days=9))


def test_the_feed_is_fetched_once_even_when_it_fails(monkeypatch):
    calls = []

    def fail():
        calls.append(1)
        raise httpx.ConnectError("down")

    monkeypatch.setattr(nl, "_fetch_feed", fail)
    newsletter = Newsletter()
    for slug in ("cinesesc", "sesc-pompeia"):
        with pytest.raises(httpx.ConnectError):
            newsletter.screenings(slug)
    assert len(calls) == 1


def test_where_the_feed_is_blocked_the_relayed_copy_is_read(monkeypatch, tmp_path):
    def blocked():
        raise httpx.HTTPStatusError("403", request=httpx.Request("GET", "https://x"), response=httpx.Response(403))

    monkeypatch.setattr(nl, "fetch_live", blocked)
    monkeypatch.setattr(nl, "RELAYED_FEED", tmp_path / "newsletter.xml")
    with pytest.raises(httpx.HTTPStatusError):
        real_fetch_feed()

    (tmp_path / "newsletter.xml").write_text("<rss/>")
    assert real_fetch_feed() == "<rss/>"
    monkeypatch.setattr(nl, "fetch_live", lambda: "live")
    assert real_fetch_feed() == "live"


# --- in the pipeline

CRIA = TMDBResult(tmdb_id=331482, title="Cría cuervos", original_title="Cría cuervos", release_year=1976)


class _FakeNewsletter:
    """`days`: when it lists Cria Corvos at every venue, in days from today; `issue` tells one
    issue's row from the next's."""

    def __init__(self, *days, issue="1"):
        self.days, self.issue = days, issue

    def screenings(self, slug):
        times = [datetime.combine(date.today() + timedelta(days=d), datetime.min.time()).replace(hour=20) for d in self.days]
        return [RawScreening(slug, "Cria Corvos", times, "https://cinemaemsp.substack.com/p/x", times[0].date(), times[-1].date(),
                             film_year=1976, run_id=f"{NEWSLETTER}:{self.issue}", source=NEWSLETTER)] if times else []


class _Site:
    slug, name = "ims-paulista", "IMS Paulista"

    def __init__(self, outcome):
        self.outcome, self.visits = outcome, 0

    def fetch_screenings(self):
        self.visits += 1
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _own_listing(days):
    day = date.today() + timedelta(days=days)
    return [RawScreening("ims-paulista", "CRÍA CUERVOS (cópia nova)", [datetime.combine(day, datetime.min.time()).replace(hour=20)],
                         "https://ims.com.br/x", day, day)]


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "film_bot.sqlite3"
    init_db(path)
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO subscribers (id, whatsapp_number, display_name) VALUES (1, '+5511988887777', 'Thomas')")
    conn.execute("INSERT INTO watchlist_subscriptions (id, subscriber_id, letterboxd_username, is_own) VALUES (1, 1, 'tzornig', 1)")
    conn.execute("INSERT INTO films (id, tmdb_id, canonical_title, year) VALUES (1, 331482, 'Cría cuervos', 1976)")
    conn.execute("INSERT INTO film_details_fetched (film_id) VALUES (1)")
    conn.execute("INSERT INTO watchlist_films (watchlist_subscription_id, film_id) VALUES (1, 1)")
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def run(db_path, monkeypatch):
    """run(scraper, newsletter) -> the digests that pass sent."""
    sent = []
    monkeypatch.setattr(pipeline_module, "resolve_best_match", lambda *a, **kw: CRIA)
    monkeypatch.setattr(pipeline_module, "sync_watchlist", lambda *a, **kw: 0)
    monkeypatch.setattr(pipeline_module.listing_cleaner, "clean", lambda raw: [raw])
    monkeypatch.setattr(pipeline_module, "_digest_template", lambda: "watchlist_alert")
    monkeypatch.setattr(pipeline_module, "send_digest", lambda to, films, headline, **kw: sent.append(films) or f"wamid.{len(sent)}")

    def go(scraper, newsletter, **kwargs):
        monkeypatch.setattr(pipeline_module, "NEWSLETTER_FEED", newsletter)
        if isinstance(scraper, NewsletterVenue):
            scraper.newsletter = newsletter
        monkeypatch.setattr(pipeline_module, "SCRAPERS", [scraper])
        before = len(sent)
        pipeline_module.run_pipeline(db_path=db_path, **kwargs)
        return sent[before:]

    return go


def _health(db_path):
    with get_connection(db_path) as conn:
        return tuple(conn.execute("SELECT consecutive_failures, last_error FROM venue_health").fetchone())


@pytest.mark.parametrize("outcome", [httpx.ConnectError("down"), KeyError("markup"), []])
def test_a_venue_whose_site_fails_is_read_from_the_newsletter_and_still_reported(run, db_path, outcome):
    [digest] = run(_Site(outcome), _FakeNewsletter(1))

    assert digest == "IMS Paulista: *Cria Corvos* - sua lista - amanhã 20h"
    failures, error = _health(db_path)
    assert failures == 1 and error.endswith("; using the newsletter")


def test_the_venues_own_site_comes_first(run, db_path):
    [digest] = run(_Site(_own_listing(3)), _FakeNewsletter(1))

    assert "CRÍA CUERVOS (cópia nova)" in digest
    assert _health(db_path) == (0, None)


def test_a_run_is_told_once_across_issues_and_sources(run):
    cinesesc = NewsletterVenue("cinesesc", "CineSesc", None)
    assert len(run(cinesesc, _FakeNewsletter(0, 1, issue="1"))) == 1
    assert run(cinesesc, _FakeNewsletter(2, 3, issue="2")) == []

    site = _Site(_own_listing(5))
    assert len(run(site, _FakeNewsletter())) == 1
    site.outcome = httpx.ConnectError("down")
    assert run(site, _FakeNewsletter(5)) == []


def test_a_film_back_after_a_while_is_told_again(run):
    cinesesc = NewsletterVenue("cinesesc", "CineSesc", None)
    assert len(run(cinesesc, _FakeNewsletter(0, issue="1"))) == 1
    assert len(run(cinesesc, _FakeNewsletter(15, issue="2"))) == 1


def test_the_later_pass_visits_no_site_and_covers_only_whats_down(run, db_path):
    site = _Site(httpx.ConnectError("down"))
    run(site, _FakeNewsletter())
    assert site.visits == 1

    assert len(run(site, _FakeNewsletter(0, 1), newsletter_only=True)) == 1
    assert site.visits == 1 and _health(db_path)[0] == 1  # a venue's health is the morning's business

    site.outcome = _own_listing(30)
    run(site, _FakeNewsletter())
    assert run(site, _FakeNewsletter(1, issue="9"), newsletter_only=True) == []


def test_sesc_is_never_asked_directly():
    sesc = [s for s in pipeline_module.SCRAPERS if s.slug == "cinesesc" or s.slug.startswith("sesc-")]
    assert len(sesc) == 5 and all(isinstance(s, NewsletterVenue) for s in sesc)
    # Every cinema has a heading to be found under. The Mostra SP is a festival, in many of them.
    assert {s.slug for s in pipeline_module.SCRAPERS} - {"mostra-sp"} == set(nl.HEADINGS.values())
