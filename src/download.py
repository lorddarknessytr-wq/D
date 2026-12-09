"""Telegram download flow: thumbnail preview, approximate sizes, video/audio choices."""
from __future__ import annotations

import asyncio
import logging
import re
import tempfile
import time
import uuid
from pathlib import Path
from urllib.request import Request, urlopen

from aiogram import F, Router, html
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from src.config import ADMIN
from src.downloader import (
    SUPPORTED_QUALITIES,
    download_audio,
    download_video,
    estimate_quality_sizes,
    extract_video_info,
    friendly_download_error,
    normalize_youtube_url,
)
from src.registration import register_private_user
from src.repository import append_main_download, load_bot_config

logger = logging.getLogger(__name__)
rt = Router()

# Pending previews are intentionally in-memory: callback buttons expire with this bot run.
_pending: dict[str, dict] = {}
TELEGRAM_UPLOAD_LIMIT = 48_000_000
YOUTUBE_LINK_RE = re.compile(r"https?://(?:www\.|m\.)?(?:youtube\.com|youtu\.be)/[^\s<>]+", re.I)


def _extract_link(text: str) -> str:
    match = YOUTUBE_LINK_RE.search(text or "")
    candidate = match.group(0).rstrip(".,!؟)]}") if match else (text or "").strip()
    return normalize_youtube_url(candidate)


def _quality_keyboard(key: str, sizes: dict[int, str]) -> InlineKeyboardMarkup:
    rows = []
    row = []
    for quality in SUPPORTED_QUALITIES:
        estimate = sizes.get(quality, "حجم نامشخص")
        short = estimate.replace("حدود ", "~")
        text = f"حداکثر {quality}p | {short}"
        row.append(InlineKeyboardButton(text=text[:64], callback_data=f"ytdl:v:{key}:{quality}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text="🎵 فقط صدای ویدیو (MP3)", callback_data=f"ytdl:a:{key}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _join_keyboard(channel: str) -> InlineKeyboardMarkup:
    handle = channel.lstrip("@")
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="عضویت در کانال", url=f"https://t.me/{handle}")],
        [InlineKeyboardButton(text="بررسی عضویت", callback_data="join:check")],
    ])


async def _is_joined(bot, user_id: int) -> tuple[bool, str | None]:
    config = load_bot_config()
    channel = config.get("forced_join_channel")
    if not channel:
        return True, None
    try:
        member = await bot.get_chat_member(chat_id=channel, user_id=user_id)
        status = getattr(member, "status", None)
        is_member = getattr(member, "is_member", False)
        return status in {"creator", "administrator", "member"} or bool(is_member), channel
    except Exception:
        logger.exception("Could not verify required channel membership: %s", channel)
        return False, channel


def _download_thumbnail(url: str, path: Path) -> bool:
    if not url:
        return False
    try:
        request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urlopen(request, timeout=20) as response, path.open("wb") as output:
            output.write(response.read(8 * 1024 * 1024))
        return path.is_file() and path.stat().st_size > 0
    except Exception:
        logger.info("Could not download YouTube thumbnail", exc_info=True)
        return False


def _thumbnail_url(info: dict) -> str:
    thumbnails = info.get("thumbnails") or []
    for item in reversed(thumbnails):
        if isinstance(item, dict) and item.get("url"):
            return item["url"]
    return str(info.get("thumbnail") or "")


async def _notify_owner(bot, text: str) -> None:
    if not ADMIN:
        return
    try:
        await bot.send_message(ADMIN, text[:4000])
    except Exception:
        logger.exception("Could not notify owner")


async def _edit_progress(message, text: str) -> None:
    try:
        if getattr(message, "photo", None):
            await message.edit_caption(text)
        else:
            await message.edit_text(text)
    except Exception:
        try:
            await message.answer(text)
        except Exception:
            pass


@rt.message(F.text)
async def receive_youtube_link(message: Message) -> None:
    if message.chat.type != "private" or not message.text or message.text.startswith("/"):
        return
    if not message.from_user:
        return
    await register_private_user(message)

    joined, channel = await _is_joined(message.bot, message.from_user.id)
    if not joined and channel:
        await message.answer(
            "برای استفاده از دانلودر، ابتدا عضو کانال زیر شو و سپس «بررسی عضویت» را بزن.\n"
            "اگر عضویت تأیید شد، لینک ویدیو را دوباره ارسال کن.",
            reply_markup=_join_keyboard(channel),
        )
        return

    try:
        url = _extract_link(message.text)
    except ValueError:
        await message.reply("لطفاً یک لینک معتبر یوتیوب ارسال کن.")
        return

    status = await message.answer("در حال دریافت عنوان، تصویر و کیفیت‌های قابل‌دسترس ویدیو… ⏳")
    try:
        info = await asyncio.to_thread(extract_video_info, url)
        title = str(info.get("title") or "ویدیوی یوتیوب")
        description = str(info.get("description") or "")
        sizes = estimate_quality_sizes(info)
        key = uuid.uuid4().hex[:10]
        _pending[key] = {
            "url": url,
            "title": title,
            "description": description,
            "thumbnail": _thumbnail_url(info),
            "sizes": sizes,
            "user_id": message.from_user.id if message.from_user else 0,
            "created": time.time(),
        }
        # Prune old previews to prevent unbounded memory growth.
        cutoff = time.time() - 3 * 60 * 60
        for old_key in [k for k, v in _pending.items() if v.get("created", 0) < cutoff]:
            _pending.pop(old_key, None)

        caption = (
            f"<b>{html.quote(title[:350])}</b>\n\n"
            "کیفیت موردنظرت را انتخاب کن. حجم‌ها تقریبی هستند؛\n"
            "یا برای دریافت فقط صدا، گزینه MP3 را بزن."
        )
        keyboard = _quality_keyboard(key, sizes)
        try:
            with tempfile.TemporaryDirectory(prefix="yt-thumb-") as tmp:
                thumb_path = Path(tmp) / "thumbnail.jpg"
                if await asyncio.to_thread(_download_thumbnail, _thumbnail_url(info), thumb_path):
                    await message.answer_photo(
                        photo=FSInputFile(thumb_path), caption=caption, reply_markup=keyboard
                    )
                else:
                    await message.answer(caption, reply_markup=keyboard)
        except Exception:
            logger.exception("Could not send preview image")
            await message.answer(caption, reply_markup=keyboard)
        try:
            await status.delete()
        except Exception:
            pass
    except Exception as exc:
        logger.exception("Could not inspect YouTube video")
        await status.edit_text(html.quote(friendly_download_error(exc)))


@rt.callback_query(F.data == "join:check")
async def check_required_join(call: CallbackQuery) -> None:
    if not call.message:
        await call.answer()
        return
    joined, channel = await _is_joined(call.bot, call.from_user.id if call.from_user else 0)
    if joined:
        await call.answer("عضویت تأیید شد ✅ لینک ویدیو را دوباره ارسال کن.", show_alert=True)
    else:
        await call.answer("هنوز عضویت در کانال تأیید نشده است. اگر عضو شده‌ای، چند لحظه بعد دوباره امتحان کن.", show_alert=True)


async def _download_and_send(call: CallbackQuery, key: str, media_type: str, quality: int | None = None) -> None:
    request = _pending.get(key)
    if not request or time.time() - request.get("created", 0) > 3 * 60 * 60:
        await call.answer("این پیش‌نمایش منقضی شده است؛ لینک را دوباره بفرست.", show_alert=True)
        return
    if not call.from_user or call.from_user.id != request.get("user_id"):
        await call.answer("این دکمه متعلق به درخواست کاربر دیگری است.", show_alert=True)
        return
    if not call.message:
        await call.answer()
        return

    joined, channel = await _is_joined(call.bot, call.from_user.id if call.from_user else 0)
    if not joined and channel:
        await call.answer("ابتدا باید عضو کانال اجباری شوی.", show_alert=True)
        await call.message.answer(
            "برای ادامه ابتدا عضو کانال شو و سپس لینک ویدیو را دوباره بفرست.",
            reply_markup=_join_keyboard(channel),
        )
        return

    if request.get("processing"):
        await call.answer("دانلود این درخواست قبلاً شروع شده است؛ لطفاً صبر کن.", show_alert=True)
        return
    request["processing"] = True
    try:
        await call.answer("دانلود شروع شد…")
    except Exception:
        request["processing"] = False
        logger.exception("Could not acknowledge Telegram download callback")
        return
    quality_text = f"{quality}p" if quality else "MP3"
    await _edit_progress(call.message, f"در حال دانلود «{html.quote(request['title'][:150])}» با کیفیت {quality_text}… ⏳")

    try:
        with tempfile.TemporaryDirectory(prefix="telegram-download-") as tmp:
            if media_type == "audio":
                file_path = await asyncio.to_thread(download_audio, request["url"], tmp)
                media_quality = "MP3 / 192kbps"
            else:
                file_path = await asyncio.to_thread(download_video, request["url"], quality, tmp)
                media_quality = f"{quality}p"

            requester = call.from_user
            is_owner = requester.id == ADMIN
            requester_username = "TLP" if is_owner else (requester.username or "")
            requester_name = "TLP" if is_owner else requester.full_name
            saved_path, record, pushed, push_detail = await asyncio.to_thread(
                append_main_download,
                file_path,
                title=request["title"],
                url=request["url"],
                requester_username=requester_username,
                requester_name=requester_name,
                quality=media_quality,
                media_type=media_type,
                description=request.get("description", ""),
            )

            if file_path.stat().st_size > TELEGRAM_UPLOAD_LIMIT:
                await call.message.answer(
                    "دانلود انجام شد و فایل در پوشه downloads مخزن ثبت شد، اما حجم آن از محدودیت ارسال مستقیم ربات تلگرام بیشتر است."
                )
                await _notify_owner(
                    call.bot,
                    f"⚠️ دانلود انجام شد اما ارسال تلگرامی ممکن نبود.\nعنوان: {html.quote(request['title'][:300])}\n"
                    f"کاربر: {html.quote(requester_name)}\nکیفیت: {media_quality}\nلینک: {html.quote(request['url'])}\n"
                    f"فایل: <code>{html.quote(saved_path.name)}</code>\n"
                    f"ثبت در GitHub: {'موفق' if pushed else 'ناموفق'} ({html.quote(push_detail[:500])})"
                    + ("\n\n<b>توضیحات:</b>\n" + html.quote(request.get("description", "")[:1000]) if request.get("description") else ""),
                )
                _pending.pop(key, None)
                return

            title_caption = html.quote(request["title"][:420])
            if media_type == "audio":
                await call.message.answer_audio(
                    audio=FSInputFile(saved_path),
                    caption=f"<b>{title_caption}</b>\nکیفیت صدا: {media_quality}",
                    title=request["title"][:64],
                )
            else:
                video_caption = f"<b>{title_caption}</b>\nکیفیت: {media_quality}"
                try:
                    await call.message.answer_video(
                        video=FSInputFile(saved_path),
                        caption=video_caption,
                        supports_streaming=True,
                    )
                except Exception:
                    logger.exception("Telegram video upload failed; trying document upload")
                    await call.message.answer_document(
                        document=FSInputFile(saved_path), caption=video_caption
                    )

            await _edit_progress(call.message, f"✅ دانلود و ارسال «{html.quote(request['title'][:150])}» با کیفیت {media_quality} انجام شد.")
            archive_status = "✅ در GitHub ذخیره شد" if pushed else f"⚠️ Push به GitHub ناموفق بود: {push_detail[:250]}"
            notify = (
                "📥 <b>دانلود جدید</b>\n\n"
                f"کاربر: {html.quote(requester_name)}\n"
                f"نام کاربری: {html.quote(requester_username or 'ندارد')}\n"
                f"عنوان: {html.quote(request['title'][:300])}\n"
                f"کیفیت: {media_quality}\n"
                f"لینک: {html.quote(request['url'])}\n"
                f"فایل: <code>{html.quote(saved_path.name)}</code>\n"
                f"آرشیو: {html.quote(archive_status)}"
            )
            if request.get("description"):
                notify += "\n\n<b>توضیحات ویدیو:</b>\n" + html.quote(request["description"][:1200])
            await _notify_owner(call.bot, notify)
            if not pushed:
                await call.message.answer("ویدیو ارسال شد، ولی ثبت دائمی آن در GitHub ناموفق بود. مدیر ربات مطلع شد.")
            _pending.pop(key, None)
    except Exception as exc:
        request["processing"] = False
        logger.exception("YouTube download/send failed")
        await call.message.answer(html.quote(friendly_download_error(exc)))
        failed_user = call.from_user
        failed_owner_name = "TLP" if failed_user and failed_user.id == ADMIN else (failed_user.full_name if failed_user else "نامشخص")
        failed_username = "TLP" if failed_user and failed_user.id == ADMIN else ((failed_user.username or "ندارد") if failed_user else "ندارد")
        failed_quality = "MP3 / 192kbps" if media_type == "audio" else f"{quality}p"
        failure_notice = (
            "❌ <b>درخواست دانلود با خطا روبه‌رو شد</b>\n\n"
            f"کاربر: {html.quote(failed_owner_name)}\n"
            f"نام کاربری: {html.quote(failed_username)}\n"
            f"ویدیو: {html.quote(request.get('title', 'نامشخص')[:250])}\n"
            f"کیفیت: {failed_quality}\n"
            f"لینک: {html.quote(request.get('url', ''))}\n"
            f"جزئیات: {html.quote(friendly_download_error(exc)[:700])}"
        )
        if request.get("description"):
            failure_notice += "\n\n<b>توضیحات ویدیو:</b>\n" + html.quote(request["description"][:900])
        await _notify_owner(call.bot, failure_notice)


@rt.callback_query(F.data.startswith("ytdl:v:"))
async def download_selected_quality(call: CallbackQuery) -> None:
    try:
        _, _, key, quality_text = call.data.split(":", 3)
        quality = int(quality_text)
        if quality not in SUPPORTED_QUALITIES:
            raise ValueError
    except (ValueError, AttributeError):
        await call.answer("کیفیت نامعتبر است.", show_alert=True)
        return
    await _download_and_send(call, key, "video", quality)


@rt.callback_query(F.data.startswith("ytdl:a:"))
async def download_audio_only(call: CallbackQuery) -> None:
    try:
        key = call.data.split(":", 2)[2]
    except (ValueError, IndexError):
        await call.answer("درخواست نامعتبر است.", show_alert=True)
        return
    await _download_and_send(call, key, "audio")
