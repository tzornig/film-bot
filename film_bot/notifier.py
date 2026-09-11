"""Sending WhatsApp notifications via Meta's Cloud API.

Since we message a subscriber first (they never message us), WhatsApp requires an approved
message *template* rather than free-form text — see send_screening_alert. Template approval
happens once in the Meta dashboard (Business Settings > Message templates), not per message.
"""

from __future__ import annotations

import httpx

from film_bot.config import settings

GRAPH_API_BASE = "https://graph.facebook.com/v22.0"

# Must match a template already approved in the Meta dashboard, with placeholders in this order:
# {{1}} film title, {{2}} venue name, {{3}} date/showtime summary, {{4}} link. Submitted (WABA
# message_templates id 2502252680238296, pt_BR, category UTILITY):
#   "🎬 Novidade na programação de cinema! O filme {{1}}, que está na sua lista de favoritos do
#   Letterboxd, vai passar no cinema {{2}}. Sessão marcada para {{3}}. Veja os detalhes completos
#   e horários aqui: {{4}} Não perca essa sessão!"
# (Meta rejects templates with too high a placeholder-to-word ratio, and rejects a placeholder as
# the first or last token — hence the surrounding text isn't just filler.)
SCREENING_ALERT_TEMPLATE = "screening_alert"
TEMPLATE_LANGUAGE = "pt_BR"


class NotifierError(RuntimeError):
    """Raised when the WhatsApp Graph API rejects a send (bad token, unapproved template, etc.)."""


def _make_client(**kwargs: object) -> httpx.Client:
    return httpx.Client(timeout=15.0, **kwargs)  # type: ignore[arg-type]


def send_screening_alert(
    to_whatsapp_number: str,
    film_title: str,
    venue_name: str,
    date_summary: str,
    link: str,
    client: httpx.Client | None = None,
) -> str:
    """Send the screening_alert template to one recipient. Returns the message id on success."""
    if not settings.whatsapp_access_token or not settings.whatsapp_phone_number_id:
        raise NotifierError("WHATSAPP_ACCESS_TOKEN / WHATSAPP_PHONE_NUMBER_ID not set - see .env.example")

    owns_client = client is None
    client = client or _make_client()
    try:
        url = f"{GRAPH_API_BASE}/{settings.whatsapp_phone_number_id}/messages"
        payload = {
            "messaging_product": "whatsapp",
            "to": to_whatsapp_number,
            "type": "template",
            "template": {
                "name": SCREENING_ALERT_TEMPLATE,
                "language": {"code": TEMPLATE_LANGUAGE},
                "components": [
                    {
                        "type": "body",
                        "parameters": [
                            {"type": "text", "text": film_title},
                            {"type": "text", "text": venue_name},
                            {"type": "text", "text": date_summary},
                            {"type": "text", "text": link},
                        ],
                    }
                ],
            },
        }
        resp = client.post(
            url,
            headers={"Authorization": f"Bearer {settings.whatsapp_access_token}"},
            json=payload,
        )
        if resp.status_code >= 400:
            raise NotifierError(f"WhatsApp send failed ({resp.status_code}): {resp.text}")
        return resp.json()["messages"][0]["id"]
    finally:
        if owns_client:
            client.close()
