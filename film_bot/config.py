"""Configuration loading for film-bot.

Settings come from environment variables, with a `.env` file (if present) loaded first. See
`.env.example` for the full list of variables.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Settings:
    tmdb_api_key: str
    whatsapp_access_token: str
    whatsapp_phone_number_id: str
    # The WhatsApp Business Account the templates live under - only needed to look a template's
    # approval status up (notifier.template_status), never to send.
    whatsapp_business_account_id: str
    # Only the webhook (film_bot/webhook.py) uses these two: the app secret signs every POST Meta
    # sends it, and the verify token is the shared word Meta echoes when the URL is registered.
    whatsapp_app_secret: str
    whatsapp_webhook_verify_token: str
    # Where the webhook server is reachable from outside (Caddy, deploy/Caddyfile) - the start of
    # every subscriber's page link (page.py).
    public_base_url: str
    # Who hears when a venue stops being read (health.py): the operator only, never subscribers.
    # Empty means the alert is just logged.
    alert_whatsapp_number: str
    db_path: Path
    gemini_api_key: str
    # Tried in order: the first is preferred, the rest are fallbacks for when it's overloaded.
    # Flash-Lite leads: Flash's free tier allows only 20 requests (429 RESOURCE_EXHAUSTED, seen
    # 2026-09-18), and Flash-Lite did both of our LLM jobs correctly in testing.
    gemini_models: tuple[str, ...]

    @classmethod
    def load(cls) -> "Settings":
        db_path = Path(os.environ.get("DB_PATH", "data/film_bot.sqlite3"))
        if not db_path.is_absolute():
            db_path = PROJECT_ROOT / db_path
        return cls(
            tmdb_api_key=os.environ.get("TMDB_API_KEY", ""),
            whatsapp_access_token=os.environ.get("WHATSAPP_ACCESS_TOKEN", ""),
            whatsapp_phone_number_id=os.environ.get("WHATSAPP_PHONE_NUMBER_ID", ""),
            whatsapp_business_account_id=os.environ.get("WHATSAPP_BUSINESS_ACCOUNT_ID", ""),
            whatsapp_app_secret=os.environ.get("WHATSAPP_APP_SECRET", ""),
            whatsapp_webhook_verify_token=os.environ.get("WHATSAPP_WEBHOOK_VERIFY_TOKEN", ""),
            public_base_url=os.environ.get("PUBLIC_BASE_URL", "https://filmbot-sp.duckdns.org").rstrip("/"),
            alert_whatsapp_number=os.environ.get("ALERT_WHATSAPP_NUMBER", ""),
            db_path=db_path,
            gemini_api_key=os.environ.get("GEMINI_API_KEY", ""),
            gemini_models=tuple(
                m.strip()
                for m in os.environ.get("GEMINI_MODELS", "gemini-3.5-flash-lite,gemini-3.8-flash").split(",")
                if m.strip()
            ),
        )


settings = Settings.load()
