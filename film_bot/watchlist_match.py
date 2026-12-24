"""Matching screenings against the films on subscribers' watchlists.

TMDB search has to pick one film out of all of TMDB from a venue's listed title, and it misses
(or refuses, rightly) whenever that title isn't close to how TMDB names the film. But the pipeline
never needs to know what *every* screening is - only whether it's one of the few hundred films
someone has on their watchlist. This is that narrower question: compare a screening that search
couldn't place against every name TMDB has for each watchlist film (pt-BR, original, English and
alternative titles), with the year and director as corroboration.

On 2026-09-18 this recovered three live misses, all on real watchlists: "Um Cão Andaluz" (TMDB's
own pt-BR title for Un Chien Andalou), "Limite", and IMS's misspelled "A Ascenção" (TMDB: "A
Ascensão", The Ascent).
"""

from __future__ import annotations

import difflib
import logging
import sqlite3
import time
from dataclasses import dataclass

import httpx

from film_bot.tmdb import TMDBError, directors_agree, fetch_film_details, normalize_title, split_director_names

logger = logging.getLogger(__name__)

# How close a listed title must be to one of a watchlist film's titles to count at all, when the
# year or director backs it up. Character-level only: unlike TMDB search (see tmdb._title_similarity)
# the candidates are a small set of films someone wants to see, not all of TMDB, so the word-overlap
# guard against incidental matches isn't needed - and it would reject a one-letter typo like
# "Ascenção"/"Ascensão" (0.9 here) outright.
MIN_SIMILARITY = 0.85

# An exact title is trusted without corroboration - but not a very short one, where exact
# collisions between different films are too easy.
MIN_UNCORROBORATED_LENGTH = 4

# TMDB allows ~40 requests/s; this keeps a cold start (hundreds of watchlist films) well under it.
DETAILS_REQUEST_DELAY_SECONDS = 0.05


@dataclass
class WatchlistFilm:
    film_id: int
    tmdb_id: int
    canonical_title: str
    year: int | None
    titles: set[str]
    directors: set[str]


def ensure_film_details(conn: sqlite3.Connection) -> int:
    """Fetch and store titles/directors for every watchlist film that doesn't have them yet.

    Each film is fetched once ever. A film whose fetch fails is simply retried next run - it just
    can't be matched this way until then. Returns how many films were fetched.
    """
    missing = conn.execute(
        "SELECT DISTINCT films.id, films.tmdb_id FROM watchlist_films "
        "JOIN films ON films.id = watchlist_films.film_id "
        "WHERE films.id NOT IN (SELECT film_id FROM film_details_fetched)"
    ).fetchall()
    if missing:
        logger.info("fetching TMDB titles/directors for %d watchlist film(s)", len(missing))

    fetched = 0
    with httpx.Client(timeout=15.0) as client:
        for row in missing:
            try:
                details = fetch_film_details(row["tmdb_id"], client=client)
            except TMDBError as exc:
                logger.warning("TMDB details failed for tmdb_id %d: %s", row["tmdb_id"], exc)
                continue
            conn.executemany(
                "INSERT OR IGNORE INTO film_titles (film_id, title) VALUES (?, ?)",
                [(row["id"], title) for title in details.titles],
            )
            conn.executemany(
                "INSERT OR IGNORE INTO film_directors (film_id, name) VALUES (?, ?)",
                [(row["id"], name) for name in details.directors],
            )
            if details.year:
                conn.execute("UPDATE films SET year = COALESCE(year, ?) WHERE id = ?", (details.year, row["id"]))
            conn.execute("INSERT OR IGNORE INTO film_details_fetched (film_id) VALUES (?)", (row["id"],))
            conn.commit()  # a long cold start keeps what it has if interrupted
            fetched += 1
            time.sleep(DETAILS_REQUEST_DELAY_SECONDS)
    return fetched


def load_watchlist_films(conn: sqlite3.Connection) -> list[WatchlistFilm]:
    """Every film on any synced watchlist, with its stored titles and directors."""
    films = {
        row["id"]: WatchlistFilm(
            film_id=row["id"],
            tmdb_id=row["tmdb_id"],
            canonical_title=row["canonical_title"],
            year=row["year"],
            titles={normalize_title(row["canonical_title"])} - {""},
            directors=set(),
        )
        for row in conn.execute(
            "SELECT DISTINCT films.id, films.tmdb_id, films.canonical_title, films.year "
            "FROM watchlist_films JOIN films ON films.id = watchlist_films.film_id"
        )
    }
    for row in conn.execute("SELECT film_id, title FROM film_titles"):
        if row["film_id"] in films:
            films[row["film_id"]].titles.add(row["title"])
    for row in conn.execute("SELECT film_id, name FROM film_directors"):
        if row["film_id"] in films:
            films[row["film_id"]].directors.add(row["name"])
    return list(films.values())


def _best_similarity(queries: list[str], titles: set[str]) -> float:
    """The closest pair's similarity, or 0 if none reaches MIN_SIMILARITY. The quick ratios are upper
    bounds on the real one, so they rule out nearly every pair at a fraction of the cost - which a
    festival's hundreds of films against every watchlist title needs."""
    best = 0.0
    for title in titles:
        matcher = difflib.SequenceMatcher(None, b=title)  # it keeps what it works out about b
        for query in queries:
            matcher.set_seq1(query)
            if matcher.real_quick_ratio() >= MIN_SIMILARITY and matcher.quick_ratio() >= MIN_SIMILARITY:
                best = max(best, matcher.ratio())
    return best if best >= MIN_SIMILARITY else 0.0


def match_watchlist_film(
    films: list[WatchlistFilm],
    titles: list[str | None],
    year: int | None = None,
    director: str | None = None,
) -> WatchlistFilm | None:
    """The watchlist film a listing is, or None if no film is a confident, unambiguous match.

    `titles` are what the venue calls it (listed and, if given, original). A candidate is ruled
    out if the venue's year is more than a year off TMDB's, or if both sides name directors and
    none agree. Among the rest, an exact title match is enough; a near one (>= MIN_SIMILARITY)
    also needs the year or director to agree. If two different films tie for the best score,
    nothing is returned - an ambiguous match isn't worth a wrong alert.
    """
    queries = [q for q in (normalize_title(t) for t in titles if t) if q]
    if not queries:
        return None
    wanted_directors = split_director_names(director)

    scored: list[tuple[float, WatchlistFilm]] = []
    for film in films:
        similarity = _best_similarity(queries, film.titles)
        if similarity < MIN_SIMILARITY:
            continue
        year_agrees = year is not None and film.year is not None and abs(year - film.year) <= 1
        year_conflicts = year is not None and film.year is not None and abs(year - film.year) > 1
        director_agrees = directors_agree(wanted_directors, film.directors)
        director_conflicts = bool(wanted_directors) and bool(film.directors) and not director_agrees
        if year_conflicts or director_conflicts:
            continue
        corroborated = year_agrees or director_agrees
        exact_enough = any(q in film.titles and len(q) >= MIN_UNCORROBORATED_LENGTH for q in queries)
        if corroborated or exact_enough:
            scored.append((similarity, film))

    if not scored:
        return None
    scored.sort(key=lambda pair: pair[0], reverse=True)
    best_score, best = scored[0]
    if any(score == best_score and film.film_id != best.film_id for score, film in scored[1:]):
        logger.info("ambiguous watchlist match for %r: skipping", titles)
        return None
    return best
