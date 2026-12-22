"""Cron/systemd-timer entrypoint: run one full pipeline pass.

Run with: python scripts/run_pipeline.py [--dry-run] [--newsletter-only]
"""

from __future__ import annotations

import argparse

from film_bot.logs import setup_logging
from film_bot.pipeline import run_pipeline


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run", action="store_true", help="Log matches instead of sending WhatsApp messages."
    )
    parser.add_argument(
        "--newsletter-only", action="store_true",
        help="Only look for new issues of the newsletter, for the venues that depend on it.",
    )
    args = parser.parse_args()

    setup_logging()

    result = run_pipeline(dry_run=args.dry_run, newsletter_only=args.newsletter_only)
    print(
        f"Screenings seen: {result.screenings_seen}, matches found: {result.matches_found}, "
        f"notifications sent: {result.notifications_sent}"
    )


if __name__ == "__main__":
    main()
