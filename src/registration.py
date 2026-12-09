"""Register private-chat users and notify the owner once for each new user."""
import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import html
from aiogram.types import Message

from src.owner import get_owner_chat_id, is_owner_user, remember_owner_chat_id
from src.db import Database
from src.repository import record_platform_user

_db = Database()


async def register_private_user(message: Message) -> bool:
    user = message.from_user
    if not user or message.chat.type != "private":
        return False
    owner = is_owner_user(user)
    username = "TLP" if owner else (user.username or "")
    if owner:
        # Learn the numeric private chat ID from the owner's own message;
        # Telegram cannot initiate a private conversation by username alone.
        await asyncio.to_thread(remember_owner_chat_id, message.chat.id)
    now = datetime.now(ZoneInfo("Asia/Tehran")).isoformat(timespec="seconds")
    is_new = _db.add_user(user.id, username, user.full_name, now)
    record_platform_user("telegram", user.id)
    owner_chat_id = get_owner_chat_id()
    if is_new and owner_chat_id and not owner:
        username_text = f"@{html.quote(user.username)}" if user.username else "ندارد"
        text = (
            "👤 <b>کاربر جدید ربات</b>\n\n"
            f"نام: {html.quote(user.full_name)}\n"
            f"نام کاربری: {username_text}\n"
            f"شناسه تلگرام: <code>{user.id}</code>"
        )
        try:
            await message.bot.send_message(owner_chat_id, text)
        except Exception:
            # The user may be the first to start the bot before the owner has opened it.
            pass
    return is_new
