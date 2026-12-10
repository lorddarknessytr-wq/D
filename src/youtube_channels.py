"""Poll configured YouTube channels and archive only videos newer than baseline."""
from __future__ import annotations

import asyncio
import logging
import os
import re
from html import unescape as html_unescape
from datetime import datetime
from zoneinfo import ZoneInfo
import tempfile
import threading
from pathlib import Path

from aiogram import Bot, html

from src.owner import get_owner_chat_id
from src.downloader import _run_ytdlp, download_video, extract_video_info
from src.repository import archive_channel_video, load_bot_config, save_bot_config

logger = logging.getLogger(__name__)
POLL_SECONDS = int(os.getenv("YOUTUBE_CHANNEL_POLL_SECONDS", "600"))
_POLL_LOCK = asyncio.Lock()
_CHECK_REQUESTED = threading.Event()

def request_channels_check() -> None:
    """Wake the single watcher for an owner-requested immediate channel check."""
    _CHECK_REQUESTED.set()


def _channel_url(reference: str) -> str:
    value = (reference or "").strip()
    if value.startswith("UC") and len(value) >= 20:
        return f"https://www.youtube.com/channel/{value}/videos"
    if value.startswith("@") and re.fullmatch(r"@[A-Za-z0-9._-]{2,100}", value):
        return f"https://www.youtube.com/{value}/videos"
    if "youtube.com/" in value:
        if not value.startswith("http"):
            value = "https://" + value
        return value.rstrip("/") + ("" if value.endswith("/videos") else "/videos")
    raise ValueError("شناسه کانال باید به شکل @Handle یا UC... باشد.")


def _extract_channel(reference: str, limit: int = 10) -> dict:
    url = _channel_url(reference)
    # Channel polling uses the same process-wide throttle and 429 backoff as
    # user downloads, so Telegram, Rubika and the watcher share one request gate.
    info = _run_ytdlp(
        url,
        download=False,
        extra_options={
            "extract_flat": "in_playlist",
            "skip_download": True,
            "playlistend": limit,
            "ignoreerrors": False,
        },
    )
    if not isinstance(info, dict):
        raise RuntimeError("اطلاعات کانال یوتیوب دریافت نشد.")
    entries = [entry for entry in (info.get("entries") or []) if isinstance(entry, dict) and entry.get("id")]
    channel_id = info.get("channel_id") or ""
    if not channel_id and str(info.get("id", "")).startswith("UC"):
        channel_id = info.get("id")
    if not channel_id:
        channel_id = next((entry.get("channel_id") for entry in entries if entry.get("channel_id")), "")
    if not entries:
        raise RuntimeError("هیچ ویدیویی از کانال پیدا نشد یا کانال قابل‌دسترسی نیست.")
    if not channel_id:
        raise RuntimeError("شناسه داخلی کانال (UC...) از یوتیوب دریافت نشد.")
    return {
        "channel_id": channel_id,
        "title": info.get("channel") or info.get("title") or reference,
        "entries": entries,
    }


def resolve_channel(reference: str) -> dict:
    """Resolve a handle/channel ID and return the newest video as initial baseline."""
    data = _extract_channel(reference, limit=10)
    latest = data["entries"][0]
    return {
        "channel_id": data["channel_id"],
        "title": data["title"],
        "last_video_id": latest["id"],
        "last_video_title": latest.get("title") or "",
        "watch_baseline_version": 3,
        "watch_started_at": datetime.now(ZoneInfo("Asia/Tehran")).isoformat(timespec="seconds"),
    }


async def _notify_owner(bot: Bot, text: str) -> None:
    """Notify the saved owner in Telegram and, when started, in Rubika PM too."""
    sent = False
    owner_chat_id = get_owner_chat_id()
    if owner_chat_id:
        try:
            await bot.send_message(owner_chat_id, text[:4000])
            sent = True
        except Exception:
            logger.exception("Could not notify Telegram owner about watched channel")
    else:
        logger.warning("Telegram owner chat ID is unknown; owner should send /start in Telegram.")

    try:
        from src.rubika import notify_owner_in_rubika
        plain = re.sub(r"</?(?:b|code|i|u)>", "", text)
        plain = html_unescape(plain)
        rubika_sent = await asyncio.to_thread(notify_owner_in_rubika, plain)
        sent = sent or rubika_sent
    except Exception:
        logger.debug("Rubika owner notification is not available", exc_info=True)
    if not sent:
        logger.warning("No owner PM endpoint is available for channel notification.")


async def _poll_channels_once_unlocked(bot: Bot) -> None:
    config = load_bot_config()
    channels = list(config.get("channels") or [])
    if not channels:
        return

    for configured in channels:
        slug = configured.get("slug")
        channel_id = configured.get("channel_id")
        if not slug or not channel_id:
            continue
        try:
            snapshot = await asyncio.to_thread(_extract_channel, channel_id, 50)
            entries = snapshot["entries"]

            # One-time v2.8 migration: pre-existing subscriptions start at the latest
            # upload seen after this deployment. This deliberately skips the old backlog.
            if int(configured.get("watch_baseline_version", 0) or 0) < 3:
                latest = entries[0]
                current_config = load_bot_config()
                for item in current_config.get("channels", []):
                    if item.get("slug") == slug:
                        item["last_video_id"] = str(latest.get("id") or "")
                        item["watch_baseline_version"] = 3
                        item["watch_started_at"] = datetime.now(ZoneInfo("Asia/Tehran")).isoformat(timespec="seconds")
                ok, detail = await asyncio.to_thread(save_bot_config, current_config)
                if not ok:
                    raise RuntimeError("ثبت نقطه شروع جدید کانال ناموفق بود: " + str(detail)[:300])
                logger.info("Initialized v2.8 watch-from-now baseline for channel %s at video %s", slug, latest.get("id"))
                continue

            last_seen = configured.get("last_video_id")
            fresh = []
            found_baseline = False
            for entry in entries:
                if entry.get("id") == last_seen:
                    found_baseline = True
                    break
                fresh.append(entry)
            if not last_seen:
                # Defensive: a watcher without a baseline should not download channel history.
                latest = entries[0]
                latest_id = latest.get("id")
                current_config = load_bot_config()
                for item in current_config.get("channels", []):
                    if item.get("slug") == slug:
                        item["last_video_id"] = latest_id
                await asyncio.to_thread(save_bot_config, current_config)
                continue
            if not found_baseline and len(fresh) == len(entries):
                # The checkpoint has fallen outside the latest 50 entries. Avoid
                # bulk-importing an uncertain backlog; re-anchor at the newest video.
                latest = entries[0]
                current_config = load_bot_config()
                for item in current_config.get("channels", []):
                    if item.get("slug") == slug:
                        item["last_video_id"] = str(latest.get("id") or "")
                ok, detail = await asyncio.to_thread(save_bot_config, current_config)
                if not ok:
                    raise RuntimeError("به‌روزرسانی نقطه شروع کانال ناموفق بود: " + str(detail)[:300])
                logger.warning("Checkpoint for %s fell outside latest 50 entries; reset to newest to avoid uncertain backlog.", slug)
                continue

            # Process oldest first, then newest, so the per-channel numeric filenames follow upload order.
            for entry in reversed(fresh):
                video_id = str(entry.get("id") or "")
                if not video_id:
                    continue
                video_url = f"https://www.youtube.com/watch?v={video_id}"
                info = await asyncio.to_thread(extract_video_info, video_url)
                title = str(info.get("title") or entry.get("title") or video_id)
                description = str(info.get("description") or "")
                with tempfile.TemporaryDirectory(prefix=f"youtuber-{slug}-") as tmp:
                    file_path = await asyncio.to_thread(download_video, video_url, 1080, tmp, exact_quality=False)
                    relative_path, result = await asyncio.to_thread(
                        archive_channel_video,
                        file_path,
                        repository=os.getenv("ALL_FILE_REPO", ""),
                        token=os.getenv("ALL_FILE_TOKEN", ""),
                        slug=slug,
                        channel_handle=configured.get("handle", ""),
                        channel_title=configured.get("title", snapshot.get("title", "")),
                        video_id=video_id,
                        title=title,
                        url=video_url,
                        upload_date=str(info.get("upload_date") or ""),
                        description=description,
                    )
                current_config = load_bot_config()
                for item in current_config.get("channels", []):
                    if item.get("slug") == slug:
                        item["last_video_id"] = video_id
                # archive_channel_video is idempotent by YouTube video ID. If a
                # previous run pushed the video but failed before saving config,
                # don't count or notify about the same video twice.
                already_archived = "قبلاً در All-file ذخیره شده بود" in str(result)
                if not already_archived:
                    current_config["channel_archived_count"] = int(current_config.get("channel_archived_count", 0)) + 1
                ok, detail = await asyncio.to_thread(save_bot_config, current_config)
                if not ok:
                    logger.warning("Could not persist watcher checkpoint for %s/%s: %s", slug, video_id, detail)
                if not already_archived:
                    await _notify_owner(
                        bot,
                        "🆕 <b>ویدیوی جدید از کانال دنبال‌شده</b>\n\n"
                        f"کانال: {html.quote(configured.get('handle', ''))}\n"
                        f"بخش آرشیو: <code>{html.quote(slug)}</code>\n"
                        f"عنوان: {html.quote(title[:350])}\n"
                        f"لینک: {html.quote(video_url)}\n"
                        f"مسیر: <code>{html.quote(relative_path)}</code>\n"
                        f"وضعیت: {html.quote(result)}"
                        + ("\n\n<b>توضیحات:</b>\n" + html.quote(description[:900]) if description else ""),
                    )
        except Exception as exc:
            logger.exception("YouTube channel watcher failed for %s", slug)
            await _notify_owner(
                bot,
                f"⚠️ بررسی کانال {html.quote(str(configured.get('handle', slug)))} ناموفق بود:\n"
                f"{html.quote(str(exc)[:900])}",
            )


async def poll_channels_once(bot: Bot) -> None:
    """Serialize manual checks and the background watcher to avoid duplicate archives."""
    async with _POLL_LOCK:
        await _poll_channels_once_unlocked(bot)


async def watcher_loop(bot: Bot) -> None:
    """Single background watcher; can be woken by either platform's /checkchannels."""
    while True:
        await poll_channels_once(bot)
        # threading.Event allows a request from the Rubika worker thread to wake
        # the watcher without sharing asyncio primitives across event loops.
        requested = await asyncio.to_thread(_CHECK_REQUESTED.wait, max(POLL_SECONDS, 120))
        if requested:
            _CHECK_REQUESTED.clear()
