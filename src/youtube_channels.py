"""Poll configured YouTube channels and archive only videos newer than baseline."""
from __future__ import annotations

import asyncio
import logging
import os
import re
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


def _parse_channel_reference(reference: str) -> tuple[str | None, str | None]:
    """Return (channel_id, handle) from @handle, channel URL, or UC... ID."""
    from urllib.parse import urlparse

    value = (reference or "").strip()
    if not value:
        raise ValueError("شناسه کانال خالی است.")
    if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", value):
        return value, None

    if value.startswith("@") and re.fullmatch(r"@[A-Za-z0-9._-]{2,100}", value):
        return None, value[1:].casefold()
    if re.fullmatch(r"[A-Za-z0-9._-]{2,100}", value) and not re.fullmatch(r"UC[A-Za-z0-9_-]{22}", value):
        return None, value.casefold()  # bare handle without @ (any letter case)

    candidate = value if "://" in value else ("https://" + value.lstrip("/"))
    parsed = urlparse(candidate)
    host = (parsed.netloc or "").casefold().split(":", 1)[0]
    if host not in {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}:
        raise ValueError("لینک باید از youtube.com باشد یا شناسه به شکل @Handle / UC... فرستاده شود.")
    parts = [part for part in parsed.path.split("/") if part]
    for index, part in enumerate(parts):
        if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", part):
            return part, None
        if part.startswith("@") and re.fullmatch(r"@[A-Za-z0-9._-]{2,100}", part):
            return None, part[1:].casefold()
    raise ValueError("آدرس کانال معتبر نیست؛ لینک صفحهٔ کانال با @Handle را بفرست.")


def _channel_url(reference: str) -> str:
    channel_id, handle = _parse_channel_reference(reference)
    if channel_id:
        return f"https://www.youtube.com/channel/{channel_id}/videos"
    return f"https://www.youtube.com/@{handle}/videos"


# Publicly verified channel ID for the user's example. The handle can still be
# passed normally; this mapping is a fallback if yt-dlp cannot resolve it.
_KNOWN_HANDLE_CHANNEL_IDS = {
    "barbariio": "UC5Mh7pyEugsGMEXvtz2cMCw",
}


def _rss_channel_entries(channel_id: str, limit: int = 10) -> list[dict]:
    """RSS with retries: YouTube answers 503 now and then; a short retry usually succeeds."""
    import time as _time
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            return _rss_channel_entries_once(channel_id, limit)
        except Exception as exc:
            last_error = exc
            if attempt < 2:
                _time.sleep(1.5 * (attempt + 1))
    raise last_error  # type: ignore[misc]


def _rss_channel_entries_once(channel_id: str, limit: int = 10) -> list[dict]:
    """Read public YouTube channel uploads RSS as a lightweight fallback."""
    import xml.etree.ElementTree as ET
    from urllib.request import Request, urlopen

    rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    request = Request(
        rss_url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; TLPDownloader/3.3; +https://github.com/)"},
    )
    with urlopen(request, timeout=25) as response:
        payload = response.read(2 * 1024 * 1024)
    root = ET.fromstring(payload)
    atom = "{http://www.w3.org/2005/Atom}"
    yt = "{http://www.youtube.com/xml/schemas/2015}"
    entries = []
    for item in root.findall(f"{atom}entry")[:max(1, min(50, int(limit)) )]:
        video_id = (item.findtext(f"{yt}videoId") or "").strip()
        if not video_id:
            continue
        title = (item.findtext(f"{atom}title") or "").strip()
        published = (item.findtext(f"{atom}published") or "").strip()
        entries.append({
            "id": video_id,
            "title": title,
            "channel_id": channel_id,
            "upload_date": published[:10].replace("-", "") if len(published) >= 10 else "",
        })
    return entries


def _channel_id_from_page(handle: str) -> str:
    """Resolve an @handle from public channel HTML when yt-dlp omits channel_id."""
    from urllib.request import Request, urlopen

    page_url = f"https://www.youtube.com/@{handle}"
    request = Request(page_url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131 Safari/537.36"})
    with urlopen(request, timeout=25) as response:
        html_text = response.read(5 * 1024 * 1024).decode("utf-8", errors="replace")
    patterns = (
        r'"channelId"\s*:\s*"(UC[A-Za-z0-9_-]{22})"',
        r'"externalId"\s*:\s*"(UC[A-Za-z0-9_-]{22})"',
        r'"browseId"\s*:\s*"(UC[A-Za-z0-9_-]{22})"',
        r"/channel/(UC[A-Za-z0-9_-]{22})",
    )
    for pattern in patterns:
        match = re.search(pattern, html_text)
        if match:
            return match.group(1)
    return ""


def _channel_id_from_info(info: dict, entries: list[dict]) -> str:
    direct_values = (
        info.get("channel_id"),
        info.get("id"),
        info.get("uploader_id"),
    )
    for value in direct_values:
        text = str(value or "").strip()
        if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", text):
            return text
    for key in ("channel_url", "uploader_url", "webpage_url"):
        value = str(info.get(key) or "")
        match = re.search(r"/channel/(UC[A-Za-z0-9_-]{22})", value)
        if match:
            return match.group(1)
    for entry in entries:
        value = str(entry.get("channel_id") or entry.get("uploader_id") or "")
        if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", value):
            return value
        for key in ("channel_url", "uploader_url"):
            match = re.search(r"/channel/(UC[A-Za-z0-9_-]{22})", str(entry.get(key) or ""))
            if match:
                return match.group(1)
    return ""


def _extract_channel(reference: str, limit: int = 10) -> dict:
    """Resolve a channel robustly; prefer RSS when a stable channel ID is known."""
    channel_id, handle = _parse_channel_reference(reference)
    if handle and not channel_id:
        channel_id = _KNOWN_HANDLE_CHANNEL_IDS.get(handle, "")

    errors: list[str] = []
    title = reference

    # RSS avoids playlist extraction failures and is particularly reliable for
    # a known @handle -> UC mapping. It returns newest uploads first.
    if channel_id:
        try:
            rss_entries = _rss_channel_entries(channel_id, limit)
            if rss_entries:
                return {"channel_id": channel_id, "title": ("Barbari" if handle == "barbariio" else title), "entries": rss_entries}
        except Exception as exc:
            errors.append(f"RSS: {type(exc).__name__}: {exc}")

    candidate_urls = []
    if handle:
        candidate_urls.append(f"https://www.youtube.com/@{handle}/videos")
    if channel_id:
        candidate_urls.append(f"https://www.youtube.com/channel/{channel_id}/videos")
    if not candidate_urls:
        candidate_urls.append(_channel_url(reference))

    for url in dict.fromkeys(candidate_urls):
        try:
            info = _run_ytdlp(
                url,
                download=False,
                extra_options={
                    "extract_flat": "in_playlist",
                    "skip_download": True,
                    "playlistend": max(1, min(50, int(limit))),
                    "ignoreerrors": True,
                    "noplaylist": False,
                },
            )
            if not isinstance(info, dict):
                raise RuntimeError("yt-dlp پاسخ کانال معتبری برنگرداند.")
            entries = [item for item in (info.get("entries") or []) if isinstance(item, dict) and item.get("id")]
            found_id = _channel_id_from_info(info, entries) or channel_id
            title = str(info.get("channel") or info.get("title") or title)
            if not found_id and handle:
                found_id = _channel_id_from_page(handle)
            if found_id and not entries:
                entries = _rss_channel_entries(found_id, limit)
            if found_id and entries:
                return {"channel_id": found_id, "title": title, "entries": entries}
            errors.append(f"{url}: channel_id={found_id or 'missing'}, entries={len(entries)}")
            if found_id:
                channel_id = found_id
        except Exception as exc:
            errors.append(f"{url}: {type(exc).__name__}: {exc}")

    # Last fallback: resolve a generic handle from page HTML then try its RSS.
    if handle and not channel_id:
        try:
            channel_id = _channel_id_from_page(handle)
            if channel_id:
                entries = _rss_channel_entries(channel_id, limit)
                if entries:
                    return {"channel_id": channel_id, "title": title, "entries": entries}
        except Exception as exc:
            errors.append(f"HTML/RSS: {type(exc).__name__}: {exc}")

    detail = " | ".join(errors[-4:])[:900]
    raise RuntimeError(
        "کانال یوتیوب پیدا نشد یا فهرست ویدیوهای عمومی آن قابل‌دسترسی نیست. "
        "لینک کامل کانال یا @Handle را بررسی کن. " + detail
    )


def resolve_channel(reference: str) -> dict:
    """Resolve a handle/channel ID and set the current newest video as baseline."""
    data = _extract_channel(reference, limit=10)
    if not data["entries"]:
        raise RuntimeError("کانال شناسایی شد اما هیچ ویدیوی عمومی برای تعیین نقطه شروع پیدا نشد.")
    latest = data["entries"][0]
    return {
        "channel_id": data["channel_id"],
        "title": data["title"],
        "last_video_id": latest["id"],
        "last_video_title": latest.get("title") or "",
        "watch_baseline_version": 3,
        "watch_started_at": datetime.now(ZoneInfo("Asia/Tehran")).isoformat(timespec="seconds"),
    }

async def _notify_owner(bot, message: str) -> None:
    """PM only for new videos/errors; all other events go to the log group."""
    from src.log_router import route

    async def _send(text: str) -> None:
        await _notify_owner_raw(bot, text)

    await route(bot, str(message), _send)


async def _notify_owner_raw(bot: Bot, text: str) -> None:
    """Notify the saved owner in Telegram; Runflare handles Rubino publishing."""
    owner_chat_id = get_owner_chat_id()
    if not owner_chat_id:
        logger.warning("Telegram owner chat ID is unknown; owner should send /start in Telegram.")
        return
    try:
        await bot.send_message(owner_chat_id, text[:4000])
    except Exception:
        logger.exception("Could not notify Telegram owner about watched channel")


def _is_permanently_unavailable_video_error(error: BaseException) -> bool:
    """Return True only for explicit, non-transient YouTube availability errors.

    Do not classify generic HTTP 403/429, timeouts, or disconnected sockets as
    permanent: those should remain retryable on the next channel poll.
    """
    message = str(error or "").casefold().replace("’", "'").replace("‘", "'")
    permanent_markers = (
        "this content isn't available",
        "this content is not available",
        "this video is unavailable",
        "video unavailable",
        "this video has been removed",
        "video has been removed",
        "the uploader has made this video unavailable",
        "this is a private video",
        "private video",
        "members-only content",
        "members only content",
        "join this channel to get access",
        "not available in your country",
        "video has been terminated",
        "account associated with this video has been terminated",
    )
    return any(marker in message for marker in permanent_markers)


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
            # One-time baseline migration: start watching from the latest upload.
            if int(configured.get("watch_baseline_version", 0) or 0) < 3:
                if not entries:
                    continue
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
                logger.info("Initialized channel watch baseline for %s at video %s", slug, latest.get("id"))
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
                # Defensive: do not unexpectedly import channel history.
                if entries:
                    latest_id = str(entries[0].get("id") or "")
                    current_config = load_bot_config()
                    for item in current_config.get("channels", []):
                        if item.get("slug") == slug:
                            item["last_video_id"] = latest_id
                    await asyncio.to_thread(save_bot_config, current_config)
                continue

            if not found_baseline and len(fresh) == len(entries):
                # The checkpoint fell outside the latest 50 entries: re-anchor
                # instead of importing an uncertain backlog.
                if entries:
                    latest = entries[0]
                    current_config = load_bot_config()
                    for item in current_config.get("channels", []):
                        if item.get("slug") == slug:
                            item["last_video_id"] = str(latest.get("id") or "")
                    ok, detail = await asyncio.to_thread(save_bot_config, current_config)
                    if not ok:
                        raise RuntimeError("به‌روزرسانی نقطه شروع کانال ناموفق بود: " + str(detail)[:300])
                    logger.warning("Checkpoint for %s fell outside latest 50 entries; reset to newest.", slug)
                continue

            # Oldest first. A permanently unavailable item is checkpointed and
            # skipped individually, so it cannot block later uploads forever.
            for entry in reversed(fresh):
                video_id = str(entry.get("id") or "").strip()
                if not video_id:
                    continue
                video_url = f"https://www.youtube.com/watch?v={video_id}"

                try:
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
                except Exception as video_exc:
                    if _is_permanently_unavailable_video_error(video_exc):
                        current_config = load_bot_config()
                        for item in current_config.get("channels", []):
                            if item.get("slug") == slug:
                                item["last_video_id"] = video_id
                        ok, detail = await asyncio.to_thread(save_bot_config, current_config)
                        if not ok:
                            raise RuntimeError(
                                f"ویدیوی غیرقابل‌دسترسی {video_id} شناسایی شد اما ثبت نقطه بررسی ناموفق بود: {detail}"
                            ) from video_exc
                        logger.info(
                            "Skipped permanently unavailable YouTube upload %s for channel %s; watcher checkpoint advanced.",
                            video_id,
                            slug,
                        )
                        continue

                    # Keep transient/network/storage failures retryable. Do not
                    # advance the checkpoint: the next poll can retry this item.
                    logger.exception("Could not archive YouTube upload %s for channel %s", video_id, slug)
                    await _notify_owner(
                        bot,
                        f"⚠️ ذخیره ویدیوی جدید کانال {html.quote(str(configured.get('handle', slug)))} ناموفق بود:\n"
                        f"شناسه: <code>{html.quote(video_id)}</code>\n"
                        f"{html.quote(str(video_exc)[:800])}",
                    )
                    break

                current_config = load_bot_config()
                for item in current_config.get("channels", []):
                    if item.get("slug") == slug:
                        item["last_video_id"] = video_id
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
