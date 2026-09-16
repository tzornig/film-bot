"""Matching screenings against watchlists.

A pure function over already-resolved data — no DB or network access here — so it's cheap to
unit test with synthetic inputs and reusable by both a one-off console check and the real
scheduled pipeline.
"""

from __future__ import annotations

from film_bot.models import Match, MatchSubscriber, ResolvedScreening, WatchlistSource


def _find_matching_source(subscriber: MatchSubscriber, tmdb_id: int) -> WatchlistSource | None:
    """Which of a subscriber's watchlists (if any) has this film — their own takes priority over
    a followed watchlist when a film happens to be on both, since "it's on your list" is more
    relevant to them than "it's on someone else's list" even if also true."""
    own = next((w for w in subscriber.watchlists if w.is_own), None)
    if own is not None and tmdb_id in own.tmdb_ids:
        return own
    for watchlist in subscriber.watchlists:
        if not watchlist.is_own and tmdb_id in watchlist.tmdb_ids:
            return watchlist
    return None


def find_new_matches(
    screenings: list[ResolvedScreening],
    subscribers: list[MatchSubscriber],
    already_notified: set[tuple[int, int]],
) -> list[Match]:
    """Screenings x watchlists -> matches nobody has been notified about yet.

    `already_notified` is the set of (subscriber_id, screening_id) pairs already sent, so a
    scheduled re-run doesn't re-notify about a screening it already reported. A screening whose
    title never resolved to a TMDB id is skipped, not an error — an unresolved title is a normal,
    expected outcome (logged elsewhere), not a bug in matching.
    """
    matches: list[Match] = []
    for screening in screenings:
        if screening.tmdb_id is None:
            continue
        for subscriber in subscribers:
            source = _find_matching_source(subscriber, screening.tmdb_id)
            if source is None:
                continue
            if (subscriber.id, screening.screening_id) in already_notified:
                continue
            raw = screening.raw_screening
            matches.append(
                Match(
                    subscriber_id=subscriber.id,
                    watchlist_owner_display_name=source.owner_display_name,
                    is_own_watchlist=source.is_own,
                    screening_id=screening.screening_id,
                    tmdb_id=screening.tmdb_id,
                    film_title=screening.canonical_title or raw.raw_title,
                    venue_name=screening.venue_name,
                    run_start_date=raw.run_start_date,
                    run_end_date=raw.run_end_date,
                    showtimes=raw.showtimes,
                    detail_url=raw.detail_url,
                )
            )
    return matches
