"""Tests for the IMS Paulista scraper. Network calls go through httpx.MockTransport against
payloads trimmed from the real programacao-unidade-posts API and film pages (September 2026)."""

import json
from datetime import date, datetime

import httpx

import film_bot.scrapers.ims as ims_module
from film_bot.scrapers.ims import PROGRAMME_API_URL, ImsScraper


def _event(event_id: int, title: str, content_id: str, ts: int, permalink: str, observacoes: list[str],
           unidade: str = "11", tipos: tuple[str, ...] = ("Cinema",), cost: str = "R$1") -> dict:
    return {
        "ID": event_id,
        "post_title": title,
        "conteudo_associado": {"conteudo": content_id},
        "horarios": [ts],
        "permalink": permalink,
        "observacoes": observacoes,
        "unidade": unidade,
        "tipos": list(tipos),
        "cost": cost,
    }


# IMS stores local wall-clock time as if UTC: 1789740000 is the 14h session on 2026-09-18.
WEEK_1 = {
    "eventos_por_dia": {
        "2026-09-18": {
            "a": _event(10025198, "Papaya", "534313", 1789740000, "https://ims.com.br/filme/papaya/",
                        ["Direção de Priscilla Kellen", "Pré-estreia"]),
            "b": _event(1, "Exposição qualquer", "999", 1789740000, "https://ims.com.br/exposicao/x/", [],
                        tipos=("Exposições",)),
        },
        "2026-09-19": {
            "c": _event(10025199, "Papaya", "534313", 1789921800, "https://ims.com.br/filme/papaya/",
                        ["Direção de Priscilla Kellen"]),
            # Same mostra post as the next one: must stay two separate runs.
            "d": _event(10025144, "E a vida continua", "532776", 1789927200,
                        "https://ims.com.br/mostra/abbas-kiarostami-em-retrospectiva/",
                        ["Direção de Abbas Kiarostami // Parte da mostra “Abbas Kiarostami em retrospectiva”"],
                        tipos=("Cinema", "Mostras"), cost="Livre"),
            "e": _event(10025146, "Através das oliveiras", "532776", 1790532000,
                        "https://ims.com.br/mostra/abbas-kiarostami-em-retrospectiva/",
                        ["Direção de Abbas Kiarostami // Parte da mostra “Abbas Kiarostami em retrospectiva”"],
                        tipos=("Cinema", "Mostras"), cost="Livre"),
            "f": _event(10025210, "A despedida", "533466", 1790443800,
                        "https://ims.com.br/mostra/o-cinema-de-larisa-shepitko/",
                        ["Direção de Larisa Shepitko e Elem Klimov // Parte da mostra O cinema de Larisa Shepitko"]),
            "g": _event(10025176, "República + Nosso segredo", "534355", 1789833000,
                        "https://ims.com.br/sessao/foco-grace-passo/", ["Direção de Grace Passô"]),
            "h": _event(2, "Filme no Rio", "777", 1789833000, "https://ims.com.br/filme/rio/", [], unidade="4"),
        },
        "2026-09-21": [],  # days with nothing on come back as an empty list, not an object
    }
}
EMPTY_WEEK = {"eventos_por_dia": {"2026-09-25": [], "2026-09-26": []}}

PAPAYA_PAGE = (
    '<h2 class="caixa-servico--title">Informações</h2>\n'
    '    <div class="caixa-servico--content">Brasil<br>2025. 75min. 10 anos</div>'
)


def _scrape(monkeypatch):
    monkeypatch.setattr(ims_module.time, "sleep", lambda _: None)
    requested_weeks = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(PROGRAMME_API_URL):
            assert request.url.params["unidade"] == "11"
            requested_weeks.append(request.url.params["start_date"])
            payload = WEEK_1 if len(requested_weeks) == 1 else EMPTY_WEEK
            return httpx.Response(200, content=json.dumps(payload))
        if url == "https://ims.com.br/filme/papaya/":
            return httpx.Response(200, text=PAPAYA_PAGE)
        raise AssertionError(f"unexpected request {url}")

    monkeypatch.setattr(ims_module, "make_client", lambda **kw: httpx.Client(transport=httpx.MockTransport(handler)))
    return ImsScraper().fetch_screenings(), requested_weeks


def test_groups_sessions_into_runs_and_keeps_only_paulista_films(monkeypatch):
    screenings, _ = _scrape(monkeypatch)
    by_title = {s.raw_title: s for s in screenings}

    assert "Exposição qualquer" not in by_title
    assert "Filme no Rio" not in by_title

    papaya = by_title["Papaya"]
    assert papaya.venue_slug == "ims-paulista"
    assert papaya.showtimes == [datetime(2026, 9, 18, 14, 0), datetime(2026, 9, 20, 16, 30)]
    assert papaya.run_start_date == date(2026, 9, 18)
    assert papaya.run_end_date == date(2026, 9, 20)
    assert papaya.film_year == 2025
    assert papaya.director == "Priscilla Kellen"
    assert papaya.detail_url == "https://ims.com.br/filme/papaya/"


def test_includes_free_mostra_sessions_as_separate_runs(monkeypatch):
    """The reason this scraper exists: Ingresso.com only carries IMS's paid sessions."""
    screenings, _ = _scrape(monkeypatch)
    by_title = {s.raw_title: s for s in screenings}

    assert by_title["E a vida continua"].director == "Abbas Kiarostami"
    assert by_title["E a vida continua"].film_year is None  # mostra page, not a film page
    assert by_title["E a vida continua"].dedup_key() != by_title["Através das oliveiras"].dedup_key()


def test_co_directors_become_a_comma_separated_list(monkeypatch):
    screenings, _ = _scrape(monkeypatch)
    by_title = {s.raw_title: s for s in screenings}

    assert by_title["A despedida"].director == "Larisa Shepitko, Elem Klimov"


def test_a_bundled_session_splits_without_a_shared_director(monkeypatch):
    screenings, _ = _scrape(monkeypatch)
    by_title = {s.raw_title: s for s in screenings}

    assert by_title["República"].director is None
    assert by_title["Nosso segredo"].director is None


def test_stops_paging_at_the_first_empty_week(monkeypatch):
    _, requested_weeks = _scrape(monkeypatch)

    assert len(requested_weeks) == 2
