"""Fail-closed video screening for Rubika deliveries using OpenModerate."""
from __future__ import annotations

import logging
import os
import time
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _moderator():
    # OpenModerate documents these two categories for explicit-content-only checks.
    from openmoderate import Moderator

    preset = (os.getenv("OPENMODERATE_PRESET") or "balanced").strip().lower()
    if preset not in {"fast", "balanced", "accurate"}:
        preset = "balanced"
    return Moderator(preset=preset, categories=["nudity", "sexual_activity"])


def moderate_video_file(path: str | Path) -> tuple[bool, str]:
    """Return (allowed, explanation). Errors and incomplete scans block delivery."""
    video = Path(path)
    try:
        if not video.is_file() or video.stat().st_size <= 0:
            return False, "فایل ویدیو معتبر نیست؛ بررسی محتوا انجام نشد."
        max_bytes = int(os.getenv("OPENMODERATE_MAX_VIDEO_BYTES", str(100 * 1024 * 1024)))
        if video.stat().st_size > max_bytes:
            return False, "حجم ویدیو از سقف بررسی محتوایی بیشتر است؛ برای ایمنی ارسال نشد."

        fps = float(os.getenv("OPENMODERATE_VIDEO_FPS", "4.0"))
        max_seconds = int(os.getenv("OPENMODERATE_MAX_VIDEO_SECONDS", "1800"))
        load_started = time.monotonic()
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
        truncated = result.get("truncated", False) if isinstance(result, dict) else getattr(result, "truncated", False)
        if bool(truncated):
            return False, "بررسی ویدیو کامل نشد؛ برای ایمنی ارسال نشد."
        safe = result.get("is_safe") if isinstance(result, dict) else getattr(result, "is_safe", None)
        if safe is not None and bool(safe):
            return True, "ویدیو از بررسی محتوای تصویری عبور کرد."
        if safe is not None and not bool(safe):
            segments = result.get("segments", []) if isinstance(result, dict) else (getattr(result, "segments", None) or [])
            labels = []
            for item in segments:
                name = item.get("name", "محتوای صریح") if isinstance(item, dict) else getattr(item, "name", "محتوای صریح")
                labels.append(str(name))
            detail = "، ".join(sorted(set(labels))[:4]) or "محتوای صریح"
            return False, f"ویدیو احتمالاً شامل محتوای ممنوع است ({detail})؛ ارسال نشد."
        return False, "نتیجه بررسی محتوایی قابل‌اعتماد نبود؛ برای ایمنی ارسال نشد."
    except Exception as exc:
        logger.exception("OpenModerate video screening failed")
        detail = " ".join(str(exc or "").replace("\r", " ").replace("\n", " ").split())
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
        )
