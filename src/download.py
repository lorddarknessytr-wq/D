import asyncio
import logging
import tempfile
from pathlib import Path

from aiogram import F, Router, html
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from src.downloader import SUPPORTED_QUALITIES, download_video, normalize_youtube_url

logger = logging.getLogger(__name__)
rt = Router()


def quality_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=f"{quality}p", callback_data=f"video:{quality}"
            )
            for quality in SUPPORTED_QUALITIES[index:index + 3]
        ]
        for index in range(0, len(SUPPORTED_QUALITIES), 3)
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


@rt.message(F.text)
async def receive_youtube_link(message: Message) -> None:
    if not message.text or message.text.startswith("/"):
        return
    try:
        url = normalize_youtube_url(message.text)
    except ValueError:
        await message.reply("لطفاً یک لینک معتبر از یوتیوب ارسال کن.")
        return

    # Replying to the link message keeps each user's URL attached to its own
    # quality-selection message; no shared global URL is used.
    await message.reply(
        f"لینک دریافت شد ✅\nکیفیت موردنظر را انتخاب کن:",
        reply_markup=quality_keyboard(),
    )


@rt.callback_query(F.data.startswith("video:"))
async def download_selected_quality(call: CallbackQuery) -> None:
    await call.answer()

    try:
        quality = int(call.data.split(":", 1)[1])
        if quality not in SUPPORTED_QUALITIES:
            raise ValueError("کیفیت نامعتبر است.")
        replied = call.message.reply_to_message if call.message else None
        original_text = (replied.text or replied.caption) if replied else None
        url = normalize_youtube_url(original_text or "")
    except (ValueError, AttributeError):
        if call.message:
            await call.message.answer(
                "لینک اصلی پیدا نشد. لطفاً لینک یوتیوب را دوباره ارسال کن."
            )
        return

    if call.message is None:
        return

    try:
        await call.message.edit_text(f"در حال دانلود ویدیو با کیفیت {quality}p… ⏳")
    except Exception:
        logger.debug("Could not edit the quality-selection message", exc_info=True)

    temp_root = Path("downloads") / "tmp"
    temp_root.mkdir(parents=True, exist_ok=True)

    try:
        with tempfile.TemporaryDirectory(prefix="telegram-", dir=temp_root) as tmp_dir:
            file_path = await asyncio.to_thread(download_video, url, quality, tmp_dir)
            file_size = file_path.stat().st_size
            # Telegram's hosted Bot API has a finite document upload limit.
            if file_size > 49 * 1024 * 1024:
                await call.message.answer(
                    "حجم فایل برای ارسال مستقیم توسط ربات تلگرام زیاد است.\n"
                    "یک کیفیت پایین‌تر را انتخاب کن."
                )
                return
            await call.message.answer_document(
                document=FSInputFile(file_path),
                caption=f"دانلود با کیفیت {quality}p انجام شد ✅",
            )
            try:
                await call.message.delete()
            except Exception:
                pass
    except Exception as exc:
        logger.exception("YouTube download/send failed")
        error_text = str(exc).strip().replace("\n", " ")[:350]
        await call.message.answer(
            "دانلود ناموفق بود. ممکن است ویدیو محدود شده باشد یا یوتیوب تغییر کرده باشد.\n"
            f"جزئیات: {html.quote(error_text or 'خطای نامشخص')}"
        )
