"""Syncing subscribers' Letterboxd watchlists into the local DB.

Each film is resolved to a TMDB id at most once ever, no matter how many subscribers have it on
their watchlist: `letterboxd_resolutions` caches slug -> tmdb_id (including the "no TMDB movie"
outcome for TV entries), so re-syncing an existing watchlist only pays the cost of newly-added
films, not a live Letterboxd request per film on every run.
"""

from __future__ import annotations

import sqlite3
import time

from film_bot import letterboxd
from film_bot.scrapers.base import REQUEST_DELAY_SECONDS, make_client


def _get_cached_tmdb_id(conn: sqlite3.Connection, slug: str) -> tuple[bool, int | None]:
    """Returns (was_cached, tmdb_id). was_cached distinguishes "resolved, no TMDB id" from
    "never looked up" — both can return tmdb_id=None."""
    row = conn.execute("SELECT tmdb_id FROM letterboxd_resolutions WHERE slug = ?", (slug,)).fetchone()
    if row is None:
        return False, None
    return True, row["tmdb_id"]


def _cache_resolution(conn: sqlite3.Connection, slug: str, tmdb_id: int | None) -> None:
    conn.execute(
        "INSERT INTO letterboxd_resolutions (slug, tmdb_id) VALUES (?, ?) "
        "ON CONFLICT(slug) DO UPDATE SET tmdb_id = excluded.tmdb_id",
        (slug, tmdb_id),
    )


def _upsert_film(conn: sqlite3.Connection, tmdb_id: int, title: str, year: int | None) -> int:
    conn.execute(
        "INSERT INTO films (tmdb_id, canonical_title, year) VALUES (?, ?, ?) "
        "ON CONFLICT(tmdb_id) DO NOTHING",
        (tmdb_id, title, year),
    )
    return conn.execute("SELECT id FROM films WHERE tmdb_id = ?", (tmdb_id,)).fetchone()["id"]


def sync_watchlist(conn: sqlite3.Connection, watchlist_subscription_id: int, letterboxd_username: str) -> int:
    """Fetch a subscriber's watchlist, resolve any newly-seen films, and store it.

    Returns the number of films newly resolved via a live Letterboxd request (cache misses) —
    mostly useful for logging/progress during a cold-start sync of a large watchlist.
    """
    entries = letterboxd.fetch_watchlist(letterboxd_username)
    newly_resolved = 0

    with make_client() as client:
        for entry in entries:
            cached, tmdb_id = _get_cached_tmdb_id(conn, entry.slug)
            if not cached:
                tmdb_id = letterboxd.resolve_tmdb_id(entry.slug, client=client)
                _cache_resolution(conn, entry.slug, tmdb_id)
                newly_resolved += 1
                time.sleep(REQUEST_DELAY_SECONDS)

            if tmdb_id is None:
                continue  # not linked to a TMDB movie (e.g. a TV entry) - nothing to record

            film_id = _upsert_film(conn, tmdb_id, entry.title, entry.year)
            conn.execute(
                "INSERT INTO watchlist_films (watchlist_subscription_id, film_id) VALUES (?, ?) "
                "ON CONFLICT DO NOTHING",
                (watchlist_subscription_id, film_id),
            )

    conn.execute(
        "UPDATE watchlist_subscriptions SET last_synced_at = datetime('now') WHERE id = ?",
        (watchlist_subscription_id,),
    )
    return newly_resolved


def get_watchlist_tmdb_ids(conn: sqlite3.Connection, watchlist_subscription_id: int) -> set[int]:
    """The set of TMDB ids currently on a synced watchlist, for matching against screenings."""
    rows = conn.execute(
        "SELECT films.tmdb_id FROM watchlist_films "
        "JOIN films ON films.id = watchlist_films.film_id "
        "WHERE watchlist_films.watchlist_subscription_id = ?",
        (watchlist_subscription_id,),
    ).fetchall()
    return {row["tmdb_id"] for row in rows}
