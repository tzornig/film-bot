"""Tests for the Belas Artes scraper. Fixtures are trimmed from the live site (2026-09-18); the LLM
is replaced by canned answers, including deliberately wrong ones the verification must reject."""

import json
from datetime import date, datetime
from pathlib import Path

import httpx

import film_bot.scrapers.belas_artes as ba
from film_bot.scrapers.belas_artes import BelasArtesScraper

FIXTURES = Path(__file__).parent.parent / "fixtures"
TODAY = date(2026, 9, 18)  # a Friday; the page's week runs Thu 17/09 - Wed 23/09


def _read(name: str) -> str:
    return (FIXTURES / name).read_text()


def test_regular_programme_parses_films_directors_and_future_showtimes():
    by_title = {s.raw_title: s for s in ba._parse_regular(_read("belas_artes_regular.html"), TODAY)}

    assert set(by_title) == {"A Odisseia", "Acampamento Miasma: Adolescência, Sexo e Morte"}
    odisseia = by_title["A Odisseia"]
    assert odisseia.director == "Christopher Nolan"
    # Thursday 17/09 is already past; "X" slots (no session) are skipped.
    assert odisseia.showtimes[0] == datetime(2026, 9, 18, 13, 0)
    assert all(t.date() >= TODAY for t in odisseia.showtimes)
    assert datetime(2026, 9, 19, 16, 20) not in odisseia.showtimes  # "X" on Saturday
    assert odisseia.run_end_date == date(2026, 9, 23)
    assert odisseia.detail_url == "https://www.cinebelasartes.com.br/filme/a-odisseia"


def test_regular_programme_run_key_survives_the_weekly_page_change():
    this_week = ba._parse_regular(_read("belas_artes_regular.html"), TODAY)[0]
    next_thursday = ba._parse_regular(_read("belas_artes_regular.html"), date(2026, 9, 21))[0]

    assert this_week.run_start_date != next_thursday.run_start_date
    assert this_week.dedup_key() == next_thursday.dedup_key()


def test_release_notes_are_stripped_from_regular_titles():
    assert ba._RELEASE_NOTE_RE.sub("", "Akira (relançamento 4K)") == "Akira"
    assert ba._RELEASE_NOTE_RE.sub("", "La La Land: Cantando Estações") == "La La Land: Cantando Estações"


def test_special_page_list_skips_upcoming_regular_releases():
    urls = ba._special_page_urls(_read("belas_artes_especial.html"))

    assert "https://www.cinebelasartes.com.br/programacao/programacao-de-setembro/" in urls
    assert not any("em-breve-no-belas" in u for u in urls)


MONTHLY_URL = "https://www.cinebelasartes.com.br/programacao/programacao-de-setembro/"


def _monthly_text() -> str:
    return ba._page_text(_read("belas_artes_programacao_setembro.html"))


def test_verification_keeps_what_the_page_prints_and_drops_the_rest():
    extracted = {"screenings": [
        {  # the one Ingresso.com missed
            "title": "Lendo o Mundo", "dates_as_printed": ["19.09"], "times_as_printed": ["19h30"],
            "is_film_screening": True,
        },
        {  # a film with a live band is still a film
            "title": "Donnie Darko", "dates_as_printed": ["27.09"], "times_as_printed": ["14h", "17h", "20h"],
            "director": "Richard Kelly", "year": 2001, "is_film_screening": True,
        },
        {"title": "Feirinha da Ida", "dates_as_printed": ["20.09"], "times_as_printed": ["11h"],
         "is_film_screening": False},
        {  # invented: not on the page
            "title": "Um Filme Inventado", "dates_as_printed": ["26.09"], "times_as_printed": ["18h"],
            "is_film_screening": True,
        },
        {  # right film, invented date and time, invented director
            "title": "O Primeiro Homem", "dates_as_printed": ["22.09", "29.09"], "times_as_printed": ["19h30", "23h15"],
            "director": "Someone Else", "is_film_screening": True,
        },
    ]}

    kept = ba._verified_screenings(extracted, _monthly_text(), MONTHLY_URL, TODAY)
    by_title = {}
    for entry in kept:
        by_title.setdefault(entry["title"], []).append(entry)

    assert set(by_title) == {"Lendo o Mundo", "Donnie Darko", "O Primeiro Homem"}
    assert [e["date"] for e in by_title["Lendo o Mundo"]] == [date(2026, 9, 19)]
    assert by_title["Lendo o Mundo"][0]["times"] == [(19, 30)]
    assert by_title["Donnie Darko"][0]["times"] == [(14, 0), (17, 0), (20, 0)]
    assert by_title["Donnie Darko"][0]["director"] == "Richard Kelly"
    assert by_title["Donnie Darko"][0]["year"] == 2001
    # 29.09 and 23h15 aren't printed anywhere; neither is "Someone Else".
    assert [e["date"] for e in by_title["O Primeiro Homem"]] == [date(2026, 9, 22)]
    assert by_title["O Primeiro Homem"][0]["times"] == [(19, 30)]
    assert by_title["O Primeiro Homem"][0]["director"] is None


def test_merging_one_event_listed_on_two_pages():
    entries = [
        {"title": "Suspeita", "date": date(2026, 9, 25), "times": [(20, 0)], "original_title": None,
         "director": "Alfred Hitchcock", "year": 1941, "url": MONTHLY_URL},
        {"title": "Suspeita", "date": date(2026, 9, 25), "times": [(20, 0)], "original_title": None,
         "director": "Alfred Hitchcock", "year": 1941,
         "url": "https://www.cinebelasartes.com.br/programacao/cineclube-lacan-suspeita/"},
    ]
    [screening] = ba._merge_specials(entries, TODAY)

    assert screening.showtimes == [datetime(2026, 9, 25, 20, 0)]
    assert screening.director == "Alfred Hitchcock"
    assert screening.film_year == 1941
    assert screening.detail_url.endswith("/cineclube-lacan-suspeita/")  # the event's own page wins


def test_merging_drops_details_the_pages_disagree_on_and_past_dates():
    # Live: the monthly page credits 16.09's "A Noite dos Arrepios" to Fred Dekker (1986), the
    # Porão do Belas page to Jan Švankmajer (2000).
    entries = [
        {"title": "A Noite dos Arrepios", "date": date(2026, 9, 30), "times": [(21, 0)], "original_title": None,
         "director": "Fred Dekker", "year": 1986, "url": MONTHLY_URL},
        {"title": "A Noite dos Arrepios", "date": date(2026, 9, 30), "times": [(21, 0)], "original_title": None,
         "director": "Jan Švankmajer", "year": 2000, "url": "https://www.cinebelasartes.com.br/programacao/porao-do-belas/"},
        {"title": "Brain Damage", "date": date(2026, 9, 2), "times": [(21, 0)], "original_title": None,
         "director": "Frank Henenlotter", "year": 1988, "url": MONTHLY_URL},
    ]
    screenings = ba._merge_specials(entries, TODAY)

    assert [s.raw_title for s in screenings] == ["A Noite dos Arrepios"]  # Brain Damage (02/09) is past
    assert screenings[0].director is None and screenings[0].film_year is None


def test_a_failed_llm_call_costs_only_the_special_events(monkeypatch):
    monkeypatch.setattr(ba.time, "sleep", lambda _: None)
    monkeypatch.setattr(ba, "date", type("FixedDate", (date,), {"today": classmethod(lambda cls: TODAY)}))

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == ba.REGULAR_URL:
            return httpx.Response(200, text=_read("belas_artes_regular.html"))
        if url == ba.SPECIAL_URL:
            return httpx.Response(200, text=_read("belas_artes_especial.html"))
        return httpx.Response(200, text=_read("belas_artes_programacao_setembro.html"))

    def failing_llm(*a, **kw):
        raise ba.llm.LLMError("every model busy")

    monkeypatch.setattr(ba, "make_client", lambda **kw: httpx.Client(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(ba.llm, "extract_json", failing_llm)

    screenings = BelasArtesScraper().fetch_screenings()

    assert {s.raw_title for s in screenings} == {"A Odisseia", "Acampamento Miasma: Adolescência, Sexo e Morte"}


def test_llm_cache_avoids_a_second_call_for_an_unchanged_page(monkeypatch, tmp_path):
    import dataclasses

    import film_bot.llm as llm

    monkeypatch.setattr(llm, "settings", dataclasses.replace(
        llm.settings, gemini_api_key="k", gemini_models=("m",), db_path=tmp_path / "db.sqlite3"
    ))
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        body = {"candidates": [{"content": {"parts": [{"text": json.dumps({"screenings": []})}]}}]}
        return httpx.Response(200, content=json.dumps(body))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        first = llm.extract_json("instr", "page text", {"type": "OBJECT"}, client=client)
        second = llm.extract_json("instr", "page text", {"type": "OBJECT"}, client=client)

    assert first == second == {"screenings": []}
    assert len(calls) == 1


def test_llm_falls_back_to_the_next_model_and_stops_retrying_a_busy_one(monkeypatch, tmp_path):
    import dataclasses

    import film_bot.llm as llm

    monkeypatch.setattr(llm, "settings", dataclasses.replace(
        llm.settings, gemini_api_key="k", gemini_models=("busy", "ok"), db_path=tmp_path / "db.sqlite3"
    ))
    monkeypatch.setattr(llm, "_unavailable_models", set())
    monkeypatch.setattr(llm.time, "sleep", lambda _: None)
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = request.url.path.rsplit("/", 1)[-1].split(":")[0]
        calls.append(model)
        if model == "busy":
            return httpx.Response(503, json={"error": {"message": "high demand"}})
        body = {"candidates": [{"content": {"parts": [{"text": json.dumps({"screenings": []})}]}}]}
        return httpx.Response(200, content=json.dumps(body))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        llm.extract_json("instr", "page one", {"type": "OBJECT"}, client=client)
        llm.extract_json("instr", "page two", {"type": "OBJECT"}, client=client)

    assert calls == ["busy", "busy", "ok", "ok"]  # page two goes straight to the fallback


def test_llm_spaces_out_real_requests_but_not_cached_answers(monkeypatch, tmp_path):
    import dataclasses

    import film_bot.llm as llm

    monkeypatch.setattr(llm, "settings", dataclasses.replace(
        llm.settings, gemini_api_key="k", gemini_models=("m",), db_path=tmp_path / "db.sqlite3"
    ))
    monkeypatch.setattr(llm, "_last_request_at", None)
    waits = []
    monkeypatch.setattr(llm.time, "sleep", waits.append)

    def handler(request: httpx.Request) -> httpx.Response:
        body = {"candidates": [{"content": {"parts": [{"text": json.dumps({"screenings": []})}]}}]}
        return httpx.Response(200, content=json.dumps(body))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        llm.extract_json("instr", "page one", {"type": "OBJECT"}, client=client)
        llm.extract_json("instr", "page one", {"type": "OBJECT"}, client=client)  # cached
        llm.extract_json("instr", "page two", {"type": "OBJECT"}, client=client)

    assert len(waits) == 1  # only before the second *real* request
    assert 0 < waits[0] <= llm.MIN_SECONDS_BETWEEN_REQUESTS
