"""Tests for the pipeline orchestration. Uses a real (temp-file) SQLite DB so init_db and
get_connection behave exactly as in production, with the scraper, TMDB, and WhatsApp calls
monkeypatched so no network is touched."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime

import httpx
import pytest

import film_bot.pipeline as pipeline_module
from film_bot.db import init_db
from film_bot.models import RawScreening
from film_bot.notifier import NotifierError
from film_bot.tmdb import TMDBError, TMDBResult


class _FakeScraper:
    slug = "fake-venue"
    name = "Fake Venue"

    def __init__(self, screenings):
        self._screenings = screenings

    def fetch_screenings(self):
        return self._screenings


def _screening(title="Cría cuervos", start=date(2026, 9, 20)):
    return RawScreening(
        venue_slug="fake-venue",
        raw_title=title,
        showtimes=[datetime(2026, 9, 20, 20, 0)],
        detail_url="https://example.org/film",
        run_start_date=start,
        run_end_date=start,
    )


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "film_bot.sqlite3"
    init_db(path)
    return path


@pytest.fixture(autouse=True)
def no_live_listing_cleaner(monkeypatch):
    """The cleaner calls Gemini; by default every listing passes through as printed."""
    monkeypatch.setattr(pipeline_module.listing_cleaner, "clean", lambda raw: [raw])


@pytest.fixture(autouse=True)
def no_live_film_details(monkeypatch):
    """Watchlist film details come from TMDB; tests that need them stub the fetch themselves."""
    monkeypatch.setattr(
        "film_bot.watchlist_match.fetch_film_details",
        lambda tmdb_id, client=None: (_ for _ in ()).throw(TMDBError("no network in tests")),
    )


def _seed_subscriber(db_path, whatsapp_number="+5511999999999", display_name="Thomas", own_tmdb_ids=()):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO subscribers (whatsapp_number, display_name) VALUES (?, ?)", (whatsapp_number, display_name)
    )
    subscriber_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO watchlist_subscriptions (subscriber_id, letterboxd_username, is_own) VALUES (?, ?, 1)",
        (subscriber_id, display_name.lower()),
    )
    watchlist_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    for tmdb_id in own_tmdb_ids:
        conn.execute("INSERT INTO films (tmdb_id, canonical_title) VALUES (?, ?) ON CONFLICT DO NOTHING", (tmdb_id, "Some Film"))
        film_id = conn.execute("SELECT id FROM films WHERE tmdb_id = ?", (tmdb_id,)).fetchone()[0]
        conn.execute(
            "INSERT INTO watchlist_films (watchlist_subscription_id, film_id) VALUES (?, ?)",
            (watchlist_id, film_id),
        )
    conn.commit()
    conn.close()
    return subscriber_id


def _add_followed_watchlist(db_path, subscriber_id, followed_username, tmdb_ids):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO watchlist_subscriptions (subscriber_id, letterboxd_username, is_own) VALUES (?, ?, 0)",
        (subscriber_id, followed_username),
    )
    watchlist_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    for tmdb_id in tmdb_ids:
        conn.execute("INSERT INTO films (tmdb_id, canonical_title) VALUES (?, ?) ON CONFLICT DO NOTHING", (tmdb_id, "Some Film"))
        film_id = conn.execute("SELECT id FROM films WHERE tmdb_id = ?", (tmdb_id,)).fetchone()[0]
        conn.execute(
            "INSERT INTO watchlist_films (watchlist_subscription_id, film_id) VALUES (?, ?)",
            (watchlist_id, film_id),
        )
    conn.commit()
    conn.close()


@pytest.fixture(autouse=True)
def no_op_sync(monkeypatch):
    # Watchlist contents are seeded directly into `films`/`watchlist_films` above - syncing
    # against real Letterboxd is sync.py's job and is already covered by test_sync.py.
    monkeypatch.setattr(pipeline_module, "sync_watchlist", lambda conn, *a, **kw: 0)


@pytest.fixture
def fake_resolve(monkeypatch):
    def resolve(title, year=None, director=None, client=None):
        return TMDBResult(tmdb_id=331482, title=title, original_title=title, release_year=2026)

    monkeypatch.setattr(pipeline_module, "resolve_best_match", resolve)


def test_full_run_sends_and_records_a_match_on_own_watchlist(db_path, fake_resolve, monkeypatch):
    subscriber_id = _seed_subscriber(db_path, own_tmdb_ids=[331482])
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper([_screening()])])
    sent = []
    monkeypatch.setattr(
        pipeline_module, "send_screening_alert", lambda *a, **kw: sent.append(a) or "wamid.1"
    )

    result = pipeline_module.run_pipeline(db_path=db_path)

    assert result.matches_found == 1
    assert result.notifications_sent == 1
    assert len(sent) == 1
    assert sent[0][0] == "+5511999999999"  # to_whatsapp_number

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    notified = conn.execute("SELECT * FROM notifications_sent").fetchall()
    assert len(notified) == 1
    assert notified[0]["subscriber_id"] == subscriber_id
    conn.close()


def test_second_run_does_not_re_notify_the_same_screening(db_path, fake_resolve, monkeypatch):
    _seed_subscriber(db_path, own_tmdb_ids=[331482])
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper([_screening()])])
    sent = []
    monkeypatch.setattr(pipeline_module, "send_screening_alert", lambda *a, **kw: sent.append(a) or "wamid.1")

    first = pipeline_module.run_pipeline(db_path=db_path)
    second = pipeline_module.run_pipeline(db_path=db_path)

    assert first.notifications_sent == 1
    assert second.notifications_sent == 0
    assert len(sent) == 1


def test_match_on_a_followed_watchlist_uses_the_followed_template(db_path, fake_resolve, monkeypatch):
    subscriber_id = _seed_subscriber(db_path, display_name="Thomas", own_tmdb_ids=[])
    _add_followed_watchlist(db_path, subscriber_id, "giulia_lb", tmdb_ids=[331482])
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper([_screening()])])
    followed_calls = []
    monkeypatch.setattr(pipeline_module, "send_screening_alert", lambda *a, **kw: "wamid.own")
    monkeypatch.setattr(
        pipeline_module,
        "send_followed_screening_alert",
        lambda *a, **kw: followed_calls.append(a) or "wamid.followed",
    )

    result = pipeline_module.run_pipeline(db_path=db_path)

    assert result.notifications_sent == 1
    assert len(followed_calls) == 1


def test_dry_run_does_not_send_or_record(db_path, fake_resolve, monkeypatch):
    _seed_subscriber(db_path, own_tmdb_ids=[331482])
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper([_screening()])])
    monkeypatch.setattr(
        pipeline_module, "send_screening_alert", lambda *a, **kw: pytest.fail("must not send in dry-run")
    )

    result = pipeline_module.run_pipeline(dry_run=True, db_path=db_path)

    assert result.matches_found == 1
    assert result.notifications_sent == 0
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM notifications_sent").fetchone()[0] == 0
    conn.close()


def test_a_failed_send_is_not_recorded_as_notified(db_path, fake_resolve, monkeypatch):
    _seed_subscriber(db_path, own_tmdb_ids=[331482])
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper([_screening()])])

    def failing_send(*a, **kw):
        raise NotifierError("WhatsApp is down")

    monkeypatch.setattr(pipeline_module, "send_screening_alert", failing_send)

    result = pipeline_module.run_pipeline(db_path=db_path)

    assert result.notifications_sent == 0
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM notifications_sent").fetchone()[0] == 0
    conn.close()


def test_a_scraper_that_raises_does_not_crash_the_run(db_path, monkeypatch):
    class _BrokenScraper(_FakeScraper):
        def fetch_screenings(self):
            import httpx

            raise httpx.ConnectError("boom")

    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_BrokenScraper([])])

    result = pipeline_module.run_pipeline(db_path=db_path)

    assert result.screenings_seen == 0
    assert result.matches_found == 0


def test_format_date_summary_uses_brazilian_dd_mm_style():
    assert pipeline_module._format_date_summary(date(2026, 9, 17), date(2026, 9, 17)) == "17/09"
    assert pipeline_module._format_date_summary(date(2026, 9, 11), date(2026, 11, 11)) == "11/09 a 11/11"


def test_two_screenings_of_the_same_film_at_the_same_venue_send_one_combined_message(
    db_path, fake_resolve, monkeypatch
):
    _seed_subscriber(db_path, own_tmdb_ids=[331482])
    screenings = [
        _screening(title="Cría cuervos", start=date(2026, 9, 17)),
        _screening(title="Cría cuervos", start=date(2026, 9, 19)),
    ]
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper(screenings)])
    sent = []
    monkeypatch.setattr(pipeline_module, "send_screening_alert", lambda *a, **kw: sent.append(a) or "wamid.1")

    result = pipeline_module.run_pipeline(db_path=db_path)

    assert result.notifications_sent == 1  # one WhatsApp message, not two near-duplicates
    assert len(sent) == 1
    date_summary = sent[0][3]  # (to, film_title, venue_name, date_summary, link)
    assert "17/09" in date_summary
    assert "19/09" in date_summary

    conn = sqlite3.connect(db_path)
    # Both underlying screenings must still be recorded, or the second would look "unnotified"
    # and re-fire as its own message on the next run.
    assert conn.execute("SELECT COUNT(*) FROM notifications_sent").fetchone()[0] == 2
    conn.close()


def test_no_match_when_film_is_not_on_any_watchlist(db_path, fake_resolve, monkeypatch):
    _seed_subscriber(db_path, own_tmdb_ids=[999999])  # a different film
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper([_screening()])])

    result = pipeline_module.run_pipeline(db_path=db_path)

    assert result.matches_found == 0
    assert result.notifications_sent == 0


def test_a_tmdb_timeout_on_one_title_still_notifies_about_the_others(db_path, monkeypatch):
    """The 2026-09-17 failure: a single TMDB read timeout propagated out of resolution and killed
    the whole run, so nobody got any message at all - including for films already resolved."""
    _seed_subscriber(db_path, own_tmdb_ids=[331482])
    screenings = [
        _screening(title="Timeout Film", start=date(2026, 9, 20)),
        _screening(title="Cría cuervos", start=date(2026, 9, 21)),
    ]
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper(screenings)])

    def flaky_resolve(title, year=None, director=None, client=None):
        if title == "Timeout Film":
            raise TMDBError("TMDB request failed (ReadTimeout): The read operation timed out")
        return TMDBResult(tmdb_id=331482, title=title, original_title=title, release_year=2026)

    monkeypatch.setattr(pipeline_module, "resolve_best_match", flaky_resolve)
    sent = []
    monkeypatch.setattr(pipeline_module, "send_screening_alert", lambda *a, **kw: sent.append(a) or "wamid.1")

    result = pipeline_module.run_pipeline(db_path=db_path)

    assert result.screenings_seen == 2
    assert result.notifications_sent == 1  # the resolvable film's alert still goes out
    assert len(sent) == 1


def test_one_broken_scraper_does_not_block_another_venues_notifications(db_path, fake_resolve, monkeypatch):
    class _ExplodingScraper(_FakeScraper):
        slug = "exploding-venue"

        def fetch_screenings(self):
            raise ValueError("the venue changed its markup")

    monkeypatch.setattr(
        pipeline_module, "SCRAPERS", [_ExplodingScraper([]), _FakeScraper([_screening()])]
    )
    _seed_subscriber(db_path, own_tmdb_ids=[331482])
    sent = []
    monkeypatch.setattr(pipeline_module, "send_screening_alert", lambda *a, **kw: sent.append(a) or "wamid.1")

    result = pipeline_module.run_pipeline(db_path=db_path)

    assert result.notifications_sent == 1
    assert len(sent) == 1


def test_a_failed_watchlist_sync_falls_back_to_the_stored_copy(db_path, fake_resolve, monkeypatch):
    """A Letterboxd outage must not abort the run: the last synced watchlist is still in the DB."""
    _seed_subscriber(db_path, own_tmdb_ids=[331482])
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper([_screening()])])

    def failing_sync(conn, *a, **kw):
        raise httpx.ReadTimeout("letterboxd is slow")

    monkeypatch.setattr(pipeline_module, "sync_watchlist", failing_sync)
    sent = []
    monkeypatch.setattr(pipeline_module, "send_screening_alert", lambda *a, **kw: sent.append(a) or "wamid.1")

    result = pipeline_module.run_pipeline(db_path=db_path)

    assert result.notifications_sent == 1


def test_a_screening_search_cannot_place_is_matched_via_the_watchlist_films_tmdb_titles(db_path, monkeypatch):
    """The live 2026-09-18 miss: CineSesc's "Um Cão Andaluz" didn't resolve by search, but it's
    TMDB's own pt-BR title for Un Chien Andalou, which is on the subscriber's watchlist."""
    import film_bot.watchlist_match as wm
    from film_bot.tmdb import FilmDetails

    _seed_subscriber(db_path, own_tmdb_ids=[626])
    monkeypatch.setattr(pipeline_module, "resolve_best_match", lambda *a, **kw: None)
    monkeypatch.setattr(wm.time, "sleep", lambda _: None)
    monkeypatch.setattr(
        wm, "fetch_film_details",
        lambda tmdb_id, client=None: FilmDetails(
            titles={"um cao andaluz", "un chien andalou"}, year=1929, directors={"luis bunuel"}
        ),
    )
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper([_screening(title="Um Cão Andaluz")])])
    sent = []
    monkeypatch.setattr(pipeline_module, "send_screening_alert", lambda *a, **kw: sent.append(a) or "wamid.1")

    result = pipeline_module.run_pipeline(db_path=db_path)

    assert result.matches_found == 1
    assert len(sent) == 1
    conn = sqlite3.connect(db_path)
    film_id = conn.execute("SELECT film_id FROM screenings").fetchone()[0]
    assert conn.execute("SELECT tmdb_id FROM films WHERE id = ?", (film_id,)).fetchone()[0] == 626
    conn.close()


def test_the_cleaned_title_is_searched_while_the_screening_keeps_its_printed_title(db_path, monkeypatch):
    import dataclasses

    _seed_subscriber(db_path, own_tmdb_ids=[94196])
    monkeypatch.setattr(
        pipeline_module.listing_cleaner, "clean", lambda raw: [dataclasses.replace(raw, search_title="Zarafa")]
    )
    searched = []

    def resolve(title, year=None, director=None, client=None):
        searched.append(title)
        return TMDBResult(tmdb_id=94196, title="Zarafa", original_title="Zarafa", release_year=2012)

    monkeypatch.setattr(pipeline_module, "resolve_best_match", resolve)
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper([_screening(title="Cineclubinho: Zarafa")])])
    monkeypatch.setattr(pipeline_module, "send_screening_alert", lambda *a, **kw: "wamid.1")

    result = pipeline_module.run_pipeline(db_path=db_path)

    assert searched == ["Zarafa"]
    assert result.notifications_sent == 1
    conn = sqlite3.connect(db_path)
    # The row (and so the "already notified" record) is still keyed by the listing as printed.
    assert conn.execute("SELECT raw_title FROM screenings").fetchone()[0] == "Cineclubinho: Zarafa"
    conn.close()


def test_the_original_title_hint_is_only_tried_after_everything_else_fails(db_path, monkeypatch):
    import dataclasses

    _seed_subscriber(db_path, own_tmdb_ids=[93669])
    monkeypatch.setattr(
        pipeline_module.listing_cleaner,
        "clean",
        lambda raw: [dataclasses.replace(raw, search_title=raw.raw_title, original_title_hint="Les Rendez-vous d'Anna")],
    )
    searched = []

    def resolve(title, year=None, director=None, client=None):
        searched.append(title)
        if title == "Les Rendez-vous d'Anna":
            return TMDBResult(tmdb_id=93669, title=title, original_title=title, release_year=1978)
        return None

    monkeypatch.setattr(pipeline_module, "resolve_best_match", resolve)
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper([_screening(title="Os Encontros de Anna")])])
    sent = []
    monkeypatch.setattr(pipeline_module, "send_screening_alert", lambda *a, **kw: sent.append(a) or "wamid.1")

    result = pipeline_module.run_pipeline(db_path=db_path)

    assert searched == ["Os Encontros de Anna", "Les Rendez-vous d'Anna"]
    assert result.matches_found == 1
    assert len(sent) == 1
