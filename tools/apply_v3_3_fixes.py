#!/usr/bin/env python3
"""Apply TLP Downloader v3.3 fixes to the current D repository checkout.

This updater is intentionally patch-based: it edits only the Rubika sender,
OpenModerate error reporting, YouTube channel resolver, GitHub Actions
workflows and .gitignore. It does not touch tokens, secrets, State, databases,
downloads or repository data.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import textwrap

ROOT = Path.cwd()


def read_required(relative: str) -> str:
    path = ROOT / relative
    if not path.is_file():
        raise SystemExit(f"فایل موردنیاز پیدا نشد: {relative}")
    return path.read_text(encoding="utf-8")


def write_text(relative: str, content: str) -> None:
    path = ROOT / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def replace_region(source: str, start_marker: str, end_marker: str, replacement: str, label: str) -> str:
    start = source.find(start_marker)
    if start < 0:
        raise RuntimeError(f"نقطه شروع بخش {label} در سورس پیدا نشد؛ فایل ناشناخته است.")
    end = source.find(end_marker, start + len(start_marker))
    if end < 0:
        raise RuntimeError(f"نقطه پایان بخش {label} در سورس پیدا نشد؛ فایل ناشناخته است.")
    return source[:start] + replacement.rstrip() + "\n\n" + source[end:]


RUBIKA_UPLOAD_BLOCK = r'''_TRANSIENT_RUBIKA_UPLOAD_MARKERS = (
    "server_error", "server error", "badgateway", "bad gateway",
    "timeout", "timed out", "temporarily unavailable",
    "http_500", "http_502", "http_503", "http_504",
    "status 500", "status 502", "status 503", "status 504",
)


def _is_transient_rubika_upload_error(exc: BaseException) -> bool:
    text = f"{type(exc).__name__}: {exc}".casefold()
    return isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError, OSError)) or any(
        marker in text for marker in _TRANSIENT_RUBIKA_UPLOAD_MARKERS
    )


def _safe_rubika_exception_detail(exc: BaseException, limit: int = 420) -> str:
    detail = f"{type(exc).__name__}: {str(exc or '').strip()}"
    for key in ("RUBIKA_TOKEN", "TOKEN", "ALL_FILE_TOKEN", "YOUTUBE_COOKIES", "YOUTUBE_PROXY"):
        secret = (os.getenv(key) or "").strip()
        if secret and len(secret) >= 6:
            detail = detail.replace(secret, "[REDACTED]")
    detail = " ".join(detail.replace("\r", " ").replace("\n", " ").split())
    return detail[:limit] or type(exc).__name__


def _rubika_error_for_user(exc: BaseException) -> str:
    detail = _safe_rubika_exception_detail(exc)
    lowered = detail.casefold()
    if "server_error" in lowered or "server error" in lowered or "http_500" in lowered:
        explanation = "سرور آپلود روبیکا خطای داخلی ۵۰۰ (SERVER_ERROR) برگرداند. فایل دانلودشده حفظ شده؛ همان کیفیت را دوباره انتخاب کن تا آپلود دوباره امتحان شود."
    elif "badgateway" in lowered or "bad gateway" in lowered or "http_502" in lowered:
        explanation = "درگاه آپلود روبیکا موقتاً پاسخ معتبر نداد (۵۰۲). فایل در مخزن محلی حفظ شده؛ همان کیفیت را دوباره انتخاب کن."
    elif "timeout" in lowered or "timed out" in lowered:
        explanation = "ارسال فایل به روبیکا از مهلت پاسخ گذشت (Timeout). فایل دانلودشده حفظ شده؛ همان کیفیت را دوباره انتخاب کن."
    elif "unexpected keyword argument 'url'" in lowered:
        explanation = "ناسازگاری پارامترهای UploadFile در MAXRubika؛ این نسخه اصلاح شده و نباید دیگر رخ دهد."
    else:
        try:
            friendly = friendly_download_error(exc)
        except Exception:
            friendly = "عملیات دانلود یا ارسال روبیکا ناموفق بود."
        explanation = str(friendly or "عملیات دانلود یا ارسال روبیکا ناموفق بود.")
    return f"{explanation}\nجزئیات فنی: {detail}"


async def _upload_rubika_file_id(bot, file_path: Path, file_type: str, request: dict) -> str:
    """Upload with the documented MAXRubika 1.22.1 signature.

    Bot.upload_file() requests its own upload URL internally. Passing `url=`
    here is invalid and caused the exact TypeError in the uploaded log.
    """
    existing = str(request.get("rubika_uploaded_file_id") or "").strip()
    if existing:
        return existing
    if not file_path.is_file() or file_path.stat().st_size <= 0:
        raise FileNotFoundError("فایل خروجی برای آپلود روبیکا وجود ندارد یا خالی است.")

    last_error: BaseException | None = None
    delays = (2, 5, 10, 20)
    for attempt in range(len(delays) + 1):
        try:
            # Correct API: upload_file internally calls request_send_file.
            file_id = await _call_api(
                bot.upload_file,
                file=str(file_path),
                file_name=file_path.name,
                file_type=file_type,
            )
            if isinstance(file_id, dict):
                file_id = (file_id.get("file_id") or
                           (file_id.get("data") or {}).get("file_id"))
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
    """Send the pre-uploaded media by file_id; do not upload it a second time."""
    return await _call_api(
        bot.send_file,
        chat_id=chat_id,
        file_id=file_id,
        file_type=file_type,
        text=caption[:2000],
        file_name=file_name,
    )
'''

RUBIKA_ERROR_CATCH = r'''        request["processing"] = False
        error_text = _rubika_error_for_user(exc)
        await _send_text(
            bot,
            chat_id,
            "❌ دانلود یا ارسال ناموفق بود:\n" + error_text[:1100]
            + "\n\nبا انتخاب دوباره همان کیفیت، فایل از مخزن محلی استفاده می‌شود و رکورد تکراری ساخته نمی‌شود.",
            chat_keypad=_main_chat_keypad(),
        )'''

CHANNEL_RESOLVER_BLOCK = r'''def _parse_channel_reference(reference: str) -> tuple[str | None, str | None]:
    """Return (channel_id, handle) from @handle, channel URL, or UC... ID."""
    from urllib.parse import urlparse

    value = (reference or "").strip()
    if not value:
        raise ValueError("شناسه کانال خالی است.")
    if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", value):
        return value, None

    if value.startswith("@") and re.fullmatch(r"@[A-Za-z0-9._-]{2,100}", value):
        return None, value[1:].casefold()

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
        options = _common_options()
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
'''

TELEGRAM_WORKFLOW = r'''name: Telegram Bot

on:
  workflow_dispatch:
  schedule:
    - cron: '0 */6 * * *'

permissions:
  contents: write

concurrency:
  group: telegram-bot-${{ github.ref }}
  cancel-in-progress: false

jobs:
  run-bot:
    name: Run Telegram and Rubika bots
    runs-on: ubuntu-24.04
    timeout-minutes: 350
    env:
      TOKEN: ${{ secrets.TOKEN }}
      RUBIKA_TOKEN: ${{ secrets.RUBIKA_TOKEN }}
      RUBIKA_OWNER_USERNAME: ${{ secrets.RUBIKA_OWNER_USERNAME || 'Lord_Phantom' }}
      ADMIN: ${{ secrets.ADMIN }}
      OWNER_USERNAME: ${{ secrets.OWNER_USERNAME || 'TheLord_Darkness' }}
      DB_PATH: data/users.db
      ALL_FILE_TOKEN: ${{ secrets.ALL_FILE_TOKEN }}
      ALL_FILE_REPO: ${{ secrets.ALL_FILE_REPO }}
      BOT_FILE_PREFIX: '@TLP_DownloaderBot'
      YOUTUBE_CHANNEL_POLL_SECONDS: '600'
      YOUTUBE_PROXY: ${{ secrets.YOUTUBE_PROXY }}
      PYTHONUNBUFFERED: '1'
      PIP_CACHE_DIR: ${{ github.workspace }}/library/pip-cache
      DENO_DIR: ${{ github.workspace }}/library/deno-cache
      OPENMODERATE_CACHE_DIR: ${{ github.workspace }}/library/openmoderate
      TORCH_HOME: ${{ github.workspace }}/library/torch
      HF_HOME: ${{ github.workspace }}/library/huggingface
      XDG_CACHE_HOME: ${{ github.workspace }}/library/cache
      FFMPEG_BINARY: ${{ github.workspace }}/library/bin/ffmpeg
      FFPROBE_BINARY: ${{ github.workspace }}/library/bin/ffprobe
      OPENMODERATE_PRESET: balanced
      OPENMODERATE_VIDEO_FPS: '4.0'
      OPENMODERATE_MAX_VIDEO_SECONDS: '1800'
      OPENMODERATE_MAX_VIDEO_BYTES: '104857600'
      BOT_MODE: ${{ secrets.RUBIKA_TOKEN != '' && 'rubika' || 'telegram' }}

    steps:
      - name: دریافت سورس پروژه
        uses: actions/checkout@v7
        with:
          persist-credentials: true

      - name: راه‌اندازی Python
        uses: actions/setup-python@v7
        with:
          python-version: '3.12.16'

      - name: ایجاد پوشه library
        run: mkdir -p library/bin library/pip-cache library/deno-cache library/openmoderate library/torch library/huggingface library/cache

      # Restore the complete Rubika environment first; if unavailable, fall back
      # to the smaller base environment. Cache keys include run ID because Actions
      # caches are immutable; restore prefixes select the most recent completed run.
      - name: بازیابی محیط Python نصب‌شده از library
        id: python-cache
        uses: actions/cache/restore@v4
        with:
          path: |
            library/venv-bot
            library/pip-cache
          key: tlp-v33-python-bot-${{ runner.os }}-ubuntu24-py312.16-${{ env.BOT_MODE }}-${{ hashFiles('requirements-rubika.txt') }}-${{ github.run_id }}
          restore-keys: |
            tlp-v33-python-bot-${{ runner.os }}-ubuntu24-py312.16-${{ env.BOT_MODE }}-${{ hashFiles('requirements-rubika.txt') }}-
            tlp-v33-python-bot-${{ runner.os }}-ubuntu24-py312.16-base-

      - name: بررسی نسخه‌های اصلی و نصب فقط در صورت نیاز
        id: python-base-install
        shell: bash
        run: |
          set -euo pipefail
          VENV="$GITHUB_WORKSPACE/library/venv-bot"
          MARKER="$VENV/.tlp-base-installed"
          HASH="$(sha256sum requirements.txt | awk '{print $1}')"
          READY=false
          if [ -x "$VENV/bin/python" ] && [ -f "$MARKER" ] && [ "$(cat "$MARKER")" = "$HASH" ]; then
            if "$VENV/bin/python" - <<'PY'
          import importlib.metadata as m
          import aiogram, yt_dlp, jdatetime, cryptography, PIL, maxrubika
          assert m.version('maxrubika') == '1.22.1'
          assert m.version('yt-dlp') == '2026.12.06'
          PY
            then READY=true; fi
          fi
          if [ "$READY" = true ]; then
            echo "کتابخانه‌های پایه و نسخه‌ها تأیید شدند؛ نصب مجدد رد شد."
            echo "save_required=false" >> "$GITHUB_OUTPUT"
          else
            echo "محیط پایه موجود نیست یا نسخه آن تغییر کرده؛ فقط کتابخانه‌های پایه نصب می‌شوند."
            rm -rf "$VENV"
            python -m venv "$VENV"
            "$VENV/bin/python" -m pip install --upgrade pip
            "$VENV/bin/python" -m pip install -r requirements.txt
            "$VENV/bin/python" -m pip check
            "$VENV/bin/python" - <<'PY'
          import importlib.metadata as m
          import aiogram, yt_dlp, jdatetime, cryptography, PIL, maxrubika
          assert m.version('maxrubika') == '1.22.1'
          assert m.version('yt-dlp') == '2026.12.06'
          PY
            printf '%s' "$HASH" > "$MARKER"
            echo "save_required=true" >> "$GITHUB_OUTPUT"
          fi
          echo "$VENV/bin" >> "$GITHUB_PATH"

      # Save base packages immediately. Even if a later Rubika/model step is
      # cancelled, the next run can restore these already-installed libraries.
      - name: ذخیره فوری کتابخانه‌های پایه در library
        if: ${{ steps.python-base-install.outputs.save_required == 'true' }}
        uses: actions/cache/save@v4
        with:
          path: |
            library/venv-bot
            library/pip-cache
          key: tlp-v33-python-bot-${{ runner.os }}-ubuntu24-py312.16-base-${{ github.run_id }}

      - name: نصب OpenModerate و وابستگی‌های روبیکا فقط در صورت نیاز
        id: python-rubika-install
        if: ${{ env.RUBIKA_TOKEN != '' }}
        shell: bash
        run: |
          set -euo pipefail
          VENV="$GITHUB_WORKSPACE/library/venv-bot"
          MARKER="$VENV/.tlp-rubika-installed"
          HASH="$(sha256sum requirements-rubika.txt | awk '{print $1}')"
          READY=false
          if [ -f "$MARKER" ] && [ "$(cat "$MARKER")" = "$HASH" ]; then
            if "$VENV/bin/python" - <<'PY'
          import importlib.metadata as m
          import maxrubika, openmoderate, torch, torchvision, cv2
          assert m.version('openmoderate') == '1.1.7'
          assert m.version('maxrubika') == '1.22.1'
          PY
            then READY=true; fi
          fi
          if [ "$READY" = true ]; then
            echo "OpenModerate/Torch و MAXRubika با نسخه صحیح نصب هستند؛ نصب مجدد رد شد."
            echo "save_required=false" >> "$GITHUB_OUTPUT"
          else
            echo "وابستگی‌های اختصاصی روبیکا یا OpenModerate موجود نیستند؛ نصب انجام می‌شود."
            "$VENV/bin/python" -m pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu
            "$VENV/bin/python" -m pip install -r requirements-rubika.txt
            "$VENV/bin/python" -m pip check
            "$VENV/bin/python" - <<'PY'
          import importlib.metadata as m
          import maxrubika, openmoderate, torch, torchvision, cv2
          assert m.version('openmoderate') == '1.1.7'
          assert m.version('maxrubika') == '1.22.1'
          PY
            printf '%s' "$HASH" > "$MARKER"
            echo "save_required=true" >> "$GITHUB_OUTPUT"
          fi

      - name: ذخیره فوری OpenModerate و کتابخانه‌های روبیکا در library
        if: ${{ env.RUBIKA_TOKEN != '' && steps.python-rubika-install.outputs.save_required == 'true' }}
        uses: actions/cache/save@v4
        with:
          path: |
            library/venv-bot
            library/pip-cache
          key: tlp-v33-python-bot-${{ runner.os }}-ubuntu24-py312.16-rubika-${{ hashFiles('requirements-rubika.txt') }}-${{ github.run_id }}

      - name: بازیابی FFmpeg و FFprobe از library
        id: ffmpeg-cache
        uses: actions/cache/restore@v4
        with:
          path: |
            library/bin/ffmpeg
            library/bin/ffprobe
            library/bin/.ffmpeg-version
            library/bin/.ffprobe-version
          key: tlp-v33-ffmpeg-${{ runner.os }}-${{ github.run_id }}
          restore-keys: |
            tlp-v33-ffmpeg-${{ runner.os }}-

      - name: نصب FFmpeg فقط اگر در library موجود نباشد
        id: ffmpeg-install
        shell: bash
        run: |
          set -euo pipefail
          mkdir -p library/bin
          if [ -x library/bin/ffmpeg ] && [ -x library/bin/ffprobe ] \
             && [ -s library/bin/.ffmpeg-version ] && [ -s library/bin/.ffprobe-version ] \
             && [ "$(library/bin/ffmpeg -version 2>/dev/null | head -n 1)" = "$(cat library/bin/.ffmpeg-version)" ] \
             && [ "$(library/bin/ffprobe -version 2>/dev/null | head -n 1)" = "$(cat library/bin/.ffprobe-version)" ]; then
            echo "نسخه‌های FFmpeg و FFprobe با نشانگر نصب در library تطبیق دارند؛ نصب رد شد."
            echo "save_required=false" >> "$GITHUB_OUTPUT"
          else
            if command -v ffmpeg >/dev/null 2>&1 && command -v ffprobe >/dev/null 2>&1; then
              echo "FFmpeg روی Runner موجود است؛ دانلود/نصب سیستمی رد و فقط در library کپی می‌شود."
            else
              sudo apt-get update
              sudo apt-get install -y ffmpeg
            fi
            install -m 0755 "$(command -v ffmpeg)" library/bin/ffmpeg
            install -m 0755 "$(command -v ffprobe)" library/bin/ffprobe
            library/bin/ffmpeg -version | head -n 1 | tee library/bin/.ffmpeg-version
            library/bin/ffprobe -version | head -n 1 | tee library/bin/.ffprobe-version
            echo "save_required=true" >> "$GITHUB_OUTPUT"
          fi

      - name: ذخیره فوری FFmpeg و FFprobe در library
        if: ${{ steps.ffmpeg-install.outputs.save_required == 'true' }}
        uses: actions/cache/save@v4
        with:
          path: |
            library/bin/ffmpeg
            library/bin/ffprobe
            library/bin/.ffmpeg-version
            library/bin/.ffprobe-version
          key: tlp-v33-ffmpeg-${{ runner.os }}-${{ github.run_id }}

      - name: بازیابی Deno از library
        id: deno-cache
        uses: actions/cache/restore@v4
        with:
          path: |
            library/bin/deno
            library/bin/.deno-version
            library/deno-cache
          key: tlp-v33-deno-${{ runner.os }}-${{ github.run_id }}
          restore-keys: |
            tlp-v33-deno-${{ runner.os }}-

      - name: بررسی نسخه Deno موجود در library
        id: deno-check
        shell: bash
        run: |
          mkdir -p library/bin library/deno-cache
          if [ -x library/bin/deno ] && [ -s library/bin/.deno-version ] \
             && [ "$(library/bin/deno --version 2>/dev/null | head -n 1)" = "$(cat library/bin/.deno-version)" ] \
             && library/bin/deno --version 2>/dev/null | head -n 1 | grep -Eq '^deno 2\.'; then
            echo "ready=true" >> "$GITHUB_OUTPUT"
            echo "Deno از library بازیابی شد؛ نصب رد شد."
          else
            echo "ready=false" >> "$GITHUB_OUTPUT"
          fi

      - name: نصب Deno فقط در صورت نبود نسخه سالم در library
        if: ${{ steps.deno-check.outputs.ready != 'true' }}
        uses: denoland/setup-deno@v2
        with:
          deno-version: v2.x

      - name: ذخیره فوری Deno در library
        id: deno-install
        shell: bash
        run: |
          set -euo pipefail
          if [ "${{ steps.deno-check.outputs.ready }}" = "true" ]; then
            echo "save_required=false" >> "$GITHUB_OUTPUT"
          else
            install -m 0755 "$(command -v deno)" library/bin/deno
            library/bin/deno --version | head -n 1 | tee library/bin/.deno-version
            echo "save_required=true" >> "$GITHUB_OUTPUT"
          fi
          echo "$GITHUB_WORKSPACE/library/bin" >> "$GITHUB_PATH"

      - name: ذخیره کش Deno بلافاصله پس از نصب
        if: ${{ steps.deno-install.outputs.save_required == 'true' }}
        uses: actions/cache/save@v4
        with:
          path: |
            library/bin/deno
            library/bin/.deno-version
            library/deno-cache
          key: tlp-v33-deno-${{ runner.os }}-${{ github.run_id }}

      - name: بازیابی وزن‌های OpenModerate از library
        if: ${{ env.RUBIKA_TOKEN != '' }}
        id: model-cache
        uses: actions/cache/restore@v4
        with:
          path: |
            library/openmoderate
            library/torch
            library/huggingface
            library/cache
          key: tlp-v33-openmoderate-${{ runner.os }}-${{ hashFiles('requirements-rubika.txt') }}-${{ github.run_id }}
          restore-keys: |
            tlp-v33-openmoderate-${{ runner.os }}-${{ hashFiles('requirements-rubika.txt') }}-

      - name: بررسی کش واقعی مدل OpenModerate
        if: ${{ env.RUBIKA_TOKEN != '' }}
        id: model-check
        shell: bash
        run: |
          MARKER="$GITHUB_WORKSPACE/library/openmoderate/.tlp-model-ready"
          PY="$GITHUB_WORKSPACE/library/venv-bot/bin/python"
          if [ -f "$MARKER" ] && "$PY" -c 'import openmoderate, torch, torchvision, cv2' >/dev/null 2>&1; then
            echo "ready=true" >> "$GITHUB_OUTPUT"
            echo "وزن‌های مدل OpenModerate قبلاً واقعاً بارگذاری شده‌اند؛ warm-up رد شد."
          else
            echo "ready=false" >> "$GITHUB_OUTPUT"
          fi

      - name: بارگذاری واقعی مدل OpenModerate فقط در صورت نبود کش سالم
        if: ${{ env.RUBIKA_TOKEN != '' && steps.model-check.outputs.ready != 'true' }}
        id: model-warm
        continue-on-error: true
        shell: bash
        run: |
          set -euo pipefail
          echo "ready=false" >> "$GITHUB_OUTPUT"
          mkdir -p library/openmoderate library/torch library/huggingface library/cache
          sample="$RUNNER_TEMP/tlp-openmoderate-warmup.mp4"
          library/bin/ffmpeg -hide_banner -loglevel error -y -f lavfi -i "color=c=black:s=160x90:r=2" -t 2 -an -c:v libx264 -pix_fmt yuv420p -movflags +faststart "$sample"
          "$GITHUB_WORKSPACE/library/venv-bot/bin/python" - "$sample" <<'PY'
          import os, sys
          from pathlib import Path
          from openmoderate import Moderator
          sample = Path(sys.argv[1])
          moderator = Moderator(preset="balanced", categories=["nudity", "sexual_activity"])
          result = moderator.analyze_video(str(sample), fps=1.0, min_frames=1, max_duration=2, stop_on_violation=True)
          safe = result.get("is_safe") if isinstance(result, dict) else getattr(result, "is_safe", None)
          if safe is None:
              raise RuntimeError("OpenModerate warm-up did not return is_safe; model weights are not confirmed loaded")
          marker = Path(os.environ["OPENMODERATE_CACHE_DIR"]) / ".tlp-model-ready"
          marker.parent.mkdir(parents=True, exist_ok=True)
          marker.write_text("openmoderate=1.1.7;balanced;nudity,sexual_activity;analyze_video_warmup=ok\n", encoding="utf-8")
          print("OpenModerate model actually analyzed a sample video; cache marker written.")
          PY
          echo "ready=true" >> "$GITHUB_OUTPUT"

      # This save is immediately after actual inference, not after Moderator() construction.
      - name: ذخیره فوری وزن‌های بارگذاری‌شده OpenModerate در library
        if: ${{ env.RUBIKA_TOKEN != '' && steps.model-warm.outputs.ready == 'true' }}
        uses: actions/cache/save@v4
        with:
          path: |
            library/openmoderate
            library/torch
            library/huggingface
            library/cache
          key: tlp-v33-openmoderate-${{ runner.os }}-${{ hashFiles('requirements-rubika.txt') }}-${{ github.run_id }}

      - name: بازیابی دیتابیس کاربران تلگرام
        uses: actions/cache@v6
        with:
          path: data/users.db
          key: telegram-users-${{ github.ref_name }}-${{ github.run_id }}
          restore-keys: |
            telegram-users-${{ github.ref_name }}-

      - name: آماده‌سازی امن کوکی یوتیوب (اختیاری)
        env:
          YOUTUBE_COOKIES: ${{ secrets.YOUTUBE_COOKIES }}
        run: |
          set -euo pipefail
          cookie_file="$RUNNER_TEMP/youtube-cookies.txt"
          if [ -n "${YOUTUBE_COOKIES:-}" ]; then
            umask 077
            printf '%s' "$YOUTUBE_COOKIES" > "$cookie_file"
            python - "$cookie_file" <<'PY'
          import sys
          from pathlib import Path
          path = Path(sys.argv[1])
          with path.open('r', encoding='utf-8-sig') as stream:
              header = stream.readline().strip()
              rest = stream.read()
          if header not in {'# Netscape HTTP Cookie File', '# HTTP Cookie File'} or not any(line.strip() and not line.lstrip().startswith('#') for line in rest.splitlines()):
              raise SystemExit('Secret YOUTUBE_COOKIES باید یک فایل Netscape کامل و دارای کوکی واقعی باشد.')
          PY
            echo "YOUTUBE_COOKIES_FILE=$cookie_file" >> "$GITHUB_ENV"
            echo 'کوکی یوتیوب به‌صورت موقت آماده شد.'
          else
            echo 'Secret YOUTUBE_COOKIES تنظیم نشده؛ درخواست بدون کوکی انجام می‌شود.'
          fi

      - name: بررسی تنظیمات اصلی
        run: |
          test -n "$TOKEN" || (echo 'Secret TOKEN تنظیم نشده است.' && exit 1)
          test -n "$OWNER_USERNAME" || (echo 'OWNER_USERNAME تنظیم نشده است.' && exit 1)
          if [ -z "${RUBIKA_TOKEN:-}" ]; then echo 'ربات روبیکا فعال نیست؛ فقط تلگرام اجرا خواهد شد.'; else echo 'تلگرام و روبیکا فعال هستند.'; fi

      - name: اجرای ربات‌ها و پایش کانال‌ها با Python داخل library
        run: '"$GITHUB_WORKSPACE/library/venv-bot/bin/python" main.py'

      - name: حذف فایل موقت کوکی
        if: always()
        run: rm -f "$RUNNER_TEMP/youtube-cookies.txt"
'''

YOUTUBE_WORKFLOW = r'''name: YouTube Downloader

on:
  workflow_dispatch:
    inputs:
      url:
        description: 'لینک ویدیوی یوتیوب'
        required: true
        type: string
      quality:
        description: 'حداکثر کیفیت دانلود'
        required: true
        type: choice
        default: '720'
        options: ['144', '240', '360', '480', '540', '720', '1080', '1440', '2160', '4320']

permissions:
  contents: write

jobs:
  download:
    name: Download YouTube video
    runs-on: ubuntu-24.04
    timeout-minutes: 120
    env:
      PYTHONUNBUFFERED: '1'
      PIP_CACHE_DIR: ${{ github.workspace }}/library/pip-cache
      DENO_DIR: ${{ github.workspace }}/library/deno-cache
      FFMPEG_BINARY: ${{ github.workspace }}/library/bin/ffmpeg
      FFPROBE_BINARY: ${{ github.workspace }}/library/bin/ffprobe
      YOUTUBE_PROXY: ${{ secrets.YOUTUBE_PROXY }}

    steps:
      - name: دریافت سورس پروژه
        uses: actions/checkout@v7
        with:
          persist-credentials: true

      - name: راه‌اندازی Python
        uses: actions/setup-python@v7
        with:
          python-version: '3.12.16'

      - name: ایجاد پوشه library
        run: mkdir -p library/bin library/pip-cache library/deno-cache

      - name: بازیابی محیط دانلودر نصب‌شده از library
        id: python-cache
        uses: actions/cache/restore@v4
        with:
          path: |
            library/venv-download
            library/pip-cache
          key: tlp-v33-python-download-${{ runner.os }}-ubuntu24-py312.16-${{ hashFiles('requirements.txt') }}-${{ github.run_id }}
          restore-keys: |
            tlp-v33-python-download-${{ runner.os }}-ubuntu24-py312.16-${{ hashFiles('requirements.txt') }}-

      - name: بررسی نسخه‌ها و نصب فقط در صورت نیاز
        id: python-install
        shell: bash
        run: |
          set -euo pipefail
          VENV="$GITHUB_WORKSPACE/library/venv-download"
          MARKER="$VENV/.tlp-installed"
          HASH="$(sha256sum requirements.txt | awk '{print $1}')"
          READY=false
          if [ -x "$VENV/bin/python" ] && [ -f "$MARKER" ] && [ "$(cat "$MARKER")" = "$HASH" ]; then
            if "$VENV/bin/python" - <<'PY'
          import importlib.metadata as m
          import aiogram, yt_dlp, jdatetime, cryptography, PIL
          assert m.version('yt-dlp') == '2026.12.06'
          PY
            then READY=true; fi
          fi
          if [ "$READY" = true ]; then
            echo "کتابخانه‌های دانلودر و نسخه‌ها تأیید شدند؛ نصب مجدد رد شد."
            echo "save_required=false" >> "$GITHUB_OUTPUT"
          else
            rm -rf "$VENV"
            python -m venv "$VENV"
            "$VENV/bin/python" -m pip install --upgrade pip
            "$VENV/bin/python" -m pip install -r requirements.txt
            "$VENV/bin/python" -m pip check
            "$VENV/bin/python" - <<'PY'
          import importlib.metadata as m
          import aiogram, yt_dlp, jdatetime, cryptography, PIL
          assert m.version('yt-dlp') == '2026.12.06'
          PY
            printf '%s' "$HASH" > "$MARKER"
            echo "save_required=true" >> "$GITHUB_OUTPUT"
          fi
          echo "$VENV/bin" >> "$GITHUB_PATH"

      - name: ذخیره فوری کتابخانه‌های دانلودر در library
        if: ${{ steps.python-install.outputs.save_required == 'true' }}
        uses: actions/cache/save@v4
        with:
          path: |
            library/venv-download
            library/pip-cache
          key: tlp-v33-python-download-${{ runner.os }}-ubuntu24-py312.16-${{ hashFiles('requirements.txt') }}-${{ github.run_id }}

      - name: بازیابی FFmpeg و FFprobe از library
        id: ffmpeg-cache
        uses: actions/cache/restore@v4
        with:
          path: |
            library/bin/ffmpeg
            library/bin/ffprobe
            library/bin/.ffmpeg-version
            library/bin/.ffprobe-version
          key: tlp-v33-ffmpeg-${{ runner.os }}-${{ github.run_id }}
          restore-keys: |
            tlp-v33-ffmpeg-${{ runner.os }}-

      - name: نصب FFmpeg فقط اگر در library موجود نباشد
        id: ffmpeg-install
        shell: bash
        run: |
          set -euo pipefail
          mkdir -p library/bin
          if [ -x library/bin/ffmpeg ] && [ -x library/bin/ffprobe ] \
             && [ -s library/bin/.ffmpeg-version ] && [ -s library/bin/.ffprobe-version ] \
             && [ "$(library/bin/ffmpeg -version 2>/dev/null | head -n 1)" = "$(cat library/bin/.ffmpeg-version)" ] \
             && [ "$(library/bin/ffprobe -version 2>/dev/null | head -n 1)" = "$(cat library/bin/.ffprobe-version)" ]; then
            echo "نسخه‌های FFmpeg و FFprobe با نشانگر نصب در library تطبیق دارند؛ نصب رد شد."
            echo "save_required=false" >> "$GITHUB_OUTPUT"
          else
            if command -v ffmpeg >/dev/null 2>&1 && command -v ffprobe >/dev/null 2>&1; then
              echo "FFmpeg روی Runner موجود است؛ نصب سیستمی رد و فقط در library کپی می‌شود."
            else
              sudo apt-get update
              sudo apt-get install -y ffmpeg
            fi
            install -m 0755 "$(command -v ffmpeg)" library/bin/ffmpeg
            install -m 0755 "$(command -v ffprobe)" library/bin/ffprobe
            library/bin/ffmpeg -version | head -n 1 | tee library/bin/.ffmpeg-version
            library/bin/ffprobe -version | head -n 1 | tee library/bin/.ffprobe-version
            echo "save_required=true" >> "$GITHUB_OUTPUT"
          fi

      - name: ذخیره فوری FFmpeg و FFprobe در library
        if: ${{ steps.ffmpeg-install.outputs.save_required == 'true' }}
        uses: actions/cache/save@v4
        with:
          path: |
            library/bin/ffmpeg
            library/bin/ffprobe
            library/bin/.ffmpeg-version
            library/bin/.ffprobe-version
          key: tlp-v33-ffmpeg-${{ runner.os }}-${{ github.run_id }}

      - name: بازیابی Deno از library
        id: deno-cache
        uses: actions/cache/restore@v4
        with:
          path: |
            library/bin/deno
            library/bin/.deno-version
            library/deno-cache
          key: tlp-v33-deno-${{ runner.os }}-${{ github.run_id }}
          restore-keys: |
            tlp-v33-deno-${{ runner.os }}-

      - name: بررسی نسخه Deno موجود در library
        id: deno-check
        shell: bash
        run: |
          mkdir -p library/bin library/deno-cache
          if [ -x library/bin/deno ] && [ -s library/bin/.deno-version ] \
             && [ "$(library/bin/deno --version 2>/dev/null | head -n 1)" = "$(cat library/bin/.deno-version)" ] \
             && library/bin/deno --version 2>/dev/null | head -n 1 | grep -Eq '^deno 2\.'; then
            echo "ready=true" >> "$GITHUB_OUTPUT"
          else
            echo "ready=false" >> "$GITHUB_OUTPUT"
          fi

      - name: نصب Deno فقط در صورت نیاز
        if: ${{ steps.deno-check.outputs.ready != 'true' }}
        uses: denoland/setup-deno@v2
        with:
          deno-version: v2.x

      - name: ذخیره فوری Deno در library
        id: deno-install
        shell: bash
        run: |
          set -euo pipefail
          if [ "${{ steps.deno-check.outputs.ready }}" = "true" ]; then
            echo "save_required=false" >> "$GITHUB_OUTPUT"
          else
            install -m 0755 "$(command -v deno)" library/bin/deno
            library/bin/deno --version | head -n 1 | tee library/bin/.deno-version
            echo "save_required=true" >> "$GITHUB_OUTPUT"
          fi
          echo "$GITHUB_WORKSPACE/library/bin" >> "$GITHUB_PATH"

      - name: ذخیره کش Deno بلافاصله پس از نصب
        if: ${{ steps.deno-install.outputs.save_required == 'true' }}
        uses: actions/cache/save@v4
        with:
          path: |
            library/bin/deno
            library/bin/.deno-version
            library/deno-cache
          key: tlp-v33-deno-${{ runner.os }}-${{ github.run_id }}

      - name: بازیابی دیتابیس کاربران تلگرام
        uses: actions/cache@v6
        with:
          path: data/users.db
          key: telegram-users-${{ github.ref_name }}-${{ github.run_id }}
          restore-keys: |
            telegram-users-${{ github.ref_name }}-

      - name: آماده‌سازی امن کوکی یوتیوب (اختیاری)
        env:
          YOUTUBE_COOKIES: ${{ secrets.YOUTUBE_COOKIES }}
        run: |
          set -euo pipefail
          cookie_file="$RUNNER_TEMP/youtube-cookies.txt"
          if [ -n "${YOUTUBE_COOKIES:-}" ]; then
            umask 077
            printf '%s' "$YOUTUBE_COOKIES" > "$cookie_file"
            python - "$cookie_file" <<'PY'
          import sys
          from pathlib import Path
          path = Path(sys.argv[1])
          with path.open('r', encoding='utf-8-sig') as stream:
              header = stream.readline().strip()
              rest = stream.read()
          if header not in {'# Netscape HTTP Cookie File', '# HTTP Cookie File'} or not any(line.strip() and not line.lstrip().startswith('#') for line in rest.splitlines()):
              raise SystemExit('Secret YOUTUBE_COOKIES باید یک فایل Netscape کامل و دارای کوکی واقعی باشد.')
          PY
            echo "YOUTUBE_COOKIES_FILE=$cookie_file" >> "$GITHUB_ENV"
          else
            echo 'Secret YOUTUBE_COOKIES تنظیم نشده؛ درخواست بدون کوکی انجام می‌شود.'
          fi

      - name: دانلود، نام‌گذاری و ثبت در downloads/data.json
        id: download
        env:
          YOUTUBE_URL: ${{ inputs.url }}
          VIDEO_QUALITY: ${{ inputs.quality }}
        run: '"$GITHUB_WORKSPACE/library/venv-download/bin/python" -m src.cli_download'

      - name: ذخیره ویدیو و data.json به‌صورت Artifact
        uses: actions/upload-artifact@v7
        with:
          name: youtube-video-${{ github.run_id }}
          path: |
            ${{ steps.download.outputs.file_path }}
            downloads/data.json
          if-no-files-found: error
          retention-days: 30

      - name: حذف فایل موقت کوکی
        if: always()
        run: rm -f "$RUNNER_TEMP/youtube-cookies.txt"
'''


def patch_rubika() -> None:
    path = ROOT / "src/rubika.py"
    source = read_required("src/rubika.py")
    if "def _rubika_error_for_user" not in source:
        source = replace_region(
            source,
            "_TRANSIENT_RUBIKA_UPLOAD_MARKERS = (",
            "async def _download_choice(",
            RUBIKA_UPLOAD_BLOCK,
            "MAXRubika upload/send helpers",
        )

    source = source.replace(
        'if media_type == "video" and not bool(request.get("is_owner", False)):',
        'if media_type == "video":',
    )
    source = source.replace(
        "# Screen videos before sending to ordinary Rubika users.",
        "# Screen every Rubika video, including owner requests; errors fail closed.",
    )
    source = source.replace(
        "# Screen videos before storing/sending to ordinary Rubika users.",
        "# Screen every Rubika video, including owner requests; errors fail closed.",
    )

    old_start = "        request[\"processing\"] = False\n        if _is_transient_rubika_upload_error(exc):\n"
    new_end = "\n\ndef _broadcast_confirmation_keypad"
    if old_start in source:
        source = replace_region(
            source,
            old_start,
            new_end,
            RUBIKA_ERROR_CATCH,
            "detailed Rubika error reporting",
        )
    elif "error_text = _rubika_error_for_user(exc)" not in source:
        raise RuntimeError("بخش مدیریت خطای آپلود روبیکا پیدا نشد.")

    write_text("src/rubika.py", source)


def patch_moderation() -> None:
    path = ROOT / "src/moderation.py"
    source = read_required("src/moderation.py")
    old = 'return False, f"سامانه بررسی محتوا در دسترس نبود؛ برای ایمنی ارسال نشد ({type(exc).__name__})."'
    new = '''detail = " ".join(str(exc or "").replace("\\r", " ").replace("\\n", " ").split())
        for key in ("RUBIKA_TOKEN", "TOKEN", "ALL_FILE_TOKEN", "YOUTUBE_COOKIES", "YOUTUBE_PROXY"):
            secret = (os.getenv(key) or "").strip()
            if secret and len(secret) >= 6:
                detail = detail.replace(secret, "[REDACTED]")
        if not detail:
            detail = "جزئیات خطا از کتابخانه دریافت نشد."
        detail = detail[:500]
        logger.error("OpenModerate failure detail: %s: %s", type(exc).__name__, detail)
        return False, (
            "سامانه بررسی محتوای ویدیو خطا داد؛ برای ایمنی فایل ارسال نشد. "
            f"نوع خطا: {type(exc).__name__}. جزئیات: {detail}"
        )'''
    if old in source:
        source = source.replace(old, new, 1)
    elif "OpenModerate failure detail:" not in source:
        raise RuntimeError("بخش گزارش خطای OpenModerate پیدا نشد.")
    write_text("src/moderation.py", source)


def patch_youtube_channels() -> None:
    source = read_required("src/youtube_channels.py")
    source = replace_region(
        source,
        "def _channel_url(reference: str) -> str:",
        "async def _notify_owner(",
        CHANNEL_RESOLVER_BLOCK,
        "YouTube channel resolver",
    )
    write_text("src/youtube_channels.py", source)


def patch_gitignore_and_library() -> None:
    # A minimal project checkout may not have a .gitignore yet. Bootstrap it
    # safely instead of aborting; preserve every existing rule when present.
    ignore_path = ROOT / ".gitignore"
    if ignore_path.is_file():
        ignore = ignore_path.read_text(encoding="utf-8")
        lines = ignore.rstrip().splitlines() if ignore.strip() else []
    else:
        lines = [
            "# Python bytecode and local virtual environments",
            "__pycache__/",
            "*.py[cod]",
            ".venv/",
            "venv/",
            "# Local secrets and environment files",
            ".env",
            ".env.*",
            "!.env.example",
        ]
    additions = (
        "# Cached runtime assets are saved/restored by GitHub Actions under library/.",
        "library/*",
        "!library/",
        "!library/README.md",
    )
    for line in additions:
        if line not in lines:
            lines.append(line)
    write_text(".gitignore", "\n".join(lines) + "\n")

    library_readme = """# TLP Downloader runtime library\n\nAll reusable runtime files are placed under this folder during GitHub Actions runs.\n\n- `venv-bot/`: installed Python packages for the Telegram + Rubika bot.\n- `venv-download/`: installed Python packages for the manual YouTube download workflow.\n- `pip-cache/`: pip wheels/downloads, reused when a dependency change requires rebuilding a venv.\n- `bin/`: FFmpeg, FFprobe and Deno executables.\n- `deno-cache/`: Deno modules used by yt-dlp.\n- `openmoderate/`, `torch/`, `huggingface/`, `cache/`: moderation model files and framework caches.\n\nThe large contents are not committed to Git. Each GitHub Actions workflow restores the matching cache, checks installed versions, installs only if required, and saves each completed stage immediately. GitHub-hosted runners are temporary, so Actions Cache provides persistence between runs; GitHub may evict old caches according to its retention and storage policies.\n"""
    write_text("library/README.md", library_readme)


def patch_workflows() -> None:
    write_text(".github/workflows/telegram-bot.yml", TELEGRAM_WORKFLOW)
    write_text(".github/workflows/youtube-download.yml", YOUTUBE_WORKFLOW)


def update_readme() -> None:
    path = ROOT / "README.md"
    # README is documentation, not a prerequisite for patching the bot.
    # Create a small project landing page when the repository has none.
    if path.is_file():
        text = path.read_text(encoding="utf-8")
    else:
        text = "# TLP Downloader\n\nربات دانلود و مدیریت ویدیو برای تلگرام و روبیکا.\n"
    heading = "## نسخه ۳.۳ — اصلاح آپلود روبیکا، فیلتر محتوا، کانال و library"
    if heading in text:
        return
    section = f"""\n\n{heading}\n\n- **آپلود روبیکا:** `MAXRubika 1.22.1` در `Bot.upload_file()` خودش `request_send_file()` را اجرا می‌کند. در نتیجه نباید آرگومان `url=` به آن داده شود. فایل اکنون با `file`، `file_name` و `file_type` آپلود و سپس با `send_file(file_id=...)` ارسال می‌شود.\n- **فیلتر OpenModerate:** همهٔ ویدیوهای روبیکا، از جمله درخواست مالک، قبل از ذخیره و ارسال بررسی می‌شوند. خطای مدل، نصب، حافظه، FFmpeg یا تحلیل باعث ارسال نشدن فایل می‌شود و جزئیات فنی خطا به کاربر نشان داده می‌شود.\n- **کانال Barbari:** `@barbariio` با شناسهٔ ثابت کانال `UC5Mh7pyEugsGMEXvtz2cMCw` و در صورت امکان با RSS عمومی یوتیوب شناسایی می‌شود. برای سایر Handleها هم استخراج شناسه، HTML عمومی و RSS به‌عنوان مسیرهای جایگزین به‌کار می‌روند. نقطهٔ شروع پایش همان آخرین ویدیوی فعلی است؛ تاریخچه دانلود نمی‌شود.\n- **library:** محیط‌های Python، کتابخانه‌ها، FFmpeg، FFprobe، Deno و وزن‌های مدل در زیرپوشه‌های `library/` نگهداری می‌شوند. هر بخش بلافاصله پس از نصب/آماده‌سازی cache/save می‌شود؛ در اجراهای بعد نسخه‌ها و فایل‌های اجرایی بررسی و در صورت سالم بودن نصب مجدد رد می‌شود.\n\nنکته: محتویات حجیم `library/` نباید Commit شوند؛ فقط `library/README.md` در مخزن می‌ماند. GitHub Actions Cache بین اجراها بازیابی می‌شود و مانند هر کش میزبانی‌شده، حذف‌شدن احتمالی بر اثر سیاست نگهداری GitHub را نمی‌توان کاملاً منتفی دانست.\n"""
    write_text("README.md", text.rstrip() + section)


def main() -> None:
    required_files = (
        "src/rubika.py",
        "src/moderation.py",
        "src/youtube_channels.py",
        "requirements.txt",
        "requirements-rubika.txt",
    )
    for name in required_files:
        read_required(name)

    patch_rubika()
    patch_moderation()
    patch_youtube_channels()
    patch_gitignore_and_library()
    patch_workflows()
    update_readme()

    print("TLP Downloader v3.3 patches applied.")
    print("Changed: src/rubika.py, src/moderation.py, src/youtube_channels.py,")
    print("         both GitHub Actions workflows, .gitignore, library/README.md, README.md")
    print("No secrets, token files, State, database or downloads were modified.")


if __name__ == "__main__":
    main()
