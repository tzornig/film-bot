"""A venue scraped somewhere else and handed over as a file.

Cinemateca, Belas Artes and IMS answer 403 to the VPS's datacenter IP (Cinemateca with
`cf-mitigated: challenge`, found 2026-09-17; the other two found 2026-09-22) but serve a
Brazilian home connection normally. So the Mac scrapes them daily (scripts/relay_venues.py) and
uploads the result; on the VPS, RelayedScraper tries the venue live first and falls back to that
file. If a venue ever allows the VPS's IP, the live fetch just starts working and the file stops
being read - nothing to change.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, fields
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx

from film_bot.models import RawScreening
from film_bot.scrapers.base import Scraper

logger = logging.getLogger(__name__)

# Older than this and the file is ignored: listings change (sessions added, cancelled), and a
# week-old copy means the Mac job has stopped - better a visible warning than stale alerts.
MAX_AGE = timedelta(days=7)

# The Mac uploads at least the newsletter's feed every evening, so a longer gap is worth a mention.
MAC_SILENT_AFTER = timedelta(days=1)

_DATE_FIELDS = {"run_start_date", "run_end_date"}

RELAY_DIR = "data/relay"


def remote_path_for(slug: str, suffix: str = "json") -> str:
    """Where scripts/relay_venues.py uploads a venue, and RelayedScraper reads it on the VPS."""
    return f"/opt/film-bot/{RELAY_DIR}/{slug}.{suffix}"


def mac_status(relay_dir: Path, now: datetime | None = None) -> str:
    """Whether the Mac is still uploading, in a few words for the operator's alert (health.py).

    Judged by the newest upload of any kind. A venue's own copy can't tell: the Mac keeps the last
    one when the venue lists nothing, so an old copy looks the same whether the Mac or the venue
    went quiet."""
    uploads = [path.stat().st_mtime for path in relay_dir.glob("*") if path.suffix in (".json", ".xml")]
    if not uploads:
        return "nothing uploaded by the Mac relay"
    last = datetime.fromtimestamp(max(uploads))
    if (now or datetime.now()) - last > MAC_SILENT_AFTER:
        return f"Mac relay silent since {last:%d/%m}"
    return "Mac relay running"


def to_json(screenings: list[RawScreening], fetched_at: datetime | None = None) -> str:
    fetched_at = fetched_at or datetime.now()

    def encode(value: object) -> object:
        if isinstance(value, (date, datetime)):
            return value.isoformat()
        raise TypeError(f"can't encode {type(value).__name__}")

    return json.dumps(
        {"fetched_at": fetched_at.isoformat(), "screenings": [asdict(s) for s in screenings]},
        default=encode,
        ensure_ascii=False,
    )


def from_json(text: str) -> tuple[datetime, list[RawScreening]]:
    data = json.loads(text)
    known = {f.name for f in fields(RawScreening)}
    screenings = []
    for item in data["screenings"]:
        item = {k: v for k, v in item.items() if k in known}
        item["showtimes"] = [datetime.fromisoformat(t) for t in item.get("showtimes", [])]
        for key in _DATE_FIELDS:
            if item.get(key):
                item[key] = date.fromisoformat(item[key])
        screenings.append(RawScreening(**item))
    return datetime.fromisoformat(data["fetched_at"]), screenings


def _is_over(screening: RawScreening, today: date) -> bool:
    last = screening.run_end_date or max((t.date() for t in screening.showtimes), default=None)
    return last is not None and last < today


class RelayedScraper:
    """`live`, or - when that fails - the copy another machine last uploaded to `path`."""

    def __init__(self, live: Scraper, path: Path) -> None:
        self.live = live
        self.path = path
        self.slug = live.slug
        self.name = live.name

    def fetch_screenings(self) -> list[RawScreening]:
        try:
            return self.live.fetch_screenings()
        except httpx.HTTPError as exc:
            logger.info("%s unreachable live (%s), reading the relayed copy", self.slug, exc)

        try:
            fetched_at, screenings = from_json(self.path.read_text())
        except FileNotFoundError:
            logger.warning("%s: no relayed copy at %s", self.slug, self.path)
            return []
        age = datetime.now() - fetched_at
        if age > MAX_AGE:
            logger.warning("%s: relayed copy is %s old, ignoring it - is the Mac job running?", self.slug, age)
            return []
        today = date.today()
        current = [s for s in screenings if not _is_over(s, today)]
        logger.info("%s: %d screening(s) from the copy relayed at %s", self.slug, len(current), fetched_at)
        return current
