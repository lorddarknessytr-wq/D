"""Application configuration loaded from environment variables or .env."""

import os
from dotenv import load_dotenv

load_dotenv()

TOKEN = (os.getenv("TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
ADMIN_VALUE = (os.getenv("ADMIN") or os.getenv("TELEGRAM_ADMIN_ID") or "").strip()
try:
    ADMIN = int(ADMIN_VALUE) if ADMIN_VALUE else 0
except ValueError:
    ADMIN = 0

# The owner is authorized primarily by their public Telegram username.
# ADMIN remains an optional numeric fallback and is useful before the owner
# has opened the bot after deployment.
OWNER_USERNAME = (os.getenv("OWNER_USERNAME") or "TheLord_Darkness").strip().lstrip("@").casefold()
DB_PATH = os.getenv("DB_PATH", os.path.join("data", "users.db"))


def validate_config() -> None:
    if not TOKEN:
        raise RuntimeError(
            "توکن ربات تنظیم نشده است. در GitHub Secrets مقدار TOKEN را بسازید."
        )
    if not OWNER_USERNAME and ADMIN <= 0:
        raise RuntimeError(
            "مالک مشخص نشده است؛ OWNER_USERNAME یا شناسه عددی ADMIN را تنظیم کنید."
        )
