"""Tests for the WhatsApp status webhook, against a real server on a free local port."""

import dataclasses
import hashlib
import hmac
import json
import sqlite3
import threading

import httpx
import pytest

import film_bot.webhook as webhook_module
from film_bot.webhook import WEBHOOK_PATH, make_server

APP_SECRET = "test-app-secret"
VERIFY_TOKEN = "test-verify-token"

FAILED_STATUS = {
    "id": "wamid.ABC",
    "status": "failed",
    "timestamp": "1792335600",
    "recipient_id": "5511988887777",
    "errors": [
        {
            "code": 131049,
            "title": "This message was not delivered to maintain healthy ecosystem engagement.",
            "message": "This message was not delivered to maintain healthy ecosystem engagement.",
            "error_data": {"details": "In order to maintain a healthy ecosystem engagement, the message failed to be delivered."},
        }
    ],
}


def _payload(*statuses):
    return {
        "object": "whatsapp_business_account",
        "entry": [{"id": "000000000000000", "changes": [{"field": "messages", "value": {"statuses": list(statuses)}}]}],
    }


def _sign(body: bytes, secret: str = APP_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


@pytest.fixture
def answered():
    """Senders the webhook asked to have answered - stands in for reply.py, which sends."""
    return []


@pytest.fixture
def server(tmp_path, monkeypatch, answered):
    monkeypatch.setattr(
        webhook_module,
        "settings",
        dataclasses.replace(
            webhook_module.settings, whatsapp_app_secret=APP_SECRET, whatsapp_webhook_verify_token=VERIFY_TOKEN
        ),
    )
    db_path = tmp_path / "film_bot.sqlite3"
    srv = make_server(0, db_path=db_path, on_inbound=answered.append)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}{WEBHOOK_PATH}", db_path
    srv.shutdown()
    srv.server_close()


def _post(url, payload, signature=None):
    body = json.dumps(payload).encode()
    return httpx.post(
        url,
        content=body,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": signature or _sign(body)},
    )


def _statuses(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM message_statuses ORDER BY id").fetchall()
    conn.close()
    return rows


def test_meta_registering_the_url_gets_its_challenge_back(server):
    url, _ = server
    resp = httpx.get(url, params={"hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN, "hub.challenge": "1158201444"})
    assert resp.status_code == 200
    assert resp.text == "1158201444"


def test_a_wrong_verify_token_is_refused(server):
    url, _ = server
    resp = httpx.get(url, params={"hub.mode": "subscribe", "hub.verify_token": "nope", "hub.challenge": "1"})
    assert resp.status_code == 403


def test_a_failed_status_is_stored_with_its_error_code(server):
    url, db_path = server
    resp = _post(url, _payload(FAILED_STATUS))
    assert resp.status_code == 200
    [row] = _statuses(db_path)
    assert row["wamid"] == "wamid.ABC"
    assert row["status"] == "failed"
    assert row["error_code"] == 131049
    assert row["recipient"] == "5511988887777"
    assert row["status_at"] == "2026-10-18 15:00:00"
    assert "healthy ecosystem" in row["error_details"]


def test_each_status_in_a_batch_is_stored_and_a_retried_one_only_once(server):
    url, db_path = server
    sent = {"id": "wamid.X", "status": "sent", "timestamp": "1792335600", "recipient_id": "5511977776666",
            "pricing": {"category": "marketing"}}
    delivered = {**sent, "status": "delivered", "timestamp": "1792335601"}
    _post(url, _payload(sent, delivered))
    _post(url, _payload(delivered))  # Meta retrying a delivery
    rows = _statuses(db_path)
    assert [r["status"] for r in rows] == ["sent", "delivered"]
    assert rows[0]["pricing_category"] == "marketing"
    assert rows[0]["error_code"] is None


def test_an_unsigned_or_forged_post_is_ignored(server):
    url, db_path = server
    assert _post(url, _payload(FAILED_STATUS), signature="sha256=deadbeef").status_code == 401
    body = json.dumps(_payload(FAILED_STATUS)).encode()
    assert _post(url, _payload(FAILED_STATUS), signature=_sign(body, "other-secret")).status_code == 401
    assert _statuses(db_path) == []


def test_an_inbound_message_with_no_statuses_is_accepted(server):
    url, db_path = server
    payload = {"entry": [{"changes": [{"value": {"messages": [{"from": "5511988887777", "type": "text"}]}}]}]}
    assert _post(url, payload).status_code == 200
    assert _statuses(db_path) == []


def test_other_paths_are_not_found(server):
    url, _ = server
    assert httpx.get(url.replace(WEBHOOK_PATH, "/")).status_code == 404


def _inbound(*messages):
    return {"entry": [{"changes": [{"value": {"messages": list(messages)}}]}]}


TEXT_FROM_THOMAS = {"id": "wamid.IN1", "from": "5511988887777", "type": "text", "timestamp": "1792335600",
                    "text": {"body": "oi"}}


def _inbound_rows(db_path):
    conn = sqlite3.connect(db_path)
    rows = conn.execute("SELECT message_id, from_number, type, sent_at FROM inbound_messages ORDER BY sent_at").fetchall()
    conn.close()
    return rows


def test_a_written_message_is_stored_without_its_text_and_answered_once(server, answered):
    url, db_path = server
    assert _post(url, _inbound(TEXT_FROM_THOMAS)).status_code == 200
    _post(url, _inbound(TEXT_FROM_THOMAS))  # Meta retrying the same message
    assert _inbound_rows(db_path) == [("wamid.IN1", "5511988887777", "text", "2026-10-18 15:00:00")]
    assert answered == ["5511988887777"]
    conn = sqlite3.connect(db_path)
    assert "oi" not in str(conn.execute("SELECT * FROM inbound_messages").fetchall())
    conn.close()


def test_a_reaction_is_stored_but_not_answered(server, answered):
    url, db_path = server
    reaction = {"id": "wamid.IN2", "from": "5511988887777", "type": "reaction", "timestamp": "1792335600",
                "reaction": {"message_id": "wamid.ABC", "emoji": "👍"}}
    _post(url, _inbound(reaction))
    assert [r[2] for r in _inbound_rows(db_path)] == ["reaction"]
    assert answered == []
