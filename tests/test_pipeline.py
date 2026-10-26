"""Tests for the pipeline orchestration. Uses a real (temp-file) SQLite DB so init_db and
get_connection behave exactly as in production, with the scraper, TMDB, and WhatsApp calls
monkeypatched so no network is touched."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta, timezone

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
def digest_not_approved(monkeypatch):
    """The template-status checks call Meta; by default no digest template is approved, so the
    per-film alerts go out. The digest tests flip these."""
    monkeypatch.setattr(pipeline_module, "template_status", lambda name: "PENDING")
    monkeypatch.setattr(pipeline_module, "template_review", lambda name: None)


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


def _summary(start, end, *showtimes):
    return pipeline_module._format_date_summary(start, end, list(showtimes))


def test_a_single_session_gives_weekday_date_and_time():
    # Un Chien Andalou at CineSesc, from the 2026-09-18 dry-run.
    assert _summary(date(2026, 9, 20), date(2026, 9, 20), datetime(2026, 9, 20, 16, 0)) == "dom, 20/09, às 16h"


def test_several_sessions_in_one_day_list_every_time():
    assert _summary(
        date(2026, 9, 19), date(2026, 9, 19), datetime(2026, 9, 19, 16, 15), datetime(2026, 9, 19, 18, 30)
    ) == "sáb, 19/09, às 16h15 e 18h30"


def test_a_few_days_list_each_day_instead_of_a_misleading_range():
    # Dr. Strangelove at CinUSP Paulo Emílio: two sessions, not a daily run from 21/09 to 02/10.
    assert _summary(
        date(2026, 9, 21), date(2026, 10, 2), datetime(2026, 9, 21, 16, 0), datetime(2026, 10, 2, 19, 0)
    ) == "seg, 21/09, às 16h; sex, 02/10, às 19h"


def test_a_long_run_is_a_range_with_weekdays():
    # O Convite at CineSala: sessions on six days.
    sessions = [datetime(2026, 9, d, 18, 40) for d in range(18, 24)]
    assert _summary(date(2026, 9, 18), date(2026, 9, 23), *sessions) == "de sex, 18/09 a qua, 23/09"


def test_a_run_whose_sessions_arent_all_known_stays_a_range():
    # CineSesc only gives a run's first session.
    assert _summary(date(2026, 9, 16), date(2026, 9, 19), datetime(2026, 9, 16, 18, 0)) == "de qua, 16/09 a sáb, 19/09"


def test_a_midnight_time_is_a_date_without_a_time():
    # Sesc Digital's online listings start at 0h00.
    assert _summary(date(2026, 9, 11), date(2026, 9, 11), datetime(2026, 9, 11, 0, 0)) == "sex, 11/09"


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


def _counting_resolve(monkeypatch, calls: list[str], fail: set[str] = frozenset()):
    def resolve(title, year=None, director=None, client=None):
        calls.append(title)
        if title in fail:
            raise TMDBError("TMDB request failed (ReadTimeout)")
        if title == "Unknown Film":
            return None
        return TMDBResult(tmdb_id=331482, title="Cría cuervos...", original_title="Cría cuervos...", release_year=1976)

    monkeypatch.setattr(pipeline_module, "resolve_best_match", resolve)


def test_a_later_run_reuses_stored_tmdb_resolutions_hits_and_misses(db_path, monkeypatch):
    _seed_subscriber(db_path, own_tmdb_ids=[331482])
    screenings = [_screening(), _screening(title="Unknown Film", start=date(2026, 9, 21))]
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper(screenings)])
    monkeypatch.setattr(pipeline_module, "send_screening_alert", lambda *a, **kw: "wamid.1")
    calls = []
    _counting_resolve(monkeypatch, calls)

    pipeline_module.run_pipeline(db_path=db_path)
    assert sorted(calls) == ["Cría cuervos", "Unknown Film"]

    calls.clear()
    conn = sqlite3.connect(db_path)
    conn.execute("DELETE FROM notifications_sent")  # so the stored hit must still produce a match
    conn.commit()
    conn.close()
    result = pipeline_module.run_pipeline(dry_run=True, db_path=db_path)

    assert calls == []
    assert result.matches_found == 1


def test_an_expired_tmdb_resolution_is_looked_up_again(db_path, monkeypatch):
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper([_screening()])])
    calls = []
    _counting_resolve(monkeypatch, calls)
    pipeline_module.run_pipeline(dry_run=True, db_path=db_path)

    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE tmdb_resolutions SET resolved_at = datetime('now', ?)",
        (f"-{pipeline_module.RESOLUTION_MAX_AGE_DAYS + 1} days",),
    )
    conn.commit()
    conn.close()
    pipeline_module.run_pipeline(dry_run=True, db_path=db_path)

    assert calls == ["Cría cuervos", "Cría cuervos"]


def test_a_failed_tmdb_lookup_is_not_stored(db_path, monkeypatch):
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper([_screening(title="Timeout Film")])])
    calls = []
    _counting_resolve(monkeypatch, calls, fail={"Timeout Film"})

    pipeline_module.run_pipeline(dry_run=True, db_path=db_path)
    pipeline_module.run_pipeline(dry_run=True, db_path=db_path)

    assert calls == ["Timeout Film", "Timeout Film"]


def test_once_the_digest_is_approved_each_subscriber_gets_one_message_for_every_match(
    db_path, fake_resolve, monkeypatch
):
    thomas = _seed_subscriber(db_path, own_tmdb_ids=[331482])
    _add_followed_watchlist(db_path, thomas, "giulia_lb", tmdb_ids=[331482])
    screenings = [_screening(start=date(2026, 9, 20)), _screening(start=date(2026, 9, 27))]
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper(screenings)])
    monkeypatch.setattr(pipeline_module, "template_status", lambda name: "APPROVED")
    digests = []
    monkeypatch.setattr(pipeline_module, "send_digest", lambda *a, **kw: digests.append(a) or "wamid.d")
    alerts = []
    monkeypatch.setattr(pipeline_module, "send_screening_alert", lambda *a, **kw: alerts.append(a) or "wamid.1")
    monkeypatch.setattr(pipeline_module, "send_followed_screening_alert", lambda *a, **kw: alerts.append(a) or "wamid.2")

    first = pipeline_module.run_pipeline(db_path=db_path)
    second = pipeline_module.run_pipeline(db_path=db_path)

    assert first.notifications_sent == 1
    assert len(digests) == 1 and alerts == []
    to, film_list, headline = digests[0]
    assert to == "+5511999999999"
    assert "Cría cuervos" in film_list
    assert headline == "1 filme em 1 cinema"
    # Both screenings are recorded, so the second run has nothing left to send.
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM notifications_sent").fetchone()[0] == 2
    # The wamid is kept so the webhook's delivery status can be tied back to this send.
    assert conn.execute("SELECT wamid, subscriber_id, template FROM sent_messages").fetchall() == [
        ("wamid.d", thomas, "screening_digest")
    ]
    conn.close()
    assert second.notifications_sent == 0 and len(digests) == 1


def test_a_failed_digest_is_not_recorded_so_the_next_run_retries_it(db_path, fake_resolve, monkeypatch):
    _seed_subscriber(db_path, own_tmdb_ids=[331482])
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper([_screening()])])
    monkeypatch.setattr(pipeline_module, "template_status", lambda name: "APPROVED")

    def failing_send(*a, **kw):
        raise NotifierError("boom")

    monkeypatch.setattr(pipeline_module, "send_digest", failing_send)

    result = pipeline_module.run_pipeline(db_path=db_path)

    assert result.notifications_sent == 0
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM notifications_sent").fetchone()[0] == 0
    conn.close()


def _seed_inbound(db_path, sent_at, from_number="5511999999999", type_="text", message_id="wamid.in1"):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO inbound_messages (message_id, from_number, type, sent_at) VALUES (?, ?, ?, ?)",
        (message_id, from_number, type_, sent_at.strftime("%Y-%m-%d %H:%M:%S")),
    )
    conn.commit()
    conn.close()


def _capture_sends(monkeypatch):
    sent = {"text": [], "digest": [], "alert": [], "url": [], "token": []}
    monkeypatch.setattr(
        pipeline_module,
        "send_page_text",
        lambda to, body, url: sent["url"].append(url) or sent["text"].append((to, body)) or "wamid.t",
    )

    def digest(*a, template, page_token=None, **kw):
        sent["token"].append(page_token)
        sent["digest"].append((template, *a))
        return "wamid.d"

    monkeypatch.setattr(pipeline_module, "send_digest", digest)
    monkeypatch.setattr(pipeline_module, "send_screening_alert", lambda *a, **kw: sent["alert"].append(a) or "wamid.1")
    return sent


def test_the_utility_digest_template_is_used_once_meta_approves_it_as_utility(db_path, fake_resolve, monkeypatch):
    _seed_subscriber(db_path, own_tmdb_ids=[331482])
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper([_screening()])])
    monkeypatch.setattr(pipeline_module, "template_review", lambda name: ("APPROVED", "UTILITY"))
    monkeypatch.setattr(pipeline_module, "template_status", lambda name: "APPROVED")
    sent = _capture_sends(monkeypatch)

    pipeline_module.run_pipeline(db_path=db_path)

    assert [d[0] for d in sent["digest"]] == ["watchlist_alert_page"]
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT template FROM sent_messages").fetchall() == [("watchlist_alert_page",)]
    # The button's URL ends in the subscriber's page token.
    assert sent["token"] == [conn.execute("SELECT page_token FROM subscribers").fetchone()[0]]
    conn.close()


def test_until_the_page_template_is_approved_as_utility_watchlist_alert_carries_on(
    db_path, fake_resolve, monkeypatch
):
    _seed_subscriber(db_path, own_tmdb_ids=[331482])
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper([_screening()])])
    reviews = {"watchlist_alert_page": ("APPROVED", "MARKETING"), "watchlist_alert": ("APPROVED", "UTILITY")}
    monkeypatch.setattr(pipeline_module, "template_review", reviews.get)
    sent = _capture_sends(monkeypatch)

    pipeline_module.run_pipeline(db_path=db_path)

    assert [d[0] for d in sent["digest"]] == ["watchlist_alert"] and sent["token"] == [None]


def test_a_utility_template_meta_relabelled_marketing_is_not_used(db_path, fake_resolve, monkeypatch):
    _seed_subscriber(db_path, own_tmdb_ids=[331482])
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper([_screening()])])
    monkeypatch.setattr(pipeline_module, "template_review", lambda name: ("APPROVED", "MARKETING"))
    monkeypatch.setattr(pipeline_module, "template_status", lambda name: "APPROVED")
    sent = _capture_sends(monkeypatch)

    pipeline_module.run_pipeline(db_path=db_path)

    assert [d[0] for d in sent["digest"]] == ["screening_digest"]


def test_inside_the_window_the_digest_goes_out_as_text_not_a_template(db_path, fake_resolve, monkeypatch):
    thomas = _seed_subscriber(db_path, own_tmdb_ids=[331482])
    _seed_inbound(db_path, datetime.now(timezone.utc) - timedelta(hours=5))
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper([_screening()])])
    monkeypatch.setattr(pipeline_module, "template_status", lambda name: "APPROVED")
    sent = _capture_sends(monkeypatch)

    result = pipeline_module.run_pipeline(db_path=db_path)

    assert result.notifications_sent == 1
    assert sent["digest"] == [] and sent["alert"] == []
    [(to, body)] = sent["text"]
    assert to == "+5511999999999"
    assert sent["url"][0].startswith("https://filmbot-sp.duckdns.org/p/")
    assert body.startswith("Novos filmes das suas listas em cartaz (1 filme em 1 cinema):")
    assert "*Fake Venue*\n• *Cría cuervos*" in body
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT wamid, subscriber_id, template FROM sent_messages").fetchall() == [
        ("wamid.t", thomas, "text:digest")
    ]
    assert conn.execute("SELECT COUNT(*) FROM notifications_sent").fetchone()[0] == 1
    conn.close()


@pytest.mark.parametrize(
    "hours_ago, type_",
    [(23.5, "text"), (2, "reaction")],
    ids=["too-close-to-the-24h-edge", "a-reaction-does-not-open-it"],
)
def test_outside_the_window_the_template_is_used(db_path, fake_resolve, monkeypatch, hours_ago, type_):
    _seed_subscriber(db_path, own_tmdb_ids=[331482])
    _seed_inbound(db_path, datetime.now(timezone.utc) - timedelta(hours=hours_ago), type_=type_)
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper([_screening()])])
    monkeypatch.setattr(pipeline_module, "template_status", lambda name: "APPROVED")
    sent = _capture_sends(monkeypatch)

    pipeline_module.run_pipeline(db_path=db_path)

    assert sent["text"] == [] and len(sent["digest"]) == 1


def test_a_screening_a_reply_already_listed_mid_run_is_not_sent_again(db_path, fake_resolve, monkeypatch):
    thomas = _seed_subscriber(db_path, own_tmdb_ids=[331482])
    monkeypatch.setattr(pipeline_module, "SCRAPERS", [_FakeScraper([_screening()])])
    sent = _capture_sends(monkeypatch)
    real_find = pipeline_module.find_new_matches

    def find_then_reply_lands(*args):
        matches = real_find(*args)
        conn = sqlite3.connect(db_path)
        conn.execute("INSERT INTO notifications_sent (subscriber_id, screening_id) VALUES (?, ?)",
                     (thomas, matches[0].screening_id))
        conn.commit()
        conn.close()
        return matches

    monkeypatch.setattr(pipeline_module, "find_new_matches", find_then_reply_lands)

    result = pipeline_module.run_pipeline(db_path=db_path)

    assert result.notifications_sent == 0 and sent["alert"] == []
