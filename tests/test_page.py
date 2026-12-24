"""Tests for subscribers' pages (page.py), served by the webhook server at /p/<token>, on a real
temp-file SQLite DB."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from film_bot import film_card, page
from film_bot.db import init_db
from film_bot.film_card import FilmCard
from film_bot.models import Match
from film_bot.webhook import make_server, render_page

TODAY = date(2026, 10, 17)


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "film_bot.sqlite3"
    init_db(path)
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO subscribers (id, whatsapp_number, display_name) VALUES (1, '+5511988887777', 'Thomas')")
    conn.execute("INSERT INTO watchlist_subscriptions (id, subscriber_id, letterboxd_username, is_own) VALUES (1, 1, 'tzornig', 1)")
    conn.execute("INSERT INTO films (id, tmdb_id, canonical_title) VALUES (1, 331482, 'Cría cuervos'), (2, 77, 'Close-up')")
    conn.execute("INSERT INTO watchlist_films (watchlist_subscription_id, film_id) VALUES (1, 1), (1, 2)")
    conn.execute("INSERT INTO venues (id, slug, name) VALUES (1, 'cinesesc', 'CineSesc'), (2, 'ims-paulista', 'IMS Paulista')")
    for id_, venue, film, title, url in (
        (10, 1, 1, "Cria Cuervos", "https://www.sescsp.org.br/programacao/cria-cuervos"),
        (11, 2, 2, "Close-up <restaurado>", "0"),
    ):
        conn.execute(
            "INSERT INTO screenings (id, venue_id, film_id, raw_title, run_start_date, run_end_date, showtimes, "
            "detail_url, dedup_key) VALUES (?, ?, ?, ?, '2026-10-20', '2026-10-20', ?, ?, ?)",
            (id_, venue, film, title, json.dumps(["2026-10-20T19:30:00"]), url, f"key-{id_}"),
        )
    conn.commit()
    conn.close()
    return path


def _match(screening_id, venue, when, tmdb_id=1, title="Cria Cuervos"):
    return Match(
        subscriber_id=1, watchlist_owner_display_name="Thomas", is_own_watchlist=True, screening_id=screening_id,
        tmdb_id=tmdb_id, film_title=title, listing_title=title, venue_name=venue, run_start_date=when.date(),
        run_end_date=when.date(), showtimes=[when], detail_url=None,
    )


def _token(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return page.ensure_token(conn, 1)
    finally:
        conn.close()


def test_a_token_is_made_once_and_kept(db_path):
    token = _token(db_path)

    assert len(token) >= 20
    assert _token(db_path) == token
    assert page.page_url(token) == f"https://filmbot-sp.duckdns.org/p/{token}"


def test_by_default_each_film_heads_its_cinemas_each_linked_to_its_page(db_path):
    body = render_page(db_path, _token(db_path), TODAY)

    assert "<h2><strong>Cria Cuervos</strong> - sua lista</h2>" in body
    assert (
        '<li><a class="venue" href="https://www.sescsp.org.br/programacao/cria-cuervos">CineSesc</a>'
        '<span class="sep"> - </span>ter 20/10 19h30</li>'
    ) in body
    # A junk link ("0", seen from IMS) is left off rather than linked.
    assert '<li><span class="venue">IMS Paulista</span><span class="sep"> - </span>ter 20/10 19h30</li>' in body
    assert '<a href="?por=cinema">cinema</a>' in body


def test_a_film_at_two_cinemas_is_listed_once_soonest_cinema_first():
    runs = [
        _match(screening_id=2, venue="IMS Paulista", when=datetime(2026, 10, 21, 16, 0)),
        _match(screening_id=1, venue="CineSesc", when=datetime(2026, 10, 20, 19, 30)),
        _match(screening_id=3, tmdb_id=2, title="Close-up", venue="CineSesc", when=datetime(2026, 10, 20, 21, 0)),
    ]

    body = page.render("Thomas", runs, TODAY, new={2})

    assert body.count("Cria Cuervos") == 1
    assert body.index("Cria Cuervos") < body.index("Close-up")
    assert body.index(">CineSesc<") < body.index(">IMS Paulista<")
    # New when any of its runs was just sent.
    assert '<h2><strong>Cria Cuervos</strong> - <span class="novo">novo</span> - sua lista</h2>' in body


def test_grouped_by_cinema_each_film_links_to_its_cinemas_page(db_path):
    body = render_page(db_path, _token(db_path), TODAY, group=page.BY_CINEMA)

    assert '<a href="https://www.sescsp.org.br/programacao/cria-cuervos"><strong>Cria Cuervos</strong></a>' in body
    assert "<h2>CineSesc</h2>" in body and "<h2>IMS Paulista</h2>" in body
    assert "sua lista</div>\n<div>ter 20/10 19h30</div>" in body
    # Titles are escaped, and a junk link ("0", seen from IMS) is left off rather than linked.
    assert "<strong>Close-up &lt;restaurado&gt;</strong>" in body
    assert 'href="0"' not in body


def test_a_film_sent_in_the_last_day_is_marked_new(db_path):
    token = _token(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("INSERT INTO notifications_sent (subscriber_id, screening_id) VALUES (1, 10)")
    stale = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("INSERT INTO notifications_sent (subscriber_id, screening_id, sent_at) VALUES (1, 11, ?)", (stale,))
    conn.commit()
    conn.close()

    body = render_page(db_path, token, TODAY)

    [cria] = [line for line in body.splitlines() if "Cria Cuervos" in line]
    [close_up] = [line for line in body.splitlines() if "Close-up" in line]
    assert '<span class="novo">novo</span>' in cria and "novo" not in close_up


def test_an_unknown_or_inactive_token_finds_nothing(db_path):
    token = _token(db_path)
    assert render_page(db_path, "not-a-token", TODAY) is None
    assert render_page(db_path, "", TODAY) is None
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE subscribers SET active = 0")
    conn.commit()
    conn.close()
    assert render_page(db_path, token, TODAY) is None


def test_the_server_serves_the_page_privately_and_404s_a_wrong_token(db_path):
    token = _token(db_path)
    srv = make_server(0, db_path=db_path, on_inbound=lambda _: None)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        ok = httpx.get(f"{base}/p/{token}")
        by_cinema = httpx.get(f"{base}/p/{token}?por=cinema")
        missing = httpx.get(f"{base}/p/wrong")
    finally:
        srv.shutdown()
        srv.server_close()

    assert ok.status_code == 200
    assert ok.headers["content-type"] == "text/html; charset=utf-8"
    assert ok.headers["cache-control"] == "no-store"
    assert ok.headers["referrer-policy"] == "no-referrer"
    assert "Filmes das suas listas em cartaz" in ok.text
    assert by_cinema.status_code == 200
    assert missing.status_code == 404


def test_the_page_drops_a_session_once_it_has_started(db_path):
    token = _token(db_path)

    assert "Cria Cuervos" in render_page(db_path, token, now=datetime(2026, 10, 20, 19, 0))
    assert "Cria Cuervos" not in render_page(db_path, token, now=datetime(2026, 10, 20, 19, 31))


CARD = FilmCard(year=1976, directors="Carlos Saura", runtime=107, poster_url="https://image.tmdb.org/t/p/w185/x.jpg",
                letterboxd_url="https://letterboxd.com/film/cria-cuervos/")
WHEN = datetime(2026, 10, 20, 19, 30)


@pytest.mark.parametrize("group", [page.BY_FILM, page.BY_CINEMA])
def test_each_film_shows_its_poster_and_details(group):
    body = page.render("Thomas", [_match(1, "CineSesc", WHEN)], TODAY, group=group, cards={1: CARD})

    assert '<img class="poster" src="https://image.tmdb.org/t/p/w185/x.jpg"' in body
    assert (
        '<p class="details">1976 · Carlos Saura · 1h47 · <a href="https://letterboxd.com/film/cria-cuervos/">Letterboxd</a></p>'
    ) in body
    assert page.TMDB_NOTICE in body


def test_a_film_with_no_card_yet_is_still_listed():
    body = page.render("Thomas", [_match(1, "CineSesc", WHEN)], TODAY, cards={})

    assert "Cria Cuervos" in body and "<img" not in body and 'class="details"' not in body


def test_the_filter_picks_whose_films_are_shown():
    own = _match(1, "CineSesc", WHEN, tmdb_id=1, title="So Minha")
    both = _match(2, "CineSesc", WHEN, tmdb_id=2, title="Das Duas")
    both.also_on_display_names = ["Giulia"]
    hers = _match(3, "CineSesc", WHEN, tmdb_id=3, title="So Dela")
    hers.is_own_watchlist, hers.watchlist_owner_display_name = False, "Giulia"

    def shown(picked):
        body = page.render("Thomas", [own, both, hers], TODAY, followed=["Giulia"], shown_list=picked)
        return [t for t in ("So Minha", "Das Duas", "So Dela") if t in body], body

    assert shown(page.ALL_LISTS)[0] == ["So Minha", "Das Duas", "So Dela"]
    assert shown(page.OWN_LIST)[0] == ["So Minha", "Das Duas"]
    assert shown("Giulia")[0] == ["Das Duas", "So Dela"]
    # A made-up list shows everything rather than nothing, and is never echoed back.
    films, body = shown("<script>x")
    assert films == ["So Minha", "Das Duas", "So Dela"] and "<script>" not in body
    assert '<option value="todas" selected>As duas listas</option>' in body


def test_the_filter_and_the_grouping_keep_each_other():
    body = page.render("Thomas", [_match(1, "CineSesc", WHEN)], TODAY, group=page.BY_CINEMA, followed=["Giulia"],
                       shown_list=page.OWN_LIST)

    assert '<option value="minha" selected>Só a minha</option><option value="Giulia">Só a de Giulia</option>' in body
    assert '<input type="hidden" name="por" value="cinema">' in body
    assert '<a href="?por=filme&amp;lista=minha">filme</a>' in body


def test_a_picked_list_with_nothing_on_says_so_and_keeps_the_filter():
    body = page.render("Thomas", [_match(1, "CineSesc", WHEN)], TODAY, followed=["Giulia"], shown_list="Giulia")

    assert page.NOTHING_ON_LIST in body and "<select" in body


def test_no_filter_for_someone_who_only_has_their_own_list(db_path):
    assert "<select" not in render_page(db_path, _token(db_path), TODAY)


def test_the_served_page_reads_the_filter_and_the_stored_card(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("INSERT INTO subscribers (id, whatsapp_number, display_name) VALUES (2, '+5511977776666', 'Giulia')")
    conn.execute("INSERT INTO watchlist_subscriptions (id, subscriber_id, letterboxd_username, is_own) VALUES (2, 1, 'giu', 0), (3, 2, 'giu', 1)")
    conn.execute("INSERT INTO film_cards (film_id, directors, runtime, poster_path) VALUES (1, 'Carlos Saura', 107, '/x.jpg')")
    conn.execute("INSERT INTO letterboxd_resolutions (slug, tmdb_id) VALUES ('cria-cuervos', 331482)")
    # The server goes by the real date.
    conn.execute("UPDATE screenings SET run_start_date = '2099-10-20', run_end_date = '2099-10-20', "
                 "showtimes = '[\"2099-10-20T19:30:00\"]'")
    conn.commit()
    conn.close()
    token = _token(db_path)
    srv = make_server(0, db_path=db_path, on_inbound=lambda _: None)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}/p/{token}"
    try:
        everything = httpx.get(base).text
        hers = httpx.get(base, params={"lista": "Giulia"}).text
    finally:
        srv.shutdown()
        srv.server_close()

    assert "Carlos Saura · 1h47" in everything and "https://letterboxd.com/film/cria-cuervos/" in everything
    assert "/w185/x.jpg" in everything
    assert "Cria Cuervos" not in hers and '<option value="Giulia" selected>' in hers


def test_cards_are_fetched_once_for_watchlist_films_now_showing(db_path, monkeypatch):
    from film_bot.db import get_connection
    from film_bot.tmdb import TMDBCard, TMDBError

    asked = []

    def fetch(tmdb_id, client=None):
        asked.append(tmdb_id)
        if tmdb_id == 77 and asked.count(77) == 1:
            raise TMDBError("timed out")
        return TMDBCard("Carlos Saura", 107, "/x.jpg")

    monkeypatch.setattr(film_card, "fetch_film_card", fetch)
    with get_connection(db_path) as conn:
        conn.execute("INSERT INTO films (id, tmdb_id, canonical_title) VALUES (3, 5, 'On no list')")
        conn.execute("INSERT INTO screenings (id, venue_id, film_id, raw_title, run_start_date, dedup_key) "
                     "VALUES (12, 1, 3, 'On no list', '2026-10-20', 'k')")
        assert film_card.ensure_cards(conn, date(2026, 11, 1)) == 0  # nothing showing any more
        assert film_card.ensure_cards(conn, TODAY) == 1
        assert film_card.ensure_cards(conn, TODAY) == 1  # the one that failed
        assert film_card.ensure_cards(conn, TODAY) == 0
    assert sorted(asked) == [77, 77, 331482]


def test_a_session_from_the_newsletter_says_so_and_sescs_own_programme_is_linked():
    match = _match(1, "CineSesc", WHEN)
    match.detail_url = "https://cinemaemsp.substack.com/p/programacao"

    for group in (page.BY_FILM, page.BY_CINEMA):
        body = page.render("Thomas", [match], TODAY, group=group)
        assert "ter 20/10 19h30 (via Cinema em SP)" in body
        assert 'href="https://www.sescsp.org.br/programacao/?id=52&amp;unidade=CineSesc"' in body
    # The link to the programme matters most when nothing is on.
    assert "unidade=CineSesc" in page.render("Thomas", [], TODAY)


def test_a_session_from_the_mostras_programme_says_so():
    match = _match(1, "MIS", WHEN)
    match.detail_url = "https://mostra.org/filmes/24-frames"

    for group in (page.BY_FILM, page.BY_CINEMA):
        assert "ter 20/10 19h30 (Mostra SP)" in page.render("Thomas", [match], TODAY, group=group)
