"""Resolving film titles to TMDB ids.

Cinema listings in São Paulo are in Portuguese (Brazilian release titles, which often differ a
lot from a film's original/English title). Searching TMDB with `language=pt-BR&region=BR` finds
matches by their Brazilian release title, not just the original one — a plain English-only
search would miss most Portuguese-titled listings.
"""

from __future__ import annotations

import difflib
import logging
import re
import time
import unicodedata
from dataclasses import dataclass

import httpx

from film_bot.config import settings

logger = logging.getLogger(__name__)

TMDB_API_BASE = "https://api.themoviedb.org/3"

# A scheduled run resolves dozens of titles in a row, so a single blip against TMDB is a routine
# event rather than an exceptional one - one read timeout mid-run used to abort the whole pipeline
# before any message went out (real failure, 2026-09-17). Retry the transient ones briefly, then
# give up on that *one* title and let the run continue.
TMDB_MAX_ATTEMPTS = 3
TMDB_RETRY_BACKOFF_SECONDS = 2.0

# How close a candidate's title has to be to the query to be trusted at all. TMDB's search ranks
# by general relevance/popularity, not title match quality - for an obscure or TMDB-unindexed
# title (common with repertory/experimental cinema) that can surface a completely unrelated but
# more popular film that merely shares a word (e.g. "LOST, LOST, LOST" -> "Lost Highway", found
# live against a real Cinemateca listing). Empirically, genuine matches score at or near 1.0 on
# at least one of {pt-BR title, original title} even for heavily retitled Brazilian releases
# (TMDB's own pt-BR title *is* the real marketing title), while the false positive above scored
# 0.385 - this threshold sits with a comfortable margin on both sides.
MIN_TITLE_SIMILARITY = 0.6


class TMDBError(RuntimeError):
    """Raised when a TMDB request fails outright (missing/bad key, network error, etc.).

    Every httpx failure is deliberately funnelled into this one type: callers resolve titles in a
    loop and want to skip just the one that failed, which they can only do if there is a single
    exception type to catch (see pipeline._scrape_and_resolve).
    """


@dataclass
class TMDBResult:
    tmdb_id: int
    title: str
    original_title: str
    release_year: int | None


def _make_client(**kwargs: object) -> httpx.Client:
    return httpx.Client(timeout=15.0, **kwargs)  # type: ignore[arg-type]


def _is_retryable(exc: httpx.HTTPError) -> bool:
    """Whether a failed request is worth repeating: a timeout or connection blip, or a server-side
    error/rate-limit. A 4xx other than 429 (bad key, malformed query) would fail identically on
    every retry, so it is surfaced immediately instead."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status == 429 or status >= 500
    return isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError))


def _get_with_retries(client: httpx.Client, url: str, params: dict) -> httpx.Response:
    for attempt in range(1, TMDB_MAX_ATTEMPTS + 1):
        try:
            resp = client.get(url, params=params)
            resp.raise_for_status()
            return resp
        except httpx.HTTPError as exc:
            if attempt == TMDB_MAX_ATTEMPTS or not _is_retryable(exc):
                raise TMDBError(f"TMDB request failed ({type(exc).__name__}): {exc}") from exc
            delay = TMDB_RETRY_BACKOFF_SECONDS * attempt
            logger.warning(
                "TMDB request failed (attempt %d/%d), retrying in %.1fs: %s",
                attempt, TMDB_MAX_ATTEMPTS, delay, exc,
            )
            time.sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover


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
        resp = _get_with_retries(client, f"{TMDB_API_BASE}/search/movie", params)
        return [_parse_result(item) for item in resp.json().get("results", [])]
    finally:
        if owns_client:
            client.close()


def _normalize_title(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[^a-z0-9 ]", " ", text.lower())
    return re.sub(r"\s+", " ", text).strip()


def _title_similarity(query: str, result: TMDBResult) -> float:
    """Best-case similarity between the query and either of the candidate's titles.

    Combines a character-level ratio with word-overlap (Jaccard), taking the *minimum* of the
    two for each candidate title. Character ratio alone over-scores a short, repetitive query
    against any longer title sharing one common word — "LOST, LOST, LOST" scored 0.62 against
    "The Lost Bus" on that measure alone (found live, a real false positive after the first fix
    attempt only guarded against a different wrong match). Word overlap alone would unfairly
    penalize titles that legitimately differ by punctuation or a subtitle. Requiring both to
    agree keeps genuine matches — which score ~1.0 on both, since TMDB's own pt-BR title
    generally *is* the venue's listed title — while rejecting incidental word-sharing between
    otherwise unrelated films.
    """
    query_n = _normalize_title(query)
    query_tokens = set(query_n.split())
    best = 0.0
    for candidate_title in (result.title, result.original_title):
        candidate_n = _normalize_title(candidate_title)
        if not candidate_n:
            continue
        char_ratio = difflib.SequenceMatcher(None, query_n, candidate_n).ratio()
        candidate_tokens = set(candidate_n.split())
        union = query_tokens | candidate_tokens
        jaccard = len(query_tokens & candidate_tokens) / len(union) if union else 0.0
        best = max(best, min(char_ratio, jaccard))
    return best


def fetch_directors(tmdb_id: int, client: httpx.Client | None = None) -> set[str]:
    """A film's directors, as normalized names (see _normalize_title) for comparison."""
    if not settings.tmdb_api_key:
        raise TMDBError("TMDB_API_KEY is not set - see .env.example")

    owns_client = client is None
    client = client or _make_client()
    try:
        resp = _get_with_retries(
            client, f"{TMDB_API_BASE}/movie/{tmdb_id}/credits", {"api_key": settings.tmdb_api_key}
        )
        return {
            _normalize_title(member.get("name", ""))
            for member in resp.json().get("crew", [])
            if member.get("job") == "Director"
        }
    finally:
        if owns_client:
            client.close()


def resolve_best_match(
    title: str,
    year: int | None = None,
    director: str | None = None,
    client: httpx.Client | None = None,
) -> TMDBResult | None:
    """Pick the most likely match for a cinema listing, or None if nothing is trustworthy.

    First discards any candidate whose title isn't actually close to the query (see
    MIN_TITLE_SIMILARITY) — TMDB will happily return *a* top result by relevance/popularity even
    when nothing it has is really a match, and treating that as a match would misidentify what's
    screening. Among what's left, prefers an exact release-year match (when the venue gives one),
    then a release year within one year of it — TMDB's `release_date` reflects a film's
    *original* release, which for Brazilian theatrical/festival dates often lags by up to a year.
    Falls back to the top-ranked plausible result only when no year is given or nothing is close.

    When the venue names the director (comma-separated for co-directors), the pick must also
    share one with TMDB's credits, or nothing is returned. A generic retrospective title with no
    year ("A Despedida", "Você e Eu") otherwise resolves to whichever recent film shares it -
    found live in a Larisa Shepitko retrospective, where both matched the wrong decade.

    TMDB's search treats `year` as a hard filter, and a venue's year can be off by one from
    TMDB's (IMS lists Papaya as 2025, TMDB as 2026), so a year-filtered search that finds nothing
    is retried without it - the year then only orders the candidates.
    """
    match = _pick(title, search_movie(title, year=year, client=client), year, director, client)
    if match is None and year:
        match = _pick(title, search_movie(title, client=client), year, director, client)
    return match


def _pick(
    title: str,
    results: list[TMDBResult],
    year: int | None,
    director: str | None,
    client: httpx.Client | None,
) -> TMDBResult | None:
    plausible = [r for r in results if _title_similarity(title, r) >= MIN_TITLE_SIMILARITY]
    if year:
        exact = [r for r in plausible if r.release_year == year]
        close = [
            r for r in plausible
            if r.release_year is not None and r.release_year != year and abs(r.release_year - year) <= 1
        ]
        plausible = exact + close + [r for r in plausible if r not in exact and r not in close]
    if not director:
        return plausible[0] if plausible else None

    wanted = {_normalize_title(name) for name in director.split(",") if name.strip()}
    for result in plausible:
        if wanted & fetch_directors(result.tmdb_id, client=client):
            return result
    return None
