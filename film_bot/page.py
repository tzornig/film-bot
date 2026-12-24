"""Each subscriber's page: every film from their lists on in São Paulo now, with each one's link.

A WhatsApp template can't carry a link per film - its parameters are plain text of at most 1024
characters, and a URL button's variable part is one suffix of a fixed base - so every message
carries a button to this page instead (notifier.PAGE_BUTTON_TEXT). The webhook server renders it live
at /p/<token> (webhook.py, behind Caddy) from what the last pipeline run stored, like reply.py.

An unguessable token per subscriber stands in for a login: the page says whose lists its films
are on, so it mustn't be enumerable, but nothing on it is more private than those (public)
Letterboxd watchlists.

The styling is only what makes it readable on a phone (STYLE), which is how Thomas wants it for now
(2026-12-21).
"""

from __future__ import annotations

import html
import secrets
import sqlite3
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode

from film_bot import digest
from film_bot.config import settings
from film_bot.film_card import FilmCard
from film_bot.models import Match
from film_bot.scrapers import mostra, newsletter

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
# Whose films to show, picked with ?lista=: every list mixed (the default), the subscriber's own,
# or a followed one by its owner's name. A film on both lists is in each.
LIST_PARAM = "lista"
ALL_LISTS = "todas"
OWN_LIST = "minha"

# Readable on a phone, and nothing more (Thomas, 2026-10-26): the phone's own font, a margin,
# breathing room, cinema links big enough to tap, the phone's light/dark setting, "novo" set
# apart, a small poster beside each film, and a readable line length on a computer.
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
select { font: inherit; padding: 0.4em; min-height: 44px; }
.film { display: flex; gap: 14px; margin: 1.75em 0 0; }
.film > div { flex: 1; min-width: 0; }
.film h2 { margin-top: 0; }
.poster { width: 84px; height: 126px; object-fit: cover; flex: none; }
.details { margin: 0 0 0.25em; font-size: 0.9em; }
footer { margin: 3em 0 1em; font-size: 0.8em; }
"""
NEW = '<span class="novo">novo</span>'
NEWSLETTER_BASE = newsletter.FEED_URL.removesuffix("feed")
SESC_PROGRAMME_URL = "https://www.sescsp.org.br/programacao/?id=52&unidade=CineSesc"
# Why CineSesc shows only the next few days, and where to see further ahead.
SESC_NOTE = (
    f'CineSesc: só os próximos dias, pela newsletter <a href="{NEWSLETTER_BASE}">{newsletter.NAME}</a>. '
    f'<a href="{html.escape(SESC_PROGRAMME_URL)}">Programação completa no site do Sesc</a>'
)

NOTHING_ON = "Nenhum filme das suas listas está em cartaz agora nos cinemas que acompanho."
NOTHING_ON_LIST = "Nenhum filme desta lista está em cartaz agora nos cinemas que acompanho."
# The notice TMDB's API terms ask for, translated.
TMDB_NOTICE = "Este produto usa a API do TMDB, mas não é endossado nem certificado pelo TMDB."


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


def _credit(url: str | None) -> str:
    if url and url.startswith(NEWSLETTER_BASE):
        return f" (via {newsletter.NAME})"
    if url and url.startswith(mostra.SITE):
        return f" ({mostra.NAME})"
    return ""


def _title(match: Match, link: str | None = None) -> str:
    listed, known = digest.titles(match)
    title = f"<strong>{html.escape(listed)}</strong>" + (f" ({html.escape(known)})" if known else "")
    return f'<a href="{html.escape(link)}">{title}</a>' if link else title


def _line(fields: list[str]) -> str:
    return " - ".join(f for f in fields if f)


def _switch(group: str, shown_list: str) -> str:
    """Plain links between the two groupings, keeping the list; the one shown isn't a link."""
    options = []
    for value, label in ((BY_FILM, "filme"), (BY_CINEMA, "cinema")):
        query = {GROUP_PARAM: value, **({LIST_PARAM: shown_list} if shown_list != ALL_LISTS else {})}
        options.append(label if value == group else f'<a href="?{html.escape(urlencode(query))}">{label}</a>')
    return "<p>Agrupar por: " + " · ".join(options) + "</p>"


def _list_filter(shown_list: str, followed: list[str], group: str) -> str:
    """The dropdown of lists, keeping the grouping. Picking one reloads the page by itself; the
    button is only for a browser with JavaScript off."""
    everything = "As duas listas" if len(followed) == 1 else "Todas as listas"
    options = [(ALL_LISTS, everything), (OWN_LIST, "Só a minha"), *((name, f"Só a de {name}") for name in followed)]
    rendered = "".join(
        f'<option value="{html.escape(value)}"{" selected" if value == shown_list else ""}>{html.escape(label)}</option>'
        for value, label in options
    )
    keep = f'<input type="hidden" name="{GROUP_PARAM}" value="{group}">' if group != BY_FILM else ""
    return (
        f'<form><label>Filmes de: <select name="{LIST_PARAM}" onchange="this.form.submit()">{rendered}</select></label>'
        f"{keep}<noscript> <button>Filtrar</button></noscript></form>"
    )


def on_list(match: Match, shown_list: str) -> bool:
    if shown_list == ALL_LISTS:
        return True
    if shown_list == OWN_LIST:
        return match.is_own_watchlist
    followed = match.also_on_display_names + ([] if match.is_own_watchlist else [match.watchlist_owner_display_name])
    return shown_list in followed


def _runtime(minutes: int) -> str:
    hours, rest = divmod(minutes, 60)
    return f"{hours}h{rest:02d}" if hours else f"{rest} min"


def _film(card: FilmCard | None, body: list[str]) -> list[str]:
    """`body` (title first) beside the film's poster, its details right under the title."""
    card = card or FilmCard()
    poster = (
        # No alt text: the title is right beside it.
        f'<img class="poster" src="{html.escape(card.poster_url)}" alt="" width="84" height="126" loading="lazy">'
        if card.poster_url
        else ""
    )
    facts = [str(card.year or ""), html.escape(card.directors or ""), _runtime(card.runtime) if card.runtime else ""]
    if card.letterboxd_url:
        facts.append(f'<a href="{html.escape(card.letterboxd_url)}">Letterboxd</a>')
    details = " · ".join(f for f in facts if f)
    title, *rest = body
    return [
        f'<section class="film">{poster}<div>',
        title,
        *([f'<p class="details">{details}</p>'] if details else []),
        *rest,
        "</div></section>",
    ]


def _by_film(matches: list[Match], today: date, new: set[int], cards: dict[int, FilmCard]) -> list[str]:
    parts = []
    for runs in digest.by_film(matches):
        # The soonest run's titles stand for the film: cinemas print them differently.
        first = runs[0]
        is_new = any(run.screening_id in new for run in runs)
        body = [f"<h2>{_line([_title(first), NEW if is_new else '', html.escape(digest.source(first))])}</h2>", "<ul>"]
        for run in runs:
            link = _link(run.detail_url)
            venue = html.escape(run.venue_name)
            venue = f'<a class="venue" href="{html.escape(link)}">{venue}</a>' if link else f'<span class="venue">{venue}</span>'
            # The cinema sits on its own line once styled; the separator is for the bare page.
            when = html.escape(digest.sessions(run, today, max_listed_days=MAX_LISTED_DAYS)) + _credit(link)
            body.append(f'<li>{venue}<span class="sep"> - </span>{when}</li>')
        body.append("</ul>")
        parts += _film(cards.get(first.tmdb_id), body)
    return parts


def _by_cinema(matches: list[Match], today: date, new: set[int], cards: dict[int, FilmCard]) -> list[str]:
    parts = []
    for venue, films in digest.by_venue(matches):
        parts.append(f"<h2>{html.escape(venue)}</h2>")
        for match in films:
            fields = [
                _title(match, _link(match.detail_url)),
                NEW if match.screening_id in new else "",
                html.escape(digest.source(match)),
            ]
            when = html.escape(digest.sessions(match, today, max_listed_days=MAX_LISTED_DAYS)) + _credit(match.detail_url)
            parts += _film(cards.get(match.tmdb_id), [f"<div>{_line(fields)}</div>", f"<div>{when}</div>"])
    return parts


def render(
    display_name: str,
    matches: list[Match],
    today: date,
    new: set[int] | None = None,
    group: str = BY_FILM,
    cards: dict[int, FilmCard] | None = None,
    followed: list[str] | None = None,
    shown_list: str = ALL_LISTS,
) -> str:
    """The page, as a complete HTML document. `new` holds the screening ids to mark as new;
    `group` is BY_FILM (each film once, its cinemas under it) or BY_CINEMA; `cards` has each
    film's details by tmdb id; `followed` names the owners of the other lists the subscriber
    follows, and `shown_list` is the one picked (LIST_PARAM) - anything unknown shows them all."""
    new, cards, followed = new or set(), cards or {}, followed or []
    shown_list = shown_list if shown_list in (OWN_LIST, *followed) else ALL_LISTS
    any_match = bool(matches)
    matches = [m for m in matches if on_list(m, shown_list)]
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
    if any_match and followed:
        parts.append(_list_filter(shown_list, followed, group))
    if not matches:
        parts.append(f"<p>{esc(NOTHING_ON_LIST if any_match else NOTHING_ON)}</p>")
    else:
        parts.append(_switch(group, shown_list))
        parts += (_by_film if group == BY_FILM else _by_cinema)(matches, today, new, cards)
    notice = f"<p>{esc(TMDB_NOTICE)}</p>" if matches else ""
    parts.append(f"<footer><p>{SESC_NOTE}</p>{notice}</footer>")
    parts += ["</body>", "</html>"]
    return "\n".join(parts) + "\n"
