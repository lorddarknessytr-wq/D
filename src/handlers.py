import src.keyboards as kb
from src.db import Database
from src.user_manager import UserService

from aiogram import F, Router, html
from aiogram.filters import CommandStart
from aiogram.types import Message

router = Router()
db = Database()
service = UserService(db)


@router.message(CommandStart())
async def command_start_handler(message: Message) -> None:
    if message.from_user is None:
        return
    service.add_new_user(message.from_user.id, message.from_user.username)
    name = html.quote(message.from_user.full_name)
    await message.answer(
        f"سلام {html.bold(name)}! 👋\n\n"
        "لینک ویدیوی یوتیوب را ارسال کن تا کیفیت دانلود را انتخاب کنی.",
        reply_markup=kb.main,
    )


@router.message(F.text.casefold() == "راهنما")
async def help_handler(message: Message) -> None:
    await message.answer(
        "لینک ویدیوی یوتیوب را به‌صورت مستقیم بفرست.\n"
        "بعد از آن می‌توانی کیفیت دلخواهت را از بین گزینه‌های موجود انتخاب کنی."
    )
