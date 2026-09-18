"""Structured extraction from free text with an LLM (Gemini, via its REST API).

Used where text has no structure code could rely on: Belas Artes' special-events pages, and every
listing's title, which venues wrap in series and event names (see listing_cleaner.py). Callers
must treat the output as unverified: the model only proposes, and the caller checks each extracted
value against the source text before using it.

Only public listings text is ever sent - never subscriber data - so Gemini's free tier (whose
inputs may be used to improve Google's products) is acceptable here.

Answers are cached on disk by (prompt, text) hash, so an unchanged page costs no call the next day.
The free tier's stronger models are often overloaded ("high demand" 503s and timeouts, seen live
2026-09-18), so each model is retried briefly and then the next one in `settings.gemini_models`
is tried; if all fail, LLMError is raised and the caller skips that page for this run.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from pathlib import Path

import httpx

from film_bot.config import settings

logger = logging.getLogger(__name__)

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
ATTEMPTS_PER_MODEL = 2
RETRY_BACKOFF_SECONDS = 5.0
REQUEST_TIMEOUT_SECONDS = 60.0

# The free tier caps requests per minute, and a first run meets every listing at once (~190 of them
# on 2026-09-18): back to back, the first dozen or so calls succeed and the rest get 429s, which
# then retire each model for the run. Spaced this far apart, 187 calls in a row all succeeded.
# Cached answers skip the wait, so an ordinary day only pays it for its few new listings.
MIN_SECONDS_BETWEEN_REQUESTS = 6.0
_last_request_at: float | None = None

# Models that exhausted their retries on busy/timeout errors earlier in this process. A run reads
# several pages in a row; an overloaded model stays overloaded for minutes, so retrying it on every
# page (as a first version did, live) turns one busy model into a half-hour run.
_unavailable_models: set[str] = set()


class LLMError(RuntimeError):
    """No model produced a usable answer (unset key, every model failed, or unparseable output)."""


def _cache_path() -> Path:
    return settings.db_path.parent / "llm_cache.json"


def _load_cache() -> dict[str, dict]:
    try:
        return json.loads(_cache_path().read_text())
    except (OSError, ValueError):
        return {}


def _save_cache(cache: dict[str, dict]) -> None:
    path = _cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False))
    tmp.replace(path)


def _is_retryable(exc: httpx.HTTPError) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status == 429 or status >= 500
    return isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError))


def _wait_for_rate_limit() -> None:
    global _last_request_at
    if _last_request_at is not None:
        wait = MIN_SECONDS_BETWEEN_REQUESTS - (time.monotonic() - _last_request_at)
        if wait > 0:
            time.sleep(wait)
    _last_request_at = time.monotonic()


def _generate(client: httpx.Client, model: str, instructions: str, text: str, schema: dict) -> dict:
    _wait_for_rate_limit()
    resp = client.post(
        f"{GEMINI_API_BASE}/{model}:generateContent",
        headers={"x-goog-api-key": settings.gemini_api_key},  # a header, so it never lands in logged URLs
        json={
            "systemInstruction": {"parts": [{"text": instructions}]},
            "contents": [{"role": "user", "parts": [{"text": text}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseSchema": schema,
                "temperature": 0,
            },
        },
    )
    resp.raise_for_status()
    candidates = resp.json().get("candidates") or []
    if not candidates:
        raise LLMError(f"{model} returned no candidates")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    try:
        return json.loads("".join(p.get("text", "") for p in parts))
    except ValueError as exc:
        raise LLMError(f"{model} returned invalid JSON") from exc


def extract_json(instructions: str, text: str, schema: dict, client: httpx.Client | None = None) -> dict:
    """Ask the model to extract `schema`-shaped JSON from `text`, following `instructions`."""
    if not settings.gemini_api_key:
        raise LLMError("GEMINI_API_KEY is not set - see .env.example")

    key = hashlib.sha256(json.dumps([instructions, text, schema], sort_keys=True).encode()).hexdigest()
    cache = _load_cache()
    if key in cache:
        return cache[key]

    owns_client = client is None
    client = client or httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS)
    try:
        for model in settings.gemini_models:
            if model in _unavailable_models:
                continue
            for attempt in range(1, ATTEMPTS_PER_MODEL + 1):
                try:
                    result = _generate(client, model, instructions, text, schema)
                except LLMError as exc:
                    logger.warning("%s (attempt %d/%d)", exc, attempt, ATTEMPTS_PER_MODEL)
                    continue
                except httpx.HTTPError as exc:
                    if not _is_retryable(exc):
                        logger.warning("%s failed, not retrying: %s", model, exc)
                        break
                    # The status tells a rate limit (429) from overload (503) - they need different fixes.
                    reason = (
                        f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
                    )
                    logger.warning("%s unavailable (attempt %d/%d): %s", model, attempt, ATTEMPTS_PER_MODEL, reason)
                    if attempt < ATTEMPTS_PER_MODEL:
                        time.sleep(RETRY_BACKOFF_SECONDS * attempt)
                    else:
                        logger.warning("%s: skipping it for the rest of this run", model)
                        _unavailable_models.add(model)
                    continue
                cache[key] = result
                _save_cache(cache)
                return result
    finally:
        if owns_client:
            client.close()
    raise LLMError(f"no model answered ({', '.join(settings.gemini_models)})")
