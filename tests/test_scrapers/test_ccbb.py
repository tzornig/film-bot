"""Tests for the CCBB scraper. The pages are trimmed from the live site (2026-12-24), and the LLM's
answer for Mostra Pitanga is the real one from that day. The other layouts are lines copied from
earlier festivals' pages."""

import copy
import json
from datetime import date, datetime
from pathlib import Path

import httpx
import pytest

import film_bot.scrapers.ccbb as ccbb
from film_bot.scrapers.base import Unreadable
from film_bot.scrapers.ccbb import CcbbScraper, Event

FIXTURES = Path(__file__).parent.parent / "fixtures"
TODAY = date(2026, 12, 24)
PITANGA_URL = "https://ccbb.com.br/sao-paulo/programacao/mostra-pitanga/"
EVENT = Event(PITANGA_URL, "mostra-pitanga", "Mostra Pitanga", date(2026, 1, 6))


def _read(name: str) -> str:
    return (FIXTURES / name).read_text()


def _answer() -> dict:
    return json.loads(_read("ccbb_mostra-pitanga_llm.json"))


def _page(*lines: str, synopses: tuple[str, ...] = ()) -> str:
    def paragraphs(items):
        return "".join(f"<p>{item}</p>" for item in items)

    return f"<div><h2>Programação</h2>{paragraphs(lines)}<h2>Sinopses</h2>{paragraphs(synopses)}</div>"


def _sessions(*lines: str, today: date = TODAY) -> list[tuple[list[datetime], str]]:
    return [(s.whens, s.text) for s in ccbb._parse_sessions(ccbb._sections(_page(*lines)), today)]


@pytest.fixture
def pitanga(monkeypatch):
    """What the scraper reads on `today`, with `answer` standing in for the LLM's."""

    def read(answer: dict | None = None, today: date = TODAY):
        monkeypatch.setattr(ccbb.llm, "extract_json", lambda *a, **kw: copy.deepcopy(answer or _answer()))
        found = ccbb._parse_festival(_read("ccbb_mostra-pitanga.html"), EVENT, today)
        return {s.raw_title: s for s in found}

    return read


# ---- The programme page ----


def test_only_film_events_are_read():
    assert ccbb._parse_events(_read("ccbb_programacao.html")) == [EVENT]


def test_a_film_event_is_found_among_the_cards_too():
    html = _read("ccbb_programacao.html").replace(">Teatro<", ">Cinema<")

    assert [e.slug for e in ccbb._parse_events(html)] == ["mostra-pitanga", "15-anos-lamira"]


def test_a_programme_page_with_no_events_at_all_is_reported():
    with pytest.raises(Unreadable, match="no events"):
        ccbb._parse_events("<html><body><h2>Em cartaz</h2></body></html>")


# ---- Days and times ----


def test_every_session_gets_its_day_and_time():
    sessions = ccbb._parse_sessions(ccbb._sections(_read("ccbb_mostra-pitanga.html")), TODAY)

    # 66 in the programme, and 7 of them again under "Atividades Extras".
    assert len(sessions) == 73
    # The banner says "06/01/26": the weekdays say 2027.
    assert sessions[0].whens == [datetime(2027, 1, 6, 16, 0)]
    assert sessions[0].text == "Ganga Zumba (Cacá Diegues, 1963) — 12 anos / 102 min. / Digital"
    assert max(when for s in sessions for when in s.whens) == datetime(2027, 2, 5, 16, 0)


@pytest.mark.parametrize(
    "lines, expected",
    [
        (  # 21º Festival de Cinema Italiano: two sessions run together on one line
            ["06/11 (Sexta)", "16:00 – Viagem à Itália (VIAGGIO IN ITALIA)18:00 – Breve História de Amor (BREVE STORIA D’AMORE)"],
            [("2026-11-06 16:00", "Viagem à Itália (VIAGGIO IN ITALIA)"), ("2026-11-06 18:00", "Breve História de Amor (BREVE STORIA D’AMORE)")],
        ),
        (  # A Cinemateca é Brasileira
            ["1º de outubro (quinta-feira)", "16h00 | Fragmentos da Vida + Frivolita (Livre)"],
            [("2026-10-01 16:00", "Fragmentos da Vida + Frivolita (Livre)")],
        ),
        (  # Mestras do Macabro: day and session on one line, a shorts programme's films below it
            ["30 de abril – quinta-feira | 18h – Sessão de curtas – 80 min – 16 anos", "O Monstro Em Mim – 08 min", "Debaixo Da Pele – 12 min"],
            [("2026-04-30 18:00", "Sessão de curtas – 80 min – 16 anos / O Monstro Em Mim – 08 min / Debaixo Da Pele – 12 min")],
        ),
        (  # Chaplin: the name before the time
            ["08/10 – Quarta", "KEYSTONE 4 – 15h", "Carlitos e a sonâmbula", "Carlitos ciumento", "O Circo – 16h"],
            [("2025-10-08 15:00", "KEYSTONE 4 / Carlitos e a sonâmbula / Carlitos ciumento"), ("2025-10-08 16:00", "O Circo")],
        ),
        (  # Mostra Pitanga's extra activities
            ["30/1 – Sábado, às 16h", "Exibição em rolos trocados: A idade da Terra"],
            [("2027-01-30 16:00", "Exibição em rolos trocados: A idade da Terra")],
        ),
        (  # a length isn't a time
            ["6/1 – Quarta-feira", "16h — Ganga Zumba, 1h42", "18h30 e 20h — Malês"],
            [("2027-01-06 16:00", "Ganga Zumba, 1h42"), ("2027-01-06 18:30, 2027-01-06 20:00", "Malês")],
        ),
    ],
)
def test_each_festivals_layout_is_read(lines, expected):
    found = _sessions(*lines)

    assert [(", ".join(f"{w:%Y-%m-%d %H:%M}" for w in whens), text) for whens, text in found] == expected


def test_a_line_for_several_days_puts_its_session_on_each_until_the_next_time():
    [(whens, text)] = _sessions("27, 28 e 29/1 – Quarta a sexta-feira, das 14h às 15h50", "Curso “Cinemas Negros”")

    assert whens == [datetime(2027, 1, 27, 14, 0), datetime(2027, 1, 28, 14, 0), datetime(2027, 1, 29, 14, 0)]
    assert text == "Curso “Cinemas Negros”"


def test_a_programme_can_run_into_the_next_year():
    found = _sessions("30/12 – Quarta", "16h – A", "2/1 – Sábado", "16h – B")

    assert [whens[0].date() for whens, _ in found] == [date(2026, 12, 30), date(2027, 1, 2)]


def test_a_page_left_up_from_last_year_isnt_taken_for_an_upcoming_festival():
    # Mostra Todd Haynes, 21/01/2026: a Wednesday that year, a Thursday the next.
    [(whens, _)] = _sessions("21/01 (quarta-feira)", "17h - Longe do Paraíso")

    assert whens == [datetime(2026, 1, 21, 17, 0)]


def test_one_misprinted_weekday_changes_nothing_but_all_of_them_wrong_is_reported():
    days = ["6/1 – Quarta-feira", "16h – A", "7/1 – Quinta-feira", "16h – B"]
    found = _sessions(*days, "8/1 – Sábado", "16h – C")
    assert found[-1][0] == [datetime(2027, 1, 8, 16, 0)]

    with pytest.raises(Unreadable, match="weekdays"):
        _sessions("6/1 – Domingo", "16h – A", "7/1 – Domingo", "16h – B")


# ---- Films ----


def test_each_film_is_one_screening_with_all_its_sessions_and_its_credits(pitanga):
    films = pitanga()

    assert len(films) == 37  # as the festival says
    film = films["A idade da Terra"]
    # The second one is on the page twice: in the programme and among the extra activities.
    assert film.showtimes == [datetime(2027, 1, 24, 16, 30), datetime(2027, 1, 30, 16, 0)]
    assert (film.director, film.film_year) == ("Glauber Rocha", 1980)
    assert (film.venue_slug, film.detail_url) == ("ccbb", PITANGA_URL)
    # Two directors printed as "A e B"; the resolver wants commas.
    assert films["Pitanga"].director == "Beto Brant, Camila Pitanga"


def test_a_double_bill_is_two_films(pitanga):
    films = pitanga()

    both = datetime(2027, 1, 24, 14, 0)
    assert both in films["Premonição"].showtimes and both in films["O pagador de promessas"].showtimes


def test_past_sessions_drop_out_without_making_it_a_new_run(pitanga):
    before, after = pitanga()["O pagador de promessas"], pitanga(today=date(2027, 1, 8))["O pagador de promessas"]

    assert len(before.showtimes) == 2
    assert after.showtimes == [datetime(2027, 1, 24, 14, 0)]
    assert before.dedup_key() == after.dedup_key()
    assert pitanga(today=date(2027, 2, 6)) == {}


def test_what_the_page_doesnt_print_is_dropped(pitanga):
    films = pitanga({
        "sessions": [
            {"number": 1, "films": ["Ganga Zumba", "Xica da Silva", "Barravento"]},  # invented; another session's
            {"number": 99, "films": ["Ganga Zumba"]},
        ],
        "films": [{"title": "Ganga Zumba", "original_title": "Ganga Zumba, Rei dos Palmares", "director": "Carlos Diegues", "year": 1964}],
    })

    assert list(films) == ["Ganga Zumba"]
    film = films["Ganga Zumba"]
    assert film.showtimes == [datetime(2027, 1, 6, 16, 0)]
    assert (film.original_title, film.director, film.film_year) == (None, None, None)


def test_credits_come_from_the_films_own_synopsis(monkeypatch):
    """The 2025 Italian festival's programme has only titles, and on its title alone "O Assassino" is
    taken for David Fincher's The Killer."""
    page = _page(
        "6/1 – Quarta", "15h30 – O Assassino", "17h30 – Hey Joe",
        synopses=(
            "L’ASSASSINO (O Assassino)", "Direção: Elio Petri", "Elenco: Marcello Mastroianni", "País: Itália / França",
            "Ano: 1961 | Duração: 100min", "Sinopse: Um antiquário é acusado de um crime.",
            "HEY JOE (Hey Joe)", "Direção: Claudio Giovannesi", "Elenco: James Franco", "País: Itália", "Ano: 2024 | Duração: 117min",
        ),
    )
    monkeypatch.setattr(ccbb.llm, "extract_json", lambda *a, **kw: {
        "sessions": [{"number": 1, "films": ["O Assassino"]}, {"number": 2, "films": ["Hey Joe"]}],
        "films": [
            {"title": "O Assassino", "original_title": "L'Assassino", "director": "Elio Petri", "year": 1961},
            {"title": "Hey Joe", "original_title": None, "director": "Elio Petri", "year": 1961},  # the other film's
        ],
    })
    assassino, hey_joe = ccbb._parse_festival(page, EVENT, TODAY)

    assert (assassino.original_title, assassino.director, assassino.film_year) == ("L'Assassino", "Elio Petri", 1961)
    assert (hey_joe.director, hey_joe.film_year) == (None, None)


# ---- When something can't be read ----


def test_a_festival_with_no_sessions_is_reported_once_it_has_started():
    upcoming = Event(PITANGA_URL, "x", "Mostra X", date(2027, 1, 6))
    assert ccbb._parse_festival(_page("Em breve"), upcoming, TODAY) == []

    with pytest.raises(Unreadable, match="no sessions found on the page of Mostra Pitanga"):
        ccbb._parse_festival(_page("Em breve"), EVENT, TODAY)


def _site(monkeypatch, index: str, pages: dict[str, httpx.Response]):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        return httpx.Response(200, text=index) if url == ccbb.PROGRAMME_URL else pages[url]

    monkeypatch.setattr(ccbb.time, "sleep", lambda _: None)
    monkeypatch.setattr(ccbb, "date", type("FixedDate", (date,), {"today": classmethod(lambda cls: TODAY)}))
    monkeypatch.setattr(ccbb, "make_client", lambda **kw: httpx.Client(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(ccbb.llm, "extract_json", lambda *a, **kw: _answer())


def test_the_whole_site_is_read(monkeypatch):
    _site(monkeypatch, _read("ccbb_programacao.html"), {PITANGA_URL: httpx.Response(200, text=_read("ccbb_mostra-pitanga.html"))})

    assert len(CcbbScraper().fetch_screenings()) == 37


def test_between_festivals_there_is_nothing_and_thats_fine(monkeypatch):
    _site(monkeypatch, _read("ccbb_programacao.html").replace("Cinema", "Teatro"), {})

    assert CcbbScraper().fetch_screenings() == []
    assert CcbbScraper.may_list_nothing


def test_one_unreadable_festival_doesnt_cost_the_other(monkeypatch):
    index = _read("ccbb_programacao.html").replace(">Teatro<", ">Cinema<")
    lamira = "https://ccbb.com.br/sao-paulo/programacao/15-anos-lamira/"
    readable = httpx.Response(200, text=_read("ccbb_mostra-pitanga.html"))

    _site(monkeypatch, index, {PITANGA_URL: readable, lamira: httpx.Response(500)})
    assert len(CcbbScraper().fetch_screenings()) == 37

    _site(monkeypatch, index, {PITANGA_URL: httpx.Response(500), lamira: httpx.Response(500)})
    with pytest.raises(httpx.HTTPStatusError):
        CcbbScraper().fetch_screenings()


def test_without_the_llm_the_festival_is_reported_unread(monkeypatch):
    _site(monkeypatch, _read("ccbb_programacao.html"), {PITANGA_URL: httpx.Response(200, text=_read("ccbb_mostra-pitanga.html"))})

    def busy(*args, **kwargs):
        raise ccbb.llm.LLMError("no model answered")

    monkeypatch.setattr(ccbb.llm, "extract_json", busy)
    with pytest.raises(Unreadable, match="Gemini couldn't read Mostra Pitanga"):
        CcbbScraper().fetch_screenings()
