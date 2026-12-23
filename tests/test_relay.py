"""Tests for the relayed-venue fallback (Cinemateca scraped on the Mac, read on the VPS)."""

import os
from datetime import date, datetime, timedelta

import httpx

from film_bot.models import RawScreening
from film_bot.scrapers.relay import RelayedScraper, from_json, mac_status, to_json


class _Live:
    slug = "cinemateca"
    name = "Cinemateca Brasileira"

    def __init__(self, result=None, error=None):
        self.result, self.error = result or [], error

    def fetch_screenings(self):
        if self.error:
            raise self.error
        return self.result


def _screening(title="A General", day=None):
    day = day or date.today() + timedelta(days=2)
    return RawScreening(
        venue_slug="cinemateca",
        raw_title=title,
        showtimes=[datetime.combine(day, datetime.min.time()).replace(hour=19)],
        detail_url="https://cinemateca.org.br/exibicao/a-general/",
        run_start_date=day,
        run_end_date=day,
        original_title="The General",
        film_year=1926,
        director="Buster Keaton",
    )


def _blocked():
    return httpx.HTTPStatusError("403", request=httpx.Request("GET", "https://x"), response=httpx.Response(403))


def test_a_screening_survives_the_round_trip():
    original = _screening()
    fetched_at, [copy] = from_json(to_json([original], fetched_at=datetime(2026, 9, 22, 9)))
    assert fetched_at == datetime(2026, 9, 22, 9)
    assert copy == original
    assert copy.dedup_key() == original.dedup_key()


def test_the_live_venue_wins_when_it_answers(tmp_path):
    path = tmp_path / "relay.json"
    path.write_text(to_json([_screening("From the file")]))
    scraper = RelayedScraper(_Live(result=[_screening("Live")]), path)
    assert [s.raw_title for s in scraper.fetch_screenings()] == ["Live"]


def test_a_blocked_venue_falls_back_to_the_relayed_copy_minus_past_runs(tmp_path):
    path = tmp_path / "relay.json"
    path.write_text(to_json([_screening("Upcoming"), _screening("Over", day=date.today() - timedelta(days=1))]))
    scraper = RelayedScraper(_Live(error=_blocked()), path)
    assert [s.raw_title for s in scraper.fetch_screenings()] == ["Upcoming"]


def test_a_stale_or_missing_copy_gives_nothing(tmp_path):
    path = tmp_path / "relay.json"
    scraper = RelayedScraper(_Live(error=_blocked()), path)
    assert scraper.fetch_screenings() == []
    path.write_text(to_json([_screening()], fetched_at=datetime.now() - timedelta(days=8)))
    assert scraper.fetch_screenings() == []


def _upload(path, when):
    path.write_text("x")
    os.utime(path, (when.timestamp(), when.timestamp()))


def test_the_mac_is_judged_by_its_newest_upload_not_the_empty_venues_old_copy(tmp_path):
    now = datetime(2026, 12, 23, 8)
    _upload(tmp_path / "cinemateca-brasileira.json", datetime(2026, 12, 19, 22, 16))
    _upload(tmp_path / "newsletter.xml", datetime(2026, 12, 22, 22))
    assert mac_status(tmp_path, now) == "Mac relay running"


def test_a_mac_that_stopped_uploading_is_named_with_the_day_it_did(tmp_path):
    now = datetime(2026, 12, 23, 8)
    _upload(tmp_path / "newsletter.xml", datetime(2026, 12, 19, 22, 16))
    # An upload cut short isn't one.
    _upload(tmp_path / "ims-paulista.json.tmp", datetime(2026, 12, 22, 22))
    assert mac_status(tmp_path, now) == "Mac relay silent since 19/12"


def test_a_mac_that_never_uploaded_anything(tmp_path):
    assert mac_status(tmp_path) == "nothing uploaded by the Mac relay"
    assert mac_status(tmp_path / "missing") == "nothing uploaded by the Mac relay"
