"""Shared YouTube downloader used by Telegram and the manual Actions workflow."""

import os
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp

SUPPORTED_QUALITIES = (144, 240, 360, 480, 720, 1080)
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}
COOKIE_FILE_ENV = "YOUTUBE_COOKIES_FILE"


def _youtube_cookie_file() -> str | None:
    """Return a validated Netscape cookie file configured by the runner."""
    raw_path = (os.getenv(COOKIE_FILE_ENV) or "").strip()
    if not raw_path:
        return None

    cookie_path = Path(raw_path).expanduser()
    if not cookie_path.is_file():
        raise RuntimeError(
            "فایل کوکی یوتیوب روی Runner پیدا نشد؛ Secret با نام YOUTUBE_COOKIES را بررسی کنید."
        )

    try:
        with cookie_path.open("r", encoding="utf-8-sig", newline=None) as cookie_file:
            first_line = cookie_file.readline().strip()
    except OSError as exc:
        raise RuntimeError("خواندن فایل کوکی یوتیوب ناموفق بود.") from exc

    if first_line not in {"# Netscape HTTP Cookie File", "# HTTP Cookie File"}:
        raise ValueError(
            "فرمت کوکی معتبر نیست؛ فایل YOUTUBE_COOKIES باید در قالب Netscape cookies.txt باشد."
        )
    return str(cookie_path.resolve())


def friendly_download_error(error: BaseException) -> str:
    """Convert common YouTube authentication failures into actionable Persian text."""
    message = str(error or "").casefold()
    bot_check_phrases = (
        "sign in to confirm",
        "confirm you’re not a bot",
        "confirm you're not a bot",
        "not a bot",
    )
    if any(phrase in message for phrase in bot_check_phrases):
        return (
            "یوتیوب درخواست دانلود از سرور GitHub Actions را مشکوک تشخیص داده و ورود می‌خواهد.\n"
            "کوکی معتبر یوتیوب را با نام YOUTUBE_COOKIES در GitHub Secrets مخزن ثبت کن و دوباره اجرا کن.\n"
            "اگر این Secret از قبل وجود دارد، کوکی‌ها را تازه صادر کن؛ ممکن است IP سرورهای GitHub نیز محدود شده باشد."
        )
    if "cookie" in message and ("invalid" in message or "format" in message):
        return (
            "فایل کوکی یوتیوب معتبر نیست. فایل باید در قالب Netscape باشد؛ مقدار Secret با نام YOUTUBE_COOKIES را بررسی کن."
        )
    detail = str(error or "خطای نامشخص").strip().replace("\n", " ")[:220]
    return f"دانلود ناموفق بود. جزئیات: {detail}"


def normalize_youtube_url(url: str) -> str:
    value = (url or "").strip()
    if not value:
        raise ValueError("لینک وارد نشده است.")

    parsed = urlparse(value if "://" in value else f"https://{value}")
    host = (parsed.hostname or "").lower().rstrip(".")
    valid_host = (
        host == "youtu.be"
        or host == "youtube.com"
        or host.endswith(".youtube.com")
    )
    if parsed.scheme not in {"http", "https"} or not valid_host:
        raise ValueError("لینک معتبر یوتیوب نیست.")
    return value if "://" in value else f"https://{value}"


def download_video(url: str, quality: int, output_dir: str | Path) -> Path:
    """Download one video at up to the requested height and return its file path."""
    try:
        quality = int(quality)
    except (TypeError, ValueError) as exc:
        raise ValueError("کیفیت انتخاب‌شده معتبر نیست.") from exc
    if quality not in SUPPORTED_QUALITIES:
        raise ValueError("کیفیت انتخاب‌شده پشتیبانی نمی‌شود.")

    normalized_url = normalize_youtube_url(url)
    target_dir = Path(output_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    # Prefer MP4 video + M4A audio, then fall back to any compatible format
    # whose height does not exceed the user-selected limit.
    format_selector = (
        f"bv*[height<={quality}][ext=mp4]+ba[ext=m4a]/"
        f"b[height<={quality}][ext=mp4]/"
        f"bv*[height<={quality}]+ba/b[height<={quality}]"
    )
    options = {
        "format": format_selector,
        "merge_output_format": "mp4",
        "outtmpl": str(target_dir / "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "restrictfilenames": True,
        "overwrites": True,
        "continuedl": True,
    }
    cookie_file = _youtube_cookie_file()
    if cookie_file:
        options["cookiefile"] = cookie_file

    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(normalized_url, download=True)

    video_id = (info or {}).get("id")
    if video_id:
        candidates = [
            path for path in target_dir.glob(f"{video_id}.*")
            if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS
        ]
    else:
        candidates = [
            path for path in target_dir.iterdir()
            if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS
        ]

    if not candidates:
        raise FileNotFoundError("دانلود تمام شد، اما فایل ویدیو پیدا نشد.")

    # There should be one final merged file; newest/largest is a safe fallback.
    return max(candidates, key=lambda path: (path.stat().st_mtime, path.stat().st_size))
