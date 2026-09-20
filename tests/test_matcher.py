"""Tests for the pure matching logic — synthetic inputs only, no DB or network."""

from datetime import date, datetime

from film_bot.matcher import find_new_matches
from film_bot.models import MatchSubscriber, RawScreening, ResolvedScreening, WatchlistSource


def _screening(screening_id: int, tmdb_id: int | None, title: str = "Some Film") -> ResolvedScreening:
    raw = RawScreening(
        venue_slug="cinemateca-brasileira",
        raw_title=title,
        showtimes=[datetime(2026, 9, 12, 20, 0)],
        detail_url="https://example.org/film",
        run_start_date=date(2026, 9, 12),
        run_end_date=date(2026, 9, 12),
    )
    return ResolvedScreening(
        screening_id=screening_id, venue_name="Cinemateca Brasileira", tmdb_id=tmdb_id, raw_screening=raw
    )


def _own_watchlist(*tmdb_ids: int) -> WatchlistSource:
    return WatchlistSource(owner_display_name="you", is_own=True, tmdb_ids=set(tmdb_ids))


def _subscriber(id_: int, *tmdb_ids: int) -> MatchSubscriber:
    return MatchSubscriber(id=id_, watchlists=[_own_watchlist(*tmdb_ids)])


def test_matches_a_subscriber_whose_watchlist_contains_the_film():
    screening = _screening(screening_id=1, tmdb_id=331482)
    subscriber = _subscriber(10, 331482)

    matches = find_new_matches([screening], [subscriber], already_notified=set())

    assert len(matches) == 1
    assert matches[0].subscriber_id == 10
    assert matches[0].screening_id == 1
    assert matches[0].is_own_watchlist is True
    assert matches[0].watchlist_owner_display_name == "you"


def test_no_match_when_film_is_not_on_the_watchlist():
    screening = _screening(screening_id=1, tmdb_id=331482)
    subscriber = _subscriber(10, 999)

    matches = find_new_matches([screening], [subscriber], already_notified=set())

    assert matches == []


def test_unresolved_tmdb_id_never_matches_and_does_not_crash():
    screening = _screening(screening_id=1, tmdb_id=None)
    subscriber = _subscriber(10, 331482)

    matches = find_new_matches([screening], [subscriber], already_notified=set())

    assert matches == []


def test_already_notified_pair_does_not_refire():
    screening = _screening(screening_id=1, tmdb_id=331482)
    subscriber = _subscriber(10, 331482)

    matches = find_new_matches([screening], [subscriber], already_notified={(10, 1)})

    assert matches == []


def test_two_subscribers_only_the_matching_one_gets_notified():
    screening = _screening(screening_id=1, tmdb_id=331482)
    matching = _subscriber(10, 331482)
    non_matching = _subscriber(20, 999)

    matches = find_new_matches([screening], [matching, non_matching], already_notified=set())

    assert [m.subscriber_id for m in matches] == [10]


def test_match_on_a_followed_watchlist_names_its_owner():
    screening = _screening(screening_id=1, tmdb_id=331482)
    subscriber = MatchSubscriber(
        id=10,
        watchlists=[
            _own_watchlist(999),
            WatchlistSource(owner_display_name="Camila", is_own=False, tmdb_ids={331482}),
        ],
    )

    matches = find_new_matches([screening], [subscriber], already_notified=set())

    assert len(matches) == 1
    assert matches[0].is_own_watchlist is False
    assert matches[0].watchlist_owner_display_name == "Camila"


def test_film_on_both_own_and_followed_watchlist_prefers_own():
    screening = _screening(screening_id=1, tmdb_id=331482)
    subscriber = MatchSubscriber(
        id=10,
        watchlists=[
            _own_watchlist(331482),
            WatchlistSource(owner_display_name="Camila", is_own=False, tmdb_ids={331482}),
        ],
    )

    matches = find_new_matches([screening], [subscriber], already_notified=set())

    assert len(matches) == 1
    assert matches[0].is_own_watchlist is True
    assert matches[0].watchlist_owner_display_name == "you"


def test_a_film_on_the_subscribers_own_and_a_followed_list_is_reported_as_on_both():
    screening = ResolvedScreening(
        screening_id=1, venue_name="CineSesc", tmdb_id=42,
        raw_screening=RawScreening(venue_slug="cinesesc", raw_title="Limite", showtimes=[]),
        canonical_title="Limite",
    )
    subscriber = MatchSubscriber(
        id=1,
        watchlists=[
            WatchlistSource(owner_display_name="you", is_own=True, tmdb_ids={42}),
            WatchlistSource(owner_display_name="Giulia", is_own=False, tmdb_ids={42}),
        ],
    )

    matches = find_new_matches([screening], [subscriber], already_notified=set())

    assert len(matches) == 1
    assert matches[0].is_own_watchlist is True
    assert matches[0].also_on_display_names == ["Giulia"]
