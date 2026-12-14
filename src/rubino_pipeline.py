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
CHANNEL_SCAN_SECONDS = 120
PIPELINE_POLL_SECONDS = 20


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


def _final_caption(title: str, caption: str) -> str:
    title_text = _format_title(str(title or "").strip())
    caption_text = _format_title(str(caption or "").strip())
    return "\n\n".join(part for part in (title_text, caption_text) if part)


def _safe_positive_int(value: Any) -> int:
    try:
        return max(0, int(float(value or 0)))
    except (TypeError, ValueError, OverflowError):
        return 0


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
        if 144 <= value <= 4320:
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
        rebase = subprocess.run(
            ["git", "rebase", f"origin/{branch}"], cwd=str(ROOT),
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
            title = _format_title(str(job.get("title") or info.get("title") or video_id))
            caption = str(job.get("caption") or "").strip()
            final_caption = _final_caption(title, caption)
            publish_mode = str(job.get("publish_mode") or "post").strip().lower()
            post_format = str(job.get("post_format") or "Reels")
            # Store only stable metadata needed by the archive; yt-dlp will refresh
            # expiring media URLs when the actual download runs.
            stable_info = {
                key: info.get(key) for key in (
                    "id", "title", "upload_date", "width", "height", "duration",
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
            return value if isinstance(value, dict) else {}
    except HTTPError as exc:
        if exc.code == 404:
            return {}
        LOG.warning("خواندن وضعیت Runflare ناموفق بود: HTTP %s", exc.code)
        return {}
    except (URLError, TimeoutError, OSError, json.JSONDecodeError):
        LOG.warning("ارتباط با فایل state.json روبینو برقرار نشد", exc_info=True)
        return {}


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
        elif remote_status == "unknown" and job.get("status") != "unknown":
            job.update({"status": "unknown", "error": state_item.get("error") or "وضعیت انتشار نامشخص است."})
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


async def _notify_owner(bot: Any, message: str) -> None:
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
    active_statuses = {"queued", "ready", "unknown", "downloading", "publishing", "published"}
    return any(
        isinstance(item, dict)
        and str(item.get("account_id") or "") == str(account_id)
        and _job_video_id(item) == str(video_id)
        and str(item.get("status") or "").casefold() in active_statuses
        for item in jobs
    )


async def _prepare_next_channel_job(bot: Any, control: dict[str, Any]) -> bool:
    state = await asyncio.to_thread(_read_dispatch_state)
    accounts = [x for x in control.get("accounts", []) if isinstance(x, dict) and x.get("enabled", True)]
    for account in accounts:
        account_settings = account.get("settings") if isinstance(account.get("settings"), dict) else {}
        for channel in account.get("channels", []):
            if not isinstance(channel, dict) or not channel.get("enabled", True):
                continue
            channel_id = str(channel.get("channel_id") or channel.get("reference") or channel.get("handle") or "")
            channel_slug = _safe_slug(str(channel.get("slug") or channel.get("handle") or channel_id), "manual")
            key = f"{account.get('id')}:{channel_id or channel_slug}"
            cursor = state.setdefault("channels", {}).setdefault(key, {
                "last_video_id": None,
                "seed_video_id": str(channel.get("seed_video_id") or ""),
                "last_scan": 0,
                "warned_seed_missing": False,
            })
            if time.time() - float(cursor.get("last_scan") or 0) < CHANNEL_SCAN_SECONDS:
                continue
            cursor["last_scan"] = time.time()
            # Persist the scan timestamp in the runner workspace immediately.
            # Do not push it on every empty scan; actual channel cursor changes
            # are committed below. This prevents a full yt-dlp playlist fetch
            # every 20-second pipeline tick while avoiding noisy commits.
            _atomic_json(DISPATCH_STATE_FILE, state)
            try:
                entries = await asyncio.to_thread(_raw_channel_entries, channel)
            except Exception as exc:
                LOG.warning("بررسی کانال %s ناموفق بود: %s", channel_slug, exc)
                cursor["last_error"] = f"{type(exc).__name__}: {exc}"[:500]
                await asyncio.to_thread(_save_dispatch_state, state)
                continue
            ids = [str(item.get("id")) for item in entries if item.get("id")]
            if not ids:
                continue
            last_id = str(cursor.get("last_video_id") or "")
            seed_id = str(cursor.get("seed_video_id") or channel.get("seed_video_id") or "")
            if last_id:
                if last_id not in ids:
                    was_already_blocked = bool(cursor.get("needs_manual_recovery"))
                    cursor["needs_manual_recovery"] = True
                    cursor["last_error"] = "آخرین شناسهٔ پردازش‌شده از فهرست اخیر کانال خارج شده است؛ برای جلوگیری از رد شدن ویدیوها، cursor خودکار جابه‌جا نشد."
                    await asyncio.to_thread(_save_dispatch_state, state)
                    if not was_already_blocked:
                        await _notify_owner(bot, f"⚠️ پایش کانال {channel_slug} متوقف شد: شناسهٔ آخرین ویدیو در فهرست اخیر پیدا نشد. برای جلوگیری از رد شدن ویدیوها، کانال را بررسی کن.")
                    continue
                fresh = entries[:ids.index(last_id)]
            else:
                if not seed_id or seed_id not in ids:
                    if not cursor.get("warned_seed_missing"):
                        cursor["warned_seed_missing"] = True
                        await asyncio.to_thread(_save_dispatch_state, state)
                        await _notify_owner(bot, f"⚠️ ویدیوی شروع کانال {channel_slug} در ۵۰۰۰ ویدیوی اخیر پیدا نشد؛ هنوز هیچ ویدیویی از این کانال وارد صف نشده است.")
                    continue
                fresh = entries[:ids.index(seed_id) + 1]
            if not fresh:
                continue
            # YouTube returns newest-first. The oldest unprocessed video is
            # queued first so the channel is published in chronological order.
            candidate = fresh[-1]
            video_id = str(candidate["id"])
            job_id = uuid.uuid5(uuid.NAMESPACE_URL, f"tlp-rubino-channel:{key}:{video_id}").hex
            if any(str(item.get("id")) == job_id for item in control.get("jobs", []) if isinstance(item, dict)):
                cursor["last_video_id"] = video_id
                cursor["needs_manual_recovery"] = False
                await asyncio.to_thread(_save_dispatch_state, state)
                continue
            publish_mode = str(account_settings.get("publish_mode") or (control.get("global") or {}).get("publish_mode") or "post")
            if publish_mode not in {"post", "story"}:
                publish_mode = "post"
            job = {
                "id": job_id,
                "type": "upload_video",
                "source": "youtube_channel",
                "status": "queued",
                "account_id": str(account.get("id") or ""),
                "youtube_url": f"https://www.youtube.com/watch?v={video_id}",
                "youtube_id": video_id,
                "title": "",
                "caption": str(channel.get("caption") or ""),
                "channel_slug": channel_slug,
                "channel_handle": str(channel.get("handle") or channel_slug),
                "quality": int(account_settings.get("quality") or (control.get("global") or {}).get("preferred_quality") or 1080),
                "post_format": str(account_settings.get("format") or (control.get("global") or {}).get("post_format") or "Reels"),
                "publish_mode": publish_mode,
                "created_at": _now(),
            }
            async with _CONTROL_LOCK:
                current = load_control()
                current_jobs = [item for item in current.get("jobs", []) if isinstance(item, dict)]
                duplicate_job = next(
                    (item for item in current_jobs
                     if str(item.get("id") or "") == job_id),
                    None,
                )
                duplicate_video = _has_active_video_job(
                    current_jobs, str(account.get("id") or ""), video_id
                )
                if duplicate_job is None and not duplicate_video:
                    current.setdefault("jobs", []).append(job)
                    current["jobs"] = current["jobs"][-500:]
                    ok, detail = await asyncio.to_thread(save_control, current, f"افزودن ویدیوی جدید کانال {channel_slug} به صف روبینو")
                    if not ok:
                        raise RuntimeError(f"ثبت job کانال در GitHub ناموفق بود: {detail}")
                elif duplicate_video and duplicate_job is None:
                    LOG.info(
                        "ویدیوی %s برای حساب %s قبلاً در صف/منتشر شده؛ job کانال تکراری ساخته نشد.",
                        video_id, account.get("id"),
                    )
                control.clear()
                control.update(current)
            cursor["last_video_id"] = video_id
            cursor["needs_manual_recovery"] = False
            cursor["last_error"] = None
            await asyncio.to_thread(_save_dispatch_state, state)
            await _notify_owner(bot, f"📥 ویدیوی جدید کانال {channel_slug} شناسایی شد و در مخزن D برای آماده‌سازی قرار گرفت:\nhttps://www.youtube.com/watch?v={video_id}")
            return True
    return False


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
            return True
    return False


async def _sync_completed_and_find_work(bot: Any) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    remote_state = await asyncio.to_thread(_read_runflare_state)
    async with _CONTROL_LOCK:
        control = load_control()
        if _sync_remote_completions(control, remote_state):
            await asyncio.to_thread(save_control, control, "همگام‌سازی وضعیت انتشار روبینو")
    if remote_state.get("paused"):
        return control, remote_state, None
    jobs = [x for x in control.get("jobs", []) if isinstance(x, dict)]
    # Do not prepare or enqueue another video while one prepared upload waits
    # in Runflare. Unknown remote state is treated as pending for safety.
    if _has_pending_runflare_upload(control, remote_state):
        return control, remote_state, None
    now_epoch = int(time.time())
    def retry_is_due(item: dict[str, Any]) -> bool:
        try:
            return int(item.get("retry_after") or 0) <= now_epoch
        except (TypeError, ValueError):
            return True
    next_job = next((
        item for item in jobs
        if item.get("status") == "queued" and retry_is_due(item)
    ), None)
    return control, remote_state, next_job


async def rubino_dispatch_loop(bot: Any) -> None:
    """Prepare one file at a time on GitHub and pass only the committed URL to Runflare."""
    LOG.info("GitHub-side Rubino preparation pipeline started for %s/%s", REPOSITORY, BRANCH)
    while True:
        try:
            control, remote_state, next_job = await _sync_completed_and_find_work(bot)
            if remote_state.get("paused") or _has_pending_runflare_upload(control, remote_state):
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
