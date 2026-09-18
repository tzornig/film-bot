"""Scraper for cinemas that sell through Velox Tickets (veloxtickets.com) - starting with CineSala.

A cinema's Velox page lists the dates it has on sale, and each date's page embeds the day's
programme as JSON (`var placeEventsDetailData = [...]`): per film its title, original title and
every session's start time. That's exact data, where CineSala's own site prints the week as prose
("14h*, *Sessão somente nos dias 18, 21 e 22/09") that would have to be interpreted.

Checked 2026-09-18 against cinesala.com.br/em-cartaz: the same six films on the same dates, and
neither lists anything past the current week. The site also prints the director, but Velox's
original title ("O Apego" -> "L'Attachement") is the stronger key for TMDB. A ticket seller only
lists what it sells, though - if CineSala starts running free sessions, check the site again (IMS
on Ingresso.com missed exactly those; see ims.py).

`releaseDate` is deliberately not used as the film's year: it's the Brazilian (re-)release date -
Akira's relançamento is listed as 2026.
"""

from __future__ import annotations

import json
import re
import time
from collections import defaultdict
from datetime import date, datetime

from film_bot.models import RawScreening
from film_bot.scrapers.base import REQUEST_DELAY_SECONDS, make_client

VELOX_BASE = "https://www.veloxtickets.com/Portal/Local/Cinema"
_DATA_MARKER = "var placeEventsDetailData = "


def _embedded_events(html: str) -> list[dict]:
    """The date page's programme JSON, or [] for a date with no sessions."""
    start = html.find(_DATA_MARKER)
    if start < 0:
        return []
    events, _ = json.JSONDecoder().raw_decode(html, start + len(_DATA_MARKER))
    return events


class VeloxScraper:
    def __init__(self, slug: str, name: str, city: str, place: str, place_code: str, site_url: str):
        """`city`/`place`/`place_code` are the cinema's Velox URL parts, e.g. CineSala's page is
        /Portal/Local/Cinema/Sao-Paulo/CINESALA/CSL. `site_url` is the cinema's own programme page,
        the link subscribers get."""
        self.slug, self.name, self.site_url = slug, name, site_url
        self._place_url = f"{VELOX_BASE}/{city}/{place}/{place_code}"
        self._date_link_re = re.compile(re.escape(f"/{city}/{place}/{place_code}/") + r"(\d{4}-\d{2}-\d{2})")

    def fetch_screenings(self) -> list[RawScreening]:
        with make_client() as client:
            landing = client.get(self._place_url)
            landing.raise_for_status()
            days = sorted({date.fromisoformat(d) for d in self._date_link_re.findall(landing.text)})

            events: dict[int, dict] = {}
            showtimes: dict[int, list[datetime]] = defaultdict(list)
            for day in days:
                time.sleep(REQUEST_DELAY_SECONDS)
                resp = client.get(f"{self._place_url}/{day.isoformat()}")
                resp.raise_for_status()
                for entry in _embedded_events(resp.text):
                    event = entry["event"]
                    events[event["eventID"]] = event
                    for room in entry.get("rooms") or []:
                        for session in room.get("schedules") or []:
                            hour, minute = map(int, session["startTime"].split(":"))
                            showtimes[event["eventID"]].append(datetime(day.year, day.month, day.day, hour, minute))

        screenings = []
        for event_id, event in events.items():
            times = sorted(set(showtimes[event_id]))
            if not times:
                continue
            screenings.append(
                RawScreening(
                    venue_slug=self.slug,
                    raw_title=event["eventTitle"].strip(),
                    showtimes=times,
                    detail_url=self.site_url,
                    run_start_date=times[0].date(),
                    run_end_date=times[-1].date(),
                    original_title=(event.get("originalTitle") or "").strip() or None,
                    # Velox only lists dates still on sale, so the start date advances daily - key the
                    # run on Velox's own film id instead (see RawScreening.run_id).
                    run_id=str(event_id),
                )
            )
        return screenings
