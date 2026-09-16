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
from film_bot.models import MatchSubscriber, ResolvedScreening, WatchlistSource
from film_bot.scrapers.cinemateca import CinematecaScraper
from film_bot.sync import get_watchlist_tmdb_ids, sync_watchlist
from film_bot.tmdb import resolve_best_match

# Thomas's number is real (WhatsApp production pipeline confirmed working 2026-09-15).
# Girlfriend's is still a placeholder - only needs to be unique for this checkpoint until we have
# her real WhatsApp number.
# `follows_letterboxd_username` opts a subscriber into a second, followed watchlist (e.g. a
# partner's) alongside their own - matches from it are labelled with that person's display_name.
SUBSCRIBERS = [
    {
        "whatsapp_number": "5511988887777",
        "display_name": "Thomas",
        "letterboxd_username": "tzornig",
        "follows_letterboxd_username": "acrowlookedatme",
    },
    {
        "whatsapp_number": "+000000000002",
        "display_name": "Giulia",
        "letterboxd_username": "acrowlookedatme",
        "follows_letterboxd_username": "tzornig",
    },
]
_DISPLAY_NAME_BY_USERNAME = {s["letterboxd_username"]: s["display_name"] for s in SUBSCRIBERS}


def _upsert_subscriber(conn, whatsapp_number: str, display_name: str) -> int:
    conn.execute(
        "INSERT INTO subscribers (whatsapp_number, display_name) VALUES (?, ?) "
        "ON CONFLICT(whatsapp_number) DO NOTHING",
        (whatsapp_number, display_name),
    )
    return conn.execute("SELECT id FROM subscribers WHERE whatsapp_number = ?", (whatsapp_number,)).fetchone()["id"]


def _upsert_watchlist_subscription(conn, subscriber_id: int, letterboxd_username: str, is_own: bool) -> int:
    conn.execute(
        "INSERT INTO watchlist_subscriptions (subscriber_id, letterboxd_username, is_own) VALUES (?, ?, ?) "
        "ON CONFLICT(subscriber_id, letterboxd_username) DO UPDATE SET is_own = excluded.is_own",
        (subscriber_id, letterboxd_username, int(is_own)),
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

            own_watchlist_id = _upsert_watchlist_subscription(conn, subscriber_id, sub["letterboxd_username"], is_own=True)
            print(f"Syncing {sub['display_name']}'s watchlist ({sub['letterboxd_username']})...")
            newly_resolved = sync_watchlist(conn, own_watchlist_id, sub["letterboxd_username"])
            own_ids = get_watchlist_tmdb_ids(conn, own_watchlist_id)
            print(f"  {len(own_ids)} films resolved ({newly_resolved} newly fetched this run)")
            watchlists = [WatchlistSource(owner_display_name="you", is_own=True, tmdb_ids=own_ids)]

            followed_username = sub.get("follows_letterboxd_username")
            if followed_username:
                followed_watchlist_id = _upsert_watchlist_subscription(
                    conn, subscriber_id, followed_username, is_own=False
                )
                print(f"Syncing followed watchlist ({followed_username})...")
                sync_watchlist(conn, followed_watchlist_id, followed_username)
                followed_ids = get_watchlist_tmdb_ids(conn, followed_watchlist_id)
                owner_name = _DISPLAY_NAME_BY_USERNAME.get(followed_username, followed_username)
                watchlists.append(WatchlistSource(owner_display_name=owner_name, is_own=False, tmdb_ids=followed_ids))

            match_subscribers.append(MatchSubscriber(id=subscriber_id, watchlists=watchlists))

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
            source = "own list" if m.is_own_watchlist else f"{m.watchlist_owner_display_name}'s list"
            print(f"  {name} ({source}): {m.film_title} at {m.venue_name}, {dates} -> {m.detail_url}")


if __name__ == "__main__":
    main()
