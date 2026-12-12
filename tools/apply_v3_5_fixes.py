#!/usr/bin/env python3
"""Apply focused TLP v3.5 YouTube quality, channel and Rubika diagnostics fixes.

Only these files are edited: src/downloader.py, src/youtube_channels.py,
src/rubika.py and src/moderation.py. No secrets, user state, caches, downloaded
media, or database files are read or modified.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path.cwd()


def read_required(relative: str) -> str:
    path = ROOT / relative
    if not path.is_file():
        raise SystemExit(f"فایل موردنیاز پیدا نشد: {relative}")
    return path.read_text(encoding="utf-8")


def write_if_changed(relative: str, old: str, new: str) -> bool:
    if new == old:
        print(f"بدون تغییر: {relative}")
        return False
    path = ROOT / relative
    path.write_text(new, encoding="utf-8", newline="\n")
    print(f"اصلاح شد: {relative}")
    return True


NATIVE_VIDEO_NORMALIZER = '''def _normalize_video_for_delivery(source: Path, resolution: int) -> Path:
    """Preserve the original container/codecs; never re-encode downloaded media."""
    source = Path(source).resolve()
    if not source.is_file() or source.stat().st_size < 5_000:
        raise RuntimeError("فایل موقت یوتیوب ناقص یا بیش از حد کوچک است.")

    probe = _probe_media(source)
    streams = probe.get("streams") or []
    video_stream = next((item for item in streams if item.get("codec_type") == "video"), None)
    if not video_stream:
        raise RuntimeError("فایل دانلودشده فاقد جریان ویدیویی معتبر است.")
    audio_stream = next((item for item in streams if item.get("codec_type") == "audio"), None)
    format_name = str((probe.get("format") or {}).get("format_name") or "unknown")
    logger.info(
        "Native video preserved: resolution=%sp container=%s video_codec=%s audio_codec=%s size=%s",
        int(resolution), format_name, video_stream.get("codec_name") or "unknown",
        (audio_stream or {}).get("codec_name") or "none", source.stat().st_size,
    )
    return source
'''

NEW_ACTUAL_SIZE_CALC = '''        video_format = plan["video"]
        audio_format = plan.get("audio")
        if _has_audio(video_format):
            total_bytes = _estimate_bytes(video_format, duration, "tbr")
            if total_bytes is None:
                total_bytes = _estimate_bytes(video_format, duration, "vbr")
        else:
            video_bytes = _estimate_bytes(video_format, duration, "vbr")
            audio_bytes = _estimate_bytes(audio_format, duration, "abr")
            if video_bytes is not None and audio_bytes is not None:
                total_bytes = video_bytes + audio_bytes
            else:
                # Do not present a partial audio-only/video-only estimate as a
                # total size. Use combined bitrate only when yt-dlp exposes it.
                combined_bitrate = (
                    _safe_number(video_format.get("tbr"))
                    + _safe_number((audio_format or {}).get("tbr"))
                )
                total_bytes = (
                    int(duration * combined_bitrate * 1000 / 8)
                    if duration > 0 and combined_bitrate > 0 else None
                )
        result[resolution] = _human_size(total_bytes)
'''


def patch_downloader(source: str) -> str:
    """Use yt-dlp's maintained clients and keep native file formats/sizes."""
    updated = source
    pattern = re.compile(r"(?m)^[ \t]*['\"]player_client['\"]\s*:\s*\[[^\]]*\],?[ \t]*\n")
    updated, count = pattern.subn("", updated)
    if count:
        updated = re.sub(
            r"(?m)^[ \t]*#.*(?:mweb is the recommended PO-token client|alternate clients in case YouTube changes).*(?:\n|$)",
            "",
            updated,
        )

    # Do not silently leave a different hard-coded client selector behind.
    common_start = updated.find("def _common_options(")
    common_end = updated.find("\ndef friendly_download_error", common_start)
    if common_start < 0 or common_end < 0:
        raise RuntimeError("تابع _common_options در src/downloader.py پیدا نشد.")
    common = updated[common_start:common_end]
    if "player_client" in common:
        raise RuntimeError("تنظیم player_client با الگوی شناخته‌شده متفاوت است؛ برای جلوگیری از تغییر ناقص متوقف شدم.")
    if '"formats": ["duplicate"]' not in common and "'formats': ['duplicate']" not in common:
        raise RuntimeError("تنظیم SABR duplicate در _common_options پیدا نشد؛ فایل با نسخه مورد انتظار متفاوت است.")

    # Replace old mandatory H.264/AAC MP4 transcoding with lossless native preservation.
    norm_start = updated.find("def _normalize_video_for_delivery(")
    norm_end = updated.find("\ndef download_video(", norm_start)
    if norm_start < 0 or norm_end < 0:
        raise RuntimeError("تابع _normalize_video_for_delivery در src/downloader.py پیدا نشد.")
    normalizer = updated[norm_start:norm_end]
    if "return source" not in normalizer or "libx264" in normalizer or '"-f", "mp4"' in normalizer:
        updated = updated[:norm_start] + NATIVE_VIDEO_NORMALIZER + updated[norm_end:]

    # Replace old fixed-bitrate size estimates with actual per-format sizes/bitrates.
    size_start = updated.find("def get_available_quality_sizes(")
    size_end = updated.find("\ndef estimate_quality_sizes", size_start)
    if size_start < 0 or size_end < 0:
        raise RuntimeError("تابع get_available_quality_sizes در src/downloader.py پیدا نشد.")
    size_block = updated[size_start:size_end]
    old_estimator = '''        chosen = plan["video"]
        video_bytes = int(duration * _target_video_bitrate_kbps(plan["resolution"]) * 1000 / 8) if duration > 0 else None
        has_audio = _has_audio(chosen) or bool(plan.get("audio"))
        audio_kbps = (96 if plan["resolution"] <= 480 else 128) if has_audio else 0
        audio_bytes = int(duration * audio_kbps * 1000 / 8) if duration > 0 and audio_kbps else 0
        total_bytes = (video_bytes + audio_bytes) if video_bytes else _estimate_bytes(chosen, duration, "tbr")
        result[resolution] = _human_size(total_bytes)
'''
    current_estimator = '''        video_fmt = plan["video"]
        if _has_audio(video_fmt):
            total_bytes = _estimate_bytes(video_fmt, duration, "tbr")
            if total_bytes is None:
                total_bytes = _estimate_bytes(video_fmt, duration, "vbr")
        else:
            video_bytes = _estimate_bytes(video_fmt, duration, "vbr")
            audio_bytes = _estimate_bytes(plan.get("audio"), duration, "abr")
            known_parts = [value for value in (video_bytes, audio_bytes) if value]
            total_bytes = sum(known_parts) if known_parts else _estimate_bytes(video_fmt, duration, "tbr")
        result[resolution] = _human_size(total_bytes)
'''
    if old_estimator in size_block:
        size_block = size_block.replace(old_estimator, NEW_ACTUAL_SIZE_CALC, 1)
        updated = updated[:size_start] + size_block + updated[size_end:]
    elif current_estimator in size_block:
        size_block = size_block.replace(current_estimator, NEW_ACTUAL_SIZE_CALC, 1)
        updated = updated[:size_start] + size_block + updated[size_end:]
    elif not (
        ("video_format = plan[\"video\"]" in size_block or "video_fmt = plan[\"video\"]" in size_block)
        and "_estimate_bytes(" in size_block
        and "duration" in size_block
    ):
        raise RuntimeError("محاسبه اندازه کیفیت با الگوهای شناخته‌شده سازگار نیست؛ تغییری ناقص اعمال نشد.")

    # Keep native-format comments accurate and log the real YouTube formats.
    updated = updated.replace(
        "# Delivery encoding targets. Files are normalized to H.264/AAC MP4 so they\n# play reliably in Telegram, Rubika and common Android video players.",
        "# Delivery preserves the original YouTube container and codecs; no video transcoding is performed.",
    )
    if "class YouTubeAccessRestrictedError" not in updated:
        logger_anchor = 'logger = logging.getLogger("src.downloader")\n'
        if logger_anchor not in updated:
            raise RuntimeError("محل تعریف logger در downloader.py پیدا نشد.")
        class_text = "\n\nclass YouTubeAccessRestrictedError(RuntimeError):\n    \"\"\"YouTube returned thumbnail metadata but withheld all video streams.\"\"\"\n"
        updated = updated.replace(logger_anchor, logger_anchor + class_text, 1)

    friendly_start = updated.find("def friendly_download_error(")
    friendly_end = updated.find("\ndef normalize_youtube_url", friendly_start)
    if friendly_start < 0 or friendly_end < 0:
        raise RuntimeError("تابع friendly_download_error در downloader.py پیدا نشد.")
    friendly = updated[friendly_start:friendly_end]
    access_message = """    if isinstance(error, YouTubeAccessRestrictedError):
        return (
            "یوتیوب اطلاعات تصویر بندانگشتی را داده اما جریان واقعی ویدیو را به Runner نداده است. "
            "PO Token به‌تنهایی محدودیت IP سرورهای GitHub را تضمینی رفع نمی‌کند؛ در صورت تکرار، کوکی معتبر YOUTUBE_COOKIES و YOUTUBE_PROXY پایدار را بررسی کن."
        )
"""
    if "isinstance(error, YouTubeAccessRestrictedError)" not in friendly:
        message_anchor = '    message = str(error or "").casefold()\n'
        if message_anchor not in friendly:
            raise RuntimeError("محل دسته‌بندی خطا در friendly_download_error پیدا نشد.")
        friendly = friendly.replace(message_anchor, message_anchor + access_message, 1)
        updated = updated[:friendly_start] + friendly + updated[friendly_end:]

    extract_start = updated.find("def extract_video_info(")
    extract_end = updated.find("\ndef _format_size", extract_start)
    if extract_start < 0 or extract_end < 0:
        raise RuntimeError("تابع extract_video_info در downloader.py پیدا نشد.")
    extract_block = updated[extract_start:extract_end]
    if "YouTube formats discovered:" not in extract_block:
        updated = updated[:extract_start] + EXTRACT_VIDEO_INFO_FUNCTION.rstrip() + updated[extract_end:]
    return updated

EXTRACT_VIDEO_INFO_FUNCTION = r'''def extract_video_info(url: str) -> dict:
    """Extract metadata and log the actual video/audio formats returned by YouTube."""
    normalized = normalize_youtube_url(url)
    info = _run_ytdlp(
        normalized,
        download=False,
        extra_options={"skip_download": True, "extract_flat": False, "ignoreerrors": False},
    )
    if not isinstance(info, dict):
        raise RuntimeError("اطلاعات ویدیوی یوتیوب دریافت نشد.")
    formats = [item for item in (info.get("formats") or []) if isinstance(item, dict)]
    video_formats = [
        item for item in formats
        if _is_downloadable_format(item) and item.get("vcodec") not in (None, "none", "")
    ]
    audio_formats = [
        item for item in formats
        if _is_downloadable_format(item)
        and item.get("vcodec") in (None, "none", "")
        and item.get("acodec") not in (None, "none", "")
    ]
    resolutions = sorted(
        {_display_resolution(item) for item in video_formats if _display_resolution(item) > 0},
        reverse=True,
    )
    logger.info(
        "YouTube formats discovered: total=%s video=%s audio_only=%s resolutions=%s",
        len(formats), len(video_formats), len(audio_formats), resolutions,
    )
    if not video_formats:
        raise YouTubeAccessRestrictedError(
            "YouTube returned thumbnail/storyboard metadata but no downloadable video stream. "
            "Possible causes: HTTP 403, missing PO token, sign-in restriction, or datacenter-IP blocking."
        )
    return info
'''


OLD_CHANNEL_DIRECT_BLOCK = '''        options = _common_options()
        options.update({
            "extract_flat": "in_playlist",
            "skip_download": True,
            "playlistend": max(1, min(50, int(limit))),
            "ignoreerrors": False,
            "noplaylist": False,
        })
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(url, download=False)
'''

NEW_CHANNEL_DIRECT_BLOCK = '''        try:
            info = _run_ytdlp(
                url,
                download=False,
                extra_options={
                    "extract_flat": "in_playlist",
                    "skip_download": True,
                    "playlistend": max(1, min(50, int(limit))),
                    "ignoreerrors": False,
                    "noplaylist": False,
                },
            )
'''


def patch_channels(source: str) -> str:
    """Route channel extraction through the imported shared yt-dlp wrapper."""
    if OLD_CHANNEL_DIRECT_BLOCK in source:
        source = source.replace(OLD_CHANNEL_DIRECT_BLOCK, NEW_CHANNEL_DIRECT_BLOCK, 1)
    # Older snapshot had a wrapper call already but omitted noplaylist=False;
    # yt-dlp's common options default to noplaylist=True, which can suppress
    # channel playlist entries. Explicitly switch it off and clamp the limit.
    old_wrapper = '''        extra_options={
            "extract_flat": "in_playlist",
            "skip_download": True,
            "playlistend": limit,
            "ignoreerrors": False,
        },
'''
    new_wrapper = '''        extra_options={
            "extract_flat": "in_playlist",
            "skip_download": True,
            "playlistend": max(1, min(50, int(limit))),
            "ignoreerrors": False,
            "noplaylist": False,
        },
'''
    if old_wrapper in source:
        source = source.replace(old_wrapper, new_wrapper, 1)

    extract_start = source.find("def _extract_channel(")
    extract_end = source.find("\ndef resolve_channel", extract_start)
    if extract_start < 0 or extract_end < 0:
        raise RuntimeError("بخش _extract_channel در src/youtube_channels.py پیدا نشد.")
    resolver = source[extract_start:extract_end]
    if "_common_options()" in resolver or "yt_dlp.YoutubeDL" in resolver:
        raise RuntimeError("مسیر مستقیم/تعریف‌نشده yt-dlp در _extract_channel باقی مانده است.")
    if "_run_ytdlp(" not in resolver:
        raise RuntimeError("_extract_channel از wrapper مشترک _run_ytdlp استفاده نمی‌کند.")
    if '"noplaylist": False' not in resolver and "'noplaylist': False" not in resolver:
        raise RuntimeError("noplaylist=False در استخراج کانال تنظیم نشده است.")
    return source


RUBIKA_UPLOAD_HELPERS = '''async def _upload_rubika_file_id(bot, file_path: Path, file_type: str, request: dict) -> str:
    """Upload with MAXRubika 1.22.1's public file= signature and cache file_id."""
    existing = str(request.get("rubika_uploaded_file_id") or "").strip()
    if existing:
        return existing
    if not file_path.is_file() or file_path.stat().st_size <= 0:
        raise FileNotFoundError("فایل خروجی برای آپلود روبیکا وجود ندارد یا خالی است.")

    last_error: BaseException | None = None
    delays = (2, 5, 10, 20)
    for attempt in range(len(delays) + 1):
        try:
            file_id = await _call_api(
                bot.upload_file,
                file=str(file_path),
                file_name=file_path.name,
                file_type=file_type,
            )
            if isinstance(file_id, dict):
                file_id = file_id.get("file_id") or (file_id.get("data") or {}).get("file_id")
            if not file_id:
                raise RuntimeError("MAXRubika upload_file شناسه file_id برنگرداند.")
            request["rubika_uploaded_file_id"] = str(file_id)
            logger.info(
                "Rubika upload completed: type=%s bytes=%s attempt=%s",
                file_type, file_path.stat().st_size, attempt + 1,
            )
            return str(file_id)
        except Exception as exc:
            last_error = exc
            if attempt >= len(delays) or not _is_transient_rubika_upload_error(exc):
                raise
            wait = delays[attempt]
            logger.warning(
                "Rubika media upload failed (%s/%s): %s; retrying in %ss",
                attempt + 1, len(delays) + 1, _safe_rubika_exception_detail(exc, 220), wait,
            )
            await asyncio.sleep(wait)
    raise RuntimeError("آپلود روبیکا پس از چند تلاش ناموفق بود.") from last_error


async def _send_uploaded_rubika_media(
    bot, chat_id: str, file_id: str, file_type: str, file_name: str, caption: str
):
    """Send an already uploaded file by file_id; do not upload it a second time."""
    return await _call_api(
        bot.send_file,
        chat_id=chat_id,
        file_id=file_id,
        file_type=file_type,
        text=caption[:2000],
        file_name=file_name,
    )


'''


def patch_rubika(source: str) -> str:
    """Fix legacy url= upload call, enforce moderation for owners and add stage logs."""
    upload_start = source.find("async def _upload_rubika_file_id(")
    choice_start = source.find("async def _download_choice(", upload_start)
    if upload_start < 0 or choice_start < 0:
        raise RuntimeError("توابع آپلود/دانلود روبیکا در src/rubika.py پیدا نشدند.")
    helper_region = source[upload_start:choice_start]
    if re.search(r"bot\.upload_file\s*,\s*url\s*=", helper_region) or "url=upload_url" in helper_region:
        source = source[:upload_start] + RUBIKA_UPLOAD_HELPERS + source[choice_start:]

    # A moderation bypass for the configured owner is never allowed.
    source = source.replace(
        'if media_type == "video" and not bool(request.get("is_owner", False)):',
        'if media_type == "video":',
    )
    source = source.replace(
        'if media_type == "video" and request.get("is_owner") is not True:',
        'if media_type == "video":',
    )

    choice_start = source.find("async def _download_choice(")
    choice_end = source.find("\ndef _broadcast_confirmation_keypad", choice_start)
    if choice_start < 0 or choice_end < 0:
        raise RuntimeError("مرز تابع _download_choice قابل تشخیص نیست.")
    region = source[choice_start:choice_end]

    if 'Rubika delivery selected:' not in region:
        anchor = '''    request["processing"] = True
    await _send_text(bot, chat_id, "⏳ در حال دانلود و آماده‌سازی فایل…")
'''
        replacement = '''    request["processing"] = True
    logger.info(
        "Rubika delivery selected: media_type=%s quality=%s",
        media_type, selected,
    )
    await _send_text(bot, chat_id, "⏳ در حال دانلود و آماده‌سازی فایل…")
'''
        if anchor not in region:
            raise RuntimeError("نقطه شروع پردازش دانلود روبیکا برای ثبت گزارش پیدا نشد.")
        region = region.replace(anchor, replacement, 1)

    video_download = '''                if media_type == "video":
                    output = await asyncio.to_thread(download_video, request["url"], selected, tmp)
                    quality_label = f"{selected}p"
                    file_type = "Video"
'''
    video_download_logged = '''                if media_type == "video":
                    logger.info("Rubika video download started: quality=%sp", selected)
                    output = await asyncio.to_thread(download_video, request["url"], selected, tmp)
                    logger.info("Rubika video download completed: bytes=%s extension=%s", output.stat().st_size, output.suffix.lower())
                    quality_label = f"{selected}p"
                    file_type = "Video"
'''
    if video_download in region:
        region = region.replace(video_download, video_download_logged, 1)

    audio_download = '''                else:
                    output = await asyncio.to_thread(download_audio, request["url"], tmp, selected)
                    quality_label = f"MP3 {selected} kbps"
                    file_type = "Music"
'''
    audio_download_logged = '''                else:
                    logger.info("Rubika audio download started: quality=%s kbps", selected)
                    output = await asyncio.to_thread(download_audio, request["url"], tmp, selected)
                    logger.info("Rubika audio download completed: bytes=%s extension=%s", output.stat().st_size, output.suffix.lower())
                    quality_label = f"MP3 {selected} kbps"
                    file_type = "Music"
'''
    if audio_download in region:
        region = region.replace(audio_download, audio_download_logged, 1)

    moderate_anchor = '''                    allowed, moderation_detail = await asyncio.to_thread(moderate_video_file, output)
'''
    moderate_replacement = '''                    moderation_started = time.monotonic()
                    logger.info("Rubika OpenModerate screening started: bytes=%s", output.stat().st_size)
                    allowed, moderation_detail = await asyncio.to_thread(moderate_video_file, output)
                    logger.info(
                        "Rubika OpenModerate screening returned: allowed=%s elapsed=%.1fs detail=%s",
                        allowed, time.monotonic() - moderation_started, str(moderation_detail)[:160],
                    )
'''
    if moderate_anchor in region and "Rubika OpenModerate screening started:" not in region:
        region = region.replace(moderate_anchor, moderate_replacement, 1)

    upload_anchor = '''            file_id = await _upload_rubika_file_id(bot, saved_path, file_type, request)
            await _send_uploaded_rubika_media(
'''
    upload_replacement = '''            logger.info(
                "Rubika media upload starting: type=%s bytes=%s extension=%s",
                file_type, Path(saved_path).stat().st_size, Path(saved_path).suffix.lower(),
            )
            file_id = await _upload_rubika_file_id(bot, saved_path, file_type, request)
            logger.info("Rubika media upload returned file_id; sending media message now.")
            await _send_uploaded_rubika_media(
'''
    if upload_anchor in region and "Rubika media upload starting:" not in region:
        region = region.replace(upload_anchor, upload_replacement, 1)

    source = source[:choice_start] + region + source[choice_end:]
    # The patched upload API must not pass the obsolete url= keyword.
    upload_start = source.find("async def _upload_rubika_file_id(")
    choice_start = source.find("async def _download_choice(", upload_start)
    upload_region = source[upload_start:choice_start]
    if re.search(r"bot\.upload_file\s*,\s*url\s*=", upload_region) or "url=upload_url" in upload_region:
        raise RuntimeError("پارامتر قدیمی url= هنوز در آپلودر روبیکا وجود دارد.")
    if 'if media_type == "video":' not in region or "moderate_video_file" not in region:
        raise RuntimeError("بررسی محتوایی اجباری برای همه ویدیوهای روبیکا برقرار نشد.")
    return source


def patch_moderation(source: str) -> str:
    """Keep fail-closed moderation and log model-load vs inference timing."""
    if "import time" not in source:
        source = source.replace("import os\n", "import os\nimport time\n", 1)
    old = '''        result = _moderator().analyze_video(
            str(video),
            fps=max(0.5, min(4.0, fps)),
            min_frames=1,
            max_duration=max_seconds,
            stop_on_violation=True,
        )
'''
    new = '''        load_started = time.monotonic()
        logger.info("OpenModerate model loading started: bytes=%s", video.stat().st_size)
        moderator = _moderator()
        scan_started = time.monotonic()
        logger.info(
            "OpenModerate model ready in %.1fs; frame analysis starting at fps=%s max_duration=%s",
            scan_started - load_started, max(0.5, min(4.0, fps)), max_seconds,
        )
        result = moderator.analyze_video(
            str(video),
            fps=max(0.5, min(4.0, fps)),
            min_frames=1,
            max_duration=max_seconds,
            stop_on_violation=True,
        )
        logger.info("OpenModerate frame analysis returned in %.1fs", time.monotonic() - scan_started)
'''
    if old in source:
        source = source.replace(old, new, 1)
    elif "OpenModerate frame analysis returned in" not in source:
        raise RuntimeError("فراخوانی analyze_video در src/moderation.py با الگوی مورد انتظار متفاوت است.")
    return source


def apply() -> bool:
    changed = False
    operations = (
        ("src/downloader.py", patch_downloader),
        ("src/youtube_channels.py", patch_channels),
        ("src/rubika.py", patch_rubika),
        ("src/moderation.py", patch_moderation),
    )
    for relative, patch in operations:
        old = read_required(relative)
        new = patch(old)
        changed |= write_if_changed(relative, old, new)
    print("TLP v3.5 quality/channel/Rubika patch applied; user data and secrets were not touched.")
    return changed


if __name__ == "__main__":
    apply()
