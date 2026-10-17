"""Show what happened to the WhatsApp messages the bot sent, from the statuses the webhook stored.

Run with: python scripts/message_status.py [--days 14]

Each send is listed with every status Meta reported for it (sent, delivered, read, failed + the
error code). A send with no status at all means the webhook heard nothing back - either it wasn't
running then, or the message predates it. Statuses for messages the pipeline didn't send (e.g. a
manual test) are listed at the end.
"""

from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from film_bot.config import settings
from film_bot.db import init_db

SAO_PAULO = ZoneInfo("America/Sao_Paulo")


def _local(utc_text: str | None) -> str:
    if not utc_text:
        return "?"
    moment = datetime.strptime(utc_text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return moment.astimezone(SAO_PAULO).strftime("%d/%m %H:%M:%S")


def _status_line(row: sqlite3.Row) -> str:
    line = f"    {row['status']:<9} {_local(row['status_at'])}"
    if row["error_code"]:
        line += f"  error {row['error_code']}: {row['error_title']}"
        if row["error_details"] and row["error_details"] != row["error_title"]:
            line += f" - {row['error_details']}"
    return line


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=14, help="How far back to look (default 14).")
    args = parser.parse_args()

    init_db()
    conn = sqlite3.connect(settings.db_path)
    conn.row_factory = sqlite3.Row
    since = f"-{args.days} days"

    sends = conn.execute(
        "SELECT m.*, s.display_name FROM sent_messages m LEFT JOIN subscribers s ON s.id = m.subscriber_id "
        "WHERE m.sent_at >= datetime('now', ?) ORDER BY m.sent_at",
        (since,),
    ).fetchall()
    for send in sends:
        print(f"{_local(send['sent_at'])}  {send['display_name'] or '?'}  {send['template']}")
        # A text send (text:digest, text:reply) has line breaks; keep it to one line here.
        print(f"    {' / '.join(filter(None, send['summary'].splitlines()))[:110]}")
        statuses = conn.execute(
            "SELECT * FROM message_statuses WHERE wamid = ? ORDER BY status_at, id", (send["wamid"],)
        ).fetchall()
        for status in statuses:
            print(_status_line(status))
        if not statuses:
            print("    (no status received)")

    others = conn.execute(
        "SELECT * FROM message_statuses WHERE received_at >= datetime('now', ?) "
        "AND wamid NOT IN (SELECT wamid FROM sent_messages) ORDER BY wamid, status_at, id",
        (since,),
    ).fetchall()
    if others:
        print("\nNot sent by the pipeline:")
        current = None
        for status in others:
            if status["wamid"] != current:
                current = status["wamid"]
                print(f"  to {status['recipient']}  {status['wamid']}")
            print(_status_line(status))
    if not sends and not others:
        print(f"Nothing sent or received in the last {args.days} days.")
    conn.close()


if __name__ == "__main__":
    main()
