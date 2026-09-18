"""Scraper for IMS Paulista (Instituto Moreira Salles, Av. Paulista).

IMS's own programme page is a Vue app fed by a custom WordPress endpoint, filterable by unit and
returning seven days per request from `start_date` (epoch ms):
https://ims.com.br/wp-json/ims/v1/programacao-unidade-posts?unidade=11&start_date=...
Unit ids come from the page's inline `unidadesSlug` (11 = São Paulo, 4 = Rio, 13 = Poços). The
generic `tribe/events/v1` feed on the same site mixes all three units with no venue field, so it
can't be used for this.

Why not Ingresso.com, like Belas Artes? Checked 2026-09-18: Ingresso carried every paid IMS
Paulista session but none of the free ("Livre") ones - which that week were the whole Abbas
Kiarostami retrospective and two shorts programmes.
"""

from __future__ import annotations

import html
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from film_bot.models import RawScreening
from film_bot.scrapers.base import REQUEST_DELAY_SECONDS, make_client

SLUG = "ims-paulista"
NAME = "IMS Paulista"
UNIT_ID = "11"
PROGRAMME_API_URL = "https://ims.com.br/wp-json/ims/v1/programacao-unidade-posts"

SAO_PAULO = ZoneInfo("America/Sao_Paulo")

# IMS publishes about two weeks ahead; stop at the first empty week, with a cap in case the API
# ever starts returning something for every week.
MAX_WEEKS = 8

# Unit programming also covers exhibitions, courses and talks - "Cinema" is the screening tag.
FILM_TYPE = "Cinema"

# One `observacoes` line per session, e.g. "Direção de Larisa Shepitko e Elem Klimov // Parte da
# mostra O cinema de Larisa Shepitko". Shorts programmes say "Vários diretores" instead.
_DIRECTOR_RE = re.compile(r"^Direção de (.+?)(?:\s*//.*)?$")

# A film page (/filme/...) has an "Informações" box reading "2025. 75min. 10 anos", sometimes
# after a country line ("Brasil<br>2026. 104min. 12 anos"). Sessions that belong to a mostra link
# to the mostra's page instead, which has no single year.
_YEAR_RE = re.compile(r"Informações</h2>\s*<div[^>]*>(?:[^<]|<br\s*/?>)*?\b(\d{4})\.")


def _director(event: dict) -> str | None:
    for line in event.get("observacoes") or []:
        match = _DIRECTOR_RE.match(html.unescape(line).strip())
        if match:
            # "A e B" -> "A, B": tmdb.resolve_best_match takes comma-separated co-directors.
            return ", ".join(name.strip() for name in re.split(r",| e ", match.group(1)) if name.strip())
    return None


def _showtimes(event: dict) -> list[datetime]:
    # Not true epoch seconds: IMS stores São Paulo wall-clock time as if it were UTC (1789740000
    # is 17:00 UTC, but the session is at 14h local, per the event's own "dates" label). Reading
    # them as UTC gives the naive local times the rest of the pipeline uses.
    return [
        datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None) for ts in event.get("horarios") or []
    ]


def _fetch_week(client: httpx.Client, start: datetime) -> list[dict]:
    # Unlike the session times (see _showtimes), start_date is a real epoch: São Paulo midnight
    # as true UTC ms starts the week on the right day, the local-as-UTC value a day early.
    epoch_ms = str(int(start.timestamp() * 1000))
    resp = client.get(
        PROGRAMME_API_URL,
        params={"unidade": UNIT_ID, "date": epoch_ms, "viewing": "list", "start_date": epoch_ms},
    )
    resp.raise_for_status()
    # Days with events are {key: event} objects; empty days come back as [] instead.
    return [
        event
        for day in resp.json().get("eventos_por_dia", {}).values()
        if isinstance(day, dict)
        for event in day.values()
    ]


def _fetch_events(client: httpx.Client) -> list[dict]:
    today = datetime.now(SAO_PAULO).replace(hour=0, minute=0, second=0, microsecond=0)
    events: list[dict] = []
    for week in range(MAX_WEEKS):
        week_events = _fetch_week(client, today + timedelta(days=7 * week))
        if not week_events:
            break
        events.extend(week_events)
        time.sleep(REQUEST_DELAY_SECONDS)
    return events


def _fetch_year(client: httpx.Client, url: str) -> int | None:
    resp = client.get(url)
    resp.raise_for_status()
    match = _YEAR_RE.search(resp.text)
    return int(match.group(1)) if match else None


def _is_film(event: dict) -> bool:
    return str(event.get("unidade")) == UNIT_ID and FILM_TYPE in (event.get("tipos") or [])


class ImsScraper:
    slug = SLUG
    name = NAME

    def fetch_screenings(self) -> list[RawScreening]:
        with make_client() as client:
            events = [event for event in _fetch_events(client) if _is_film(event)]

            # Every session is its own event; group by the film (or mostra/session) post it's
            # attached to, plus title - a mostra's films all share that post.
            runs: dict[tuple[str, str], list[dict]] = defaultdict(list)
            for event in events:
                content_id = str((event.get("conteudo_associado") or {}).get("conteudo") or event["ID"])
                runs[(content_id, html.unescape(event["post_title"]).strip())].append(event)

            year_by_url: dict[str, int | None] = {}
            screenings: list[RawScreening] = []
            for (content_id, title), run_events in runs.items():
                showtimes = sorted(dt for event in run_events for dt in _showtimes(event))
                if not showtimes:
                    continue
                first = run_events[0]
                url = first.get("permalink")
                titles = [t.strip() for t in title.split(" + ") if t.strip()]
                bundled = len(titles) > 1

                year = None
                if url and "/filme/" in url and not bundled:
                    if url not in year_by_url:
                        try:
                            year_by_url[url] = _fetch_year(client, url)
                        except httpx.HTTPError:
                            year_by_url[url] = None
                        time.sleep(REQUEST_DELAY_SECONDS)
                    year = year_by_url[url]

                screenings.extend(
                    RawScreening(
                        venue_slug=SLUG,
                        raw_title=film_title,
                        showtimes=showtimes,
                        detail_url=url,
                        run_start_date=showtimes[0].date(),
                        run_end_date=showtimes[-1].date(),
                        film_year=year,
                        director=None if bundled else _director(first),
                        # The API only lists today onward, so run_start_date advances daily.
                        run_id=content_id,
                    )
                    for film_title in titles
                )
        return screenings
