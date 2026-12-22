"""Scraper for Cinemateca Brasileira.

Their programming page is backed by WordPress's "The Events Calendar" plugin, which exposes a
public JSON REST API — no HTML scraping needed. Verified against the live API in September 2026:
https://cinemateca.org.br/wp-json/tribe/events/v1/events
"""

from __future__ import annotations

import html
import re
import time
from collections import defaultdict
from datetime import datetime

import httpx
from bs4 import BeautifulSoup

from film_bot.models import RawScreening
from film_bot.scrapers.base import REQUEST_DELAY_SECONDS, make_client

SLUG = "cinemateca-brasileira"
NAME = "Cinemateca Brasileira"
EVENTS_API_URL = "https://cinemateca.org.br/wp-json/tribe/events/v1/events"

# The calendar also lists non-screening events (masterclasses, book launches, courses/debates)
# under other categories — only "Sessão" is an actual film screening.
SCREENING_CATEGORY = "Sessão"

# A double bill is listed as one event: "SESSÃO DUPLA | VÓ, A SENHORA É LÉSBICA? e CORPO ELÉTRICO".
# Titles are in capitals and the joining "e" is lowercase, so splitting on a case-sensitive " e "
# is safe even for a title containing a capital "E" ("PETT E POTT: UM CONTO DE FADAS...").
_DOUBLE_BILL_PREFIX_RE = re.compile(r"^SESSÃO DUPLA\s*\|\s*", re.IGNORECASE)


def _fetch_raw_events(client: httpx.Client) -> list[dict]:
    events: list[dict] = []
    page = 1
    while True:
        resp = client.get(EVENTS_API_URL, params={"per_page": 50, "page": page})
        resp.raise_for_status()
        data = resp.json()
        events.extend(data.get("events", []))
        if page >= data.get("total_pages", 1):
            break
        page += 1
    return events


def _is_screening(event: dict) -> bool:
    return any(c.get("name") == SCREENING_CATEGORY for c in event.get("categories", []))


def _split_titles(listing_title: str) -> list[str]:
    """One listing -> the film(s) it screens. Left unsplit, neither half of a double bill could
    ever resolve (five were unresolved on 2026-09-18, e.g. BRANCO SAI, PRETO FICA)."""
    prefix = _DOUBLE_BILL_PREFIX_RE.match(listing_title)
    if not prefix:
        return [listing_title]
    return [t.strip() for t in listing_title[prefix.end() :].split(" e ") if t.strip()]


def _group_into_screenings(events: list[dict]) -> list[RawScreening]:
    """Group same-titled screening events into one run per film, with all its showtimes. A double
    bill becomes one screening per film, sharing the event's showtimes and detail page."""
    grouped: dict[str, list[dict]] = defaultdict(list)
    for event in events:
        if _is_screening(event):
            # Titles come HTML-escaped: "A PAIXÃO DE JOANA D&#8217;ARC".
            grouped[html.unescape(event["title"]).strip()].append(event)

    screenings = []
    for listing_title, group in grouped.items():
        showtimes = sorted(datetime.strptime(e["start_date"], "%Y-%m-%d %H:%M:%S") for e in group)
        screenings.extend(
            RawScreening(
                venue_slug=SLUG,
                raw_title=title,
                showtimes=showtimes,
                detail_url=group[0].get("url"),
                run_start_date=showtimes[0].date(),
                run_end_date=showtimes[-1].date(),
            )
            for title in _split_titles(listing_title)
        )
    return screenings


def _parse_year(value: str) -> int | None:
    match = re.search(r"\d{4}", value)
    return int(match.group()) if match else None


def _sheet_fields(block) -> dict[str, str]:
    fields: dict[str, str] = {}
    for label_div in block.select("div.film-description-column div.font-medium"):
        label = label_div.get_text(strip=True)
        value = label_div.parent.get_text(strip=True)
        if value.startswith(label):
            value = value[len(label) :].strip()
        key = label.strip().lower()
        if key and value and key not in fields:
            fields[key] = value
    return fields


def _fetch_technical_sheets(client: httpx.Client, detail_url: str) -> list[dict[str, str]]:
    """Extract the detail page's tech sheet(s) (Ano, Título original, Direção, ...), one per film
    in listing order - a double bill's page has one `div.movie-block` per film.

    This is what makes repertory/classic titles resolve reliably: the calendar API only gives a
    bare, often generic Portuguese title with no year, which is easily confused with an
    unrelated, more popular modern film sharing that title — e.g. "A MÃE" is Pudovkin's 1926
    "Mat", not the 2023 Netflix film "The Mother" (found live, a real false positive). The
    detail page's tech sheet gives both the original title and the year, resolving that.
    """
    resp = client.get(detail_url)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    blocks = soup.select("div.movie-block") or [soup]
    return [fields for fields in (_sheet_fields(block) for block in blocks) if fields]


class CinematecaScraper:
    slug = SLUG
    name = NAME

    def fetch_screenings(self) -> list[RawScreening]:
        with make_client() as client:
            events = _fetch_raw_events(client)
            screenings = _group_into_screenings(events)
            # A double bill's two screenings share one detail page: fetch it once, then give each
            # film its own sheet by position.
            by_url: dict[str, list[RawScreening]] = defaultdict(list)
            for screening in screenings:
                if screening.detail_url:
                    by_url[screening.detail_url].append(screening)
            for url, films in by_url.items():
                try:
                    sheets = _fetch_technical_sheets(client, url)
                except httpx.HTTPError:
                    continue  # enrichment only - resolution just falls back to the raw title
                time.sleep(REQUEST_DELAY_SECONDS)
                if len(sheets) != len(films):
                    continue  # can't tell which sheet is whose; a wrong year is worse than none
                for screening, fields in zip(films, sheets):
                    screening.original_title = fields.get("título original")
                    screening.film_year = _parse_year(fields.get("ano", ""))
                    screening.director = fields.get("direção")
        return screenings
