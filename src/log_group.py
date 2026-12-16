"""Log group: /setloggroup (owner, inside the group), join/leave logs."""
from __future__ import annotations

import asyncio
import html

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import Message

import src.log_router as log_router
from src.owner import is_owner_user

router = Router(name="log-group")


def _in_log_group(message: Message) -> bool:
    gid = log_router.group_id()
    return bool(gid and message.chat and message.chat.id == gid)


async def _persist(chat_id: int | None, note: str) -> str:
    def work() -> str:
        log_router.save_group(chat_id)
        try:
            from src.repository import commit_current_repo
            ok, detail = commit_current_repo(["rubino/log_group.json"], note)
            return "" if ok else f" (ذخیره در مخزن ناموفق: {detail[:120]})"
        except Exception as exc:  # local file is still written
            return f" (ذخیره در مخزن ناموفق: {exc})"
    return await asyncio.to_thread(work)


@router.message(Command("setloggroup"))
async def set_log_group(message: Message) -> None:
    if message.chat.type not in {"group", "supergroup"} or not is_owner_user(message.from_user):
        return
    extra = await _persist(message.chat.id, "فعال‌سازی گروه لاگ ربات")
    await message.answer("✅ این گروه به‌عنوان گروه لاگ فعال شد. #فعال_سازی" + extra)


@router.message(Command("unsetloggroup"))
async def unset_log_group(message: Message) -> None:
    if message.chat.type not in {"group", "supergroup"} or not is_owner_user(message.from_user):
        return
    await message.answer("⛔️ گروه لاگ غیرفعال شد.")
    await _persist(None, "غیرفعال‌سازی گروه لاگ ربات")


@router.message(F.new_chat_members)
async def member_joined(message: Message) -> None:
    if not _in_log_group(message):
        return
    for user in message.new_chat_members or []:
        name = html.escape(" ".join(x for x in (user.first_name, user.last_name) if x) or "-")
        uname = f"@{user.username}" if user.username else "-"
        await message.answer(f"#عضویت_جدید\n👤 {name} | {html.escape(uname)} | <code>{user.id}</code>")


@router.message(F.left_chat_member)
async def member_left(message: Message) -> None:
    if not _in_log_group(message) or not message.left_chat_member:
        return
    user = message.left_chat_member
    name = html.escape(" ".join(x for x in (user.first_name, user.last_name) if x) or "-")
    await message.answer(f"#خروج_عضو\n👤 {name} | <code>{user.id}</code>")
