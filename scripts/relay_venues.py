"""Scrape the venues that block the VPS from here, and upload them to it.

Cinemateca, Belas Artes and IMS all answer 403 to the VPS's datacenter IP but fine to a
Brazilian home connection (checked 2026-09-22). Runs on the Mac under a LaunchAgent
(deploy/com.filmbot.venue-relay.plist) daily at 07:30; the VPS pipeline reads the files -
see film_bot/scrapers/relay.py.

Run with: python scripts/relay_venues.py [--host root@62.238.18.100]
"""

from __future__ import annotations

import argparse
import logging
import subprocess

from film_bot.scrapers.belas_artes import BelasArtesScraper
from film_bot.scrapers.cinemateca import CinematecaScraper
from film_bot.scrapers.ims import ImsScraper
from film_bot.scrapers.relay import remote_path_for, to_json

logger = logging.getLogger(__name__)

RELAYED = [CinematecaScraper(), BelasArtesScraper(), ImsScraper()]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="root@62.238.18.100")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    failed = []
    for scraper in RELAYED:
        try:
            screenings = scraper.fetch_screenings()
        except Exception as exc:
            # One venue being down is no reason to skip the others - and the VPS keeps that
            # venue's last good copy until it's a week old.
            logger.warning("%s failed, keeping its last relayed copy: %s", scraper.slug, exc)
            failed.append(scraper.slug)
            continue
        if not screenings:
            logger.warning("%s returned no screenings, keeping its last relayed copy", scraper.slug)
            failed.append(scraper.slug)
            continue
        _upload(args.host, remote_path_for(scraper.slug), to_json(screenings))
        print(f"Uploaded {len(screenings)} {scraper.slug} screening(s) to {args.host}")

    if failed:
        raise SystemExit(f"could not relay: {', '.join(failed)}")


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
