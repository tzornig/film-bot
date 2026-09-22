"""Tests for the relayed-venue fallback (Cinemateca scraped on the Mac, read on the VPS)."""

from datetime import date, datetime, timedelta

import httpx

from film_bot.models import RawScreening
from film_bot.scrapers.relay import RelayedScraper, from_json, to_json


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
