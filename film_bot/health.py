"""Telling the operator when a venue stops being read, and when it reads again.

A scraper that fails only logs a warning and the run carries on, which is right for the run but
let SESC's five venues go unread for a week (403 from CloudFront since 2026-11-06) before anyone
looked. So every run records each venue's outcome here, and a venue that fails
FAILED_RUNS_BEFORE_ALERT runs in a row is reported once, as is its recovery. pipeline.py sends
the report, and only ever to settings.alert_whatsapp_number - never to subscribers.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import groupby

# Runs are daily, so this is two mornings: one-off blips (a site briefly down, a timeout) pass
# without a message, and a real block is reported the day after it starts.
FAILED_RUNS_BEFORE_ALERT = 2

# A WhatsApp template parameter must stay well under the body's 1024 characters.
MAX_LINE_CHARS = 700


@dataclass
class DownVenue:
    name: str
    reason: str
    runs: int
    last_ok_at: str | None


@dataclass
class Alert:
    down: list[DownVenue] = field(default_factory=list)
    back: list[str] = field(default_factory=list)
    slugs_down: list[str] = field(default_factory=list)
    slugs_back: list[str] = field(default_factory=list)


def record(conn: sqlite3.Connection, slug: str, name: str, problem: str | None, now: datetime | None = None) -> None:
    """One run's outcome for a venue: `problem` is a short reason ("403 Forbidden"), None if it read fine."""
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT INTO venue_health (venue_slug, venue_name) VALUES (?, ?) "
        "ON CONFLICT(venue_slug) DO UPDATE SET venue_name = excluded.venue_name",
        (slug, name),
    )
    if problem is None:
        conn.execute(
            "UPDATE venue_health SET consecutive_failures = 0, last_error = NULL, last_ok_at = ? WHERE venue_slug = ?",
            (stamp, slug),
        )
    else:
        conn.execute(
            "UPDATE venue_health SET consecutive_failures = consecutive_failures + 1, last_error = ? WHERE venue_slug = ?",
            (problem, slug),
        )
    conn.commit()


def pending_alert(conn: sqlite3.Connection, slugs: list[str]) -> Alert | None:
    """What the operator hasn't been told yet about these venues (this run's), or None."""
    alert = Alert()
    placeholders = ", ".join("?" for _ in slugs)
    rows = conn.execute(
        f"SELECT * FROM venue_health WHERE venue_slug IN ({placeholders}) ORDER BY venue_name", slugs
    ).fetchall()
    for row in rows:
        if row["consecutive_failures"] >= FAILED_RUNS_BEFORE_ALERT and not row["alerted_down"]:
            alert.down.append(DownVenue(row["venue_name"], row["last_error"], row["consecutive_failures"], row["last_ok_at"]))
            alert.slugs_down.append(row["venue_slug"])
        elif row["consecutive_failures"] == 0 and row["alerted_down"]:
            alert.back.append(row["venue_name"])
            alert.slugs_back.append(row["venue_slug"])
    return alert if alert.down or alert.back else None


def mark_sent(conn: sqlite3.Connection, alert: Alert, wamid: str) -> None:
    """Count the alert as told - until the webhook hears that `wamid` failed (undo_undelivered)."""
    for slugs, alerted_down in ((alert.slugs_down, 1), (alert.slugs_back, 0)):
        for slug in slugs:
            conn.execute(
                "UPDATE venue_health SET alerted_down = ?, alert_wamid = ? WHERE venue_slug = ?",
                (alerted_down, wamid, slug),
            )
    conn.commit()


def undo_undelivered(conn: sqlite3.Connection) -> None:
    """Forget the alerts Meta accepted and then dropped, so what they said is still to be told.

    A 200 from Meta only means accepted: the first five alerts all got one and all failed
    minutes later (131049, 2026-11-14 to 12-20), leaving the operator told of nothing."""
    conn.execute(
        "UPDATE venue_health SET alerted_down = 1 - alerted_down, alert_wamid = NULL WHERE alert_wamid IN "
        "(SELECT wamid FROM message_statuses WHERE status = 'failed')"
    )
    conn.commit()


def _since(venue: DownVenue) -> str:
    if venue.last_ok_at:
        return f"Not read since {datetime.fromisoformat(venue.last_ok_at).strftime('%d/%m')}"
    # Before this table existed nothing was recorded, so the first alert can only count runs.
    return f"Not read in the last {venue.runs} runs"


def _groups(alert: Alert) -> list[str]:
    """One line per day the venues stopped, each reason's venues together: "Not read since 06/11:
    CineSesc, Sesc Pompeia (403 Forbidden); CinUSP Paulo Emílio (timed out)"."""
    # Longest outage first; venues with no recorded success yet before them.
    down = sorted(alert.down, key=lambda v: (v.last_ok_at or "", _since(v), v.reason))
    lines = []
    for since, same_day in groupby(down, key=_since):
        by_reason = [
            f"{', '.join(v.name for v in venues)} ({reason})"
            for reason, venues in groupby(same_day, key=lambda v: v.reason)
        ]
        lines.append(f"{since}: {'; '.join(by_reason)}")
    return lines


def format_line(alert: Alert) -> str:
    """The alert on one line, for the template's parameter (which may not hold a line break)."""
    parts = _groups(alert)
    if alert.back:
        parts.append(f"Working again: {', '.join(alert.back)}")
    line = ". ".join(parts) + "."
    return line if len(line) <= MAX_LINE_CHARS else line[: MAX_LINE_CHARS - 1] + "…"


def format_text(alert: Alert) -> str:
    """The alert as free text, for when the operator's 24-hour window is open."""
    lines = ["film-bot: venue status"]
    lines += [""] + _groups(alert) if alert.down else []
    lines += ["", f"Working again: {', '.join(alert.back)}"] if alert.back else []
    return "\n".join(lines)
