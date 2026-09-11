"""Tests for watchlist syncing and its resolution cache. Uses an in-memory SQLite DB and
monkeypatches film_bot.letterboxd so no network calls happen."""

import sqlite3

import pytest

import film_bot.sync as sync_module
from film_bot.db import SCHEMA
from film_bot.models import LetterboxdEntry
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
    monkeypatch.setattr(sync_module.letterboxd, "fetch_watchlist", lambda username, **kw: entries)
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
    monkeypatch.setattr(sync_module.letterboxd, "fetch_watchlist", lambda username, **kw: entries)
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
