"""Resolving film titles to TMDB ids.

Cinema listings in São Paulo are in Portuguese (Brazilian release titles, which often differ a
lot from a film's original/English title). Searching TMDB with `language=pt-BR&region=BR` finds
matches by their Brazilian release title, not just the original one — a plain English-only
search would miss most Portuguese-titled listings.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from film_bot.config import settings

TMDB_API_BASE = "https://api.themoviedb.org/3"


class TMDBError(RuntimeError):
    """Raised when a TMDB request fails outright (missing/bad key, network error, etc.)."""


@dataclass
class TMDBResult:
    tmdb_id: int
    title: str
    original_title: str
    release_year: int | None


def _make_client(**kwargs: object) -> httpx.Client:
    return httpx.Client(timeout=15.0, **kwargs)  # type: ignore[arg-type]


def _parse_result(item: dict) -> TMDBResult:
    release_date = item.get("release_date") or ""
    year_str = release_date[:4]
    return TMDBResult(
        tmdb_id=item["id"],
        title=item.get("title", ""),
        original_title=item.get("original_title", ""),
        release_year=int(year_str) if year_str.isdigit() else None,
    )


def search_movie(
    title: str, year: int | None = None, client: httpx.Client | None = None
) -> list[TMDBResult]:
    """Search TMDB for a movie by (typically Portuguese) title, optionally narrowed by year."""
    if not settings.tmdb_api_key:
        raise TMDBError("TMDB_API_KEY is not set - see .env.example")

    owns_client = client is None
    client = client or _make_client()
    try:
        params: dict[str, str | int] = {
            "api_key": settings.tmdb_api_key,
            "query": title,
            "language": "pt-BR",
            "region": "BR",
            "include_adult": "false",
        }
        if year:
            params["year"] = year
        resp = client.get(f"{TMDB_API_BASE}/search/movie", params=params)
        resp.raise_for_status()
        return [_parse_result(item) for item in resp.json().get("results", [])]
    finally:
        if owns_client:
            client.close()


def resolve_best_match(
    title: str, year: int | None = None, client: httpx.Client | None = None
) -> TMDBResult | None:
    """Pick the most likely match for a cinema listing.

    Prefers an exact release-year match (when the venue gives one), then a release year within
    one year of it — TMDB's `release_date` reflects a film's *original* release, which for
    Brazilian theatrical/festival dates often lags the original by up to a year, so an overly
    strict exact-year requirement would silently fall through to an unrelated top result instead
    of the correct film. Falls back to TMDB's top-ranked (most relevant/popular) result only when
    no year is given or nothing is close.
    """
    results = search_movie(title, year=year, client=client)
    if not results:
        return None
    if year:
        for result in results:
            if result.release_year == year:
                return result
        for result in results:
            if result.release_year is not None and abs(result.release_year - year) <= 1:
                return result
    return results[0]
