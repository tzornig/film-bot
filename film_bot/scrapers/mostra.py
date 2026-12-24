"""Scraper for the Mostra Internacional de Cinema em São Paulo ("Mostra SP"): two weeks from mid-October,
some 400 films in more than 50 rooms across the city.

It isn't a cinema but it's read like one, from the JSON behind mostra.org/programacao:
api.mostra.org/pt/programacao/<edition> has one entry per film per session, with the room, the
original title, the year and the director. Checked on 2026-12-24: the 49th and 50th editions come in
the same shape, and the 51st, not announced yet, as {"status": false, "message": "empty"}.

Each session belongs to the cinema it's in, under the name the bot already has for that cinema if it
follows it. Those cinemas' own sites can't stand in for this: in 2026 IMS, Belas Artes, Cinemateca,
CCSP and CinUSP listed nearly all of their Mostra sessions, but Cine Tutu 12 of 51 and CineSala none
of 33 - and three quarters of the sessions were in rooms the bot doesn't follow at all. What both
list is told once (pipeline._drop_already_told).
"""

from __future__ import annotations

import html
import logging
import re
from collections import defaultdict
from datetime import date, datetime

from film_bot.models import MOSTRA, RawScreening
from film_bot.scrapers.base import Unreadable, make_client
from film_bot.tmdb import normalize_title

logger = logging.getLogger(__name__)

SLUG = "mostra-sp"
NAME = "Mostra SP"
API_URL = "https://api.mostra.org/pt/programacao/{edition}"
SITE = "https://mostra.org/"
FILM_URL = SITE + "filmes/{slug}"

# The 50th was in 2026.
YEAR_ZERO = 1976
# It opens in mid-October (between the 14th and the 20th, 2025 to 2027), ends in the first days of
# November and publishes its programme only some five days ahead: it was out by 11 October 2025, and
# not yet on 6 October 2026. The rest of the year there's nothing to ask for.
SEASON = (9, 10, 11)
# By now it's about to open or already on, whatever the year: no programme means something broke.
EXPECTED_FROM, EXPECTED_UNTIL = (10, 20), (10, 31)
CHANGED = "its programme's format changed"

# The cinemas the bot follows, by how the Mostra's room names start (CCSP's is at the end). The
# "Cinesystem Belas Artes Frei Caneca" is another cinema, and not one of them.
FOLLOWED = [
    (r"^CINE BELAS ARTES\b", "belas-artes", "Cine Belas Artes"),
    (r"^CINEMATECA\b", "cinemateca-brasileira", "Cinemateca Brasileira"),
    (r"^CINESESC\b", "cinesesc", "CineSesc"),
    (r"^SESC (AVENIDA )?PAULISTA\b", "sesc-avenida-paulista", "Sesc Avenida Paulista"),
    (r"^INSTITUTO MOREIRA SALLES\b", "ims-paulista", "IMS Paulista"),
    (r"^CINE MARQUISE\b", "cine-marquise", "Cine Marquise"),
    (r"^CINE TUTU\b", "cine-tutu", "Cine Tutu"),
    (r"^CINESALA\b", "cinesala", "CineSala"),
    (r"^CINUSP\b(?!.*MARIA ANT)", "cinusp-paulo-emilio", "CinUSP Paulo Emílio"),
    (r"^CINUSP\b", "cinusp-maria-antonia", "CinUSP Maria Antônia"),
    (r"^(CCBB|CENTRO CULTURAL BANCO DO BRASIL)\b", "ccbb", "CCBB São Paulo"),
    (r"\bCCSP$", "ccsp", "Centro Cultural São Paulo"),
]
# "CIRCUITO SPCINE CEU BUTANTÃ", "CIRCUITO SPCINE - CFC CIDADE TIRADENTES"
_NETWORK_RE = re.compile(r"^CIRCUITO SPCINE\s*(?:-\s*)?", re.IGNORECASE)
# "CINESYSTEM BELAS ARTES FREI CANECA 4", "ESPAÇO PETROBRAS DE CINEMA SALA 1"
_ROOM_NUMBER_RE = re.compile(r"\s*(?:\b(?:SALA|SL|ANEXO)\s+)?\d+$", re.IGNORECASE)
_ACRONYMS = {"MIS", "CEU", "CÉU", "CFC", "CCSP", "CCBB", "FAAP", "USP"}
_SMALL_WORDS = {"da", "das", "de", "do", "dos", "e"}


def _tidy(room: str) -> str:
    """The room's cinema, as a name to read: the Mostra prints them in capitals."""
    # What follows a dash is the room, or the name spelled out: "RESERVA CULTURAL - SALA 2",
    # "MIS - MUSEU DA IMAGEM E DO SOM".
    name = _ROOM_NUMBER_RE.sub("", _NETWORK_RE.sub("", room).split(" - ")[0]).strip()
    words = []
    for word in re.split(r"(\s+)", name):
        if word.upper() in _ACRONYMS:
            words.append(word.upper())
        elif word.lower() in _SMALL_WORDS and words:
            words.append(word.lower())
        else:
            words.append(word.capitalize())
    return "".join(words).replace("CÉU", "CEU")


def _cinema(room: str) -> tuple[str, str]:
    """(slug, name) of the cinema a room is in."""
    room = re.sub(r"\s+", " ", room).strip()
    for pattern, slug, name in FOLLOWED:
        if re.search(pattern, room, re.IGNORECASE):
            return slug, name
    name = _tidy(room)
    return f"mostra-{normalize_title(name).replace(' ', '-')}", name


def _when(entry: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(f"{entry['pro_data']}T{entry['pro_hora']}")
    except (KeyError, TypeError, ValueError):
        return None


def _text(value: object) -> str:
    return html.unescape(str(value or "")).strip()


def _parse(entries: list[dict], edition: int, today: date) -> list[RawScreening]:
    """One screening per film per cinema, with the sessions still to come. Raises Unreadable if not one
    entry can be read: the feed has changed, which mustn't pass for a festival with nothing left on."""
    runs: dict[tuple[str, str], list[tuple[datetime, dict]]] = defaultdict(list)
    names: dict[str, str] = {}
    unread = 0
    for entry in entries:
        when, film_id = _when(entry), _text(entry.get("id"))
        title, room = _text(entry.get("titulo")), _text(entry.get("pro_sala"))
        if when is None or not film_id or not title or not room:
            unread += 1
            continue
        if when.date() < today:
            continue
        slug, names[slug] = _cinema(room)
        runs[(slug, film_id)].append((when, entry))
    if entries and unread == len(entries):
        raise Unreadable(CHANGED)
    if unread:
        logger.warning("mostra: %d of %d entries couldn't be read", unread, len(entries))

    screenings = []
    for (slug, film_id), sessions in runs.items():
        showtimes = sorted({when for when, _ in sessions})
        film = sessions[0][1]
        year = _text(film.get("ano"))
        screenings.append(
            RawScreening(
                venue_slug=slug,
                venue_name=names[slug],
                raw_title=_text(film.get("titulo")),
                showtimes=showtimes,
                detail_url=FILM_URL.format(slug=film["url"]) if film.get("url") else None,
                run_start_date=showtimes[0].date(),
                run_end_date=showtimes[-1].date(),
                original_title=_text(film.get("titulo_original")) or None,
                film_year=int(year) if year.isdigit() else None,
                director=_text(film.get("diretores")) or None,
                run_id=f"{MOSTRA}-{edition}-{film_id}",
                source=MOSTRA,
            )
        )
    return screenings


class MostraScraper:
    slug = SLUG
    name = NAME
    may_list_nothing = True

    def fetch_screenings(self) -> list[RawScreening]:
        today = date.today()
        if today.month not in SEASON:
            return []
        edition = today.year - YEAR_ZERO
        with make_client() as client:
            resp = client.get(API_URL.format(edition=edition))
            resp.raise_for_status()
            answer = resp.json()
        entries = answer.get("data") or []
        if not entries and answer.get("status") is not False:
            raise Unreadable(CHANGED)  # not the answer it gives for an edition that isn't out
        if not entries:
            if EXPECTED_FROM <= (today.month, today.day) <= EXPECTED_UNTIL:
                raise Unreadable(f"no programme found for edition {edition}")
            logger.info("mostra: edition %d's programme isn't out", edition)
            return []
        screenings = _parse(entries, edition, today)
        logger.info("mostra: %d entries, %d film(s) at a cinema still to come", len(entries), len(screenings))
        return screenings
