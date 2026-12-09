"""YouTube metadata, video, and audio helpers shared by all entry points."""

import os
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp

SUPPORTED_QUALITIES = (144, 240, 360, 480, 720, 1080)
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}
AUDIO_EXTENSIONS = {".mp3", ".m4a", ".opus", ".webm", ".wav"}
COOKIE_FILE_ENV = "YOUTUBE_COOKIES_FILE"


def _youtube_cookie_file() -> str | None:
    raw_path = (os.getenv(COOKIE_FILE_ENV) or "").strip()
    if not raw_path:
        return None
    cookie_path = Path(raw_path).expanduser()
    if not cookie_path.is_file():
        raise RuntimeError("فایل کوکی یوتیوب روی Runner پیدا نشد؛ Secret با نام YOUTUBE_COOKIES را بررسی کنید.")
    try:
        with cookie_path.open("r", encoding="utf-8-sig", newline=None) as cookie_file:
            first_line = cookie_file.readline().strip()
            remaining = cookie_file.read()
    except OSError as exc:
        raise RuntimeError("خواندن فایل کوکی یوتیوب ناموفق بود.") from exc
    if first_line not in {"# Netscape HTTP Cookie File", "# HTTP Cookie File"}:
        raise ValueError("فرمت کوکی معتبر نیست؛ فایل YOUTUBE_COOKIES باید در قالب Netscape cookies.txt باشد.")
    if not any(line.strip() and not line.lstrip().startswith("#") for line in remaining.splitlines()):
        raise ValueError("فایل YOUTUBE_COOKIES فقط سرصفحه دارد و هیچ کوکی واقعی در آن نیست؛ خروجی افزونه را دوباره بررسی کن.")
    return str(cookie_path.resolve())


def _common_options() -> dict:
    options = {
        "quiet": True,
        "no_warnings": False,
        "noplaylist": True,
        "restrictfilenames": True,
        "continuedl": True,
    }
    cookie_file = _youtube_cookie_file()
    if cookie_file:
        options["cookiefile"] = cookie_file
    return options


def friendly_download_error(error: BaseException) -> str:
    message = str(error or "").casefold()
    if any(phrase in message for phrase in ("sign in to confirm", "confirm you’re not a bot", "confirm you're not a bot", "not a bot")):
        return (
            "یوتیوب درخواست دانلود از سرور GitHub Actions را مشکوک تشخیص داده است. "
            "کوکی تازه و کامل YOUTUBE_COOKIES را بررسی کن؛ IP سرور GitHub نیز ممکن است محدود شده باشد."
        )
    if "requested format is not available" in message:
        return (
            "فرمت درخواستی برای این ویدیو در دسترس نیست. ممکن است ویدیو محدود باشد، "
            "اطلاعات فرمت از طرف یوتیوب ناقص باشد یا ویدیو به PO Token نیاز داشته باشد."
        )
    if "n challenge solving failed" in message or "javascript challenge" in message:
        return "حل چالش JavaScript یوتیوب ناموفق بود؛ نصب Deno و بسته yt-dlp-ejs را در Workflow بررسی کن."
    if "po token" in message or "proof of origin" in message:
        return "یوتیوب برای این جریان PO Token می‌خواهد؛ کوکی به‌تنهایی همیشه کافی نیست."
    if "cookie" in message and ("invalid" in message or "format" in message):
        return "فایل کوکی معتبر نیست؛ باید فایل کامل Netscape باشد و فقط سرصفحه خالی نباشد."
    if "ffmpeg" in message or "postprocessor" in message:
        return "برای تبدیل یا ادغام صدا و تصویر، FFmpeg در Runner در دسترس نیست یا اجرای آن خطا داده است."
    detail = str(error or "خطای نامشخص").strip().replace("\n", " ")[:220]
    return f"دانلود ناموفق بود. جزئیات: {detail}"


def normalize_youtube_url(url: str) -> str:
    value = (url or "").strip()
    if not value:
        raise ValueError("لینک وارد نشده است.")
    parsed = urlparse(value if "://" in value else f"https://{value}")
    host = (parsed.hostname or "").lower().rstrip(".")
    valid_host = host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")
    if parsed.scheme not in {"http", "https"} or not valid_host:
        raise ValueError("لینک معتبر یوتیوب نیست.")
    return value if "://" in value else f"https://{value}"


def extract_video_info(url: str) -> dict:
    """Get title, thumbnail, description, duration, and format size estimates."""
    normalized = normalize_youtube_url(url)
    options = _common_options()
    options.update({"skip_download": True, "extract_flat": False, "ignoreerrors": False})
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(normalized, download=False)
    if not isinstance(info, dict):
        raise RuntimeError("اطلاعات ویدیو از یوتیوب دریافت نشد.")
    return info


def _format_size(fmt: dict) -> int | None:
    value = fmt.get("filesize") or fmt.get("filesize_approx")
    try:
        return int(value) if value else None
    except (TypeError, ValueError):
        return None


def _human_size(size: int | None) -> str:
    if not size or size <= 0:
        return "حجم نامشخص"
    mb = size / (1024 * 1024)
    if mb >= 1024:
        return f"حدود {mb / 1024:.1f} گیگابایت"
    return f"حدود {mb:.0f} مگابایت"


def estimate_quality_sizes(info: dict) -> dict[int, str]:
    formats = info.get("formats") or []
    duration = info.get("duration") or 0

    def estimated_bytes(fmt: dict | None, bitrate_key: str = "tbr") -> int | None:
        if not fmt:
            return None
        known = _format_size(fmt)
        if known:
            return known
        try:
            bitrate = float(fmt.get(bitrate_key) or fmt.get("tbr") or 0)
            seconds = float(duration or 0)
            if bitrate > 0 and seconds > 0:
                # yt-dlp bitrates are in kbit/s; divide by 8 for bytes.
                return int(seconds * bitrate * 1000 / 8)
        except (TypeError, ValueError):
            pass
        return None

    audio_only = [f for f in formats if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")]
    best_audio = max(audio_only, key=lambda f: (f.get("abr") or 0, _format_size(f) or 0), default=None)
    audio_size = estimated_bytes(best_audio, "abr")
    result: dict[int, str] = {}
    for quality in SUPPORTED_QUALITIES:
        possible = []
        for fmt in formats:
            if fmt.get("vcodec") in (None, "none"):
                continue
            height = fmt.get("height")
            if not isinstance(height, (int, float)) or height > quality:
                continue
            possible.append(fmt)
        selected = max(possible, key=lambda f: (f.get("height") or 0, f.get("fps") or 0, f.get("tbr") or 0, _format_size(f) or 0), default=None)
        total = None
        if selected:
            video_size = estimated_bytes(selected, "tbr")
            has_audio = selected.get("acodec") not in (None, "none")
            if video_size:
                total = video_size if has_audio else (video_size + audio_size if audio_size else None)
        result[quality] = _human_size(total)
    return result


def _find_output(target_dir: Path, extensions: set[str], video_id: str | None = None) -> Path:
    if video_id:
        candidates = [p for p in target_dir.glob(f"{video_id}.*") if p.is_file() and p.suffix.lower() in extensions]
    else:
        candidates = [p for p in target_dir.iterdir() if p.is_file() and p.suffix.lower() in extensions]
    if not candidates:
        raise FileNotFoundError("دانلود تمام شد، اما فایل خروجی پیدا نشد.")
    return max(candidates, key=lambda path: (path.stat().st_mtime, path.stat().st_size))


def download_video(url: str, quality: int, output_dir: str | Path) -> Path:
    try:
        quality = int(quality)
    except (TypeError, ValueError) as exc:
        raise ValueError("کیفیت انتخاب‌شده معتبر نیست.") from exc
    if quality not in SUPPORTED_QUALITIES:
        raise ValueError("کیفیت انتخاب‌شده پشتیبانی نمی‌شود.")

    normalized_url = normalize_youtube_url(url)
    target_dir = Path(output_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    options = _common_options()
    options.update({
        "format": f"bv*[height<={quality}]+ba/b[height<={quality}]/bv*+ba/b",
        "merge_output_format": "mp4",
        "outtmpl": str(target_dir / "%(id)s.%(ext)s"),
        "overwrites": True,
    })
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(normalized_url, download=True)
    return _find_output(target_dir, VIDEO_EXTENSIONS, (info or {}).get("id"))


def download_audio(url: str, output_dir: str | Path) -> Path:
    normalized_url = normalize_youtube_url(url)
    target_dir = Path(output_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    options = _common_options()
    options.update({
        "format": "bestaudio/best",
        "outtmpl": str(target_dir / "%(id)s.%(ext)s"),
        "overwrites": True,
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}],
    })
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(normalized_url, download=True)
    return _find_output(target_dir, AUDIO_EXTENSIONS, (info or {}).get("id"))
