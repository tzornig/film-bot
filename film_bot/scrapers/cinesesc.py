"""Scraper for CineSesc, Sesc São Paulo's cinema - and for the film sessions of other Sesc units.

Sesc runs every unit's programming (cinemas, theaters, courses, exhibitions...) through one
custom WordPress "atividades" (activities) API, filterable by unit id. CineSesc's own unit id
(52) comes from `data-unit-id="52"` on https://www.sescsp.org.br/unidades/cinesesc/. Verified
against the live API in September 2026:
https://www.sescsp.org.br/wp-json/wp/v1/atividades/filter

Other units (Consolação, Pompeia...) screen films too, occasionally, through the same API: each is
its own venue here, a SescScraper with that unit's id (see pipeline.SCRAPERS). Checked 2026-09-18:
each unit page loads its programme from this same endpoint, and for Consolação, Pompeia, Avenida
Paulista and 24 de Maio our query returned every film the page showed.
"""

from __future__ import annotations

import re
import time
from datetime import date, datetime

import httpx

from film_bot.models import RawScreening
from film_bot.scrapers.base import REQUEST_DELAY_SECONDS, make_client

SLUG = "cinesesc"
NAME = "CineSesc"
UNIT_ID = "52"
ACTIVITIES_API_URL = "https://www.sescsp.org.br/wp-json/wp/v1/atividades/filter"
SITE_BASE = "https://www.sescsp.org.br"

# The API's own OPTIONS schema claims ppp (posts per page) "default:1000", but that's wrong -
# omitting it entirely returns only ~3 results regardless of how many actually exist. Found live
# in September 2026 by comparing a request with and without this param. Always pass it explicitly
# and paginate on `total.value` rather than trust that undocumented default again.
PAGE_SIZE = 100

# A Sesc unit hosts far more than films (courses, talks, exhibitions...) - "tipos_linguagens" is
# the field that actually distinguishes a film screening from everything else at CineSesc, e.g.
# a "Cursos e Oficinas"-tagged masterclass shares the unit id but isn't a screening.
FILM_LANGUAGE_TAG = "cinema"

# Editorial text on a detail page includes a freeform tech sheet ("Direção: ... País: ... Ano:
# 1974 Duração: ..."), inconsistently marked up (looks pasted from Word/Google Docs, unlike
# Cinemateca's structured tech-sheet HTML) - a plain regex over the raw page text is more robust
# here than trying to parse specific tags. No "título original" field is exposed, only the year,
# but that alone is what TMDB resolution needs most to disambiguate a bare title (see tmdb.py).
_YEAR_RE = re.compile(r"Ano:\s*(\d{4})")

# CineSesc bundles two films into one listing two different ways: an explicit "SESSÃO DUPLA |"
# (double session) prefix joining them with " e " (and), or just "TITLE A + TITLE B". Left as-is,
# neither half would ever resolve to a TMDB id - splitting them recovers each film individually.
# Only markers unambiguous enough not to misfire on a genuine single-film title are used here:
# many real Portuguese titles legitimately contain the word "e", so only the explicitly-flagged
# "SESSÃO DUPLA" case is split that way; a bare title is only split on the (much rarer) literal
# " + " separator.
_DOUBLE_FEATURE_PREFIX_RE = re.compile(r"^SESSÃO DUPLA\s*\|\s*", re.IGNORECASE)

# A live-scored classic keeps its real title but has the score credit appended, e.g. "O
# Encouraçado Potemkin - Com Trilha Sonora de Pet Shop Boys" is just Battleship Potemkin - the
# suffix alone drags the TMDB title-similarity score below the match threshold (see tmdb.py).
_LIVE_SCORE_SUFFIX_RE = re.compile(r"\s*-\s*Com Trilha Sonora de.*$", re.IGNORECASE)


def _parse_datetime(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M")


def _is_film(activity: dict) -> bool:
    return any(
        tag.get("titulo", "").strip().lower() == FILM_LANGUAGE_TAG
        for tag in activity.get("tipos_linguagens", [])
    )


def _split_titles(raw_title: str) -> list[str]:
    """One CineSesc listing title -> one or more real film titles to resolve independently."""
    title = raw_title.strip()

    double_feature = _DOUBLE_FEATURE_PREFIX_RE.match(title)
    if double_feature:
        remainder = title[double_feature.end() :]
        return [t.strip() for t in remainder.split(" e ") if t.strip()]

    if " + " in title:
        return [t.strip() for t in title.split(" + ") if t.strip()]

    return [_LIVE_SCORE_SUFFIX_RE.sub("", title).strip()]


def _to_raw_screenings(activity: dict, venue_slug: str = SLUG) -> list[RawScreening]:
    # Unlike Cinemateca's calendar, this API only exposes a run's first/last session dates, not
    # every individual showtime in between - approximated here with just the opening session.
    # Good enough for matching/notification, just incomplete if displaying all showtimes.
    start = _parse_datetime(activity["dataPrimeiraSessao"])
    end = _parse_datetime(activity["dataUltimaSessao"])
    detail_url = SITE_BASE + activity["link"]
    return [
        RawScreening(
            venue_slug=venue_slug,
            raw_title=title,
            showtimes=[start],
            detail_url=detail_url,
            run_start_date=start.date(),
            run_end_date=end.date(),
            context=activity.get("complemento") or None,
        )
        for title in _split_titles(activity["titulo"])
    ]


def _fetch_year(client: httpx.Client, detail_url: str) -> int | None:
    resp = client.get(detail_url)
    resp.raise_for_status()
    match = _YEAR_RE.search(resp.text)
    return int(match.group(1)) if match else None


def _fetch_activities(client: httpx.Client, unit_id: str = UNIT_ID) -> list[dict]:
    activities: list[dict] = []
    page = 1
    while True:
        resp = client.get(
            ACTIVITIES_API_URL,
            params={
                "local": unit_id,
                "data_inicial": date.today().strftime("%d-%m-%Y"),
                "ppp": PAGE_SIZE,
                "page": page,
            },
        )
        resp.raise_for_status()
        data = resp.json()
        activities.extend(data.get("atividade", []))
        total = data.get("total", {}).get("value", len(activities))
        if len(activities) >= total:
            break
        page += 1
    return activities


class SescScraper:
    """One Sesc unit's film sessions. Defaults to CineSesc; the unit id is the `data-unit-id` on
    the unit's page (https://www.sescsp.org.br/unidades/<unit>/)."""

    slug = SLUG
    name = NAME
    unit_id = UNIT_ID

    def __init__(self, slug: str = SLUG, name: str = NAME, unit_id: str = UNIT_ID):
        self.slug, self.name, self.unit_id = slug, name, unit_id

    def fetch_screenings(self) -> list[RawScreening]:
        with make_client() as client:
            activities = _fetch_activities(client, self.unit_id)
            screenings = [
                screening
                for activity in activities
                if _is_film(activity) and activity.get("dataPrimeiraSessao") and activity.get("dataUltimaSessao")
                for screening in _to_raw_screenings(activity, self.slug)
            ]
            # A split double-feature shares one detail_url between its two halves - cache by URL
            # so that page isn't fetched twice for the same activity.
            year_by_url: dict[str, int | None] = {}
            for screening in screenings:
                if not screening.detail_url:
                    continue
                if screening.detail_url not in year_by_url:
                    try:
                        year_by_url[screening.detail_url] = _fetch_year(client, screening.detail_url)
                    except httpx.HTTPError:
                        year_by_url[screening.detail_url] = None
                    time.sleep(REQUEST_DELAY_SECONDS)
                screening.film_year = year_by_url[screening.detail_url]
        return screenings


CineSescScraper = SescScraper  # CineSesc is the default unit
