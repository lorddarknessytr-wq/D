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

DB_PATH = os.getenv("DB_PATH", os.path.join("data", "users.db"))


def validate_config() -> None:
    if not TOKEN:
        raise RuntimeError(
            "توکن ربات تنظیم نشده است. در GitHub Secrets مقدار TOKEN را بسازید."
        )
    if ADMIN <= 0:
        raise RuntimeError(
            "شناسه ادمین معتبر نیست. در GitHub Secrets مقدار ADMIN را با عدد شناسه تلگرام تنظیم کنید."
        )
