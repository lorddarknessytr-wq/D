"""Register private-chat users and notify the owner once for each new user."""
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import html
from aiogram.types import Message

from src.config import ADMIN
from src.db import Database

_db = Database()


async def register_private_user(message: Message) -> bool:
    user = message.from_user
    if not user or message.chat.type != "private":
        return False
    username = "TLP" if user.id == ADMIN else (user.username or "")
    now = datetime.now(ZoneInfo("Asia/Tehran")).isoformat(timespec="seconds")
    is_new = _db.add_user(user.id, username, user.full_name, now)
    if is_new and ADMIN and user.id != ADMIN:
        username_text = f"@{html.quote(user.username)}" if user.username else "ندارد"
        text = (
            "👤 <b>کاربر جدید ربات</b>\n\n"
            f"نام: {html.quote(user.full_name)}\n"
            f"نام کاربری: {username_text}\n"
            f"شناسه تلگرام: <code>{user.id}</code>"
        )
        try:
            await message.bot.send_message(ADMIN, text)
        except Exception:
            # The user may be the first to start the bot before the owner has opened it.
            pass
    return is_new
