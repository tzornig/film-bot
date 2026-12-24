"""One run's matches for one subscriber, rendered as a single WhatsApp message.

Replaces one message per film (see the 2026-09-19 run: 10 sent, 3 delivered - WhatsApp drops
marketing messages past a per-person limit, silently). One message per run means one message to
drop or deliver, and it labels each film's source inline ("sua lista" / "lista de Giulia" / "lista dos dois"), so the
own-list and followed-list templates collapse into one.

The whole list has to be ONE line: a template *parameter* may not contain a newline, a tab, or 4+
consecutive spaces, and Meta rejects the send outright if it does. The template's own fixed text
carries the line breaks (see notifier.SCREENING_DIGEST_TEMPLATE), so the structure here is
punctuation: " | " between cinemas, " • " between films (never commas - real titles contain them,
e.g. "Cinema, Aspirinas e Urubus"), " - " between a film's fields.
"""

from __future__ import annotations

from datetime import date, datetime

from film_bot.models import MOSTRA, Match
from film_bot.scrapers import mostra
from film_bot.tmdb import normalize_title

# Meta's limit is 1024 characters per parameter. Stay under it: a busy week (2026-09-19: 10 films
# for one subscriber) fits easily, a festival week might not, and an over-long parameter is
# rejected at send time - the one failure mode this whole redesign exists to avoid.
MAX_LIST_CHARS = 900

_WEEKDAYS = ("seg", "ter", "qua", "qui", "sex", "sáb", "dom")

# Sources that are a festival: it screens each film once at several cinemas, so by cinema a message
# would repeat every film. They get a heading of their own instead, with each film under it once.
FESTIVALS = {MOSTRA: mostra.NAME}

# Past this many distinct days, a film's sessions read as a range rather than a list.
MAX_LISTED_DAYS = 3


def _day(when: date, today: date) -> str:
    delta = (when - today).days
    if delta == 0:
        return "hoje"
    if delta == 1:
        return "amanhã"
    return f"{_WEEKDAYS[when.weekday()]} {when:%d/%m}"


def _time(moment: datetime) -> str:
    return f"{moment.hour}h" if moment.minute == 0 else f"{moment.hour}h{moment.minute:02d}"


def sessions(match: Match, today: date, max_listed_days: int = MAX_LISTED_DAYS) -> str:
    """When this run plays: "hoje 17h", "qua 23/09 19h; qui 01/10 16h", "de 18/09 a 23/09".

    Sessions are only listed when they cover the whole run - CineSesc publishes just a run's first
    session, so its multi-day runs stay a range. A 00:00 time is a date with no time (Sesc Digital).
    """
    start, end = match.run_start_date, match.run_end_date or match.run_start_date
    if start is None:
        return ""
    sessions = sorted(set(match.showtimes))
    days = sorted({s.date() for s in sessions})
    complete = bool(sessions) and sessions[0].date() == start and sessions[-1].date() == end
    if complete and len(days) <= max_listed_days:
        parts = []
        for day in days:
            times = [_time(s) for s in sessions if s.date() == day and (s.hour, s.minute) != (0, 0)]
            parts.append(" ".join([_day(day, today), *times]))
        return "; ".join(parts)
    if start == end:
        return _day(start, today)
    return f"de {_day(start, today)} a {_day(end, today)}"


def next_session(match: Match, today: date) -> str:
    """A message's short version of sessions(): the next one, and how many follow it - "sex 04/12
    20h50 (+2)" (Thomas's choice, 2026-12-21). The page lists them all. A run whose sessions
    aren't all known stays a range."""
    start, end = match.run_start_date, match.run_end_date or match.run_start_date
    ordered = sorted(set(match.showtimes))
    if start is None or not ordered or ordered[0].date() != start or ordered[-1].date() != end:
        return sessions(match, today)
    first = ordered[0]
    text = _day(first.date(), today)
    if (first.hour, first.minute) != (0, 0):
        text += f" {_time(first)}"
    return f"{text} (+{len(ordered) - 1})" if len(ordered) > 1 else text


# A title long enough to crowd out the rest of the line is shown up to its subtitle: "Dr.
# Strangelove or: How I Learned to Stop Worrying and Love the Bomb" -> "Dr. Strangelove".
MAX_ALT_TITLE_CHARS = 40


def _shorten(title: str) -> str:
    if len(title) <= MAX_ALT_TITLE_CHARS:
        return title
    for separator in (" or:", ":", " -"):
        head = title.split(separator)[0]
        if head != title and len(head) <= MAX_ALT_TITLE_CHARS:
            return head
    return title


def titles(match: Match) -> tuple[str, str | None]:
    """The title as the cinema prints it, and the watchlist's own title when they differ ("Um Cão
    Andaluz", "Un Chien Andalou") - the first is what's on the door, the second is what the
    subscriber put on their list."""
    listed = (match.listing_title or match.film_title).strip()
    known = (match.film_title or "").strip()
    if known and normalize_title(known) != normalize_title(listed):
        return listed, _shorten(known)
    return listed, None


def _title(match: Match) -> str:
    """Only the cinema's title: the watchlist's own, when it differs, is on the page."""
    return f"*{titles(match)[0]}*"


def _join_pt(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " e " + items[-1]


def source(match: Match) -> str:
    """Whose list(s) the film is on: "sua lista", "lista de Giulia", or "lista dos dois" when it's
    on the subscriber's own list and one they follow (Thomas's wording, 2026-09-20).

    Always "de Giulia", never "da/do": the article agrees with the name's gender, which a
    display_name doesn't tell us.
    """
    if match.is_own_watchlist and len(match.also_on_display_names) == 1:
        return "lista dos dois"
    first = "sua lista" if match.is_own_watchlist else f"lista de {match.watchlist_owner_display_name}"
    if not match.also_on_display_names:
        return first
    # Three or more lists: name them, since "dos dois" no longer says who.
    return _join_pt([first, *(f"a de {name}" for name in match.also_on_display_names)])


def _sort_key(match: Match) -> tuple:
    return (match.run_start_date or date.max, match.venue_name, match.film_title)


def by_venue(matches: list[Match]) -> list[tuple[str, list[Match]]]:
    """(cinema, its films), soonest cinema first, and each cinema's films soonest first."""
    groups: dict[str, list[Match]] = {}
    for match in sorted(matches, key=_sort_key):
        groups.setdefault(match.venue_name, []).append(match)
    return list(groups.items())


def _soonest_key(match: Match) -> tuple:
    # A run with no known sessions (CineSesc's) sorts after that day's timed ones.
    return (match.run_start_date or date.max, min(match.showtimes, default=datetime.max), match.venue_name)


def by_film(matches: list[Match]) -> list[list[Match]]:
    """Each film's runs, one per cinema: the soonest film first, and its soonest cinema first."""
    groups: dict[int, list[Match]] = {}
    for match in sorted(matches, key=_soonest_key):
        groups.setdefault(match.tmdb_id, []).append(match)
    return list(groups.values())


def _festival_next_session(runs: list[Match], today: date) -> str:
    """The film's next session at the festival, which cinema it's at, and how many follow it in any of
    them: "sáb 24/10 15h, MIS (+3)"."""
    ordered = sorted({(session, run.venue_name) for run in runs for session in run.showtimes})
    if not ordered:
        return next_session(runs[0], today)
    first, venue = ordered[0]
    more = f" (+{len(ordered) - 1})" if len(ordered) > 1 else ""
    return f"{_day(first.date(), today)} {_time(first)}, {venue}{more}"


def _groups(matches: list[Match], today: date) -> list[tuple[str, list[str]]]:
    """(cinema or festival, [one film's line, ...]), soonest first."""

    def line(match: Match, when: str) -> str:
        return " - ".join(filter(None, [_title(match), source(match), when]))

    # Each with its first day, to put cinemas and festivals in one order.
    groups = [
        (films[0].run_start_date or date.max, venue, [line(m, next_session(m, today)) for m in films])
        for venue, films in by_venue([m for m in matches if m.source not in FESTIVALS])
    ]
    for festival, name in FESTIVALS.items():
        films = by_film([m for m in matches if m.source == festival])
        if films:
            first_day = films[0][0].run_start_date or date.max
            groups.append((first_day, name, [line(runs[0], _festival_next_session(runs, today)) for runs in films]))
    return [(name, lines) for _, name, lines in sorted(groups, key=lambda group: group[:2])]


def _trim(groups: list[tuple[str, list[str]]]) -> None:
    """Drop the furthest-out film, in place."""
    if len(groups[-1][1]) > 1:
        groups[-1][1].pop()
    else:
        groups.pop()


def format_film_list(matches: list[Match], today: date | None = None) -> str:
    """The message's film list, as one line grouped by cinema, soonest cinema first."""
    groups = _groups(matches, today or date.today())
    line = _render(groups)
    dropped = 0
    # Trim from the end (the furthest-out cinema) until it fits, rather than lose the whole send.
    while len(line) > MAX_LIST_CHARS and groups:
        _trim(groups)
        dropped += 1
        line = _render(groups, dropped)
    return line


def _render(groups: list[tuple[str, list[str]]], dropped: int = 0) -> str:
    line = " | ".join(f"{venue}: " + " • ".join(films) for venue, films in groups if films)
    if dropped:
        line += f" | e mais {dropped} filme(s)"
    return line


def format_headline(matches: list[Match]) -> str:
    """The header's count: "10 filmes em 4 cinemas"."""
    films = len({m.tmdb_id for m in matches})
    venues = len({m.venue_name for m in matches})
    return (
        f"{films} filme{'s' if films != 1 else ''} em "
        f"{venues} cinema{'s' if venues != 1 else ''}"
    )


# The text goes out as the body of a message with the page button (notifier.send_page_text),
# which Meta caps at 1024 characters. What's trimmed is still on the page.
MAX_TEXT_CHARS = 1024


def format_text(matches: list[Match], intro: str, today: date | None = None) -> str:
    """The same list as free-form text, for when the subscriber's 24-hour window is open (a
    digest, or the reply to their own message). Unlike a template parameter, free text may
    contain line breaks, so each cinema gets a heading and each film its own line."""
    groups = _groups(matches, today or date.today())
    head = f"{intro} ({format_headline(matches)}):"
    text = _render_text(head, groups)
    dropped = 0
    while len(text) > MAX_TEXT_CHARS and groups:
        _trim(groups)
        dropped += 1
        text = _render_text(head, groups, dropped)
    return text


def _render_text(head: str, groups: list[tuple[str, list[str]]], dropped: int = 0) -> str:
    blocks = [head] + ["\n".join([f"*{venue}*"] + [f"• {film}" for film in films]) for venue, films in groups if films]
    if dropped:
        blocks.append(f"e mais {dropped} filme(s)")
    return "\n\n".join(blocks)
