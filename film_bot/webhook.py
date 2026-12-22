"""Receives WhatsApp's webhook: the delivery status of every message the bot sends, and the
messages subscribers send it.

A 200 from /messages only means Meta *accepted* a message. Whether it was then delivered, read
or dropped (e.g. 131049, the per-person marketing limit that silently ate Thomas's digests from
2026-10-04) is reported nowhere but here, and WhatsApp has no API to ask after the fact - so
every status is stored in message_statuses as it arrives. scripts/message_status.py reads it.

A subscriber's message is stored (who and when, not what - inbound_messages) and answered with
their current matches (reply.py), in the background so Meta gets its 200 straight away.

It also serves each subscriber's page, GET /p/<token> (page.py) - what every message's button opens.

Runs on the VPS behind Caddy, which terminates HTTPS (deploy/Caddyfile,
deploy/film-bot-webhook.service). Plain standard library: a few requests a day need no framework.

Run with: python -m film_bot.webhook [--port 8787]
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import sqlite3
import threading
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlsplit

from film_bot import film_card, page, reply
from film_bot.config import settings
from film_bot.db import init_db
from film_bot.logs import setup_logging

logger = logging.getLogger(__name__)

WEBHOOK_PATH = "/whatsapp/webhook"
DEFAULT_PORT = 8787
# The pipeline can hold the DB's write lock for a while mid-run. Past this, answer 503 and let
# Meta retry (it does, with backoff, for days) rather than lose the status.
DB_TIMEOUT_SECONDS = 30
MAX_BODY_BYTES = 1_000_000
# Only a written message gets an answer - not a reaction to one of ours, a sticker or a photo.
ANSWERED_TYPES = ("text",)


def verify_challenge(params: dict[str, list[str]], verify_token: str) -> str | None:
    """The challenge to echo back when Meta registers the URL, or None if the token is wrong."""
    if not verify_token:
        return None
    if params.get("hub.mode", [""])[0] != "subscribe":
        return None
    if not hmac.compare_digest(params.get("hub.verify_token", [""])[0], verify_token):
        return None
    return params.get("hub.challenge", [""])[0] or None


def signature_is_valid(body: bytes, header: str | None, app_secret: str) -> bool:
    """Meta signs each POST with the app secret (X-Hub-Signature-256: sha256=<hex HMAC>)."""
    if not app_secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


def extract_statuses(payload: dict) -> list[dict]:
    """Every status object in a webhook payload (one POST can batch several)."""
    return [
        status
        for entry in payload.get("entry", [])
        for change in entry.get("changes", [])
        for status in change.get("value", {}).get("statuses", [])
    ]


def _inbound_messages(payload: dict) -> list[dict]:
    return [
        message
        for entry in payload.get("entry", [])
        for change in entry.get("changes", [])
        for message in change.get("value", {}).get("messages", [])
    ]


def store_statuses(conn: sqlite3.Connection, statuses: list[dict]) -> None:
    for status in statuses:
        # A failed status carries a list of errors; the first is the reason.
        error = (status.get("errors") or [{}])[0]
        timestamp = status.get("timestamp")
        status_at = (
            datetime.fromtimestamp(int(timestamp), timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            if timestamp
            else None
        )
        conn.execute(
            "INSERT OR IGNORE INTO message_statuses (wamid, status, recipient, status_at, error_code, "
            "error_title, error_details, pricing_category, raw) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                status.get("id", ""),
                status.get("status", ""),
                status.get("recipient_id"),
                status_at,
                error.get("code"),
                error.get("title"),
                (error.get("error_data") or {}).get("details") or error.get("message"),
                (status.get("pricing") or {}).get("category"),
                json.dumps(status, ensure_ascii=False),
            ),
        )
        logger.info(
            "status %s for %s%s",
            status.get("status"),
            status.get("id"),
            f" (error {error.get('code')}: {error.get('title')})" if error.get("code") else "",
        )


def store_inbound(conn: sqlite3.Connection, messages: list[dict]) -> list[dict]:
    """Record who wrote and when - never what. Returns the messages not seen before (Meta retries
    a webhook it thinks failed, and a retry mustn't be answered twice)."""
    new = []
    for message in messages:
        timestamp = message.get("timestamp")
        sent_at = datetime.fromtimestamp(int(timestamp), timezone.utc) if timestamp else datetime.now(timezone.utc)
        cursor = conn.execute(
            "INSERT OR IGNORE INTO inbound_messages (message_id, from_number, type, sent_at) VALUES (?, ?, ?, ?)",
            (message.get("id", ""), message.get("from", ""), message.get("type"), sent_at.strftime("%Y-%m-%d %H:%M:%S")),
        )
        logger.info("inbound %s message from %s", message.get("type"), message.get("from"))
        if cursor.rowcount:
            new.append(message)
    return new


def handle_payload(payload: dict, db_path: Path, on_inbound: Callable[[str], None] | None = None) -> None:
    """Store a POST's statuses and inbound messages, then hand each new written message's sender
    to `on_inbound` - once stored, so the reply sees its window as open."""
    statuses = extract_statuses(payload)
    messages = _inbound_messages(payload)
    if not statuses and not messages:
        return
    conn = sqlite3.connect(db_path, timeout=DB_TIMEOUT_SECONDS)
    try:
        store_statuses(conn, statuses)
        new_messages = store_inbound(conn, messages)
        conn.commit()
    finally:
        conn.close()
    if on_inbound:
        for message in new_messages:
            if message.get("type") in ANSWERED_TYPES and message.get("from"):
                on_inbound(message["from"])


def render_page(
    db_path: Path,
    token: str,
    today: date | None = None,
    group: str = page.BY_FILM,
    now: datetime | None = None,
    shown_list: str = page.ALL_LISTS,
) -> str | None:
    """The subscriber's page for this token, or None when no active subscriber has it."""
    if today is None:
        now = now or datetime.now()
        today = now.date()
    conn = sqlite3.connect(db_path, timeout=DB_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row
    try:
        subscriber = page.subscriber_for_token(conn, token)
        if subscriber is None:
            return None
        matches, ids = reply.current_matches(conn, subscriber["id"], today, now)
        sent = page.recently_sent(conn, subscriber["id"])
        # A listed screening stands for every stored row of its run (reply.upcoming_screenings).
        new = {m.screening_id for m in matches if sent.intersection(ids[m.screening_id])}
        return page.render(
            subscriber["display_name"], matches, today, new, group,
            cards=film_card.load_cards(conn, {m.tmdb_id for m in matches}),
            followed=reply.followed_names(conn, subscriber["id"]),
            shown_list=shown_list,
        )
    finally:
        conn.close()


def reply_in_background(db_path: Path) -> Callable[[str], None]:
    """Answer a subscriber on its own thread: sending takes a few seconds, and Meta wants its
    200 sooner than that or it retries."""

    def answer(from_number: str) -> None:
        try:
            reply.reply_to_inbound(db_path, from_number)
        except Exception:
            logger.exception("answering an inbound message failed")

    def start(from_number: str) -> None:
        threading.Thread(target=answer, args=(from_number,), daemon=True).start()

    return start


class WebhookHandler(BaseHTTPRequestHandler):
    db_path: Path = settings.db_path
    on_inbound: Callable[[str], None] | None = None

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        if url.path.startswith(page.PAGE_PREFIX):
            query = parse_qs(url.query)
            group = query.get(page.GROUP_PARAM, [page.BY_FILM])[0]
            shown_list = query.get(page.LIST_PARAM, [page.ALL_LISTS])[0]
            self._serve_page(url.path.removeprefix(page.PAGE_PREFIX), group, shown_list)
            return
        if url.path != WEBHOOK_PATH:
            self._reply(404)
            return
        challenge = verify_challenge(parse_qs(url.query), settings.whatsapp_webhook_verify_token)
        if challenge is None:
            logger.warning("webhook verification refused")
            self._reply(403)
            return
        logger.info("webhook verified by Meta")
        self._reply(200, challenge)

    def do_POST(self) -> None:
        if urlsplit(self.path).path != WEBHOOK_PATH:
            self._reply(404)
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY_BYTES:
            self._reply(413)
            return
        body = self.rfile.read(length)
        if not signature_is_valid(body, self.headers.get("X-Hub-Signature-256"), settings.whatsapp_app_secret):
            logger.warning("webhook POST with a bad or missing signature, ignored")
            self._reply(401)
            return
        try:
            payload = json.loads(body)
        except ValueError:
            self._reply(400)
            return
        try:
            handle_payload(payload, self.db_path, self.on_inbound)
        except sqlite3.OperationalError:
            logger.exception("could not store webhook statuses, asking Meta to retry")
            self._reply(503)
            return
        self._reply(200)

    def _serve_page(self, token: str, group: str, shown_list: str) -> None:
        try:
            body = render_page(self.db_path, token, group=group, shown_list=shown_list)
        except sqlite3.OperationalError:
            logger.exception("could not read the DB for a subscriber page")
            self._reply(503)
            return
        if body is None:
            self._reply(404)
            return
        # Never cached (it changes every morning), never indexed, and the token never leaks to
        # a cinema's site through the Referer.
        self._reply(
            200,
            body,
            "text/html; charset=utf-8",
            {"Cache-Control": "no-store", "X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer"},
        )

    def _reply(self, code: int, body: str = "", content_type: str = "text/plain", headers: dict[str, str] | None = None) -> None:
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: object) -> None:
        # Route the per-request access log through logging instead of bare stderr.
        logger.debug("%s - %s", self.address_string(), format % args)


def make_server(
    port: int,
    db_path: Path | None = None,
    host: str = "127.0.0.1",
    on_inbound: Callable[[str], None] | None = None,
) -> ThreadingHTTPServer:
    """`on_inbound` gets the sender of each new written message; by default they're answered
    with their current matches (reply.py)."""
    path = db_path or settings.db_path
    init_db(path)
    # staticmethod: a plain function as a class attribute would be bound as a method.
    handler = type(
        "BoundWebhookHandler",
        (WebhookHandler,),
        {"db_path": path, "on_inbound": staticmethod(on_inbound or reply_in_background(path))},
    )
    return ThreadingHTTPServer((host, port), handler)


def main() -> None:
    parser = argparse.ArgumentParser(description="WhatsApp delivery-status webhook")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    setup_logging()
    if not settings.whatsapp_app_secret or not settings.whatsapp_webhook_verify_token:
        raise SystemExit("WHATSAPP_APP_SECRET and WHATSAPP_WEBHOOK_VERIFY_TOKEN must be set - see .env.example")
    server = make_server(args.port)
    logger.info("listening on 127.0.0.1:%d%s", args.port, WEBHOOK_PATH)
    server.serve_forever()


if __name__ == "__main__":
    main()
