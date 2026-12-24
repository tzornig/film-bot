"""Sessions read from Cinema em SP (cinemaemsp.substack.com), a newsletter of São Paulo's repertory
screenings, for cinemas whose own site can't be read.

It's the only source for the Sesc units: Sesc blocks automated requests to its programme API, and
answered in November 2026 that it offers no access for them. For every other venue it's the
backup: pipeline.py turns to it when the venue's own site fails or lists nothing. The venue's site
always comes first, as it lists weeks ahead and the newsletter two or three days.

Read from its public RSS feed, which holds the last 20 issues whole. The VPS gets a Cloudflare
challenge there (`cf-mitigated: challenge`, 2026-12-21) where a home connection gets the feed, so the
Mac relays it, like the venues in relay.py. Checked against all 20 on
2026-12-21 - an issue is a heading per day, then per cinema, then per showing:

    <h2>SEGUNDA-FEIRA (14/12)</h2>
    <h2>CINESESC</h2>
    <h4>Tudo Pode Ser Visto (2026) | 16h30</h4>
    <ul><li>You Can See Everything / EUA, 174’ / Direção: Nathan Fielder, Lance Oppenheim</li></ul>

A double bill's heading has no years ("Sangue Corsário + Alma Corsária | 17h"); its films are
listed under it, each with its own year and director.
"""

from __future__ import annotations

import logging
import re
import warnings
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime

import httpx
from bs4 import BeautifulSoup, Tag, XMLParsedAsHTMLWarning

from film_bot.config import PROJECT_ROOT
from film_bot.models import NEWSLETTER, RawScreening
from film_bot.scrapers.base import make_client
from film_bot.scrapers.relay import RELAY_DIR, mac_status

logger = logging.getLogger(__name__)

FEED_URL = "https://cinemaemsp.substack.com/feed"
NAME = "Cinema em SP"
# The copy scripts/relay_venues.py uploads.
RELAYED_FEED = PROJECT_ROOT / RELAY_DIR / "newsletter.xml"

# The newsletter's name for each venue. CineSala and most Sesc units only appear now and then, and
# Cine Tutu hasn't yet (its heading here is a guess).
HEADINGS = {
    "CINESESC": "cinesesc",
    "SESC CONSOLAÇÃO": "sesc-consolacao",
    "SESC POMPEIA": "sesc-pompeia",
    "SESC AVENIDA PAULISTA": "sesc-avenida-paulista",
    "SESC 24 DE MAIO": "sesc-24-de-maio",
    "CINEMATECA BRASILEIRA": "cinemateca-brasileira",
    "CINE BELAS ARTES": "belas-artes",
    "INSTITUTO MOREIRA SALLES": "ims-paulista",
    "CINE MARQUISE": "cine-marquise",
    "CINE TUTU": "cine-tutu",
    "CINUSP": "cinusp-paulo-emilio",
    "CINUSP MARIA ANTÔNIA": "cinusp-maria-antonia",
    "CCSP": "ccsp",
    "CINESALA": "cinesala",
    "CCBB": "ccbb",
}

# It comes out about three times a week, so this long without an issue is worth telling the operator.
SILENT_AFTER = timedelta(days=7)

_DAY_RE = re.compile(r"^(?:segunda|ter[çc]a|quarta|quinta|sexta|s[áa]bado|domingo)\b.*\((\d{1,2})/(\d{1,2})\)", re.IGNORECASE)
_TIME_RE = re.compile(r"\b(\d{1,2})h(\d{2})?\b")
_FILM_RE = re.compile(r"^(.+?)\s*\((\d{4})(?!\d)([^)]*)\)")
# The other way a programme of shorts is listed: "Lost Book Found (Jem Cohen, 1996, EUA, 37’)".
_DIRECTOR_FIRST_RE = re.compile(r"^(.+?)\s*\(([^()]+?),\s*(\d{4}),[^)]*\)")
_DIRECTOR_RE = re.compile(r"\bdir(?:eção)?\s*:\s*([^)]+)", re.IGNORECASE)
_LENGTH_RE = re.compile(r",\s*\d+\s*\W*$")


class NewsletterSilent(RuntimeError):
    """No issue for longer than SILENT_AFTER: it may have stopped, or be on holiday."""


@dataclass
class Showing:
    venue_slug: str
    title: str
    year: int | None
    when: datetime
    original_title: str | None
    director: str | None
    issue_url: str


def _text(node: Tag) -> str:
    return re.sub(r"\s+", " ", node.get_text()).strip()


def _lines(details: Tag) -> list[str]:
    for br in details.find_all("br"):
        br.replace_with("\n")
    for block in details.find_all(["p", "li"]):
        block.append("\n")
    return [re.sub(r"\s+", " ", line).strip() for line in details.get_text().split("\n") if line.strip()]


def _director(line: str) -> str | None:
    match = _DIRECTOR_RE.search(line)
    # "A e B" is two people here; the resolver wants commas.
    return re.sub(r"\s+e\s+", ", ", match.group(1)).strip(" .;") if match else None


def _films(heading: str, lines: list[str]) -> list[tuple[str, int, str | None, str | None]]:
    """(title, year, original title, director) of each film in one showing. Films printed with no
    year are left out: with nothing to check a title against, a wrong match is too likely."""
    lines = [line for line in lines if not line.startswith("*")]
    single = _FILM_RE.match(heading)
    if single and " + " not in heading[single.end():]:
        starts = [(0, single.group(1), int(single.group(2)), "")]
        lines = ["", *lines]
    else:
        starts = []
        for i, line in enumerate(lines):
            if other := _DIRECTOR_FIRST_RE.match(line):
                starts.append((i, other.group(1), int(other.group(3)), f"dir: {other.group(2)}"))
            elif film := _FILM_RE.match(line):
                starts.append((i, film.group(1), int(film.group(2)), film.group(3)))
    films = []
    for n, (i, title, year, inline) in enumerate(starts):
        end = starts[n + 1][0] if n + 1 < len(starts) else len(lines)
        block = lines[i + 1 : end]
        director = next((d for d in map(_director, [*block, inline]) if d), None)
        # The original title, when there is one, is the line before "country, minutes".
        first = block[0] if len(block) > 1 else ""
        original = first if first and not _LENGTH_RE.search(first) and not _director(first) else None
        films.append((title.strip(" *"), year, original, director))
    return films


def _date(day: int, month: int, published: date) -> date | None:
    """An issue prints no year: it's the one that puts the day nearest its publication."""
    candidates = []
    for year in (published.year - 1, published.year, published.year + 1):
        try:
            candidates.append(date(year, month, day))
        except ValueError:
            continue
    return min(candidates, key=lambda d: abs(d - published), default=None)


def parse_issue(html: str, url: str, published: date) -> list[Showing]:
    """Every showing at a venue we know, in one issue."""
    showings: list[Showing] = []
    day: date | None = None
    venue: str | None = None
    for node in BeautifulSoup(html, "html.parser").find_all(["h2", "h4"]):
        text = _text(node)
        if node.name == "h2":
            if match := _DAY_RE.match(text):
                day, venue = _date(int(match.group(1)), int(match.group(2)), published), None
            elif text:
                venue = HEADINGS.get(text.upper())
            continue
        heading, bar, time_part = text.rpartition("|")
        times = [(int(h), int(m or 0)) for h, m in _TIME_RE.findall(time_part)]
        if not (day and venue and bar and times):
            continue
        details = node.find_next_sibling()
        lines = _lines(details) if details is not None and details.name == "ul" else []
        for title, year, original, director in _films(heading.strip(), lines):
            for hour, minute in times:
                if hour > 23 or minute > 59:
                    continue
                when = datetime(day.year, day.month, day.day, hour, minute)
                showings.append(Showing(venue, title, year, when, original, director, url))
    return showings


def fetch_live() -> str:
    with make_client() as client:
        resp = client.get(FEED_URL)
        resp.raise_for_status()
        return resp.text


def _fetch_feed() -> str:
    """The feed, or - when it can't be read from here - the copy the Mac last uploaded. How old that
    copy is needs no check of its own: a stale one ends in NewsletterSilent, like a quiet feed."""
    try:
        return fetch_live()
    except httpx.HTTPError as exc:
        if not RELAYED_FEED.exists():
            raise
        logger.info("newsletter unreachable live (%s), reading the relayed copy", exc)
        return RELAYED_FEED.read_text()


def parse_feed(xml: str) -> tuple[datetime | None, list[Showing]]:
    """When the latest issue came out, and every issue's showings."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", XMLParsedAsHTMLWarning)
        soup = BeautifulSoup(xml, "html.parser")
    latest, showings = None, []
    for item in soup.find_all("item"):
        content, pubdate, guid = item.find("content:encoded"), item.find("pubdate"), item.find("guid")
        if content is None or pubdate is None:
            continue
        published = parsedate_to_datetime(pubdate.get_text(strip=True)).astimezone().replace(tzinfo=None)
        latest = max(latest or published, published)
        url = guid.get_text(strip=True) if guid else ""
        showings += parse_issue(content.get_text(), url, published.date())
    return latest, showings


class Newsletter:
    """The feed, fetched at most once per run however many venues ask for it."""

    def __init__(self) -> None:
        self._read: tuple[datetime | None, list[Showing]] | None = None
        self._error: Exception | None = None

    def _load(self) -> tuple[datetime | None, list[Showing]]:
        if self._error is not None:
            raise self._error
        if self._read is None:
            try:
                self._read = parse_feed(_fetch_feed())
            except Exception as exc:
                self._error = exc
                raise
        return self._read

    def screenings(self, slug: str, now: datetime | None = None) -> list[RawScreening]:
        """The venue's sessions still to come, one RawScreening per film. None listed is normal:
        an issue only covers two or three days."""
        now = now or datetime.now()
        latest, showings = self._load()
        if latest is None:
            raise NewsletterSilent("the newsletter's feed is empty")
        if now - latest > SILENT_AFTER:
            raise NewsletterSilent(f"no newsletter since {latest:%d/%m}; {mac_status(RELAYED_FEED.parent)}")
        films: dict[tuple[str, int | None], dict[datetime, Showing]] = defaultdict(dict)
        for showing in showings:
            if showing.venue_slug == slug and showing.when >= now:
                films[(showing.title.lower(), showing.year)][showing.when] = showing
        screenings = []
        for sessions in films.values():
            times = sorted(sessions)
            first = sessions[times[0]]
            screenings.append(
                RawScreening(
                    venue_slug=slug,
                    raw_title=first.title,
                    showtimes=times,
                    detail_url=first.issue_url or None,
                    run_start_date=times[0].date(),
                    run_end_date=times[-1].date(),
                    original_title=first.original_title,
                    film_year=first.year,
                    director=first.director,
                    run_id=f"{NEWSLETTER}:{times[0]:%Y-%m-%d}",
                    source=NEWSLETTER,
                )
            )
        return screenings


class NewsletterVenue:
    """A venue read from the newsletter alone."""

    def __init__(self, slug: str, name: str, newsletter: Newsletter) -> None:
        self.slug, self.name, self.newsletter = slug, name, newsletter

    def fetch_screenings(self) -> list[RawScreening]:
        return self.newsletter.screenings(self.slug)
