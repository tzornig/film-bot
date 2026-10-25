"""Scraper for Cine Tutu (Rua Girassol, Vila Madalena; opened 2026-10-02), from its own site.

The site is Squarespace, and its "Em cartaz" collection is one post per film-day, served as JSON
with `?format=json` (20 posts a page, paged by `pagination.nextPageUrl`, newest first). Each post's
excerpt carries everything: a line "DIRECTOR | RATING | 129 MIN | 2026" (sometimes countries in
place of the rating), then one "21h10 :: <ticket link>" line per session. The day is the post's
tag ("qua-28/10") - not its URL, which is sometimes a reused one ("ran-dom-4-10" tagged qui-8/10).

Ingresso.com (theater 1692) is NOT a complete source: on 2026-10-25 it listed 4 of the 17 sessions
from that day to 28/10 - the 13 it lacked were Mostra screenings sold through Velox. The site has
both. Past posts stay up (back to the opening), so only today onward is kept, as for CinUSP.
"""

from __future__ import annotations

import html
import re
import time
from collections import defaultdict
from datetime import date, datetime

import httpx

from film_bot.models import RawScreening
from film_bot.scrapers.base import REQUEST_DELAY_SECONDS, make_client

SLUG = "cine-tutu"
NAME = "Cine Tutu"
SITE = "https://www.cinetutu.com.br"
LISTING_PATH = "/em-cartaz"
# Posts come newest first, about a page per 4 days of programme, so this cap only ever drops
# long-past days - it's a guard against a pagination loop.
MAX_PAGES = 10

_DAY_TAG_RE = re.compile(r"^[a-zç]{3}-(\d{1,2})/(\d{1,2})$")
_SESSION_RE = re.compile(r"\b(\d{1,2})h(\d{2})\s*::")
_YEARS_RE = re.compile(r"^\d{4}(?:\s*\+\s*\d{4})*$")
# Post URLs end in their day ("-mostra-qua-28-10"); the rest is the film's own slug.
_URL_DAY_SUFFIX_RE = re.compile(r"(?:-mostra)?-[a-z]{3}-\d{1,2}-\d{1,2}$")


def _paragraphs(excerpt: str) -> list[str]:
    parts = re.split(r"</p>", excerpt or "")
    return [html.unescape(re.sub(r"<[^>]+>", " ", p)).strip() for p in parts if re.sub(r"<[^>]+>", "", p).strip()]


def _post_day(post: dict, today: date) -> date | None:
    """The post's day, from its tag. Tags have no year: take the one that puts it nearest today."""
    for tag in post.get("tags") or []:
        match = _DAY_TAG_RE.match(tag.strip().lower())
        if match:
            day, month = int(match.group(1)), int(match.group(2))
            candidates = []
            for year in (today.year - 1, today.year, today.year + 1):
                try:
                    candidates.append(date(year, month, day))
                except ValueError:
                    pass
            return min(candidates, key=lambda d: abs((d - today).days)) if candidates else None
    return None


def _parse_post(post: dict, today: date) -> dict | None:
    """{"title", "showtimes", "directors", "years", "url", "film_slug"}, or None for a post that
    isn't a dated screening (the site keeps an untagged "TEMPLATE ..." post)."""
    day = _post_day(post, today)
    title = re.sub(r"\s+", " ", post.get("title") or "").strip()
    if day is None or not title:
        return None
    lines = _paragraphs(post.get("excerpt") or "")
    showtimes = [
        datetime(day.year, day.month, day.day, int(h), int(m)) for line in lines for h, m in _SESSION_RE.findall(line)
    ]
    if not showtimes:
        return None
    fields = [f.strip() for f in lines[0].split("|")] if lines and not _SESSION_RE.search(lines[0]) else []
    years = fields[-1] if fields and _YEARS_RE.match(fields[-1]) else None
    return {
        "title": title,
        "showtimes": showtimes,
        # Co-directors are joined with "E" ("RACHEL SZOR E YUVAL ABRAHAM"); a double bill's
        # directors and years with "+", one per film, in the title's order.
        "directors": [d.strip() for d in fields[0].split("+")] if fields else [],
        "years": [int(y) for y in years.split("+")] if years else [],
        "url": SITE + post["fullUrl"] if post.get("fullUrl") else None,
        "film_slug": _URL_DAY_SUFFIX_RE.sub("", post.get("urlId") or "") or title.lower(),
    }


def _co_directors(raw: str) -> str | None:
    return ", ".join(part.strip() for part in re.split(r"\s+E\s+", raw) if part.strip()) or None


def _to_raw_screenings(posts: list[dict], today: date) -> list[RawScreening]:
    """One run per film, from today onward; a double bill becomes one run per film."""
    runs: dict[str, list[dict]] = defaultdict(list)
    for post in posts:
        parsed = _parse_post(post, today)
        if parsed:
            runs[parsed["film_slug"]].append(parsed)

    screenings = []
    for film_slug, days in runs.items():
        upcoming = [d for d in days if max(d["showtimes"]).date() >= today]
        if not upcoming:
            continue
        showtimes = sorted({when for d in upcoming for when in d["showtimes"] if when.date() >= today})
        first = min(upcoming, key=lambda d: min(d["showtimes"]))
        titles = [t.strip() for t in first["title"].split(" + ") if t.strip()]
        # Directors and years only belong to one film of a bundle when there's one per film.
        directors = first["directors"] if len(first["directors"]) == len(titles) else [None] * len(titles)
        years = first["years"] if len(first["years"]) == len(titles) else [None] * len(titles)
        for title, director, year in zip(titles, directors, years):
            screenings.append(
                RawScreening(
                    venue_slug=SLUG,
                    raw_title=title,
                    showtimes=showtimes,
                    detail_url=first["url"],
                    run_start_date=showtimes[0].date(),
                    run_end_date=showtimes[-1].date(),
                    film_year=year,
                    director=_co_directors(director) if director else None,
                    # Only today onward is kept, so the start date advances daily - key the run
                    # on the film's slug instead.
                    run_id=film_slug,
                )
            )
    return screenings


class CineTutuScraper:
    slug = SLUG
    name = NAME

    def fetch_screenings(self, today: date | None = None) -> list[RawScreening]:
        today = today or date.today()
        posts: list[dict] = []
        with make_client() as client:
            path: str | None = LISTING_PATH
            for _ in range(MAX_PAGES):
                # Merged, not passed as params=: that would drop the next page's own ?offset=.
                resp = client.get(httpx.URL(SITE + path).copy_merge_params({"format": "json"}))
                resp.raise_for_status()
                data = resp.json()
                posts.extend(data.get("items") or [])
                pagination = data.get("pagination") or {}
                path = pagination.get("nextPageUrl") if pagination.get("nextPage") else None
                if not path:
                    break
                time.sleep(REQUEST_DELAY_SECONDS)
        return _to_raw_screenings(posts, today)
