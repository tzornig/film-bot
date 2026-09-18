"""Scraper for Cine Marquise (Conjunto Nacional, Avenida Paulista), from its own site.

The programme page (/paulista/programacao) lists every day on sale, presales included (Duna: Parte
Três in December, seen 2026-09-18). Each film-day is a `div.row.item` block linking to the film's
own page, and each session is a ticket link carrying its exact date and time
(`...vendabem.com/...&sessao=19092026_2030`), so nothing has to be read from prose. The film page
gives the original title and year ("The Invite, 2026") and the director.

VendaBem, the ticket seller, sits behind a Cloudflare challenge, and the "Eventos" page is only
about renting rooms - the site's programme is the source. Checked 2026-09-18 against AdoroCinema:
all 8 films it listed for the week were on the site, which also had 4 more (later dates, presales).
"""

from __future__ import annotations

import re
import time
from collections import defaultdict
from datetime import datetime

import httpx
from bs4 import BeautifulSoup

from film_bot.models import RawScreening
from film_bot.scrapers.base import REQUEST_DELAY_SECONDS, make_client

SLUG = "cine-marquise"
NAME = "Cine Marquise"
PROGRAMME_URL = "https://www.cinemarquise.com.br/paulista/programacao"

_SESSION_RE = re.compile(r"sessao=(\d{8})_(\d{4})")
# "The Invite, 2026" - split at the last comma, since original titles have commas of their own.
_TITLE_YEAR_RE = re.compile(r"^(.*),\s*(-?\d+)\s*$")
# The page's <title>: "Cine Marquise | Clássicos no Marquise: King Kong(King Kong, 1933)". The fallback
# for when the title band's year is a placeholder ("King Kong, -0001").
_HEAD_TITLE_YEAR_RE = re.compile(r"\(([^()]*),\s*(\d{4})\)\s*$")


def _parse_programme(html: str) -> dict[str, dict]:
    """Film page URL -> {"title", "showtimes"}, merged across every day's block."""
    films: dict[str, dict] = defaultdict(lambda: {"title": None, "showtimes": set()})
    for block in BeautifulSoup(html, "html.parser").select("div.row.item"):
        page = block.select_one('a[href*="/paulista/filme/"]')
        if page is None:
            continue
        film = films[page["href"]]
        title = block.select_one(".programacao-mobile-title")
        film["title"] = film["title"] or (title.get_text(strip=True) if title else None)
        # Each session is listed twice (desktop and compact layouts); the set folds them together.
        for link in block.select('a[href*="sessao="]'):
            day, hhmm = _SESSION_RE.search(link["href"]).groups()
            film["showtimes"].add(datetime.strptime(day + hhmm, "%d%m%Y%H%M"))
    return {url: film for url, film in films.items() if film["title"] and film["showtimes"]}


def _parse_film_page(html: str) -> dict:
    """{"original_title", "year", "director"} from a film's own page; None for what it lacks."""
    soup = BeautifulSoup(html, "html.parser")
    original_title = year = director = None

    band = soup.select_one("article.filme-title-band p.movie-title")
    match = _TITLE_YEAR_RE.match(band.get_text(" ", strip=True)) if band else None
    if match:
        original_title = match.group(1).strip() or None
        year = int(match.group(2)) if int(match.group(2)) >= 1888 else None
    if year is None and soup.title:
        head = _HEAD_TITLE_YEAR_RE.search(soup.title.get_text(strip=True))
        if head:
            original_title = original_title or head.group(1).strip()
            year = int(head.group(2))

    for label in soup.find_all("b"):
        if label.get_text(strip=True) == "Direção:":
            director = label.parent.get_text(" ", strip=True).removeprefix("Direção:").strip() or None
            break
    return {"original_title": original_title, "year": year, "director": director}


class CineMarquiseScraper:
    slug = SLUG
    name = NAME

    def fetch_screenings(self) -> list[RawScreening]:
        with make_client() as client:
            resp = client.get(PROGRAMME_URL)
            resp.raise_for_status()
            films = _parse_programme(resp.text)

            screenings = []
            for url, film in films.items():
                time.sleep(REQUEST_DELAY_SECONDS)
                try:
                    page = client.get(url)
                    page.raise_for_status()
                    details = _parse_film_page(page.text)
                except httpx.HTTPError:
                    details = {"original_title": None, "year": None, "director": None}  # enrichment only
                showtimes = sorted(film["showtimes"])
                screenings.append(
                    RawScreening(
                        venue_slug=SLUG,
                        raw_title=film["title"],
                        showtimes=showtimes,
                        detail_url=url,
                        run_start_date=showtimes[0].date(),
                        run_end_date=showtimes[-1].date(),
                        original_title=details["original_title"],
                        film_year=details["year"],
                        director=details["director"],
                        # Only days still on sale are listed, so the start date advances daily - key
                        # the run on the site's own film id (from /paulista/filme/<id>/<slug>).
                        run_id=url.split("/filme/", 1)[1].split("/", 1)[0],
                    )
                )
        return screenings
