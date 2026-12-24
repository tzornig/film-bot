"""Orchestrates one full scheduled run: scrape -> resolve -> sync watchlists -> match -> notify.

Meant to be invoked periodically (every few hours) via scripts/run_pipeline.py under cron/systemd,
but is plain, testable Python with no cron-specific logic of its own. See the design plan's
"Pipeline" section for the six steps this implements.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx

from film_bot import digest, film_card, health, listing_cleaner, page
from film_bot.config import PROJECT_ROOT, settings
from film_bot.db import get_connection, init_db
from film_bot.letterboxd import LetterboxdError
from film_bot.matcher import find_new_matches
from film_bot.models import MOSTRA, NEWSLETTER, Match, MatchSubscriber, RawScreening, ResolvedScreening, WatchlistSource
from film_bot.notifier import (
    SCREENING_ALERT_FOLLOWED_TEMPLATE,
    SCREENING_ALERT_TEMPLATE,
    SCREENING_DIGEST_TEMPLATE,
    VENUE_ALERT_TEMPLATE,
    WATCHLIST_ALERT_PAGE_TEMPLATE,
    WATCHLIST_ALERT_TEMPLATE,
    NotifierError,
    send_digest,
    send_followed_screening_alert,
    send_page_text,
    send_screening_alert,
    send_text,
    send_venue_alert,
    template_review,
    template_status,
)
from film_bot.scrapers.base import Scraper, Unreadable
from film_bot.scrapers.belas_artes import BelasArtesScraper
from film_bot.scrapers.ccbb import CcbbScraper
from film_bot.scrapers.cine_marquise import CineMarquiseScraper
from film_bot.scrapers.cine_tutu import CineTutuScraper
from film_bot.scrapers.cinemateca import CinematecaScraper
from film_bot.scrapers.cinusp import CAMPUS, MARIA_ANTONIA, CinuspScraper
from film_bot.scrapers.ims import ImsScraper
from film_bot.scrapers.mostra import MostraScraper
from film_bot.scrapers.newsletter import Newsletter, NewsletterSilent, NewsletterVenue
from film_bot.scrapers.relay import RELAY_DIR, RelayedScraper, mac_status
from film_bot.scrapers.spcine import SpcineScraper
from film_bot.scrapers.velox import VeloxScraper
from film_bot.sync import get_watchlist_tmdb_ids, sync_watchlist
from film_bot.tmdb import TMDBError, TMDBResult, resolve_best_match
from film_bot.watchlist_match import ensure_film_details, load_watchlist_films, match_watchlist_film

logger = logging.getLogger(__name__)

def _relayed(scraper: Scraper) -> RelayedScraper:
    return RelayedScraper(scraper, PROJECT_ROOT / RELAY_DIR / f"{scraper.slug}.json")


# Cinema em SP: all there is for the Sesc units, and every other venue's backup. Fetched once per run.
NEWSLETTER_FEED = Newsletter()


# Add each new venue scraper here as it's built (see README's venue table for what's left).
SCRAPERS: list[Scraper] = [
    # These three 403 the VPS's datacenter IP, so there they read the copy the Mac relays daily;
    # on the Mac (and if a venue ever unblocks the VPS) the live fetch is used instead. relay.py.
    _relayed(CinematecaScraper()),
    # Sesc has blocked its API to automated requests since 2026-11-06 and said it won't open it, so
    # these no longer ask it (scrapers/cinesesc.py did). The other units screen films now and then;
    # Thomas chose them on 2026-09-18.
    NewsletterVenue("cinesesc", "CineSesc", NEWSLETTER_FEED),
    NewsletterVenue("sesc-consolacao", "Sesc Consolação", NEWSLETTER_FEED),
    NewsletterVenue("sesc-pompeia", "Sesc Pompeia", NEWSLETTER_FEED),
    NewsletterVenue("sesc-avenida-paulista", "Sesc Avenida Paulista", NEWSLETTER_FEED),
    NewsletterVenue("sesc-24-de-maio", "Sesc 24 de Maio", NEWSLETTER_FEED),
    _relayed(BelasArtesScraper()),
    _relayed(ImsScraper()),
    CineMarquiseScraper(),
    CineTutuScraper(),
    # One site, two rooms - each its own venue, so an alert says which (Thomas asked for this).
    CinuspScraper(CAMPUS, "cinusp-paulo-emilio", "CinUSP Paulo Emílio"),
    CinuspScraper(MARIA_ANTONIA, "cinusp-maria-antonia", "CinUSP Maria Antônia"),
    SpcineScraper("ccsp", "Centro Cultural São Paulo", "Spcine CCSP"),
    VeloxScraper("cinesala", "CineSala", "Sao-Paulo", "CINESALA", "CSL", "https://www.cinesala.com.br/em-cartaz"),
    # Film festivals only, with weeks of nothing in between.
    CcbbScraper(),
    # A festival, in October: each of its sessions goes under the cinema it's in.
    MostraScraper(),
]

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
        "(venue_id, film_id, raw_title, run_start_date, run_end_date, showtimes, detail_url, source, dedup_key) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(dedup_key) DO UPDATE SET "
        "film_id = excluded.film_id, run_start_date = excluded.run_start_date, "
        "run_end_date = excluded.run_end_date, showtimes = excluded.showtimes, "
        "detail_url = excluded.detail_url",
        (venue_id, film_id, raw.raw_title, start, end, showtimes_json, raw.detail_url, raw.source, dedup_key),
    )
    return conn.execute("SELECT id FROM screenings WHERE dedup_key = ?", (dedup_key,)).fetchone()["id"]


# How long a stored TMDB resolution is trusted. Long enough that a film listed day after day is
# searched about once a week instead of every run (on 2026-09-19 a run spent ~410 TMDB requests,
# nearly all repeats); short enough that a resolver fix or a film newly added to TMDB still reaches
# listings already seen. After changing the resolver, `DELETE FROM tmdb_resolutions` applies it now.
RESOLUTION_MAX_AGE_DAYS = 7


def _resolve(
    conn: sqlite3.Connection, title: str, year: int | None, director: str | None, client: httpx.Client | None = None
) -> TMDBResult | None:
    """resolve_best_match, remembered in tmdb_resolutions. A TMDBError is never stored, so a failed
    lookup is simply retried next run."""
    query = json.dumps([title, year, director], ensure_ascii=False)
    row = conn.execute(
        "SELECT tmdb_id, title, original_title, release_year FROM tmdb_resolutions "
        "WHERE query = ? AND resolved_at > datetime('now', ?)",
        (query, f"-{RESOLUTION_MAX_AGE_DAYS} days"),
    ).fetchone()
    if row is not None:
        if row["tmdb_id"] is None:
            return None
        return TMDBResult(row["tmdb_id"], row["title"], row["original_title"], row["release_year"])

    result = resolve_best_match(title, year=year, director=director, client=client)
    conn.execute(
        "INSERT OR REPLACE INTO tmdb_resolutions (query, tmdb_id, title, original_title, release_year) "
        "VALUES (?, ?, ?, ?, ?)",
        (query, *((result.tmdb_id, result.title, result.original_title, result.release_year) if result else (None,) * 4)),
    )
    return result


def _failure_reason(exc: Exception) -> str:
    """A scraper failure in a few words, for the operator's alert (health.py)."""
    if isinstance(exc, (NewsletterSilent, Unreadable)):
        return str(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{exc.response.status_code} {exc.response.reason_phrase}".strip()
    if isinstance(exc, httpx.TimeoutException):
        return "timed out"
    if isinstance(exc, httpx.ConnectError):
        return "connection failed"
    if isinstance(exc, httpx.HTTPError):
        return type(exc).__name__
    return f"scraper crashed: {type(exc).__name__}"


def _scrape(scraper: Scraper) -> tuple[list[RawScreening], str | None]:
    """The venue's listings, and what went wrong reading its own site (None if nothing did) - in
    which case the listings are what the newsletter has for it, if anything."""
    if isinstance(scraper, NewsletterVenue):
        try:
            # Often empty, and rightly: an issue covers two or three days.
            return scraper.fetch_screenings(), None
        except Exception as exc:
            logger.warning("the newsletter has nothing for %s: %s", scraper.slug, exc)
            return [], _failure_reason(exc)
    try:
        raw_screenings = scraper.fetch_screenings()
        if raw_screenings or getattr(scraper, "may_list_nothing", False):
            return raw_screenings, None
        # A healthy venue almost never has literally zero listings - more likely its page
        # structure changed and the scraper needs fixing (see plan's "self-monitoring" step).
        logger.warning("scraper %s returned zero screenings", scraper.slug)
        problem = "nothing listed"
        if isinstance(scraper, RelayedScraper):
            # Its programme may be empty, or the Mac may have stopped bringing it: say which.
            problem = f"no listings found; {mac_status(scraper.path.parent)}"
    except httpx.HTTPError as exc:
        logger.warning("scraper %s failed: %s", scraper.slug, exc)
        problem = _failure_reason(exc)
    except Exception as exc:
        logger.exception("scraper %s raised", scraper.slug)
        problem = _failure_reason(exc)

    try:
        from_newsletter = NEWSLETTER_FEED.screenings(scraper.slug)
    except Exception as exc:
        logger.warning("no newsletter to stand in for %s: %s", scraper.slug, exc)
        return [], problem
    if from_newsletter:
        logger.info("%s: %d film(s) from the newsletter instead", scraper.slug, len(from_newsletter))
        problem += "; using the newsletter"
    return from_newsletter, problem


def _scrape_and_resolve(conn: sqlite3.Connection, scraper: Scraper) -> tuple[list[ResolvedScreening], str | None]:
    """The venue's resolved screenings, and what went wrong reading its own site (None if nothing did)."""
    raw_screenings, problem = _scrape(scraper)
    if not raw_screenings:
        return [], problem

    # The newsletter and the Mostra print plain titles, each with its year and director: nothing to
    # clean (and the Mostra's 393 films would take the LLM's free tier some 40 minutes).
    raw_screenings = [
        cleaned
        for raw in raw_screenings
        for cleaned in ([raw] if raw.source in (NEWSLETTER, MOSTRA) else listing_cleaner.clean(raw))
    ]

    resolved: list[ResolvedScreening] = []
    # One connection for the lot: opening one per request took the Mostra's 393 films ten minutes.
    with httpx.Client(timeout=15.0) as client:
        for raw in raw_screenings:
            venue_slug, venue_name = (raw.venue_slug, raw.venue_name) if raw.venue_name else (scraper.slug, scraper.name)
            venue_id = _upsert_venue(conn, venue_slug, venue_name)
            query_title = raw.original_title or raw.search_title or raw.raw_title
            try:
                result = _resolve(conn, query_title, raw.film_year, raw.director, client)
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
                    venue_name=venue_name,
                    tmdb_id=result.tmdb_id if result else None,
                    raw_screening=raw,
                    canonical_title=canonical_title,
                )
            )
    conn.commit()
    return resolved, problem


def _sync_all_watchlists(conn: sqlite3.Connection) -> None:
    subscriptions = conn.execute(
        "SELECT id, letterboxd_username FROM watchlist_subscriptions"
    ).fetchall()
    for sub in subscriptions:
        try:
            newly_resolved = sync_watchlist(conn, sub["id"], sub["letterboxd_username"])
        except (LetterboxdError, httpx.HTTPError) as exc:
            # A watchlist that can't be fetched this run is stale, not lost - the previously
            # synced copy is still in the DB and matching proceeds against it. Far better than
            # aborting the run and sending nobody anything.
            logger.warning(
                "watchlist sync failed for %s, using last synced copy: %s",
                sub["letterboxd_username"], exc,
            )
            continue
        logger.info(
            "synced watchlist_subscription %d (%s): %d newly resolved",
            sub["id"],
            sub["letterboxd_username"],
            newly_resolved,
        )
    conn.commit()


def _match_unresolved_against_watchlists(
    conn: sqlite3.Connection, resolved_screenings: list[ResolvedScreening]
) -> None:
    """Second chance for screenings TMDB search couldn't place: is it one of the films on
    someone's watchlist? See watchlist_match.py. Updates each match in place (and in the DB)."""
    try:
        ensure_film_details(conn)
    except Exception:
        # Details that did get fetched are committed; matching carries on with what's stored.
        logger.exception("fetching watchlist film details failed")
    films = load_watchlist_films(conn)

    for screening in resolved_screenings:
        if screening.tmdb_id is not None:
            continue
        raw = screening.raw_screening
        film = match_watchlist_film(
            films, [raw.raw_title, raw.search_title, raw.original_title], year=raw.film_year, director=raw.director
        )
        if film is None:
            continue
        logger.info("matched %r to watchlist film %r via its TMDB titles", raw.raw_title, film.canonical_title)
        conn.execute("UPDATE screenings SET film_id = ? WHERE id = ?", (film.film_id, screening.screening_id))
        screening.tmdb_id = film.tmdb_id
        screening.canonical_title = film.canonical_title
    conn.commit()


def _resolve_by_original_title_hints(conn: sqlite3.Connection, resolved_screenings: list[ResolvedScreening]) -> None:
    """Last chance for a screening nothing else could place: search TMDB for the original title the
    listing cleaner's LLM suggested. Deliberately last - that title comes from the model's own
    knowledge, not the listing, and TMDB (with its title/year/director checks) still decides.
    Found 8 more films, none wrong, in the 2026-09-18 benchmark (e.g. "Os Encontros de Anna" ->
    "Les Rendez-vous d'Anna")."""
    for screening in resolved_screenings:
        raw = screening.raw_screening
        if screening.tmdb_id is not None or not raw.original_title_hint:
            continue
        try:
            result = _resolve(conn, raw.original_title_hint, raw.film_year, raw.director)
        except TMDBError as exc:
            logger.warning("TMDB lookup failed for hint %r: %s", raw.original_title_hint, exc)
            continue
        if result is None:
            continue
        logger.info("matched %r via its original-title hint %r", raw.raw_title, raw.original_title_hint)
        film_id = _upsert_film(conn, result.tmdb_id, result.title, result.release_year)
        conn.execute("UPDATE screenings SET film_id = ? WHERE id = ?", (film_id, screening.screening_id))
        screening.tmdb_id = result.tmdb_id
        screening.canonical_title = conn.execute(
            "SELECT canonical_title FROM films WHERE id = ?", (film_id,)
        ).fetchone()["canonical_title"]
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


def load_match_subscribers(conn: sqlite3.Connection) -> list[MatchSubscriber]:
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


def already_notified(conn: sqlite3.Connection) -> set[tuple[int, int]]:
    rows = conn.execute("SELECT subscriber_id, screening_id FROM notifications_sent").fetchall()
    return {(row["subscriber_id"], row["screening_id"]) for row in rows}


# A film is still the same run at a cinema if its last session there was at most this long before.
SAME_RUN_GAP = timedelta(days=10)


def _drop_already_told(conn: sqlite3.Connection, matches: list[Match]) -> list[Match]:
    """Leave out a run the subscriber already heard about from the other source, or from an earlier
    issue of the newsletter: each issue lists the next few days of a run that may last weeks, under
    its own row, and a venue's own site names and dates the same run differently again.

    The Mostra's programme goes by session instead, against either source: a cinema lists its Mostra
    sessions too, and may open the same film for a run of its own the week after. Each session is
    told once, whichever source had it first; in the same morning it's the cinema's."""
    kept = []
    listed: dict[tuple[int, int, int], set[datetime]] = defaultdict(set)  # what this run tells, but for the Mostra's
    for match in sorted(matches, key=lambda m: m.source == MOSTRA):
        row = conn.execute("SELECT venue_id, film_id, source FROM screenings WHERE id = ?", (match.screening_id,)).fetchone()
        others = conn.execute(
            "SELECT s.source, s.showtimes, COALESCE(s.run_end_date, s.run_start_date) AS last_day, "
            "n.screening_id IS NOT NULL AS told FROM screenings s "
            "LEFT JOIN notifications_sent n ON n.screening_id = s.id AND n.subscriber_id = ? "
            "WHERE s.venue_id = ? AND s.film_id = ? AND s.id != ?",
            (match.subscriber_id, row["venue_id"], row["film_id"], match.screening_id),
        ).fetchall()
        since = ((match.run_start_date or date.today()) - SAME_RUN_GAP).isoformat()
        # Two listings on the venue's own site are two runs, as ever.
        same_run = [o for o in others if NEWSLETTER in (row["source"], o["source"]) and MOSTRA not in (row["source"], o["source"])]
        if any(o["told"] for o in same_run) and any((o["last_day"] or "") >= since for o in same_run):
            logger.info("%s at %s: already told of this run", match.film_title, match.venue_name)
            continue

        run = (match.subscriber_id, row["venue_id"], row["film_id"])
        told = {
            datetime.fromisoformat(session)
            for o in others if o["told"] and MOSTRA in (row["source"], o["source"])
            for session in json.loads(o["showtimes"] or "[]")
        }
        if match.source == MOSTRA:
            told |= listed[run]
        fresh = [session for session in match.showtimes if session not in told]
        if match.showtimes and not fresh:
            logger.info("%s at %s: already told of these sessions", match.film_title, match.venue_name)
            continue
        if match.source == MOSTRA:
            if len(fresh) < len(match.showtimes):
                match = replace(match, showtimes=fresh, run_start_date=fresh[0].date(), run_end_date=fresh[-1].date())
        else:
            listed[run].update(match.showtimes)
        kept.append(match)
    return kept


_WEEKDAYS = ("seg", "ter", "qua", "qui", "sex", "sáb", "dom")

# Listing each day's sessions stays short and exact up to this many days; past it, a date range
# reads better than a long list.
MAX_LISTED_DAYS = 3


def _format_day(day: date) -> str:
    return f"{_WEEKDAYS[day.weekday()]}, {day.strftime('%d/%m')}"


def _format_time(moment: datetime) -> str:
    return f"{moment.hour}h" if moment.minute == 0 else f"{moment.hour}h{moment.minute:02d}"


def _join_pt(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " e " + items[-1]


def _format_date_summary(start: date | None, end: date | None, showtimes: list[datetime] = ()) -> str:
    """When a subscriber can go, in Portuguese: "dom, 20/09, às 16h" for one session, each day's
    sessions for a few days ("seg, 21/09, às 16h; sex, 02/10, às 19h"), or a range with weekdays
    ("de qui, 18/09 a qua, 23/09"). A range alone ("21/09 a 02/10") read as a daily run for what was
    really two sessions.

    Sessions are only listed when they're known to cover the whole run: CineSesc gives just a
    run's first session, so its multi-day runs stay a range. A 00:00 time is a date with no time
    (Sesc Digital's online listings), so it's shown without one."""
    if start is None:
        return ""
    end = end or start
    sessions = sorted(set(showtimes))
    complete = bool(sessions) and sessions[0].date() == start and sessions[-1].date() == end
    days = sorted({s.date() for s in sessions})
    if complete and len(days) <= MAX_LISTED_DAYS:
        parts = []
        for day in days:
            times = [_format_time(s) for s in sessions if s.date() == day and (s.hour, s.minute) != (0, 0)]
            parts.append(f"{_format_day(day)}, às {_join_pt(times)}" if times else _format_day(day))
        return "; ".join(parts)
    if start == end:
        return _format_day(start)
    return f"de {_format_day(start)} a {_format_day(end)}"


def _join_date_summaries(parts: list[str]) -> str:
    """Combine several screenings' date summaries into one message - used when the same film has
    multiple runs a subscriber hasn't been notified about yet, so they get one message covering
    all of them instead of a separate near-duplicate text each. Joined with "; ", since each part
    can already contain commas and "e" ("sáb, 19/09, às 16h e 18h")."""
    return "; ".join(p for p in parts if p)


def _group_matches(matches: list[Match]) -> list[list[Match]]:
    """Group matches so one subscriber gets one message per (film, venue) rather than one
    message per individual screening - two runs of the same film at the same venue become a
    single notification listing both dates, instead of two near-duplicate texts."""
    groups: dict[tuple, list[Match]] = {}
    order: list[tuple] = []
    for match in matches:
        key = (match.subscriber_id, match.tmdb_id, match.venue_name, match.is_own_watchlist)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(match)
    return [groups[key] for key in order]


def record_notification(conn: sqlite3.Connection, match: Match) -> None:
    # OR IGNORE: the reply to a subscriber's own message (reply.py) records what it listed too,
    # and a plain INSERT of a pair already there crashed the 2026-10-09 and 10-10 runs mid-send.
    conn.execute(
        "INSERT OR IGNORE INTO notifications_sent (subscriber_id, screening_id) VALUES (?, ?)",
        (match.subscriber_id, match.screening_id),
    )
    # Commit immediately, per match: a message that's already gone out over WhatsApp must never
    # be re-sent because a *later* group in this run crashed before the outer connection closed.
    conn.commit()


def record_sent_message(
    conn: sqlite3.Connection, wamid: str, subscriber_id: int, template: str, summary: str
) -> None:
    """Keep the wamid so the delivery status the webhook receives later can be tied to this send."""
    conn.execute(
        "INSERT OR IGNORE INTO sent_messages (wamid, subscriber_id, template, summary) VALUES (?, ?, ?, ?)",
        (wamid, subscriber_id, template, summary),
    )
    conn.commit()


def _notify(conn: sqlite3.Connection, group: list[Match], whatsapp_number: str, dry_run: bool) -> bool:
    representative = group[0]
    date_summary = _join_date_summaries([_format_date_summary(m.run_start_date, m.run_end_date, m.showtimes) for m in group])
    link = next((m.detail_url for m in group if m.detail_url), "")

    if dry_run:
        source = "own list" if representative.is_own_watchlist else f"{representative.watchlist_owner_display_name}'s list"
        logger.info(
            "[dry-run] would notify subscriber %d (%s): %s at %s, %s",
            representative.subscriber_id, source, representative.film_title, representative.venue_name, date_summary,
        )
        return False

    try:
        if representative.is_own_watchlist:
            wamid = send_screening_alert(
                whatsapp_number, representative.film_title, representative.venue_name, date_summary, link
            )
        else:
            wamid = send_followed_screening_alert(
                whatsapp_number,
                representative.film_title,
                representative.watchlist_owner_display_name,
                representative.venue_name,
                date_summary,
                link,
            )
        # Log the message id the Graph API hands back. A 200 from /messages means *accepted*,
        # never *delivered* - a message can still be dropped silently afterwards (this happened
        # for real on 2026-09-16, likely marketing pacing). WhatsApp has no endpoint to query a
        # message's status after the fact, so without the wamid in the log there is nothing to
        # correlate a later webhook - or a support query - against.
        logger.info(
            "sent to subscriber %d: %s at %s, %s (wamid=%s, screenings=%s)",
            representative.subscriber_id, representative.film_title, representative.venue_name,
            date_summary, wamid, [m.screening_id for m in group],
        )
        record_sent_message(
            conn,
            wamid,
            representative.subscriber_id,
            SCREENING_ALERT_TEMPLATE if representative.is_own_watchlist else SCREENING_ALERT_FOLLOWED_TEMPLATE,
            f"{representative.film_title} at {representative.venue_name}, {date_summary}",
        )
    except NotifierError as exc:
        logger.error(
            "failed to notify subscriber %d about screening(s) %s: %s",
            representative.subscriber_id, [m.screening_id for m in group], exc,
        )
        return False

    for match in group:
        record_notification(conn, match)
    return True


def _notify_digest(
    conn: sqlite3.Connection, matches: list[Match], whatsapp_number: str, dry_run: bool, template: str
) -> bool:
    """One message for all of a subscriber's matches this run. Every screening in it is recorded
    as notified - including any the list had to trim for length - so nothing is sent twice."""
    subscriber_id = matches[0].subscriber_id
    film_list = digest.format_film_list(matches)
    token = page.ensure_token(conn, subscriber_id) if template == WATCHLIST_ALERT_PAGE_TEMPLATE else None
    headline = digest.format_headline(matches)

    if dry_run:
        logger.info("[dry-run] would send subscriber %d a digest (%s): %s", subscriber_id, headline, film_list)
        return False

    try:
        wamid = send_digest(whatsapp_number, film_list, headline, template=template, page_token=token)
    except NotifierError as exc:
        logger.error(
            "failed to send subscriber %d a digest of screening(s) %s: %s",
            subscriber_id, [m.screening_id for m in matches], exc,
        )
        return False
    # The wamid is logged for the same reason as in _notify: a 200 means accepted, not delivered.
    logger.info(
        "sent subscriber %d a digest (%s): %s (wamid=%s, screenings=%s)",
        subscriber_id, headline, film_list, wamid, [m.screening_id for m in matches],
    )
    record_sent_message(conn, wamid, subscriber_id, template, film_list)
    for match in matches:
        record_notification(conn, match)
    return True


# The free-form text the digest becomes inside the window, as sent_messages.template records it.
TEXT_DIGEST = "text:digest"
DIGEST_INTRO = "Novos filmes das suas listas em cartaz"


def _notify_text(conn: sqlite3.Connection, matches: list[Match], whatsapp_number: str, dry_run: bool) -> bool:
    """The digest as free-form text, for a subscriber whose 24-hour window is open."""
    subscriber_id = matches[0].subscriber_id
    body = digest.format_text(matches, DIGEST_INTRO)
    url = page.page_url(page.ensure_token(conn, subscriber_id))
    if dry_run:
        logger.info("[dry-run] would send subscriber %d the digest as text: %r", subscriber_id, body)
        return False
    try:
        wamid = send_page_text(whatsapp_number, body, url)
    except NotifierError as exc:
        logger.error(
            "failed to send subscriber %d the digest text of screening(s) %s: %s",
            subscriber_id, [m.screening_id for m in matches], exc,
        )
        return False
    logger.info(
        "sent subscriber %d the digest as text, window open (wamid=%s, screenings=%s)",
        subscriber_id, wamid, [m.screening_id for m in matches],
    )
    record_sent_message(conn, wamid, subscriber_id, TEXT_DIGEST, body)
    for match in matches:
        record_notification(conn, match)
    return True


# WhatsApp allows free text for 24 hours after the subscriber's last message. Stop an hour short:
# a send just past the edge is accepted with a 200 and only fails later, by webhook (131047).
WINDOW_MARGIN = timedelta(hours=23)
# Message types that don't count as the subscriber writing to us, so don't open the window.
NON_WINDOW_TYPES = ("reaction", "system", "unsupported")


def window_open(conn: sqlite3.Connection, whatsapp_number: str, now: datetime | None = None) -> bool:
    """Whether this number messaged the bot recently enough for free-form text to reach it."""
    now = now or datetime.now(timezone.utc)
    since = (now - WINDOW_MARGIN).strftime("%Y-%m-%d %H:%M:%S")
    placeholders = ", ".join("?" for _ in NON_WINDOW_TYPES)
    row = conn.execute(
        f"SELECT 1 FROM inbound_messages WHERE from_number = ? AND sent_at >= ? "
        f"AND COALESCE(type, '') NOT IN ({placeholders}) LIMIT 1",
        (digits(whatsapp_number), since, *NON_WINDOW_TYPES),
    ).fetchone()
    return row is not None


def digits(whatsapp_number: str) -> str:
    """A number as Meta writes it in webhooks ("5511988887777"); subscribers stores "+55..."."""
    return "".join(ch for ch in whatsapp_number if ch.isdigit())


def _digest_template() -> str | None:
    """Which digest template to send outside the window, or None for the per-film alerts.

    watchlist_alert only while Meta keeps it UTILITY: approved as MARKETING it would just be
    screening_digest again, under the same per-person limit. The same goes for
    watchlist_alert_page, which is preferred for its button to the subscriber's page.
    """
    review = template_review(WATCHLIST_ALERT_PAGE_TEMPLATE)
    logger.info("%s template review: %s", WATCHLIST_ALERT_PAGE_TEMPLATE, review)
    if review == ("APPROVED", "UTILITY"):
        return WATCHLIST_ALERT_PAGE_TEMPLATE
    review = template_review(WATCHLIST_ALERT_TEMPLATE)
    logger.info("%s template review: %s", WATCHLIST_ALERT_TEMPLATE, review)
    if review == ("APPROVED", "UTILITY"):
        return WATCHLIST_ALERT_TEMPLATE
    status = template_status(SCREENING_DIGEST_TEMPLATE)
    logger.info("%s template status: %s", SCREENING_DIGEST_TEMPLATE, status)
    return SCREENING_DIGEST_TEMPLATE if status == "APPROVED" else None


# The venue alert as free text, as sent_messages.template records it.
TEXT_VENUE_ALERT = "text:venue_alert"


def alert_operator(conn: sqlite3.Connection, dry_run: bool = False) -> bool:
    """Tell the operator - settings.alert_whatsapp_number, nobody else - about venues newly
    failing or working again (health.py). Text while their window is open, else the
    venue_service_alert template while Meta keeps it UTILITY: the alerts sent as MARKETING were
    all dropped (131049). With neither, the alert waits for a later run or for the operator's
    next message to the bot (reply.py), whichever comes first."""
    if not dry_run:
        health.undo_undelivered(conn)
    alert = health.pending_alert(conn, [scraper.slug for scraper in SCRAPERS])
    if alert is None:
        return False
    line = health.format_line(alert)
    number = settings.alert_whatsapp_number
    if not number:
        logger.warning("venue alert not sent, ALERT_WHATSAPP_NUMBER isn't set: %s", line)
        return False
    if dry_run:
        logger.info("[dry-run] would send the venue alert: %s", line)
        return False
    try:
        if window_open(conn, number):
            wamid, template = send_text(number, health.format_text(alert)), TEXT_VENUE_ALERT
        elif template_review(VENUE_ALERT_TEMPLATE) == ("APPROVED", "UTILITY"):
            wamid, template = send_venue_alert(number, line), VENUE_ALERT_TEMPLATE
        else:
            logger.warning(
                "venue alert held until the window opens or %s is UTILITY: %s", VENUE_ALERT_TEMPLATE, line
            )
            return False
    except NotifierError as exc:
        logger.error("failed to send the venue alert (%s): %s", line, exc)
        return False
    logger.info("sent the venue alert: %s (wamid=%s)", line, wamid)
    row = conn.execute("SELECT id FROM subscribers WHERE whatsapp_number = ?", (number,)).fetchone()
    record_sent_message(conn, wamid, row["id"] if row else None, template, line)
    health.mark_sent(conn, alert, wamid)
    return True


def _by_subscriber(matches: list[Match]) -> list[list[Match]]:
    groups: dict[int, list[Match]] = {}
    for match in matches:
        groups.setdefault(match.subscriber_id, []).append(match)
    return list(groups.values())


def _newsletter_venues(conn: sqlite3.Connection) -> list[Scraper]:
    """What a newsletter-only pass reads: the venues that have no other source, and those whose own
    site the last full run couldn't read."""
    down = {row["venue_slug"] for row in conn.execute("SELECT venue_slug FROM venue_health WHERE consecutive_failures > 0")}
    return [
        s if isinstance(s, NewsletterVenue) else NewsletterVenue(s.slug, s.name, NEWSLETTER_FEED)
        for s in SCRAPERS
        if isinstance(s, NewsletterVenue) or s.slug in down
    ]


def run_pipeline(dry_run: bool = False, db_path: Path | None = None, newsletter_only: bool = False) -> PipelineResult:
    """Run one full pipeline pass. `dry_run=True` logs matches instead of sending WhatsApp
    messages or recording them as notified (see plan's manual-dry-run verification step).

    `newsletter_only=True` is the lighter pass later in the day: most issues come out after the
    morning run and already list that evening's sessions. It visits no cinema's site and leaves
    watchlists, venue health and the operator's alert to the morning."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        resolved_screenings: list[ResolvedScreening] = []
        for scraper in _newsletter_venues(conn) if newsletter_only else SCRAPERS:
            try:
                screenings, problem = _scrape_and_resolve(conn, scraper)
                resolved_screenings.extend(screenings)
            except Exception as exc:
                # Last-resort guard: whatever one venue's scraper/resolution does (a site changing
                # its markup, an unexpected network error), the other venues' matches - and the
                # notifications for them - still go out. A run that sends nothing is the worst
                # outcome, since a missed screening can't be re-sent after the fact.
                logger.exception("scraper %s raised, skipping this run", scraper.slug)
                conn.rollback()
                problem = _failure_reason(exc)
            if not newsletter_only:
                health.record(conn, scraper.slug, scraper.name, problem)

        if not newsletter_only:
            _sync_all_watchlists(conn)
        _match_unresolved_against_watchlists(conn, resolved_screenings)
        _resolve_by_original_title_hints(conn, resolved_screenings)

        # Before the messages, whose button opens the page these are for.
        try:
            film_card.ensure_cards(conn)
        except Exception:
            logger.exception("fetching film cards failed")

        match_subscribers = load_match_subscribers(conn)
        matches = find_new_matches(resolved_screenings, match_subscribers, already_notified(conn))
        matches = _drop_already_told(conn, matches)
        logger.info("%d new match(es) found across %d screening(s)", len(matches), len(resolved_screenings))

        # Each subscriber gets one message: free text while their 24-hour window is open (no
        # marketing limit applies to it), else the digest template - the UTILITY one once Meta
        # approves it as such - else, with no digest template approved, one alert per film.
        # Templates are looked up each run, so switching between them needs no deploy.
        digest_template = _digest_template() if matches else None

        sent = 0
        for subscriber_matches in _by_subscriber(matches):
            subscriber_id = subscriber_matches[0].subscriber_id
            row = conn.execute("SELECT whatsapp_number FROM subscribers WHERE id = ?", (subscriber_id,)).fetchone()
            if row is None:
                continue
            # A reply to the subscriber's own message (reply.py) may have listed some of these
            # since matching began; those count as notified.
            notified = already_notified(conn)
            subscriber_matches = [m for m in subscriber_matches if (subscriber_id, m.screening_id) not in notified]
            if not subscriber_matches:
                continue
            number = row["whatsapp_number"]
            if window_open(conn, number):
                sent += _notify_text(conn, subscriber_matches, number, dry_run)
            elif digest_template:
                sent += _notify_digest(conn, subscriber_matches, number, dry_run, digest_template)
            else:
                sent += sum(_notify(conn, group, number, dry_run) for group in _group_matches(subscriber_matches))

        # Last, so subscribers' messages never wait on it; and guarded, so it can't fail the run.
        if not newsletter_only:
            try:
                alert_operator(conn, dry_run)
            except Exception:
                logger.exception("the venue alert failed")

        return PipelineResult(
            screenings_seen=len(resolved_screenings), matches_found=len(matches), notifications_sent=sent
        )
