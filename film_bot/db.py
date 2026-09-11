"""SQLite schema and connection helpers.

One file, no server to run — plenty for the volume this project handles. `films` is a shared
cache keyed by TMDB id: resolving a title to a TMDB id is reusable across every subscriber, so
it's only ever done once per film, not once per watchlist.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from film_bot.config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS subscribers (
    id INTEGER PRIMARY KEY,
    whatsapp_number TEXT NOT NULL UNIQUE,     -- E.164, e.g. +5511999999999
    display_name TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS watchlist_subscriptions (
    id INTEGER PRIMARY KEY,
    subscriber_id INTEGER NOT NULL REFERENCES subscribers(id) ON DELETE CASCADE,
    letterboxd_username TEXT NOT NULL,
    last_synced_at TEXT,
    UNIQUE (subscriber_id, letterboxd_username)
);

CREATE TABLE IF NOT EXISTS films (
    id INTEGER PRIMARY KEY,
    tmdb_id INTEGER NOT NULL UNIQUE,
    canonical_title TEXT NOT NULL,
    year INTEGER
);

-- Caches the outcome of resolving one Letterboxd film-page slug to a TMDB id, so re-syncing a
-- watchlist only pays for *newly added* films, not a live Letterboxd request per film every time.
-- tmdb_id is NULL for slugs Letterboxd doesn't link to a TMDB movie (e.g. a TV mini-series).
CREATE TABLE IF NOT EXISTS letterboxd_resolutions (
    slug TEXT PRIMARY KEY,
    tmdb_id INTEGER,
    resolved_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS watchlist_films (
    watchlist_subscription_id INTEGER NOT NULL REFERENCES watchlist_subscriptions(id) ON DELETE CASCADE,
    film_id INTEGER NOT NULL REFERENCES films(id) ON DELETE CASCADE,
    added_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (watchlist_subscription_id, film_id)
);

CREATE TABLE IF NOT EXISTS venues (
    id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS screenings (
    id INTEGER PRIMARY KEY,
    venue_id INTEGER NOT NULL REFERENCES venues(id) ON DELETE CASCADE,
    film_id INTEGER REFERENCES films(id) ON DELETE SET NULL,
    raw_title TEXT NOT NULL,
    run_start_date TEXT,
    run_end_date TEXT,
    showtimes TEXT,                 -- JSON list of ISO datetimes
    detail_url TEXT,
    first_seen_at TEXT NOT NULL DEFAULT (datetime('now')),
    -- Identifies one distinct "run" of a film at a venue, so re-scraping the same listing
    -- updates it in place instead of creating a duplicate (and re-notifying about it).
    dedup_key TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS notifications_sent (
    subscriber_id INTEGER NOT NULL REFERENCES subscribers(id) ON DELETE CASCADE,
    screening_id INTEGER NOT NULL REFERENCES screenings(id) ON DELETE CASCADE,
    sent_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (subscriber_id, screening_id)
);
"""


def init_db(db_path: Path | None = None) -> None:
    """Create the schema if it doesn't exist yet. Safe to call on every startup."""
    path = db_path or settings.db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript(SCHEMA)


@contextmanager
def get_connection(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    """A connection with foreign keys enabled and dict-like row access, committed on success."""
    path = db_path or settings.db_path
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
