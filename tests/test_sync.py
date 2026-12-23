"""Tests for watchlist syncing and its resolution cache. Uses an in-memory SQLite DB and
monkeypatches film_bot.letterboxd so no network calls happen."""

import sqlite3

import pytest

import film_bot.sync as sync_module
from film_bot.db import SCHEMA
from film_bot.models import LetterboxdEntry, Watchlist
from film_bot.sync import get_watchlist_tmdb_ids, sync_watchlist


@pytest.fixture
def conn():
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON;")
    connection.executescript(SCHEMA)
    connection.execute(
        "INSERT INTO subscribers (id, whatsapp_number, display_name) VALUES (1, '+000000000001', 'Test')"
    )
    connection.execute(
        "INSERT INTO watchlist_subscriptions (id, subscriber_id, letterboxd_username) "
        "VALUES (1, 1, 'testuser')"
    )
    connection.commit()
    return connection


def test_sync_resolves_and_stores_new_films(conn, monkeypatch):
    entries = [
        LetterboxdEntry(slug="little-women-2019", title="Little Women", year=2019),
        LetterboxdEntry(slug="the-serpent-2021", title="The Serpent", year=2021),  # a TV entry
    ]
    monkeypatch.setattr(sync_module.letterboxd, "fetch_watchlist", lambda username, **kw: Watchlist(entries, len(entries)))
    monkeypatch.setattr(
        sync_module.letterboxd,
        "resolve_tmdb_id",
        lambda slug, **kw: {"little-women-2019": 331482, "the-serpent-2021": None}[slug],
    )
    monkeypatch.setattr(sync_module.time, "sleep", lambda _: None)

    newly_resolved = sync_watchlist(conn, watchlist_subscription_id=1, letterboxd_username="testuser")

    assert newly_resolved == 2
    assert get_watchlist_tmdb_ids(conn, 1) == {331482}  # the TV entry has no TMDB movie id

    row = conn.execute("SELECT last_synced_at FROM watchlist_subscriptions WHERE id = 1").fetchone()
    assert row["last_synced_at"] is not None


def test_resync_does_not_refetch_already_resolved_films(conn, monkeypatch):
    entries = [LetterboxdEntry(slug="little-women-2019", title="Little Women", year=2019)]
    monkeypatch.setattr(sync_module.letterboxd, "fetch_watchlist", lambda username, **kw: Watchlist(entries, len(entries)))
    monkeypatch.setattr(sync_module.time, "sleep", lambda _: None)

    call_count = 0

    def resolve(slug, **kw):
        nonlocal call_count
        call_count += 1
        return 331482

    monkeypatch.setattr(sync_module.letterboxd, "resolve_tmdb_id", resolve)

    first = sync_watchlist(conn, watchlist_subscription_id=1, letterboxd_username="testuser")
    second = sync_watchlist(conn, watchlist_subscription_id=1, letterboxd_username="testuser")

    assert first == 1
    assert second == 0  # cache hit - no live Letterboxd request needed
    assert call_count == 1
    assert get_watchlist_tmdb_ids(conn, 1) == {331482}


LITTLE_WOMEN = LetterboxdEntry(slug="little-women-2019", title="Little Women", year=2019)
THE_DEVILS = LetterboxdEntry(slug="the-devils", title="The Devils", year=1971)


@pytest.fixture
def sync(conn, monkeypatch):
    """Syncs subscription 1 (or another) as if Letterboxd returned the given watchlist."""
    monkeypatch.setattr(
        sync_module.letterboxd, "resolve_tmdb_id",
        lambda slug, **kw: {"little-women-2019": 331482, "the-devils": 31767}[slug],
    )
    monkeypatch.setattr(sync_module.time, "sleep", lambda _: None)

    def run(entries, total, subscription_id=1):
        monkeypatch.setattr(
            sync_module.letterboxd, "fetch_watchlist", lambda username, **kw: Watchlist(entries, total)
        )
        sync_watchlist(conn, watchlist_subscription_id=subscription_id, letterboxd_username="testuser")

    return run


def test_a_film_that_left_the_watchlist_is_removed_from_that_watchlist_only(conn, sync):
    conn.execute("INSERT INTO watchlist_subscriptions (id, subscriber_id, letterboxd_username) VALUES (2, 1, 'other')")
    sync([LITTLE_WOMEN, THE_DEVILS], 2, subscription_id=2)
    sync([LITTLE_WOMEN, THE_DEVILS], 2)

    sync([LITTLE_WOMEN], 1)

    assert get_watchlist_tmdb_ids(conn, 1) == {331482}
    assert get_watchlist_tmdb_ids(conn, 2) == {331482, 31767}


@pytest.mark.parametrize("entries, total", [([LITTLE_WOMEN], 2), ([LITTLE_WOMEN], None), ([], None)])
def test_nothing_is_removed_when_the_watchlist_was_not_read_in_full(conn, sync, entries, total):
    sync([LITTLE_WOMEN, THE_DEVILS], 2)

    sync(entries, total)

    assert get_watchlist_tmdb_ids(conn, 1) == {331482, 31767}


def test_the_last_film_leaving_empties_the_watchlist(conn, sync):
    sync([THE_DEVILS], 1)

    sync([], 0)

    assert get_watchlist_tmdb_ids(conn, 1) == set()
