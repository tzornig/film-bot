"""Scraper for the Circuito Spcine, the city's network of public cinemas - starting with the two
rooms at the Centro Cultural São Paulo (CCSP).

circuitospcine.com.br/programacao lists every Spcine room's programme on one page: a
`section[data-program-date]` per day, an `article.cinea-program-movie` per film, and inside it
each room's sessions (`div.sala-filme[data-unidade="Spcine CCSP"]`) with their start times. So
another Spcine room is one more SpcineScraper with its unit name.

Checked 2026-09-18 against CCSP's own site: the Spcine listing covers both CCSP rooms film by film,
festivals included (the whole Estranhos Encontros programme), where CCSP's own event API sometimes
lists a festival as a single dateless-range event with no films. One gap: CCSP-run cineclubes (e.g.
"Filme como um objeto no espaço", bimonthly, restored films) aren't on Spcine at all.

The film pages have no original title, year or director - only the title - so resolution here
rests on the title, the listing cleaner and its original-title hint.
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime

from bs4 import BeautifulSoup

from film_bot.models import RawScreening
from film_bot.scrapers.base import make_client

PROGRAMME_URL = "https://circuitospcine.com.br/programacao"
_TIME_RE = re.compile(r"\b(\d{1,2}):(\d{2})\b")
_FILM_ID_RE = re.compile(r"/filme/(\d+)/")


def _parse_programme(html: str, unit: str) -> dict[str, dict]:
    """Spcine film id -> {"title", "url", "showtimes"} for one unit, across every listed day."""
    films: dict[str, dict] = defaultdict(lambda: {"title": None, "url": None, "showtimes": set()})
    soup = BeautifulSoup(html, "html.parser")
    for day_section in soup.select("section[data-program-date]"):
        day = day_section["data-program-date"]
        for article in day_section.select("article.cinea-program-movie"):
            sessions = [s for s in article.select("div.sala-filme[data-unidade]") if s["data-unidade"] == unit]
            link = article.select_one("h2 a[href]")
            if not sessions or link is None or not _FILM_ID_RE.search(link["href"]):
                continue
            film = films[_FILM_ID_RE.search(link["href"]).group(1)]
            film["title"], film["url"] = link.get_text(strip=True), link["href"]
            for session in sessions:
                for button in session.select(".ticket-horario"):
                    time_match = _TIME_RE.search(button.get_text(" ", strip=True))
                    if time_match:
                        film["showtimes"].add(datetime.strptime(f"{day} {time_match.group(1)}:{time_match.group(2)}", "%Y-%m-%d %H:%M"))
    return {film_id: film for film_id, film in films.items() if film["title"] and film["showtimes"]}


class SpcineScraper:
    def __init__(self, slug: str, name: str, unit: str):
        """`unit` is the room's name on circuitospcine.com.br, e.g. "Spcine CCSP"."""
        self.slug, self.name, self.unit = slug, name, unit

    def fetch_screenings(self) -> list[RawScreening]:
        with make_client() as client:
            # The page lists every unit's programme regardless; the parameter only mirrors the site's
            # own filter link.
            resp = client.get(PROGRAMME_URL, params={"unidade": self.unit})
            resp.raise_for_status()
            films = _parse_programme(resp.text, self.unit)

        screenings = []
        for film_id, film in films.items():
            showtimes = sorted(film["showtimes"])
            screenings.append(
                RawScreening(
                    venue_slug=self.slug,
                    raw_title=film["title"],
                    showtimes=showtimes,
                    detail_url=film["url"],
                    run_start_date=showtimes[0].date(),
                    run_end_date=showtimes[-1].date(),
                    # Only upcoming days are listed, so the start date advances daily - key the run on
                    # Spcine's own film id.
                    run_id=film_id,
                )
            )
        return screenings
