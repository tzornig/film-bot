"""Sending WhatsApp notifications via Meta's Cloud API.

When we message a subscriber first, WhatsApp requires an approved message *template* rather than
free-form text — see send_screening_alert. Template approval happens once in the Meta dashboard
(Business Settings > Message templates), not per message. Free-form text (send_text) is only
allowed within 24 hours of the subscriber's own last message to the bot.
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
# The same digest, reworded as the alert the subscriber signed up for, so it can pass as UTILITY:
# Meta relabelled all three templates above MARKETING, and the per-person marketing limit has
# dropped every digest to Thomas since 2026-10-04 (131049, confirmed by webhook 2026-10-17).
# Same placeholders as screening_digest. Submitted 2026-10-17 as UTILITY, id 1407771881525956:
#   "Alerta da sua assinatura de filmes: os filmes abaixo, das listas do Letterboxd que você
#   cadastrou, foram encontrados na programação de cinemas de São Paulo.
#
#   {{1}}
#
#   Esta atualização tem {{2}}. Você recebe este alerta porque pediu para ser avisado quando um
#   filme das suas listas entrasse em cartaz."
# Only worth using while Meta keeps it UTILITY - see pipeline._digest_template.
WATCHLIST_ALERT_TEMPLATE = "watchlist_alert"
# watchlist_alert's body word for word, plus one URL button opening the subscriber's page
# (page.py): Meta lets a URL button end in one variable, filled per message with the page token,
# so the link stays hidden behind the button. Button text and base URL are part of the review -
# changing either (a new PUBLIC_BASE_URL too) needs a new template. Submitted 2026-10-25 as
# UTILITY, id 2069341253714463; used in place of watchlist_alert once approved as such
# (pipeline._digest_template).
WATCHLIST_ALERT_PAGE_TEMPLATE = "watchlist_alert_page"
# Thomas's wording, 2026-10-25: neutral, so it can't read as a sales pitch, and within the
# 20 characters a cta_url button allows (send_page_text) as well as a template's 25.
PAGE_BUTTON_TEXT = "Abrir minha página"
TEMPLATE_LANGUAGE = "pt_BR"
# The operator's alert that a venue stopped (or restarted) being read - health.py, sent only to
# settings.alert_whatsapp_number. {{1}} is health.format_line's one line. English, as it's only
# for Thomas (his choice, 2026-11-12). Submitted 2026-12-21 as UTILITY, id 1434928491773091:
#   "Service update for your film-bot subscription: there is a change in the cinemas film-bot
#   checks for you.
#
#   {{1}}
#
#   You receive this update because you asked to be told when a cinema in your subscription can no
#   longer be read, or can be read again."
# Meta's utility case for this is "account alerts" about a subscribed service, so it says it's one,
# as watchlist_alert does. Its predecessor venue_alert ("film-bot status update on the cinemas it
# reads: ...") didn't, was made MARKETING, and every one sent was dropped (131049).
# While it isn't UTILITY the alert only goes out as text, when the operator's window is open.
VENUE_ALERT_TEMPLATE = "venue_service_alert"
VENUE_ALERT_LANGUAGE = "en"


class NotifierError(RuntimeError):
    """Raised when the WhatsApp Graph API rejects a send (bad token, unapproved template, etc.)."""


def send_digest(
    to_whatsapp_number: str,
    film_list: str,
    headline: str,
    client: httpx.Client | None = None,
    template: str = SCREENING_DIGEST_TEMPLATE,
    page_token: str | None = None,
) -> str:
    """Send one run's whole list of films as a single message, with screening_digest,
    watchlist_alert or watchlist_alert_page (same placeholders; the last also takes the
    subscriber's page token for its button). Returns the wamid Meta assigns."""
    return _send_template(to_whatsapp_number, template, [film_list, headline], client=client, url_suffix=page_token)


def send_text(to_whatsapp_number: str, body: str, client: httpx.Client | None = None) -> str:
    """Send free-form text. WhatsApp only delivers it within 24 hours of the recipient's last
    message to the bot; outside that, Meta still answers 200 and the failure (131047) arrives
    later by webhook - so the caller has to know the window is open. Returns the wamid."""
    return _send(
        to_whatsapp_number, {"type": "text", "text": {"body": body, "preview_url": False}}, client=client
    )


def send_page_text(to_whatsapp_number: str, body: str, url: str, client: httpx.Client | None = None) -> str:
    """Free-form text with a button opening `url` (an interactive cta_url message): the same
    24-hour window as send_text applies, and the body is capped at 1024 characters. Returns
    the wamid."""
    message = {
        "type": "interactive",
        "interactive": {
            "type": "cta_url",
            "body": {"text": body},
            "action": {"name": "cta_url", "parameters": {"display_text": PAGE_BUTTON_TEXT, "url": url}},
        },
    }
    return _send(to_whatsapp_number, message, client=client)


def template_review(template_name: str, client: httpx.Client | None = None) -> tuple[str, str] | None:
    """A template's (status, category) as Meta reports them - ("APPROVED", "MARKETING") - or None
    when it can't be looked up (no WABA id configured, network error, unknown name)."""
    if not settings.whatsapp_access_token or not settings.whatsapp_business_account_id:
        return None
    owns_client = client is None
    client = client or _make_client()
    try:
        resp = client.get(
            f"{GRAPH_API_BASE}/{settings.whatsapp_business_account_id}/message_templates",
            params={"name": template_name, "fields": "name,status,category"},
            headers={"Authorization": f"Bearer {settings.whatsapp_access_token}"},
        )
        resp.raise_for_status()
        # `name` filters by prefix, so pick the exact one.
        for template in resp.json().get("data", []):
            if template.get("name") == template_name:
                return template.get("status"), template.get("category")
        return None
    except (httpx.HTTPError, ValueError):
        return None
    finally:
        if owns_client:
            client.close()


def template_status(template_name: str, client: httpx.Client | None = None) -> str | None:
    """A template's review status as Meta reports it ("APPROVED", "PENDING", "REJECTED", ...),
    or None when it can't be looked up."""
    review = template_review(template_name, client=client)
    return review[0] if review else None


def _make_client(**kwargs: object) -> httpx.Client:
    return httpx.Client(timeout=15.0, **kwargs)  # type: ignore[arg-type]


def send_venue_alert(to_whatsapp_number: str, summary: str, client: httpx.Client | None = None) -> str:
    """The venue_service_alert template, with health.format_line's summary. Returns the wamid."""
    return _send_template(
        to_whatsapp_number, VENUE_ALERT_TEMPLATE, [summary], client=client, language=VENUE_ALERT_LANGUAGE
    )


def _send_template(
    to_whatsapp_number: str,
    template_name: str,
    body_params: list[str],
    client: httpx.Client | None = None,
    url_suffix: str | None = None,
    language: str = TEMPLATE_LANGUAGE,
) -> str:
    components = [{"type": "body", "parameters": [{"type": "text", "text": p} for p in body_params]}]
    if url_suffix is not None:
        # The variable end of the template's first (only) button's URL.
        components.append(
            {"type": "button", "sub_type": "url", "index": "0", "parameters": [{"type": "text", "text": url_suffix}]}
        )
    message = {
        "type": "template",
        "template": {"name": template_name, "language": {"code": language}, "components": components},
    }
    return _send(to_whatsapp_number, message, client=client)


def _send(to_whatsapp_number: str, message: dict, client: httpx.Client | None = None) -> str:
    if not settings.whatsapp_access_token or not settings.whatsapp_phone_number_id:
        raise NotifierError("WHATSAPP_ACCESS_TOKEN / WHATSAPP_PHONE_NUMBER_ID not set - see .env.example")

    owns_client = client is None
    client = client or _make_client()
    try:
        url = f"{GRAPH_API_BASE}/{settings.whatsapp_phone_number_id}/messages"
        payload = {"messaging_product": "whatsapp", "to": to_whatsapp_number, **message}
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
