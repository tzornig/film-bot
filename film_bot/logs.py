"""Logging setup shared by every entrypoint (pipeline run, webhook, venue relay).

The TMDB key travels in the query string (TMDB's v3 API takes it no other way), so any log line
quoting a request URL quoted the key too: httpx's own per-request INFO line, and the text of any
HTTPStatusError, which TMDBError carries and tracebacks repeat. Both reached the VPS journal
until 2026-10-17. So the formatter blanks every configured secret from whatever it prints -
messages and tracebacks alike - and httpx's per-request lines are no longer logged at all.
"""

from __future__ import annotations

import logging

from film_bot.config import settings

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
REDACTED = "***"
# Shorter values can't be real keys, and blanking them would mangle ordinary text.
MIN_SECRET_LENGTH = 8


def _secrets() -> list[str]:
    values = [
        settings.tmdb_api_key,
        settings.whatsapp_access_token,
        settings.whatsapp_app_secret,
        settings.whatsapp_webhook_verify_token,
        settings.gemini_api_key,
    ]
    return [value for value in values if len(value) >= MIN_SECRET_LENGTH]


class RedactingFormatter(logging.Formatter):
    def __init__(self, fmt: str = LOG_FORMAT, secrets: list[str] | None = None):
        super().__init__(fmt)
        self.secrets = _secrets() if secrets is None else secrets

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        for secret in self.secrets:
            text = text.replace(secret, REDACTED)
        return text


def setup_logging(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter())
    logging.basicConfig(level=level, handlers=[handler], force=True)
    # One INFO line per request, URL and all - noise at best, and the URL is where the key lives.
    logging.getLogger("httpx").setLevel(logging.WARNING)
