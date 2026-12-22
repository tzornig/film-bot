"""Tests for answering a subscriber who texts the bot (reply.py), on a real temp-file SQLite DB."""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from datetime import date, datetime

import pytest

import film_bot.reply as reply_module
from film_bot.db import init_db
from film_bot.notifier import NotifierError

TODAY = date(2026, 10, 17)


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "film_bot.sqlite3"
    init_db(path)
    return path


@pytest.fixture
def sent(monkeypatch):
    """(to, body) of every answer; `.urls` the page button's URL of each one that had it."""
    texts = _Sent()
    monkeypatch.setattr(reply_module, "send_text", lambda to, body: texts.append((to, body)) or f"wamid.r{len(texts)}")
    monkeypatch.setattr(
        reply_module,
        "send_page_text",
        lambda to, body, url: texts.urls.append(url) or texts.append((to, body)) or f"wamid.r{len(texts)}",
    )
    return texts


class _Sent(list):
    def __init__(self):
        super().__init__()
        self.urls = []


def _db(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _seed(db_path):
    """Thomas, with Cría cuervos on his own list; a CineSesc venue."""
    conn = _db(db_path)
    conn.execute("INSERT INTO subscribers (id, whatsapp_number, display_name) VALUES (1, '+5511988887777', 'Thomas')")
    conn.execute("INSERT INTO watchlist_subscriptions (id, subscriber_id, letterboxd_username, is_own) VALUES (1, 1, 'tzornig', 1)")
    conn.execute("INSERT INTO films (id, tmdb_id, canonical_title) VALUES (1, 331482, 'Cría cuervos'), (2, 999, 'Not Listed')")
    conn.execute("INSERT INTO watchlist_films (watchlist_subscription_id, film_id) VALUES (1, 1)")
    conn.execute("INSERT INTO venues (id, slug, name) VALUES (1, 'cinesesc', 'CineSesc'), (2, 'ims-paulista', 'IMS Paulista')")
    conn.commit()
    conn.close()


def _screening(db_path, id_, film_id, start, end, showtimes, venue_id=1, title="Cría cuervos"):
    conn = _db(db_path)
    conn.execute(
        "INSERT INTO screenings (id, venue_id, film_id, raw_title, run_start_date, run_end_date, showtimes, dedup_key) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (id_, venue_id, film_id, title, start, end, json.dumps(showtimes), f"key-{id_}"),
    )
    conn.commit()
    conn.close()


def test_a_subscriber_gets_their_upcoming_matches_and_they_count_as_notified(db_path, sent):
    _seed(db_path)
    _screening(db_path, 10, 1, "2026-10-20", "2026-10-20", ["2026-10-20T19:30:00"])
    _screening(db_path, 11, 2, "2026-10-20", "2026-10-20", ["2026-10-20T19:30:00"], title="Not Listed")

    assert reply_module.reply_to_inbound(db_path, "5511988887777", today=TODAY)

    [(to, body)] = sent
    assert to == "+5511988887777"
    assert body == (
        "Filmes das suas listas em cartaz agora (1 filme em 1 cinema):\n\n"
        "*CineSesc*\n• *Cría cuervos* - sua lista - ter 20/10 19h30"
    )
    # The page button opens the subscriber's own page.
    conn = _db(db_path)
    token = conn.execute("SELECT page_token FROM subscribers WHERE id = 1").fetchone()[0]
    assert sent.urls == [f"https://filmbot-sp.duckdns.org/p/{token}"]
    assert [tuple(r) for r in conn.execute("SELECT subscriber_id, screening_id FROM notifications_sent")] == [(1, 10)]
    assert [tuple(r) for r in conn.execute("SELECT wamid, subscriber_id, template FROM sent_messages")] == [
        ("wamid.r1", 1, "text:reply")
    ]


def test_past_runs_and_past_sessions_are_left_out(db_path, sent):
    _seed(db_path)
    _screening(db_path, 10, 1, "2026-10-01", "2026-10-05", ["2026-10-01T19:00:00"])
    _screening(db_path, 12, 1, "2026-10-15", "2026-10-18", ["2026-10-15T16:00:00", "2026-10-18T16:00:00"], venue_id=2)

    reply_module.reply_to_inbound(db_path, "5511988887777", today=TODAY)

    [(_, body)] = sent
    assert "*IMS Paulista*\n• *Cría cuervos* - sua lista - amanhã 16h" in body
    assert "CineSesc" not in body


def test_an_old_row_for_the_same_run_is_merged_not_listed_twice(db_path, sent):
    # A venue whose listing's start date moved leaves the earlier row behind.
    _seed(db_path)
    _screening(db_path, 10, 1, "2026-10-13", "2026-12-13", ["2026-10-13T20:00:00"])
    _screening(db_path, 14, 1, "2026-10-16", "2026-12-13", ["2026-10-16T20:00:00"])

    reply_module.reply_to_inbound(db_path, "5511988887777", today=TODAY)

    [(_, body)] = sent
    assert body.count("Cría cuervos") == 1
    assert "de hoje a dom 13/12" in body
    conn = _db(db_path)
    assert sorted(r[0] for r in conn.execute("SELECT screening_id FROM notifications_sent")) == [10, 14]


def test_nothing_on_gets_a_short_answer(db_path, sent):
    _seed(db_path)

    reply_module.reply_to_inbound(db_path, "5511988887777", today=TODAY)

    # No button: there's nothing on the page either.
    assert sent == [("+5511988887777", reply_module.NOTHING_ON)] and sent.urls == []


def test_a_number_that_isnt_a_subscriber_gets_nothing(db_path, sent):
    _seed(db_path)

    assert not reply_module.reply_to_inbound(db_path, "5511900000000", today=TODAY)
    assert sent == []


def test_several_messages_in_a_row_get_one_answer(db_path, sent):
    _seed(db_path)

    reply_module.reply_to_inbound(db_path, "5511988887777", today=TODAY)
    assert not reply_module.reply_to_inbound(db_path, "5511988887777", today=TODAY)
    assert len(sent) == 1


def test_a_failed_answer_records_nothing(db_path, monkeypatch):
    _seed(db_path)
    _screening(db_path, 10, 1, "2026-10-20", "2026-10-20", ["2026-10-20T19:30:00"])

    def failing(to, body, url):
        raise NotifierError("boom")

    monkeypatch.setattr(reply_module, "send_page_text", failing)

    assert not reply_module.reply_to_inbound(db_path, "5511988887777", today=TODAY)
    conn = _db(db_path)
    assert conn.execute("SELECT COUNT(*) FROM notifications_sent").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM sent_messages").fetchone()[0] == 0


def test_todays_sessions_that_already_started_are_left_out(db_path, sent):
    _seed(db_path)
    _screening(db_path, 10, 1, "2026-10-17", "2026-10-18", ["2026-10-17T14:00:00", "2026-10-17T21:00:00", "2026-10-18T16:00:00"])
    # Its only session is over: not listed at all.
    _screening(db_path, 12, 1, "2026-10-17", "2026-10-17", ["2026-10-17T15:00:00"], venue_id=2)

    reply_module.reply_to_inbound(db_path, "5511988887777", now=datetime(2026, 10, 17, 18, 0))

    [(_, body)] = sent
    assert "*CineSesc*\n• *Cría cuervos* - sua lista - hoje 21h (+1)" in body
    assert "IMS Paulista" not in body


def test_a_run_goes_on_from_tomorrow_once_todays_last_session_started(db_path, sent):
    _seed(db_path)
    _screening(db_path, 10, 1, "2026-10-17", "2026-10-18", ["2026-10-17T14:00:00", "2026-10-18T16:00:00"])

    reply_module.reply_to_inbound(db_path, "5511988887777", now=datetime(2026, 10, 17, 18, 0))

    assert sent[0][1].endswith("sua lista - amanhã 16h")


def test_a_session_with_no_time_and_a_run_with_unlisted_sessions_last_all_day(db_path, sent):
    _seed(db_path)
    _screening(db_path, 10, 1, "2026-10-17", "2026-10-17", ["2026-10-17T00:00:00"])
    _screening(db_path, 12, 1, "2026-10-10", "2026-10-17", ["2026-10-10T20:00:00"], venue_id=2)

    reply_module.reply_to_inbound(db_path, "5511988887777", now=datetime(2026, 10, 17, 18, 0))

    assert sent[0][1].count("sua lista - hoje") == 2


@pytest.mark.parametrize("operator, alerted", [("+5511988887777", True), ("+5511900000000", False)])
def test_a_waiting_venue_alert_goes_out_when_the_operator_writes(db_path, sent, monkeypatch, operator, alerted):
    _seed(db_path)
    monkeypatch.setattr(reply_module, "settings", dataclasses.replace(reply_module.settings, alert_whatsapp_number=operator))
    calls = []
    monkeypatch.setattr(reply_module, "alert_operator", lambda conn: calls.append(1))

    assert reply_module.reply_to_inbound(db_path, "5511988887777", today=TODAY)

    assert bool(calls) == alerted
    assert len(sent) == 1


def test_a_failing_venue_alert_doesnt_stop_the_answer(db_path, sent, monkeypatch):
    _seed(db_path)
    monkeypatch.setattr(
        reply_module, "settings", dataclasses.replace(reply_module.settings, alert_whatsapp_number="+5511988887777")
    )

    def broken(conn):
        raise RuntimeError("boom")

    monkeypatch.setattr(reply_module, "alert_operator", broken)

    assert reply_module.reply_to_inbound(db_path, "5511988887777", today=TODAY)
    assert len(sent) == 1
