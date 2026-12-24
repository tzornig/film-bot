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
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    -- The secret part of the subscriber's page link (page.py), made on first use.
    page_token TEXT
);

CREATE TABLE IF NOT EXISTS watchlist_subscriptions (
    id INTEGER PRIMARY KEY,
    subscriber_id INTEGER NOT NULL REFERENCES subscribers(id) ON DELETE CASCADE,
    letterboxd_username TEXT NOT NULL,
    -- Whether this is the subscriber's own watchlist vs. one they follow (e.g. a partner's) -
    -- the pipeline needs this to pick screening_alert vs. screening_alert_followed and to know
    -- whose name to credit a match to. See matcher.WatchlistSource.
    is_own INTEGER NOT NULL DEFAULT 0,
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

-- Caches resolve_best_match's answer for one listing's query (title, year, director - as JSON), so
-- a film that stays listed for weeks costs its TMDB searches once, not every run. tmdb_id is NULL
-- when nothing was trustworthy; that's cached too. Rows expire (see pipeline.RESOLUTION_MAX_AGE_DAYS)
-- so resolver fixes and new TMDB entries reach listings already seen.
CREATE TABLE IF NOT EXISTS tmdb_resolutions (
    query TEXT PRIMARY KEY,
    tmdb_id INTEGER,
    title TEXT,
    original_title TEXT,
    release_year INTEGER,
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
    source TEXT,                    -- 'newsletter' or 'mostra' when not read from the venue's own site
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

-- Every WhatsApp message the pipeline sends, keyed by the id Meta hands back (the wamid), so a
-- delivery status arriving later by webhook can be tied to who it went to and what it said.
CREATE TABLE IF NOT EXISTS sent_messages (
    wamid TEXT PRIMARY KEY,
    subscriber_id INTEGER REFERENCES subscribers(id) ON DELETE SET NULL,
    template TEXT NOT NULL,
    summary TEXT NOT NULL,
    sent_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Status updates Meta posts to the webhook (sent, delivered, read, failed), one row per update.
-- A 200 from /messages only means accepted: a drop such as 131049 (the per-person marketing
-- limit) shows up nowhere but here. Not keyed to sent_messages, so manual sends are kept too.
CREATE TABLE IF NOT EXISTS message_statuses (
    id INTEGER PRIMARY KEY,
    wamid TEXT NOT NULL,
    status TEXT NOT NULL,
    recipient TEXT,
    status_at TEXT,                 -- when Meta says it happened, UTC
    error_code INTEGER,
    error_title TEXT,
    error_details TEXT,
    pricing_category TEXT,
    raw TEXT NOT NULL,              -- the status object exactly as Meta sent it
    received_at TEXT NOT NULL DEFAULT (datetime('now')),
    -- Meta retries a webhook it thinks failed, so the same update can arrive twice.
    UNIQUE (wamid, status, status_at)
);

-- Messages subscribers send the bot, as the webhook receives them - who and when, never what they
-- wrote. One opens a 24-hour window in which the bot may send free-form text, which the
-- per-person marketing limit doesn't touch (templates fail 131049 even inside it, 2026-10-17).
CREATE TABLE IF NOT EXISTS inbound_messages (
    message_id TEXT PRIMARY KEY,    -- Meta's id, so a retried webhook isn't counted twice
    from_number TEXT NOT NULL,      -- digits only, as Meta sends it: 5511988887777
    type TEXT,
    sent_at TEXT NOT NULL,          -- when the subscriber sent it, per Meta, UTC
    received_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- What a watchlist film is called and who directed it, per TMDB, so a screening TMDB search
-- couldn't place can still be matched against the (small, known) set of films people actually
-- want to see - see watchlist_match.py. Both hold normalized text (tmdb.normalize_title):
-- titles cover the pt-BR, original, English and BR/PT/US/GB alternative titles; directors cover
-- every name TMDB has for the person ("Larisa Shepitko" as well as "Лариса Шепитько").
CREATE TABLE IF NOT EXISTS film_titles (
    film_id INTEGER NOT NULL REFERENCES films(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    PRIMARY KEY (film_id, title)
);

CREATE TABLE IF NOT EXISTS film_directors (
    film_id INTEGER NOT NULL REFERENCES films(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    PRIMARY KEY (film_id, name)
);

-- Films whose titles/directors above have been fetched, so each is only fetched once ever.
CREATE TABLE IF NOT EXISTS film_details_fetched (
    film_id INTEGER PRIMARY KEY REFERENCES films(id) ON DELETE CASCADE,
    fetched_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- What a subscriber's page shows about a film, per TMDB (film_card.py). Only films on a page get
-- one, each fetched once.
CREATE TABLE IF NOT EXISTS film_cards (
    film_id INTEGER PRIMARY KEY REFERENCES films(id) ON DELETE CASCADE,
    directors TEXT,                 -- as displayed: "Joel Coen, Ethan Coen"
    runtime INTEGER,                -- minutes
    poster_path TEXT,               -- on TMDB's image server: "/abc.jpg"
    fetched_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Whether each venue was read on recent runs, so the operator hears when one stops (health.py).
CREATE TABLE IF NOT EXISTS venue_health (
    venue_slug TEXT PRIMARY KEY,
    venue_name TEXT NOT NULL,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,                -- the latest failure's short reason, e.g. "403 Forbidden"
    last_ok_at TEXT,                -- UTC
    alerted_down INTEGER NOT NULL DEFAULT 0, -- the operator has been told it's down
    alert_wamid TEXT                -- the message that last changed alerted_down
);
"""


def _migrate(conn: sqlite3.Connection) -> None:
    """One-off schema migrations for DBs created before a column existed.

    `CREATE TABLE IF NOT EXISTS` in SCHEMA only covers brand-new DBs, so a column added to an
    existing table needs its own ALTER TABLE here, run once (guarded by checking it's missing).
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(watchlist_subscriptions)")}
    if "is_own" not in columns:
        conn.execute("ALTER TABLE watchlist_subscriptions ADD COLUMN is_own INTEGER NOT NULL DEFAULT 0")
        # Backfill for rows that predate this column: a subscriber's first-ever subscription was
        # always their own watchlist (following someone else's was only added later).
        conn.execute(
            "UPDATE watchlist_subscriptions SET is_own = 1 WHERE id IN "
            "(SELECT MIN(id) FROM watchlist_subscriptions GROUP BY subscriber_id)"
        )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(subscribers)")}
    if "page_token" not in columns:
        conn.execute("ALTER TABLE subscribers ADD COLUMN page_token TEXT")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(venue_health)")}
    if "alert_wamid" not in columns:
        conn.execute("ALTER TABLE venue_health ADD COLUMN alert_wamid TEXT")
        # Alerts sent before this column weren't checked for delivery, and every one had been
        # dropped by Meta (131049): nobody has been told about any venue yet.
        conn.execute("UPDATE venue_health SET alerted_down = 0")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(screenings)")}
    if "source" not in columns:
        conn.execute("ALTER TABLE screenings ADD COLUMN source TEXT")
    # ALTER TABLE can't add a UNIQUE column; an index does the same job (NULLs never collide).
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS subscribers_page_token ON subscribers (page_token)")


def init_db(db_path: Path | None = None) -> None:
    """Create the schema if it doesn't exist yet. Safe to call on every startup."""
    path = db_path or settings.db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript(SCHEMA)
        _migrate(conn)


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
