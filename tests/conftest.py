"""Shared by every test: no pipeline run may fetch a film card from the real TMDB."""

import pytest

from film_bot import film_card
from film_bot.tmdb import TMDBCard


@pytest.fixture(autouse=True)
def _no_real_film_cards(monkeypatch):
    monkeypatch.setattr(film_card, "fetch_film_card", lambda tmdb_id, client=None: TMDBCard(None, None, None))
