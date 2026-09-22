"""Scrape Cinemateca from here and upload it to the VPS, which Cinemateca's Cloudflare blocks.

Runs on the Mac under a LaunchAgent (deploy/com.filmbot.cinemateca-relay.plist) whenever it's
awake; the VPS pipeline reads the file - see film_bot/scrapers/relay.py.

Run with: python scripts/relay_cinemateca.py [--host root@62.238.18.100]
"""

from __future__ import annotations

import argparse
import logging
import subprocess

from film_bot.scrapers.cinemateca import CinematecaScraper
from film_bot.scrapers.relay import to_json

REMOTE_PATH = "/opt/film-bot/data/cinemateca-relay.json"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="root@62.238.18.100")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    screenings = CinematecaScraper().fetch_screenings()
    if not screenings:
        # Keep the last good copy rather than replace it with nothing.
        raise SystemExit("Cinemateca returned no screenings - not uploading")

    # Write to a temp file and rename, so the pipeline never reads a half-written copy.
    tmp = REMOTE_PATH + ".tmp"
    subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", args.host,
         f"cat > {tmp} && chown filmbot:filmbot {tmp} && chmod 600 {tmp} && mv {tmp} {REMOTE_PATH}"],
        input=to_json(screenings).encode(),
        check=True,
        timeout=120,
    )
    print(f"Uploaded {len(screenings)} Cinemateca screening(s) to {args.host}:{REMOTE_PATH}")


if __name__ == "__main__":
    main()
