"""Tests for the one-message-per-run digest (see digest.py)."""

from __future__ import annotations

from datetime import date, datetime

from film_bot import digest
from film_bot.models import MOSTRA, Match

TODAY = date(2026, 9, 19)


def _match(
    listing_title="Um Cão Andaluz",
    film_title="Un Chien Andalou",
    venue="CineSesc",
    own=True,
    owner="Giulia",
    showtimes=(datetime(2026, 9, 20, 17, 0),),
    start=date(2026, 9, 20),
    end=None,
    tmdb_id=1,
    also_on=(),
    source=None,
):
    return Match(
        subscriber_id=1,
        watchlist_owner_display_name=owner,
        is_own_watchlist=own,
        screening_id=1,
        tmdb_id=tmdb_id,
        film_title=film_title,
        listing_title=listing_title,
        venue_name=venue,
        run_start_date=start,
        run_end_date=end or start,
        showtimes=list(showtimes),
        detail_url=None,
        also_on_display_names=list(also_on),
        source=source,
    )


def test_one_film_reads_as_cinema_title_source_and_session():
    line = digest.format_film_list([_match()], TODAY)

    assert line == "CineSesc: *Um Cão Andaluz* - sua lista - amanhã 17h"


def test_the_list_never_contains_a_newline_tab_or_run_of_spaces():
    """Meta rejects a template parameter containing any of these - the whole point of one line."""
    matches = [_match(), _match(venue="IMS Paulista", tmdb_id=2), _match(venue="CinUSP", tmdb_id=3)]

    line = digest.format_film_list(matches, TODAY)

    assert "\n" not in line and "\t" not in line and "    " not in line


def test_a_followed_watchlist_is_credited_by_name_without_a_gendered_article():
    line = digest.format_film_list([_match(own=False, owner="Giulia")], TODAY)

    assert "lista de Giulia" in line


def test_films_are_grouped_by_cinema_soonest_first():
    later = _match(listing_title="Old", film_title="Old", venue="CinUSP", tmdb_id=2,
                   showtimes=(datetime(2026, 9, 24, 16, 0),), start=date(2026, 9, 24))
    line = digest.format_film_list([later, _match()], TODAY)

    assert line.index("CineSesc:") < line.index("CinUSP:")
    assert line.count("CinUSP:") == 1


def test_a_long_alternate_title_is_cut_at_its_subtitle():
    match = _match(listing_title="Dr. Fantástico",
                   film_title="Dr. Strangelove or: How I Learned to Stop Worrying and Love the Bomb")

    assert digest.titles(match) == ("Dr. Fantástico", "Dr. Strangelove")


def test_a_title_the_cinema_and_watchlist_agree_on_is_shown_once():
    line = digest.format_film_list([_match(listing_title="Old", film_title="Old")], TODAY)

    assert line == "CineSesc: *Old* - sua lista - amanhã 17h"


def test_a_message_gives_the_next_session_and_counts_the_rest_which_the_page_lists():
    match = _match(showtimes=(datetime(2026, 10, 1, 16, 0), datetime(2026, 9, 23, 19, 0), datetime(2026, 9, 23, 21, 30)),
                   start=date(2026, 9, 23), end=date(2026, 10, 1))

    assert digest.format_film_list([match], TODAY).endswith(" - sua lista - qua 23/09 19h (+2)")
    assert digest.sessions(match, TODAY) == "qua 23/09 19h 21h30; qui 01/10 16h"


def test_a_session_with_no_time_gives_just_its_day():
    line = digest.format_film_list([_match(showtimes=(datetime(2026, 9, 20, 0, 0),))], TODAY)

    assert line.endswith(" - amanhã")


def test_a_run_whose_sessions_arent_all_known_stays_a_range():
    """CineSesc publishes only a run's first session, so its dates must not read as the whole run."""
    line = digest.format_film_list(
        [_match(showtimes=(datetime(2026, 9, 20, 17, 0),), start=date(2026, 9, 20), end=date(2026, 9, 30))],
        TODAY,
    )

    assert "de amanhã a qua 30/09" in line


def test_today_and_tomorrow_are_named():
    line = digest.format_film_list(
        [_match(showtimes=(datetime(2026, 9, 19, 21, 0),), start=TODAY)], TODAY
    )

    assert "hoje 21h" in line


def test_an_over_long_list_is_trimmed_instead_of_failing_to_send():
    matches = [
        _match(listing_title=f"Filme {i} com um título bem comprido para encher a linha",
               film_title=f"Film {i}", venue=f"Cinema {i:02d}", tmdb_id=i,
               showtimes=(datetime(2026, 9, 21 + i % 8, 20, 0),), start=date(2026, 9, 21 + i % 8))
        for i in range(30)
    ]

    line = digest.format_film_list(matches, TODAY)

    assert len(line) <= digest.MAX_LIST_CHARS
    assert "e mais" in line


def test_the_headline_counts_distinct_films_and_cinemas():
    matches = [_match(), _match(venue="CinUSP Maria Antônia"), _match(tmdb_id=2, venue="CinUSP Maria Antônia")]

    assert digest.format_headline(matches) == "2 filmes em 2 cinemas"


def test_the_headline_is_singular_for_one_film():
    assert digest.format_headline([_match()]) == "1 filme em 1 cinema"


def test_a_film_on_both_lists_says_so():
    line = digest.format_film_list([_match(own=True, also_on=["Giulia"])], TODAY)

    assert "lista dos dois" in line


def test_a_film_on_three_lists_names_them_since_dois_no_longer_fits():
    line = digest.format_film_list([_match(own=True, also_on=["Giulia", "Ana"])], TODAY)

    assert "sua lista, a de Giulia e a de Ana" in line


def test_a_film_on_two_followed_lists_names_both():
    line = digest.format_film_list([_match(own=False, owner="Giulia", also_on=["Ana"])], TODAY)

    assert "lista de Giulia e a de Ana" in line


def test_as_text_each_cinema_gets_a_heading_and_each_film_a_line():
    matches = [
        _match(),
        _match(listing_title="Limite", film_title="Limite", own=False, start=date(2026, 9, 21),
               showtimes=(datetime(2026, 9, 21, 20, 0),), tmdb_id=2),
        _match(listing_title="E a vida continua", film_title="Life, and Nothing More…", venue="IMS Paulista",
               showtimes=(datetime(2026, 9, 20, 18, 0),), tmdb_id=3),
    ]

    text = digest.format_text(matches, "Filmes", TODAY)

    assert text == (
        "Filmes (3 filmes em 2 cinemas):\n\n"
        "*CineSesc*\n"
        "• *Um Cão Andaluz* - sua lista - amanhã 17h\n"
        "• *Limite* - lista de Giulia - seg 21/09 20h\n\n"
        "*IMS Paulista*\n"
        "• *E a vida continua* - sua lista - amanhã 18h"
    )


def test_an_over_long_text_drops_the_furthest_out_films_and_says_how_many():
    matches = [
        _match(listing_title=f"Filme {i:03d} " + "x" * 60, film_title=f"Filme {i:03d} " + "x" * 60,
               venue=f"Cinema {i:03d}", start=date(2026, 9, 20), tmdb_id=i)
        for i in range(80)
    ]

    text = digest.format_text(matches, "Filmes", TODAY)

    assert len(text) <= digest.MAX_TEXT_CHARS
    assert text.endswith(" filme(s)")
    assert "*Cinema 000*" in text and "*Cinema 079*" not in text


def test_a_festival_has_a_heading_of_its_own_with_each_film_once_and_its_next_cinema():
    def at(venue, when, title="Amor Possível", tmdb_id=1):
        return _match(title, title, venue, showtimes=(when,), start=when.date(), tmdb_id=tmdb_id, source=MOSTRA)

    matches = [
        at("CineSesc", datetime(2026, 9, 29, 19, 15)),
        at("Espaço Petrobras de Cinema", datetime(2026, 9, 21, 18, 0)),
        at("MIS", datetime(2026, 9, 24, 15, 0), "24 Frames", tmdb_id=2),
        _match("Limite", "Limite", "IMS Paulista", tmdb_id=3),
    ]

    assert digest.format_text(matches, "Em cartaz", TODAY) == (
        "Em cartaz (3 filmes em 4 cinemas):\n\n"
        "*IMS Paulista*\n"
        "• *Limite* - sua lista - amanhã 17h\n\n"
        "*Mostra SP*\n"
        "• *Amor Possível* - sua lista - seg 21/09 18h, Espaço Petrobras de Cinema (+1)\n"
        "• *24 Frames* - sua lista - qui 24/09 15h, MIS"
    )
