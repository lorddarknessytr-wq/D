"""GitHub-side Rubino preparation pipeline.

GitHub Actions is the only component that contacts YouTube, selects quality,
downloads videos, builds captions, and stores media under downloads/rubino/<channel>/ with per-channel metadata in rubino/<channel>/data.json.
Runflare only receives the committed raw GitHub file URL plus publish metadata.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from urllib.parse import parse_qs, urlparse

from src.downloader import (
    _run_ytdlp,
    download_video,
    extract_video_info,
    get_available_quality_sizes,
    normalize_youtube_url,
)
from src.owner import get_owner_chat_id
from src.repository import MAX_GITHUB_FILE_BYTES, ROOT, _STORAGE_LOCK, commit_current_repo
from src.rubino_control import _CONTROL_LOCK, _format_title, _safe_slug, load_control, save_control

LOG = logging.getLogger("rubino-github-pipeline")
RUBINO_DIR = ROOT / "rubino"
RUBINO_DOWNLOAD_DIR = ROOT / "downloads" / "rubino"
RUBINO_WORK_DIR = ROOT / "downloads" / ".rubino-work"
DISPATCH_STATE_FILE = RUBINO_DIR / "dispatch_state.json"
BRANCH = (os.getenv("GITHUB_REF_NAME") or "main").strip()
REPOSITORY = (os.getenv("GITHUB_REPOSITORY") or "lorddarknessytr-wq/D").strip()
MAX_GITHUB_VIDEO_BYTES = min(MAX_GITHUB_FILE_BYTES, 95 * 1024 * 1024)
CHANNEL_SCAN_SECONDS = 300
PIPELINE_POLL_SECONDS = 20
# A fresh ID is generated for every Actions process. Each configured channel
# therefore receives one immediate scan after startup, even when the persisted
# five-minute scan timestamp is recent.
_PROCESS_BOOT_ID = uuid.uuid4().hex


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return default.copy()
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"فایل {path.name} خراب یا غیرقابل‌خواندن است: {exc}") from exc
    return value if isinstance(value, dict) else default.copy()


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


_SEED_TS_RETRY_AFTER: dict[str, float] = {}


def _refresh_job_caption(job: dict[str, Any]) -> None:
    """Queued jobs keep a caption snapshot from creation time. Before preparing a job,
    use the channel's CURRENT caption (edited via the bot) so captions never go out stale/empty."""
    try:
        if job.get("caption_locked"):
            return
        control = json.loads((RUBINO_DIR / "control.json").read_text(encoding="utf-8"))
        account = next((a for a in control.get("accounts", []) if isinstance(a, dict)
                        and str(a.get("id")) == str(job.get("account_id"))), None)
        if not account:
            return
        slug = str(job.get("channel_slug") or "")
        channel = next((c for c in account.get("channels", []) if isinstance(c, dict)
                        and (str(c.get("slug") or "") == slug or str(c.get("id") or "") == str(job.get("channel_id") or "#"))), None)
        fresh = str((channel or {}).get("caption") or account.get("caption") or "").strip()
        if fresh:
            job["caption"] = fresh
    except Exception:
        pass


def _final_caption(title: str, caption: str) -> str:
    title_text = _format_title(str(title or "").strip())
    caption_text = _format_title(str(caption or "").strip())
    return "\n\n".join(part for part in (title_text, caption_text) if part)


def _safe_positive_int(value: Any) -> int:
    try:
        return max(0, int(float(value or 0)))
    except (TypeError, ValueError, OverflowError):
        return 0


def _rubino_title_key(value: Any) -> str:
    """Normalize a YouTube title exactly as Runflare does for caption dedupe."""
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = text.replace("\u200b", "").replace("\ufeff", "").replace("\u200c", " ")
    text = text.replace("ي", "ی").replace("ى", "ی").replace("ك", "ک")
    first_line = next((line.strip() for line in text.replace("\r", "").splitlines() if line.strip()), "")
    return " ".join(first_line.split()).casefold()


def _channel_auto_quality(account_settings: dict[str, Any], control: dict[str, Any]) -> int:
    """Keep automatic channel downloads at least 1920p target; use best available below it."""
    configured = account_settings.get("quality") or (control.get("global") or {}).get("preferred_quality") or 0
    try:
        configured_quality = int(float(configured))
    except (TypeError, ValueError, OverflowError):
        configured_quality = 0
    return min(4320, max(1920, configured_quality))


def _prepare_work_dir(job_id: str) -> Path:
    """Return a stable, per-job workspace so a failed download can resume."""
    safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", str(job_id or "job"))[:100] or "job"
    return ROOT / "downloads" / ".rubino-work" / safe_id


def _read_prepare_checkpoint(job_id: str) -> dict[str, Any]:
    path = _prepare_work_dir(job_id) / "checkpoint.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _save_prepare_checkpoint(job_id: str, value: dict[str, Any]) -> None:
    path = _prepare_work_dir(job_id) / "checkpoint.json"
    _atomic_json(path, value)


def _archive_record(channel_slug: str, video_id: str) -> dict[str, Any] | None:
    """Find a valid archive record and verify its binary before reusing it."""
    index_path = ROOT / "rubino" / _safe_slug(channel_slug, "unknown-channel") / "data.json"
    index = _read_json(index_path, {"videos": []})
    for record in reversed(index.get("videos") or []):
        if not isinstance(record, dict) or str(record.get("youtube_id") or "") != video_id:
            continue
        relative = str(record.get("file") or "").strip()
        if not relative:
            continue
        candidate = (ROOT / relative).resolve()
        try:
            candidate.relative_to(ROOT.resolve())
        except ValueError:
            continue
        if not candidate.is_file() or candidate.stat().st_size < 5_000:
            continue
        expected_sha = str(record.get("sha256") or "").strip().lower()
        if expected_sha and _sha256(candidate).lower() != expected_sha:
            continue
        return dict(record)
    return None


def _metadata_from_archive_record(record: dict[str, Any], channel_slug: str) -> dict[str, Any]:
    return {
        "id": str(record.get("youtube_id") or ""),
        "title": str(record.get("title") or record.get("youtube_id") or ""),
        "upload_date": str(record.get("upload_date") or ""),
        "description": str(record.get("description") or ""),
        "width": _safe_positive_int(record.get("video_width")),
        "height": _safe_positive_int(record.get("video_height") or record.get("quality")),
        "duration": _safe_positive_int(record.get("video_duration")),
        "channel": str(record.get("youtube_channel_title") or channel_slug),
        "uploader": str(record.get("youtube_channel_title") or channel_slug),
        "uploader_id": str(record.get("channel_handle") or channel_slug),
        "channel_id": "",
    }


def _safe_extension(path: Path) -> str:
    extension = path.suffix.lower()
    return extension if re.fullmatch(r"\.[a-z0-9]{1,8}", extension) else ".mkv"


def _video_available_sizes(info: dict[str, Any]) -> list[int]:
    sizes = get_available_quality_sizes(info)
    values = []
    for key in sizes:
        try:
            value = int(key)
        except (TypeError, ValueError):
            continue
        if 90 <= value <= 4320:
            values.append(value)
    return sorted(set(values))


def _choose_quality(info: dict[str, Any], requested: int) -> int:
    available = _video_available_sizes(info)
    if not available:
        raise RuntimeError("هیچ کیفیت قابل‌دانلودی برای این ویدیو از یوتیوب دریافت نشد.")
    if requested in available:
        return requested
    lower = [height for height in available if height < requested]
    if lower:
        return max(lower)
    # If YouTube only exposes resolutions above the requested target, select
    # the smallest available source rather than silently downgrading to audio.
    return min(available)


def _fit_quality_to_github(info: dict[str, Any], quality: int) -> int:
    """Lower the quality until the estimated file fits the GitHub size limit (long videos)."""
    try:
        limit = int(MAX_GITHUB_VIDEO_BYTES * 0.88)
        duration = float(info.get("duration") or 0)
        formats = [f for f in (info.get("formats") or []) if isinstance(f, dict)]

        def size_of(fmt: dict[str, Any]) -> float:
            value = fmt.get("filesize") or fmt.get("filesize_approx")
            if value:
                return float(value)
            tbr = float(fmt.get("tbr") or 0)
            return tbr * 1000 / 8 * duration if tbr and duration else 0.0

        audio = max([size_of(f) for f in formats if f.get("vcodec") in (None, "none") and f.get("acodec") not in (None, "none")] or [0.0])
        heights = sorted({int(f.get("height") or 0) for f in formats if f.get("vcodec") not in (None, "none") and int(f.get("height") or 0) > 0}, reverse=True)
        for height in [h for h in heights if h <= quality]:
            video = max([size_of(f) for f in formats if int(f.get("height") or 0) == height and f.get("vcodec") not in (None, "none")] or [0.0])
            if video <= 0 or video + audio <= limit:
                return height
        lower = [h for h in heights if h <= quality]
        return min(lower) if lower else quality
    except Exception:
        return quality


def _raw_file_url(relative_path: str) -> str:
    safe_repo = REPOSITORY.strip("/")
    safe_branch = BRANCH.strip("/")
    path = "/".join(part for part in relative_path.replace("\\", "/").split("/") if part)
    return f"https://raw.githubusercontent.com/{safe_repo}/{safe_branch}/{path}"


def _blob_file_url(relative_path: str) -> str:
    safe_repo = REPOSITORY.strip("/")
    safe_branch = BRANCH.strip("/")
    path = "/".join(part for part in relative_path.replace("\\", "/").split("/") if part)
    return f"https://github.com/{safe_repo}/blob/{safe_branch}/{path}"


def _ensure_archive_push(branch: str) -> None:
    """Push only commits still ahead of remote, avoiding blind concurrent pushes."""
    branch = (branch or "main").strip()
    for attempt in range(3):
        fetch = subprocess.run(
            ["git", "fetch", "origin", branch], cwd=str(ROOT),
            capture_output=True, text=True, timeout=180,
        )
        if fetch.returncode != 0:
            raise RuntimeError("دریافت آخرین شاخهٔ GitHub ناموفق بود: " + (fetch.stderr or fetch.stdout)[-400:])
        ahead = subprocess.run(
            ["git", "rev-list", "--count", f"origin/{branch}..HEAD"], cwd=str(ROOT),
            capture_output=True, text=True, timeout=60,
        )
        if ahead.returncode != 0:
            raise RuntimeError("بررسی commitهای push نشده ناموفق بود: " + (ahead.stderr or ahead.stdout)[-300:])
        try:
            ahead_count = int((ahead.stdout or "0").strip() or "0")
        except ValueError as exc:
            raise RuntimeError("خروجی بررسی commitهای Git نامعتبر بود.") from exc
        if ahead_count <= 0:
            return
        if ahead_count > 1:
            base = subprocess.run(["git", "merge-base", "HEAD", f"origin/{branch}"], cwd=str(ROOT),
                                  capture_output=True, text=True, timeout=60).stdout.strip()
            if base:
                subprocess.run(["git", "reset", "--soft", base], cwd=str(ROOT), capture_output=True, text=True, timeout=60)
                subprocess.run(["git", "commit", "--allow-empty", "-m", "ذخیره فشردهٔ آرشیو و وضعیت روبینو"],
                               cwd=str(ROOT), capture_output=True, text=True, timeout=120)
        rebase = subprocess.run(
            ["git", "rebase", "--autostash", "-X", "theirs", f"origin/{branch}"], cwd=str(ROOT),
            capture_output=True, text=True, timeout=180,
        )
        if rebase.returncode != 0:
            subprocess.run(["git", "rebase", "--abort"], cwd=str(ROOT), capture_output=True, text=True, timeout=60)
            raise RuntimeError("ادغام commitهای هم‌زمان GitHub ناموفق بود: " + (rebase.stderr or rebase.stdout)[-500:])
        push = subprocess.run(
            ["git", "push", "origin", f"HEAD:refs/heads/{branch}"], cwd=str(ROOT),
            capture_output=True, text=True, timeout=180,
        )
        if push.returncode == 0:
            return
        if attempt == 2:
            raise RuntimeError("ارسال نهایی آرشیو به GitHub ناموفق بود: " + (push.stderr or push.stdout)[-500:])
    raise RuntimeError("ارسال commitهای آرشیو به GitHub تأیید نشد.")


def _read_dispatch_state() -> dict[str, Any]:
    state = _read_json(DISPATCH_STATE_FILE, {"version": 1, "channels": {}, "updated_at": None})
    if not isinstance(state.get("channels"), dict):
        state["channels"] = {}
    return state


def _save_dispatch_state(state: dict[str, Any]) -> tuple[bool, str]:
    with _STORAGE_LOCK:
        state["version"] = 1
        state["updated_at"] = _now()
        _atomic_json(DISPATCH_STATE_FILE, state)
        return commit_current_repo(["rubino/dispatch_state.json"], "ذخیره وضعیت پایش کانال‌های روبینو")


def _write_channel_archive(
    video_path: Path,
    *,
    channel_slug: str,
    info: dict[str, Any],
    video_id: str,
    youtube_url: str,
    title: str,
    caption: str,
    final_caption: str,
    requested_quality: int,
    actual_quality: int,
    publish_mode: str,
    post_format: str,
    job_id: str,
) -> dict[str, Any]:
    if not video_path.is_file() or video_path.stat().st_size <= 0:
        raise RuntimeError("فایل ویدیوی دانلودشده وجود ندارد یا خالی است.")
    size = video_path.stat().st_size
    if size > MAX_GITHUB_VIDEO_BYTES:
        raise ValueError(
            f"حجم ویدیو {size / 1024 / 1024:.1f} مگابایت است؛ برای ثبت مستقیم در GitHub باید کمتر از ۹۵ مگابایت باشد."
        )
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", REPOSITORY):
        raise ValueError("GITHUB_REPOSITORY نامعتبر است؛ باید به‌شکل owner/repo باشد.")

    channel_slug = _safe_slug(channel_slug, "unknown-channel")
    video_id = re.sub(r"[^A-Za-z0-9_-]", "", str(video_id))
    if not video_id:
        raise ValueError("شناسهٔ ویدیوی یوتیوب معتبر نیست.")
    extension = _safe_extension(video_path)
    relative_dir = Path("rubino") / channel_slug
    relative_index = relative_dir / "data.json"
    absolute_index = ROOT / relative_index

    with _STORAGE_LOCK:
        absolute_index.parent.mkdir(parents=True, exist_ok=True)
        index = _read_json(absolute_index, {
            "version": 1,
            "youtube_channel": channel_slug,
            "updated_at": None,
            "videos": [],
        })
        records = index.get("videos") if isinstance(index.get("videos"), list) else []
        old = next(
            (record for record in records if isinstance(record, dict) and str(record.get("youtube_id")) == video_id),
            None,
        )

        # New media always lives below downloads/. If an older archive record
        # points into rubino/<channel>/, copy it into the canonical downloads
        # tree and update the index; leave the old file untouched for rollback.
        relative_file = Path("downloads") / "rubino" / channel_slug / f"{video_id}{extension}"
        if old and old.get("file"):
            old_path = str(old.get("file")).replace("\\", "/")
            if old_path.startswith("downloads/rubino/"):
                old_absolute = (ROOT / old_path).resolve()
                try:
                    old_absolute.relative_to(ROOT.resolve())
                except ValueError:
                    old_absolute = None
                if old_absolute and old_absolute.is_file() and old_absolute.stat().st_size > 0:
                    relative_file = Path(old_path)
        absolute_file = ROOT / relative_file
        absolute_file.parent.mkdir(parents=True, exist_ok=True)

        if absolute_file.is_file() and absolute_file.stat().st_size > 0:
            existing_sha = str(old.get("sha256") or "") if old and str(old.get("file") or "") == str(relative_file).replace("\\", "/") else ""
            actual_sha = _sha256(absolute_file)
            # If this is a new path from a previously committed download checkpoint,
            # only reuse it after hashing it. Otherwise a changed source is copied.
            source_sha = _sha256(video_path)
            if existing_sha and existing_sha != actual_sha:
                raise RuntimeError("هش فایل آرشیوشده با data.json یکسان نیست؛ برای جلوگیری از ارسال فایل خراب متوقف شد.")
            if actual_sha != source_sha:
                if existing_sha:
                    raise RuntimeError("فایل آرشیوشده با نسخهٔ دانلودشده یکسان نیست؛ از بازنویسی فایل جلوگیری شد.")
                shutil.copy2(video_path, absolute_file)
        else:
            shutil.copy2(video_path, absolute_file)

        sha = _sha256(absolute_file)
        relative_text = str(relative_file).replace("\\", "/")
        raw_url = _raw_file_url(relative_text)
        blob_url = _blob_file_url(relative_text)
        upload_date = str(info.get("upload_date") or "")
        record = {
            "youtube_id": video_id,
            "file": relative_text,
            "file_url": raw_url,
            "github_url": blob_url,
            "title": title,
            "caption": caption,
            "final_caption": final_caption,
            "publish_mode": publish_mode,
            "post_format": post_format,
            "date": _now(),
            "upload_date": upload_date,
            "upload_timestamp": _entry_precise_upload_epoch(info),
            "description": str(info.get("description") or "")[:5000],
            "youtube_url": youtube_url,
            "quality": actual_quality,
            "requested_quality": requested_quality,
            "video_width": _safe_positive_int(info.get("width")),
            "video_height": _safe_positive_int(info.get("height") or actual_quality),
            "video_duration": _safe_positive_int(info.get("duration")),
            "youtube_channel_title": str(info.get("channel") or info.get("uploader") or channel_slug),
            "channel_handle": str(info.get("uploader_id") or ""),
            "size_bytes": absolute_file.stat().st_size,
            "sha256": sha,
            "job_id": job_id,
        }
        if old:
            records[records.index(old)] = record
        else:
            records.append(record)
        index.update({
            "version": 1,
            "youtube_channel": channel_slug,
            "updated_at": _now(),
            "videos": records[-1000:],
        })
        _atomic_json(absolute_index, index)
        ok, detail = commit_current_repo(
            [relative_text, str(relative_index).replace("\\", "/")],
            f"ذخیره ویدیوی روبینو {channel_slug}/{video_id}",
        )
        if not ok:
            raise RuntimeError(f"آرشیو در مخزن D ثبت نشد؛ Runflare نباید فایل را مصرف کند. {detail}")
        _ensure_archive_push(BRANCH)
        return record


def _prepare_job(job: dict[str, Any]) -> dict[str, Any]:
    """Prepare a video using durable checkpoints; retries reuse prior completed stages."""
    job = dict(job or {})
    job_id = str(job.get("id") or uuid.uuid4().hex)
    youtube_url = normalize_youtube_url(str(job.get("youtube_url") or ""))
    _refresh_job_caption(job)
    requested_quality = int(job.get("quality") or 1080)
    work_dir = _prepare_work_dir(job_id)
    work_dir.mkdir(parents=True, exist_ok=True)
    checkpoint = _read_prepare_checkpoint(job_id)

    # A previously committed binary is the strongest checkpoint. It allows an
    # archive-index/control.json failure to continue without another YouTube download.
    hinted_video_id = str(job.get("youtube_id") or checkpoint.get("video_id") or "").strip()
    hinted_channel = _safe_slug(
        str(job.get("channel_slug") or job.get("channel_handle") or checkpoint.get("channel_slug") or ""),
        "manual",
    )
    existing_record = _archive_record(hinted_channel, hinted_video_id) if hinted_video_id else None

    if existing_record:
        info = _metadata_from_archive_record(existing_record, hinted_channel)
        video_id = hinted_video_id
        selected_quality = int(existing_record.get("quality") or requested_quality)
        actual_quality = selected_quality
        title = _format_title(str(job.get("title") or existing_record.get("title") or info.get("title") or video_id))
        caption = str(job.get("caption") or existing_record.get("caption") or "").strip()
        final_caption = _final_caption(title, caption)
        publish_mode = str(job.get("publish_mode") or existing_record.get("publish_mode") or "post").strip().lower()
        post_format = str(job.get("post_format") or existing_record.get("post_format") or "Reels")
        record = dict(existing_record)
        archived_path = str(record.get("file") or "").replace("\\", "/")
        if archived_path and not archived_path.startswith("downloads/rubino/"):
            legacy_media = (ROOT / archived_path).resolve()
            try:
                legacy_media.relative_to(ROOT.resolve())
            except ValueError:
                raise RuntimeError("مسیر آرشیو قدیمی خارج از مخزن است؛ برای امنیت فایل متوقف شد.")
            if not legacy_media.is_file():
                raise FileNotFoundError("فایل آرشیو قدیمی وجود ندارد؛ امکان انتقال به downloads فراهم نیست.")
            record = _write_channel_archive(
                legacy_media,
                channel_slug=hinted_channel,
                info=info,
                video_id=video_id,
                youtube_url=str(job.get("youtube_url") or existing_record.get("youtube_url") or f"https://www.youtube.com/watch?v={video_id}"),
                title=title,
                caption=caption,
                final_caption=final_caption,
                requested_quality=requested_quality,
                actual_quality=actual_quality,
                publish_mode=publish_mode,
                post_format=post_format,
                job_id=job_id,
            )
            LOG.info("Migrated legacy archive into downloads/ for job %s / video %s", job_id, video_id)
        else:
            LOG.info("Reusing committed downloads checkpoint for job %s / video %s", job_id, video_id)
    else:
        # Metadata/quality checkpoint survives a retry on the same Actions runner.
        cached_info = checkpoint.get("info") if isinstance(checkpoint.get("info"), dict) else None
        if cached_info and (not hinted_video_id or str(cached_info.get("id") or "") == hinted_video_id):
            info = dict(cached_info)
            video_id = str(info.get("id") or hinted_video_id).strip()
            selected_quality = int(checkpoint.get("selected_quality") or requested_quality)
            title = str(checkpoint.get("title") or job.get("title") or info.get("title") or video_id)
            caption = str(checkpoint.get("caption") or job.get("caption") or "").strip()
            final_caption = str(checkpoint.get("final_caption") or _final_caption(title, caption))
            publish_mode = str(checkpoint.get("publish_mode") or job.get("publish_mode") or "post").strip().lower()
            post_format = str(checkpoint.get("post_format") or job.get("post_format") or "Reels")
            LOG.info("Resuming job %s from saved YouTube metadata/quality checkpoint", job_id)
        else:
            info = extract_video_info(youtube_url)
            video_id = str(info.get("id") or job.get("youtube_id") or "").strip()
            if not video_id:
                raise RuntimeError("شناسهٔ ویدیوی یوتیوب از اطلاعات ویدیو دریافت نشد.")
            if job.get("youtube_id") and str(job["youtube_id"]) != video_id:
                raise RuntimeError("شناسهٔ ویدیو با لینک ثبت‌شده یکسان نیست؛ درخواست متوقف شد.")
            selected_quality = _choose_quality(info, requested_quality)
            selected_quality = _fit_quality_to_github(info, selected_quality)
            title = _format_title(str(job.get("title") or info.get("title") or video_id))
            caption = str(job.get("caption") or "").strip()
            final_caption = _final_caption(title, caption)
            publish_mode = str(job.get("publish_mode") or "post").strip().lower()
            post_format = str(job.get("post_format") or "Reels")
            # Store only stable metadata needed by the archive; yt-dlp will refresh
            # expiring media URLs when the actual download runs.
            stable_info = {
                key: info.get(key) for key in (
                    "id", "title", "description", "upload_date", "release_timestamp",
                    "timestamp", "upload_timestamp", "width", "height", "duration",
                    "channel", "uploader", "uploader_id", "channel_id",
                )
            }
            checkpoint = {
                "version": 1, "job_id": job_id, "video_id": video_id, "youtube_url": youtube_url,
                "info": stable_info, "selected_quality": selected_quality, "requested_quality": requested_quality,
                "title": title, "caption": caption, "final_caption": final_caption,
                "publish_mode": publish_mode, "post_format": post_format,
                "channel_slug": _safe_slug(str(job.get("channel_slug") or job.get("channel_handle") or info.get("uploader_id") or info.get("channel") or "manual"), "manual"),
                "updated_at": _now(),
            }
            _save_prepare_checkpoint(job_id, checkpoint)

        if publish_mode not in {"post", "story"}:
            publish_mode = "post"
        if post_format not in {"Reels", "Simple"}:
            post_format = "Reels"
        selected_quality = max(90, min(4320, int(selected_quality)))
        actual_quality = selected_quality
        channel_id_hint = str(info.get("channel_id") or job.get("channel_id") or "").strip()
        safe_fallback = f"channel-{channel_id_hint[-8:].lower()}" if channel_id_hint else f"video-{video_id[:8].lower()}"
        channel_slug = _safe_slug(
            str(job.get("channel_slug") or job.get("channel_handle") or info.get("uploader_id") or info.get("channel") or channel_id_hint or checkpoint.get("channel_slug") or "manual"),
            safe_fallback,
        )
        checkpoint.update({
            "video_id": video_id, "channel_slug": channel_slug, "selected_quality": selected_quality,
            "title": title, "caption": caption, "final_caption": final_caption,
            "publish_mode": publish_mode, "post_format": post_format, "updated_at": _now(),
        })
        _save_prepare_checkpoint(job_id, checkpoint)

        # Reuse a committed binary even if its per-channel metadata index was the
        # stage that failed previously.
        canonical_dir = ROOT / "downloads" / "rubino" / channel_slug
        canonical_matches = [p for p in canonical_dir.glob(f"{video_id}.*") if p.is_file() and p.stat().st_size > 5_000]
        if canonical_matches:
            downloaded = max(canonical_matches, key=lambda p: p.stat().st_mtime)
            LOG.info("Reusing durable video file after archive-index retry: %s", downloaded.relative_to(ROOT))
        else:
            work_video = checkpoint.get("download_path")
            downloaded = Path(str(work_video)).resolve() if work_video else Path()
            if not work_video or not downloaded.is_file() or downloaded.stat().st_size < 5_000:
                # download_video uses continuedl=True. A retained .part file in
                # this stable workspace can therefore continue after a transient CDN error.
                downloaded = download_video(youtube_url, selected_quality, work_dir, exact_quality=True)
            downloaded = Path(downloaded)
            if not downloaded.is_file() or downloaded.stat().st_size < 5_000:
                raise RuntimeError("دانلود ویدیوی یوتیوب کامل نشد یا فایل خروجی معتبر نیست.")
            checkpoint.update({
                "download_path": str(downloaded),
                "download_sha256": _sha256(downloaded),
                "download_size": downloaded.stat().st_size,
                "download_completed_at": _now(),
                "updated_at": _now(),
            })
            _save_prepare_checkpoint(job_id, checkpoint)

        selected_marker = info.get("_tlp_selected_resolution")
        if selected_marker:
            try:
                actual_quality = int(selected_marker)
            except (TypeError, ValueError):
                pass
        record = _write_channel_archive(
            downloaded, channel_slug=channel_slug, info=info, video_id=video_id,
            youtube_url=youtube_url, title=title, caption=caption, final_caption=final_caption,
            requested_quality=requested_quality, actual_quality=actual_quality,
            publish_mode=publish_mode, post_format=post_format, job_id=job_id,
        )
        # The final file is committed in downloads/rubino. The temporary checkpoint
        # can now be removed; a retry will find the durable archive record/file.
        shutil.rmtree(work_dir, ignore_errors=True)

    return {
        "status": "ready",
        "youtube_id": video_id,
        "title": title,
        "description": str(record.get("description") or info.get("description") or "")[:5000],
        "caption": caption,
        "final_caption": final_caption,
        "file_name": Path(record["file"]).name,
        "file_path": record["file"],
        "file_url": record["file_url"],
        "github_url": record["github_url"],
        "sha256": record["sha256"],
        "size_bytes": record["size_bytes"],
        "quality": record["quality"],
        "requested_quality": requested_quality,
        "video_width": record.get("video_width") or 0,
        "video_height": record.get("video_height") or actual_quality,
        "video_duration": record.get("video_duration") or 0,
        "is_long": int(record.get("video_duration") or 0) > 300,
        "publish_mode": publish_mode,
        "post_format": post_format,
        "prepared_at": _now(),
        "youtube_url": youtube_url,
        "channel_slug": record.get("youtube_channel") or job.get("channel_slug") or "manual",
    }


def _read_runflare_state() -> dict[str, Any]:
    url = f"https://raw.githubusercontent.com/{REPOSITORY}/{BRANCH}/rubino/state.json?ts={int(time.time())}"
    request = Request(url, headers={"User-Agent": "TLP-Rubino-GitHub-Pipeline/1.0", "Cache-Control": "no-cache"})
    try:
        with urlopen(request, timeout=15) as response:
            value = json.loads(response.read().decode("utf-8-sig"))
            if not isinstance(value, dict):
                return {"_unavailable": True, "_error": "state.json root is not an object"}
            return value
    except HTTPError as exc:
        if exc.code == 404:
            # A genuinely absent state file is equivalent to an empty ledger.
            return {}
        detail = f"HTTP {exc.code}"
        LOG.warning("خواندن وضعیت Runflare ناموفق بود: %s", detail)
        return {"_unavailable": True, "_error": detail}
    except (URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        detail = f"{type(exc).__name__}: {exc}"[:400]
        LOG.warning("ارتباط با فایل state.json روبینو برقرار نشد: %s", detail)
        return {"_unavailable": True, "_error": detail}


def _pending_owner_recovery_jobs(control: dict[str, Any], remote_state: dict[str, Any]) -> set[str]:
    """Find jobs whose explicit owner-confirmed retry has not reached Runflare yet."""
    applied = {str(value) for value in (remote_state.get("applied_recovery_actions") or [])}
    pending: set[str] = set()
    for action in control.get("recovery_actions", []) or []:
        if not isinstance(action, dict):
            continue
        action_id = str(action.get("id") or "")
        job_id = str(action.get("job_id") or "")
        if (action_id and action_id not in applied and job_id
                and action.get("action") == "retry_not_published"
                and action.get("confirmation") == "owner_checked_not_published"):
            pending.add(job_id)
    return pending


def _sync_remote_completions(control: dict[str, Any], remote_state: dict[str, Any]) -> bool:
    remote_jobs = remote_state.get("jobs") if isinstance(remote_state.get("jobs"), dict) else {}
    pending_recovery_jobs = _pending_owner_recovery_jobs(control, remote_state)
    changed = False
    for job in control.get("jobs", []):
        if not isinstance(job, dict):
            continue
        state_item = remote_jobs.get(str(job.get("id") or ""))
        if not isinstance(state_item, dict):
            continue
        remote_status = str(state_item.get("status") or "")
        # A previous failed/unknown state must not overwrite the owner's new
        # ready state before Runflare consumes the explicit recovery action.
        if str(job.get("id") or "") in pending_recovery_jobs:
            continue
        remote_error = str(state_item.get("error") or "")
        if remote_status == "unknown" and (
            "invalidinput" in remote_error.casefold().replace(" ", "")
            or "invalid_input" in remote_error.casefold()
        ) and job.get("status") not in {"failed", "published"}:
            # MAXRubika's InvalidInput is an explicit server-side rejection.
            # Unlike a timeout, it cannot represent an accepted publish request.
            job.update({
                "status": "failed",
                "error": remote_error[:900] + " | Classified as explicit Rubino INVALID_INPUT rejection",
                "failed_at": _now(),
            })
            changed = True
            continue
        if remote_status == "published" and job.get("status") != "published":
            job.update({"status": "published", "published_at": state_item.get("updated_at") or _now()})
            changed = True
        elif remote_status == "failed" and job.get("status") not in {"failed", "published"}:
            job.update({"status": "failed", "error": state_item.get("error") or "Runflare upload failed", "failed_at": _now()})
            changed = True
        elif ((remote_status in {"unknown", "not_confirmed"} or job.get("status") == "unknown")
              and job.get("status") not in {"failed", "published"}):
            # No job may stay "unknown": uncertain results become failed so the queue never stalls.
            job.update({
                "status": "failed",
                "error": "نتیجه انتشار قطعی نشد؛ به‌عنوان ناموفق ثبت شد. در صورت درخواست دوباره، از نو بررسی می‌شود.",
                "failed_at": _now(),
            })
            changed = True
    return changed


def _is_permanently_unavailable(error: BaseException) -> bool:
    message = str(error or "").casefold().replace("’", "'").replace("‘", "'")
    markers = (
        "this content isn't available", "this content is not available", "this video is unavailable",
        "video unavailable", "this video has been removed", "video has been removed",
        "the uploader has made this video unavailable", "this is a private video", "private video",
        "members-only content", "members only content", "not available in your country",
    )
    return any(marker in message for marker in markers)


async def _notify_owner(bot, message: str) -> None:
    """PM only for new videos/errors; all other events go to the log group."""
    from src.log_router import route

    async def _send(text: str) -> None:
        await _notify_owner_raw(bot, text)

    await route(bot, str(message), _send)


async def _notify_owner_raw(bot: Any, message: str) -> None:
    try:
        owner_chat_id = await asyncio.to_thread(get_owner_chat_id)
        if owner_chat_id:
            await bot.send_message(owner_chat_id, message[:3500])
    except Exception:
        LOG.exception("اطلاع‌رسانی نتیجه آماده‌سازی به مالک تلگرام ناموفق بود")


def _raw_channel_entries(channel: dict[str, Any]) -> list[dict[str, Any]]:
    """Fetch a channel's uploads without relying on its /videos tab.

    YouTube sometimes returns ``This channel does not have a videos tab`` for
    the channel page, even when the channel has public uploads. The uploads
    playlist (UU + the channel ID suffix) is the canonical fallback. RSS is a
    final lightweight fallback when yt-dlp cannot read that playlist.
    """
    from src.youtube_channels import (
        _KNOWN_HANDLE_CHANNEL_IDS,
        _channel_id_from_page,
        _parse_channel_reference,
        _rss_channel_entries,
    )

    reference = str(
        channel.get("channel_id")
        or channel.get("reference")
        or channel.get("handle")
        or ""
    ).strip()
    if not reference:
        raise RuntimeError("شناسهٔ کانال یوتیوب خالی است.")

    channel_id = ""
    handle = ""
    if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", reference):
        channel_id = reference
    else:
        try:
            parsed_id, parsed_handle = _parse_channel_reference(reference)
            channel_id = parsed_id or ""
            handle = parsed_handle or ""
        except Exception:
            # A plain channel handle is also accepted in the stored config.
            handle = reference.lstrip("@").strip()

    if not handle:
        stored_handle = str(channel.get("handle") or "").strip()
        if stored_handle.startswith("@"):
            handle = stored_handle[1:].casefold()

    if not channel_id and handle:
        channel_id = _KNOWN_HANDLE_CHANNEL_IDS.get(handle.casefold(), "")
        if not channel_id:
            try:
                channel_id = _channel_id_from_page(handle)
            except Exception as exc:
                LOG.debug("Could not resolve YouTube handle %s through page HTML: %s", handle, exc)

    if not re.fullmatch(r"UC[A-Za-z0-9_-]{22}", channel_id):
        raise RuntimeError(
            f"شناسهٔ کانال از آدرس {reference!r} قابل استخراج نیست؛ لینک کامل کانال یا شناسه UC را ثبت کن."
        )

    # A channel's uploads playlist ID is obtained by replacing the UC prefix
    # with UU. This avoids the brittle /videos tab extractor entirely.
    uploads_playlist_id = "UU" + channel_id[2:]
    playlist_url = f"https://www.youtube.com/playlist?list={uploads_playlist_id}"
    # Keep channel scans on the same guarded yt-dlp path as individual videos.
    # This applies the shared request cooldown, cookies, proxy, IPv4 policy,
    # PO-token provider and network/rate-limit retry behavior consistently.
    options: dict[str, Any] = {
        "ignoreerrors": True,
        "extract_flat": "in_playlist",
        "skip_download": True,
        "playlistend": 5000,
        "noplaylist": False,
        "socket_timeout": 30,
        "extractor_retries": 3,
        "retries": 3,
    }

    errors: list[str] = []
    try:
        result = _run_ytdlp(playlist_url, download=False, extra_options=options)
        if isinstance(result, dict):
            entries = [
                item for item in (result.get("entries") or [])
                if isinstance(item, dict) and item.get("id")
            ]
            if entries:
                return entries
            errors.append("Uploads Playlist returned no entries")
        else:
            errors.append("Uploads Playlist returned an invalid response")
    except Exception as exc:
        errors.append(f"Uploads Playlist: {type(exc).__name__}: {exc}")

    # The public RSS feed is useful as a fallback (usually the latest uploads).
    try:
        rss_entries = _rss_channel_entries(channel_id, limit=50)
        if rss_entries:
            return [
                item for item in rss_entries
                if isinstance(item, dict) and item.get("id")
            ]
        errors.append("YouTube RSS returned no entries")
    except Exception as exc:
        errors.append(f"RSS: {type(exc).__name__}: {exc}")

    detail = " | ".join(errors[-3:])[:700]
    raise RuntimeError(
        f"فهرست ویدیوهای کانال {channel_id} از Uploads Playlist و RSS دریافت نشد: {detail}"
    )
def _job_video_id(job: dict[str, Any]) -> str:
    """Return a normalized YouTube video ID for queued-job deduplication."""
    direct = str(job.get("youtube_id") or "").strip()
    if direct:
        return direct
    url = str(job.get("youtube_url") or job.get("url") or "").strip()
    if not url:
        return ""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").casefold()
        if host.endswith("youtu.be"):
            return parsed.path.strip("/").split("/")[0]
        query_id = parse_qs(parsed.query).get("v", [""])[0]
        if query_id:
            return query_id
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) >= 2 and parts[0].casefold() in {"shorts", "live", "embed", "v"}:
            return parts[1]
    except Exception:
        return ""
    return ""


def _has_active_video_job(jobs: list[dict[str, Any]], account_id: str, video_id: str) -> bool:
    active_statuses = {"queued", "preparing", "ready", "unknown", "downloading", "publishing", "published"}
    return any(
        isinstance(item, dict)
        and str(item.get("account_id") or "") == str(account_id)
        and _job_video_id(item) == str(video_id)
        and str(item.get("status") or "").casefold() in active_statuses
        for item in jobs
    )


def _entry_precise_upload_epoch(entry: dict[str, Any]) -> int | None:
    """Return only a precise timestamp; date-only metadata is intentionally excluded."""
    from datetime import datetime, timezone

    if not isinstance(entry, dict):
        return None
    for field in ("release_timestamp", "timestamp", "upload_timestamp", "published_at"):
        value = entry.get(field)
        if value in (None, ""):
            continue
        try:
            text_value = str(value).strip()
            # YYYYMMDD is a calendar date, not a Unix epoch.
            if re.fullmatch(r"\d{8}", text_value) and 1900 <= int(text_value[:4]) <= 2200:
                continue
            number = float(value)
            if number > 0:
                # Some extractors expose milliseconds rather than seconds.
                if number > 10_000_000_000:
                    number /= 1000.0
                return int(number)
        except (TypeError, ValueError, OverflowError):
            pass
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return int(parsed.timestamp())
        except (TypeError, ValueError, OverflowError):
            pass
    return None


def _entry_day_epoch(entry: dict[str, Any]) -> int | None:
    """Return UTC midnight for date-only YouTube metadata, if available."""
    from datetime import datetime, timezone
    if not isinstance(entry, dict):
        return None
    for field in ("upload_date", "release_date"):
        value = str(entry.get(field) or "").strip()
        if not value:
            continue
        for fmt in ("%Y%m%d", "%Y-%m-%d"):
            try:
                return int(datetime.strptime(value[:10], fmt).replace(tzinfo=timezone.utc).timestamp())
            except ValueError:
                continue
    return None


def _entry_upload_epoch(entry: dict[str, Any]) -> int | None:
    """Return a best-effort UTC upload time, including date-only fallback."""
    from datetime import datetime, timezone

    precise = _entry_precise_upload_epoch(entry)
    if precise is not None:
        return precise
    for field in ("upload_date", "release_date"):
        value = str(entry.get(field) or "").strip()
        if not value:
            continue
        for fmt in ("%Y%m%d", "%Y-%m-%d"):
            try:
                return int(datetime.strptime(value[:10], fmt).replace(tzinfo=timezone.utc).timestamp())
            except ValueError:
                continue
    return None


def _channel_entries_order(
    entries: list[dict[str, Any]],
    rss_entries: list[dict[str, Any]] | None = None,
) -> str:
    """Resolve upload order, preferring YouTube's newest-first RSS sequence.

    Flat playlist entries often contain only date-level metadata. RSS ordering
    is more useful in that case and must take precedence over coarse dates.
    """
    if rss_entries:
        positions = {
            str(item.get("id") or "").strip(): index
            for index, item in enumerate(entries)
            if isinstance(item, dict) and str(item.get("id") or "").strip()
        }
        overlap = [
            positions[str(item.get("id") or "").strip()]
            for item in rss_entries
            if isinstance(item, dict)
            and str(item.get("id") or "").strip() in positions
        ]
        if len(overlap) >= 2:
            increasing = sum(left < right for left, right in zip(overlap, overlap[1:]))
            decreasing = sum(left > right for left, right in zip(overlap, overlap[1:]))
            if increasing > decreasing:
                return "newest_first"
            if decreasing > increasing:
                return "oldest_first"

    precise = [
        (index, _entry_precise_upload_epoch(item))
        for index, item in enumerate(entries) if isinstance(item, dict)
    ]
    precise = [(index, epoch) for index, epoch in precise if epoch is not None]
    if len(precise) >= 2:
        first_epoch, last_epoch = precise[0][1], precise[-1][1]
        if first_epoch > last_epoch:
            return "newest_first"
        if first_epoch < last_epoch:
            return "oldest_first"

    # Date-only order is accepted only when the first and last dates differ.
    dated = [(index, _entry_upload_epoch(item)) for index, item in enumerate(entries)]
    dated = [(index, epoch) for index, epoch in dated if epoch is not None]
    if len(dated) >= 2:
        first_epoch, last_epoch = dated[0][1], dated[-1][1]
        if first_epoch > last_epoch:
            return "newest_first"
        if first_epoch < last_epoch:
            return "oldest_first"
    return "unknown"


def _channel_rss_entries(channel: dict[str, Any], limit: int = 50) -> list[dict[str, Any]]:
    """Read the channel's newest-first RSS feed to establish playlist order."""
    from src.youtube_channels import (
        _KNOWN_HANDLE_CHANNEL_IDS,
        _channel_id_from_page,
        _parse_channel_reference,
        _rss_channel_entries,
    )

    reference = str(
        channel.get("channel_id") or channel.get("reference") or channel.get("handle") or ""
    ).strip()
    channel_id = ""
    handle = ""
    if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", reference):
        channel_id = reference
    else:
        try:
            parsed_id, parsed_handle = _parse_channel_reference(reference)
            channel_id = parsed_id or ""
            handle = parsed_handle or ""
        except Exception:
            handle = reference.lstrip("@").strip().casefold()
    if not handle:
        handle = str(channel.get("handle") or "").strip().lstrip("@").casefold()
    if not channel_id and handle:
        channel_id = _KNOWN_HANDLE_CHANNEL_IDS.get(handle, "")
        if not channel_id:
            try:
                channel_id = _channel_id_from_page(handle)
            except Exception as exc:
                LOG.warning("Could not resolve channel ID for RSS direction check (%s): %s", handle, exc)
                return []
    if not re.fullmatch(r"UC[A-Za-z0-9_-]{22}", channel_id):
        return []
    try:
        values = _rss_channel_entries(channel_id, limit=limit)
        return [item for item in values if isinstance(item, dict) and item.get("id")]
    except Exception as exc:
        LOG.warning("Could not resolve YouTube uploads order from RSS for %s: %s", reference, exc)
        return []


def _newer_entries_oldest_first(
    entries: list[dict[str, Any]],
    last_video_id: str,
    seed_video_id: str,
    fallback_epoch: int | None = None,
    rss_entries: list[dict[str, Any]] | None = None,
    *,
    prefer_seed: bool = False,
) -> tuple[list[dict[str, Any]], str, str, bool]:
    """Return every provably newer upload, oldest first.

    The YouTube channel Atom feed is authoritative newest-first evidence. If the
    configured boundary appears there, videos before it are newer even when the
    uploads-playlist order is ambiguous or the boundary is outside the playlist
    window. The full uploads playlist is used to extend that range beyond RSS.
    If neither source nor precise timestamps can establish the boundary, fail
    closed and retain the cursor instead of silently claiming there are no new
    videos.
    """
    unique: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in entries:
        if not isinstance(item, dict):
            continue
        video_id = str(item.get("id") or "").strip()
        if video_id and video_id not in seen:
            seen.add(video_id)
            unique.append(item)

    by_id = {str(item.get("id") or "").strip(): item for item in unique}
    ids = [str(item.get("id") or "").strip() for item in unique]
    rss_unique: list[dict[str, Any]] = []
    rss_seen: set[str] = set()
    for item in (rss_entries or []):
        if not isinstance(item, dict):
            continue
        video_id = str(item.get("id") or "").strip()
        if video_id and video_id not in rss_seen:
            rss_seen.add(video_id)
            rss_unique.append(item)

    candidates = [seed_video_id, last_video_id] if prefer_seed else [last_video_id, seed_video_id]
    baseline = next((str(value).strip() for value in candidates
                     if str(value or "").strip() and str(value).strip() in by_id), "")
    if not baseline:
        baseline = next((str(value).strip() for value in candidates
                         if str(value or "").strip() and str(value).strip() in rss_seen), "")
    if not baseline:
        baseline = next((str(value).strip() for value in candidates if str(value or "").strip()), "")

    direction = _channel_entries_order(unique, rss_unique)
    baseline_in_playlist = bool(baseline and baseline in by_id)
    baseline_in_rss = bool(baseline and baseline in rss_seen)
    baseline_entry = by_id.get(baseline) or next(
        (item for item in rss_unique if str(item.get("id") or "") == baseline), {}
    )
    threshold = _entry_precise_upload_epoch(baseline_entry)
    if threshold is None and fallback_epoch is not None:
        try:
            threshold = int(float(fallback_epoch))
        except (TypeError, ValueError, OverflowError):
            threshold = None

    # Playlist-derived newer side, only when its direction is independently
    # established by RSS overlap or precise timestamps.
    playlist_side: list[dict[str, Any]] = []
    if baseline_in_playlist and direction == "newest_first":
        playlist_side = list(reversed(unique[:ids.index(baseline)]))
    elif baseline_in_playlist and direction == "oldest_first":
        playlist_side = list(unique[ids.index(baseline) + 1:])

    # RSS is defined newest-first: every item before the boundary is newer.
    # Reverse that segment to preserve chronological upload order for publishing.
    rss_side: list[dict[str, Any]] = []
    if baseline_in_rss:
        rss_ids = [str(item.get("id") or "").strip() for item in rss_unique]
        rss_side = list(reversed(rss_unique[:rss_ids.index(baseline)]))

    # If the boundary has rolled out of both feeds, recover only from exact
    # per-video timestamps. Date-only values are deliberately not used here.
    timed_side: list[dict[str, Any]] = []
    if threshold is not None:
        timed_side = [
            item for item in unique
            if (epoch := _entry_precise_upload_epoch(item)) is not None and epoch > threshold
        ]
        timed_side.sort(key=lambda item: _entry_precise_upload_epoch(item) or 0)

    # When the seed has an exact timestamp but flat playlist entries expose only
    # upload_date, later calendar days are still provably newer. Same-day entries
    # are not inferred from date-only data because their order cannot be proven.
    date_side: list[dict[str, Any]] = []
    if threshold is not None:
        date_side = [
            item for item in unique
            if _entry_precise_upload_epoch(item) is None
            and (day_epoch := _entry_day_epoch(item)) is not None
            and day_epoch > threshold
        ]
        if direction == "newest_first":
            date_side.reverse()
        elif direction == "unknown":
            # Every item is provably after the exact seed date, even though
            # their internal order is not. Sort by calendar day and retain
            # stable source order for entries posted on the same day.
            date_side.sort(key=lambda item: _entry_day_epoch(item) or 0)

    # Filter any playlist candidates contradicted by an exact timestamp, then
    # merge sources in oldest-to-newest order without duplicate video IDs.
    if threshold is not None:
        playlist_side = [
            item for item in playlist_side
            if (epoch := _entry_precise_upload_epoch(item)) is None or epoch > threshold
        ]
        rss_side = [
            item for item in rss_side
            if (epoch := _entry_precise_upload_epoch(item)) is None or epoch > threshold
        ]

    ordered: list[dict[str, Any]] = []
    ordered_ids: set[str] = set()
    for source in (playlist_side, date_side, rss_side, timed_side):
        for item in source:
            video_id = str(item.get("id") or "").strip()
            if video_id and video_id not in ordered_ids:
                ordered_ids.add(video_id)
                # Prefer the richer playlist record when both sources know it.
                ordered.append(by_id.get(video_id, item))

    # When all candidates have exact timestamps, use them for a final stable
    # chronological sort. Otherwise preserve the independently verified source
    # order: playlist range first, then its newest RSS-only tail.
    if ordered and all(_entry_precise_upload_epoch(item) is not None for item in ordered):
        ordered.sort(key=lambda item: _entry_precise_upload_epoch(item) or 0)

    if ordered:
        return ordered, baseline or "timestamp", direction, False

    # A confirmed boundary at the newest edge means there truly are no newer
    # public uploads in the observed window. Otherwise an unresolved boundary is
    # a recovery condition, not a zero-new result.
    confirmed_at_newest_edge = (
        (baseline_in_playlist and direction == "newest_first" and ids.index(baseline) == 0)
        or (baseline_in_rss and rss_unique and str(rss_unique[0].get("id") or "") == baseline)
    )
    # An old timestamp alone does not prove that a date-only feed contains no
    # later uploads. If the boundary is absent from both feeds and neither exact
    # nor strictly-later-day entries were found, require recovery instead of
    # silently advancing the cursor.
    baseline_missing = (
        (not baseline_in_playlist and not baseline_in_rss and not timed_side and not date_side)
        or (direction == "unknown" and not confirmed_at_newest_edge
            and not baseline_in_rss and not timed_side and not date_side)
    )
    return [], baseline, direction, baseline_missing

def _seed_upload_epoch(channel_slug: str, seed_video_id: str) -> int | None:
    """Read the seed's original YouTube upload time from its channel archive."""
    if not seed_video_id:
        return None
    index_path = RUBINO_DIR / _safe_slug(channel_slug, "unknown-channel") / "data.json"
    index = _read_json(index_path, {"videos": []})
    for record in (index.get("videos") or []):
        if not isinstance(record, dict) or str(record.get("youtube_id") or "") != seed_video_id:
            continue
        for field in ("upload_timestamp", "release_timestamp", "timestamp"):
            value = record.get(field)
            try:
                number = float(value)
                if number > 0:
                    if number > 10_000_000_000:
                        number /= 1000.0
                    return int(number)
            except (TypeError, ValueError, OverflowError):
                continue
        upload_date = str(record.get("upload_date") or "").strip()
        if upload_date:
            from datetime import datetime, timezone
            for fmt in ("%Y%m%d", "%Y-%m-%d"):
                try:
                    # A date-only fallback uses the end of the day so older
                    # same-day uploads are never accidentally treated as new.
                    day = datetime.strptime(upload_date[:10], fmt).replace(tzinfo=timezone.utc)
                    return int(day.timestamp()) + 86399
                except ValueError:
                    continue
    # New channels may not have an archive record for their seed yet. Resolve
    # its metadata once through the existing yt-dlp path (no YouTube API key),
    # then persist the exact timestamp in dispatch_state for later restarts.
    if time.time() < _SEED_TS_RETRY_AFTER.get(seed_video_id, 0.0):
        return None  # failed recently: do not hammer YouTube on every 5-minute scan
    try:
        info = extract_video_info(f"https://www.youtube.com/watch?v={seed_video_id}")
        epoch = _entry_precise_upload_epoch(info if isinstance(info, dict) else {})
        if epoch is not None:
            return epoch
        return _entry_upload_epoch(info if isinstance(info, dict) else {})
    except Exception as exc:
        LOG.warning("Could not resolve exact timestamp for seed %s: %s", seed_video_id, exc)
        _SEED_TS_RETRY_AFTER[seed_video_id] = time.time() + 600
    return None


def _runflare_knows_video(
    remote_state: dict[str, Any], account_id: str, video_id: str, title: str = "",
) -> tuple[bool, str]:
    """Return whether a video is already published, reserved, or caption-duplicate."""
    ledger = remote_state.get("published_videos")
    ledger = ledger if isinstance(ledger, dict) else {}
    ledger_item = ledger.get(f"{account_id}:{video_id}")
    if isinstance(ledger_item, dict):
        return True, "published-ledger"

    caption_duplicates = remote_state.get("caption_duplicates")
    caption_duplicates = caption_duplicates if isinstance(caption_duplicates, dict) else {}
    direct_duplicate = caption_duplicates.get(f"{account_id}:{video_id}")
    if isinstance(direct_duplicate, dict):
        return True, "caption-duplicate-video-id"
    title_key = _rubino_title_key(title)
    if title_key:
        for duplicate in caption_duplicates.values():
            if not isinstance(duplicate, dict):
                continue
            if str(duplicate.get("account_id") or "") != str(account_id):
                continue
            stored_key = str(duplicate.get("title_key") or _rubino_title_key(duplicate.get("title") or ""))
            if stored_key and stored_key == title_key:
                return True, "caption-duplicate-title"

    reservations = remote_state.get("video_reservations")
    reservations = reservations if isinstance(reservations, dict) else {}
    locked_statuses = {"publishing", "published", "duplicate"}
    for reservation in reservations.values():
        if not isinstance(reservation, dict):
            continue
        if (str(reservation.get("account_id") or "") == account_id
                and str(reservation.get("youtube_id") or "") == video_id
                and str(reservation.get("status") or "").casefold() in locked_statuses):
            return True, "runflare-reservation"

    remote_jobs = remote_state.get("jobs")
    remote_jobs = remote_jobs if isinstance(remote_jobs, dict) else {}
    remote_active_statuses = locked_statuses | {"queued", "ready", "downloading"}
    for item in remote_jobs.values():
        if not isinstance(item, dict):
            continue
        if (str(item.get("account_id") or "") == account_id
                and str(item.get("youtube_id") or "") == video_id
                and str(item.get("status") or "").casefold() in remote_active_statuses):
            return True, "runflare-job"
    return False, ""


def _archive_video_ids(channel_slug: str) -> set[str]:
    index_path = RUBINO_DIR / _safe_slug(channel_slug, "unknown-channel") / "data.json"
    index = _read_json(index_path, {"videos": []})
    return {
        str(item.get("youtube_id") or "").strip()
        for item in (index.get("videos") or [])
        if isinstance(item, dict) and str(item.get("youtube_id") or "").strip()
    }


async def _prepare_next_channel_job(bot: Any, control: dict[str, Any]) -> bool:
    """Discover every upload newer than the configured seed and queue safely.

    Discovery is independent from Runflare's single-file publishing lock. New
    IDs are saved as a durable backlog in dispatch_state.json, then moved to
    control.json in small batches. The pipeline still prepares one job at a
    time and Runflare still publishes serially.
    """
    state = await asyncio.to_thread(_read_dispatch_state)
    accounts = [x for x in control.get("accounts", [])
                if isinstance(x, dict) and x.get("enabled", True)]
    for account in accounts:
        account_id = str(account.get("id") or "")
        if not account_id:
            continue
        account_settings = account.get("settings") if isinstance(account.get("settings"), dict) else {}
        for channel in account.get("channels", []):
            if not isinstance(channel, dict) or not channel.get("enabled", True):
                continue
            channel_id = str(channel.get("channel_id") or channel.get("reference") or channel.get("handle") or "")
            channel_slug = _safe_slug(str(channel.get("slug") or channel.get("handle") or channel_id), "manual")
            key = f"{account_id}:{channel_id or channel_slug}"
            seed_id = str(channel.get("seed_video_id") or "").strip()
            cursor = state.setdefault("channels", {}).setdefault(key, {
                "last_video_id": None,
                "seed_video_id": seed_id,
                "last_scan": 0,
                "warned_seed_missing": False,
                "pending_videos": [],
            })
            cursor.setdefault("pending_videos", [])
            if not isinstance(cursor.get("pending_videos"), list):
                cursor["pending_videos"] = []

            # Keep the discovery backlog durable, but never let its presence
            # suppress a fresh channel check. Every Actions process scans once
            # on startup, manual requests and queue-resume tokens force a scan,
            # and normal monitoring repeats every five minutes.
            pending = [item for item in cursor.get("pending_videos", [])
                       if isinstance(item, dict) and str(item.get("id") or "").strip()]
            now_epoch = int(time.time())
            last_scan = int(float(cursor.get("last_scan") or 0))
            rescan_token = str(control.get("channel_rescan_token") or "")
            force_startup_scan = cursor.get("startup_scan_boot_id") != _PROCESS_BOOT_ID
            force_manual_scan = bool(cursor.get("manual_scan_requested_at"))
            force_rescan = bool(rescan_token and rescan_token != str(cursor.get("last_channel_rescan_token") or ""))
            force_seed_recovery = _safe_positive_int(cursor.get("seed_recovery_version")) < 3
            should_scan = (
                force_startup_scan or force_manual_scan or force_rescan
                or force_seed_recovery or (now_epoch - last_scan >= int(CHANNEL_SCAN_SECONDS))
            )
            if should_scan:
                cursor["last_scan"] = now_epoch
                _atomic_json(DISPATCH_STATE_FILE, state)
                try:
                    entries = await asyncio.to_thread(_raw_channel_entries, channel)
                except Exception as exc:
                    cursor["last_error"] = f"{type(exc).__name__}: {exc}"[:500]
                    await asyncio.to_thread(_save_dispatch_state, state)
                    LOG.warning("بررسی کانال %s ناموفق بود: %s", channel_slug, exc)
                    await _notify_owner(
                        bot,
                        f"❌ اسکن کانال یوتیوب {channel_slug} ناموفق بود.\n"
                        f"جزئیات: {type(exc).__name__}: {exc}"[:900],
                    )
                    continue

                if not entries:
                    # YouTube returned no listing (temporary block/limit): NOT a seed problem.
                    # Do not flag manual recovery; simply retry on the next scan.
                    LOG.warning("Channel %s: YouTube returned an empty uploads list; retrying next scan", channel_slug)
                    try:
                        from src.alerts import queue_alert
                        queue_alert(f"yt-list-{channel_slug}",
                                    f"❌ فهرست ویدیوهای کانال {channel_slug} از یوتیوب خالی برگشت (محدودیت یا بلاک موقت آی‌پی/کوکی). اسکن بعدی دوباره تلاش می‌کند.")
                    except Exception:
                        pass
                    continue

                last_id = str(cursor.get("last_video_id") or "").strip()
                seed_id = str(cursor.get("seed_video_id") or seed_id).strip()
                force_seed_scan = force_seed_recovery or force_rescan
                if force_seed_scan:
                    fallback_epoch = None
                    if str(channel.get("seed_upload_timestamp_video_id") or "") == seed_id:
                        fallback_epoch = channel.get("seed_upload_timestamp")
                    elif str(cursor.get("seed_upload_timestamp_video_id") or "") == seed_id:
                        fallback_epoch = cursor.get("seed_upload_timestamp")
                else:
                    fallback_epoch = cursor.get("last_video_timestamp")
                    if not fallback_epoch and str(cursor.get("seed_upload_timestamp_video_id") or "") == seed_id:
                        fallback_epoch = cursor.get("seed_upload_timestamp")
                try:
                    fallback_epoch = int(float(fallback_epoch)) if fallback_epoch else None
                except (TypeError, ValueError, OverflowError):
                    fallback_epoch = None
                if fallback_epoch is None:
                    fallback_epoch = await asyncio.to_thread(_seed_upload_epoch, channel_slug, seed_id)
                    if fallback_epoch is not None:
                        cursor["seed_upload_timestamp"] = fallback_epoch
                        cursor["seed_upload_timestamp_video_id"] = seed_id

                # Always ask RSS to confirm direction. yt-dlp's flat entries
                # can contain date-only timestamps, which are not precise enough
                # to establish order when multiple uploads share a calendar day.
                rss_entries: list[dict[str, Any]] = await asyncio.to_thread(
                    _channel_rss_entries, channel, 50
                )
                fresh, baseline, direction, baseline_missing = _newer_entries_oldest_first(
                    entries,
                    last_id,
                    seed_id,
                    fallback_epoch,
                    rss_entries=rss_entries,
                    prefer_seed=force_seed_scan,
                )
                if baseline_missing and not fresh:
                    cursor["needs_manual_recovery"] = True
                    cursor["last_error"] = (
                        "نقطهٔ شروع در فهرست پیدا نشد، یا ترتیب فهرست با RSS/زمان دقیق قابل‌تأیید نبود؛ "
                        "برای جلوگیری از جاافتادن ویدیو یا انتشار ویدیوی قدیمی، صف و cursor تغییر داده نشد."
                    )
                    if not cursor.get("warned_seed_missing"):
                        cursor["warned_seed_missing"] = True
                        await asyncio.to_thread(_save_dispatch_state, state)
                        await _notify_owner(
                            bot,
                            f"⚠️ اسکن کانال {channel_slug} متوقف شد؛ جایگاه لینک شروع یا ترتیب فهرست از روی RSS/زمان قابل‌تأیید نبود. "
                            "برای جلوگیری از ردکردن یا انتشار ویدیوی اشتباه، صف و نقطهٔ ذخیره‌شده را تغییر ندادم."
                        )
                    else:
                        await asyncio.to_thread(_save_dispatch_state, state)
                    LOG.warning(
                        "Channel %s scan blocked: seed/cursor is outside the feed and no upload timestamp is available (entries=%s)",
                        channel_slug, len(entries),
                    )
                    continue

                # Keep the seed as a strict boundary. Only IDs newer than it (or
                # newer than the latest saved cursor) are considered.
                fresh = [item for item in fresh
                         if str(item.get("id") or "").strip() and str(item.get("id") or "").strip() != seed_id]
                remote_state = await asyncio.to_thread(_read_runflare_state)
                remote_state_unavailable = bool(remote_state.get("_unavailable"))
                known_jobs = [
                    item for item in (control.get("jobs") or [])
                    if isinstance(item, dict) and str(item.get("account_id") or "") == account_id
                ]
                pending_ids = {str(item.get("id") or "") for item in pending}
                new_backlog: list[dict[str, Any]] = []
                skipped_jobs = 0
                skipped_runflare = 0
                for entry in fresh:
                    video_id = str(entry.get("id") or "").strip()
                    if not video_id or video_id in pending_ids:
                        continue
                    if _has_active_video_job(known_jobs, account_id, video_id):
                        skipped_jobs += 1
                        continue
                    if not remote_state_unavailable:
                        already_known, _reason = _runflare_knows_video(remote_state, account_id, video_id, str(entry.get("title") or video_id))
                        if already_known:
                            skipped_runflare += 1
                            continue
                    new_backlog.append({
                        "id": video_id,
                        "title": str(entry.get("title") or video_id)[:300],
                        "upload_date": str(entry.get("upload_date") or "")[:16],
                        "timestamp": entry.get("release_timestamp") or entry.get("timestamp"),
                    })

                # Entries are returned oldest-to-newest here. Keep their order so
                # Runflare publishes the backlog chronologically.
                # Advance the discovery cursor to the newest video in the full
                # fresh set, even when every candidate was already queued or
                # published. Otherwise the same old range would be scanned forever.
                if fresh:
                    newest = fresh[-1]
                    cursor["last_video_id"] = str(newest.get("id") or "")
                    newest_epoch = _entry_upload_epoch(newest)
                    if newest_epoch:
                        cursor["last_video_timestamp"] = newest_epoch
                # Merge newly discovered uploads with the already durable
                # backlog; rescans must never overwrite entries waiting to drain.
                merged_backlog: list[dict[str, Any]] = []
                merged_ids: set[str] = set()
                for backlog_item in [*pending, *new_backlog]:
                    backlog_id = str(backlog_item.get("id") or "").strip()
                    if backlog_id and backlog_id not in merged_ids and backlog_id != seed_id:
                        merged_ids.add(backlog_id)
                        merged_backlog.append(backlog_item)
                cursor["pending_videos"] = merged_backlog
                if force_seed_scan and seed_id:
                    cursor["seed_video_id"] = seed_id
                    # A full seed-based rescan deliberately replaces the latest
                    # cursor only with a proven newest item below (if any).
                    if not fresh:
                        cursor["last_video_id"] = seed_id
                        if fallback_epoch is not None:
                            cursor["last_video_timestamp"] = int(fallback_epoch)
                cursor["needs_manual_recovery"] = False
                cursor["warned_seed_missing"] = False
                cursor["last_error"] = None
                cursor["last_successful_scan"] = now_epoch
                cursor["startup_scan_boot_id"] = _PROCESS_BOOT_ID
                cursor["seed_recovery_version"] = 3
                if force_rescan and rescan_token:
                    cursor["last_channel_rescan_token"] = rescan_token
                cursor.pop("manual_scan_requested_at", None)
                ok, detail = await asyncio.to_thread(_save_dispatch_state, state)
                if not ok:
                    raise RuntimeError(f"ذخیرهٔ فهرست ویدیوهای جدید کانال در GitHub ناموفق بود: {detail}")
                baseline_index = next((i for i, item in enumerate(entries)
                                       if isinstance(item, dict) and str(item.get("id") or "") == baseline), None)
                LOG.info(
                    "Channel %s discovery: feed=%s baseline=%s baseline_index=%s playlist_order=%s rss_count=%s newer=%s queued=%s pending=%s skipped_existing_jobs=%s skipped_Runflare=%s seed_recovery=%s startup=%s rescan=%s remote_state_unavailable=%s",
                    channel_slug, len(entries), baseline or "timestamp-fallback", baseline_index,
                    direction, len(rss_entries), len(fresh), len(new_backlog), len(merged_backlog),
                    skipped_jobs, skipped_runflare, force_seed_scan, force_startup_scan,
                    force_rescan, remote_state_unavailable,
                )
                sample = ""
                if fresh:
                    sample = "\n".join(
                        f"• {str(item.get('title') or item.get('id') or '')[:90]} — https://www.youtube.com/watch?v={item.get('id')}"
                        for item in fresh[-5:]
                    )
                report = (
                    f"🔎 گزارش بررسی کانال {channel_slug}\n"
                    f"تعداد ویدیوهای خوانده‌شده: {len(entries)}\n"
                    f"نقطه شروع/آخرین مرز: {baseline or 'زمان ذخیره‌شده'}\n"
                    f"ترتیب فهرست: {direction}\n"
                    f"ویدیوهای جدیدتر از مرز: {len(fresh)}\n"
                    f"Jobهای تازه قابل ثبت: {len(new_backlog)}\n"
                    f"باقی‌مانده در صف کشف: {len(merged_backlog)}\n"
                    f"موارد قبلی در GitHub: {skipped_jobs} | موارد شناخته‌شده در Runflare: {skipped_runflare}"
                )
                if remote_state_unavailable:
                    report += "\n⚠️ وضعیت Runflare فعلاً در دسترس نیست؛ ویدیوها در صف پایدار نگه داشته شدند و تا بررسی سابقه ارسال نمی‌شوند."
                if sample:
                    report += "\n\nنمونه ویدیوهای جدید:\n" + sample
                await _notify_owner(bot, report)
                pending = list(merged_backlog)
                # Reflect the same durable queue in the caller's in-memory state.

            if not pending:
                continue

            # Re-read shared state under the control lock immediately before
            # creating jobs. This catches manual requests and concurrent commits.
            remote_state = await asyncio.to_thread(_read_runflare_state)
            if remote_state.get("_unavailable"):
                cursor["pending_videos"] = pending
                cursor["last_error"] = "وضعیت Runflare برای کنترل انتشار تکراری در دسترس نیست؛ صف تا بررسی بعدی حفظ شد."
                await asyncio.to_thread(_save_dispatch_state, state)
                LOG.warning("Deferring channel queue transfer for %s: Runflare state unavailable", channel_slug)
                await asyncio.sleep(PIPELINE_POLL_SECONDS)
                continue
            async with _CONTROL_LOCK:
                current = load_control()
                current_jobs = [item for item in (current.get("jobs") or []) if isinstance(item, dict)]
                queued: list[dict[str, Any]] = []
                remaining: list[dict[str, Any]] = []
                resolved_ids: set[str] = set()
                skipped = 0
                max_batch = 25
                terminal_statuses = {"published", "failed", "duplicate"}
                active_job_count = sum(
                    1 for job in current_jobs
                    if str(job.get("status") or "").casefold() not in terminal_statuses
                )
                for item in pending:
                    video_id = str(item.get("id") or "").strip()
                    if not video_id or video_id == seed_id:
                        if video_id:
                            resolved_ids.add(video_id)
                        skipped += 1
                        continue
                    if _has_active_video_job(current_jobs, account_id, video_id):
                        resolved_ids.add(video_id)
                        skipped += 1
                        continue
                    already_known, reason = _runflare_knows_video(remote_state, account_id, video_id, str(item.get("title") or video_id))
                    if already_known:
                        resolved_ids.add(video_id)
                        skipped += 1
                        LOG.info("Skipping already published/reserved channel video %s (%s)", video_id, reason)
                        continue
                    if len(queued) >= max_batch or active_job_count + len(queued) >= 500:
                        remaining.append(item)
                        continue

                    prior_video_jobs = [
                        job for job in current_jobs
                        if str(job.get("account_id") or "") == account_id
                        and _job_video_id(job) == video_id
                    ]
                    explicit_attempts = [
                        _safe_positive_int(job.get("attempt"))
                        for job in prior_video_jobs
                    ]
                    attempt_number = max(explicit_attempts, default=0)
                    if attempt_number <= 0:
                        attempt_number = len(prior_video_jobs)
                    attempt_number += 1
                    stable_job_seed = (
                        f"tlp-rubino-channel:{key}:{video_id}"
                        if attempt_number == 1
                        else f"tlp-rubino-channel:{key}:{video_id}:attempt:{attempt_number}"
                    )
                    job_id = uuid.uuid5(uuid.NAMESPACE_URL, stable_job_seed).hex
                    publish_mode = str(
                        account_settings.get("publish_mode")
                        or (current.get("global") or {}).get("publish_mode")
                        or "post"
                    ).strip().lower()
                    if publish_mode not in {"post", "story"}:
                        publish_mode = "post"
                    job = {
                        "id": job_id,
                        "attempt": attempt_number,
                        "type": "upload_video",
                        "source": "youtube_channel",
                        "status": "queued",
                        "account_id": account_id,
                        "youtube_url": f"https://www.youtube.com/watch?v={video_id}",
                        "youtube_id": video_id,
                        "title": str(item.get("title") or video_id)[:300],
                        "caption": str(channel.get("caption") or ""),
                        "channel_slug": channel_slug,
                        "channel_handle": str(channel.get("handle") or channel_slug),
                        "quality": _channel_auto_quality(account_settings, current),
                        "post_format": str(account_settings.get("format") or (current.get("global") or {}).get("post_format") or "Reels"),
                        "publish_mode": publish_mode,
                        "upload_date": str(item.get("upload_date") or ""),
                        "created_at": _now(),
                    }
                    queued.append(job)

                if queued:
                    stored_jobs = current.setdefault("jobs", [])
                    stored_jobs.extend(queued)
                    # Keep the established 500-record control-file bound without
                    # blocking new uploads merely because old terminal history grew.
                    # Runflare retains the durable per-account YouTube-ID ledger.
                    while len(stored_jobs) > 500:
                        removable = next(
                            (index for index, old_job in enumerate(stored_jobs)
                             if isinstance(old_job, dict)
                             and str(old_job.get("status") or "").casefold() in terminal_statuses),
                            None,
                        )
                        if removable is None:
                            break
                        stored_jobs.pop(removable)
                    ok, detail = await asyncio.to_thread(
                        save_control,
                        current,
                        f"افزودن {len(queued)} ویدیوی جدید کانال {channel_slug} به صف روبینو",
                    )
                    if not ok:
                        raise RuntimeError(f"ثبت ویدیوهای جدید کانال در GitHub ناموفق بود: {detail}")
                    control.clear()
                    control.update(current)

            # Only remove backlog entries after their jobs were committed, or
            # after a duplicate/published check proved that they are unnecessary.
            processed_ids = {str(item.get("id") or "") for item in queued} | resolved_ids
            current_known_jobs = [
                item for item in (control.get("jobs") or [])
                if isinstance(item, dict) and str(item.get("account_id") or "") == account_id
            ]
            pending_remaining = [
                item for item in pending
                if str(item.get("id") or "") not in processed_ids
                and not _has_active_video_job(current_known_jobs, account_id, str(item.get("id") or ""))
            ]
            # A backlog can be larger than one commit batch. Retain every
            # unqueued item durably and continue draining it during the next
            # 20-second dispatcher cycle, even while Runflare is publishing.
            cursor["pending_videos"] = pending_remaining
            ok, detail = await asyncio.to_thread(_save_dispatch_state, state)
            if not ok:
                raise RuntimeError(f"ثبت ادامهٔ صف ویدیوهای جدید کانال ناموفق بود: {detail}")

            if queued:
                LOG.info(
                    "Queued %s new YouTube videos for channel %s; remaining backlog=%s",
                    len(queued), channel_slug, len(pending_remaining),
                )
                links = "\n".join(
                    f"• {job['title'][:100]} — https://www.youtube.com/watch?v={job['youtube_id']}"
                    for job in queued[:8]
                )
                more = f"\nو {len(queued) - 8} ویدیوی دیگر" if len(queued) > 8 else ""
                await _notify_owner(
                    bot,
                    f"📥 {len(queued)} ویدیوی جدید کانال {channel_slug} به صف آماده‌سازی اضافه شد.\n"
                    f"باقی‌مانده در صف کشف: {len(pending_remaining)}{more}\n{links}",
                )
                return True
            if pending_remaining:
                LOG.info(
                    "Channel %s backlog retained (%s videos); control queue is full or needs a later pass",
                    channel_slug, len(pending_remaining),
                )
                return False

    return False


def _parse_iso_epoch(value: Any) -> float | None:
    try:
        text = str(value or "").strip()
        if not text:
            return None
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _is_stale_unknown(job: dict[str, Any], state_item: Any) -> bool:
    """An 'unknown' job older than RUBINO_UNKNOWN_BLOCK_MINUTES (default 20) must not
    block the rest of the queue forever. It stays 'unknown' for the owner to review
    (no automatic re-publish, so no duplicates), but newer videos may proceed."""
    try:
        minutes = float(os.getenv("RUBINO_UNKNOWN_BLOCK_MINUTES", "20"))
    except (TypeError, ValueError):
        minutes = 20.0
    stamps = [_parse_iso_epoch(job.get("updated_at"))]
    if isinstance(state_item, dict):
        stamps.append(_parse_iso_epoch(state_item.get("updated_at")))
    stamps = [x for x in stamps if x]
    if not stamps:
        return True
    return (time.time() - max(stamps)) > max(1.0, minutes) * 60.0


_LAST_SERVED_ACCOUNT = ""


def _pending_account_ids(control: dict[str, Any], remote_state: dict[str, Any]) -> set[str]:
    """Accounts (Rubino pages) that still have a prepared upload waiting in Runflare.
    Other pages are NOT blocked by them, so pages upload in turns instead of waiting for each other."""
    pending: set[str] = set()
    remote_jobs = remote_state.get("jobs") if isinstance(remote_state.get("jobs"), dict) else {}
    recovery = _pending_owner_recovery_jobs(control, remote_state)
    for job in control.get("jobs", []):
        if not isinstance(job, dict) or job.get("status") not in {"ready", "unknown"}:
            continue
        job_id = str(job.get("id") or "")
        account = str(job.get("account_id") or "")
        if job_id in recovery:
            pending.add(account)
            continue
        state_item = remote_jobs.get(job_id)
        remote_status = state_item.get("status") if isinstance(state_item, dict) else None
        if remote_status not in {"published", "failed"}:
            if job.get("status") == "unknown" and _is_stale_unknown(job, state_item):
                continue
            pending.add(account)
    return pending


def _pick_round_robin(due_jobs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Alternate between Rubino pages: serve the page after the one served last."""
    global _LAST_SERVED_ACCOUNT
    if not due_jobs:
        return None
    order: list[str] = []
    for item in due_jobs:
        account = str(item.get("account_id") or "")
        if account not in order:
            order.append(account)
    if _LAST_SERVED_ACCOUNT in order and len(order) > 1:
        k = order.index(_LAST_SERVED_ACCOUNT)
        order = order[k + 1:] + order[:k + 1]
    chosen = order[0]
    _LAST_SERVED_ACCOUNT = chosen
    return next(item for item in due_jobs if str(item.get("account_id") or "") == chosen)


def _has_pending_runflare_upload(
    control: dict[str, Any], remote_state: dict[str, Any]
) -> bool:
    """Return True until every prepared upload reaches a terminal Runflare state.

    Missing or temporarily unreadable remote state is deliberately treated as
    pending; otherwise a network hiccup could cause the GitHub worker to queue
    several large videos while Runflare is still processing the first one.
    """
    remote_jobs = remote_state.get("jobs") if isinstance(remote_state.get("jobs"), dict) else {}
    pending_recovery_jobs = _pending_owner_recovery_jobs(control, remote_state)
    for job in control.get("jobs", []):
        if not isinstance(job, dict) or job.get("status") not in {"ready", "unknown"}:
            continue
        job_id = str(job.get("id") or "")
        if job_id in pending_recovery_jobs:
            return True
        state_item = remote_jobs.get(job_id)
        remote_status = state_item.get("status") if isinstance(state_item, dict) else None
        if remote_status not in {"published", "failed"}:
            if job.get("status") == "unknown" and _is_stale_unknown(job, state_item):
                continue  # do not let one unresolved job freeze the whole queue
            return True
    return False


async def _sync_completed_and_find_work(bot: Any) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    remote_state = await asyncio.to_thread(_read_runflare_state)
    async with _CONTROL_LOCK:
        control = load_control()
        _before = {str(j.get("id")): j.get("status") for j in control.get("jobs", []) if isinstance(j, dict)}
        _changed = _sync_remote_completions(control, remote_state)
        _newly = [j for j in control.get("jobs", []) if isinstance(j, dict) and j.get("status") == "published"
                  and _before.get(str(j.get("id"))) != "published" and not j.get("publish_notified")]
        for _job in _newly:
            _job["publish_notified"] = True
        if _changed or _newly:
            await asyncio.to_thread(save_control, control, "همگام‌سازی وضعیت انتشار روبینو")
        _names = {str(a.get("id")): str(a.get("username") or a.get("slug") or "") for a in control.get("accounts", []) if isinstance(a, dict)}
        for _job in _newly:
            await _notify_owner(
                bot,
                f"📤 ویدیو «{str(_job.get('title') or _job.get('youtube_id') or '')[:90]}» در صفحهٔ روبینو "
                f"{_names.get(str(_job.get('account_id')), '-')} (کانال یوتیوب {_job.get('channel_slug') or '-'}) آپلود شد.",
            )
    if remote_state.get("paused") or remote_state.get("_unavailable"):
        return control, remote_state, None
    jobs = [x for x in control.get("jobs", []) if isinstance(x, dict)]
    # Do not prepare or enqueue another video while one prepared upload waits
    # in Runflare. Unknown remote state is treated as pending for safety.
    now_epoch = int(time.time())
    # A "ready" video that Runflare never picked up must not block its page forever.
    _remote_jobs = remote_state.get("jobs") if isinstance(remote_state.get("jobs"), dict) else {}
    _stuck_ids: list[str] = []
    for _job in jobs:
        if _job.get("status") != "ready":
            continue
        _age = now_epoch - int(_parse_iso_epoch(_job.get("updated_at")) or now_epoch)
        if _age < 1800:
            continue
        _jid = str(_job.get("id") or "")
        if _jid not in _remote_jobs:
            _stuck_ids.append(_jid)
        else:
            try:
                from src.alerts import queue_alert
                queue_alert(f"ready-wait-{_jid}",
                            f"⚠️ ویدیوی «{str(_job.get('title') or '')[:60]}» {_age // 60} دقیقه است آماده و در انتظار Runflare است (وضعیت Runflare: {(_remote_jobs.get(_jid) or {}).get('status')}). اگر سقف انتشار آن صفحه پر نیست، رانفلر را بررسی کنید.",
                            cooldown=3 * 3600)
            except Exception:
                pass
    if _stuck_ids:
        async with _CONTROL_LOCK:
            control = load_control()
            for _fj in control.get("jobs", []):
                if isinstance(_fj, dict) and str(_fj.get("id")) in _stuck_ids and _fj.get("status") == "ready":
                    _fj.update({"status": "queued", "retry_after": 0, "prepare_attempts": 0,
                                "error": "Runflare این ویدیو را ۳۰ دقیقه دریافت نکرد؛ دوباره به صف برگشت."})
            await asyncio.to_thread(save_control, control, "بازگرداندن ویدیوهای دریافت‌نشده توسط Runflare به صف")
        jobs = [x for x in control.get("jobs", []) if isinstance(x, dict)]
        try:
            from src.alerts import queue_alert
            queue_alert("ready-requeued", f"⚠️ {len(_stuck_ids)} ویدیوی آماده که Runflare ۳۰ دقیقه برنداشته بود دوباره به صف برگشت. اگر تکرار شد، اتصال رانفلر/نشست روبیکا را بررسی کنید.", cooldown=3600)
        except Exception:
            pass
    pending_accounts = _pending_account_ids(control, remote_state)
    def retry_is_due(item: dict[str, Any]) -> bool:
        try:
            return int(item.get("retry_after") or 0) <= now_epoch
        except (TypeError, ValueError):
            return True
    due_jobs = [
        item for item in jobs
        if item.get("status") == "queued" and retry_is_due(item)
        and str(item.get("account_id") or "") not in pending_accounts
    ]
    if (os.getenv("RUBINO_QUEUE_ORDER", "oldest") or "oldest").strip().lower() == "newest":
        # Opt-in only: newest queued video first. Default keeps the queue oldest -> newest.
        due_jobs.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
    next_job = _pick_round_robin(due_jobs)
    return control, remote_state, next_job


async def rubino_dispatch_loop(bot: Any) -> None:
    """Prepare one file at a time on GitHub and pass only the committed URL to Runflare."""
    LOG.info("GitHub-side Rubino preparation pipeline started for %s/%s", REPOSITORY, BRANCH)
    startup_scan_done = False
    while True:
        try:
            control, remote_state, next_job = await _sync_completed_and_find_work(bot)
            if not startup_scan_done:
                startup_scan_done = True
                try:
                    # Do not wait for the normal queue to become idle before
                    # checking the configured YouTube channels after startup.
                    await _prepare_next_channel_job(bot, control)
                except Exception:
                    LOG.exception("Immediate startup YouTube channel scan failed")
                await asyncio.sleep(1)
                continue
            if remote_state.get("paused") or remote_state.get("_unavailable"):
                await asyncio.sleep(PIPELINE_POLL_SECONDS)
                continue
            if next_job is not None:
                job_id = str(next_job.get("id") or "")
                attempts = int(next_job.get("prepare_attempts") or 0) + 1
                try:
                    prepared = await asyncio.to_thread(_prepare_job, dict(next_job))
                    async with _CONTROL_LOCK:
                        current = load_control()
                        stored = next((item for item in current.get("jobs", []) if isinstance(item, dict) and str(item.get("id")) == job_id), None)
                        if stored is None:
                            raise RuntimeError("درخواست هنگام آماده‌سازی از control.json حذف شده است؛ فایل آرشیو شد اما برای ارسال صف ثبت نشد.")
                        stored.update(prepared)
                        stored["prepare_attempts"] = attempts
                        ok, detail = await asyncio.to_thread(save_control, current, "آماده‌سازی ویدیوی روبینو در GitHub")
                        if not ok:
                            raise RuntimeError(f"لینک ویدیو آماده شد اما ثبت job آماده در control.json ناموفق بود: {detail}")
                    if int(prepared.get("quality") or 0) != int(prepared.get("requested_quality") or 0):
                        await _notify_owner(
                            bot,
                            f"⚠️ کیفیت درخواستی موجود نبود.\nعنوان: {prepared.get('title')}\nکیفیت درخواستی: {prepared.get('requested_quality')}p\nکیفیت انتخاب‌شده در GitHub: {prepared.get('quality')}p\nویدیو بعد از آرشیو در مخزن D برای Runflare آماده شد.",
                        )
                    else:
                        await _notify_owner(bot, f"✅ ویدیو در GitHub آماده شد و لینک آن برای Runflare ثبت شد.\nعنوان: {prepared.get('title')}\nکیفیت: {prepared.get('quality')}p\nآرشیو: {prepared.get('github_url')}\nشناسه صف: {job_id}")
                except Exception as exc:
                    LOG.exception("GitHub-side preparation failed for job %s", job_id)
                    permanent = _is_permanently_unavailable(exc) or isinstance(exc, (ValueError, FileNotFoundError))
                    async with _CONTROL_LOCK:
                        current = load_control()
                        stored = next((item for item in current.get("jobs", []) if isinstance(item, dict) and str(item.get("id")) == job_id), None)
                        if stored is not None:
                            stored["prepare_attempts"] = attempts
                            if permanent or attempts >= 3:
                                stored["status"] = "failed"
                                stored["prepare_error"] = f"{type(exc).__name__}: {exc}"[:1000]
                            else:
                                stored["status"] = "queued"
                                stored["retry_after"] = int(time.time()) + min(300, 30 * attempts)
                            await asyncio.to_thread(save_control, current, "ثبت نتیجه آماده‌سازی ویدیوی روبینو")
                    if permanent or attempts >= 3:
                        await _notify_owner(bot, f"❌ آماده‌سازی ویدیو در مخزن D انجام نشد؛ Runflare چیزی دریافت نکرد.\nشناسه صف: {job_id}\nجزئیات: {type(exc).__name__}: {exc}")
                    else:
                        await _notify_owner(bot, f"⚠️ آماده‌سازی ویدیو در GitHub موقتاً ناموفق بود؛ بعداً دوباره تلاش می‌شود.\nشناسه صف: {job_id}\nتلاش: {attempts}/3\nجزئیات: {type(exc).__name__}: {exc}")
                await asyncio.sleep(PIPELINE_POLL_SECONDS)
                continue

            # No manual job is pending and no prepared job awaits Runflare.
            # Poll configured channels, but only while Runflare is not paused.
            await _prepare_next_channel_job(bot, control)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception("GitHub-side Rubino pipeline cycle failed")
        await asyncio.sleep(PIPELINE_POLL_SECONDS)

async def enqueue_manual_telegram_video(
    video_path: str | Path,
    *,
    file_unique_id: str,
    title: str,
    caption: str = "",
    width: int = 0,
    height: int = 0,
    duration: int = 0,
    file_name: str = "",
) -> dict[str, Any]:
    """Commit an owner-forwarded Telegram video and enqueue it for Runflare.

    The binary is committed under downloads/rubino/telegram-manual/ first. Only
    after that succeeds is a hash-verified ``ready`` job written to control.json,
    so Runflare can never consume a job whose media has not reached GitHub.
    """
    video_path = Path(video_path).resolve()
    if not video_path.is_file() or video_path.stat().st_size < 5_000:
        raise ValueError("فایل ویدیوی تلگرام ناقص یا خالی است.")
    if video_path.stat().st_size > MAX_GITHUB_VIDEO_BYTES:
        raise ValueError("حجم فایل برای آرشیو مستقیم GitHub بیشتر از ۹۵ مگابایت است.")

    # Use Telegram's stable file_unique_id for idempotency. The content hash is
    # included as a second component so a changed file cannot reuse an old ID.
    content_sha = await asyncio.to_thread(_sha256, video_path)
    identity = str(file_unique_id or "").strip() or content_sha
    video_id = "tg_" + hashlib.sha256(f"{identity}:{content_sha}".encode("utf-8")).hexdigest()[:24]

    try:
        width = max(0, int(width or 0))
        height = max(0, int(height or 0))
        duration = max(0, int(duration or 0))
    except (TypeError, ValueError, OverflowError):
        width = height = duration = 0

    if not width or not height or not duration:
        from src.downloader import _probe_media
        probe = await asyncio.to_thread(_probe_media, video_path)
        streams = probe.get("streams") or []
        video_stream = next((item for item in streams if item.get("codec_type") == "video"), None)
        if not video_stream:
            raise ValueError("فایل ارسالی جریان ویدیویی معتبر ندارد.")
        width = width or _safe_positive_int(video_stream.get("width"))
        height = height or _safe_positive_int(video_stream.get("height"))
        duration = duration or _safe_positive_int((probe.get("format") or {}).get("duration"))
    if width <= 0 or height <= 0 or duration <= 0:
        raise ValueError("مشخصات واقعی ویدیو (ابعاد یا مدت‌زمان) قابل استخراج نیست.")

    long_edge = max(width, height)
    clean_title = _format_title(str(title or "").strip()) or video_path.stem or "ویدیوی تلگرام"
    clean_caption = _format_title(str(caption or "").strip())
    title_key = _rubino_title_key(clean_title)
    first_caption_line = _rubino_title_key(clean_caption)
    final_caption = clean_caption if clean_caption and first_caption_line == title_key else _final_caption(clean_title, clean_caption)

    async with _CONTROL_LOCK:
        control = load_control()
        accounts = [
            item for item in (control.get("accounts") or [])
            if isinstance(item, dict) and item.get("enabled", True) and str(item.get("id") or "").strip()
        ]
        if not accounts:
            raise RuntimeError("هیچ حساب فعال روبینویی در تنظیمات GitHub ثبت نشده است.")
        # TLP normally has one target page. If more than one is enabled, use the
        # first configured account deterministically; no secret/session is read here.
        account = accounts[0]
        account_id = str(account.get("id") or "")
        jobs = [item for item in (control.get("jobs") or []) if isinstance(item, dict)]
        same_jobs = [
            item for item in jobs
            if str(item.get("account_id") or "") == account_id
            and str(item.get("youtube_id") or "") == video_id
        ]
        active_statuses = {
            "queued", "ready", "preparing", "downloading", "publishing",
            "unknown", "not_confirmed", "published", "duplicate",
        }
        existing = next(
            (item for item in reversed(same_jobs)
             if str(item.get("status") or "").casefold() in active_statuses),
            None,
        )
        if existing:
            return {
                "status": "already_queued",
                "job_id": str(existing.get("id") or ""),
                "title": str(existing.get("title") or clean_title),
                "account_name": str(account.get("name") or account.get("username") or account_id),
                "file_url": str(existing.get("file_url") or ""),
            }

        attempts = [
            _safe_positive_int(item.get("attempt"))
            for item in same_jobs
        ]
        attempt = max(attempts, default=0) + 1
        job_seed = f"tlp-telegram-manual:{account_id}:{video_id}:attempt:{attempt}"
        job_id = uuid.uuid5(uuid.NAMESPACE_URL, job_seed).hex
        settings = account.get("settings") if isinstance(account.get("settings"), dict) else {}
        global_settings = control.get("global") if isinstance(control.get("global"), dict) else {}
        publish_mode = str(settings.get("publish_mode") or global_settings.get("publish_mode") or "post").strip().lower()
        if publish_mode not in {"post", "story"}:
            publish_mode = "post"
        post_format = str(settings.get("format") or global_settings.get("post_format") or "Reels").strip()
        if post_format not in {"Reels", "Simple"}:
            post_format = "Reels"

        info = {
            "id": video_id,
            "title": clean_title,
            "description": clean_caption,
            "width": width,
            "height": height,
            "duration": duration,
            "channel": "Telegram manual upload",
            "uploader": "Telegram",
            "uploader_id": "telegram-manual",
            "upload_date": "",
        }
        record = await asyncio.to_thread(
            _write_channel_archive,
            video_path,
            channel_slug="telegram-manual",
            info=info,
            video_id=video_id,
            youtube_url="",
            title=clean_title,
            caption=clean_caption,
            final_caption=final_caption,
            requested_quality=long_edge,
            actual_quality=long_edge,
            publish_mode=publish_mode,
            post_format=post_format,
            job_id=job_id,
        )

        job = {
            "id": job_id,
            "attempt": attempt,
            "type": "upload_video",
            "source": "telegram_manual",
            "status": "ready",
            "account_id": account_id,
            "youtube_url": "",
            "youtube_id": video_id,
            "title": clean_title[:300],
            "caption": clean_caption,
            "final_caption": final_caption,
            "channel_slug": "telegram-manual",
            "channel_handle": "telegram-manual",
            "file_name": Path(record["file"]).name,
            "file_path": record["file"],
            "file_url": record["file_url"],
            "raw_url": record["file_url"],
            "github_url": record["github_url"],
            "sha256": record["sha256"],
            "size_bytes": record["size_bytes"],
            "quality": long_edge,
            "requested_quality": long_edge,
            "video_width": width,
            "video_height": height,
            "video_duration": duration,
            "publish_mode": publish_mode,
            "post_format": post_format,
            "prepared_at": _now(),
            "created_at": _now(),
        }
        control.setdefault("jobs", []).append(job)
        # Keep active jobs; trim only oldest terminal records when needed.
        terminal = {"published", "failed", "duplicate"}
        while len(control["jobs"]) > 500:
            removable = next(
                (index for index, value in enumerate(control["jobs"])
                 if isinstance(value, dict) and str(value.get("status") or "").casefold() in terminal),
                None,
            )
            if removable is None:
                break
            control["jobs"].pop(removable)
        ok, detail = await asyncio.to_thread(save_control, control, f"ثبت ویدیوی دستی تلگرام در صف روبینو: {clean_title[:80]}")
        if not ok:
            raise RuntimeError(f"فایل در GitHub آرشیو شد اما صف Runflare در control.json ثبت/Push نشد: {detail}")

    LOG.info(
        "Telegram manual video queued for Rubino: job=%s account=%s title=%s long_edge=%sp sha256=%s",
        job_id, account_id, clean_title[:100], long_edge, record.get("sha256", "")[:12],
    )
    return {
        "status": "ready",
        "job_id": job_id,
        "title": clean_title,
        "account_name": str(account.get("name") or account.get("username") or account_id),
        "file_url": str(record.get("file_url") or ""),
        "quality": long_edge,
        "size_bytes": int(record.get("size_bytes") or 0),
    }

