"""Tests for matching screenings against watchlist films' TMDB titles. The three positive cases
are the live misses that motivated this (2026-09-18)."""

import sqlite3

import pytest

import film_bot.watchlist_match as wm
from film_bot.db import init_db
from film_bot.tmdb import FilmDetails, TMDBError, normalize_title
from film_bot.watchlist_match import WatchlistFilm, ensure_film_details, load_watchlist_films, match_watchlist_film


def _film(film_id, title, year, titles, directors):
    return WatchlistFilm(
        film_id=film_id,
        tmdb_id=film_id * 100,
        canonical_title=title,
        year=year,
        titles={normalize_title(t) for t in titles},
        directors={normalize_title(d) for d in directors},
    )


CHIEN = _film(1, "Un Chien Andalou", 1929, ["Um Cão Andaluz", "Un chien andalou", "An Andalusian Dog"], ["Luis Buñuel"])
LIMITE = _film(2, "Limite", 1931, ["Limite"], ["Mário Peixoto"])
ASCENT = _film(3, "The Ascent", 1977, ["A Ascensão", "Восхождение", "The Ascent"],
               ["Лариса Шепитько", "Larisa Shepitko"])
LEOPARD = _film(4, "The Leopard", 1963, ["O Leopardo", "Il gattopardo", "The Leopard"], ["Luchino Visconti"])
FILMS = [CHIEN, LIMITE, ASCENT, LEOPARD]


def test_matches_a_venue_title_equal_to_tmdbs_pt_br_title():
    assert match_watchlist_film(FILMS, ["Um Cão Andaluz"]) is CHIEN


def test_matches_an_exact_title_with_no_year_or_director():
    assert match_watchlist_film(FILMS, ["Limite"]) is LIMITE


def test_matches_a_misspelled_title_when_the_director_agrees():
    # IMS lists "A Ascenção"; TMDB's pt-BR title is "A Ascensão".
    assert match_watchlist_film(FILMS, ["A Ascenção"], director="Larisa Shepitko") is ASCENT


def test_a_misspelled_title_alone_is_not_enough():
    assert match_watchlist_film(FILMS, ["A Ascenção"]) is None


def test_the_original_title_can_carry_the_match():
    assert match_watchlist_film(FILMS, ["O Gattopardo (Cópia Restaurada)", "Il Gattopardo"]) is LEOPARD


def test_a_year_more_than_one_off_rules_the_film_out():
    # Some other "Limite" (there are several), listed with its own year.
    assert match_watchlist_film(FILMS, ["Limite"], year=2019) is None


def test_a_different_director_rules_the_film_out():
    assert match_watchlist_film(FILMS, ["Limite"], director="Someone Else") is None


def test_an_unrelated_title_does_not_match():
    assert match_watchlist_film(FILMS, ["Programa 1"]) is None
    assert match_watchlist_film(FILMS, ["Homenagem"]) is None


def test_a_very_short_exact_title_needs_corroboration():
    m = _film(5, "M", 1931, ["M", "M - O Vampiro de Dusseldorf"], ["Fritz Lang"])
    assert match_watchlist_film([m], ["M"]) is None
    assert match_watchlist_film([m], ["M"], year=1931) is m


def test_two_films_tying_for_best_is_ambiguous():
    other_limite = _film(6, "Limite (short)", 2012, ["Limite"], ["Another Director"])
    assert match_watchlist_film([LIMITE, other_limite], ["Limite"]) is None
    # ...unless the venue's details pick one out.
    assert match_watchlist_film([LIMITE, other_limite], ["Limite"], year=1931) is LIMITE


@pytest.fixture
def conn(tmp_path):
    path = tmp_path / "db.sqlite3"
    init_db(path)
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    c.execute("INSERT INTO subscribers (id, whatsapp_number, display_name) VALUES (1, '+550', 'T')")
    c.execute("INSERT INTO watchlist_subscriptions (id, subscriber_id, letterboxd_username, is_own) VALUES (1, 1, 't', 1)")
    c.execute("INSERT INTO films (id, tmdb_id, canonical_title, year) VALUES (1, 626, 'Un Chien Andalou', NULL)")
    c.execute("INSERT INTO films (id, tmdb_id, canonical_title, year) VALUES (2, 999, 'Broken', 2000)")
    c.execute("INSERT INTO watchlist_films (watchlist_subscription_id, film_id) VALUES (1, 1), (1, 2)")
    c.commit()
    yield c
    c.close()


def test_ensure_film_details_stores_titles_and_directors_once(conn, monkeypatch):
    monkeypatch.setattr(wm.time, "sleep", lambda _: None)
    calls = []

    def fake_fetch(tmdb_id, client=None):
        calls.append(tmdb_id)
        if tmdb_id == 999:
            raise TMDBError("boom")
        return FilmDetails(titles={"um cao andaluz", "un chien andalou"}, year=1929, directors={"luis bunuel"})

    monkeypatch.setattr(wm, "fetch_film_details", fake_fetch)

    assert ensure_film_details(conn) == 1
    films = {f.canonical_title: f for f in load_watchlist_films(conn)}
    assert films["Un Chien Andalou"].titles >= {"um cao andaluz", "un chien andalou"}
    assert films["Un Chien Andalou"].directors == {"luis bunuel"}
    assert films["Un Chien Andalou"].year == 1929  # filled in from TMDB

    # The failed film is retried next run; the fetched one isn't fetched again.
    ensure_film_details(conn)
    assert calls == [626, 999, 999]
