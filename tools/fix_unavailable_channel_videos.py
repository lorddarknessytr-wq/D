#!/usr/bin/env python3
"""Patch the channel watcher so permanently unavailable uploads are skipped safely."""
from __future__ import annotations

from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "src" / "youtube_channels.py"


def _is_permanently_unavailable_video_error(error: BaseException) -> bool:
    """Classify explicit permanent availability failures, not transient network errors."""
    message = str(error or "").casefold().replace("’", "'").replace("‘", "'")
    markers = (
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
    return any(marker in message for marker in markers)

REPLACEMENT = r'''def _is_permanently_unavailable_video_error(error: BaseException) -> bool:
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
'''


def patch_source(path: Path = TARGET) -> bool:
    if not path.is_file():
        raise FileNotFoundError(f"فایل موردنیاز پیدا نشد: {path.relative_to(ROOT)}")
    original = path.read_text(encoding="utf-8")
    start_marker = "async def _poll_channels_once_unlocked(bot: Bot) -> None:"
    end_marker = "\nasync def poll_channels_once(bot: Bot) -> None:"
    start = original.find(start_marker)
    if start < 0:
        raise RuntimeError("تابع _poll_channels_once_unlocked در src/youtube_channels.py پیدا نشد.")
    end = original.find(end_marker, start)
    if end < 0:
        raise RuntimeError("مرز تابع poll_channels_once پیدا نشد؛ فایل بدون تغییر باقی ماند.")

    prefix = original[:start]
    # Keep the update idempotent: the helper is replaced together with the target function.
    helper_marker = "def _is_permanently_unavailable_video_error(error: BaseException) -> bool:"
    helper_start = prefix.find(helper_marker)
    if helper_start >= 0:
        prefix = prefix[:helper_start]

    updated = prefix + REPLACEMENT.rstrip() + original[end:]
    if updated == original:
        return False
    # Syntax-check before touching the project source.
    compile(updated, str(path), "exec")
    path.write_text(updated, encoding="utf-8")
    return True


def main() -> None:
    changed = patch_source()
    print("Channel watcher patch applied." if changed else "Channel watcher already has the patch; no changes needed.")
    compile(TARGET.read_text(encoding="utf-8"), str(TARGET), "exec")
    print("src/youtube_channels.py syntax check passed.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"PATCH FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise
