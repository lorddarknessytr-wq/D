"""YouTube metadata, exact available quality selection, and media download helpers."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp

# Common legacy values remain exported for channel/CLI compatibility.
# Bot previews use the actual unique heights present in each video's formats.
SUPPORTED_QUALITIES = (144, 240, 360, 480, 720, 1080, 1440, 2160, 4320)
MIN_VIDEO_HEIGHT = 90
MAX_VIDEO_HEIGHT = 4320
SUPPORTED_AUDIO_QUALITIES = (128, 320)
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
        return "کیفیت انتخاب‌شده در حال حاضر در دسترس نیست. لینک را دوباره بفرست تا کیفیت‌های واقعی ویدیو شناسایی شوند."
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
    """Get title, thumbnail, description, duration, and the real available formats."""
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
    """Render concise sizes without an approximation marker, as requested."""
    if not size or size <= 0:
        return "نامشخص"
    mb = size / (1024 * 1024)
    if mb >= 1024:
        return f"{mb / 1024:.1f} GB"
    if mb < 1:
        return f"{max(1, round(size / 1024))} KB"
    return f"{round(mb):,} MB"


def _safe_number(value: object, default: float = 0.0) -> float:
    """Convert yt-dlp metadata to a finite number without trusting its type."""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if number != number or number in (float("inf"), float("-inf")):
        return default
    return number


def _estimate_bytes(fmt: dict | None, duration: float, bitrate_key: str = "tbr") -> int | None:
    if not fmt:
        return None
    known = _format_size(fmt)
    if known:
        return known
    bitrate = _safe_number(fmt.get(bitrate_key) or fmt.get("tbr"))
    if bitrate > 0 and duration > 0:
        return int(duration * bitrate * 1000 / 8)
    return None


def _is_downloadable_format(fmt: dict) -> bool:
    """Reject DRM and metadata-only entries that cannot be selected by yt-dlp."""
    return bool(fmt.get("format_id")) and not bool(fmt.get("has_drm"))


def _has_video(fmt: dict) -> bool:
    return (
        _is_downloadable_format(fmt)
        and fmt.get("vcodec") not in (None, "none", "")
        and isinstance(fmt.get("height"), (int, float))
    )


def _has_audio(fmt: dict) -> bool:
    return _is_downloadable_format(fmt) and fmt.get("acodec") not in (None, "none", "")


def _display_resolution(fmt: dict) -> int:
    """Return the shorter video dimension, matching YouTube's 1080p/720p labels.

    Shorts are portrait (for example 1080x1920). Using raw `height` incorrectly
    labels those formats as 1920p and makes an exact height selector fail.
    yt-dlp's `res` filter is the smaller of width and height.
    """
    width = _safe_number(fmt.get("width"))
    height = _safe_number(fmt.get("height"))
    dimensions = [int(round(value)) for value in (width, height) if value > 0]
    if not dimensions:
        return 0
    return min(dimensions)


def get_available_quality_sizes(info: dict) -> dict[int, str]:
    """Return unique, actually selectable short-edge resolutions and size estimates."""
    formats = [item for item in (info.get("formats") or []) if isinstance(item, dict)]
    duration = _safe_number(info.get("duration"))
    audio_only = [f for f in formats if f.get("vcodec") == "none" and _has_audio(f)]
    best_audio = max(
        audio_only,
        key=lambda f: (_safe_number(f.get("abr")), _format_size(f) or 0),
        default=None,
    )

    resolutions: set[int] = set()
    for fmt in formats:
        resolution = _display_resolution(fmt)
        if not _has_video(fmt) or (not _has_audio(fmt) and best_audio is None):
            continue
        if MIN_VIDEO_HEIGHT <= resolution <= MAX_VIDEO_HEIGHT:
            resolutions.add(resolution)

    result: dict[int, str] = {}
    for resolution in sorted(resolutions, reverse=True):
        candidates = [
            fmt for fmt in formats
            if _has_video(fmt)
            and _display_resolution(fmt) == resolution
            and (_has_audio(fmt) or best_audio is not None)
        ]
        if not candidates:
            continue
        chosen = max(
            candidates,
            key=lambda fmt: (
                1 if _has_audio(fmt) else 0,
                _safe_number(fmt.get("fps")),
                _safe_number(fmt.get("tbr")),
                _format_size(fmt) or 0,
            ),
        )
        video_bytes = _estimate_bytes(chosen, duration, "tbr")
        if _has_audio(chosen):
            total_bytes = video_bytes
        else:
            audio_bytes = _estimate_bytes(best_audio, duration, "abr")
            total_bytes = video_bytes + audio_bytes if video_bytes and audio_bytes else video_bytes
        result[resolution] = _human_size(total_bytes)
    return result


def estimate_quality_sizes(info: dict) -> dict[int, str]:
    """Backward-compatible alias used by earlier project modules."""
    return get_available_quality_sizes(info)


def estimate_audio_sizes(info: dict) -> dict[int, str]:
    duration = _safe_number(info.get("duration"))
    return {
        bitrate: _human_size(int(duration * bitrate * 1000 / 8)) if duration > 0 else "نامشخص"
        for bitrate in SUPPORTED_AUDIO_QUALITIES
    }


def _find_output(target_dir: Path, extensions: set[str], video_id: str | None = None) -> Path:
    if video_id:
        candidates = [p for p in target_dir.glob(f"{video_id}.*") if p.is_file() and p.suffix.lower() in extensions]
    else:
        candidates = [p for p in target_dir.iterdir() if p.is_file() and p.suffix.lower() in extensions]
    if not candidates:
        raise FileNotFoundError("دانلود تمام شد، اما فایل خروجی پیدا نشد.")
    output = max(candidates, key=lambda path: (path.stat().st_mtime, path.stat().st_size))
    if output.stat().st_size < 5_000:
        raise RuntimeError("فایل خروجی غیرعادی و بسیار کوچک است؛ دانلود کامل نشده است.")
    return output


def _validate_media(path: Path, media_type: str) -> None:
    """Reject empty/invalid files instead of returning a broken 20 MB container."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return
    result = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "stream=codec_type", "-show_entries", "format=duration", "-of", "json", str(path)],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError("بررسی سلامت فایل دانلودشده ناموفق بود؛ فایل ناقص یا خراب است.")
    try:
        data = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError("اطلاعات سلامت فایل قابل‌خواندن نیست.") from exc
    stream_types = {item.get("codec_type") for item in data.get("streams", [])}
    expected = "audio" if media_type == "audio" else "video"
    if expected not in stream_types:
        raise RuntimeError("فایل دانلودشده جریان صوتی/تصویری معتبر ندارد و برای ارسال استفاده نشد.")
    try:
        duration = float((data.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0
    if duration <= 0:
        raise RuntimeError("مدت فایل دانلودشده صفر یا نامعتبر است؛ فایل ناقص است.")


def download_video(
    url: str, quality: int, output_dir: str | Path, progress_hook=None, *, exact_quality: bool = True
) -> Path:
    try:
        quality = int(quality)
    except (TypeError, ValueError) as exc:
        raise ValueError("کیفیت انتخاب‌شده معتبر نیست.") from exc
    if quality < MIN_VIDEO_HEIGHT or quality > MAX_VIDEO_HEIGHT:
        raise ValueError("رزولوشن انتخاب‌شده خارج از محدوده پشتیبانی است.")

    normalized_url = normalize_youtube_url(url)
    target_dir = Path(output_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    options = _common_options()
    # Exact height is used for user buttons. The channel watcher may opt into
    # the best available resolution up to its ceiling instead.
    # `res` means the shorter dimension in yt-dlp. It correctly treats a
    # portrait 1080x1920 Short as 1080p, not 1920p.
    format_selector = (
        f"bv[res={quality}]+ba/b[res={quality}]"
        if exact_quality else f"bv[res<={quality}]+ba/b[res<={quality}]"
    )
    options.update({
        "format": format_selector,
        "merge_output_format": "mp4",
        "outtmpl": str(target_dir / "%(id)s.%(ext)s"),
        "overwrites": True,
    })
    if progress_hook:
        options["progress_hooks"] = [progress_hook]
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(normalized_url, download=True)
    output = _find_output(target_dir, VIDEO_EXTENSIONS, (info or {}).get("id"))
    _validate_media(output, "video")
    return output


def download_audio(url: str, output_dir: str | Path, quality: int = 128, progress_hook=None) -> Path:
    try:
        quality = int(quality)
    except (TypeError, ValueError) as exc:
        raise ValueError("کیفیت صدا معتبر نیست.") from exc
    if quality not in SUPPORTED_AUDIO_QUALITIES:
        raise ValueError("کیفیت صدا باید 128 یا 320 باشد.")
    normalized_url = normalize_youtube_url(url)
    target_dir = Path(output_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    options = _common_options()
    options.update({
        "format": "bestaudio/best",
        "outtmpl": str(target_dir / "%(id)s.%(ext)s"),
        "overwrites": True,
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": str(quality)}],
    })
    if progress_hook:
        options["progress_hooks"] = [progress_hook]
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(normalized_url, download=True)
    output = _find_output(target_dir, AUDIO_EXTENSIONS, (info or {}).get("id"))
    _validate_media(output, "audio")
    return output
