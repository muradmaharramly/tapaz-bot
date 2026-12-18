"""Application configuration and HTTP request headers."""
from __future__ import annotations

import os
import random
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    bot_token: str
    allowed_chat_id: int
    database_path: str = "bot_data.db"
    scan_interval_seconds: int = 30
    request_timeout_seconds: float = 20.0
    request_delay_seconds: float = 1.0
    max_pages: int = 3


def get_settings() -> Settings:
    token = os.getenv("BOT_TOKEN", "").strip()
    chat_id = os.getenv("ALLOWED_CHAT_ID", "").strip()
    if not token:
        raise RuntimeError("BOT_TOKEN is missing. Set it in your .env file.")
    if not chat_id:
        raise RuntimeError("ALLOWED_CHAT_ID is missing. Set it in your .env file.")
    try:
        allowed_chat_id = int(chat_id)
    except ValueError as exc:
        raise RuntimeError("ALLOWED_CHAT_ID must be an integer Telegram chat ID.") from exc
    return Settings(
        bot_token=token,
        allowed_chat_id=allowed_chat_id,
        database_path=os.getenv("DATABASE_PATH", "bot_data.db"),
        scan_interval_seconds=max(30, int(os.getenv("SCAN_INTERVAL_SECONDS", "30"))),
        request_timeout_seconds=float(os.getenv("REQUEST_TIMEOUT_SECONDS", "20")),
        request_delay_seconds=max(0.0, float(os.getenv("REQUEST_DELAY_SECONDS", "1"))),
        max_pages=max(1, int(os.getenv("MAX_PAGES", "3"))),
    )


USER_AGENTS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 13_6) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64; rv:125.0) Gecko/20100101 Firefox/125.0",
)


def request_headers() -> dict[str, str]:
    return {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "az,en-US;q=0.8,en;q=0.7",
        "Referer": "https://tap.az/",
    }
