"""Tests for the operator's venue alert: health.py's bookkeeping and pipeline._alert_operator's
sending, through whole pipeline runs on a temp DB with every network call stubbed."""

from __future__ import annotations

import dataclasses
import sqlite3
from datetime import date, datetime, timezone

import httpx
import pytest

import film_bot.pipeline as pipeline_module
from film_bot import health
from film_bot.db import get_connection, init_db
from film_bot.models import RawScreening
from film_bot.notifier import NotifierError
from film_bot.scrapers.base import Unreadable
from film_bot.scrapers.newsletter import NewsletterVenue
from film_bot.scrapers.relay import RelayedScraper

OPERATOR = "+5511911111111"
OTHER_SUBSCRIBER = "+5511922222222"


class _Venue:
    def __init__(self, slug, name, outcome):
        self.slug, self.name, self.outcome = slug, name, outcome

    def fetch_screenings(self):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _forbidden(url="https://www.sescsp.org.br/wp-json/wp/v1/atividades/filter"):
    request = httpx.Request("GET", url)
    return httpx.HTTPStatusError("403", request=request, response=httpx.Response(403, request=request))


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "film_bot.sqlite3"
    init_db(path)
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO subscribers (whatsapp_number, display_name) VALUES (?, 'Thomas')", (OPERATOR,))
    conn.execute("INSERT INTO subscribers (whatsapp_number, display_name) VALUES (?, 'Giulia')", (OTHER_SUBSCRIBER,))
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def sends(monkeypatch):
    """Every WhatsApp send, by kind; no digest template approved; the operator's number set."""
    sent = {"text": [], "venue_alert": []}
    monkeypatch.setattr(pipeline_module, "send_text", lambda to, body: sent["text"].append((to, body)) or "wamid.t")
    monkeypatch.setattr(
        pipeline_module, "send_venue_alert", lambda to, line: sent["venue_alert"].append((to, line)) or "wamid.v"
    )
    monkeypatch.setattr(pipeline_module, "template_status", lambda name: "PENDING")
    monkeypatch.setattr(pipeline_module, "template_review", lambda name: None)
    monkeypatch.setattr(pipeline_module, "sync_watchlist", lambda conn, *a, **kw: 0)
    monkeypatch.setattr(pipeline_module.listing_cleaner, "clean", lambda raw: [raw])
    monkeypatch.setattr(
        pipeline_module, "settings", dataclasses.replace(pipeline_module.settings, alert_whatsapp_number=OPERATOR)
    )
    return sent


@pytest.fixture
def fake_screening(monkeypatch):
    """A listing that reads fine; TMDB can't place it, which is all these tests need."""
    monkeypatch.setattr(pipeline_module, "resolve_best_match", lambda *a, **kw: None)
    return RawScreening(
        venue_slug="cinesesc", raw_title="Cría cuervos", showtimes=[datetime(2026, 11, 20, 20, 0)],
        run_start_date=date(2026, 11, 20), run_end_date=date(2026, 11, 20),
    )


def _open_window(db_path, number=OPERATOR):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO inbound_messages (message_id, from_number, type, sent_at) VALUES (?, ?, 'text', ?)",
        (f"wamid.in.{number}", pipeline_module.digits(number), datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")),
    )
    conn.commit()
    conn.close()


def _run(db_path, monkeypatch, *venues):
    monkeypatch.setattr(pipeline_module, "SCRAPERS", list(venues))
    return pipeline_module.run_pipeline(db_path=db_path)


def test_one_failed_run_is_not_reported_but_the_second_in_a_row_is(db_path, sends, monkeypatch):
    _open_window(db_path)
    sesc = _Venue("cinesesc", "CineSesc", _forbidden())

    _run(db_path, monkeypatch, sesc)
    assert sends["text"] == []

    _run(db_path, monkeypatch, sesc)
    assert len(sends["text"]) == 1
    to, body = sends["text"][0]
    assert to == OPERATOR
    assert "CineSesc (403 Forbidden)" in body


def test_only_the_operator_is_ever_alerted(db_path, sends, monkeypatch):
    _open_window(db_path, OPERATOR)
    _open_window(db_path, OTHER_SUBSCRIBER)
    sesc = _Venue("cinesesc", "CineSesc", _forbidden())
    for _ in range(3):
        _run(db_path, monkeypatch, sesc)

    assert {to for to, _ in sends["text"] + sends["venue_alert"]} == {OPERATOR}


def test_a_venue_still_down_is_reported_only_once(db_path, sends, monkeypatch):
    _open_window(db_path)
    sesc = _Venue("cinesesc", "CineSesc", _forbidden())
    for _ in range(4):
        _run(db_path, monkeypatch, sesc)
    # Failing differently (listing nothing) is still the same outage.
    sesc.outcome = []
    _run(db_path, monkeypatch, sesc)

    assert len(sends["text"]) == 1


def test_recovery_is_reported(db_path, sends, monkeypatch, fake_screening):
    _open_window(db_path)
    sesc = _Venue("cinesesc", "CineSesc", _forbidden())
    _run(db_path, monkeypatch, sesc)
    _run(db_path, monkeypatch, sesc)
    sesc.outcome = [fake_screening]
    _run(db_path, monkeypatch, sesc)
    _run(db_path, monkeypatch, sesc)

    assert len(sends["text"]) == 2
    assert sends["text"][1][1].endswith("Working again: CineSesc")


def test_a_blip_that_was_never_reported_has_no_recovery_message(db_path, sends, monkeypatch, fake_screening):
    _open_window(db_path)
    sesc = _Venue("cinesesc", "CineSesc", _forbidden())
    _run(db_path, monkeypatch, sesc)
    sesc.outcome = [fake_screening]
    _run(db_path, monkeypatch, sesc)

    assert sends["text"] == []


def test_outside_the_window_the_utility_template_carries_the_alert(db_path, sends, monkeypatch):
    monkeypatch.setattr(pipeline_module, "template_review", lambda name: ("APPROVED", "UTILITY"))
    sesc = _Venue("cinesesc", "CineSesc", _forbidden())
    _run(db_path, monkeypatch, sesc)
    _run(db_path, monkeypatch, sesc)

    assert sends["text"] == []
    assert sends["venue_alert"] == [(OPERATOR, "Not read in the last 2 runs: CineSesc (403 Forbidden).")]


def test_an_alert_that_cant_go_out_waits_for_a_later_run(db_path, sends, monkeypatch):
    sesc = _Venue("cinesesc", "CineSesc", _forbidden())
    _run(db_path, monkeypatch, sesc)
    _run(db_path, monkeypatch, sesc)  # window closed, template not approved
    assert sends["text"] == [] and sends["venue_alert"] == []

    _open_window(db_path)
    _run(db_path, monkeypatch, sesc)
    assert len(sends["text"]) == 1 and "last 3 runs" in sends["text"][0][1]


def test_a_failed_send_is_retried_next_run(db_path, sends, monkeypatch):
    _open_window(db_path)
    sesc = _Venue("cinesesc", "CineSesc", _forbidden())
    _run(db_path, monkeypatch, sesc)

    def failing(to, body):
        raise NotifierError("WhatsApp send failed (500)")

    monkeypatch.setattr(pipeline_module, "send_text", failing)
    _run(db_path, monkeypatch, sesc)
    monkeypatch.setattr(pipeline_module, "send_text", lambda to, body: sends["text"].append((to, body)) or "wamid.t")
    _run(db_path, monkeypatch, sesc)

    assert len(sends["text"]) == 1


def test_the_sent_alert_is_recorded_against_the_operator(db_path, sends, monkeypatch):
    _open_window(db_path)
    sesc = _Venue("cinesesc", "CineSesc", _forbidden())
    _run(db_path, monkeypatch, sesc)
    _run(db_path, monkeypatch, sesc)

    conn = sqlite3.connect(db_path)
    rows = conn.execute("SELECT subscribers.whatsapp_number, template FROM sent_messages JOIN subscribers "
                        "ON subscribers.id = sent_messages.subscriber_id").fetchall()
    conn.close()
    assert rows == [(OPERATOR, pipeline_module.TEXT_VENUE_ALERT)]


def test_without_an_operator_number_the_alert_is_only_logged(db_path, sends, monkeypatch, caplog):
    monkeypatch.setattr(
        pipeline_module, "settings", dataclasses.replace(pipeline_module.settings, alert_whatsapp_number="")
    )
    _open_window(db_path, OTHER_SUBSCRIBER)
    sesc = _Venue("cinesesc", "CineSesc", _forbidden())
    _run(db_path, monkeypatch, sesc)
    _run(db_path, monkeypatch, sesc)

    assert sends["text"] == [] and sends["venue_alert"] == []
    assert "ALERT_WHATSAPP_NUMBER isn't set" in caplog.text


def test_listing_nothing_fails_a_cinema_but_not_one_read_from_the_newsletter(db_path, sends, monkeypatch):
    _open_window(db_path)

    class _QuietNewsletter:
        def screenings(self, slug):
            return []

    venues = [_Venue("cine-tutu", "Cine Tutu", []), NewsletterVenue("sesc-24-de-maio", "Sesc 24 de Maio", _QuietNewsletter())]
    _run(db_path, monkeypatch, *venues)
    _run(db_path, monkeypatch, *venues)

    (_, body), = sends["text"]
    assert "Cine Tutu (nothing listed)" in body and "24 de Maio" not in body


def test_a_venue_between_festivals_is_only_reported_when_its_site_cant_be_read(db_path, sends, monkeypatch):
    _open_window(db_path)
    ccbb = _Venue("ccbb", "CCBB São Paulo", [])
    ccbb.may_list_nothing = True
    _run(db_path, monkeypatch, ccbb)
    _run(db_path, monkeypatch, ccbb)
    assert sends["text"] == []

    ccbb.outcome = Unreadable("no events found on its programme page")
    _run(db_path, monkeypatch, ccbb)
    _run(db_path, monkeypatch, ccbb)
    assert "CCBB São Paulo (no events found on its programme page)" in sends["text"][0][1]


def test_a_relayed_venue_listing_nothing_says_whether_the_mac_is_uploading(db_path, sends, monkeypatch, tmp_path):
    _open_window(db_path)
    (tmp_path / "newsletter.xml").write_text("<rss/>")
    cinemateca = RelayedScraper(_Venue("cinemateca-brasileira", "Cinemateca Brasileira", _forbidden()), tmp_path / "x.json")
    _run(db_path, monkeypatch, cinemateca)
    _run(db_path, monkeypatch, cinemateca)

    assert "Cinemateca Brasileira (no listings found; Mac relay running)" in sends["text"][0][1]


def test_a_crashing_scraper_counts_as_down(db_path, sends, monkeypatch):
    _open_window(db_path)
    broken = _Venue("ims-paulista", "IMS Paulista", KeyError("programacao"))
    _run(db_path, monkeypatch, broken)
    _run(db_path, monkeypatch, broken)

    assert "IMS Paulista (scraper crashed: KeyError)" in sends["text"][0][1]


@pytest.mark.parametrize(
    "exc, reason",
    [
        (_forbidden(), "403 Forbidden"),
        (httpx.ReadTimeout("timed out"), "timed out"),
        (httpx.ConnectError("refused"), "connection failed"),
    ],
)
def test_failure_reasons_are_short(exc, reason):
    assert pipeline_module._failure_reason(exc) == reason


def test_venues_down_for_the_same_reason_since_the_same_day_share_a_line(db_path):
    with get_connection(db_path) as conn:
        ok = datetime(2026, 11, 5, 11, 0, tzinfo=timezone.utc)
        for slug, name, reason in [
            ("cinesesc", "CineSesc", "403 Forbidden"),
            ("sesc-pompeia", "Sesc Pompeia", "403 Forbidden"),
            ("cinusp-paulo-emilio", "CinUSP Paulo Emílio", "timed out"),
        ]:
            health.record(conn, slug, name, None, now=ok)
            health.record(conn, slug, name, reason)
            health.record(conn, slug, name, reason)
        alert = health.pending_alert(conn, ["cinesesc", "sesc-pompeia", "cinusp-paulo-emilio"])

    assert health.format_line(alert) == (
        "Not read since 05/11: CineSesc, Sesc Pompeia (403 Forbidden); CinUSP Paulo Emílio (timed out)."
    )
    assert health.format_text(alert) == (
        "film-bot: venue status\n\n"
        "Not read since 05/11: CineSesc, Sesc Pompeia (403 Forbidden); CinUSP Paulo Emílio (timed out)"
    )


def test_different_days_get_their_own_lines_and_recoveries_come_last(db_path):
    with get_connection(db_path) as conn:
        health.record(conn, "cinemateca-brasileira", "Cinemateca Brasileira", "403 Forbidden")
        conn.execute("UPDATE venue_health SET alerted_down = 1")
        health.record(conn, "cinemateca-brasileira", "Cinemateca Brasileira", None)
        health.record(conn, "cinesesc", "CineSesc", None, now=datetime(2026, 11, 5, 11, tzinfo=timezone.utc))
        health.record(conn, "cinusp-paulo-emilio", "CinUSP Paulo Emílio", None, now=datetime(2026, 10, 28, 11, tzinfo=timezone.utc))
        for _ in range(2):
            health.record(conn, "cinesesc", "CineSesc", "403 Forbidden")
            health.record(conn, "cinusp-paulo-emilio", "CinUSP Paulo Emílio", "403 Forbidden")
        alert = health.pending_alert(conn, ["cinemateca-brasileira", "cinesesc", "cinusp-paulo-emilio"])

    assert health.format_text(alert) == (
        "film-bot: venue status\n\n"
        "Not read since 28/10: CinUSP Paulo Emílio (403 Forbidden)\n"
        "Not read since 05/11: CineSesc (403 Forbidden)\n\n"
        "Working again: Cinemateca Brasileira"
    )


def test_a_venue_no_longer_scraped_is_left_out(db_path):
    with get_connection(db_path) as conn:
        for _ in range(2):
            health.record(conn, "old-venue", "Old Venue", "404 Not Found")
        assert health.pending_alert(conn, ["cinesesc"]) is None


def test_the_template_isnt_used_while_meta_calls_it_marketing(db_path, sends, monkeypatch):
    # Every one sent as MARKETING was accepted with a 200, then dropped (131049).
    monkeypatch.setattr(pipeline_module, "template_review", lambda name: ("APPROVED", "MARKETING"))
    sesc = _Venue("cinesesc", "CineSesc", _forbidden())
    for _ in range(3):
        _run(db_path, monkeypatch, sesc)

    assert sends["text"] == [] and sends["venue_alert"] == []


def _status(db_path, wamid, status):
    conn = sqlite3.connect(db_path)
    conn.execute("INSERT INTO message_statuses (wamid, status, raw) VALUES (?, ?, '{}')", (wamid, status))
    conn.commit()
    conn.close()


def test_an_alert_meta_accepts_then_drops_is_sent_again(db_path, sends, monkeypatch):
    _open_window(db_path)
    sesc = _Venue("cinesesc", "CineSesc", _forbidden())
    _run(db_path, monkeypatch, sesc)
    _run(db_path, monkeypatch, sesc)
    _status(db_path, "wamid.t", "failed")

    monkeypatch.setattr(pipeline_module, "send_text", lambda to, body: sends["text"].append((to, body)) or "wamid.t2")
    _run(db_path, monkeypatch, sesc)
    assert len(sends["text"]) == 2

    _status(db_path, "wamid.t2", "delivered")
    _run(db_path, monkeypatch, sesc)
    assert len(sends["text"]) == 2


def test_a_dropped_recovery_message_is_sent_again(db_path, sends, monkeypatch, fake_screening):
    _open_window(db_path)
    wamids = iter(["wamid.1", "wamid.2", "wamid.3"])
    monkeypatch.setattr(pipeline_module, "send_text", lambda to, body: sends["text"].append((to, body)) or next(wamids))
    sesc = _Venue("cinesesc", "CineSesc", _forbidden())
    _run(db_path, monkeypatch, sesc)
    _run(db_path, monkeypatch, sesc)
    sesc.outcome = [fake_screening]
    _run(db_path, monkeypatch, sesc)
    _status(db_path, "wamid.2", "failed")
    _run(db_path, monkeypatch, sesc)

    assert [body.endswith("Working again: CineSesc") for _, body in sends["text"]] == [False, True, True]


def test_alerts_from_before_delivery_was_checked_are_told_again(tmp_path):
    path = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE venue_health (venue_slug TEXT PRIMARY KEY, venue_name TEXT NOT NULL, consecutive_failures "
        "INTEGER NOT NULL DEFAULT 0, last_error TEXT, last_ok_at TEXT, alerted_down INTEGER NOT NULL DEFAULT 0)"
    )
    conn.execute("INSERT INTO venue_health VALUES ('cinesesc', 'CineSesc', 39, '403 Forbidden', NULL, 1)")
    conn.commit()
    conn.close()

    init_db(path)
    with get_connection(path) as conn:
        assert health.pending_alert(conn, ["cinesesc"]).slugs_down == ["cinesesc"]
        health.mark_sent(conn, health.pending_alert(conn, ["cinesesc"]), "wamid.new")
    init_db(path)  # only the first time
    with get_connection(path) as conn:
        assert health.pending_alert(conn, ["cinesesc"]) is None
