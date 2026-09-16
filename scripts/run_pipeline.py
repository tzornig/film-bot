"""Cron/systemd-timer entrypoint: run one full pipeline pass.

Run with: python scripts/run_pipeline.py [--dry-run]
"""

from __future__ import annotations

import argparse
import logging

from film_bot.pipeline import run_pipeline


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run", action="store_true", help="Log matches instead of sending WhatsApp messages."
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    result = run_pipeline(dry_run=args.dry_run)
    print(
        f"Screenings seen: {result.screenings_seen}, matches found: {result.matches_found}, "
        f"notifications sent: {result.notifications_sent}"
    )


if __name__ == "__main__":
    main()
