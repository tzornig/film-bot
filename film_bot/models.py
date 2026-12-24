"""Shared dataclasses used across scraping, matching, and notification."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

# RawScreening.source for a session read from Cinema em SP (scrapers/newsletter.py).
NEWSLETTER = "newsletter"
# And for one read from the Mostra SP's programme (scrapers/mostra.py).
MOSTRA = "mostra"


@dataclass
class RawScreening:
    """One film's run at a venue, as scraped from that venue's programming page.

    Scrapers should group same-film listings into a single run (one entry with multiple
    showtimes) rather than emitting one RawScreening per showtime — otherwise a two-week run
    would generate a separate notification for every single showtime.
    """

    venue_slug: str
    raw_title: str
    showtimes: list[datetime]
    detail_url: str | None = None
    run_start_date: date | None = None
    run_end_date: date | None = None
    # From a venue's own tech sheet, when available - resolving by original title + year is far
    # more reliable than the bare (often generic) local-language title alone. See cinemateca.py.
    original_title: str | None = None
    film_year: int | None = None
    # Comma-separated when co-directed. Lets TMDB resolution reject a same-titled film by someone
    # else, which a bare title (and no year) can't - see tmdb.resolve_best_match.
    director: str | None = None
    # A venue-side id for the run, for sources that only list upcoming showtimes: there the
    # earliest listed date advances every day, so keying on it would look like a new run (and
    # re-notify) daily. See ingresso.py.
    run_id: str | None = None
    # Text the venue prints next to the title, e.g. Sesc's "Dir. Érico Rassi, Brasil, 2024" - the
    # listing cleaner reads a printed year/director from it.
    context: str | None = None
    # Set by listing_cleaner.py: the title with series/event wrappers removed ("Cineclubinho:
    # Zarafa" -> "Zarafa"), used to search TMDB. raw_title stays as printed, since it keys the
    # screening's row - and so which subscribers were already notified about it.
    search_title: str | None = None
    # The LLM's guess at the original title, unverified: only ever a last-resort TMDB query, never
    # trusted ahead of the listing's own title (an LLM swaps in an older film by the same director
    # for recent ones - "O Convite" came back as "Don't Worry Darling" in testing).
    original_title_hint: str | None = None
    # Where it was read when that isn't the venue's own site (NEWSLETTER, MOSTRA), else None.
    source: str | None = None
    # The cinema's name, from a source that covers many of them (MOSTRA) and so isn't named after the
    # one the session is in; venue_slug is then that cinema's too.
    venue_name: str | None = None

    def dedup_key(self) -> str:
        """Stable key identifying this run, so re-scraping it updates in place, not duplicates."""
        if self.run_id:
            return f"{self.venue_slug}:{self.raw_title.strip().lower()}:id={self.run_id}"
        start = self.run_start_date or (self.showtimes[0].date() if self.showtimes else None)
        return f"{self.venue_slug}:{self.raw_title.strip().lower()}:{start}"


@dataclass
class LetterboxdEntry:
    """One film on a Letterboxd watchlist, before TMDB resolution."""

    slug: str
    title: str
    year: int | None


@dataclass
class Watchlist:
    """A Letterboxd watchlist as read in one go."""

    entries: list[LetterboxdEntry]
    total: int | None  # how many films Letterboxd says it holds; None when the page didn't say

    @property
    def complete(self) -> bool:
        """Whether every film was read, so one that's missing here really has left the list."""
        return self.total is not None and len({entry.slug for entry in self.entries}) >= self.total


@dataclass
class ResolvedScreening:
    """A RawScreening once its raw_title has been resolved to a TMDB id (or not)."""

    screening_id: int
    venue_name: str
    tmdb_id: int | None
    raw_screening: RawScreening
    canonical_title: str | None = None  # prefer this (e.g. TMDB's title) for display when known


@dataclass
class WatchlistSource:
    """One Letterboxd watchlist a subscriber follows - their own, or someone else's they've
    opted into (e.g. a partner's) - so a match can say whose list it came from."""

    owner_display_name: str
    is_own: bool
    tmdb_ids: set[int]


@dataclass
class MatchSubscriber:
    """The minimal view of a subscriber the matcher needs: who they are and what they want."""

    id: int
    watchlists: list[WatchlistSource]


@dataclass
class Match:
    """A screening that matches a subscriber's watchlist and hasn't been notified yet."""

    subscriber_id: int
    # Whose watchlist produced this match - the subscriber's own takes priority over a followed
    # watchlist when a film happens to be on both (see matcher._find_matching_source).
    watchlist_owner_display_name: str
    is_own_watchlist: bool
    screening_id: int
    tmdb_id: int
    film_title: str
    # The title the cinema prints, which is usually the pt-BR one - film_title is whatever the
    # subscriber's watchlist calls it. The digest shows both (see digest._title).
    listing_title: str
    venue_name: str
    run_start_date: date | None
    run_end_date: date | None
    showtimes: list[datetime]
    detail_url: str | None
    # The other watchlists this film is also on, when it's on more than one - a film on both the
    # subscriber's own list and a followed one says so (see digest._source).
    also_on_display_names: list[str] = field(default_factory=list)
    source: str | None = None  # RawScreening.source
