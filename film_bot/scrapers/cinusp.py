"""Scraper for CINUSP, USP's free cinema, which runs two rooms: the campus room (Cidade
Universitária, weekdays) and the one at the Centro Universitário Maria Antônia (weekends).

cinusp.webhostusp.sti.usp.br is organised by mostra (/mostra/YYYY/MM/<slug>), each with a film list
(/filmes) and a page per film giving every session - date, time and room - plus a tech sheet
("Reino Unido, EUA, 1964, 95'" and "Direção: Stanley Kubrick"). Mostras are published ahead: on
2026-09-18 the next one (21/09 to 03/10) was already fully online. It's the only source - CINUSP is
free, so there's no ticket seller - and every session on the home page's "Em cartaz" was on the
film pages.

Each room is its own venue here (Thomas wants alerts to say which), so there are two CinuspScrapers,
each keeping its own room's sessions. The site calls the campus room "CINUSP - Nova Sala"; alerts
use "CinUSP Paulo Emílio". Some sessions name no room at all ("23 de setembro de 2026 - 16h00", seen
for a Dreyer short); those follow CINUSP's own published pattern of weekdays on campus, weekends
at Maria Antônia.

Since about 2026-09-24 the server sends its certificate without the intermediate that signed it,
so verification fails ("unable to get local issuer certificate") - browsers fetch a missing
intermediate themselves, Python doesn't. The intermediate ships in certs/ and is trusted for
this site alone; verification stays fully on.
"""

from __future__ import annotations

import logging
import re
import ssl
import time
from datetime import date, datetime
from pathlib import Path

import certifi
import httpx
from bs4 import BeautifulSoup

from film_bot.models import RawScreening
from film_bot.scrapers.base import REQUEST_DELAY_SECONDS, make_client

logger = logging.getLogger(__name__)

SITE = "https://cinusp.webhostusp.sti.usp.br"
INTERMEDIATE_CA = Path(__file__).parent / "certs" / "rnp-icpedu-gr46-ov-tls-ca-2025.pem"
CAMPUS = "paulo-emilio"
MARIA_ANTONIA = "maria-antonia"

# A mostra runs a few weeks, often across a month boundary: one listed under a month this far back
# can still have sessions ahead.
MOSTRA_MONTHS_BACK = 2

_MOSTRA_RE = re.compile(r"^/mostra/(\d{4})/(\d{2})/[^/]+$")
_SESSION_RE = re.compile(r"(\d{1,2}) de (\w+) de (\d{4}) - (\d{1,2})h(\d{2})(?:\s*-\s*(.*))?")
_MONTHS = {
    "janeiro": 1, "fevereiro": 2, "março": 3, "marco": 3, "abril": 4, "maio": 5, "junho": 6,
    "julho": 7, "agosto": 8, "setembro": 9, "outubro": 10, "novembro": 11, "dezembro": 12,
}


def _room(label: str, when: datetime) -> str | None:
    label = label.strip().lower()
    if "maria ant" in label:
        return MARIA_ANTONIA
    if "nova sala" in label or "paulo em" in label:
        return CAMPUS
    if not label:
        return MARIA_ANTONIA if when.weekday() >= 5 else CAMPUS
    logger.warning("CINUSP session in an unknown room %r, skipped", label)
    return None


def _recent_mostras(html: str, today: date) -> list[str]:
    oldest = (today.year * 12 + today.month - 1) - MOSTRA_MONTHS_BACK
    paths = set()
    for link in BeautifulSoup(html, "html.parser").select('a[href^="/mostra/"]'):
        match = _MOSTRA_RE.match(link["href"])
        if match and int(match.group(1)) * 12 + int(match.group(2)) - 1 >= oldest:
            paths.add(link["href"])
    return sorted(paths)


def _film_paths(html: str, mostra: str) -> list[str]:
    return sorted({a["href"] for a in BeautifulSoup(html, "html.parser").select(f'a[href^="{mostra}/filme/"]')})


def _parse_film_page(html: str) -> dict:
    """{"title", "sessions": [(datetime, room)], "year", "director"}."""
    soup = BeautifulSoup(html, "html.parser")
    header = soup.select_one(".testeira_filme")
    title = header.select_one("h2").get_text(strip=True)

    column = header.select(".column")[-1]
    for br in column.find_all("br"):
        br.replace_with("\n")
    sessions = []
    for line in column.get_text("").splitlines():
        match = _SESSION_RE.search(line.strip())
        if not match or match.group(2).lower() not in _MONTHS:
            continue
        day, month, year, hour, minute, label = match.groups()
        when = datetime(int(year), _MONTHS[month.lower()], int(day), int(hour), int(minute))
        room = _room(label or "", when)
        if room:
            sessions.append((when, room))

    # Ficha técnica: "Reino Unido, EUA, 1964, 95'" then "Direção: Stanley Kubrick".
    film_year = director = None
    for paragraph in soup.select(".sinopse_filme p"):
        text = paragraph.get_text(" ", strip=True)
        if text.startswith("Direção:"):
            director = text.removeprefix("Direção:").strip() or None
        elif re.search(r"\d+'\s*$", text):
            years = re.findall(r"\b(1[89]\d{2}|20\d{2})\b", text)
            film_year = int(years[-1]) if years else film_year
    return {"title": title, "sessions": sessions, "year": film_year, "director": director}


def ssl_context() -> ssl.SSLContext:
    """The usual trusted roots, plus the intermediate CINUSP's server leaves out."""
    context = ssl.create_default_context(cafile=certifi.where())
    context.load_verify_locations(INTERMEDIATE_CA)
    return context


# Both rooms' scrapers read the same pages, so one crawl serves both: the second scraper in a run
# reuses the first one's (saved ~50 s a run). Kept briefly, so a later run in the same process -
# or a test with other pages - never sees a stale crawl.
CRAWL_REUSE_SECONDS = 30 * 60
_last_crawl: tuple[date, float, list[tuple[str, dict]]] | None = None


def _crawl(today: date) -> list[tuple[str, dict]]:
    """Every readable film page of the recent mostras, as (path, _parse_film_page result)."""
    global _last_crawl
    if _last_crawl and _last_crawl[0] == today and time.monotonic() - _last_crawl[1] < CRAWL_REUSE_SECONDS:
        return _last_crawl[2]

    films = []
    with make_client(base_url=SITE, verify=ssl_context()) as client:
        listing = client.get("/mostras")
        listing.raise_for_status()
        for mostra in _recent_mostras(listing.text, today):
            time.sleep(REQUEST_DELAY_SECONDS)
            page_list = client.get(f"{mostra}/filmes")
            page_list.raise_for_status()
            for path in _film_paths(page_list.text, mostra):
                time.sleep(REQUEST_DELAY_SECONDS)
                try:
                    page = client.get(path)
                    page.raise_for_status()
                    films.append((path, _parse_film_page(page.text)))
                except (httpx.HTTPError, AttributeError, IndexError) as exc:
                    logger.warning("CINUSP film page %s unreadable, skipped: %s", path, exc)
    _last_crawl = (today, time.monotonic(), films)
    return films


class CinuspScraper:
    def __init__(self, room: str, slug: str, name: str):
        """`room` is CAMPUS or MARIA_ANTONIA; the scraper keeps only that room's sessions."""
        self.room, self.slug, self.name = room, slug, name

    def fetch_screenings(self, today: date | None = None) -> list[RawScreening]:
        today = today or date.today()
        screenings = []
        for path, film in _crawl(today):
            # Only sessions still ahead: a finished mostra must not look like a new run.
            showtimes = sorted(when for when, room in film["sessions"] if room == self.room and when.date() >= today)
            if not showtimes:
                continue
            screenings.append(
                RawScreening(
                    venue_slug=self.slug,
                    raw_title=film["title"],
                    showtimes=showtimes,
                    detail_url=SITE + path,
                    run_start_date=showtimes[0].date(),
                    run_end_date=showtimes[-1].date(),
                    film_year=film["year"],
                    director=film["director"],
                    # The start date advances as sessions pass - key the run on the film's page
                    # within its mostra, which is stable.
                    run_id=path,
                )
            )
        return screenings
