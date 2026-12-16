"""Telegram download flow with exact qualities, MP3 bitrates, and live progress."""
from __future__ import annotations

import asyncio
import logging
import re
import tempfile
import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import jdatetime
from pathlib import Path
from urllib.request import Request, urlopen

from aiogram import F, Router, html
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from src.downloader import (
    SUPPORTED_AUDIO_QUALITIES,
    download_audio,
    download_video,
    estimate_audio_sizes,
    estimate_quality_sizes,
    extract_video_info,
    friendly_download_error,
    normalize_youtube_url,
)
from src.thumbnail import download_youtube_thumbnail
from src.owner import get_owner_chat_id, is_owner_user, remember_owner_chat_id
from src.progress_file import ProgressFSInputFile
from src.registration import register_private_user
import src.keyboards as kb
from src.repository import (
    append_main_download, load_bot_config, download_counts, save_bot_config,
    test_all_file_connection, record_platform_membership, cache_platform_video,
)
from src.db import Database
from src.youtube_channels import poll_channels_once, resolve_channel
from src.callbacks import answer_callback_once
from src.rubino_pipeline import enqueue_manual_telegram_video

logger = logging.getLogger(__name__)
rt = Router()
db = Database()


class BroadcastState(StatesGroup):
    text = State()
    photo = State()
    link = State()
    confirmation = State()


class SupportState(StatesGroup):
    waiting_content = State()
    confirmation = State()

# Pending previews are intentionally in-memory: callback buttons expire with this bot run.
_pending: dict[str, dict] = {}
_SUPPORT_SEND_LOCK = asyncio.Lock()
TELEGRAM_UPLOAD_LIMIT = 48_000_000
TELEGRAM_DOWNLOAD_LIMIT = 20_000_000  # Telegram Bot API getFile limit
_pending_rubino_manual: dict[str, dict] = {}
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
    for quality in sorted(sizes, reverse=True):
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
    channels = config.get("forced_join_channels") or {}
    channel = channels.get("telegram") or config.get("forced_join_channel")
    if not channel:
        return True, None
    try:
        member = await bot.get_chat_member(chat_id=channel, user_id=user_id)
        status = getattr(member, "status", None)
        is_member = getattr(member, "is_member", False)
        joined = status in {"creator", "administrator", "member"} or bool(is_member)
        await asyncio.to_thread(record_platform_membership, "telegram", user_id, joined, channel)
        return joined, channel
    except Exception:
        await asyncio.to_thread(record_platform_membership, "telegram", user_id, False, channel)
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


async def _notify_owner(bot, message: str) -> None:
    """PM only for new videos/errors; all other events go to the log group."""
    from src.log_router import route

    async def _send(text: str) -> None:
        await _notify_owner_raw(bot, text)

    await route(bot, str(message), _send)


async def _notify_owner_raw(bot, text: str) -> None:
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
        await asyncio.to_thread(cache_platform_video, "telegram", url, info, sizes)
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
            intro = (
                f"کیفیت‌های واقعی قابل دانلود: {len(sizes)} مورد\n"
                "یکی از رزولوشن‌های موجود را انتخاب کن. برای دریافت صدا، MP3 را بزن."
            )
        else:
            intro = "برای این ویدیو کیفیت تصویری استاندارد قابل‌انتخاب پیدا نشد؛ می‌توانی صدای آن را دریافت کنی."
        caption = f"<b>{html.quote(title[:350])}</b>\n\n{intro}"
        keyboard = _quality_keyboard(key, sizes, audio_sizes)
        try:
            with tempfile.TemporaryDirectory(prefix="yt-thumb-") as tmp:
                thumb_path = Path(tmp) / "thumbnail.jpg"
                if await asyncio.to_thread(download_youtube_thumbnail, info, thumb_path):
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
        error_text = friendly_download_error(exc)
        try:
            with tempfile.TemporaryDirectory(prefix="yt-thumb-fallback-") as tmp:
                thumb_path = Path(tmp) / "thumbnail.jpg"
                if await asyncio.to_thread(download_youtube_thumbnail, url, thumb_path):
                    try:
                        await status.delete()
                    except Exception:
                        pass
                    await message.answer_photo(
                        photo=FSInputFile(thumb_path),
                        caption=html.quote(error_text),
                    )
                    return
        except Exception:
            logger.exception("Could not retrieve fallback YouTube thumbnail after metadata failure")
        await status.edit_text(html.quote(error_text))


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
                platform="telegram",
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
                if saved_path.suffix.casefold() == ".mp4":
                    try:
                        await call.message.answer_video(
                            video=upload_file,
                            caption=video_caption,
                            supports_streaming=True,
                        )
                    except Exception:
                        logger.exception("Telegram MP4 video upload failed; retrying as document")
                        await call.message.answer_document(
                            document=ProgressFSInputFile(saved_path, upload_progress),
                            caption=video_caption,
                        )
                else:
                    logger.info("Sending native %s media as a Telegram document", saved_path.suffix)
                    await call.message.answer_document(document=upload_file, caption=video_caption)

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
        if quality < 90 or quality > 4320:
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


# Owner/admin routes consolidated from former src/admin.py
"""Owner-only commands for help, status, forced join, and YouTube channel watchers."""





def _is_owner(message: Message) -> bool:
    return bool(message.from_user and message.chat.type == "private" and is_owner_user(message.from_user))


async def _remember_owner(message: Message) -> None:
    if message.chat.type == "private" and message.from_user and is_owner_user(message.from_user):
        await asyncio.to_thread(remember_owner_chat_id, message.chat.id)


def _persian_digits(value: str) -> str:
    return value.translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def _jalali_now() -> str:
    now = datetime.now(ZoneInfo("Asia/Tehran"))
    jalali = jdatetime.datetime.fromgregorian(datetime=now.replace(tzinfo=None))
    return _persian_digits(jalali.strftime("%Y/%m/%d - %H:%M"))


@rt.message(Command("TLPhelp"))
@rt.message(Command("tlphelp"))
async def tlp_help(message: Message) -> None:
    if not _is_owner(message):
        return
    await _remember_owner(message)
    text = (
        "<b>راهنمای اختصاصی مالک ربات TLP</b>\n\n"
        "<b>شروع و استفاده عمومی</b>\n"
        "/start — شروع ربات و ثبت کاربر\n"
        "ارسال لینک یوتیوب — نمایش تصویر، عنوان و تمام رزولوشن‌های واقعی موجود\n"
        "فوروارد یا ارسال ویدیو به پیوی ربات — پیش‌نمایش و دکمه تأیید ارسال به صف روبینو (فقط مالک؛ تا ۲۰ مگابایت)\n"
        "ارتباط با پشتیبانی — ارسال متن، تصویر یا ویدیو برای بررسی مالک\n"
        "راهنما — توضیح روش دانلود برای کاربران\n"
        "دریافت MP3 — انتخاب کیفیت 128 یا 320 کیلوبیت\n"
        "/cancel — لغو درخواست پشتیبانی یا عملیات جاری\n\n"
        "<b>مدیریت و آمار</b>\n"
        "/status — تعداد کاربران، کل ویدیوها (شامل آرشیو کانال‌ها)، فایل‌های صوتی و ساعت شمسی\n"
        "/TLPhelp — نمایش همین راهنما (فقط مالک)\n"
        "/sender — ساخت و ارسال پیام همگانی\n"
        "/cancel — لغو عملیات جاری ارسال همگانی\n\n"
        "<b>عضویت اجباری</b>\n"
        "/setjoin @Channel — فعال‌کردن عضویت اجباری در کانال عمومی\n"
        "/unsetjoin — غیرفعال‌کردن عضویت اجباری\n"
        "/joinstatus — نمایش کانال عضویت اجباری\n\n"
        "<b>دنبال‌کردن کانال‌های یوتیوب</b>\n"
        "/addchannel @Handle slug — افزودن کانال و انتخاب نام پوشه آرشیو\n"
        "نمونه: <code>/addchannel @Barbari barbari</code>\n"
        "/channels — نمایش کانال‌های ثبت‌شده\n"
        "/delchannel slug — حذف کانال از فهرست بررسی\n"
        "/checkchannels — بررسی فوری کانال‌ها\n"
        "/testallfile — ساخت فایل آزمایشی و تست دسترسی خواندن/نوشتن مخزن All-file\n\n"
        "پایش کانال‌ها هر ۵ دقیقه انجام می‌شود؛ فقط ویدیوهای جدید بعد از نقطه شروع ثبت‌شده بررسی و آرشیو می‌شوند."
    )
    await message.answer(text)


@rt.message(Command("status"))
async def status_command(message: Message) -> None:
    if not _is_owner(message):
        return
    await _remember_owner(message)
    videos, audios = download_counts()
    config = load_bot_config()
    videos += int(config.get("channel_archived_count", 0))
    await message.answer(
        "<b>وضعیت ربات TLP</b>\n\n"
        f"👥 تعداد کاربران خصوصی ثبت‌شده: <b>{db.count_users()}</b>\n"
        f"🎬 تعداد ویدیوهای دانلودشده: <b>{videos}</b>\n"
        f"🎵 تعداد فایل‌های صوتی دانلودشده: <b>{audios}</b>\n"
        f"📺 کانال‌های تحت‌نظر: <b>{len(config.get('channels', []))}</b>\n"
        f"🔒 عضویت اجباری: <b>{html.quote(config.get('forced_join_channel') or 'غیرفعال')}</b>\n\n"
        f"🕒 تاریخ و ساعت شمسی: <code>{_jalali_now()}</code>"
    )


@rt.message(Command("setjoin"))
async def set_join(message: Message) -> None:
    if not _is_owner(message):
        return
    await _remember_owner(message)
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", parts[1].strip()):
        await message.answer("فرمت صحیح: <code>/setjoin @ChannelUsername</code>\nفقط کانال عمومی با نام کاربری قابل استفاده است.")
        return
    channel = parts[1].strip()
    try:
        chat = await message.bot.get_chat(channel)
        # A bot must be an administrator in the channel to reliably check membership.
        bot_member = await message.bot.get_chat_member(chat.id, message.bot.id)
        if getattr(bot_member, "status", None) not in {"creator", "administrator"}:
            await message.answer("ابتدا ربات را در کانال ادمین کن و سپس دوباره دستور را اجرا کن.")
            return
    except Exception as exc:
        await message.answer(
            "کانال پیدا نشد یا ربات دسترسی لازم را ندارد. ربات را ادمین کانال کن و مطمئن شو نام کاربری عمومی درست است.\n"
            f"جزئیات: {html.quote(str(exc)[:300])}"
        )
        return
    config = load_bot_config()
    config.setdefault("forced_join_channels", {})["telegram"] = channel
    config["forced_join_channel"] = channel  # backward compatibility with earlier versions
    ok, detail = await asyncio.to_thread(save_bot_config, config)
    await message.answer(
        f"عضویت اجباری روی {html.quote(channel)} فعال شد.\n"
        f"ذخیره تنظیمات در GitHub: {'موفق' if ok else 'ناموفق'}\n{html.quote(detail[:400])}"
    )


@rt.message(Command("unsetjoin"))
async def unset_join(message: Message) -> None:
    if not _is_owner(message):
        return
    await _remember_owner(message)
    config = load_bot_config()
    config.setdefault("forced_join_channels", {}).pop("telegram", None)
    config["forced_join_channel"] = None
    ok, detail = await asyncio.to_thread(save_bot_config, config)
    await message.answer(
        f"عضویت اجباری غیرفعال شد.\nذخیره در GitHub: {'موفق' if ok else 'ناموفق'}\n{html.quote(detail[:400])}"
    )


@rt.message(Command("joinstatus"))
async def join_status(message: Message) -> None:
    if not _is_owner(message):
        return
    await _remember_owner(message)
    config = load_bot_config()
    channel = (config.get("forced_join_channels") or {}).get("telegram") or config.get("forced_join_channel")
    await message.answer(f"کانال عضویت اجباری: <b>{html.quote(channel or 'تنظیم نشده')}</b>")


@rt.message(Command("addchannel"))
async def add_channel(message: Message) -> None:
    if not _is_owner(message):
        return
    await _remember_owner(message)
    import os
    if not os.getenv("ALL_FILE_TOKEN") or not os.getenv("ALL_FILE_REPO"):
        await message.answer("ابتدا Secretهای ALL_FILE_TOKEN و ALL_FILE_REPO را در GitHub تنظیم کن و اجرای ربات را دوباره شروع کن.")
        return
    parts = (message.text or "").split()
    if len(parts) not in {2, 3}:
        await message.answer("فرمت: <code>/addchannel @Handle slug</code>\nنمونه: <code>/addchannel @Barbari barbari</code>")
        return
    reference = parts[1]
    slug = parts[2].lower() if len(parts) == 3 else reference.lstrip("@").lower()
    if not re.fullmatch(r"[a-z0-9_-]{1,48}", slug):
        await message.answer("نام پوشه باید انگلیسی کوچک و شامل حروف، عدد، _ یا - باشد.")
        return
    await message.answer("در حال شناسایی کانال و ثبت آخرین ویدیوی فعلی به‌عنوان نقطه شروع…")
    try:
        resolved = await asyncio.to_thread(resolve_channel, reference)
        config = load_bot_config()
        if any(item.get("slug") == slug for item in config.get("channels", [])):
            await message.answer("این نام پوشه قبلاً ثبت شده است. ابتدا با /delchannel حذفش کن.")
            return
        handle = reference if reference.startswith("@") else reference
        config["channels"].append({
            "slug": slug,
            "handle": handle,
            "channel_id": resolved["channel_id"],
            "title": resolved["title"],
            "last_video_id": resolved["last_video_id"],
            "watch_baseline_version": 3,
            "watch_started_at": datetime.now(ZoneInfo("Asia/Tehran")).isoformat(timespec="seconds"),
        })
        ok, detail = await asyncio.to_thread(save_bot_config, config)
        await message.answer(
            "✅ کانال ثبت شد.\n\n"
            f"نام پوشه در All-file: <code>{html.quote(slug)}</code>\n"
            f"کانال: {html.quote(handle)}\n"
            f"نام کانال: {html.quote(str(resolved['title']))}\n"
            "از این لحظه فقط ویدیوهای جدید بررسی می‌شوند؛ ویدیوی فعلی برای جلوگیری از دانلود تاریخچه، دانلود نخواهد شد.\n"
            f"ذخیره تنظیمات: {'موفق' if ok else 'ناموفق'}\n{html.quote(detail[:400])}"
        )
    except Exception as exc:
        logger.exception("Could not register YouTube channel")
        await message.answer(f"ثبت کانال ناموفق بود:\n{html.quote(str(exc)[:900])}")


@rt.message(Command("channels"))
async def list_channels(message: Message) -> None:
    if not _is_owner(message):
        return
    await _remember_owner(message)
    channels = load_bot_config().get("channels", [])
    if not channels:
        await message.answer("هنوز کانال یوتیوبی برای بررسی ثبت نشده است.")
        return
    lines = ["<b>کانال‌های تحت‌نظر</b>"]
    for item in channels:
        lines.append(
            f"• {html.quote(item.get('handle', ''))} → پوشه <code>{html.quote(item.get('slug', ''))}</code>\n"
            f"  آخرین شناسه ثبت‌شده: <code>{html.quote(item.get('last_video_id', ''))}</code>"
        )
    await message.answer("\n\n".join(lines))


@rt.message(Command("delchannel"))
async def delete_channel(message: Message) -> None:
    if not _is_owner(message):
        return
    await _remember_owner(message)
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("فرمت: <code>/delchannel barbari</code>")
        return
    slug = parts[1].strip().lower()
    config = load_bot_config()
    before = len(config.get("channels", []))
    config["channels"] = [item for item in config.get("channels", []) if item.get("slug") != slug]
    if len(config["channels"]) == before:
        await message.answer("کانالی با این نام پوشه پیدا نشد.")
        return
    ok, detail = await asyncio.to_thread(save_bot_config, config)
    await message.answer(f"کانال {html.quote(slug)} از فهرست بررسی حذف شد.\nذخیره GitHub: {'موفق' if ok else 'ناموفق'}\n{html.quote(detail[:350])}")


@rt.message(Command("checkchannels"))
async def check_channels_now(message: Message) -> None:
    if not _is_owner(message):
        return
    await _remember_owner(message)
    await message.answer("بررسی فوری کانال‌های ثبت‌شده شروع شد. نتیجه هر ویدیوی جدید به همین پیوی ارسال می‌شود.")
    await poll_channels_once(message.bot)
    await message.answer("بررسی فوری تمام شد.")

@rt.message(CommandStart())
async def command_start_handler(message: Message) -> None:
    if message.chat.type != "private" or message.from_user is None:
        return
    await register_private_user(message)
    name = html.quote(message.from_user.full_name)
    await message.answer(
        f"سلام <b>{name}</b>! 👋\n\n"
        "لینک ویدیوی یوتیوب را بفرست تا تصویر و اطلاعات آن نمایش داده شود؛ سپس کیفیت ویدیو یا دریافت فقط صدا را انتخاب کن.",
        reply_markup=kb.main,
    )


@rt.message(F.text.casefold() == "راهنما")
async def help_handler(message: Message) -> None:
    if message.chat.type != "private":
        return
    await message.answer(
        "لینک ویدیوی یوتیوب را ارسال کن.\n"
        "ابتدا تصویر، عنوان و حجم هر کیفیت واقعی یوتیوب نمایش داده می‌شود.\n"
        "مالک ربات می‌تواند ویدیو را هم به همین پیوی فوروارد کند و با تأیید، به صف روبینو بفرستد.\n"
        "فقط کیفیت‌های واقعاً موجود نمایش داده می‌شوند. برای صدا نیز MP3 با کیفیت 128 یا 320 کیلوبیت قابل انتخاب است."
    )


@rt.message(Command("sender"))
async def start_broadcast(message: Message, state: FSMContext):
    if not message.from_user or message.chat.type != "private" or not is_owner_user(message.from_user):
        await message.reply("این دستور فقط برای مدیر ربات فعال است.")
        return
    await state.clear()
    await state.set_state(BroadcastState.text)
    await message.reply("متن پیام همگانی را ارسال کن:")


@rt.message(Command("cancel"))
@rt.message(F.text.casefold() == "لغو")
async def cancel_handler(message: Message, state: FSMContext) -> None:
    if await state.get_state() is None:
        return
    await state.clear()
    await message.answer("عملیات لغو شد.", reply_markup=kb.main)


@rt.message(F.text.casefold() == "ارتباط با پشتیبانی")
async def start_support_request(message: Message, state: FSMContext) -> None:
    if message.chat.type != "private":
        return
    await state.clear()
    await state.set_state(SupportState.waiting_content)
    await message.answer(
        "پیام، تصویر یا ویدیوی موردنظرت را برای ارسال به پشتیبانی بفرست.\n"
        "برای لغو، /cancel را ارسال کن."
    )


@rt.message(SupportState.waiting_content)
async def receive_support_content(message: Message, state: FSMContext) -> None:
    if message.chat.type != "private":
        return
    if message.text and message.text.strip().casefold() == "/cancel":
        await state.clear()
        await message.answer("درخواست ارتباط با پشتیبانی لغو شد.", reply_markup=kb.main)
        return
    supported = bool(message.text and message.text.strip() and not message.text.strip().startswith("/")) or bool(message.photo) or bool(message.video)
    if not supported:
        await message.answer("فقط متن، تصویر یا ویدیو قابل ارسال است. برای لغو /cancel را بفرست.")
        return
    await state.update_data(support_message_id=message.message_id)
    await state.set_state(SupportState.confirmation)
    await message.answer(
        "محتوای شما آماده ارسال برای پشتیبانی است. ارسال شود؟",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="ارسال برای بررسی", callback_data="support:send")],
            [InlineKeyboardButton(text="انصراف", callback_data="support:cancel")],
        ]),
    )


@rt.callback_query(SupportState.confirmation, F.data == "support:send")
async def confirm_support_request(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer("درخواست معتبر نیست.", show_alert=True)
        return
    async with _SUPPORT_SEND_LOCK:
        data = await state.get_data()
        source_message_id = data.get("support_message_id")
        owner_chat_id = get_owner_chat_id()
        if not owner_chat_id:
            await callback.answer("ابتدا مالک باید یک‌بار /start را در پیوی ربات بفرستد.", show_alert=True)
            return
        if not source_message_id:
            await callback.answer("این درخواست قبلاً ارسال یا لغو شده است.", show_alert=True)
            await state.clear()
            return
        user = callback.from_user
        header = (
            "📩 <b>درخواست جدید پشتیبانی تلگرام</b>\n\n"
            f"نام: {html.quote(user.full_name)}\n"
            f"شناسه: <code>{user.id}</code>\n"
            f"نام کاربری: @{html.quote(user.username or 'ندارد')}"
        )
        try:
            await callback.bot.copy_message(
                chat_id=owner_chat_id,
                from_chat_id=callback.message.chat.id,
                message_id=int(source_message_id),
            )
            # The branded metadata follows the copied content as its footer.
            await callback.bot.send_message(owner_chat_id, header)
        except Exception:
            logger.exception("Telegram support request forwarding failed")
            await callback.answer("ارسال انجام نشد؛ لطفاً دوباره تلاش کن.", show_alert=True)
            return
        await state.clear()
        await callback.answer("برای پشتیبانی ارسال شد.")
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            logger.debug("Could not remove Telegram support confirmation keyboard", exc_info=True)
        await callback.message.answer("✅ درخواستت برای پشتیبانی ارسال شد. می‌توانی پیام جدیدی بفرستی.", reply_markup=kb.main)


@rt.callback_query(SupportState.confirmation, F.data == "support:cancel")
async def cancel_support_request(callback: CallbackQuery, state: FSMContext) -> None:
    async with _SUPPORT_SEND_LOCK:
        await state.clear()
        await callback.answer("درخواست لغو شد.")
        if callback.message:
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except Exception:
                logger.debug("Could not remove Telegram support keyboard", exc_info=True)
            await callback.message.answer("درخواست پشتیبانی لغو شد.", reply_markup=kb.main)


@rt.message(Command("testallfile"))
async def test_all_file_command(message: Message) -> None:
    if not message.from_user or message.chat.type != "private" or not is_owner_user(message.from_user):
        await message.answer("این دستور فقط برای مالک ربات فعال است.")
        return
    await asyncio.to_thread(remember_owner_chat_id, message.chat.id)
    status = await message.answer("در حال اتصال به مخزن All-file، ساخت فایل آزمایشی و بررسی Push…")
    try:
        ok, detail = await asyncio.to_thread(test_all_file_connection)
    except Exception as exc:
        logger.exception("All-file connection test failed")
        ok, detail = False, f"خطای پیش‌بینی‌نشده: {str(exc)[:500]}"
    prefix = "✅ آزمایش کامل شد." if ok else "❌ آزمایش مخزن ناموفق بود."
    await status.edit_text(f"{prefix}\n\n{html.quote(detail)}")


@rt.message(BroadcastState.text)
async def process_broadcast_text(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_owner_user(message.from_user):
        await state.clear()
        return
    clean_text = (message.text or "").strip()
    if not clean_text or clean_text.startswith("/"):
        await message.answer("لطفاً متن پیام را به‌صورت متنی ارسال کن؛ برای لغو /cancel را بفرست.")
        return
    await state.update_data(text=clean_text)
    await state.set_state(BroadcastState.photo)
    await message.answer("حالا عکس پیام را ارسال کن. برای رد کردن عکس، «بدون عکس» را بفرست.")


@rt.message(BroadcastState.photo)
async def process_broadcast_photo(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_owner_user(message.from_user):
        await state.clear()
        return
    if message.photo:
        await state.update_data(photo=message.photo[-1].file_id)
    elif message.text and message.text.strip() == "بدون عکس":
        await state.update_data(photo=None)
    else:
        await message.answer("یک عکس بفرست یا برای رد کردن این مرحله «بدون عکس» را ارسال کن.")
        return
    await state.set_state(BroadcastState.link)
    await message.answer("لینک دکمه را بفرست؛ اگر لینک نمی‌خواهی «بدون لینک» را ارسال کن.")


@rt.message(BroadcastState.link)
async def process_broadcast_link(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_owner_user(message.from_user):
        await state.clear()
        return
    link = (message.text or "").strip()
    if link == "بدون لینک":
        link = ""
    elif link and not link.startswith(("https://", "http://")):
        await message.answer("لینک باید با https:// یا http:// شروع شود، یا «بدون لینک» را بفرست.")
        return
    await state.update_data(link=link or None)
    await state.set_state(BroadcastState.confirmation)
    data = await state.get_data()
    text_preview = html.quote((data.get("text", "")[:3000]))
    link_preview = html.quote(data.get("link") or "ندارد")
    photo_preview = "دارد" if data.get("photo") else "ندارد"
    await message.answer(
        f"<b>پیش‌نمایش پیام همگانی</b>\n\n<b>متن:</b>\n{text_preview}\n\n"
        f"<b>لینک:</b> {link_preview}\n<b>عکس:</b> {photo_preview}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="تأیید و ارسال", callback_data="broadcast:yes")],
            [InlineKeyboardButton(text="لغو", callback_data="broadcast:no")],
        ]),
    )


@rt.callback_query(BroadcastState.confirmation, F.data == "broadcast:yes")
async def process_send_broadcast(callback_query: CallbackQuery, state: FSMContext):
    if not callback_query.from_user or not is_owner_user(callback_query.from_user):
        await callback_query.answer("دسترسی ندارید.", show_alert=True)
        return
    data = await state.get_data()
    text_value = data.get("text", "")
    photo = data.get("photo")
    link = data.get("link")
    markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="باز کردن لینک", url=link)]]) if link else None
    await callback_query.answer("ارسال همگانی شروع شد.")
    sent = failed = 0
    for user_id in db.get_all_users():
        try:
            if photo:
                await callback_query.bot.send_photo(user_id, photo=photo)
            chunks = [text_value[index:index + 4000] for index in range(0, len(text_value), 4000)]
            if not chunks and markup:
                chunks = ["برای مشاهده لینک روی دکمه زیر بزنید."]
            for index, chunk in enumerate(chunks):
                await callback_query.bot.send_message(
                    user_id, text=chunk,
                    reply_markup=markup if index == len(chunks) - 1 else None,
                    parse_mode=None,
                )
            sent += 1
        except Exception:
            failed += 1
            logger.exception("Broadcast failed for user_id=%s", user_id)
    if callback_query.message:
        await callback_query.message.answer(f"ارسال همگانی تمام شد.\nموفق: {sent}\nناموفق: {failed}")
    await state.clear()


@rt.callback_query(BroadcastState.confirmation, F.data == "broadcast:no")
async def process_cancel_broadcast(callback_query: CallbackQuery, state: FSMContext):
    if not callback_query.from_user or not is_owner_user(callback_query.from_user):
        await callback_query.answer("دسترسی ندارید.", show_alert=True)
        return
    await callback_query.answer("لغو شد.")
    if callback_query.message:
        await callback_query.message.answer("ارسال همگانی لغو شد.")
    await state.clear()


# Manual Rubino upload from the owner's Telegram private chat. This is placed
# after the Support FSM handlers so support videos continue to follow support flow.
def _manual_video_source(message: Message) -> dict | None:
    media = getattr(message, "video", None) or getattr(message, "video_note", None)
    if media is not None:
        return {
            "file_id": str(getattr(media, "file_id", "") or ""),
            "file_unique_id": str(getattr(media, "file_unique_id", "") or ""),
            "file_size": int(getattr(media, "file_size", 0) or 0),
            "file_name": str(getattr(media, "file_name", "") or "video.mp4"),
            "mime_type": str(getattr(media, "mime_type", "") or "video/mp4"),
            "width": int(getattr(media, "width", 0) or 0),
            "height": int(getattr(media, "height", 0) or 0),
            "duration": int(getattr(media, "duration", 0) or 0),
        }
    document = getattr(message, "document", None)
    if document is not None:
        name = str(getattr(document, "file_name", "") or "video.mp4")
        mime = str(getattr(document, "mime_type", "") or "").casefold()
        extension = Path(name).suffix.casefold()
        allowed = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".flv"}
        # Documents are accepted only when their real extension is supported
        # by the prepared-file bridge; never relabel an unknown container as MP4.
        if extension not in allowed:
            return None
        return {
            "file_id": str(getattr(document, "file_id", "") or ""),
            "file_unique_id": str(getattr(document, "file_unique_id", "") or ""),
            "file_size": int(getattr(document, "file_size", 0) or 0),
            "file_name": name,
            "mime_type": mime or "application/octet-stream",
            "width": 0,
            "height": 0,
            "duration": 0,
        }
    return None


@rt.message(F.video | F.video_note | F.document)
async def receive_manual_rubino_video(message: Message) -> None:
    if message.chat.type != "private" or not message.from_user or not is_owner_user(message.from_user):
        return
    await asyncio.to_thread(remember_owner_chat_id, message.chat.id)
    media = _manual_video_source(message)
    if not media or not media.get("file_id"):
        if message.document:
            await message.answer("فرمت سند پشتیبانی نمی‌شود. ویدیو را به‌شکل MP4، MKV، AVI، MOV، WEBM یا FLV بفرست.")
        return
    size = int(media.get("file_size") or 0)
    if size > TELEGRAM_DOWNLOAD_LIMIT:
        await message.answer(
            "❌ فایل از محدودیت دانلود Telegram Bot API بزرگ‌تر است.\n"
            "برای ارسال دستی، ویدیو باید حداکثر ۲۰ مگابایت باشد. لینک یوتیوب را می‌توانی جداگانه بفرستی."
        )
        return
    if size and size < 5_000:
        await message.answer("فایل ویدیویی خیلی کوچک یا ناقص است؛ یک ویدیوی معتبر بفرست.")
        return
    raw_caption = (message.caption or "").strip()
    first_line = next((line.strip() for line in raw_caption.splitlines() if line.strip()), "")
    file_stem = Path(media.get("file_name") or "video.mp4").stem.strip()
    title = first_line or file_stem or "ویدیوی دستی تلگرام"
    key = uuid.uuid4().hex[:10]
    _pending_rubino_manual[key] = {
        **media,
        "title": title[:300],
        "caption": raw_caption[:4000],
        "user_id": message.from_user.id,
        "created": time.time(),
        "processing": False,
    }
    cutoff = time.time() - 60 * 60
    for old_key in [k for k, value in _pending_rubino_manual.items() if value.get("created", 0) < cutoff]:
        _pending_rubino_manual.pop(old_key, None)
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ تأیید و ارسال به روبینو", callback_data=f"rubino:manual:send:{key}")],
        [InlineKeyboardButton(text="لغو", callback_data=f"rubino:manual:cancel:{key}")],
    ])
    await message.answer(
        "<b>ویدیوی دستی دریافت شد</b>\n\n"
        f"عنوان: {html.quote(title[:250])}\n"
        f"حجم: {size / (1024 * 1024):.2f} MB\n"
        f"مشخصات اولیه: {int(media.get('width') or 0)}×{int(media.get('height') or 0)}\n\n"
        "با تأیید، فایل در GitHub آرشیو می‌شود و سپس به صف انتشار حساب فعال روبینو می‌رود."
        , reply_markup=keyboard
    )


@rt.callback_query(F.data.startswith("rubino:manual:"))
async def confirm_manual_rubino_video(call: CallbackQuery) -> None:
    if not call.from_user or not is_owner_user(call.from_user) or not call.message or call.message.chat.type != "private":
        await answer_callback_once(call, "دسترسی غیرمجاز است.", show_alert=True)
        return
    parts = str(call.data or "").split(":")
    if len(parts) != 4:
        await answer_callback_once(call, "درخواست نامعتبر است.", show_alert=True)
        return
    action, key = parts[2], parts[3]
    pending = _pending_rubino_manual.get(key)
    if not pending or time.time() - pending.get("created", 0) > 60 * 60:
        _pending_rubino_manual.pop(key, None)
        await answer_callback_once(call, "این پیش‌نمایش منقضی شده است؛ ویدیو را دوباره بفرست.", show_alert=True)
        return
    if int(pending.get("user_id") or 0) != int(call.from_user.id):
        await answer_callback_once(call, "این دکمه متعلق به درخواست دیگری است.", show_alert=True)
        return
    if action == "cancel":
        _pending_rubino_manual.pop(key, None)
        await answer_callback_once(call, "لغو شد.")
        try:
            await call.message.edit_text("ارسال دستی ویدیو لغو شد.", reply_markup=None)
        except Exception:
            await call.message.answer("ارسال دستی ویدیو لغو شد.")
        return
    if action != "send":
        await answer_callback_once(call, "عملیات ناشناخته است.", show_alert=True)
        return
    if pending.get("processing"):
        await answer_callback_once(call, "این ویدیو در حال آماده‌سازی است؛ کمی صبر کن.", show_alert=True)
        return
    pending["processing"] = True
    await answer_callback_once(call, "آماده‌سازی فایل و ثبت در GitHub آغاز شد…")
    status = call.message
    try:
        await status.edit_text("در حال دریافت فایل از تلگرام و بررسی ویدیو…", reply_markup=None)
    except Exception:
        pass
    try:
        with tempfile.TemporaryDirectory(prefix="telegram-rubino-manual-") as temp_dir:
            requested_name = Path(str(pending.get("file_name") or "video.mp4")).name
            extension = Path(requested_name).suffix.lower()
            if extension not in {".mp4", ".mov", ".mkv", ".webm", ".avi", ".flv"}:
                extension = ".mp4"
            target = Path(temp_dir) / ("telegram_manual_video" + extension)
            telegram_file = await call.bot.get_file(str(pending["file_id"]))
            if not telegram_file.file_path:
                raise RuntimeError("Telegram مسیر دانلود فایل را برنگرداند.")
            await call.bot.download_file(telegram_file.file_path, destination=target)
            if not target.is_file() or target.stat().st_size < 5_000:
                raise RuntimeError("دریافت ویدیو از تلگرام ناقص بود یا فایل خالی است.")
            if target.stat().st_size > TELEGRAM_DOWNLOAD_LIMIT:
                raise RuntimeError("حجم فایل دانلودشده از حد ۲۰ مگابایت Telegram Bot API بیشتر است.")
            result = await enqueue_manual_telegram_video(
                target,
                file_unique_id=str(pending.get("file_unique_id") or ""),
                title=str(pending.get("title") or requested_name),
                caption=str(pending.get("caption") or ""),
                width=int(pending.get("width") or 0),
                height=int(pending.get("height") or 0),
                duration=int(pending.get("duration") or 0),
                file_name=requested_name,
            )
        _pending_rubino_manual.pop(key, None)
        if result.get("status") == "already_queued":
            await status.edit_text(
                "⏭️ این ویدیو قبلاً در صف روبینو ثبت شده است؛ درخواست تکراری ساخته نشد.\n"
                f"عنوان: {html.quote(str(result.get('title') or pending.get('title') or '')[:250])}\n"
                f"Job: <code>{html.quote(str(result.get('job_id') or ''))}</code>"
            )
        else:
            await status.edit_text(
                "✅ ویدیوی دستی در GitHub ذخیره و برای انتشار روبینو آماده شد.\n\n"
                f"عنوان: {html.quote(str(result.get('title') or '')[:250])}\n"
                f"حساب مقصد: {html.quote(str(result.get('account_name') or ''))}\n"
                f"کیفیت واقعی: <b>{int(result.get('quality') or 0)}p</b>\n"
                f"حجم: {int(result.get('size_bytes') or 0) / (1024 * 1024):.2f} MB\n"
                f"Job: <code>{html.quote(str(result.get('job_id') or ''))}</code>\n"
                f"آرشیو: {html.quote(str(result.get('file_url') or '')[:700])}\n\n"
                "Runflare پس از دریافت درخواست، انتشار را طبق تنظیمات صفحه انجام می‌دهد."
            )
            await _notify_owner(call.bot, f"📤 ویدیوی دستی به صف روبینو اضافه شد: {html.quote(str(result.get('title') or '')[:250])}")
    except Exception as exc:
        pending["processing"] = False
        logger.exception("Manual Telegram video enqueue failed")
        await status.edit_text("❌ آماده‌سازی و ثبت ویدیوی دستی ناموفق بود:\n" + html.quote(str(exc)[:1200]))


# Register this after all commands and FSM routes. Previously the function had
# no message decorator at all, which caused YouTube links to be logged as
# "Update is not handled" and silently ignored.
rt.message.register(receive_youtube_link, F.text)
