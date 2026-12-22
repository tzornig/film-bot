"""Scrape the venues that block the VPS from here, and upload them to it - with the newsletter's feed,
which does too (scrapers/newsletter.py).

Cinemateca, Belas Artes and IMS all answer 403 to the VPS's datacenter IP but fine to a
Brazilian home connection (checked 2026-09-22). Runs on the Mac under a LaunchAgent
(deploy/com.filmbot.venue-relay.plist) daily at 22:00; the VPS pipeline reads the files -
see film_bot/scrapers/relay.py.

With --newsletter-only it relays just the feed: deploy/com.filmbot.newsletter-relay.plist does that
shortly before each of the VPS's later passes (film-bot-newsletter.timer).

Run with: python scripts/relay_venues.py [--host root@62.238.18.100] [--newsletter-only]
"""

from __future__ import annotations

import argparse
import logging
import subprocess
import time
from typing import Callable

from film_bot.logs import setup_logging
from film_bot.scrapers import newsletter
from film_bot.scrapers.base import Scraper
from film_bot.scrapers.belas_artes import BelasArtesScraper
from film_bot.scrapers.cinemateca import CinematecaScraper
from film_bot.scrapers.ims import ImsScraper
from film_bot.scrapers.relay import remote_path_for, to_json

logger = logging.getLogger(__name__)

RELAYED = [CinematecaScraper(), BelasArtesScraper(), ImsScraper()]


class NewsletterFeed:
    """Relayed as it comes: the VPS does the reading."""

    slug = "newsletter"


FEED = NewsletterFeed()

# Seconds before each new try at the venues that failed. What goes wrong passes on its own: the
# Mac has just woken and has no network yet, a site times out, the VPS resets the SSH connection.
RETRY_WAITS = (30, 120, 300)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="root@62.238.18.100")
    parser.add_argument("--newsletter-only", action="store_true")
    args = parser.parse_args()
    setup_logging()

    failed = relay([FEED] if args.newsletter_only else [FEED, *RELAYED], args.host)
    if failed:
        raise SystemExit(f"could not relay: {', '.join(failed)}")


def _payload(source: Scraper | NewsletterFeed) -> str | None:
    """What to upload, or None when the venue lists nothing."""
    if isinstance(source, NewsletterFeed):
        return newsletter.fetch_live()
    screenings = source.fetch_screenings()
    if screenings:
        logger.info("%s: %d screening(s) scraped", source.slug, len(screenings))
    return to_json(screenings) if screenings else None


def relay(scrapers: list[Scraper | NewsletterFeed], host: str, sleep: Callable[[float], None] = time.sleep) -> list[str]:
    """Scrape and upload each venue, trying the ones that fail again after each of RETRY_WAITS.
    One venue failing never stops the others. Returns the slugs that never made it; the VPS
    keeps their last good copy until it's a week old."""
    payloads: dict[str, str] = {}  # scraped but not uploaded yet, so a retry doesn't scrape again
    empty: list[str] = []
    waiting = list(scrapers)
    for wait in (0, *RETRY_WAITS):
        if wait:
            logger.info("trying again in %ds: %s", wait, ", ".join(s.slug for s in waiting))
            sleep(wait)
        still_waiting = []
        for scraper in waiting:
            try:
                if scraper.slug not in payloads:
                    payload = _payload(scraper)
                    if payload is None:
                        logger.warning("%s returned no screenings, keeping its last relayed copy", scraper.slug)
                        empty.append(scraper.slug)
                        continue
                    payloads[scraper.slug] = payload
                suffix = "xml" if isinstance(scraper, NewsletterFeed) else "json"
                _upload(host, remote_path_for(scraper.slug, suffix), payloads[scraper.slug])
            except Exception as exc:
                step = "upload" if scraper.slug in payloads else "scrape"
                logger.warning("%s: %s failed: %s", scraper.slug, step, _reason(exc))
                still_waiting.append(scraper)
                continue
            logger.info("%s uploaded to %s", scraper.slug, host)
        waiting = still_waiting
        if not waiting:
            break
    return empty + [s.slug for s in waiting]


def _reason(exc: Exception) -> str:
    """subprocess's own messages spell out the whole ssh command; ssh has already said why."""
    if isinstance(exc, subprocess.CalledProcessError):
        return f"ssh exited with {exc.returncode}"
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"ssh took over {exc.timeout:.0f}s"
    return str(exc) or type(exc).__name__


def _upload(host: str, remote_path: str, payload: str) -> None:
    """Write to a temp file and rename, so the pipeline never reads a half-written copy."""
    tmp = remote_path + ".tmp"
    subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", host,
         f"mkdir -p $(dirname {tmp}) && cat > {tmp} && chown filmbot:filmbot {tmp} && "
         f"chmod 600 {tmp} && mv {tmp} {remote_path}"],
        input=payload.encode(),
        check=True,
        timeout=120,
    )


if __name__ == "__main__":
    main()
