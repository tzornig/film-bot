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


def normalize_title(text: str) -> str:
    """Lowercase, accent-free, punctuation-free text for comparing titles and names."""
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
    query_n = normalize_title(query)
    query_tokens = set(query_n.split())
    best = 0.0
    for candidate_title in (result.title, result.original_title):
        candidate_n = normalize_title(candidate_title)
        if not candidate_n:
            continue
        char_ratio = difflib.SequenceMatcher(None, query_n, candidate_n).ratio()
        candidate_tokens = set(candidate_n.split())
        union = query_tokens | candidate_tokens
        jaccard = len(query_tokens & candidate_tokens) / len(union) if union else 0.0
        best = max(best, min(char_ratio, jaccard))
    return best


# How alike two normalized director names must be to count as the same person: venues and TMDB
# spell names differently ("Silvio Back" / "Sylvio Back" scores 0.91), while different people
# rarely come this close.
MIN_DIRECTOR_NAME_SIMILARITY = 0.85

_DIRECTOR_SEPARATORS_RE = re.compile(r"[,;:()/]|\s+e\s+|\s+and\s+|\s+&\s+")


def split_director_names(raw: str | None) -> set[str]:
    """A venue's free-text director field -> normalized individual names. Handles co-directors
    ("A, B", "A e B") and asides like Cinemateca's "Marcelo Motta (direção não-creditada: José
    Mojica Marins)" - the aside's words become junk entries, which simply never match."""
    return {normalize_title(part) for part in _DIRECTOR_SEPARATORS_RE.split(raw or "")} - {""}


def directors_agree(wanted: set[str], known: set[str]) -> bool:
    """Whether any venue-listed director is (nearly) the same name as any TMDB one."""
    return any(
        w == k or difflib.SequenceMatcher(None, w, k).ratio() >= MIN_DIRECTOR_NAME_SIMILARITY
        for w in wanted
        for k in known
    )


@dataclass
class FilmDetails:
    """Everything a venue listing might call a film, and who directed it - all normalized."""

    titles: set[str]
    year: int | None
    directors: set[str]


# Alternative titles from these countries: what São Paulo venues print (Brazilian and Portuguese
# release titles) or fall back to for foreign films (English). Every country's alternatives would
# add vague or unrelated titles that make a wrong match likelier.
_ALTERNATIVE_TITLE_COUNTRIES = {"BR", "PT", "US", "GB"}
_TRANSLATION_LANGUAGES = {"pt", "en"}

# person id -> every name TMDB has for them. Directors recur across films (and runs), so this
# saves a request per repeat within one run.
_person_names_cache: dict[int, set[str]] = {}


def _person_names(person_id: int, client: httpx.Client) -> set[str]:
    """A person's name plus their `also_known_as` spellings, normalized. TMDB credits give a
    director's name in their own script - Larisa Shepitko is "Лариса Шепитько" - which never
    equals the Latin spelling a venue prints; the aliases include it."""
    if person_id not in _person_names_cache:
        resp = _get_with_retries(
            client, f"{TMDB_API_BASE}/person/{person_id}", {"api_key": settings.tmdb_api_key}
        )
        data = resp.json()
        names = [data.get("name", ""), *(data.get("also_known_as") or [])]
        _person_names_cache[person_id] = {normalize_title(n) for n in names if normalize_title(n)}
    return _person_names_cache[person_id]


def _director_names(crew: list[dict], client: httpx.Client) -> set[str]:
    names: set[str] = set()
    for member in crew:
        if member.get("job") != "Director":
            continue
        names.add(normalize_title(member.get("name", "")))
        if member.get("id") is not None:
            names |= _person_names(member["id"], client)
    names.discard("")
    return names


def fetch_directors(tmdb_id: int, client: httpx.Client | None = None) -> set[str]:
    """A film's directors, under every name TMDB has for them, normalized for comparison."""
    if not settings.tmdb_api_key:
        raise TMDBError("TMDB_API_KEY is not set - see .env.example")

    owns_client = client is None
    client = client or _make_client()
    try:
        resp = _get_with_retries(
            client, f"{TMDB_API_BASE}/movie/{tmdb_id}/credits", {"api_key": settings.tmdb_api_key}
        )
        return _director_names(resp.json().get("crew", []), client)
    finally:
        if owns_client:
            client.close()


def fetch_film_details(tmdb_id: int, client: httpx.Client | None = None) -> FilmDetails:
    """A film's titles (pt-BR, original, English, and BR/PT/US/GB alternatives), release year and
    directors, in one movie request plus one per director."""
    if not settings.tmdb_api_key:
        raise TMDBError("TMDB_API_KEY is not set - see .env.example")

    owns_client = client is None
    client = client or _make_client()
    try:
        resp = _get_with_retries(
            client,
            f"{TMDB_API_BASE}/movie/{tmdb_id}",
            {
                "api_key": settings.tmdb_api_key,
                "language": "pt-BR",
                "append_to_response": "alternative_titles,translations,credits",
            },
        )
        data = resp.json()
        titles = [data.get("title", ""), data.get("original_title", "")]
        titles += [
            t.get("title", "")
            for t in (data.get("alternative_titles") or {}).get("titles", [])
            if t.get("iso_3166_1") in _ALTERNATIVE_TITLE_COUNTRIES
        ]
        titles += [
            (t.get("data") or {}).get("title", "")
            for t in (data.get("translations") or {}).get("translations", [])
            if t.get("iso_639_1") in _TRANSLATION_LANGUAGES
        ]
        year_str = (data.get("release_date") or "")[:4]
        return FilmDetails(
            titles={normalize_title(t) for t in titles if normalize_title(t)},
            year=int(year_str) if year_str.isdigit() else None,
            directors=_director_names((data.get("credits") or {}).get("crew", []), client),
        )
    finally:
        if owns_client:
            client.close()


@dataclass
class TMDBCard:
    directors: str | None
    runtime: int | None
    poster_path: str | None


def _is_latin(name: str) -> bool:
    return all("LATIN" in unicodedata.name(ch, "") for ch in name if ch.isalpha())


def _display_name(member: dict, client: httpx.Client) -> str:
    """A director's name in Latin letters: credits may have it in its own script ("Лариса
    Шепитько"), and then the person's first Latin alias stands in."""
    name = (member.get("name") or "").strip()
    if _is_latin(name) or member.get("id") is None:
        return name
    resp = _get_with_retries(client, f"{TMDB_API_BASE}/person/{member['id']}", {"api_key": settings.tmdb_api_key})
    aliases = resp.json().get("also_known_as") or []
    return next((a.strip() for a in aliases if a.strip() and _is_latin(a)), name)


def fetch_film_card(tmdb_id: int, client: httpx.Client | None = None) -> TMDBCard:
    """Directors, runtime and poster, for display (film_card.py)."""
    if not settings.tmdb_api_key:
        raise TMDBError("TMDB_API_KEY is not set - see .env.example")

    owns_client = client is None
    client = client or _make_client()
    try:
        resp = _get_with_retries(
            client,
            f"{TMDB_API_BASE}/movie/{tmdb_id}",
            {"api_key": settings.tmdb_api_key, "append_to_response": "credits"},
        )
        data = resp.json()
        crew = (data.get("credits") or {}).get("crew", [])
        names = [_display_name(m, client) for m in crew if m.get("job") == "Director"]
        return TMDBCard(
            directors=", ".join(dict.fromkeys(n for n in names if n)) or None,
            runtime=data.get("runtime") or None,  # TMDB says 0 when it doesn't know
            poster_path=data.get("poster_path"),
        )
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
    share one with TMDB's credits - or, failing any that do, have no director on TMDB at all. A generic retrospective title with no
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


def _year_agrees(result: TMDBResult, year: int | None) -> bool:
    """No year from the venue, or TMDB's within the usual one-year regional lag of it."""
    return year is None or (result.release_year is not None and abs(result.release_year - year) <= 1)


def _pick(
    title: str,
    results: list[TMDBResult],
    year: int | None,
    director: str | None,
    client: httpx.Client | None,
) -> TMDBResult | None:
    plausible = [r for r in results if _title_similarity(title, r) >= MIN_TITLE_SIMILARITY]
    # Closest title first, TMDB's relevance order only breaking ties: with no year to go on,
    # "Está tudo bem" otherwise went to the more popular "Está Tudo Bem Comigo?" (0.7) over Ozon's
    # "Está Tudo Bem" (1.0), found in a benchmark on 2026-09-18. Rounded so near-identical scores
    # (punctuation, accents) still defer to TMDB's order.
    plausible.sort(key=lambda r: -round(_title_similarity(title, r), 2))
    if year:
        exact = [r for r in plausible if r.release_year == year]
        close = [
            r for r in plausible
            if r.release_year is not None and r.release_year != year and abs(r.release_year - year) <= 1
        ]
        plausible = exact + close + [r for r in plausible if r not in exact and r not in close]
    if not director:
        return plausible[0] if plausible else None

    wanted = split_director_names(director)
    uncredited: TMDBResult | None = None
    for result in plausible:
        directors = fetch_directors(result.tmdb_id, client=client)
        if directors_agree(wanted, directors):
            return result
        if not directors and uncredited is None and _year_agrees(result, year):
            # TMDB has no director on record (common for obscure Brazilian titles) - that's
            # missing evidence, not a conflict. Only fall back to it if no candidate agrees, and
            # only if the year doesn't contradict the venue's either: with neither director nor
            # year on TMDB, a same-titled entry matched nothing we know ("A Divina Comédia", 2025,
            # Ali Asgari went to a bare, undated TMDB entry - found 2026-09-18).
            uncredited = result
    return uncredited
