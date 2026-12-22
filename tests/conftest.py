"""Shared by every test: nothing may reach the real TMDB for a film card, nor the real newsletter."""

import pytest

from film_bot import film_card
from film_bot.scrapers import newsletter
from film_bot.tmdb import TMDBCard


@pytest.fixture(autouse=True)
def _no_real_requests(monkeypatch):
    monkeypatch.setattr(film_card, "fetch_film_card", lambda tmdb_id, client=None: TMDBCard(None, None, None))
    monkeypatch.setattr(newsletter, "_fetch_feed", lambda: "<rss></rss>")
