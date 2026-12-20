"""YouTube metadata, exact available quality selection, and media download helpers."""

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp

# Common legacy values remain exported for channel/CLI compatibility.
# Bot previews use the actual unique heights present in each video's formats.
SUPPORTED_QUALITIES = (144, 240, 256, 360, 426, 480, 540, 640, 720, 854, 1080, 1280, 1440, 1920, 2160, 2560, 2880, 3840, 4320)
MIN_VIDEO_HEIGHT = 90
MAX_VIDEO_HEIGHT = 4320  # maximum supported long edge in pixels
SUPPORTED_AUDIO_QUALITIES = (128, 320)
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".3gp", ".mpeg", ".mpg", ".ts", ".m2ts", ".mts", ".flv", ".ogv", ".wmv", ".vob"}
AUDIO_EXTENSIONS = {".mp3", ".m4a", ".opus", ".webm", ".wav"}
COOKIE_FILE_ENV = "YOUTUBE_COOKIES_FILE"
logger = logging.getLogger("src.downloader")

# Telegram's channel watcher and GitHub-side Rubino preparation share this
# process. A single process-wide gate throttles all of their YouTube requests.
_YOUTUBE_OPERATION_LOCK = threading.Lock()
_YOUTUBE_LAST_OPERATION_AT = 0.0
_YOUTUBE_COOLDOWN_UNTIL = 0.0

# Fallback YouTube player-client sets, tried in order when the default (mweb)
# client is answered with 403 / "only images are available". The index that
# worked last is remembered for the rest of the process.
_FALLBACK_CLIENT_SETS = (
    ("tv", "web_safari"),
    ("android_vr",),
    ("web_embedded", "mweb"),
)
_WORKING_CLIENT_IDX = 0  # 0 = project default client set; 1.. = _FALLBACK_CLIENT_SETS[idx-1]


class YouTubeRateLimitError(RuntimeError):
    """Raised when YouTube explicitly rate-limits the GitHub runner."""


class YouTubeNetworkError(RuntimeError):
    """Raised when the runner cannot reach YouTube's media CDN after fallback attempts."""


class YouTubeSabrUnavailableError(YouTubeNetworkError):
    """Raised when the SABR fallback build has no usable fallback format for the selected quality."""


class YouTubeAccessRestrictedError(RuntimeError):
    """YouTube exposed thumbnails but withheld actual media streams (403/PO-token/IP restriction)."""


class _YtDlpLogCollector:
    """Capture yt-dlp warnings so a 429 followed by a generic error is recognized."""

    def __init__(self) -> None:
        self.messages: list[str] = []

    def debug(self, message: str) -> None:
        # yt-dlp debug output is intentionally suppressed in normal bot logs.
        return

    def info(self, message: str) -> None:
        return

    def warning(self, message: str) -> None:
        text = str(message)
        self.messages.append(text)
        logger.warning("yt-dlp: %s", text)

    def error(self, message: str) -> None:
        text = str(message)
        self.messages.append(text)
        logger.error("yt-dlp: %s", text)


def _run_with_youtube_gate(operation):
    """Serialize all yt-dlp jobs and enforce both spacing and global 429 cooldown."""
    global _YOUTUBE_LAST_OPERATION_AT
    try:
        minimum_gap = float(os.getenv("YOUTUBE_MIN_REQUEST_INTERVAL", "10"))
    except (TypeError, ValueError):
        minimum_gap = 10.0
    minimum_gap = max(2.0, min(60.0, minimum_gap))

    with _YOUTUBE_OPERATION_LOCK:
        now = time.monotonic()
        next_allowed_at = max(
            _YOUTUBE_LAST_OPERATION_AT + minimum_gap,
            _YOUTUBE_COOLDOWN_UNTIL,
        )
        wait_for = next_allowed_at - now
        if wait_for > 0:
            logger.info("YouTube request throttle/cooldown: waiting %.1f seconds", wait_for)
            time.sleep(wait_for)
        _YOUTUBE_LAST_OPERATION_AT = time.monotonic()
        return operation()


def _is_rate_limit_error(error: BaseException, messages: list[str]) -> bool:
    text = "\n".join([str(error or ""), *messages]).casefold()
    return bool(
        re.search(r"http error\s*429|\b429\b|too many requests", text)
    )


def _is_transient_network_error(error: BaseException, messages: list[str]) -> bool:
    """Detect connection failures to googlevideo/CDN that may be fixed by SABR fallback."""
    text = "\n".join([str(error or ""), *messages]).casefold()
    markers = (
        "network is unreachable",
        "errno 101",
        "no route to host",
        "failed to establish a new connection",
        "connection reset by peer",
        "connection aborted",
        "remote end closed connection",
        "connect timeout",
        "connection timed out",
        "read timed out",
        "temporary failure in name resolution",
        "failed to resolve",
        "name or service not known",
    )
    return any(marker in text for marker in markers)


def _extend_youtube_cooldown(seconds: float, reason: str) -> None:
    """Extend the shared pause used by Telegram and GitHub-side channel/pipeline jobs."""
    global _YOUTUBE_COOLDOWN_UNTIL
    delay = max(0.0, min(180.0, float(seconds)))
    with _YOUTUBE_OPERATION_LOCK:
        _YOUTUBE_COOLDOWN_UNTIL = max(
            _YOUTUBE_COOLDOWN_UNTIL,
            time.monotonic() + delay,
        )
    logger.warning("YouTube shared cooldown %.1fs (%s)", delay, reason)


def _run_ytdlp_impl(
    url: str,
    *,
    download: bool,
    extra_options: dict | None = None,
    video_quality: int | None = None,
    exact_video_quality: bool = True,
) -> dict:
    """Run yt-dlp with throttling, IPv4, and a YouTube SABR CDN fallback.

    GitHub-hosted runners can sometimes receive a valid YouTube format URL but
    fail to reach its primary googlevideo host (Errno 101 / Network is
    unreachable). The SABR-enabled yt-dlp build can use YouTube's fallback
    media hosts. The first attempt keeps normal HTTPS formats; after a network
    failure, the same requested resolution is retried with protocol=sabr.
    """
    try:
        rate_retry_count = int(os.getenv("YOUTUBE_RATE_LIMIT_RETRIES", "2"))
    except (TypeError, ValueError):
        rate_retry_count = 2
    rate_retry_count = max(0, min(3, rate_retry_count))

    try:
        network_retry_count = int(os.getenv("YOUTUBE_NETWORK_RETRIES", "1"))
    except (TypeError, ValueError):
        network_retry_count = 1
    network_retry_count = max(0, min(2, network_retry_count))

    try:
        rate_backoff = float(os.getenv("YOUTUBE_RATE_LIMIT_BACKOFF", "20"))
    except (TypeError, ValueError):
        rate_backoff = 20.0
    rate_backoff = max(5.0, min(90.0, rate_backoff))

    try:
        network_backoff = float(os.getenv("YOUTUBE_NETWORK_BACKOFF", "8"))
    except (TypeError, ValueError):
        network_backoff = 8.0
    network_backoff = max(2.0, min(45.0, network_backoff))

    last_error: BaseException | None = None
    all_warnings: list[str] = []
    rate_retries_used = 0
    network_retries_used = 0
    sabr_fallback_used = False
    global _WORKING_CLIENT_IDX
    client_idx = _WORKING_CLIENT_IDX

    while True:
        collector = _YtDlpLogCollector()
        options = _common_options()
        options["logger"] = collector
        if extra_options:
            options.update(extra_options)

        # The SABR-enabled extractor needs duplicate formats exposed so a
        # second pass can select the same resolution from YouTube's fallback
        # protocol. Keep this setting even if another call supplied extractor
        # arguments, while preserving its other YouTube arguments.
        extractor_args = options.setdefault("extractor_args", {})
        youtube_args = extractor_args.setdefault("youtube", {})
        current_formats = youtube_args.get("formats")
        if isinstance(current_formats, str):
            current_formats = [current_formats]
        elif not isinstance(current_formats, (list, tuple)):
            current_formats = []
        youtube_args["formats"] = list(dict.fromkeys([*current_formats, "duplicate"]))
        if client_idx > 0 and not options.get("extract_flat"):
            youtube_args["player_client"] = list(_FALLBACK_CLIENT_SETS[client_idx - 1])
            # tv / android_vr / embedded clients do not need the watch page: skipping it
            # saves one request per attempt, which avoids HTTP 429 on shared runner IPs.
            youtube_args["player_skip"] = ["webpage"]

        if sabr_fallback_used:
            options["prefer_free_formats"] = False
            if video_quality is None and download:
                current_selector = str(options.get("format") or "bestaudio/best")
                if "protocol=sabr" not in current_selector:
                    if current_selector == "bestaudio/best":
                        options["format"] = "bestaudio[protocol=sabr]/bestaudio/best"
                    else:
                        options["format"] = f"({current_selector})[protocol=sabr]/({current_selector})"

        def execute():
            with yt_dlp.YoutubeDL(options) as ydl:
                if video_quality is None:
                    return ydl.extract_info(url, download=download)

                # Extract once. The exact format IDs below are selected from
                # this very response and downloaded without re-querying YouTube.
                info = ydl.extract_info(url, download=False)
                if not isinstance(info, dict):
                    raise RuntimeError("اطلاعات ویدیوی یوتیوب دریافت نشد.")
                try:
                    plan = _select_video_format_plan(
                        info,
                        int(video_quality),
                        exact_quality=bool(exact_video_quality),
                        preferred_protocol="sabr" if sabr_fallback_used else None,
                    )
                except ValueError as exc:
                    if sabr_fallback_used:
                        raise YouTubeSabrUnavailableError(
                            f"CDN اصلی یوتیوب در دسترس نبود و برای کیفیت {video_quality}p فرمت جایگزین SABR پیدا نشد. {exc}"
                        ) from exc
                    raise

                selector = str(plan["selector"])
                selected_video = plan.get("video") or {}
                selected_audio = plan.get("audio") or {}
                video_protocol = str(selected_video.get("protocol") or "").lower()
                audio_protocol = str(selected_audio.get("protocol") or "").lower()
                logger.info(
                    "YouTube selected format: resolution=%sp video_id=%s video_protocol=%s audio_id=%s audio_protocol=%s",
                    plan.get("resolution"), selected_video.get("format_id"), video_protocol or "default",
                    selected_audio.get("format_id") or "embedded", audio_protocol or "embedded/default",
                )
                try:
                    ydl.params["format"] = selector
                    ydl.format_selector = ydl.build_format_selector(selector)
                    video_ext = str((plan.get("video") or {}).get("ext") or "").lower()
                    audio_ext = str((plan.get("audio") or {}).get("ext") or "").lower()
                    if not audio_ext:
                        merge_ext = video_ext or "mkv"
                    elif video_ext == "webm" and audio_ext in {"webm", "opus"}:
                        merge_ext = "webm"
                    elif video_ext in {"mp4", "m4v"} and audio_ext in {"mp4", "m4a"}:
                        merge_ext = "mp4"
                    else:
                        merge_ext = "mkv"
                    ydl.params["merge_output_format"] = merge_ext
                except Exception as exc:
                    raise RuntimeError(
                        f"ساخت انتخاب‌گر فرمت‌های واقعی یوتیوب ناموفق بود: {exc}"
                    ) from exc

                result = ydl.process_ie_result(info, download=True)
                if not isinstance(result, dict):
                    raise RuntimeError("دانلود با فرمت انتخاب‌شده خروجی معتبری نداد.")
                result["_tlp_selected_resolution"] = int(plan["resolution"])
                result["_tlp_selected_format_id"] = selector
                result["_tlp_download_protocol"] = (
                    "sabr" if sabr_fallback_used or "sabr" in {video_protocol, audio_protocol}
                    else "https-or-native"
                )
                return result

        try:
            result = _run_with_youtube_gate(execute)
            if not isinstance(result, dict):
                raise RuntimeError("اطلاعات ویدیو از یوتیوب دریافت نشد.")
            _WORKING_CLIENT_IDX = client_idx
            return result
        except Exception as exc:
            last_error = exc
            attempt_warnings = list(collector.messages)
            all_warnings.extend(attempt_warnings)
            diagnostic_text = "\n".join([str(exc), *all_warnings]).casefold()
            if "no longer valid" in diagnostic_text and "cookie" in diagnostic_text:
                try:
                    from src.alerts import queue_alert
                    queue_alert("youtube-cookies-expired", "❌ کوکی یوتیوب (YOUTUBE_COOKIES) توسط یوتیوب باطل شده است؛ لطفاً کوکی تازه بگذارید. (با ذخیره خودکار کوکی چرخش‌یافته این اتفاق کمتر می‌افتد.)", cooldown=3 * 3600)
                except Exception:
                    pass
            if (
                not _is_rate_limit_error(exc, attempt_warnings)
                and ("only images are available" in diagnostic_text or "requested format is not available" in diagnostic_text)
                and any(token in diagnostic_text for token in ("403", "forbidden", "failed to extract any player response"))
            ):
                if client_idx < len(_FALLBACK_CLIENT_SETS):
                    client_idx += 1
                    logger.warning(
                        "YouTube returned no media streams (403); retrying with fallback player clients %s",
                        list(_FALLBACK_CLIENT_SETS[client_idx - 1]),
                    )
                    continue
                _WORKING_CLIENT_IDX = 0  # nothing worked: start from the default next time
                detail = " | ".join(all_warnings[-5:])[:700]
                raise YouTubeAccessRestrictedError(
                    "YouTube returned thumbnails but no actual media stream (HTTP 403/PO-token/IP restriction). " + detail
                ) from exc

            if (
                client_idx < len(_FALLBACK_CLIENT_SETS)
                and any(
                    token in diagnostic_text
                    for token in (
                        "po token",
                        "potokenerror",
                        "video unavailable",
                        "failed to extract any player response",
                        "http error 403",
                        "http error 429",
                        "sign in to confirm",
                        "not a bot",
                    )
                )
            ):
                client_idx += 1
                logger.warning(
                    "YouTube rejected this client (PO token / video unavailable); retrying with fallback player clients %s",
                    list(_FALLBACK_CLIENT_SETS[client_idx - 1]),
                )
                continue
            if (
                client_idx >= len(_FALLBACK_CLIENT_SETS)
                and ("http error 403" in diagnostic_text or "failed to extract any player response" in diagnostic_text)
            ):
                # Every client was refused: the runner IP is being blocked. Pause briefly
                # instead of hammering YouTube (which prolongs the block).
                _WORKING_CLIENT_IDX = 0
                _extend_youtube_cooldown(180, "all YouTube player clients returned 403")
                try:
                    from src.alerts import queue_alert
                    queue_alert("youtube-session", "❌ نشست یوتیوب مشکل دارد: همه کلاینت‌ها 403 دادند (کوکی منقضی یا آی‌پی بلاک). کوکی YOUTUBE_COOKIES را تازه کنید یا YOUTUBE_PROXY بگذارید.")
                except Exception:
                    pass

            if _is_rate_limit_error(exc, attempt_warnings):
                if rate_retries_used >= rate_retry_count:
                    warning_text = " | ".join(all_warnings[-5:])
                    raise YouTubeRateLimitError(
                        "YouTube درخواست‌های سرور GitHub Actions را موقتاً محدود کرده است "
                        f"(HTTP 429). {str(exc)[:220]} {warning_text[:500]}"
                    ) from exc
                rate_retries_used += 1
                delay = min(120.0, rate_backoff * (2 ** (rate_retries_used - 1)))
                _extend_youtube_cooldown(delay, "HTTP 429")
                continue

            if isinstance(exc, YouTubeSabrUnavailableError):
                raise

            if _is_transient_network_error(exc, attempt_warnings):
                if not sabr_fallback_used:
                    sabr_fallback_used = True
                    logger.warning(
                        "Primary YouTube googlevideo connection failed; retrying the same quality with YouTube SABR fallback."
                    )
                    _extend_youtube_cooldown(network_backoff, "primary googlevideo host unreachable; switch to SABR")
                    continue

                if network_retries_used < network_retry_count:
                    network_retries_used += 1
                    delay = min(60.0, network_backoff * (2 ** network_retries_used))
                    _extend_youtube_cooldown(delay, "SABR media connection retry")
                    continue

                detail = str(exc or "Network is unreachable").replace("\n", " ")[:300]
                raise YouTubeNetworkError(
                    "سرور اصلی فایل یوتیوب قابل‌دسترسی نبود و مسیر جایگزین SABR هم پس از تلاش مجدد وصل نشد. "
                    "این خطا از مسیر شبکه Runner به CDN یوتیوب است، نه انتخاب کیفیت. "
                    f"جزئیات: {detail}"
                ) from exc

            raise



_ACTIVE_OPS = 0
_ACTIVE_OPS_LOCK = threading.Lock()


def active_operations() -> int:
    """Number of yt-dlp extractions/downloads running right now."""
    return _ACTIVE_OPS


def _run_ytdlp(*args, **kwargs):
    global _ACTIVE_OPS
    with _ACTIVE_OPS_LOCK:
        _ACTIVE_OPS += 1
    try:
        extra = kwargs.get("extra_options") or {}
        if extra.get("extract_flat") and "cookiefile" not in extra:
            # Public channel listings do not need a login. Try WITHOUT cookies first so an
            # expired/rotated cookie can never break the video list or its ordering.
            try:
                plain = _run_ytdlp_impl(*args, **{**kwargs, "extra_options": {**extra, "cookiefile": None}})
                entries = plain.get("entries") if isinstance(plain, dict) else None
                if entries is not None and not isinstance(entries, list):
                    entries = list(entries)
                    plain["entries"] = entries
                if entries:
                    return plain
            except Exception:
                pass  # fall through to the normal (cookie) attempt
        return _run_ytdlp_impl(*args, **kwargs)
    finally:
        with _ACTIVE_OPS_LOCK:
            _ACTIVE_OPS -= 1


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
    """Shared yt-dlp options with an automatic PO-token-capable client set."""
    try:
        request_sleep = float(os.getenv("YOUTUBE_SLEEP_INTERVAL_REQUESTS", "2"))
    except (TypeError, ValueError):
        request_sleep = 1.0
    options = {
        "quiet": True,
        "no_warnings": False,
        "noplaylist": True,
        "restrictfilenames": True,
        "continuedl": True,
        "socket_timeout": 30,
        "retries": 1,
        "fragment_retries": 2,
        "extractor_retries": 2,
        "file_access_retries": 2,
        "sleep_interval_requests": max(0.0, min(5.0, request_sleep)),
        "concurrent_fragment_downloads": 1,
        "extractor_args": {
            "youtube": {
                # mweb is retained for the project's PO-token-capable YouTube client path.
                "player_client": ["mweb"],
                "formats": ["duplicate"],
            }
        },
    }
    ffmpeg_bin = _resolve_binary("ffmpeg")
    if ffmpeg_bin:
        options["ffmpeg_location"] = str(Path(ffmpeg_bin).parent)
    force_ipv4 = (os.getenv("YOUTUBE_FORCE_IPV4", "1") or "1").strip().casefold()
    if force_ipv4 not in {"0", "false", "no", "off"}:
        options["source_address"] = "0.0.0.0"
    cookie_file = _youtube_cookie_file()
    if cookie_file:
        options["cookiefile"] = cookie_file
    proxy = (os.getenv("YOUTUBE_PROXY") or "").strip()
    if proxy:
        options["proxy"] = proxy
    return options



def friendly_download_error(error: BaseException) -> str:
    message = str(error or "").casefold()
    # A final 403/thumbnail-only response can contain an earlier 429 warning;
    # classify the final typed exception first so the user sees the right cause.
    if isinstance(error, YouTubeAccessRestrictedError):
        return (
            "یوتیوب اطلاعات تصویر بندانگشتی را داده اما جریان واقعی ویدیو را به Runner نداده است (HTTP 403/محدودیت دسترسی). "
            "سرویس PO Token در این نسخه فعال شده است؛ بااین‌حال PO Token محدودیت IP سرورهای دیتاسنتری را تضمینی رفع نمی‌کند. "
            "در صورت تکرار، کوکی کامل و معتبر YOUTUBE_COOKIES و یک YOUTUBE_PROXY پایدار را بررسی کن."
        )
    if isinstance(error, YouTubeRateLimitError) or "http 429" in message or "too many requests" in message:
        return (
            "یوتیوب IP سرور GitHub Actions را موقتاً محدود کرده است (HTTP 429). "
            "درخواست‌های پیاپی را متوقف کن و پس از چند دقیقه دوباره امتحان کن. "
            "اگر تکرار شد، یک YOUTUBE_PROXY معتبر در Secrets تنظیم کن؛ تغییر پسوند فایل این خطا را حل نمی‌کند."
        )
    if (
        ("only images are available" in message or "requested format is not available" in message)
        and any(token in message for token in ("403", "forbidden", "po token", "player response"))
    ):
        return (
            "یوتیوب اطلاعات تصویر بندانگشتی را داده اما جریان واقعی ویدیو را به Runner نداده است (HTTP 403/محدودیت دسترسی). "
            "سرویس PO Token در این نسخه فعال شده است؛ بااین‌حال PO Token محدودیت IP سرورهای دیتاسنتری را تضمینی رفع نمی‌کند. "
            "در صورت تکرار، کوکی کامل و معتبر YOUTUBE_COOKIES و یک YOUTUBE_PROXY پایدار را بررسی کن."
        )
    if "this content isn’t available" in message or "this content isn't available" in message:
        return (
            "یوتیوب این ویدیو را برای سرور دانلود در دسترس قرار نداده است. "
            "ممکن است ویدیو خصوصی، حذف‌شده، محدود جغرافیایی یا موقتاً تحت محدودیت درخواست باشد."
        )
    if any(phrase in message for phrase in ("sign in to confirm", "confirm you’re not a bot", "confirm you're not a bot", "not a bot")):
        return (
            "یوتیوب درخواست Runner را مشکوک تشخیص داده است. کوکی تازه و کامل YOUTUBE_COOKIES را بررسی کن؛ "
            "IP سرور GitHub نیز ممکن است محدود شده باشد و در آن حالت YOUTUBE_PROXY لازم است."
        )
    if isinstance(error, YouTubeNetworkError) or any(
        phrase in message for phrase in ("network is unreachable", "errno 101", "no route to host", "failed to establish a new connection")
    ):
        return (
            "اتصال Runner گیت‌هاب به سرورهای فایل یوتیوب برقرار نشد. مسیر جایگزین SABR هم امتحان شده است؛ "
            "برای دانلود پایدار، مسیر شبکه قابل‌دسترسی یا یک YOUTUBE_PROXY معتبر لازم است."
        )
    if "requested format is not available" in message:
        return "کیفیت درخواستی در پاسخ فعلی یوتیوب موجود نیست؛ لینک را دوباره بفرست تا کیفیت‌های تازه بررسی شوند."
    if "n challenge solving failed" in message or "javascript challenge" in message:
        return "حل چالش JavaScript یوتیوب ناموفق بود؛ نسخه Deno و بسته‌های yt-dlp-ejs را در Workflow بررسی کن."
    if "po token" in message or "proof of origin" in message:
        return "یوتیوب برای این جریان PO Token می‌خواهد؛ ارائه‌دهنده خودکار فعال است اما محدودیت IP را تضمینی رفع نمی‌کند."
    if "cookie" in message and ("invalid" in message or "format" in message):
        return "فایل کوکی معتبر نیست؛ باید فایل کامل Netscape باشد و فقط سرصفحه خالی نباشد."
    if "ffmpeg" in message or "postprocessor" in message:
        return "برای ادغام جریان جداگانه صدا و تصویر، FFmpeg در Runner در دسترس نیست یا اجرای آن خطا داده است."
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
def _format_size(fmt: dict) -> int | None:
    value = fmt.get("filesize") or fmt.get("filesize_approx")
    try:
        return int(value) if value else None
    except (TypeError, ValueError):
        return None




# Delivery preserves the original YouTube container and codecs; no video transcoding is performed.
_VIDEO_MAXRATE_KBPS = {
    # Keys use the same longest-edge labels shown in Telegram (portrait and
    # landscape formats therefore share one consistent quality scale).
    144: 140, 240: 200, 256: 220, 360: 320, 426: 420, 480: 500,
    540: 650, 640: 800, 720: 950, 854: 1400, 1080: 2200,
    1280: 3000, 1440: 3600, 1920: 5000, 2160: 6500,
    2560: 8000, 2880: 9500, 3840: 12000, 4320: 16000,
}

def _resolve_binary(name: str) -> str | None:
    """Prefer the project-local library directory, then an explicit env path, then PATH."""
    env_name = f"{name.upper()}_BINARY"
    candidates = []
    configured = (os.getenv(env_name) or "").strip()
    if configured:
        candidates.append(Path(configured).expanduser())
    project_library = Path(__file__).resolve().parents[1] / "library" / "bin" / name
    candidates.append(project_library)
    for candidate in candidates:
        try:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate.resolve())
        except OSError:
            continue
    return shutil.which(name)

def _target_video_bitrate_kbps(resolution: int) -> int:
    """Return a conservative delivery bitrate to avoid unnecessarily huge bot uploads."""
    quality = int(resolution)
    available = sorted(_VIDEO_MAXRATE_KBPS)
    lower_or_equal = [value for value in available if value <= quality]
    key = lower_or_equal[-1] if lower_or_equal else available[0]
    return _VIDEO_MAXRATE_KBPS[key]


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
    """Whether a format has a selectable video stream with known dimensions."""
    width = _safe_number(fmt.get("width"))
    height = _safe_number(fmt.get("height"))
    return (
        _is_downloadable_format(fmt)
        and fmt.get("vcodec") not in (None, "none", "")
        and width > 0
        and height > 0
    )


def _has_audio(fmt: dict) -> bool:
    return _is_downloadable_format(fmt) and fmt.get("acodec") not in (None, "none", "")


def _display_resolution(fmt: dict) -> int:
    """Return the longest actual video edge, matching TLP's quality labels (e.g. 1920p)."""
    width = _safe_number(fmt.get("width"))
    height = _safe_number(fmt.get("height"))
    if width <= 0 or height <= 0:
        return 0
    return max(int(round(width)), int(round(height)))


def _format_score(fmt: dict) -> tuple:
    """Prefer higher-bitrate, higher-fps, known-size formats; MP4 wins ties."""
    return (
        1 if str(fmt.get("protocol") or "").lower() != "sabr" else 0,
        _safe_number(fmt.get("vbr")) or _safe_number(fmt.get("tbr")),
        _safe_number(fmt.get("fps")),
        _format_size(fmt) or 0,
        1 if str(fmt.get("ext") or "").lower() == "mp4" else 0,
        str(fmt.get("format_id") or ""),
    )


def _best_audio_format(formats: list[dict], preferred_protocol: str | None = None) -> dict | None:
    audio_only = [
        fmt for fmt in formats
        if _is_downloadable_format(fmt)
        and fmt.get("vcodec") == "none"
        and _has_audio(fmt)
        and (preferred_protocol is None or str(fmt.get("protocol") or "").lower() == preferred_protocol)
    ]
    if preferred_protocol is None:
        non_sabr = [fmt for fmt in audio_only if str(fmt.get("protocol") or "").lower() != "sabr"]
        if non_sabr:
            audio_only = non_sabr
    return max(
        audio_only,
        key=lambda fmt: (
            _safe_number(fmt.get("abr")),
            _safe_number(fmt.get("tbr")),
            _format_size(fmt) or 0,
            1 if str(fmt.get("ext") or "").lower() == "m4a" else 0,
        ),
        default=None,
    )


def _select_video_format_plan(
    info: dict,
    quality: int,
    *,
    exact_quality: bool = True,
    preferred_protocol: str | None = None,
) -> dict:
    """Choose exact YouTube format IDs using the same longest-edge value shown in Telegram.

    This avoids format-filter ambiguity and keeps preview labels, downloaded
    format selection, and post-download validation consistent for portrait and
    landscape videos.
    """
    formats = [item for item in (info.get("formats") or []) if isinstance(item, dict)]
    video_formats = [
        fmt for fmt in formats
        if _has_video(fmt)
        and fmt.get("format_id")
        and (preferred_protocol is None or str(fmt.get("protocol") or "").lower() == preferred_protocol)
    ]
    # Do not remove SABR formats globally. YouTube can expose (for example)
    # 640p over HTTPS while 854p/1080p/1920p are available only through SABR.
    # Filtering the whole list to non-SABR when *any* HTTPS format exists is
    # exactly what made the menu show only the one lower HTTPS resolution.
    # Keep every protocol here; _format_score prefers HTTPS only among formats
    # at the same resolution, while SABR remains available as a per-resolution
    # fallback.
    audio_format = _best_audio_format(formats, preferred_protocol=preferred_protocol)
    if audio_format is None and preferred_protocol == "sabr":
        # Some YouTube responses expose SABR video but only a regular audio
        # stream. Keep the high-resolution SABR video and pair it with the
        # available audio instead of hiding/failing that quality outright.
        audio_format = _best_audio_format(formats)

    eligible = []
    for fmt in video_formats:
        resolution = _display_resolution(fmt)
        if resolution < MIN_VIDEO_HEIGHT or resolution > MAX_VIDEO_HEIGHT:
            continue
        if not _has_audio(fmt) and audio_format is None:
            continue
        if exact_quality:
            if resolution != int(quality):
                continue
        elif resolution > int(quality):
            continue
        eligible.append((resolution, fmt))

    if not eligible:
        if exact_quality:
            raise ValueError(
                f"کیفیت {quality}p در استخراج فعلی یوتیوب وجود ندارد. "
                "این لینک را دوباره ارسال کن تا فهرست کیفیت‌ها تازه شود."
            )
        raise ValueError(
            f"هیچ فرمت ویدیویی قابل دانلود در کیفیت {quality}p یا پایین‌تر پیدا نشد."
        )

    actual_resolution = max(resolution for resolution, _ in eligible)
    resolution_candidates = [fmt for resolution, fmt in eligible if resolution == actual_resolution]
    # Prefer a normal HTTPS/native video when that *same resolution* has one.
    # If the only available stream at this resolution is SABR, keep it instead
    # of silently dropping the quality from the menu.
    chosen_video = max(resolution_candidates, key=_format_score)

    selected_video_protocol = str(chosen_video.get("protocol") or "").strip().lower()
    if not _has_audio(chosen_video) and preferred_protocol is None and selected_video_protocol:
        # Match the audio transport to the selected video whenever YouTube
        # exposes an audio-only format over that protocol. If not, retain the
        # best usable audio format selected above; mixed protocols are valid.
        matching_audio = _best_audio_format(formats, preferred_protocol=selected_video_protocol)
        if matching_audio is not None:
            audio_format = matching_audio

    video_id = str(chosen_video.get("format_id") or "").strip()
    if not video_id:
        raise ValueError("شناسه فرمت ویدیویی از یوتیوب دریافت نشد.")

    def _protocol_filter(fmt: dict) -> str:
        protocol = str(fmt.get("protocol") or "").strip().lower()
        if protocol and re.fullmatch(r"[A-Za-z0-9._-]+", protocol):
            return f"[protocol={protocol}]"
        return ""

    video_protocol_filter = _protocol_filter(chosen_video)
    if _has_audio(chosen_video):
        selector = f"{video_id}{video_protocol_filter}"
        audio_used = None
    else:
        audio_id = str((audio_format or {}).get("format_id") or "").strip()
        if not audio_id:
            raise ValueError("برای این کیفیت، جریان صوتی قابل دانلود پیدا نشد.")
        audio_protocol_filter = _protocol_filter(audio_format or {})
        selector = f"{video_id}{video_protocol_filter}+{audio_id}{audio_protocol_filter}"
        audio_used = audio_format

    # Exact IDs plus each stream's actual protocol prevent duplicate HTTPS/SABR
    # format IDs from selecting the wrong transport.
    id_pattern = r"[A-Za-z0-9._-]+(?:\[protocol=[A-Za-z0-9._-]+\])?"
    if not re.fullmatch(id_pattern + r"(?:\+" + id_pattern + r")?", selector):
        raise ValueError("شناسه فرمت یوتیوب دارای قالب ناشناخته است؛ دانلود متوقف شد.")

    return {
        "resolution": actual_resolution,
        "video": chosen_video,
        "audio": audio_used,
        "selector": selector,
    }


def get_available_quality_sizes(info: dict) -> dict[int, str]:
    """Return every distinct, actually selectable YouTube resolution.

    A button is added only after _select_video_format_plan has found concrete
    format IDs for the requested resolution. This keeps the menu, callback and
    downloader aligned and includes SABR-only resolutions when no HTTPS stream
    exists at that particular size.
    """
    duration = _safe_number(info.get("duration"))
    formats = [item for item in (info.get("formats") or []) if isinstance(item, dict)]
    resolutions = {
        _display_resolution(fmt)
        for fmt in formats
        if _has_video(fmt)
        and MIN_VIDEO_HEIGHT <= _display_resolution(fmt) <= MAX_VIDEO_HEIGHT
    }
    result: dict[int, str] = {}
    for resolution in sorted(resolutions, reverse=True):
        try:
            plan = _select_video_format_plan(info, resolution, exact_quality=True)
        except (ValueError, TypeError) as exc:
            logger.debug("YouTube quality %sp is not selectable: %s", resolution, exc)
            continue
        if duration <= 0:
            result[resolution] = "سایز نامشخص"
            continue
        # Estimate the normalized H.264/AAC MP4 size, using the same bitrate
        # policy as the final encoder. The estimate is display-only; the button
        # always selects the concrete format IDs stored in the extraction.
        audio_bitrate = 128 if plan.get("audio") or _has_audio(plan.get("video") or {}) else 0
        total_bitrate = _target_video_bitrate_kbps(resolution) + audio_bitrate
        estimated_bytes = int(duration * total_bitrate * 1000 / 8 * 1.08)
        result[resolution] = _human_size(estimated_bytes)
    logger.info(
        "Telegram selectable YouTube qualities: count=%d resolutions=%s",
        len(result), sorted(result, reverse=True),
    )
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
    """Find the completed yt-dlp output, never a video-only/audio-only fragment."""
    target_dir = Path(target_dir)
    allowed = {str(ext).lower() for ext in extensions}
    candidates = []
    if video_id:
        safe_id = str(video_id).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", safe_id):
            raise ValueError("شناسه ویدیوی یوتیوب برای یافتن خروجی معتبر نیست.")
        for path in target_dir.iterdir():
            if not path.is_file() or path.suffix.lower() not in allowed:
                continue
            if path.stem != safe_id:
                # yt-dlp may leave stream intermediates such as id.f137.mp4.
                continue
            candidates.append(path)
    else:
        for path in target_dir.iterdir():
            if not path.is_file() or path.suffix.lower() not in allowed:
                continue
            if path.name.endswith((".part", ".ytdl")) or ".part." in path.name:
                continue
            if re.search(r"\.f\d+(?:\.|$)", path.name):
                continue
            candidates.append(path)
    if not candidates:
        raise FileNotFoundError(
            "دانلود تمام شد، اما فایل نهاییِ ادغام‌شده پیدا نشد؛ فایل‌های موقت ویدیو/صدا به کاربر تحویل داده نمی‌شوند."
        )
    output = max(candidates, key=lambda item: (item.stat().st_mtime_ns, item.stat().st_size))
    if output.stat().st_size < 5_000:
        raise RuntimeError("فایل خروجی غیرعادی و بسیار کوچک است؛ دانلود کامل نشده است.")
    return output


def _probe_media(path: Path) -> dict:
    """Read container, codecs, dimensions and duration from the actual media file."""
    ffprobe = _resolve_binary("ffprobe")
    if not ffprobe:
        raise RuntimeError(
            "FFprobe پیدا نشد. فایل‌های FFmpeg باید در library/bin یا PATH قرار داشته باشند."
        )
    result = subprocess.run(
        [
            ffprobe, "-v", "error",
            "-show_entries", "format=format_name,duration,size",
            "-show_entries", "stream=codec_type,codec_name,pix_fmt,width,height,duration",
            "-of", "json", str(path),
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=60,
    )
    if result.returncode != 0:
        detail = (result.stderr or "").strip().replace("\n", " ")[:350]
        raise RuntimeError(f"FFprobe فایل را معتبر تشخیص نداد: {detail}")
    try:
        data = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError("پاسخ FFprobe قابل‌خواندن نیست؛ فایل ویدیو احتمالاً ناقص است.") from exc
    streams = data.get("streams") or []
    if not streams:
        raise RuntimeError("فایل دریافت‌شده هیچ جریان رسانه‌ای معتبری ندارد.")
    format_data = data.setdefault("format", {})
    duration = _safe_number(format_data.get("duration"))
    if duration <= 0:
        stream_durations = [
            _safe_number(item.get("duration"))
            for item in streams
            if _safe_number(item.get("duration")) > 0
        ]
        duration = max(stream_durations, default=0.0)
        if duration > 0:
            format_data["duration"] = str(duration)
    if duration <= 0:
        raise RuntimeError("مدت فایل دریافت‌شده صفر یا نامعتبر است.")
    return data


def _validate_media(path: Path, media_type: str) -> None:
    data = _probe_media(path)
    streams = data.get("streams") or []
    if media_type == "audio":
        if not any(item.get("codec_type") == "audio" for item in streams):
            raise RuntimeError("فایل صوتی جریان صوتی معتبر ندارد.")
        return
    video = next((item for item in streams if item.get("codec_type") == "video"), None)
    if not video:
        raise RuntimeError("فایل ویدیویی جریان تصویری معتبر ندارد.")
    if Path(path).suffix.lower() != ".mp4":
        raise RuntimeError("خروجی ویدیو MP4 استاندارد نیست؛ برای جلوگیری از ارسال فایل خراب متوقف شد.")
    format_name = str((data.get("format") or {}).get("format_name") or "").lower()
    if "mp4" not in format_name and "mov" not in format_name:
        raise RuntimeError("ظرف فایل MP4 معتبر نیست؛ فایل برای ارسال تأیید نشد.")
    if str(video.get("codec_name") or "").lower() != "h264":
        raise RuntimeError("کدک تصویر H.264 نیست؛ فایل برای پخش عمومی تأیید نشد.")
    if str(video.get("pix_fmt") or "").lower() not in {"yuv420p", "yuvj420p"}:
        raise RuntimeError("قالب رنگ ویدیو با پخشگرهای موبایل سازگار نیست.")
    audio = next((item for item in streams if item.get("codec_type") == "audio"), None)
    if audio and str(audio.get("codec_name") or "").lower() != "aac":
        raise RuntimeError("کدک صدای خروجی AAC نیست؛ فایل برای ارسال تأیید نشد.")


def _normalize_video_for_delivery(source: Path, resolution: int) -> Path:
    """Create a mobile-compatible MP4 (H.264/AAC, yuv420p, faststart) and verify it."""
    source = Path(source).resolve()
    if not source.is_file() or source.stat().st_size < 5_000:
        raise RuntimeError("فایل موقت یوتیوب ناقص یا بیش از حد کوچک است.")

    source_probe = _probe_media(source)
    source_streams = source_probe.get("streams") or []
    source_video = next((item for item in source_streams if item.get("codec_type") == "video"), None)
    if not source_video:
        raise RuntimeError("فایل دانلودشده فاقد جریان ویدیویی معتبر است.")
    source_audio = next((item for item in source_streams if item.get("codec_type") == "audio"), None)
    source_format = str((source_probe.get("format") or {}).get("format_name") or "").lower()
    source_duration = _safe_number((source_probe.get("format") or {}).get("duration"))
    try:
        requested_resolution = int(resolution)
    except (TypeError, ValueError) as exc:
        raise ValueError("رزولوشن ویدیو برای تبدیل معتبر نیست.") from exc

    width = int(_safe_number(source_video.get("width")))
    height = int(_safe_number(source_video.get("height")))
    source_resolution = max(width, height) if width > 0 and height > 0 else 0
    if source_resolution and source_resolution + 2 < requested_resolution:
        raise RuntimeError(
            f"کیفیت فایل دریافت‌شده {source_resolution}p است، اما {requested_resolution}p انتخاب شده بود؛ فایل ناقص/کیفیت اشتباه تحویل داده نمی‌شود."
        )

    video_bitrate = _target_video_bitrate_kbps(requested_resolution)
    audio_bitrate = 128
    estimated_delivery_bytes = int(source_duration * (video_bitrate + audio_bitrate) * 1000 / 8 * 1.08)
    video_codec = str(source_video.get("codec_name") or "").lower()
    pixel_format = str(source_video.get("pix_fmt") or "").lower()
    audio_codec = str((source_audio or {}).get("codec_name") or "").lower()
    is_mp4_container = "mp4" in source_format or "mov" in source_format
    copy_compatible = (
        is_mp4_container
        and video_codec == "h264"
        and pixel_format in {"yuv420p", "yuvj420p"}
        and (source_audio is None or audio_codec == "aac")
        and source.stat().st_size <= max(5_000, int(estimated_delivery_bytes * 1.25))
    )

    ffmpeg = _resolve_binary("ffmpeg")
    if not ffmpeg:
        raise RuntimeError(
            "FFmpeg برای ساخت MP4 استاندارد پیدا نشد. Workflow باید library/bin/ffmpeg را نصب و در دسترس قرار دهد."
        )

    final_path = source.with_name(f"{source.stem}.tlp.mp4")
    temporary_path = source.with_name(f".{source.stem}.tlp.tmp.mp4")
    for stale in (temporary_path, final_path):
        try:
            stale.unlink(missing_ok=True)
        except OSError:
            pass

    timeout_seconds = max(180, min(7200, int(source_duration * 4 + 120)))
    base_command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-xerror"]
    if copy_compatible:
        command = base_command + [
            "-i", str(source),
            "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn",
            "-c", "copy", "-movflags", "+faststart", "-max_muxing_queue_size", "2048",
            "-f", "mp4", str(temporary_path),
        ]
        mode = "remux"
    else:
        maxrate = int(video_bitrate * 1.5)
        bufsize = int(video_bitrate * 2)
        command = base_command + [
            "-err_detect", "explode", "-i", str(source),
            "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn",
            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-c:v", "libx264", "-preset", "veryfast",
            "-b:v", f"{video_bitrate}k", "-maxrate", f"{maxrate}k", "-bufsize", f"{bufsize}k",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", f"{audio_bitrate}k", "-ar", "48000",
            "-map_metadata", "0", "-movflags", "+faststart", "-max_muxing_queue_size", "2048",
            "-f", "mp4", str(temporary_path),
        ]
        mode = "transcode"

    try:
        result = subprocess.run(
            command,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_seconds,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "خطای نامشخص FFmpeg").strip().replace("\n", " ")[-700:]
            raise RuntimeError(f"تبدیل ویدیوی یوتیوب به MP4 استاندارد ناموفق بود: {detail}")
        if not temporary_path.is_file() or temporary_path.stat().st_size < 5_000:
            raise RuntimeError("FFmpeg فایل MP4 نهایی را تولید نکرد یا خروجی ناقص است.")

        output_probe = _probe_media(temporary_path)
        output_streams = output_probe.get("streams") or []
        output_video = next((item for item in output_streams if item.get("codec_type") == "video"), None)
        output_audio = next((item for item in output_streams if item.get("codec_type") == "audio"), None)
        output_format = str((output_probe.get("format") or {}).get("format_name") or "").lower()
        output_duration = _safe_number((output_probe.get("format") or {}).get("duration"))
        if not output_video:
            raise RuntimeError("MP4 نهایی فاقد جریان تصویری است.")
        if "mp4" not in output_format and "mov" not in output_format:
            raise RuntimeError("FFprobe ظرف خروجی را MP4 تشخیص نداد.")
        if str(output_video.get("codec_name") or "").lower() != "h264":
            raise RuntimeError("تبدیل نهایی کدک تصویر H.264 تولید نکرد.")
        if str(output_video.get("pix_fmt") or "").lower() not in {"yuv420p", "yuvj420p"}:
            raise RuntimeError("تبدیل نهایی قالب رنگ سازگار با موبایل تولید نکرد.")
        if source_audio and (not output_audio or str(output_audio.get("codec_name") or "").lower() != "aac"):
            raise RuntimeError("صدای اصلی در خروجی MP4 به AAC تبدیل نشد؛ خروجی ناقص است.")
        if output_duration <= 0 or abs(output_duration - source_duration) > max(2.0, source_duration * 0.02):
            raise RuntimeError("مدت‌زمان MP4 نهایی با ویدیوی اصلی تطابق ندارد؛ فایل ناقص است.")
        out_width = int(_safe_number(output_video.get("width")))
        out_height = int(_safe_number(output_video.get("height")))
        out_resolution = max(out_width, out_height) if out_width > 0 and out_height > 0 else 0
        if out_resolution and out_resolution + 2 < requested_resolution:
            raise RuntimeError("رزولوشن MP4 نهایی کمتر از کیفیت انتخاب‌شده است.")

        # A full decode pass catches damaged packets in the remux/copy path too.
        decode_command = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-xerror",
            "-i", str(temporary_path), "-map", "0:v:0", "-map", "0:a:0?", "-f", "null", "-",
        ]
        decode = subprocess.run(
            decode_command,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_seconds,
        )
        if decode.returncode != 0:
            detail = (decode.stderr or "").strip().replace("\n", " ")[-500:]
            raise RuntimeError(f"آزمایش پخش کامل MP4 ناموفق بود؛ فایل خراب تحویل داده نمی‌شود: {detail}")

        os.replace(temporary_path, final_path)
        # Delete the original only after the normalized MP4 has passed ffprobe and full decode.
        if source != final_path:
            source.unlink(missing_ok=True)
        logger.info(
            "Validated YouTube delivery MP4: mode=%s source=%s output=%s duration=%.2fs resolution=%sp video=%s audio=%s size=%s",
            mode, source.name, final_path.name, output_duration, out_resolution or requested_resolution,
            output_video.get("codec_name") or "unknown",
            (output_audio or {}).get("codec_name") or "none",
            final_path.stat().st_size,
        )
        return final_path
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("تبدیل/بررسی کامل ویدیو بیش از زمان مجاز طول کشید؛ خروجی ناقص تحویل داده نشد.") from exc
    finally:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass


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
    # `format` is intentionally not built from a `[res=...]` filter. The
    # resolver chooses actual YouTube format IDs inside the same extraction
    # that is used for downloading, including separate audio/video streams.
    options.update({
        "format": "bestvideo*",
        "merge_output_format": "mkv",
        "outtmpl": str(target_dir / "%(id)s.%(ext)s"),
        "overwrites": True,
    })
    if progress_hook:
        options["progress_hooks"] = [progress_hook]
    info = _run_ytdlp(
        normalized_url,
        download=True,
        extra_options=options,
        video_quality=quality,
        exact_video_quality=exact_quality,
    )
    output = _find_output(target_dir, VIDEO_EXTENSIONS, (info or {}).get("id"))
    actual_quality = int((info or {}).get("_tlp_selected_resolution") or quality)
    normalized = _normalize_video_for_delivery(output, actual_quality)
    _validate_media(normalized, "video")
    return normalized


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
    info = _run_ytdlp(normalized_url, download=True, extra_options=options)
    output = _find_output(target_dir, AUDIO_EXTENSIONS, (info or {}).get("id"))
    _validate_media(output, "audio")
    return output
