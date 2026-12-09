import src.keyboards as kb

from aiogram import F, Router, html
from aiogram.filters import CommandStart
from aiogram.types import Message

from src.registration import register_private_user

router = Router()


@router.message(CommandStart())
async def command_start_handler(message: Message) -> None:
    if message.chat.type != "private" or message.from_user is None:
        return
    await register_private_user(message)
    name = html.quote(message.from_user.full_name)
    await message.answer(
        f"سلام {html.bold(name)}! 👋\n\n"
        "لینک ویدیوی یوتیوب را بفرست تا تصویر و اطلاعات آن نمایش داده شود؛ سپس کیفیت ویدیو یا دریافت فقط صدا را انتخاب کن.",
        reply_markup=kb.main,
    )


@router.message(F.text.casefold() == "راهنما")
async def help_handler(message: Message) -> None:
    if message.chat.type != "private":
        return
    await message.answer(
        "لینک ویدیوی یوتیوب را ارسال کن.\n"
        "ابتدا تصویر و عنوان ویدیو و حجم تقریبی کیفیت‌ها نمایش داده می‌شود.\n"
        "می‌توانی کیفیت 144p تا 1080p یا گزینه دریافت فقط صدا با فرمت MP3 را انتخاب کنی."
    )
