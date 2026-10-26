"""Each subscriber's page: every film from their lists on in São Paulo now, with each one's link.

A WhatsApp template can't carry a link per film - its parameters are plain text of at most 1024
characters, and a URL button's variable part is one suffix of a fixed base - so every message
carries a button to this page instead (notifier.PAGE_BUTTON_TEXT). The webhook server renders it live
at /p/<token> (webhook.py, behind Caddy) from what the last pipeline run stored, like reply.py.

An unguessable token per subscriber stands in for a login: the page says whose lists its films
are on, so it mustn't be enumerable, but nothing on it is more private than those (public)
Letterboxd watchlists.

The styling is only what makes it readable on a phone (STYLE) - the visual design is still to be
worked out with Thomas.
"""

from __future__ import annotations

import html
import secrets
import sqlite3
from datetime import date, datetime, timedelta, timezone

from film_bot import digest
from film_bot.config import settings
from film_bot.models import Match

PAGE_PREFIX = "/p/"
TOKEN_BYTES = 16
# A film first sent this recently is marked new: one morning's digest, with some slack.
NEW_FOR = timedelta(hours=36)
# The page has room for more sessions than a message does.
MAX_LISTED_DAYS = 14
# Each film once with its cinemas under it (the default, Thomas's choice 2026-10-25), or the
# messages' grouping by cinema, picked with ?por=.
GROUP_PARAM = "por"
BY_FILM = "filme"
BY_CINEMA = "cinema"

# Readable on a phone, and nothing more (Thomas, 2026-10-26): the phone's own font, a margin,
# breathing room, cinema links big enough to tap, the phone's light/dark setting, "novo" set
# apart, and a readable line length on a computer. Colours, type and layout are still to decide.
STYLE = """
:root { color-scheme: light dark; }
body { margin: 0 auto; max-width: 40rem; padding: 16px; font: 17px/1.5 system-ui, -apple-system, sans-serif; }
h1 { font-size: 1.35em; line-height: 1.25; margin: 0.5em 0; }
h2 { font-size: 1.1em; font-weight: normal; line-height: 1.3; margin: 1.75em 0 0.25em; }
ul { list-style: none; margin: 0; padding: 0; }
li { padding: 0.25em 0; }
.venue { display: block; padding: 0.5em 0 0; }
a.venue { min-height: 44px; box-sizing: border-box; }
.sep { display: none; }
.novo { font-weight: bold; }
"""
NEW = '<span class="novo">novo</span>'

NOTHING_ON = "Nenhum filme das suas listas está em cartaz agora nos cinemas que acompanho."


def ensure_token(conn: sqlite3.Connection, subscriber_id: int) -> str:
    """The subscriber's page token, made the first time it's needed."""
    row = conn.execute("SELECT page_token FROM subscribers WHERE id = ?", (subscriber_id,)).fetchone()
    if row and row[0]:
        return row[0]
    token = secrets.token_urlsafe(TOKEN_BYTES)
    conn.execute("UPDATE subscribers SET page_token = ? WHERE id = ?", (token, subscriber_id))
    conn.commit()
    return token


def page_url(token: str) -> str:
    return f"{settings.public_base_url}{PAGE_PREFIX}{token}"


def subscriber_for_token(conn: sqlite3.Connection, token: str) -> sqlite3.Row | None:
    if not token:
        return None
    conn.row_factory = sqlite3.Row
    return conn.execute(
        "SELECT id, display_name FROM subscribers WHERE page_token = ? AND active = 1", (token,)
    ).fetchone()


def recently_sent(conn: sqlite3.Connection, subscriber_id: int, now: datetime | None = None) -> set[int]:
    """Screening ids first sent to the subscriber within NEW_FOR (sent_at is UTC, as SQLite writes it)."""
    since = ((now or datetime.now(timezone.utc)) - NEW_FOR).strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        "SELECT screening_id FROM notifications_sent WHERE subscriber_id = ? AND sent_at >= ?", (subscriber_id, since)
    )
    return {row[0] for row in rows}


def _link(url: str | None) -> str | None:
    # Some sources hand back junk where a link should be (an IMS permalink came back as "0").
    return url if url and url.startswith(("https://", "http://")) else None


def _title(match: Match, link: str | None = None) -> str:
    listed, known = digest.titles(match)
    title = f"<strong>{html.escape(listed)}</strong>" + (f" ({html.escape(known)})" if known else "")
    return f'<a href="{html.escape(link)}">{title}</a>' if link else title


def _line(fields: list[str]) -> str:
    return " - ".join(f for f in fields if f)


def _switch(group: str) -> str:
    """Plain links between the two groupings; the one shown isn't a link."""
    options = []
    for value, label in ((BY_FILM, "filme"), (BY_CINEMA, "cinema")):
        options.append(label if value == group else f'<a href="?{GROUP_PARAM}={value}">{label}</a>')
    return "<p>Agrupar por: " + " · ".join(options) + "</p>"


def _by_film(matches: list[Match], today: date, new: set[int]) -> list[str]:
    parts = []
    for runs in digest.by_film(matches):
        # The soonest run's titles stand for the film: cinemas print them differently.
        first = runs[0]
        is_new = any(run.screening_id in new for run in runs)
        parts.append(f"<h2>{_line([_title(first), NEW if is_new else '', html.escape(digest.source(first))])}</h2>")
        parts.append("<ul>")
        for run in runs:
            link = _link(run.detail_url)
            venue = html.escape(run.venue_name)
            venue = f'<a class="venue" href="{html.escape(link)}">{venue}</a>' if link else f'<span class="venue">{venue}</span>'
            # The cinema sits on its own line once styled; the separator is for the bare page.
            when = html.escape(digest.sessions(run, today, max_listed_days=MAX_LISTED_DAYS))
            parts.append(f'<li>{venue}<span class="sep"> - </span>{when}</li>')
        parts.append("</ul>")
    return parts


def _by_cinema(matches: list[Match], today: date, new: set[int]) -> list[str]:
    parts = []
    for venue, films in digest.by_venue(matches):
        parts.append(f"<h2>{html.escape(venue)}</h2>")
        parts.append("<ul>")
        for match in films:
            fields = [
                _title(match, _link(match.detail_url)),
                NEW if match.screening_id in new else "",
                html.escape(digest.source(match)),
                html.escape(digest.sessions(match, today, max_listed_days=MAX_LISTED_DAYS)),
            ]
            parts.append(f"<li>{_line(fields)}</li>")
        parts.append("</ul>")
    return parts


def render(
    display_name: str, matches: list[Match], today: date, new: set[int] | None = None, group: str = BY_FILM
) -> str:
    """The page, as a complete HTML document. `new` holds the screening ids to mark as new;
    `group` is BY_FILM (each film once, its cinemas under it) or BY_CINEMA."""
    new = new or set()
    group = group if group in (BY_FILM, BY_CINEMA) else BY_FILM
    esc = html.escape
    parts = [
        "<!doctype html>",
        '<html lang="pt-BR">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<meta name="robots" content="noindex">',
        '<meta name="referrer" content="no-referrer">',
        "<title>Filmes das suas listas em cartaz</title>",
        f"<style>{STYLE}</style>",
        "</head>",
        "<body>",
        "<h1>Filmes das suas listas em cartaz</h1>",
        f"<p>{esc(display_name)} · {esc(digest.format_headline(matches)) if matches else ''}</p>",
    ]
    if not matches:
        parts.append(f"<p>{esc(NOTHING_ON)}</p>")
    else:
        parts.append(_switch(group))
        parts += (_by_film if group == BY_FILM else _by_cinema)(matches, today, new)
    parts += ["</body>", "</html>"]
    return "\n".join(parts) + "\n"
