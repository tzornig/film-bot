"""One-off proof that the whole pipeline works end-to-end against real data.

Syncs both real Letterboxd watchlists into the DB (cached after the first run — see
film_bot/sync.py), fetches Cinemateca Brasileira's live programming, resolves each listing to a
TMDB id, and prints any matches. This is the step-4 checkpoint from the build plan, not the final
scheduled job — that's film_bot/pipeline.py, wired up in step 6 once WhatsApp notifications exist.

Run with: python scripts/demo_cinemateca_match.py
"""

from __future__ import annotations

from film_bot.db import get_connection, init_db
from film_bot.matcher import find_new_matches
from film_bot.models import MatchSubscriber, ResolvedScreening
from film_bot.scrapers.cinemateca import CinematecaScraper
from film_bot.sync import get_watchlist_tmdb_ids, sync_watchlist
from film_bot.tmdb import resolve_best_match

# Placeholder numbers - not real WhatsApp numbers yet (that's build step 5). They only need to be
# unique for this checkpoint.
SUBSCRIBERS = [
    {"whatsapp_number": "+000000000001", "display_name": "Thomas", "letterboxd_username": "tzornig"},
    {"whatsapp_number": "+000000000002", "display_name": "Girlfriend", "letterboxd_username": "acrowlookedatme"},
]


def _upsert_subscriber(conn, whatsapp_number: str, display_name: str) -> int:
    conn.execute(
        "INSERT INTO subscribers (whatsapp_number, display_name) VALUES (?, ?) "
        "ON CONFLICT(whatsapp_number) DO NOTHING",
        (whatsapp_number, display_name),
    )
    return conn.execute("SELECT id FROM subscribers WHERE whatsapp_number = ?", (whatsapp_number,)).fetchone()["id"]


def _upsert_watchlist_subscription(conn, subscriber_id: int, letterboxd_username: str) -> int:
    conn.execute(
        "INSERT INTO watchlist_subscriptions (subscriber_id, letterboxd_username) VALUES (?, ?) "
        "ON CONFLICT(subscriber_id, letterboxd_username) DO NOTHING",
        (subscriber_id, letterboxd_username),
    )
    return conn.execute(
        "SELECT id FROM watchlist_subscriptions WHERE subscriber_id = ? AND letterboxd_username = ?",
        (subscriber_id, letterboxd_username),
    ).fetchone()["id"]


def main() -> None:
    init_db()
    match_subscribers: list[MatchSubscriber] = []

    with get_connection() as conn:
        for sub in SUBSCRIBERS:
            subscriber_id = _upsert_subscriber(conn, sub["whatsapp_number"], sub["display_name"])
            watchlist_id = _upsert_watchlist_subscription(conn, subscriber_id, sub["letterboxd_username"])
            print(f"Syncing {sub['display_name']}'s watchlist ({sub['letterboxd_username']})...")
            newly_resolved = sync_watchlist(conn, watchlist_id, sub["letterboxd_username"])
            tmdb_ids = get_watchlist_tmdb_ids(conn, watchlist_id)
            print(f"  {len(tmdb_ids)} films resolved ({newly_resolved} newly fetched this run)")
            match_subscribers.append(MatchSubscriber(id=subscriber_id, watchlist_tmdb_ids=tmdb_ids))

    print("\nFetching Cinemateca Brasileira's current programming...")
    raw_screenings = CinematecaScraper().fetch_screenings()
    print(f"  {len(raw_screenings)} distinct runs listed\n")

    print("Resolving each listing to a TMDB id...")
    resolved: list[ResolvedScreening] = []
    with get_connection() as conn:
        for i, raw in enumerate(raw_screenings):
            # Prefer the venue's own tech-sheet data (original title + year) when available - a
            # bare local-language title alone can be confused with an unrelated, more popular
            # film sharing that title (see film_bot/tmdb.py's MIN_TITLE_SIMILARITY docstring).
            query_title = raw.original_title or raw.raw_title
            result = resolve_best_match(query_title, year=raw.film_year)
            if result is None:
                print(f"  could not resolve: {raw.raw_title!r}")
                canonical_title = None
            else:
                # Prefer the title as it actually appears on a Letterboxd watchlist (already
                # cached in `films` from syncing above) over TMDB's original_title, which for a
                # non-English film is that film's own native title (e.g. 愛のコリーダ), not the
                # English title a subscriber would recognize.
                cached = conn.execute(
                    "SELECT canonical_title FROM films WHERE tmdb_id = ?", (result.tmdb_id,)
                ).fetchone()
                canonical_title = cached["canonical_title"] if cached else result.original_title
            resolved.append(
                ResolvedScreening(
                    screening_id=i,  # a throwaway id for this one-off run, not a persisted DB id
                    venue_name=CinematecaScraper.name,
                    tmdb_id=result.tmdb_id if result else None,
                    raw_screening=raw,
                    canonical_title=canonical_title,
                )
            )

    matches = find_new_matches(resolved, match_subscribers, already_notified=set())

    print(f"\n{len(matches)} match(es) found:")
    with get_connection() as conn:
        for m in matches:
            name_row = conn.execute("SELECT display_name FROM subscribers WHERE id = ?", (m.subscriber_id,)).fetchone()
            name = name_row["display_name"] if name_row else m.subscriber_id
            dates = (
                str(m.run_start_date)
                if m.run_start_date == m.run_end_date
                else f"{m.run_start_date} to {m.run_end_date}"
            )
            print(f"  {name}: {m.film_title} at {m.venue_name}, {dates} -> {m.detail_url}")


if __name__ == "__main__":
    main()
