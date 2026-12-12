"""Robust YouTube thumbnail retrieval with URL fallbacks and image validation."""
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
    return False
