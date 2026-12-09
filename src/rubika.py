"""Rubika downloader bot powered by MAXRubika; shares the YouTube engine."""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import jdatetime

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
from src.repository import (
    append_main_download,
    cache_platform_video,
    download_counts,
    load_platform_state,
    record_platform_user,
)

logger = logging.getLogger("src.rubika")
OWNER_USERNAME = (os.getenv("RUBIKA_OWNER_USERNAME") or "Lord_Phantom").strip().lstrip("@").casefold()
YOUTUBE_LINK_RE = re.compile(r"https?://(?:www\.|m\.)?(?:youtube\.com|youtu\.be)/[^\s<>]+", re.I)
_PENDING: dict[str, dict] = {}
_PROFILE_CACHE: dict[str, tuple[float, dict]] = {}
_PROFILE_TTL = 600
_OWNER_IDS: set[str] = set()


def _is_private_event(event) -> bool:
    """Use the official private chat GUID prefix (b0) as a reliable fallback."""
    explicit = getattr(event, "is_pv", None)
    if explicit is not None:
        return bool(explicit)
    chat_id = str(getattr(event, "chat_id", "") or "")
    return chat_id.startswith("b0")


def _field(value, name: str, default=None):
    if value is None:
        return default
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


async def _call_api(target, *args, **kwargs):
    """MAXRubika supports sync/async methods; normalize both forms safely."""
    if inspect.iscoroutinefunction(target):
        return await target(*args, **kwargs)
    result = await asyncio.to_thread(target, *args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


async def _profile(bot, event) -> dict:
    chat_id = str(getattr(event, "chat_id", "") or "")
    cached = _PROFILE_CACHE.get(chat_id)
    if cached and time.monotonic() - cached[0] < _PROFILE_TTL:
        return cached[1]
    result = await _call_api(bot.get_chat_info, chat_id)
    data = _field(result, "data", result)
    chat = _field(data, "chat", None) or _field(data, "user", None) or data
    username = _field(chat, "username", None) or _field(chat, "user_name", "")
    profile = {
        "username": str(username or "").strip().lstrip("@"),
        "first_name": str(_field(chat, "first_name", "") or ""),
        "last_name": str(_field(chat, "last_name", "") or ""),
        "title": str(_field(chat, "title", "") or ""),
    }
    _PROFILE_CACHE[chat_id] = (time.monotonic(), profile)
    return profile


async def _is_owner(bot, event) -> bool:
    if not _is_private_event(event):
        return False
    author_id = str(getattr(event, "author_id", "") or "")
    if author_id and author_id in _OWNER_IDS:
        return True
    try:
        profile = await _profile(bot, event)
    except Exception:
        logger.warning("Could not verify Rubika owner profile", exc_info=True)
        return False
    username = profile.get("username", "").casefold()
    if username == OWNER_USERNAME:
        if author_id:
            _OWNER_IDS.add(author_id)
        # Never persist the raw Rubika sender/chat ID in the public repository.
        return True
    return False


async def _reply(event, text: str, **kwargs):
    return await _call_api(event.reply, text, **kwargs)


def _extract_url(text: str) -> str | None:
    match = YOUTUBE_LINK_RE.search(text or "")
    if not match:
        return None
    candidate = match.group(0).rstrip(".,!؟)]}")
    try:
        return normalize_youtube_url(candidate)
    except ValueError:
        return None


def _thumbnail_url(info: dict) -> str:
    thumbs = info.get("thumbnails") or []
    for item in reversed(thumbs):
        if isinstance(item, dict) and item.get("url"):
            return str(item["url"])
    return str(info.get("thumbnail") or "")


def _download_thumbnail(url: str, path: Path) -> bool:
    if not url:
        return False
    try:
        request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urlopen(request, timeout=20) as response, path.open("wb") as out:
            out.write(response.read(8 * 1024 * 1024))
        return path.is_file() and path.stat().st_size > 0
    except Exception:
        logger.info("Rubika thumbnail download failed", exc_info=True)
        return False


def _size_keyboard(key: str, sizes: dict[int, str], audio_sizes: dict[int, str]) -> list[list[tuple[str, str]]]:
    rows: list[list[tuple[str, str]]] = []
    row: list[tuple[str, str]] = []
    for height in sorted(sizes, reverse=True):
        row.append((f"{height}p | {sizes[height]}", f"rbdl:v:{key}:{height}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([
        (f"MP3 {rate} kbps | {audio_sizes.get(rate, 'نامشخص')}", f"rbdl:a:{key}:{rate}")
        for rate in SUPPORTED_AUDIO_QUALITIES
    ])
    return rows


async def _send_preview(bot, chat_id: str, info: dict, keypad) -> None:
    title = str(info.get("title") or "ویدیوی یوتیوب")
    duration = int(info.get("duration") or 0)
    minutes, seconds = divmod(max(0, duration), 60)
    text = f"**{title[:350]}**"
    if duration:
        text += f"\nمدت: {minutes}:{seconds:02d}"
    quality_count = sum(
        1 for row in (keypad or []) for item in row
        if isinstance(item, (tuple, list)) and len(item) >= 2 and str(item[1]).startswith("rbdl:v:")
    )
    text += f"\nکیفیت‌های واقعی قابل دانلود: {quality_count} مورد."
    text += "\nفقط کیفیت‌های واقعی موجود در دکمه‌ها نمایش داده شده‌اند؛ یکی را انتخاب کن."
    thumb_url = _thumbnail_url(info)
    with tempfile.TemporaryDirectory(prefix="rubika-thumb-") as tmp:
        thumb_path = Path(tmp) / "thumbnail.jpg"
        if await asyncio.to_thread(_download_thumbnail, thumb_url, thumb_path):
            try:
                await _call_api(
                    bot.send_image,
                    chat_id=chat_id,
                    image=str(thumb_path),
                    text=text,
                    inline_keypad=keypad,
                )
                return
            except Exception:
                logger.exception("Rubika preview image send failed; sending text fallback")
    await _call_api(bot.send_message, chat_id=chat_id, text=text, inline_keypad=keypad)


async def _handle_link(bot, event, url: str) -> None:
    chat_id = str(getattr(event, "chat_id", "") or "")
    author_id = str(getattr(event, "author_id", "") or chat_id)
    if not chat_id or not url or not _is_private_event(event):
        return
    try:
        profile = await _profile(bot, event)
    except Exception:
        profile = {"username": "", "first_name": "", "last_name": ""}
    await asyncio.to_thread(record_platform_user, "rubika", author_id)
    status = await _reply(event, "در حال دریافت اطلاعات و کیفیت‌های واقعی ویدیو…")
    try:
        info = await asyncio.to_thread(extract_video_info, url)
        sizes = estimate_quality_sizes(info)
        audio_sizes = estimate_audio_sizes(info)
        await asyncio.to_thread(cache_platform_video, "rubika", url, info, sizes)
        key = uuid.uuid4().hex[:10]
        _PENDING[key] = {
            "chat_id": chat_id,
            "author_id": author_id,
            "url": url,
            "title": str(info.get("title") or "ویدیوی یوتیوب"),
            "description": str(info.get("description") or ""),
            "sizes": sizes,
            "created": time.monotonic(),
            "processing": False,
            "username": profile.get("username") or "",
            "name": " ".join(x for x in [profile.get("first_name"), profile.get("last_name")] if x).strip() or "کاربر روبیکا",
        }
        cutoff = time.monotonic() - 3 * 60 * 60
        for old_key in [k for k, value in _PENDING.items() if value.get("created", 0) < cutoff]:
            _PENDING.pop(old_key, None)
        keypad = _size_keyboard(key, sizes, audio_sizes)
        await _send_preview(bot, chat_id, info, keypad)
        if hasattr(status, "message_id"):
            try:
                await _call_api(bot.delete_message, chat_id=chat_id, message_id=status.message_id)
            except Exception:
                pass
    except Exception as exc:
        logger.exception("Rubika YouTube metadata error")
        await _reply(event, friendly_download_error(exc))


async def _download_choice(bot, event) -> None:
    button_id = str(
        getattr(event, "button_id", None)
        or getattr(event, "callback_button_id", None)
        or ""
    )
    parts = button_id.split(":")
    if len(parts) != 4 or parts[0] != "rbdl" or parts[1] not in {"v", "a"}:
        return
    media_type = "video" if parts[1] == "v" else "audio"
    key = parts[2]
    try:
        selected = int(parts[3])
    except ValueError:
        await _reply(event, "کیفیت انتخاب‌شده معتبر نیست.")
        return
    request = _PENDING.get(key)
    if not request or time.monotonic() - request.get("created", 0) > 3 * 60 * 60:
        await _reply(event, "این پیش‌نمایش منقضی شده است؛ لینک را دوباره بفرست.")
        return
    chat_id = str(getattr(event, "chat_id", "") or "")
    author_id = str(getattr(event, "author_id", "") or "")
    if chat_id != request["chat_id"] or author_id != request["author_id"]:
        await _reply(event, "این دکمه متعلق به درخواست کاربر دیگری است.")
        return
    if request.get("processing"):
        await _reply(event, "این دانلود قبلاً شروع شده است؛ لطفاً صبر کن.")
        return
    if media_type == "video" and selected not in request.get("sizes", {}):
        await _reply(event, "این کیفیت در فهرست واقعی ویدیو نیست؛ لینک را دوباره ارسال کن.")
        return
    if media_type == "audio" and selected not in SUPPORTED_AUDIO_QUALITIES:
        await _reply(event, "کیفیت صوت باید 128 یا 320 باشد.")
        return
    request["processing"] = True
    await _reply(event, "⏳ در حال دانلود و آماده‌سازی فایل…")
    try:
        with tempfile.TemporaryDirectory(prefix="rubika-youtube-") as tmp:
            if media_type == "video":
                output = await asyncio.to_thread(download_video, request["url"], selected, tmp)
                quality_label = f"{selected}p"
            else:
                output = await asyncio.to_thread(download_audio, request["url"], tmp, selected)
                quality_label = f"MP3 {selected} kbps"
            requester_username = request.get("username") or "RubikaUser"
            saved_path, record, pushed, detail = await asyncio.to_thread(
                append_main_download,
                output,
                title=request["title"],
                url=request["url"],
                requester_username=requester_username,
                requester_name=request.get("name") or "کاربر روبیکا",
                quality=quality_label,
                media_type=media_type,
                description=request.get("description", ""),
                platform="rubika",
            )
            caption = f"{request['title'][:350]}\nکیفیت: {quality_label}\n✨️ TLP Downloader Bot"
            if media_type == "audio":
                await _call_api(bot.send_music, chat_id=chat_id, music=str(saved_path), text=caption[:2000])
            else:
                await _call_api(bot.send_video, chat_id=chat_id, video=str(saved_path), text=caption[:2000])
            await _reply(event, "✅ فایل ارسال شد. می‌توانید لینک جدید ارسال کنید.")
            if not pushed:
                await _reply(event, "⚠️ ارسال انجام شد، اما ذخیره دائمی در مخزن اصلی ناموفق بود: " + detail[:300])
        _PENDING.pop(key, None)
    except Exception as exc:
        logger.exception("Rubika download/send failed")
        request["processing"] = False
        await _reply(event, "❌ دانلود ناموفق بود: " + friendly_download_error(exc)[:700])


def build_rubika_bot(token: str):
    try:
        from maxrubika import Bot
    except ImportError as exc:
        raise RuntimeError("کتابخانه MAXRubika نصب نیست؛ maxrubika==1.22.1 را در requirements.txt نصب کن.") from exc

    bot = Bot(token)

    @bot.on_command("start")
    async def start_handler(bot, event):
        author_id = str(getattr(event, "author_id", "") or getattr(event, "chat_id", ""))
        if author_id:
            await asyncio.to_thread(record_platform_user, "rubika", author_id)
        await _reply(event, "سلام! لینک یوتیوب را بفرست تا تصویر و کیفیت‌های واقعی آن را نمایش بدهم.\n\n✨️ TLP Downloader Bot")

    @bot.on_command("TLPhelp")
    async def help_owner_handler(bot, event):
        if not await _is_owner(bot, event):
            await _reply(event, "این دستور فقط برای مالک ربات فعال است.")
            return
        await _reply(event, "**راهنمای مالک TLP در روبیکا**\n\n/start — شروع\n/status — آمار کاربران و دانلودها\n/TLPhelp — همین راهنما\nارسال لینک یوتیوب — پیش‌نمایش و انتخاب کیفیت‌های واقعی\nMP3 — کیفیت‌های 128 و 320 kbps\n\nشناسه مالک: @Lord_Phantom\n✨️ TLP Downloader Bot")

    @bot.on_command("status")
    async def status_owner_handler(bot, event):
        if not await _is_owner(bot, event):
            await _reply(event, "این دستور فقط برای مالک ربات فعال است.")
            return
        state = await asyncio.to_thread(load_platform_state, "rubika")
        stats = state.get("stats", {})
        now = datetime.now(ZoneInfo("Asia/Tehran"))
        jalali = jdatetime.datetime.fromgregorian(datetime=now.replace(tzinfo=None)).strftime("%Y/%m/%d - %H:%M")
        videos = int(stats.get("video_downloads", 0))
        audios = int(stats.get("audio_downloads", 0))
        users = int(stats.get("users", 0))
        await _reply(event, f"**وضعیت ربات روبیکا**\n\n👥 کاربران ثبت‌شده: {users}\n🎬 ویدیوها: {videos}\n🎵 صوت‌ها: {audios}\n📦 کل دانلودها: {int(stats.get('downloads', 0))}\n🕒 {jalali}\n\n✨️ TLP Downloader Bot")

    @bot.on_callback()
    async def callback_handler(bot, event):
        await _download_choice(bot, event)

    @bot.on_new_message()
    async def message_handler(bot, event):
        # Use MAXRubika's dedicated new-message decorator: edits, deletes, and
        # callbacks can never accidentally trigger a second YouTube request.
        text = str(getattr(event, "text", "") or "").strip()
        if not text or text.startswith("/"):
            return
        if not _is_private_event(event):
            return
        url = _extract_url(text)
        if not url:
            return
        await _handle_link(bot, event, url)

    return bot


def start_rubika_bot() -> threading.Thread | None:
    token = (os.getenv("RUBIKA_TOKEN") or "").strip()
    if not token:
        logger.warning("RUBIKA_TOKEN تنظیم نشده است؛ اجرای ربات روبیکا رد شد و تلگرام به‌تنهایی فعال می‌ماند.")
        return None
    # Validate that the dependency exists before creating the worker thread.
    try:
        import maxrubika  # noqa: F401
    except ImportError as exc:
        raise RuntimeError("کتابخانه MAXRubika نصب نیست؛ maxrubika==1.22.1 را در requirements.txt بررسی کن.") from exc

    def runner():
        try:
            # Construct Bot inside its own worker thread so its internal asyncio
            # resources cannot bind to Telegram's main event loop.
            bot = build_rubika_bot(token)
            result = bot.run()  # documented synchronous wrapper around Bot.start()
            if inspect.isawaitable(result):
                asyncio.run(result)
        except Exception:
            logger.exception("MAXRubika bot stopped with an error; Telegram remains active")

    thread = threading.Thread(target=runner, name="maxrubika-bot", daemon=True)
    thread.start()
    logger.info("MAXRubika bot thread started for @%s", OWNER_USERNAME)
    return thread
