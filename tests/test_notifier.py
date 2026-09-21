"""Tests for the WhatsApp notifier. All network calls go through httpx.MockTransport."""

import dataclasses
import json

import httpx
import pytest

import film_bot.notifier as notifier_module
from film_bot.notifier import NotifierError, send_followed_screening_alert, send_screening_alert


@pytest.fixture
def with_fake_credentials(monkeypatch):
    monkeypatch.setattr(
        notifier_module,
        "settings",
        dataclasses.replace(
            notifier_module.settings, whatsapp_access_token="fake-token", whatsapp_phone_number_id="123456"
        ),
    )


def test_send_screening_alert_raises_without_credentials(monkeypatch):
    # Blank the credentials explicitly: on a machine whose .env holds real ones, this test used to
    # send a real WhatsApp message to the placeholder number below instead of raising.
    monkeypatch.setattr(
        notifier_module,
        "settings",
        dataclasses.replace(notifier_module.settings, whatsapp_access_token="", whatsapp_phone_number_id=""),
    )
    with pytest.raises(NotifierError):
        send_screening_alert("+5511999999999", "Cría cuervos", "Cinemateca Brasileira", "12/09", "https://example.org")


def test_send_screening_alert_posts_the_expected_payload(with_fake_credentials):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, content=json.dumps({"messages": [{"id": "wamid.abc123"}]}))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        message_id = send_screening_alert(
            "+5511999999999",
            "Cría cuervos",
            "Cinemateca Brasileira",
            "12/09, 18h",
            "https://cinemateca.org.br/exibicao/cria-cuervos/",
            client=client,
        )

    assert message_id == "wamid.abc123"
    assert captured["url"].endswith("/123456/messages")
    assert captured["auth"] == "Bearer fake-token"
    assert captured["body"]["to"] == "+5511999999999"
    assert captured["body"]["template"]["name"] == "screening_alert"
    params = captured["body"]["template"]["components"][0]["parameters"]
    assert [p["text"] for p in params] == [
        "Cría cuervos",
        "Cinemateca Brasileira",
        "12/09, 18h",
        "https://cinemateca.org.br/exibicao/cria-cuervos/",
    ]


def test_send_followed_screening_alert_posts_the_expected_payload(with_fake_credentials):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, content=json.dumps({"messages": [{"id": "wamid.def456"}]}))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        message_id = send_followed_screening_alert(
            "+5511999999999",
            "Cría cuervos",
            "Giulia",
            "Cinemateca Brasileira",
            "12/09, 18h",
            "https://cinemateca.org.br/exibicao/cria-cuervos/",
            client=client,
        )

    assert message_id == "wamid.def456"
    assert captured["body"]["template"]["name"] == "screening_alert_followed"
    params = captured["body"]["template"]["components"][0]["parameters"]
    assert [p["text"] for p in params] == [
        "Cría cuervos",
        "Giulia",
        "Cinemateca Brasileira",
        "12/09, 18h",
        "https://cinemateca.org.br/exibicao/cria-cuervos/",
    ]


def test_send_screening_alert_raises_on_an_error_response(with_fake_credentials):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, content=json.dumps({"error": {"message": "Template not approved"}}))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(NotifierError):
            send_screening_alert(
                "+5511999999999", "Cría cuervos", "Cinemateca Brasileira", "12/09", "https://example.org", client=client
            )


def _status_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_template_status_reads_the_exact_template_from_the_waba(monkeypatch):
    monkeypatch.setattr(
        notifier_module,
        "settings",
        dataclasses.replace(
            notifier_module.settings, whatsapp_access_token="fake-token", whatsapp_business_account_id="999"
        ),
    )
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        # `name` is a prefix filter, so a longer name can come back too.
        data = [{"name": "screening_digest_v2", "status": "PENDING"}, {"name": "screening_digest", "status": "APPROVED"}]
        return httpx.Response(200, json={"data": data})

    with _status_client(handler) as client:
        assert notifier_module.template_status("screening_digest", client=client) == "APPROVED"
    assert "/999/message_templates" in captured["url"]


def test_template_status_is_none_when_it_cannot_be_looked_up(monkeypatch):
    monkeypatch.setattr(
        notifier_module,
        "settings",
        dataclasses.replace(
            notifier_module.settings, whatsapp_access_token="fake-token", whatsapp_business_account_id="999"
        ),
    )
    with _status_client(lambda request: httpx.Response(500)) as client:
        assert notifier_module.template_status("screening_digest", client=client) is None

    monkeypatch.setattr(
        notifier_module, "settings", dataclasses.replace(notifier_module.settings, whatsapp_business_account_id="")
    )
    assert notifier_module.template_status("screening_digest") is None
