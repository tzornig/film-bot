"""What a subscriber's page shows about each film besides its sessions: poster, year, director,
runtime and a Letterboxd link.

The pipeline stores each film's card when it first shows up on someone's page, so the page itself
never waits on TMDB (page.py renders from the DB alone).
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import date

import httpx

from film_bot.tmdb import TMDBError, fetch_film_card

logger = logging.getLogger(__name__)

# About twice the page's poster width, for sharp phone screens.
POSTER_BASE = "https://image.tmdb.org/t/p/w185"


@dataclass
class FilmCard:
    year: int | None = None
    directors: str | None = None
    runtime: int | None = None
    poster_url: str | None = None
    letterboxd_url: str | None = None


def ensure_cards(conn: sqlite3.Connection, today: date | None = None) -> int:
    """Fetch the card of every film now showing that's on a watchlist and has none yet. One that
    fails is tried again next run; the page shows it without details until then."""
    missing = conn.execute(
        "SELECT DISTINCT f.id, f.tmdb_id FROM screenings s JOIN films f ON f.id = s.film_id "
        "JOIN watchlist_films w ON w.film_id = f.id "
        "WHERE COALESCE(s.run_end_date, s.run_start_date) >= ? AND f.id NOT IN (SELECT film_id FROM film_cards)",
        ((today or date.today()).isoformat(),),
    ).fetchall()
    fetched = 0
    with httpx.Client(timeout=15.0) as client:
        for row in missing:
            try:
                card = fetch_film_card(row["tmdb_id"], client=client)
            except TMDBError as exc:
                logger.warning("no film card for tmdb_id %d: %s", row["tmdb_id"], exc)
                continue
            conn.execute(
                "INSERT OR REPLACE INTO film_cards (film_id, directors, runtime, poster_path) VALUES (?, ?, ?, ?)",
                (row["id"], card.directors, card.runtime, card.poster_path),
            )
            conn.commit()
            fetched += 1
    return fetched


def load_cards(conn: sqlite3.Connection, tmdb_ids: set[int]) -> dict[int, FilmCard]:
    """tmdb id -> its card, for the films asked for."""
    if not tmdb_ids:
        return {}
    placeholders = ", ".join("?" for _ in tmdb_ids)
    rows = conn.execute(
        "SELECT f.tmdb_id, f.year, c.directors, c.runtime, c.poster_path, "
        "(SELECT MIN(slug) FROM letterboxd_resolutions l WHERE l.tmdb_id = f.tmdb_id) AS slug "
        f"FROM films f LEFT JOIN film_cards c ON c.film_id = f.id WHERE f.tmdb_id IN ({placeholders})",
        tuple(tmdb_ids),
    ).fetchall()
    return {
        row["tmdb_id"]: FilmCard(
            year=row["year"],
            directors=row["directors"],
            runtime=row["runtime"],
            poster_url=f"{POSTER_BASE}{row['poster_path']}" if row["poster_path"] else None,
            letterboxd_url=f"https://letterboxd.com/film/{row['slug']}/" if row["slug"] else None,
        )
        for row in rows
    }
