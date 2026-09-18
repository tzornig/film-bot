"""Scraper for venues whose full programming is published on Ingresso.com.

Ingresso's public content API backs its own website, and carries the complete schedule for some
venues even when they don't sell through Ingresso - Cine Belas Artes sells via Velox Tickets, yet
on 2026-09-18 every film and showtime on cinebelasartes.com.br (special events included, three
weeks out) matched this API exactly. One request per venue returns every listed day:
https://api-content.ingresso.com/v0/sessions/city/{CITY_ID}/theater/{theater_id}
Theater ids come from /v0/theaters/city/{CITY_ID}. Beware near-namesakes there: 1607 "Cinesystem
Belas Artes Frei Caneca" is a different cinema from 1566 "Cinema Belas Artes".

Not a complete source for every venue, and not currently used by the pipeline: for IMS Paulista
(1476) it lists only paid sessions, and for Belas Artes (1566) it missed special sessions only the
venue's monthly page lists - both now have their own scrapers (ims.py, belas_artes.py). Kept for
venues where a coverage check against their own site shows it complete.
"""

from __future__ import annotations

import re
import time
from datetime import datetime

import httpx

from film_bot.models import RawScreening
from film_bot.scrapers.base import REQUEST_DELAY_SECONDS, make_client

API_BASE = "https://api-content.ingresso.com/v0"
CITY_ID = "1"  # São Paulo
PARTNERSHIP = "home"  # Ingresso's own site; the API wants some partnership and this is theirs

# Special sessions are listed under their series name, e.g. "Porão Do Belas: Body Snatchers",
# "Cineclube Lacan - Suspeita", "O Cinema De Larisa Shepitko: A Ascenção" - with no separate
# film title, and `originalTitle` just repeating the whole string. The prefix alone sinks TMDB
# title similarity, so strip it. Only known series names are listed: plenty of real titles have
# a colon ("Acampamento Miasma: Adolescência, Sexo e Morte"), so splitting on any ":" or " - "
# would mangle them. An unlisted series just fails to resolve and shows up in the run log.
_SERIES_PREFIX_RE = re.compile(
    r"^(?:Porão Do Belas|Belas Sonoriza|Ciência No Cinema|Cineclube [^:\-]+?|O Cinema De [^:]+|Foco [^:]+)"
    r"\s*[:\-–]\s*",
    re.IGNORECASE,
)

# "Akira (Remasterizado Em 4k)", "A Professora De Piano (Relançamento)" - release packaging, not
# part of the title.
_RELEASE_NOTE_SUFFIX_RE = re.compile(r"\s*\((?:Relançamento|Remasterizad[oa][^)]*|Reestreia)\)\s*$", re.IGNORECASE)

# A retrospective's series name is its director ("O Cinema De Larisa Shepitko: Você E Eu"), which
# covers the sessions whose event page leaves the director blank - exactly the generic titles
# that most need it (see tmdb.resolve_best_match).
_RETROSPECTIVE_DIRECTOR_RE = re.compile(r"^O Cinema De ([^:]+):", re.IGNORECASE)


def _clean_title(raw_title: str) -> str:
    title = re.sub(r"\s+", " ", raw_title).strip()  # also folds the odd \xa0 seen in live titles
    title = _SERIES_PREFIX_RE.sub("", title)
    return _RELEASE_NOTE_SUFFIX_RE.sub("", title).strip()


def _split_titles(title: str) -> list[str]:
    """A bundled session ("República + Nosso Segredo") -> each film, resolved independently."""
    return [t.strip() for t in title.split(" + ") if t.strip()]


def _parse_showtime(session: dict) -> datetime:
    # e.g. "2026-09-18T13:00:00-03:00". The rest of the pipeline uses naive São Paulo local
    # times, so drop the offset rather than convert.
    return datetime.fromisoformat(session["date"]["localDate"]).replace(tzinfo=None)


def _detail_url(movie: dict) -> str | None:
    # The film's Ingresso page, scrolled to this venue's showtimes. Drop the `partnership` param:
    # it's noise, and every character counts in a raw WhatsApp link.
    url = movie.get("siteURLByTheater") or movie.get("siteURL")
    return url.replace("&partnership=home", "") if url else None


def _director(movie: dict, event: dict) -> str | None:
    director = (event.get("director") or "").strip()
    if director:
        return director
    retrospective = _RETROSPECTIVE_DIRECTOR_RE.match(movie["title"].strip())
    return retrospective.group(1).strip() if retrospective else None


def _to_raw_screenings(slug: str, movie: dict, event: dict, showtimes: list[datetime]) -> list[RawScreening]:
    showtimes = sorted(showtimes)
    cleaned = _clean_title(movie["title"])
    titles = _split_titles(cleaned)
    # `originalTitle` is only a real original title when it differs from the listed one; for
    # series sessions and Brazilian films it just repeats `title`. It's one title for the whole
    # listing, and so is the director, so neither can be attributed to one half of a bundle.
    bundled = len(titles) > 1
    original = _clean_title(movie.get("originalTitle") or "")
    if bundled or original.lower() == cleaned.lower():
        original = None
    director = None if bundled else _director(movie, event)
    return [
        RawScreening(
            venue_slug=slug,
            raw_title=title,
            showtimes=showtimes,
            detail_url=_detail_url(movie),
            run_start_date=showtimes[0].date(),
            run_end_date=showtimes[-1].date(),
            original_title=original or None,
            director=director,
            # The API only ever lists today onward, so run_start_date advances daily; Ingresso's
            # event id is what stays fixed for the run.
            run_id=movie["id"],
        )
        for title in titles
    ]


class IngressoScraper:
    def __init__(self, slug: str, name: str, theater_id: str) -> None:
        self.slug = slug
        self.name = name
        self.theater_id = theater_id

    def fetch_screenings(self) -> list[RawScreening]:
        with make_client() as client:
            resp = client.get(
                f"{API_BASE}/sessions/city/{CITY_ID}/theater/{self.theater_id}",
                params={"partnership": PARTNERSHIP},
            )
            resp.raise_for_status()

            # The API is organised day -> film -> room -> session; regroup into one run per film.
            movies: dict[str, dict] = {}
            showtimes: dict[str, list[datetime]] = {}
            for day in resp.json():
                for movie in day.get("movies", []):
                    movies.setdefault(movie["id"], movie)
                    showtimes.setdefault(movie["id"], []).extend(
                        _parse_showtime(session)
                        for room in movie.get("rooms", [])
                        for session in room.get("sessions", [])
                    )

            # The sessions listing leaves out the director; each film's event page has it.
            events: dict[str, dict] = {}
            for movie_id in movies:
                try:
                    event_resp = client.get(f"{API_BASE}/events/{movie_id}")
                    event_resp.raise_for_status()
                    events[movie_id] = event_resp.json()
                except httpx.HTTPError:
                    events[movie_id] = {}  # still resolvable by title alone
                time.sleep(REQUEST_DELAY_SECONDS)

        return [
            screening
            for movie_id, movie in movies.items()
            if showtimes[movie_id]
            for screening in _to_raw_screenings(self.slug, movie, events[movie_id], showtimes[movie_id])
        ]
