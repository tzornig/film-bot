"""Tests for the Ingresso.com scraper. Network calls go through httpx.MockTransport against
payloads trimmed from the real sessions/events API responses (September 2026)."""

import json
from datetime import date, datetime

import httpx

import film_bot.scrapers.ingresso as ingresso_module
from film_bot.scrapers.ingresso import API_BASE, IngressoScraper, _clean_title


def _session(local_date: str) -> dict:
    return {"date": {"localDate": local_date}}


def _movie(movie_id: str, title: str, original_title: str, sessions: list[str], url_key: str = "x") -> dict:
    return {
        "id": movie_id,
        "title": title,
        "originalTitle": original_title,
        "siteURLByTheater": (
            f"https://www.ingresso.com/filme/{url_key}?city=sao-paulo&partnership=home#cinema=cinema-belas-artes"
        ),
        "rooms": [{"name": "Sala 1", "sessions": [_session(s) for s in sessions]}],
    }


SESSIONS = [
    {
        "date": "2026-09-18",
        "movies": [
            _movie("30413", "A Odisseia", "The Odyssey", ["2026-09-18T13:00:00-03:00", "2026-09-18T19:30:00-03:00"], "a-odisseia"),
            _movie("33550", "O Cinema De Larisa Shepitko: Você E Eu", "O Cinema De Larisa Shepitko: Você E Eu",
                   ["2026-09-18T20:00:00-03:00"]),
        ],
    },
    {
        "date": "2026-09-19",
        "movies": [
            _movie("30413", "A Odisseia", "The Odyssey", ["2026-09-19T16:20:00-03:00"], "a-odisseia"),
            _movie("33554", "Foco Grace Passô: República + Nosso Segredo", "Foco Grace Passô: República + Nosso Segredo",
                   ["2026-09-19T18:00:00-03:00"]),
        ],
    },
]

EVENTS = {
    "30413": {"id": "30413", "director": "Christopher Nolan"},
    "33550": {"id": "33550", "director": ""},  # blank live, as on the real Shepitko sessions
    "33554": {"id": "33554", "director": "Grace Passô"},
}


def _scrape(monkeypatch, sessions=SESSIONS, events=EVENTS):
    monkeypatch.setattr(ingresso_module.time, "sleep", lambda _: None)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(f"{API_BASE}/sessions/city/1/theater/1566"):
            return httpx.Response(200, content=json.dumps(sessions))
        if url.startswith(f"{API_BASE}/events/"):
            event = events.get(url.rsplit("/", 1)[-1])
            return httpx.Response(200, content=json.dumps(event)) if event else httpx.Response(404)
        raise AssertionError(f"unexpected request {url}")

    monkeypatch.setattr(ingresso_module, "make_client", lambda **kw: httpx.Client(transport=httpx.MockTransport(handler)))
    return IngressoScraper("belas-artes", "Cine Belas Artes", "1566").fetch_screenings()


def test_groups_a_films_sessions_across_days_into_one_run(monkeypatch):
    by_title = {s.raw_title: s for s in _scrape(monkeypatch)}

    odisseia = by_title["A Odisseia"]
    assert odisseia.venue_slug == "belas-artes"
    assert odisseia.showtimes == [datetime(2026, 9, 18, 13, 0), datetime(2026, 9, 18, 19, 30), datetime(2026, 9, 19, 16, 20)]
    assert odisseia.run_start_date == date(2026, 9, 18)
    assert odisseia.run_end_date == date(2026, 9, 19)
    assert odisseia.original_title == "The Odyssey"
    assert odisseia.director == "Christopher Nolan"
    assert odisseia.detail_url == "https://www.ingresso.com/filme/a-odisseia?city=sao-paulo#cinema=cinema-belas-artes"


def test_dedup_key_survives_the_run_start_date_advancing(monkeypatch):
    """The API only lists today onward, so tomorrow the earliest showtime moves - that must not
    look like a new run, or the same film would be re-notified every day."""
    today = {s.raw_title: s.dedup_key() for s in _scrape(monkeypatch)}
    tomorrow_only = [SESSIONS[1]]
    tomorrow = {s.raw_title: s.dedup_key() for s in _scrape(monkeypatch, sessions=tomorrow_only)}

    assert tomorrow["A Odisseia"] == today["A Odisseia"]


def test_a_retrospective_session_takes_its_director_from_the_series_name(monkeypatch):
    by_title = {s.raw_title: s for s in _scrape(monkeypatch)}

    voce_e_eu = by_title["Você E Eu"]
    assert voce_e_eu.director == "Larisa Shepitko"
    # originalTitle just repeats the series-prefixed title - not a real original title.
    assert voce_e_eu.original_title is None


def test_a_bundled_session_splits_into_films_without_a_shared_director(monkeypatch):
    by_title = {s.raw_title: s for s in _scrape(monkeypatch)}

    assert {"República", "Nosso Segredo"} <= by_title.keys()
    assert by_title["República"].director is None
    assert by_title["República"].dedup_key() != by_title["Nosso Segredo"].dedup_key()


def test_a_failed_event_lookup_still_returns_the_screening(monkeypatch):
    screenings = _scrape(monkeypatch, events={})

    assert "A Odisseia" in {s.raw_title for s in screenings}
    assert all(s.director is None or s.raw_title == "Você E Eu" for s in screenings)


def test_clean_title_strips_series_prefixes_and_release_notes():
    assert _clean_title("Porão Do Belas: Body Snatchers") == "Body Snatchers"
    assert _clean_title("Cineclube Lacan - Suspeita") == "Suspeita"
    assert _clean_title("Belas Sonoriza - Donnie\xa0Darko") == "Donnie Darko"
    assert _clean_title("Cineclube Italiano: Meu Verão Na Sicília") == "Meu Verão Na Sicília"
    assert _clean_title("Akira (Remasterizado Em 4k)") == "Akira"
    assert _clean_title("A Professora De Piano (Relançamento)") == "A Professora De Piano"


def test_clean_title_leaves_a_real_colon_title_alone():
    assert _clean_title("Acampamento Miasma: Adolescência, Sexo E Morte") == "Acampamento Miasma: Adolescência, Sexo E Morte"
