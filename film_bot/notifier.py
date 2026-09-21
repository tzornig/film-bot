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
# For a match found on a *followed* watchlist (e.g. a partner's) rather than the recipient's own -
# needs its own template because "sua lista" (your list) and "lista de {{name}}" (so-and-so's
# list) are different Portuguese constructions, not just a filled-in blank. Submitted (WABA
# message_templates, pt_BR, category UTILITY):
#   "🎬 Novidade na programação de cinema! O filme {{1}}, que está na lista de favoritos do
#   Letterboxd de {{2}}, vai passar no cinema {{3}}. Sessão marcada para {{4}}. Veja os detalhes
#   completos e horários aqui: {{5}} Não perca essa sessão!"
SCREENING_ALERT_FOLLOWED_TEMPLATE = "screening_alert_followed"
# One message per run listing every film, replacing both templates above - see digest.py for why
# (a per-person limit silently drops marketing messages past the first few). Placeholders:
# {{1}} the film list as one line, {{2}} "8 filmes em 4 cinemas". Body submitted as, with the line
# breaks in the template's own text (a *parameter* may never contain one):
#   "Novidades no cinema em São Paulo:
#
#   {{1}}
#
#   Ao todo, {{2}} em cartaz."
# The count sits at the end because Meta rejects a template ending with a placeholder - some text
# has to follow the list, so it carries the count rather than a disclaimer (Thomas cut that line
# on 2026-09-20). "em cartaz" is there because a trailing "." after the placeholder is NOT enough:
# submitting "Ao todo: {{2}}." came back as error 2388299 "Variables can't be at the start or end
# of the template". Submitted 2026-09-20, id 1590226902784956; Meta recategorised it MARKETING
# while reviewing. The pipeline asks template_status() each run and uses it once APPROVED.
SCREENING_DIGEST_TEMPLATE = "screening_digest"
TEMPLATE_LANGUAGE = "pt_BR"


class NotifierError(RuntimeError):
    """Raised when the WhatsApp Graph API rejects a send (bad token, unapproved template, etc.)."""


def send_digest(
    to_whatsapp_number: str,
    film_list: str,
    headline: str,
    client: httpx.Client | None = None,
) -> str:
    """Send one run's whole list of films as a single message. Returns the wamid Meta assigns."""
    return _send_template(
        to_whatsapp_number, SCREENING_DIGEST_TEMPLATE, [film_list, headline], client=client
    )


def template_status(template_name: str, client: httpx.Client | None = None) -> str | None:
    """A template's review status as Meta reports it ("APPROVED", "PENDING", "REJECTED", ...),
    or None when it can't be looked up (no WABA id configured, network error, unknown name)."""
    if not settings.whatsapp_access_token or not settings.whatsapp_business_account_id:
        return None
    owns_client = client is None
    client = client or _make_client()
    try:
        resp = client.get(
            f"{GRAPH_API_BASE}/{settings.whatsapp_business_account_id}/message_templates",
            params={"name": template_name, "fields": "name,status"},
            headers={"Authorization": f"Bearer {settings.whatsapp_access_token}"},
        )
        resp.raise_for_status()
        # `name` filters by prefix, so pick the exact one.
        for template in resp.json().get("data", []):
            if template.get("name") == template_name:
                return template.get("status")
        return None
    except (httpx.HTTPError, ValueError):
        return None
    finally:
        if owns_client:
            client.close()


def _make_client(**kwargs: object) -> httpx.Client:
    return httpx.Client(timeout=15.0, **kwargs)  # type: ignore[arg-type]


def _send_template(
    to_whatsapp_number: str,
    template_name: str,
    body_params: list[str],
    client: httpx.Client | None = None,
) -> str:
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
                "name": template_name,
                "language": {"code": TEMPLATE_LANGUAGE},
                "components": [
                    {
                        "type": "body",
                        "parameters": [{"type": "text", "text": p} for p in body_params],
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


def send_screening_alert(
    to_whatsapp_number: str,
    film_title: str,
    venue_name: str,
    date_summary: str,
    link: str,
    client: httpx.Client | None = None,
) -> str:
    """Send the screening_alert template (recipient's own watchlist) to one recipient.

    Returns the message id on success.
    """
    return _send_template(
        to_whatsapp_number,
        SCREENING_ALERT_TEMPLATE,
        [film_title, venue_name, date_summary, link],
        client=client,
    )


def send_followed_screening_alert(
    to_whatsapp_number: str,
    film_title: str,
    watchlist_owner_display_name: str,
    venue_name: str,
    date_summary: str,
    link: str,
    client: httpx.Client | None = None,
) -> str:
    """Send the screening_alert_followed template (a match on a *followed* watchlist, e.g. a
    partner's) to one recipient. Returns the message id on success.
    """
    return _send_template(
        to_whatsapp_number,
        SCREENING_ALERT_FOLLOWED_TEMPLATE,
        [film_title, watchlist_owner_display_name, venue_name, date_summary, link],
        client=client,
    )
