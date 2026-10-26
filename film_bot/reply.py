"""Answering a subscriber who texts the bot: every upcoming screening on their lists, as free text.

Since 2026-10-04 Meta has dropped every digest *template* to Thomas (131049, the per-person
marketing limit - and it applies even inside his 24-hour window, seen 2026-10-17). Free-form text
isn't subject to it, but may only be sent within 24 hours of the subscriber's own message. So a
message to the bot is answered straight away with what's on now, and the next morning's digest
goes out as text too (pipeline.window_open).

Works from what the last pipeline run stored - no scraping - so it answers in a second or two.
Everything listed counts as notified, so the morning digest doesn't repeat it.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import sqlite3
import threading
from datetime import date, datetime, timedelta
from pathlib import Path

from film_bot import digest, page
from film_bot.matcher import find_new_matches
from film_bot.models import Match, RawScreening, ResolvedScreening
from film_bot.notifier import NotifierError, send_page_text, send_text
from film_bot.pipeline import digits, load_match_subscribers, record_notification, record_sent_message

logger = logging.getLogger(__name__)

TEXT_REPLY = "text:reply"
REPLY_INTRO = "Filmes das suas listas em cartaz agora"
NOTHING_ON = (
    "Nenhum filme das suas listas está em cartaz agora nos cinemas que acompanho. "
    "Aviso assim que algum entrar."
)
# Several messages in a row get one answer, not one each.
REPLY_COOLDOWN = timedelta(minutes=10)
# The pipeline can hold the DB's write lock for minutes mid-scrape. This runs on its own thread,
# so it can afford to wait that out rather than leave the message unanswered.
DB_TIMEOUT_SECONDS = 300

# The webhook handles requests on several threads; one reply at a time keeps the cooldown honest.
_lock = threading.Lock()


def _subscriber(conn: sqlite3.Connection, from_number: str) -> sqlite3.Row | None:
    for row in conn.execute("SELECT id, whatsapp_number FROM subscribers WHERE active = 1"):
        if digits(row["whatsapp_number"]) == digits(from_number):
            return row
    return None


def _replied_recently(conn: sqlite3.Connection, subscriber_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sent_messages WHERE subscriber_id = ? AND template = ? AND sent_at >= datetime('now', ?)",
        (subscriber_id, TEXT_REPLY, f"-{int(REPLY_COOLDOWN.total_seconds())} seconds"),
    ).fetchone()
    return row is not None


def upcoming_screenings(conn: sqlite3.Connection, today: date) -> tuple[list[ResolvedScreening], dict[int, list[int]]]:
    """Every stored screening of a known film with sessions from today on, merged into one per
    film per cinema, plus each merged screening's id -> all the screening ids it stands for.

    Merged because the DB keeps every run it has ever seen: a venue whose listing's start date
    moved has an older row for the same run, which would otherwise be listed twice.
    """
    rows = conn.execute(
        "SELECT s.id, s.raw_title, s.run_start_date, s.run_end_date, s.showtimes, s.detail_url, "
        "v.id AS venue_id, v.slug, v.name, f.id AS film_id, f.tmdb_id, f.canonical_title "
        "FROM screenings s JOIN venues v ON v.id = s.venue_id JOIN films f ON f.id = s.film_id "
        "WHERE COALESCE(s.run_end_date, s.run_start_date) >= ? ORDER BY s.id",
        (today.isoformat(),),
    ).fetchall()

    merged: dict[tuple[int, int], dict] = {}
    for row in rows:
        start = date.fromisoformat(row["run_start_date"]) if row["run_start_date"] else today
        end = date.fromisoformat(row["run_end_date"]) if row["run_end_date"] else start
        showtimes = sorted(datetime.fromisoformat(s) for s in json.loads(row["showtimes"] or "[]"))
        ahead = [s for s in showtimes if s.date() >= today]
        # Where every session is listed, what's left starts at the next one; where only some are
        # (CineSesc lists a run's first), the run is only known to go on from today.
        complete = bool(showtimes) and showtimes[0].date() == start and showtimes[-1].date() == end
        start = ahead[0].date() if complete and ahead else max(start, today)
        entry = merged.setdefault(
            (row["venue_id"], row["film_id"]), {"rows": [], "start": start, "end": end, "showtimes": set()}
        )
        entry["rows"].append(row)
        entry["start"] = min(entry["start"], start)
        entry["end"] = max(entry["end"], end)
        entry["showtimes"].update(ahead)

    screenings, ids = [], {}
    for entry in merged.values():
        latest = entry["rows"][-1]
        screenings.append(
            ResolvedScreening(
                screening_id=latest["id"],
                venue_name=latest["name"],
                tmdb_id=latest["tmdb_id"],
                canonical_title=latest["canonical_title"],
                raw_screening=RawScreening(
                    venue_slug=latest["slug"],
                    raw_title=latest["raw_title"],
                    showtimes=sorted(entry["showtimes"]),
                    detail_url=latest["detail_url"],
                    run_start_date=entry["start"],
                    run_end_date=entry["end"],
                ),
            )
        )
        ids[latest["id"]] = [row["id"] for row in entry["rows"]]
    return screenings, ids


def current_matches(conn: sqlite3.Connection, subscriber_id: int, today: date) -> tuple[list[Match], dict[int, list[int]]]:
    screenings, ids = upcoming_screenings(conn, today)
    subscribers = [s for s in load_match_subscribers(conn) if s.id == subscriber_id]
    return find_new_matches(screenings, subscribers, already_notified=set()), ids


def reply_to_inbound(db_path: Path, from_number: str, today: date | None = None) -> bool:
    """Answer a message from `from_number` with that subscriber's current matches. False when
    nothing was sent: not a subscriber, answered moments ago, or the send failed."""
    today = today or date.today()
    with _lock:
        conn = sqlite3.connect(db_path, timeout=DB_TIMEOUT_SECONDS)
        conn.row_factory = sqlite3.Row
        try:
            subscriber = _subscriber(conn, from_number)
            if subscriber is None:
                logger.info("inbound message from a number that isn't a subscriber, not answered")
                return False
            if _replied_recently(conn, subscriber["id"]):
                logger.info("subscriber %d answered under %s ago, not again", subscriber["id"], REPLY_COOLDOWN)
                return False

            matches, ids = current_matches(conn, subscriber["id"], today)
            body = digest.format_text(matches, REPLY_INTRO, today) if matches else NOTHING_ON
            try:
                if matches:
                    url = page.page_url(page.ensure_token(conn, subscriber["id"]))
                    wamid = send_page_text(subscriber["whatsapp_number"], body, url)
                else:
                    wamid = send_text(subscriber["whatsapp_number"], body)
            except NotifierError as exc:
                logger.error("failed to answer subscriber %d: %s", subscriber["id"], exc)
                return False
            screening_ids = [i for m in matches for i in ids[m.screening_id]]
            logger.info(
                "answered subscriber %d with %d film(s) (wamid=%s, screenings=%s)",
                subscriber["id"], len({m.tmdb_id for m in matches}), wamid, screening_ids,
            )
            record_sent_message(conn, wamid, subscriber["id"], TEXT_REPLY, body)
            for match in matches:
                for screening_id in ids[match.screening_id]:
                    record_notification(conn, dataclasses.replace(match, screening_id=screening_id))
            return True
        finally:
            conn.close()
