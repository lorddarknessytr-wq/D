#!/usr/bin/env python3
"""Apply TLP Downloader v3.4 native-media, thumbnail, and YouTube PO-token fixes.

This is an in-place, idempotent patch for the current repository. It never edits
secrets, user databases, download archives, or bot credentials.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def read(path: str) -> str:
    target = ROOT / path
    if not target.is_file():
        raise FileNotFoundError(f"Required project file is missing: {path}")
    return target.read_text(encoding="utf-8")


def write(path: str, content: str) -> None:
    target = ROOT / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8", newline="\n")


def replace_function(path: str, function_name: str, new_source: str) -> None:
    """Replace one top-level Python function by AST line range, safely."""
    target = ROOT / path
    source = read(path)
    tree = ast.parse(source, filename=path)
    node = next(
        (
            item for item in tree.body
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
            and item.name == function_name
        ),
        None,
    )
    if node is None:
        raise RuntimeError(f"Could not find {function_name}() in {path}")
    lines = source.splitlines(keepends=True)
    start_line = min([node.lineno, *[d.lineno for d in node.decorator_list]])
    end_line = node.end_lineno or node.lineno
    replacement = new_source.strip("\n") + "\n\n"
    updated = "".join(lines[: start_line - 1]) + replacement + "".join(lines[end_line:])
    ast.parse(updated, filename=path)
    write(path, updated)


def replace_once(path: str, old: str, new: str, description: str) -> None:
    source = read(path)
    # Check the complete replacement first: some replacements retain the old
    # line inside the expanded block, so checking the anchor first duplicates it.
    if new in source:
        return
    if old in source:
        write(path, source.replace(old, new, 1))
        return
    raise RuntimeError(f"Patch anchor not found in {path}: {description}")


def append_dependency() -> None:
    path = "requirements.txt"
    source = read(path)
    requirement = "bgutil-ytdlp-pot-provider==2.0.2"
    if requirement not in source:
        write(path, source.rstrip() + "\n" + requirement + "\n")


COMMON_OPTIONS = r'''def _common_options() -> dict:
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
        # mweb is the recommended PO-token client. tv/web_safari are kept as
        # alternate clients in case YouTube changes which endpoints are served.
        "extractor_args": {
            "youtube": {
                "formats": ["duplicate"],
                "player_client": ["mweb", "tv", "web_safari"],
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
    return options'''


FRIENDLY_ERROR = r'''def friendly_download_error(error: BaseException) -> str:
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
    return f"دانلود ناموفق بود. جزئیات: {detail}"'''


EXTRACT_VIDEO_INFO = r'''def extract_video_info(url: str) -> dict:
    """Get metadata, and reject thumbnail-only responses as access failures."""
    normalized = normalize_youtube_url(url)
    info = _run_ytdlp(
        normalized,
        download=False,
        extra_options={"skip_download": True, "extract_flat": False, "ignoreerrors": False},
    )
    formats = [item for item in (info.get("formats") or []) if isinstance(item, dict)]
    has_stream = any(
        _is_downloadable_format(item)
        and item.get("vcodec") not in (None, "none", "")
        for item in formats
    )
    if not has_stream:
        raise YouTubeAccessRestrictedError(
            "YouTube returned thumbnail/storyboard data but no downloadable video stream. "
            "The likely causes are HTTP 403, missing PO token, or a datacenter-IP restriction."
        )
    return info'''


QUALITY_SIZES = r'''def get_available_quality_sizes(info: dict) -> dict[int, str]:
    """Estimate using real source stream sizes instead of a forced MP4 bitrate."""
    formats = [item for item in (info.get("formats") or []) if isinstance(item, dict)]
    duration = _safe_number(info.get("duration"))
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
        except (ValueError, TypeError):
            continue
        video_fmt = plan["video"]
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
    return result'''


NORMALIZE_VIDEO = r'''def _normalize_video_for_delivery(source: Path, resolution: int) -> Path:
    """Preserve the original container and codecs; never transcode downloaded video."""
    source = Path(source).resolve()
    if not source.is_file() or source.stat().st_size < 5_000:
        raise RuntimeError("فایل موقت یوتیوب ناقص یا بیش از حد کوچک است.")
    probe = _probe_media(source)
    streams = probe.get("streams") or []
    video = next((item for item in streams if item.get("codec_type") == "video"), None)
    if not video:
        raise RuntimeError("فایل دانلودشده فاقد جریان ویدیویی معتبر است.")
    audio = next((item for item in streams if item.get("codec_type") == "audio"), None)
    format_name = str((probe.get("format") or {}).get("format_name") or "unknown")
    logger.info(
        "Native video preserved: resolution=%sp container=%s video_codec=%s audio_codec=%s size=%s",
        int(resolution), format_name, video.get("codec_name") or "unknown",
        (audio or {}).get("codec_name") or "none", source.stat().st_size,
    )
    return source'''


THUMBNAIL_MODULE = r'''"""Robust YouTube thumbnail retrieval with URL fallbacks and image validation."""
from __future__ import annotations

import io
import logging
import os
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from PIL import Image, UnidentifiedImageError

logger = logging.getLogger("src.thumbnail")
_MAX_BYTES = 8 * 1024 * 1024
_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _extract_video_id(value: str) -> str | None:
    """Extract a video ID from watch, youtu.be, Shorts, embed and live links."""
    try:
        parsed = urlparse(value.strip())
        host = (parsed.hostname or "").casefold()
        if host == "youtu.be":
            candidate = parsed.path.strip("/").split("/", 1)[0]
        elif host == "youtube.com" or host.endswith(".youtube.com"):
            candidate = (parse_qs(parsed.query).get("v") or [""])[0]
            if not candidate:
                match = re.search(r"/(?:shorts|embed|live|v)/([A-Za-z0-9_-]{6,20})", parsed.path)
                candidate = match.group(1) if match else ""
        else:
            return None
        return candidate if re.fullmatch(r"[A-Za-z0-9_-]{6,20}", candidate or "") else None
    except (TypeError, ValueError):
        return None


def _thumbnail_urls(info: dict | str) -> list[str]:
    if isinstance(info, str):
        info = {"id": _extract_video_id(info)}
    if not isinstance(info, dict):
        info = {}
    entries = [item for item in (info.get("thumbnails") or []) if isinstance(item, dict) and item.get("url")]

    def pixel_area(item: dict) -> int:
        try:
            return max(0, int(item.get("width") or 0)) * max(0, int(item.get("height") or 0))
        except (TypeError, ValueError, OverflowError):
            return 0

    entries.sort(key=pixel_area, reverse=True)
    candidates = [str(item["url"]) for item in entries]
    if info.get("thumbnail"):
        candidates.append(str(info["thumbnail"]))
    video_id = str(info.get("id") or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{6,20}", video_id):
        for name in ("maxresdefault.jpg", "hq720.jpg", "sddefault.jpg", "hqdefault.jpg", "mqdefault.jpg", "default.jpg"):
            candidates.append(f"https://i.ytimg.com/vi/{video_id}/{name}")
    result: list[str] = []
    seen: set[str] = set()
    for value in candidates:
        parsed = urlparse(value)
        if parsed.scheme != "https" or parsed.hostname not in {"i.ytimg.com", "img.youtube.com"}:
            continue
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def download_youtube_thumbnail(info: dict | str, destination: str | Path) -> bool:
    """Download the first valid thumbnail and atomically write a safe JPEG preview."""
    path = Path(destination)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(path.stem + ".download" + path.suffix)
    for url in _thumbnail_urls(info):
        try:
            request = Request(
                url,
                headers={
                    "User-Agent": _USER_AGENT,
                    "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
                    "Referer": "https://www.youtube.com/",
                },
            )
            proxy = (os.getenv("YOUTUBE_PROXY") or "").strip()
            if proxy:
                opener = build_opener(ProxyHandler({"http": proxy, "https": proxy}))
                response_context = opener.open(request, timeout=6)
            else:
                response_context = urlopen(request, timeout=6)
            with response_context as response:
                raw = response.read(_MAX_BYTES + 1)
            if not raw or len(raw) > _MAX_BYTES:
                continue
            try:
                with Image.open(io.BytesIO(raw)) as probe:
                    probe.verify()
                with Image.open(io.BytesIO(raw)) as image:
                    if image.width < 120 or image.height < 90:
                        continue
                    image = image.convert("RGB")
                    image.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
                    image.save(temp_path, format="JPEG", quality=88, optimize=True)
            except (UnidentifiedImageError, OSError, ValueError):
                continue
            if temp_path.is_file() and temp_path.stat().st_size > 250:
                os.replace(temp_path, path)
                return True
        except Exception as exc:
            logger.debug("Thumbnail candidate failed (%s): %s", url, exc)
        finally:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
    if isinstance(info, dict):
        video_id = info.get("id")
    else:
        video_id = _extract_video_id(str(info or ""))
    logger.warning("No valid YouTube thumbnail could be downloaded for video id=%s", video_id)
    return False'''


MEDIA_TEST_METHOD = r'''    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe unavailable")
    def test_source_webm_container_and_codecs_are_preserved(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            source = folder / "sample.webm"
            subprocess.run([
                shutil.which("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15",
                "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=32000",
                "-t", "2", "-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8",
                "-b:v", "300k", "-c:a", "libopus", "-b:a", "64k", str(source),
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            original_size = source.stat().st_size
            original_bytes = source.read_bytes()
            delivered = downloader._normalize_video_for_delivery(source, 240)
            self.assertEqual(delivered, source.resolve())
            self.assertTrue(source.is_file())
            self.assertEqual(source.stat().st_size, original_size)
            self.assertEqual(source.read_bytes(), original_bytes)
            probe = downloader._probe_media(delivered)
            video = next(s for s in probe["streams"] if s.get("codec_type") == "video")
            audio = next(s for s in probe["streams"] if s.get("codec_type") == "audio")
            self.assertEqual(video.get("codec_name"), "vp9")
            self.assertEqual(audio.get("codec_name"), "opus")
            self.assertIn("webm", (probe.get("format") or {}).get("format_name", ""))'''


THUMBNAIL_TEST = r'''import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import src.thumbnail as thumbnail


class ThumbnailRetrievalTests(unittest.TestCase):
    def test_thumbnail_urls_accepts_shorts_links_without_metadata(self):
        urls = thumbnail._thumbnail_urls("https://youtube.com/shorts/UuRxDRZlfqg?is=Tr1XqxvGWjAUgPXo")
        self.assertTrue(urls)
        self.assertTrue(all("UuRxDRZlfqg" in url for url in urls))

    def test_bad_first_candidate_falls_back_to_next_valid_image(self):
        buffer = io.BytesIO()
        Image.new("RGB", (320, 180), "navy").save(buffer, format="JPEG")
        valid_jpeg = buffer.getvalue()

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                self.close()

        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "preview.jpg"
            with patch.dict("os.environ", {"YOUTUBE_PROXY": ""}, clear=False), patch.object(
                thumbnail, "urlopen", side_effect=[Response(b"not-an-image"), Response(valid_jpeg)]
            ) as mocked:
                ok = thumbnail.download_youtube_thumbnail(
                    {
                        "id": "AbCdEf12345",
                        "thumbnails": [{"url": "https://i.ytimg.com/vi/AbCdEf12345/maxresdefault.jpg", "width": 1280, "height": 720}],
                        "thumbnail": "https://i.ytimg.com/vi/AbCdEf12345/hqdefault.jpg",
                    },
                    target,
                )
            self.assertTrue(ok)
            self.assertEqual(mocked.call_count, 2)
            with Image.open(target) as image:
                self.assertEqual(image.format, "JPEG")
                self.assertEqual(image.size, (320, 180))


if __name__ == "__main__":
    unittest.main()'''


PO_TOKEN_WORKFLOW_STEPS = r'''      - name: بازیابی کش PO Token Provider از library
        id: bgutil-cache
        uses: actions/cache/restore@v4
        with:
          path: library/bgutil-pot-provider
          key: tlp-bgutil-pot-2.0.2-${{ runner.os }}-${{ github.run_id }}
          restore-keys: |
            tlp-bgutil-pot-2.0.2-${{ runner.os }}-
      - name: نصب PO Token Provider فقط در صورت نبود نسخه سالم
        id: bgutil-install
        shell: bash
        run: |
          set -euo pipefail
          ROOT="$GITHUB_WORKSPACE/library/bgutil-pot-provider"
          MARKER="$ROOT/.tlp-ready"
          if [ -f "$MARKER" ] && [ "$(cat "$MARKER")" = "2.0.2" ] && [ -d "$ROOT/server/node_modules" ]; then
            echo "save_required=false" >> "$GITHUB_OUTPUT"
            echo "PO Token Provider 2.0.2 از library بازیابی شد؛ نصب رد شد."
          else
            rm -rf "$ROOT"
            git clone --depth 1 --single-branch --branch 2.0.2 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git "$ROOT"
            (cd "$ROOT/server" && "$GITHUB_WORKSPACE/library/bin/deno" install --allow-scripts=npm:canvas --frozen)
            printf '2.0.2\n' > "$MARKER"
            echo "save_required=true" >> "$GITHUB_OUTPUT"
          fi
      - name: ذخیره فوری PO Token Provider و وابستگی‌های Deno
        if: ${{ steps.bgutil-install.outputs.save_required == 'true' }}
        uses: actions/cache/save@v4
        with:
          path: |
            library/bgutil-pot-provider
            library/deno-cache
          key: tlp-bgutil-pot-2.0.2-${{ runner.os }}-${{ github.run_id }}
      - name: راه‌اندازی سرویس محلی PO Token
        shell: bash
        run: |
          set -euo pipefail
          ROOT="$GITHUB_WORKSPACE/library/bgutil-pot-provider"
          LOG="$RUNNER_TEMP/bgutil-pot-provider.log"
          if ! python -c 'import socket; s=socket.create_connection(("127.0.0.1",4416),timeout=1); s.close()' 2>/dev/null; then
            (cd "$ROOT/server/node_modules" && nohup "$GITHUB_WORKSPACE/library/bin/deno" run --allow-env --allow-net --allow-ffi=. --allow-read=. ../src/main.ts > "$LOG" 2>&1 < /dev/null &)
          fi
          READY=false
          for attempt in $(seq 1 30); do
            if python -c 'import socket; s=socket.create_connection(("127.0.0.1",4416),timeout=1); s.close()' 2>/dev/null; then
              READY=true
              break
            fi
            sleep 1
          done
          if [ "$READY" != true ]; then
            echo "PO Token local service did not start. Provider log follows:"
            cat "$LOG" 2>/dev/null || true
            exit 1
          fi
          echo "PO Token local service is ready on 127.0.0.1:4416"'''


def patch_workflow(path: str, anchor: str) -> None:
    source = read(path)
    if "tlp-bgutil-pot-2.0.2" in source and "راه‌اندازی سرویس محلی PO Token" in source:
        return
    if anchor not in source:
        raise RuntimeError(f"Could not find workflow insertion point in {path}: {anchor}")
    write(path, source.replace(anchor, PO_TOKEN_WORKFLOW_STEPS + "\n" + anchor, 1))


def replace_test_method() -> None:
    path = "tests/test_media_normalization.py"
    source = read(path)
    tree = ast.parse(source, filename=path)
    cls = next((n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MediaNormalizationTests"), None)
    if cls is None:
        raise RuntimeError("MediaNormalizationTests class not found")
    method = next((n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in {
        "test_video_is_normalized_to_playable_h264_aac_mp4_and_size_is_bounded",
        "test_source_webm_container_and_codecs_are_preserved",
    }), None)
    if method is None:
        raise RuntimeError("Video normalization test method not found")
    if method.name == "test_source_webm_container_and_codecs_are_preserved":
        return
    lines = source.splitlines(keepends=True)
    start = min([method.lineno, *[decorator.lineno for decorator in method.decorator_list]])
    end = method.end_lineno or method.lineno
    replacement = MEDIA_TEST_METHOD + "\n"
    updated = "".join(lines[:start - 1]) + replacement + "".join(lines[end:])
    ast.parse(updated, filename=path)
    write(path, updated)


def main() -> None:
    # Fail early if this is not the expected project generation.
    for required in (
        "src/downloader.py", "src/telegram.py", "src/rubika.py",
        "requirements.txt", "tests/test_downloader_formats.py", ".github/workflows/telegram-bot.yml",
        ".github/workflows/youtube-download.yml", "tests/test_media_normalization.py",
    ):
        read(required)

    downloader_path = ROOT / "src/downloader.py"
    downloader = read("src/downloader.py")
    if "class YouTubeAccessRestrictedError" not in downloader:
        old = "class YouTubeSabrUnavailableError(YouTubeNetworkError):\n    \"\"\"Raised when the SABR fallback build has no usable fallback format for the selected quality.\"\"\"\n"
        new = old + "\n\nclass YouTubeAccessRestrictedError(RuntimeError):\n    \"\"\"YouTube exposed thumbnails but withheld actual media streams (403/PO-token/IP restriction).\"\"\"\n"
        replace_once("src/downloader.py", old, new, "YouTube restriction exception class")

    replace_function("src/downloader.py", "_common_options", COMMON_OPTIONS)
    replace_function("src/downloader.py", "friendly_download_error", FRIENDLY_ERROR)
    replace_function("src/downloader.py", "extract_video_info", EXTRACT_VIDEO_INFO)
    replace_function("src/downloader.py", "get_available_quality_sizes", QUALITY_SIZES)
    replace_function("src/downloader.py", "_normalize_video_for_delivery", NORMALIZE_VIDEO)

    # Preserve common container formats yt-dlp may return natively.
    source = read("src/downloader.py")
    source = re.sub(
        r'^VIDEO_EXTENSIONS\s*=\s*\{[^\n]*\}$',
        'VIDEO_EXTENSIONS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".3gp", ".mpeg", ".mpg", ".ts", ".m2ts", ".mts", ".flv", ".ogv", ".wmv", ".vob"}',
        source,
        count=1,
        flags=re.MULTILINE,
    )
    if '".m2ts"' not in source:
        raise RuntimeError("Could not expand VIDEO_EXTENSIONS")
    write("src/downloader.py", source)

    # Preserve the useful warning context from YouTube when it returns thumbnails only.
    source = read("src/downloader.py")
    marker = "            last_error = exc\n            attempt_warnings = list(collector.messages)\n            all_warnings.extend(attempt_warnings)\n"
    enhanced = marker + '''            diagnostic_text = "\\n".join([str(exc), *all_warnings]).casefold()
            if (
                not _is_rate_limit_error(exc, attempt_warnings)
                and ("only images are available" in diagnostic_text or "requested format is not available" in diagnostic_text)
                and any(token in diagnostic_text for token in ("403", "forbidden", "failed to extract any player response"))
            ):
                detail = " | ".join(all_warnings[-5:])[:700]
                raise YouTubeAccessRestrictedError(
                    "YouTube returned thumbnails but no actual media stream (HTTP 403/PO-token/IP restriction). " + detail
                ) from exc
'''
    if "diagnostic_text =" not in source:
        if marker not in source:
            raise RuntimeError("Could not find yt-dlp warning-handling insertion point")
        source = source.replace(marker, enhanced, 1)

    old_merge = '                    ydl.params["merge_output_format"] = "mkv"\n'
    new_merge = (
        '                    video_ext = str((plan.get("video") or {}).get("ext") or "").lower()\n'
        '                    audio_ext = str((plan.get("audio") or {}).get("ext") or "").lower()\n'
        '                    if not audio_ext:\n'
        '                        merge_ext = video_ext or "mkv"\n'
        '                    elif video_ext == "webm" and audio_ext in {"webm", "opus"}:\n'
        '                        merge_ext = "webm"\n'
        '                    elif video_ext in {"mp4", "m4v"} and audio_ext in {"mp4", "m4a"}:\n'
        '                        merge_ext = "mp4"\n'
        '                    else:\n'
        '                        merge_ext = "mkv"\n'
        '                    ydl.params["merge_output_format"] = merge_ext\n'
    )
    if old_merge in source:
        source = source.replace(old_merge, new_merge, 1)
    elif 'ydl.params["merge_output_format"] = merge_ext' not in source:
        raise RuntimeError("Could not update the lossless merge container selection")
    write("src/downloader.py", source)

    # Ensure the exception class is used even when metadata extraction returns no media formats.
    source = read("src/downloader.py")
    if "class YouTubeAccessRestrictedError" not in source:
        raise RuntimeError("Restriction exception class was not installed")

    # Add the shared validated thumbnail downloader to both chat platforms.
    source = read("src/telegram.py")
    import_line = "from src.thumbnail import download_youtube_thumbnail\n"
    if import_line not in source:
        anchor = "from src.owner import get_owner_chat_id, is_owner_user, remember_owner_chat_id\n"
        replace_once("src/telegram.py", anchor, import_line + anchor, "telegram thumbnail import")
    source = read("src/telegram.py")
    old_call = "if await asyncio.to_thread(_download_thumbnail, _thumbnail_url(info), thumb_path):"
    new_call = "if await asyncio.to_thread(download_youtube_thumbnail, info, thumb_path):"
    replace_once("src/telegram.py", old_call, new_call, "telegram preview thumbnail call")
    source = read("src/telegram.py")
    old_tg_error = """    except Exception as exc:
        logger.exception("Could not inspect YouTube video")
        await status.edit_text(html.quote(friendly_download_error(exc)))"""
    new_tg_error = """    except Exception as exc:
        logger.exception("Could not inspect YouTube video")
        error_text = friendly_download_error(exc)
        try:
            with tempfile.TemporaryDirectory(prefix="yt-thumb-fallback-") as tmp:
                thumb_path = Path(tmp) / "thumbnail.jpg"
                if await asyncio.to_thread(download_youtube_thumbnail, url, thumb_path):
                    try:
                        await status.delete()
                    except Exception:
                        pass
                    await message.answer_photo(
                        photo=FSInputFile(thumb_path),
                        caption=html.quote(error_text),
                    )
                    return
        except Exception:
            logger.exception("Could not retrieve fallback YouTube thumbnail after metadata failure")
        await status.edit_text(html.quote(error_text))"""
    if new_tg_error not in source:
        if old_tg_error not in source:
            raise RuntimeError("Could not add Telegram thumbnail fallback for metadata failures")
        write("src/telegram.py", source.replace(old_tg_error, new_tg_error, 1))

    source = read("src/rubika.py")
    import_line = "from src.thumbnail import download_youtube_thumbnail\n"
    if import_line not in source:
        anchor = "from src.moderation import moderate_video_file\n"
        replace_once("src/rubika.py", anchor, anchor + import_line, "rubika thumbnail import")
    old_call = "if await asyncio.to_thread(_download_thumbnail, thumb_url, thumb_path):"
    new_call = "if await asyncio.to_thread(download_youtube_thumbnail, info, thumb_path):"
    replace_once("src/rubika.py", old_call, new_call, "rubika preview thumbnail call")
    source = read("src/rubika.py")
    old_rb_error = """    except Exception as exc:
        logger.exception("MAXRubika YouTube metadata error")
        await _reply(bot, event, friendly_download_error(exc))"""
    new_rb_error = """    except Exception as exc:
        logger.exception("MAXRubika YouTube metadata error")
        error_text = friendly_download_error(exc)
        status_id = _message_result_id(status)
        if status_id:
            try:
                await _call_api(bot.delete_message, chat_id=chat_id, message_id=status_id)
            except Exception:
                logger.debug("Could not remove MAXRubika metadata error status message", exc_info=True)
        try:
            with tempfile.TemporaryDirectory(prefix="rubika-thumb-fallback-") as tmp:
                thumb_path = Path(tmp) / "thumbnail.jpg"
                if await asyncio.to_thread(download_youtube_thumbnail, url, thumb_path):
                    try:
                        await _call_api(
                            bot.send_image,
                            chat_id=chat_id,
                            image=str(thumb_path),
                            text=_brand(error_text),
                        )
                        return
                    except Exception:
                        logger.exception("MAXRubika fallback thumbnail send failed")
        except Exception:
            logger.exception("Could not retrieve fallback YouTube thumbnail after metadata failure")
        await _reply(bot, event, error_text)"""
    if new_rb_error not in source:
        # Recover safely if an earlier interrupted patch run inserted the
        # fallback body but missed deleting the temporary status message.
        rb_cleanup = """        error_text = friendly_download_error(exc)
        status_id = _message_result_id(status)
        if status_id:
            try:
                await _call_api(bot.delete_message, chat_id=chat_id, message_id=status_id)
            except Exception:
                logger.debug("Could not remove MAXRubika metadata error status message", exc_info=True)
        try:
            with tempfile.TemporaryDirectory(prefix="rubika-thumb-fallback-") as tmp:"""
        rb_partial = """        error_text = friendly_download_error(exc)
        try:
            with tempfile.TemporaryDirectory(prefix="rubika-thumb-fallback-") as tmp:"""
        if rb_partial in source:
            write("src/rubika.py", source.replace(rb_partial, rb_cleanup, 1))
        elif old_rb_error in source:
            write("src/rubika.py", source.replace(old_rb_error, new_rb_error, 1))
        else:
            raise RuntimeError("Could not add Rubika thumbnail fallback for metadata failures")

    # Telegram's sendVideo accepts MP4-style video; keep other native containers as documents.
    source = read("src/telegram.py")
    old_block = '''                video_caption = f"<b>{title_caption}</b>\\nکیفیت: {media_quality}"
                try:
                    await call.message.answer_video(
                        video=upload_file,
                        caption=video_caption,
                        supports_streaming=True,
                    )
                except Exception:
                    logger.exception("Telegram video upload failed; trying document upload")
                    # A new input-file instance reopens the saved file for fallback upload.
                    await call.message.answer_document(
                        document=ProgressFSInputFile(saved_path, upload_progress),
                        caption=video_caption,
                    )'''
    new_block = '''                video_caption = f"<b>{title_caption}</b>\\nکیفیت: {media_quality}"
                if saved_path.suffix.casefold() == ".mp4":
                    try:
                        await call.message.answer_video(
                            video=upload_file,
                            caption=video_caption,
                            supports_streaming=True,
                        )
                    except Exception:
                        logger.exception("Telegram MP4 video upload failed; retrying as document")
                        await call.message.answer_document(
                            document=ProgressFSInputFile(saved_path, upload_progress),
                            caption=video_caption,
                        )
                else:
                    logger.info("Sending native %s media as a Telegram document", saved_path.suffix)
                    await call.message.answer_document(document=upload_file, caption=video_caption)'''
    if old_block in source:
        write("src/telegram.py", source.replace(old_block, new_block, 1))
    elif new_block not in source:
        raise RuntimeError("Could not update Telegram video/document routing")

    write("src/thumbnail.py", THUMBNAIL_MODULE + "\n")
    write("tests/test_thumbnail_retrieval.py", THUMBNAIL_TEST + "\n")
    append_dependency()
    replace_test_method()
    replace_once(
        "tests/test_downloader_formats.py",
        '        self.assertIn("duplicate", options["extractor_args"]["youtube"]["formats"])\n',
        '        self.assertIn("duplicate", options["extractor_args"]["youtube"]["formats"])\n        self.assertIn("mweb", options["extractor_args"]["youtube"]["player_client"])\n',
        "PO-token player client option test",
    )
    replace_once(
        "tests/test_media_normalization.py",
        "# A one-minute 720p delivery encode is around 10 MB, not 41 MB.\n        self.assertIn(720, sizes)\n        self.assertNotEqual(sizes[720], downloader._human_size(41_000_000))",
        "# The chooser now estimates the original video and audio stream sizes.\n        self.assertIn(720, sizes)\n        self.assertEqual(sizes[720], downloader._human_size(41_000_000))",
        "native source-size estimate test",
    )

    # The requirements hash invalidates old venv caches; these assertions also
    # prevent an old plugin version from being treated as a valid cache hit.
    for workflow_path in (".github/workflows/telegram-bot.yml", ".github/workflows/youtube-download.yml"):
        workflow_source = read(workflow_path)
        version_line = "assert m.version('yt-dlp') == '2026.12.06'\n"
        plugin_line = "          assert m.version('bgutil-ytdlp-pot-provider') == '2.0.2'\n"
        if plugin_line not in workflow_source:
            if version_line not in workflow_source:
                raise RuntimeError(f"Could not add PO-token version check to {workflow_path}")
            workflow_source = workflow_source.replace(version_line, version_line + plugin_line)
            write(workflow_path, workflow_source)

    patch_workflow(
        ".github/workflows/telegram-bot.yml",
        "      - name: بازیابی وزن‌های OpenModerate از library",
    )
    patch_workflow(
        ".github/workflows/youtube-download.yml",
        "      - name: بازیابی دیتابیس کاربران تلگرام",
    )

    # Verify all edited Python source parses before reporting success.
    for relative in ("src/downloader.py", "src/telegram.py", "src/rubika.py", "src/thumbnail.py", "tests/test_media_normalization.py"):
        ast.parse(read(relative), filename=relative)

    print("TLP Downloader v3.4 media fixes applied.")
    print("- Native video containers/codecs are preserved; no mandatory H.264/MP4 transcode.")
    print("- Thumbnail URLs are retried, validated with Pillow, and fetched by video ID even if metadata extraction fails.")
    print("- Telegram sends non-MP4 containers as documents.")
    print("- BGUtil PO-token provider is installed/cached/started in both workflows.")
    print("- YouTube 403/thumbnail-only failures are reported distinctly from quality errors.")


if __name__ == "__main__":
    main()
