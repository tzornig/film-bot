"""Tests for the logging setup: no configured secret may reach a log line."""

from __future__ import annotations

import logging
import sys

import httpx

from film_bot.logs import RedactingFormatter, setup_logging

KEY = "5dfe-not-a-real-tmdb-key-0000"


def _record(msg, *args, exc_info=None):
    return logging.LogRecord("film_bot.tmdb", logging.WARNING, __file__, 1, msg, args, exc_info)


def test_a_secret_in_a_message_or_its_arguments_is_blanked():
    formatter = RedactingFormatter(secrets=[KEY])
    line = formatter.format(_record("TMDB request failed: %s", f"https://api.themoviedb.org/3/movie/1?api_key={KEY}"))
    assert KEY not in line
    assert "api_key=***" in line


def test_a_secret_in_a_traceback_is_blanked():
    formatter = RedactingFormatter(secrets=[KEY])
    try:
        raise httpx.HTTPError(f"Client error for url 'https://api.themoviedb.org/3/movie/1?api_key={KEY}'")
    except httpx.HTTPError:
        line = formatter.format(_record("scraper raised", exc_info=sys.exc_info()))
    assert "Traceback" in line
    assert KEY not in line


def test_httpx_no_longer_logs_each_request():
    root, httpx_logger = logging.getLogger(), logging.getLogger("httpx")
    saved = root.level, root.handlers[:], httpx_logger.level
    try:
        setup_logging()
        assert not httpx_logger.isEnabledFor(logging.INFO)
        assert logging.getLogger("film_bot").isEnabledFor(logging.INFO)
        assert all(isinstance(h.formatter, RedactingFormatter) for h in root.handlers)
    finally:
        root.setLevel(saved[0])
        root.handlers[:] = saved[1]
        httpx_logger.setLevel(saved[2])
