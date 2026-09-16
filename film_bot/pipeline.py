"""Orchestrates one full scheduled run: scrape -> resolve -> sync watchlists -> match -> notify.

Meant to be invoked periodically (every few hours) via scripts/run_pipeline.py under cron/systemd,
but is plain, testable Python with no cron-specific logic of its own. See the design plan's
"Pipeline" section for the six steps this implements.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import httpx

from film_bot.db import get_connection, init_db
from film_bot.matcher import find_new_matches
from film_bot.models import Match, MatchSubscriber, RawScreening, ResolvedScreening, WatchlistSource
from film_bot.notifier import NotifierError, send_followed_screening_alert, send_screening_alert
from film_bot.scrapers.base import Scraper
from film_bot.scrapers.cinemateca import CinematecaScraper
from film_bot.scrapers.cinesesc import CineSescScraper
from film_bot.sync import get_watchlist_tmdb_ids, sync_watchlist
from film_bot.tmdb import TMDBError, resolve_best_match

logger = logging.getLogger(__name__)

# Add each new venue scraper here as it's built (see README's venue table for what's left).
SCRAPERS: list[Scraper] = [CinematecaScraper(), CineSescScraper()]


@dataclass
class PipelineResult:
    screenings_seen: int
    matches_found: int
    notifications_sent: int


def _upsert_venue(conn: sqlite3.Connection, slug: str, name: str) -> int:
    conn.execute(
        "INSERT INTO venues (slug, name) VALUES (?, ?) ON CONFLICT(slug) DO NOTHING",
        (slug, name),
    )
    return conn.execute("SELECT id FROM venues WHERE slug = ?", (slug,)).fetchone()["id"]


def _upsert_film(conn: sqlite3.Connection, tmdb_id: int, title: str, year: int | None) -> int:
    # ON CONFLICT DO NOTHING deliberately keeps an existing row's title as-is: sync.py already
    # stores the title as it appears on a Letterboxd watchlist, which subscribers will recognize
    # better than TMDB's own (e.g. pt-BR) title - see demo_cinemateca_match.py's canonical_title
    # comment for why that distinction matters.
    conn.execute(
        "INSERT INTO films (tmdb_id, canonical_title, year) VALUES (?, ?, ?) "
        "ON CONFLICT(tmdb_id) DO NOTHING",
        (tmdb_id, title, year),
    )
    return conn.execute("SELECT id FROM films WHERE tmdb_id = ?", (tmdb_id,)).fetchone()["id"]


def _upsert_screening(conn: sqlite3.Connection, venue_id: int, film_id: int | None, raw: RawScreening) -> int:
    """Insert or refresh a venue's listed run, keyed by RawScreening.dedup_key() so a re-scrape
    updates showtimes/dates in place rather than creating a duplicate (and re-notifying)."""
    dedup_key = raw.dedup_key()
    showtimes_json = json.dumps([dt.isoformat() for dt in raw.showtimes])
    start = raw.run_start_date.isoformat() if raw.run_start_date else None
    end = raw.run_end_date.isoformat() if raw.run_end_date else None
    conn.execute(
        "INSERT INTO screenings "
        "(venue_id, film_id, raw_title, run_start_date, run_end_date, showtimes, detail_url, dedup_key) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(dedup_key) DO UPDATE SET "
        "film_id = excluded.film_id, run_start_date = excluded.run_start_date, "
        "run_end_date = excluded.run_end_date, showtimes = excluded.showtimes, "
        "detail_url = excluded.detail_url",
        (venue_id, film_id, raw.raw_title, start, end, showtimes_json, raw.detail_url, dedup_key),
    )
    return conn.execute("SELECT id FROM screenings WHERE dedup_key = ?", (dedup_key,)).fetchone()["id"]


def _scrape_and_resolve(conn: sqlite3.Connection, scraper: Scraper) -> list[ResolvedScreening]:
    try:
        raw_screenings = scraper.fetch_screenings()
    except httpx.HTTPError as exc:
        logger.warning("scraper %s failed, skipping this run: %s", scraper.slug, exc)
        return []
    if not raw_screenings:
        # A healthy venue almost never has literally zero listings - more likely its page
        # structure changed and the scraper needs fixing (see plan's "self-monitoring" step).
        logger.warning("scraper %s returned zero screenings", scraper.slug)
        return []

    venue_id = _upsert_venue(conn, scraper.slug, scraper.name)
    resolved: list[ResolvedScreening] = []
    for raw in raw_screenings:
        query_title = raw.original_title or raw.raw_title
        try:
            result = resolve_best_match(query_title, year=raw.film_year)
        except TMDBError as exc:
            logger.warning("TMDB lookup failed for %r: %s", query_title, exc)
            result = None

        film_id = None
        canonical_title = None
        if result is None:
            logger.info("could not resolve to a TMDB id: %r", raw.raw_title)
        else:
            film_id = _upsert_film(conn, result.tmdb_id, result.title, result.release_year)
            canonical_title = conn.execute(
                "SELECT canonical_title FROM films WHERE id = ?", (film_id,)
            ).fetchone()["canonical_title"]

        screening_row_id = _upsert_screening(conn, venue_id, film_id, raw)
        resolved.append(
            ResolvedScreening(
                screening_id=screening_row_id,
                venue_name=scraper.name,
                tmdb_id=result.tmdb_id if result else None,
                raw_screening=raw,
                canonical_title=canonical_title,
            )
        )
    conn.commit()
    return resolved


def _sync_all_watchlists(conn: sqlite3.Connection) -> None:
    subscriptions = conn.execute(
        "SELECT id, letterboxd_username FROM watchlist_subscriptions"
    ).fetchall()
    for sub in subscriptions:
        newly_resolved = sync_watchlist(conn, sub["id"], sub["letterboxd_username"])
        logger.info(
            "synced watchlist_subscription %d (%s): %d newly resolved",
            sub["id"],
            sub["letterboxd_username"],
            newly_resolved,
        )
    conn.commit()


def _display_name_for_own_username(conn: sqlite3.Connection, letterboxd_username: str) -> str:
    """The display_name of whichever subscriber owns this Letterboxd username, so a match on a
    *followed* watchlist can be credited to the right person. Falls back to the raw username if
    nobody in the system owns it (shouldn't happen, but isn't a reason to crash the run)."""
    row = conn.execute(
        "SELECT subscribers.display_name FROM watchlist_subscriptions "
        "JOIN subscribers ON subscribers.id = watchlist_subscriptions.subscriber_id "
        "WHERE watchlist_subscriptions.letterboxd_username = ? AND watchlist_subscriptions.is_own = 1",
        (letterboxd_username,),
    ).fetchone()
    return row["display_name"] if row else letterboxd_username


def _load_match_subscribers(conn: sqlite3.Connection) -> list[MatchSubscriber]:
    subscribers = conn.execute("SELECT id FROM subscribers WHERE active = 1").fetchall()
    match_subscribers = []
    for sub in subscribers:
        subscriptions = conn.execute(
            "SELECT id, letterboxd_username, is_own FROM watchlist_subscriptions WHERE subscriber_id = ?",
            (sub["id"],),
        ).fetchall()
        watchlists = [
            WatchlistSource(
                owner_display_name=(
                    "you" if row["is_own"] else _display_name_for_own_username(conn, row["letterboxd_username"])
                ),
                is_own=bool(row["is_own"]),
                tmdb_ids=get_watchlist_tmdb_ids(conn, row["id"]),
            )
            for row in subscriptions
        ]
        match_subscribers.append(MatchSubscriber(id=sub["id"], watchlists=watchlists))
    return match_subscribers


def _already_notified(conn: sqlite3.Connection) -> set[tuple[int, int]]:
    rows = conn.execute("SELECT subscriber_id, screening_id FROM notifications_sent").fetchall()
    return {(row["subscriber_id"], row["screening_id"]) for row in rows}


def _format_date_summary(start: date | None, end: date | None) -> str:
    if start is None:
        return ""
    return str(start) if start == end else f"{start} to {end}"


def _record_notification(conn: sqlite3.Connection, match: Match) -> None:
    conn.execute(
        "INSERT INTO notifications_sent (subscriber_id, screening_id) VALUES (?, ?)",
        (match.subscriber_id, match.screening_id),
    )
    # Commit immediately, per match: a message that's already gone out over WhatsApp must never
    # be re-sent because a *later* match in this run crashed before the outer connection closed.
    conn.commit()


def _notify(conn: sqlite3.Connection, match: Match, whatsapp_number: str, dry_run: bool) -> bool:
    date_summary = _format_date_summary(match.run_start_date, match.run_end_date)
    link = match.detail_url or ""
    if dry_run:
        source = "own list" if match.is_own_watchlist else f"{match.watchlist_owner_display_name}'s list"
        logger.info(
            "[dry-run] would notify subscriber %d (%s): %s at %s, %s",
            match.subscriber_id, source, match.film_title, match.venue_name, date_summary,
        )
        return False

    try:
        if match.is_own_watchlist:
            send_screening_alert(whatsapp_number, match.film_title, match.venue_name, date_summary, link)
        else:
            send_followed_screening_alert(
                whatsapp_number,
                match.film_title,
                match.watchlist_owner_display_name,
                match.venue_name,
                date_summary,
                link,
            )
    except NotifierError as exc:
        logger.error(
            "failed to notify subscriber %d about screening %d: %s", match.subscriber_id, match.screening_id, exc
        )
        return False

    _record_notification(conn, match)
    return True


def run_pipeline(dry_run: bool = False, db_path: Path | None = None) -> PipelineResult:
    """Run one full pipeline pass. `dry_run=True` logs matches instead of sending WhatsApp
    messages or recording them as notified (see plan's manual-dry-run verification step)."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        resolved_screenings: list[ResolvedScreening] = []
        for scraper in SCRAPERS:
            resolved_screenings.extend(_scrape_and_resolve(conn, scraper))

        _sync_all_watchlists(conn)

        match_subscribers = _load_match_subscribers(conn)
        already_notified = _already_notified(conn)
        matches = find_new_matches(resolved_screenings, match_subscribers, already_notified)
        logger.info("%d new match(es) found across %d screening(s)", len(matches), len(resolved_screenings))

        sent = 0
        for match in matches:
            row = conn.execute(
                "SELECT whatsapp_number FROM subscribers WHERE id = ?", (match.subscriber_id,)
            ).fetchone()
            if row is None:
                continue
            if _notify(conn, match, row["whatsapp_number"], dry_run):
                sent += 1

        return PipelineResult(
            screenings_seen=len(resolved_screenings), matches_found=len(matches), notifications_sent=sent
        )
