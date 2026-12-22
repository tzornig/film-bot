"""Scraper for CineSesc, Sesc São Paulo's cinema - and for the film sessions of other Sesc units.

Not in use since 2026-12-21: the API below has refused automated requests since 2026-11-06, and Sesc
answered that it offers no access for them. scrapers/newsletter.py covers these venues instead.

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
from bs4 import BeautifulSoup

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

# A detail page's editorial text ends with a tech sheet per film, in listing order ("Direção: Ali
# Asgari / País: ... / Ano: 2025 / Duração: ..."), pasted in with inconsistent markup - names are
# sometimes split across inline tags ("Wate<b>rs</b>"). So the fields are read from the body's text
# joined without separators, not from specific tags. No "título original" is exposed. The director
# is what rejects a same-titled film by someone else (A Divina Comédia 2025 is Ali Asgari's, not
# Oliveira's - a real wrong match before the director was read, found 2026-09-18).
_SHEET_FIELD_RE = re.compile(
    r"(Direção|Ano)\s*:\s*(.+?)\s*(?=(?:País|Ano|Duração|Gênero|Classificação|Direção)\s*:|\n|$)"
)
# "Direção: LK" - initials can't match TMDB's credits ("Lincoln Péricles"), and a director that
# doesn't match makes resolution reject the right film, so they're worse than no director at all.
_MIN_DIRECTOR_LETTERS = 4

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


def _tech_sheets(html: str) -> list[dict]:
    """Each film's {"director", "year"} from a detail page, in page order."""
    soup = BeautifulSoup(html, "html.parser")
    body = soup.body or soup
    for br in body.find_all("br"):
        br.replace_with("\n")
    sheets: list[dict] = []
    for label, value in _SHEET_FIELD_RE.findall(body.get_text("")):
        # Each sheet opens with its director; a second year without one is a new (director-less) sheet.
        if label == "Direção" or not sheets or sheets[-1]["year"] is not None:
            sheets.append({"director": None, "year": None})
        if label == "Direção":
            if len(re.sub(r"\W", "", value)) >= _MIN_DIRECTOR_LETTERS:
                sheets[-1]["director"] = value
        else:
            year = re.match(r"\d{4}", value)
            sheets[-1]["year"] = int(year.group()) if year else None
    return sheets


def _fetch_tech_sheets(client: httpx.Client, detail_url: str) -> list[dict]:
    resp = client.get(detail_url)
    resp.raise_for_status()
    return _tech_sheets(resp.text)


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
            # A split double feature's halves share one detail page, which has a sheet per film:
            # fetch it once, then pair each film with its own sheet by position.
            films_by_url: dict[str, list[RawScreening]] = {}
            for screening in screenings:
                if screening.detail_url:
                    films_by_url.setdefault(screening.detail_url, []).append(screening)
            for url, films in films_by_url.items():
                try:
                    sheets = _fetch_tech_sheets(client, url)
                except httpx.HTTPError:
                    sheets = []  # enrichment only - resolution falls back to the title alone
                time.sleep(REQUEST_DELAY_SECONDS)
                if len(sheets) != len(films):
                    # Can't tell which sheet is whose, unless there's just the one film.
                    sheets = sheets[:1] if len(films) == 1 else []
                for film, sheet in zip(films, sheets):
                    film.film_year, film.director = sheet["year"], sheet["director"]
        return screenings


CineSescScraper = SescScraper  # CineSesc is the default unit
