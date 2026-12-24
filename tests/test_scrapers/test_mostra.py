"""Tests for the Mostra SP scraper, on entries copied from the 50th edition's programme (October 2026),
and for how the pipeline tells its sessions beside the cinemas' own."""

import json
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

import httpx
import pytest

import film_bot.pipeline as pipeline_module
from film_bot.db import get_connection, init_db
from film_bot.models import MOSTRA, NEWSLETTER, RawScreening
from film_bot.scrapers import mostra
from film_bot.scrapers.base import Unreadable
from film_bot.scrapers.mostra import MostraScraper
from film_bot.tmdb import TMDBResult

PROGRAMME = (Path(__file__).parent.parent / "fixtures" / "mostra_programacao_50.json").read_text()
EMPTY = '{"status":false,"data":null,"message":"empty"}'


def _parse(today=date(2026, 10, 10)):
    return mostra._parse(json.loads(PROGRAMME)["data"], 50, today)


def _at(today, monkeypatch, answer=PROGRAMME, status=200):
    """The scraper as if it were `today`, and the URLs it asked for."""

    class _Date(date):
        @classmethod
        def today(cls):
            return today

    asked = []

    def respond(request):
        asked.append(str(request.url))
        return httpx.Response(status, text=answer)

    monkeypatch.setattr(mostra, "date", _Date)
    monkeypatch.setattr(mostra, "make_client", lambda: httpx.Client(transport=httpx.MockTransport(respond)))
    return MostraScraper(), asked


def test_a_film_is_one_run_at_each_cinema_that_shows_it():
    runs = [s for s in _parse() if s.raw_title == "Amor Possível"]

    assert {(s.venue_slug, s.venue_name): s.showtimes for s in runs} == {
        ("mostra-espaco-petrobras-de-cinema", "Espaço Petrobras de Cinema"): [datetime(2026, 10, 21, 18, 0)],
        ("mostra-cultura-artistica", "Cultura Artística"): [datetime(2026, 10, 25, 20, 40)],
        ("belas-artes", "Cine Belas Artes"): [datetime(2026, 10, 26, 20, 50)],
        ("cinesesc", "CineSesc"): [datetime(2026, 10, 29, 19, 15)],
    }
    film = runs[0]
    assert (film.original_title, film.film_year, film.director) == ("Ganeunghan Sarang", 2026, "Lee Chang-dong")
    assert film.detail_url == "https://mostra.org/filmes/amor-possivel"
    assert film.source == MOSTRA
    assert len({s.dedup_key() for s in _parse()}) == len(_parse())


def test_sessions_already_past_are_left_out_without_making_it_another_run():
    before = {s.dedup_key() for s in _parse()}
    late = _parse(date(2026, 10, 26))

    assert {s.raw_title for s in late} == {"Amor Possível", "Francisca", "Sul de Teerã"}
    assert {s.dedup_key() for s in late} <= before
    assert _parse(date(2026, 11, 5)) == []


@pytest.mark.parametrize(
    "room, name",
    [
        ("CINESYSTEM BELAS ARTES FREI CANECA 4", "Cinesystem Belas Artes Frei Caneca"),  # not the Cine Belas Artes
        ("CINE BELAS ARTES SL 1 LEON CAKOFF", "Cine Belas Artes"),
        ("CINEMATECA - SALA OSCARITO", "Cinemateca Brasileira"),
        ("CIRCUITO SPCINE LIMA BARRETO - CCSP", "Centro Cultural São Paulo"),
        ("CIRCUITO SPCINE - CFC CIDADE TIRADENTES", "CFC Cidade Tiradentes"),
        ("CIRCUITO SPCINE CEU CAMINHO DO MAR", "CEU Caminho do Mar"),
        ("ESPAÇO PETROBRAS DE CINEMA ANEXO 4", "Espaço Petrobras de Cinema"),
        ("MULTIPLEX PLAYARTE MARABÁ - SALA 5", "Multiplex Playarte Marabá"),
        ("MIS - MUSEU DA IMAGEM E DO SOM", "MIS"),
        ("SOLAR SALA PETROBRAS", "Solar Sala Petrobras"),
    ],
)
def test_a_room_is_named_after_its_cinema(room, name):
    assert mostra._cinema(room)[1] == name


def test_the_cinemas_the_bot_follows_go_by_the_name_it_has_for_them():
    ours = {s.slug: s.name for s in pipeline_module.SCRAPERS}
    assert all(ours[slug] == name for _, slug, name in mostra.FOLLOWED)
    # Three Sesc units show films now and then but never the Mostra's; the Mostra isn't its own venue.
    assert set(ours) - {slug for _, slug, _ in mostra.FOLLOWED} == {
        "sesc-consolacao", "sesc-pompeia", "sesc-24-de-maio", "mostra-sp"
    }


def test_the_years_edition_is_asked_for_and_only_around_the_festival(monkeypatch):
    scraper, asked = _at(date(2026, 10, 18), monkeypatch)
    assert {s.raw_title for s in scraper.fetch_screenings()} >= {"24 Frames", "RRR: Revolta, Rebelião, Revolução"}
    assert asked == ["https://api.mostra.org/pt/programacao/50"]

    scraper, asked = _at(date(2027, 3, 1), monkeypatch)
    assert scraper.fetch_screenings() == [] and asked == []


def test_no_programme_is_only_a_problem_once_the_festival_should_be_on(monkeypatch):
    scraper, asked = _at(date(2027, 10, 12), monkeypatch, EMPTY)
    assert scraper.fetch_screenings() == []
    assert asked == ["https://api.mostra.org/pt/programacao/51"]

    scraper, _ = _at(date(2027, 10, 21), monkeypatch, EMPTY)
    with pytest.raises(Unreadable, match="edition 51"):
        scraper.fetch_screenings()


def _renamed(*fields):
    entries = json.loads(PROGRAMME)["data"]
    return json.dumps({"status": True, "data": [{("x_" + k if k in fields else k): v for k, v in e.items()} for e in entries]})


@pytest.mark.parametrize(
    "answer",
    [
        *(_renamed(field) for field in ("pro_data", "pro_hora", "pro_sala", "titulo", "id")),
        json.dumps({"status": True, "sessoes": json.loads(PROGRAMME)["data"]}),
        "{}",
    ],
    ids=["no date", "no time", "no room", "no title", "no film id", "sessions moved", "another answer"],
)
def test_a_feed_in_a_new_format_is_a_failure_even_before_the_festival(monkeypatch, answer):
    scraper, _ = _at(date(2027, 9, 1), monkeypatch, answer)
    with pytest.raises(Unreadable, match="format changed"):
        scraper.fetch_screenings()


def test_one_bad_entry_doesnt_cost_the_others(monkeypatch):
    programme = json.loads(PROGRAMME)
    programme["data"][0]["pro_data"] = ""
    scraper, _ = _at(date(2026, 10, 10), monkeypatch, json.dumps(programme))
    assert sum(len(s.showtimes) for s in scraper.fetch_screenings()) == len(programme["data"]) - 1


def test_a_festival_thats_over_is_not_a_failure(monkeypatch):
    scraper, _ = _at(date(2026, 11, 10), monkeypatch)
    assert scraper.fetch_screenings() == []


def test_the_operator_is_told_of_a_new_format_on_the_second_morning(told, monkeypatch):
    alerts = []
    monkeypatch.setattr(pipeline_module, "settings", replace(pipeline_module.settings, alert_whatsapp_number="+5511999999999"))
    monkeypatch.setattr(pipeline_module, "send_text", lambda number, text: alerts.append(text) or "wamid.1")
    scraper, _ = _at(date(2027, 9, 1), monkeypatch, _renamed("pro_data"))

    told(scraper)
    assert alerts == []
    told(scraper)
    assert len(alerts) == 1 and "Mostra SP (its programme's format changed)" in alerts[0]


def test_a_feed_that_fails_is_a_failure(monkeypatch):
    scraper, _ = _at(date(2026, 10, 18), monkeypatch, "", status=503)
    with pytest.raises(httpx.HTTPStatusError):
        scraper.fetch_screenings()


# How the pipeline tells the Mostra's sessions beside the cinemas' own.

FIRST, SECOND = datetime(2026, 10, 21, 18, 0), datetime(2026, 10, 24, 20, 0)


class _Source:
    slug = "ims-paulista"
    name = "IMS Paulista"

    def __init__(self, *screenings, slug=None):
        self.screenings, self.slug = list(screenings), slug or self.slug
        self.may_list_nothing = True

    def fetch_screenings(self):
        return self.screenings


def _run_of(source, *showtimes, run_id="1", venue=("ims-paulista", "IMS Paulista")):
    return RawScreening(
        venue_slug=venue[0], raw_title="Amor Possível", showtimes=list(showtimes),
        detail_url="https://mostra.org/filmes/amor-possivel" if source == MOSTRA else "https://ims.com.br/amor",
        run_start_date=showtimes[0].date(), run_end_date=showtimes[-1].date(), run_id=f"{source}-{run_id}", source=source,
        venue_name=venue[1] if source == MOSTRA else None,
    )


@pytest.fixture
def told(tmp_path, monkeypatch):
    """Runs the pipeline over the given sources, and returns what it told: (cinema, sessions, source)."""
    db_path = tmp_path / "film_bot.sqlite3"
    init_db(db_path)
    with get_connection(db_path) as conn:
        conn.execute("INSERT INTO subscribers (id, whatsapp_number, display_name) VALUES (1, '+5511999999999', 'Thomas')")
        conn.execute("INSERT INTO watchlist_subscriptions (id, subscriber_id, letterboxd_username, is_own) VALUES (1, 1, 'thomas', 1)")
        conn.execute("INSERT INTO films (id, tmdb_id, canonical_title) VALUES (1, 77, 'Possible Love')")
        conn.execute("INSERT INTO watchlist_films (watchlist_subscription_id, film_id) VALUES (1, 1)")
    monkeypatch.setattr(pipeline_module, "resolve_best_match", lambda title, **kw: TMDBResult(77, title, title, 2026))
    monkeypatch.setattr(pipeline_module, "_sync_all_watchlists", lambda conn: None)
    monkeypatch.setattr(pipeline_module, "ensure_film_details", lambda conn: 0)
    monkeypatch.setattr(pipeline_module.film_card, "ensure_cards", lambda conn: 0)
    monkeypatch.setattr(pipeline_module, "window_open", lambda conn, number: True)

    def clean(raw):
        assert raw.source is None, "only a cinema's own listings are cleaned"
        return [raw]

    monkeypatch.setattr(pipeline_module.listing_cleaner, "clean", clean)

    def run(*sources):
        sent = []

        def notify(conn, matches, number, dry_run):
            for match in matches:
                sent.append((match.venue_name, match.showtimes, match.source))
                pipeline_module.record_notification(conn, match)
            return 1

        monkeypatch.setattr(pipeline_module, "_notify_text", notify)
        monkeypatch.setattr(pipeline_module, "SCRAPERS", list(sources))
        pipeline_module.run_pipeline(db_path=db_path)
        return sent

    run.db_path = db_path
    return run


def test_each_session_goes_under_the_cinema_its_in(told):
    festival = _Source(
        _run_of(MOSTRA, FIRST), _run_of(MOSTRA, SECOND, venue=("mostra-mis", "MIS")), slug="mostra-sp"
    )
    assert told(festival) == [("IMS Paulista", [FIRST], MOSTRA), ("MIS", [SECOND], MOSTRA)]
    assert told(festival) == []
    with get_connection(told.db_path) as conn:
        assert {tuple(r) for r in conn.execute("SELECT slug, name FROM venues")} == {
            ("ims-paulista", "IMS Paulista"), ("mostra-mis", "MIS")
        }


def test_a_session_both_list_is_told_once_as_the_cinemas(told):
    festival = _Source(_run_of(MOSTRA, FIRST, SECOND), slug="mostra-sp")
    cinema = _Source(_run_of(None, FIRST))

    # Whichever is read first, and with the one only the Mostra lists still told.
    assert told(festival, cinema) == [("IMS Paulista", [FIRST], None), ("IMS Paulista", [SECOND], MOSTRA)]
    assert told(festival, cinema) == []


def test_a_session_told_from_one_isnt_told_again_when_the_other_lists_it_later(told):
    assert told(_Source(_run_of(None, FIRST))) == [("IMS Paulista", [FIRST], None)]
    assert told(_Source(_run_of(MOSTRA, FIRST), slug="mostra-sp")) == []


@pytest.mark.parametrize("source", [None, NEWSLETTER])
def test_a_run_of_its_own_right_after_the_festival_is_still_told(told, source):
    told(_Source(_run_of(MOSTRA, FIRST), slug="mostra-sp"))

    assert told(_Source(_run_of(source, FIRST, run_id="2"))) == []
    after = datetime(2026, 10, 29, 16, 0)
    assert told(_Source(_run_of(source, after, run_id="3"))) == [("IMS Paulista", [after], source)]
