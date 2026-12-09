"""Telegram download flow with exact qualities, MP3 bitrates, and live progress."""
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

from src.downloader import (
    SUPPORTED_AUDIO_QUALITIES,
    SUPPORTED_QUALITIES,
    download_audio,
    download_video,
    estimate_audio_sizes,
    estimate_quality_sizes,
    extract_video_info,
    friendly_download_error,
    normalize_youtube_url,
)
from src.owner import get_owner_chat_id, is_owner_user, remember_owner_chat_id
from src.progress_file import ProgressFSInputFile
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


def _quality_keyboard(
    key: str,
    sizes: dict[int, str],
    audio_sizes: dict[int, str],
) -> InlineKeyboardMarkup:
    rows = []
    row = []
    for quality in sorted(sizes):
        # Only exact quality levels returned by YouTube metadata are displayed.
        label = f"{quality}p | {sizes[quality]}"
        row.append(InlineKeyboardButton(text=label[:64], callback_data=f"ytdl:v:{key}:{quality}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    audio_row = [
        InlineKeyboardButton(
            text=f"MP3 {bitrate} kbps | {audio_sizes.get(bitrate, 'نامشخص')}"[:64],
            callback_data=f"ytdl:a:{key}:{bitrate}",
        )
        for bitrate in SUPPORTED_AUDIO_QUALITIES
    ]
    rows.append(audio_row)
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
    owner_chat_id = get_owner_chat_id()
    if not owner_chat_id:
        logger.warning("Owner chat ID is not known yet; ask @TheLord_Darkness to send /start.")
        return
    try:
        await bot.send_message(owner_chat_id, text[:4000])
    except Exception:
        logger.exception("Could not notify owner")


class _ProgressDisplay:
    def __init__(self, message: Message):
        self.message = message
        self.last_percent = -1
        self.last_edit_at = 0.0
        self.label = "در حال آماده‌سازی فایل"

    @staticmethod
    def _render(label: str, percent: int) -> str:
        percent = max(0, min(100, int(percent)))
        filled = min(10, percent // 10)
        bar = "▓" * filled + "░" * (10 - filled)
        return f"<b>{html.quote(label)}</b>\n\n<code>{bar}</code>  <b>{percent}%</b>"

    async def update(self, percent: int, label: str | None = None, *, force: bool = False) -> None:
        percent = max(self.last_percent, min(100, int(percent)))
        if label:
            self.label = label
        now = time.monotonic()
        if not force and percent == self.last_percent:
            return
        # Avoid Telegram edit flood limits while retaining visible progress.
        if not force and now - self.last_edit_at < 1.0 and percent < 100:
            return
        try:
            await self.message.edit_text(self._render(self.label, percent))
            self.last_percent = percent
            self.last_edit_at = now
        except Exception:
            logger.debug("Progress message could not be edited", exc_info=True)


def _set_max_progress(state: dict, value: int) -> None:
    state["download_percent"] = max(int(state.get("download_percent", 0)), max(0, min(65, value)))


def _yt_dlp_progress_hook(loop, state: dict):
    def hook(data: dict) -> None:
        if data.get("status") != "downloading":
            return
        total = data.get("total_bytes") or data.get("total_bytes_estimate")
        downloaded = data.get("downloaded_bytes") or 0
        try:
            if total and float(total) > 0:
                percent = int(float(downloaded) / float(total) * 65)
            elif data.get("fragment_count") and data.get("fragment_index"):
                percent = int(float(data["fragment_index"]) / float(data["fragment_count"]) * 65)
            else:
                return
            loop.call_soon_threadsafe(_set_max_progress, state, percent)
        except (TypeError, ValueError, ZeroDivisionError):
            return
    return hook


async def _watch_download_progress(display: _ProgressDisplay, state: dict, task: asyncio.Task) -> None:
    while not task.done():
        await display.update(state.get("download_percent", 0), "در حال آماده‌سازی فایل برای آپلود")
        await asyncio.sleep(1.0)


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

    status = await message.answer("در حال دریافت عنوان، تصویر و کیفیت‌های واقعی ویدیو… ⏳")
    try:
        info = await asyncio.to_thread(extract_video_info, url)
        title = str(info.get("title") or "ویدیوی یوتیوب")
        description = str(info.get("description") or "")
        sizes = estimate_quality_sizes(info)
        audio_sizes = estimate_audio_sizes(info)
        key = uuid.uuid4().hex[:10]
        _pending[key] = {
            "url": url,
            "title": title,
            "description": description,
            "thumbnail": _thumbnail_url(info),
            "sizes": sizes,
            "audio_sizes": audio_sizes,
            "user_id": message.from_user.id,
            "created": time.time(),
        }
        cutoff = time.time() - 3 * 60 * 60
        for old_key in [k for k, v in _pending.items() if v.get("created", 0) < cutoff]:
            _pending.pop(old_key, None)

        if sizes:
            intro = "کیفیت‌های موجود را انتخاب کن.\nبرای دریافت صدا، یکی از دو کیفیت MP3 را بزن."
        else:
            intro = "برای این ویدیو کیفیت تصویری استاندارد قابل‌انتخاب پیدا نشد؛ می‌توانی صدای آن را دریافت کنی."
        caption = f"<b>{html.quote(title[:350])}</b>\n\n{intro}"
        keyboard = _quality_keyboard(key, sizes, audio_sizes)
        try:
            with tempfile.TemporaryDirectory(prefix="yt-thumb-") as tmp:
                thumb_path = Path(tmp) / "thumbnail.jpg"
                if await asyncio.to_thread(_download_thumbnail, _thumbnail_url(info), thumb_path):
                    await message.answer_photo(
                        photo=FSInputFile(thumb_path),
                        caption=caption,
                        reply_markup=keyboard,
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
    joined, _channel = await _is_joined(call.bot, call.from_user.id if call.from_user else 0)
    if joined:
        await call.answer("عضویت تأیید شد ✅ لینک ویدیو را دوباره ارسال کن.", show_alert=True)
    else:
        await call.answer("هنوز عضویت در کانال تأیید نشده است. اگر عضو شده‌ای، چند لحظه بعد دوباره امتحان کن.", show_alert=True)


async def _download_and_send(
    call: CallbackQuery,
    key: str,
    media_type: str,
    quality: int | None = None,
    audio_quality: int | None = None,
) -> None:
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

    joined, channel = await _is_joined(call.bot, call.from_user.id)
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

    if media_type == "video" and quality not in request.get("sizes", {}):
        await call.answer("این کیفیت در فهرست کیفیت‌های واقعی ویدیو وجود ندارد. لینک را دوباره بفرست.", show_alert=True)
        return
    if media_type == "audio" and audio_quality not in SUPPORTED_AUDIO_QUALITIES:
        await call.answer("کیفیت صدا باید 128 یا 320 باشد.", show_alert=True)
        return

    request["processing"] = True
    try:
        await call.answer("درخواست ثبت شد…")
    except Exception:
        request["processing"] = False
        logger.exception("Could not acknowledge Telegram download callback")
        return

    if is_owner_user(call.from_user):
        await asyncio.to_thread(remember_owner_chat_id, call.message.chat.id)

    # Remove the thumbnail/quality keyboard as soon as a choice is made.
    try:
        await call.message.delete()
    except Exception:
        logger.info("Could not delete preview message", exc_info=True)
        try:
            await call.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

    progress_message = await call.message.answer("در حال آماده‌سازی و آپلود فایل…\n\nپیشرفت: 0%")
    display = _ProgressDisplay(progress_message)
    state = {"download_percent": 0}
    loop = asyncio.get_running_loop()
    hook = _yt_dlp_progress_hook(loop, state)
    try:
        with tempfile.TemporaryDirectory(prefix="telegram-download-") as tmp:
            if media_type == "audio":
                download_task = asyncio.create_task(
                    asyncio.to_thread(download_audio, request["url"], tmp, audio_quality, hook)
                )
                media_quality = f"MP3 / {audio_quality} kbps"
            else:
                download_task = asyncio.create_task(
                    asyncio.to_thread(download_video, request["url"], quality, tmp, hook)
                )
                media_quality = f"{quality}p"

            watcher = asyncio.create_task(_watch_download_progress(display, state, download_task))
            try:
                file_path = await download_task
            finally:
                await watcher

            await display.update(65, "فایل آماده شد؛ در حال ثبت آرشیو و آماده‌سازی آپلود…", force=True)
            requester = call.from_user
            owner_request = is_owner_user(requester)
            requester_username = "TLP" if owner_request else (requester.username or "")
            requester_name = "TLP" if owner_request else requester.full_name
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

            if saved_path.stat().st_size > TELEGRAM_UPLOAD_LIMIT:
                await display.update(100, "فایل در GitHub ذخیره شد، اما از محدودیت ارسال تلگرام بزرگ‌تر است.", force=True)
                await _notify_owner(
                    call.bot,
                    f"⚠️ دانلود انجام شد اما ارسال تلگرامی ممکن نبود.\nعنوان: {html.quote(request['title'][:300])}\n"
                    f"کاربر: {html.quote(requester_name)}\nکیفیت: {media_quality}\nلینک: {html.quote(request['url'])}\n"
                    f"فایل: <code>{html.quote(saved_path.name)}</code>\n"
                    f"ثبت در GitHub: {'موفق' if pushed else 'ناموفق'} ({html.quote(push_detail[:500])})"
                    + ("\n\n<b>توضیحات:</b>\n" + html.quote(request.get("description", "")[:1000]) if request.get("description") else ""),
                )
                await call.message.answer("می‌توانید لینک جدید ارسال کنید.")
                try:
                    await progress_message.delete()
                except Exception:
                    pass
                _pending.pop(key, None)
                return

            await display.update(70, "در حال آپلود فایل در تلگرام…", force=True)

            async def upload_progress(raw_percent: int) -> None:
                overall = 70 + int(max(0, min(100, raw_percent)) * 0.29)
                await display.update(overall, "در حال آپلود فایل در تلگرام…")

            upload_file = ProgressFSInputFile(saved_path, upload_progress)
            title_caption = html.quote(request["title"][:420])
            if media_type == "audio":
                await call.message.answer_audio(
                    audio=upload_file,
                    caption=f"<b>{title_caption}</b>\nکیفیت صدا: {media_quality}",
                    title=request["title"][:64],
                )
            else:
                video_caption = f"<b>{title_caption}</b>\nکیفیت: {media_quality}"
                try:
                    await call.message.answer_video(
                        video=upload_file,
                        caption=video_caption,
                        supports_streaming=True,
                    )
                except Exception:
                    logger.exception("Telegram video upload failed; trying document upload")
                    # A new input-file instance reopens the saved file for fallback upload.
                    await call.message.answer_document(
                        document=ProgressFSInputFile(saved_path, upload_progress),
                        caption=video_caption,
                    )

            await display.update(100, "آپلود کامل شد ✅", force=True)
            await _notify_owner(
                call.bot,
                "📥 <b>دانلود جدید</b>\n\n"
                f"کاربر: {html.quote(requester_name)}\n"
                f"نام کاربری: {html.quote(requester_username or 'ندارد')}\n"
                f"عنوان: {html.quote(request['title'][:300])}\n"
                f"کیفیت: {media_quality}\n"
                f"لینک: {html.quote(request['url'])}\n"
                f"فایل: <code>{html.quote(saved_path.name)}</code>\n"
                f"آرشیو: {'✅ در GitHub ذخیره شد' if pushed else '⚠️ Push ناموفق: ' + html.quote(push_detail[:250])}"
                + ("\n\n<b>توضیحات ویدیو:</b>\n" + html.quote(request.get("description", "")[:1200]) if request.get("description") else ""),
            )
            if not pushed:
                await call.message.answer("فایل برای کاربر ارسال شد، اما ثبت دائمی آن در GitHub ناموفق بود.")
            try:
                await progress_message.delete()
            except Exception:
                pass
            await call.message.answer("می‌توانید لینک جدید ارسال کنید.")
            _pending.pop(key, None)
    except Exception as exc:
        request["processing"] = False
        _pending.pop(key, None)
        logger.exception("YouTube download/send failed")
        error_text = friendly_download_error(exc)
        await display.update(display.last_percent if display.last_percent >= 0 else 0, error_text, force=True)
        failed_user = call.from_user
        failed_owner = is_owner_user(failed_user)
        failed_owner_name = "TLP" if failed_owner else (failed_user.full_name if failed_user else "نامشخص")
        failed_username = "TLP" if failed_owner else ((failed_user.username or "ندارد") if failed_user else "ندارد")
        failed_quality = f"MP3 / {audio_quality} kbps" if media_type == "audio" else f"{quality}p"
        failure_notice = (
            "❌ <b>درخواست دانلود با خطا روبه‌رو شد</b>\n\n"
            f"کاربر: {html.quote(failed_owner_name)}\n"
            f"نام کاربری: {html.quote(failed_username)}\n"
            f"ویدیو: {html.quote(request.get('title', 'نامشخص')[:250])}\n"
            f"کیفیت: {failed_quality}\n"
            f"لینک: {html.quote(request.get('url', ''))}\n"
            f"جزئیات: {html.quote(error_text[:700])}"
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
    await _download_and_send(call, key, "video", quality=quality)


@rt.callback_query(F.data.startswith("ytdl:a:"))
async def download_audio_only(call: CallbackQuery) -> None:
    try:
        _, _, key, bitrate_text = call.data.split(":", 3)
        bitrate = int(bitrate_text)
    except (ValueError, IndexError, AttributeError):
        await call.answer("درخواست نامعتبر است.", show_alert=True)
        return
    await _download_and_send(call, key, "audio", audio_quality=bitrate)
