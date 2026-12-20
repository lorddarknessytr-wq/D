"""Reliable five-minute YouTube channel monitoring for TLP Rubino.

Installed by src.rubino_runtime before Telegram polling starts.  This module
keeps the existing control/state formats intact and adds a bounded scan cache,
manual scan/report commands, a fuller uploads-playlist fallback, and explicit
scan diagnostics.
"""
from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.request import ProxyHandler, Request, build_opener, urlopen
from zoneinfo import ZoneInfo

LOG = logging.getLogger("rubino-channel-monitor")
SCAN_SECONDS = 300
MAX_HISTORY = 300
_REPORT_LIMIT = 12
_INSTALLED = False
_CAPTURE_LOCK = threading.RLock()
_CAPTURE_CONTEXT: dict[str, list[dict[str, str]]] = {}
_CAPTURED: dict[str, list[dict[str, Any]]] = {}


def _norm(value: Any) -> str:
    return str(value or "").strip().casefold()


def _channel_key(account: dict[str, Any], channel: dict[str, Any], pipeline) -> str:
    channel_id = str(
        channel.get("channel_id") or channel.get("reference") or channel.get("handle") or ""
    ).strip()
    channel_slug = str(channel.get("slug") or channel.get("handle") or channel_id or "manual")
    safe_slug = pipeline._safe_slug(channel_slug, "manual")
    return f"{account.get('id')}:{channel_id or safe_slug}"


def _entry_id(entry: dict[str, Any]) -> str:
    return str(entry.get("id") or entry.get("url") or "").strip()


def _job_id(account_id: str, channel_id: str, video_id: str) -> str:
    key = f"{account_id}:{channel_id}"
    return uuid.uuid5(uuid.NAMESPACE_URL, f"tlp-rubino-channel:{key}:{video_id}").hex


def _entry_record(entry: dict[str, Any], account_id: str, channel_id: str) -> dict[str, Any]:
    video_id = _entry_id(entry)
    return {
        "id": video_id,
        "title": str(entry.get("title") or video_id)[:300],
        "upload_date": str(entry.get("upload_date") or "")[:16],
        "timestamp": entry.get("release_timestamp") or entry.get("timestamp"),
        "url": f"https://www.youtube.com/watch?v={video_id}" if video_id else "",
        "job_id": _job_id(account_id, channel_id, video_id) if video_id else "",
    }


def _install_proxy_rss(youtube_channels) -> None:
    original = youtube_channels._rss_channel_entries
    if getattr(original, "_tlp_proxy_fallback", False):
        return

    def rss_with_proxy(channel_id: str, limit: int = 10) -> list[dict[str, Any]]:
        try:
            return original(channel_id, limit)
        except Exception as first_error:
            proxy = (os.getenv("YOUTUBE_PROXY") or "").strip()
            if not proxy:
                raise
            import xml.etree.ElementTree as ET

            rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
            request = Request(
                rss_url,
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; TLPDownloader/3.4)",
                    "Cache-Control": "no-cache",
                },
            )
            opener = build_opener(ProxyHandler({"http": proxy, "https": proxy}))
            try:
                with opener.open(request, timeout=25) as response:
                    payload = response.read(2 * 1024 * 1024)
                root = ET.fromstring(payload)
                atom = "{http://www.w3.org/2005/Atom}"
                yt = "{http://www.youtube.com/xml/schemas/2015}"
                rows = []
                for item in root.findall(f"{atom}entry")[: max(1, min(50, int(limit or 10)))]:
                    video_id = (item.findtext(f"{yt}videoId") or "").strip()
                    if not video_id:
                        continue
                    published = (item.findtext(f"{atom}published") or "").strip()
                    rows.append({
                        "id": video_id,
                        "title": (item.findtext(f"{atom}title") or "").strip(),
                        "channel_id": channel_id,
                        "upload_date": published[:10].replace("-", "") if len(published) >= 10 else "",
                    })
                return rows
            except Exception as proxy_error:
                raise RuntimeError(
                    f"RSS direct failed ({type(first_error).__name__}: {first_error}); "
                    f"RSS proxy failed ({type(proxy_error).__name__}: {proxy_error})"
                ) from proxy_error

    rss_with_proxy._tlp_proxy_fallback = True
    youtube_channels._rss_channel_entries = rss_with_proxy


def _install_full_channel_extractor(youtube_channels) -> None:
    original = youtube_channels._extract_channel
    if getattr(original, "_tlp_full_uploads_playlist", False):
        return

    def extract_full(reference: str, limit: int = 10) -> dict[str, Any]:
        """Prefer the canonical uploads playlist (up to 5,000 items), then RSS."""
        errors: list[str] = []
        channel_id = ""
        handle = ""
        title = str(reference or "").strip()
        try:
            parsed_id, parsed_handle = youtube_channels._parse_channel_reference(reference)
            channel_id = parsed_id or ""
            handle = parsed_handle or ""
        except Exception as exc:
            errors.append(f"reference: {type(exc).__name__}: {exc}")

        if not channel_id and handle:
            channel_id = youtube_channels._KNOWN_HANDLE_CHANNEL_IDS.get(handle.casefold(), "")
            if not channel_id:
                try:
                    channel_id = youtube_channels._channel_id_from_page(handle)
                except Exception as exc:
                    errors.append(f"handle: {type(exc).__name__}: {exc}")

        if channel_id:
            playlist_url = f"https://www.youtube.com/playlist?list=UU{channel_id[2:]}"
            options = {
                "ignoreerrors": True,
                "extract_flat": "in_playlist",
                "skip_download": True,
                "playlistend": 5000,
                "noplaylist": False,
                "socket_timeout": 30,
                "extractor_retries": 3,
                "retries": 3,
            }
            try:
                result = youtube_channels._run_ytdlp(
                    playlist_url, download=False, extra_options=options
                )
                entries = [
                    item for item in (result.get("entries") or [])
                    if isinstance(item, dict) and item.get("id")
                ] if isinstance(result, dict) else []
                if entries:
                    title = str(
                        result.get("channel") or result.get("uploader")
                        or result.get("title") or title
                    )
                    LOG.info(
                        "YouTube uploads playlist resolved: channel=%s videos=%s",
                        channel_id, len(entries),
                    )
                    return {"channel_id": channel_id, "title": title, "entries": entries}
                errors.append("Uploads playlist returned zero entries")
            except Exception as exc:
                errors.append(f"Uploads playlist: {type(exc).__name__}: {exc}")

            try:
                rss_entries = youtube_channels._rss_channel_entries(channel_id, limit=50)
                if rss_entries:
                    LOG.warning(
                        "Using YouTube RSS fallback for channel %s (%s recent videos); "
                        "full playlist was unavailable.",
                        channel_id, len(rss_entries),
                    )
                    return {"channel_id": channel_id, "title": title, "entries": rss_entries}
                errors.append("RSS returned zero entries")
            except Exception as exc:
                errors.append(f"RSS: {type(exc).__name__}: {exc}")

        # Preserve the existing yt-dlp handle resolution path as a final fallback.
        try:
            fallback = original(reference, min(50, max(10, int(limit or 10))))
            if isinstance(fallback, dict) and fallback.get("entries"):
                channel_id = str(fallback.get("channel_id") or channel_id)
                return fallback
            errors.append("legacy channel extractor returned no entries")
        except Exception as exc:
            errors.append(f"legacy extractor: {type(exc).__name__}: {exc}")

        detail = " | ".join(errors[-4:])[:900]
        raise RuntimeError(
            "فهرست ویدیوهای کانال از Uploads Playlist، RSS و روش جایگزین دریافت نشد. "
            + detail
        )

    extract_full._tlp_full_uploads_playlist = True
    youtube_channels._extract_channel = extract_full


_FULL_SCAN_CACHE: dict[str, tuple[float, list]] = {}


def _install_capture(pipeline) -> None:
    original_raw = pipeline._raw_channel_entries
    if getattr(original_raw, "_tlp_capture_channel_entries", False):
        return

    def raw_with_capture(channel: dict[str, Any]) -> list[dict[str, Any]]:
        channel_label = str(channel.get("handle") or channel.get("slug") or channel.get("channel_id") or "unknown")
        LOG.info("Scanning YouTube uploads for Rubino channel %s", channel_label)
        cached = _FULL_SCAN_CACHE.get(channel_label)
        try:
            ttl = float(os.getenv("RUBINO_FULL_SCAN_TTL", "900"))
        except ValueError:
            ttl = 900.0
        if cached and (time.time() - cached[0]) < ttl:
            entries = cached[1]
            LOG.info("Reusing recent uploads scan for %s (%s entries); next full scan in <= %ss", channel_label, len(entries), int(ttl))
        else:
            entries = original_raw(channel)
            if entries:
                _FULL_SCAN_CACHE[channel_label] = (time.time(), entries)
            LOG.info("YouTube uploads scan completed for %s: %s entries", channel_label, len(entries))
        refs = {
            _norm(channel.get("channel_id")),
            _norm(channel.get("reference")),
            _norm(channel.get("handle")),
        }
        refs.discard("")
        with _CAPTURE_LOCK:
            matching = {
                str(item.get("key")): item
                for ref in refs
                for item in _CAPTURE_CONTEXT.get(ref, [])
                if isinstance(item, dict) and item.get("key")
            }
            for key in matching:
                _CAPTURED[key] = list(entries[:MAX_HISTORY])
        return entries

    raw_with_capture._tlp_capture_channel_entries = True
    pipeline._raw_channel_entries = raw_with_capture

    original_prepare = pipeline._prepare_next_channel_job
    if getattr(original_prepare, "_tlp_capture_wrapper", False):
        return

    async def prepare_with_capture(bot: Any, control: dict[str, Any]) -> bool:
        context: dict[str, list[dict[str, str]]] = {}
        for account in (control.get("accounts") or []):
            if not isinstance(account, dict) or not account.get("enabled", True):
                continue
            for channel in (account.get("channels") or []):
                if not isinstance(channel, dict) or not channel.get("enabled", True):
                    continue
                key = _channel_key(account, channel, pipeline)
                item = {
                    "key": key,
                    "account_id": str(account.get("id") or ""),
                    "channel_id": str(channel.get("channel_id") or channel.get("reference") or channel.get("handle") or ""),
                    "seed_video_id": str(channel.get("seed_video_id") or ""),
                }
                for ref in (item["channel_id"], channel.get("handle"), channel.get("reference")):
                    normalized = _norm(ref)
                    if normalized:
                        context.setdefault(normalized, []).append(item)
        with _CAPTURE_LOCK:
            _CAPTURE_CONTEXT.clear()
            _CAPTURE_CONTEXT.update(context)
            _CAPTURED.clear()

        try:
            return await original_prepare(bot, control)
        finally:
            with _CAPTURE_LOCK:
                captured = dict(_CAPTURED)
                _CAPTURED.clear()
                _CAPTURE_CONTEXT.clear()
            if captured:
                try:
                    state = await asyncio.to_thread(pipeline._read_dispatch_state)
                    changed = False
                    jobs = [x for x in (control.get("jobs") or []) if isinstance(x, dict)]
                    for key, entries in captured.items():
                        metadata = next(
                            (x for values in context.values() for x in values if x["key"] == key),
                            None,
                        )
                        if metadata is None:
                            continue
                        ids = [_entry_id(x) for x in entries if _entry_id(x)]
                        seed = metadata.get("seed_video_id") or ""
                        if seed and seed in ids:
                            entries = entries[: ids.index(seed) + 1]
                        records = [
                            _entry_record(x, metadata["account_id"], metadata["channel_id"])
                            for x in entries if _entry_id(x)
                        ][:MAX_HISTORY]
                        cursor = state.setdefault("channels", {}).setdefault(key, {
                            "last_video_id": None,
                            "seed_video_id": seed,
                            "last_scan": 0,
                            "warned_seed_missing": False,
                        })
                        previous_ids = [str(x.get("id") or "") for x in cursor.get("recent_videos", []) if isinstance(x, dict)]
                        current_ids = [str(x.get("id") or "") for x in records]
                        previous_error = cursor.get("last_error")
                        cursor["recent_videos"] = records
                        cursor["last_successful_scan"] = int(time.time())
                        if not cursor.get("needs_manual_recovery"):
                            cursor["last_error"] = None
                        if previous_ids != current_ids or previous_error or not cursor.get("monitor_version"):
                            cursor["monitor_version"] = 1
                            changed = True
                        elif not cursor.get("monitor_version"):
                            cursor["monitor_version"] = 1
                            changed = True
                    if changed:
                        ok, detail = await asyncio.to_thread(pipeline._save_dispatch_state, state)
                        if not ok:
                            LOG.warning("Could not persist YouTube channel scan report: %s", detail)
                    else:
                        # Keep the last successful scan visible inside this live Actions run
                        # without creating a Git commit every five minutes.
                        pipeline._atomic_json(pipeline.DISPATCH_STATE_FILE, state)
                except Exception:
                    LOG.exception("Could not save bounded YouTube channel history")

    prepare_with_capture._tlp_capture_wrapper = True
    pipeline._prepare_next_channel_job = prepare_with_capture



def _install_scan_while_pending(pipeline) -> None:
    """Continue discovering channel uploads while an earlier Runflare job is pending.

    Discovery only appends a small queued job. The existing dispatcher still
    refuses to prepare or publish another video until the current Runflare job
    reaches a terminal state, so this does not introduce concurrent uploads.
    """
    original = pipeline._sync_completed_and_find_work
    if getattr(original, "_tlp_scan_while_pending", False):
        return

    async def sync_with_channel_scan(bot: Any):
        result = await original(bot)
        try:
            control, remote_state, _next_job = result
            if (
                isinstance(remote_state, dict)
                and not remote_state.get("paused")
                and pipeline._has_pending_runflare_upload(control, remote_state)
            ):
                # The actual per-channel cursor enforces SCAN_SECONDS=300.
                # Queue discovery is safe here; file preparation remains blocked.
                await pipeline._prepare_next_channel_job(bot, control)
        except Exception:
            LOG.exception("YouTube channel discovery during a pending Runflare upload failed")
        return result

    sync_with_channel_scan._tlp_scan_while_pending = True
    pipeline._sync_completed_and_find_work = sync_with_channel_scan


def _install_commands(pipeline) -> None:
    from aiogram.filters import Command
    from src.rubino_admin import router, _is_owner_private

    if getattr(router, "_tlp_channel_monitor_commands", False):
        return

    async def rubino_check_command(message) -> None:
        if not _is_owner_private(message):
            return
        async with pipeline._CONTROL_LOCK:
            control = pipeline.load_control()
            state = await asyncio.to_thread(pipeline._read_dispatch_state)
            count = 0
            now = int(time.time())
            for account in (control.get("accounts") or []):
                if not isinstance(account, dict) or not account.get("enabled", True):
                    continue
                for channel in (account.get("channels") or []):
                    if not isinstance(channel, dict) or not channel.get("enabled", True):
                        continue
                    key = _channel_key(account, channel, pipeline)
                    cursor = state.setdefault("channels", {}).setdefault(key, {
                        "last_video_id": None,
                        "seed_video_id": str(channel.get("seed_video_id") or ""),
                        "last_scan": 0,
                        "warned_seed_missing": False,
                    })
                    cursor["last_scan"] = 0
                    cursor["manual_scan_requested_at"] = now
                    count += 1
            if count:
                ok, detail = await asyncio.to_thread(pipeline._save_dispatch_state, state)
            else:
                ok, detail = True, "هیچ کانال فعالی ثبت نشده است."
        if not count:
            await message.answer("هیچ کانال فعال یوتیوبی برای بررسی روبینو پیدا نشد.")
        elif ok:
            await message.answer(
                f"🔎 بررسی دستی برای {count} کانال ثبت شد. در چرخهٔ بعدی پایش انجام می‌شود؛ "
                "اگر یک ویدیو هنوز در حال آماده‌سازی یا انتظار تأیید Runflare باشد، اسکن پس از آزاد شدن صف انجام می‌شود تا دو انتشار هم‌زمان ایجاد نشود."
            )
        else:
            await message.answer("ثبت درخواست بررسی دستی در GitHub ناموفق بود:\n" + html.escape(str(detail)[:700]))

    async def rubino_watch_command(message) -> None:
        if not _is_owner_private(message):
            return
        async with pipeline._CONTROL_LOCK:
            control = pipeline.load_control()
            state = await asyncio.to_thread(pipeline._read_dispatch_state)
        remote = await asyncio.to_thread(pipeline._read_runflare_state)
        remote_jobs = remote.get("jobs") if isinstance(remote.get("jobs"), dict) else {}
        jobs = [x for x in (control.get("jobs") or []) if isinstance(x, dict)]
        status_labels = {
            "queued": "در صف آماده‌سازی",
            "preparing": "در حال آماده‌سازی",
            "downloading": "در حال دانلود",
            "ready": "آماده و منتظر Runflare",
            "publishing": "در حال انتشار در روبینو",
            "published": "منتشرشده در روبینو",
            "failed": "ناموفق",
            "unknown": "نتیجه نامشخص؛ نیازمند بررسی",
        }
        lines = ["📡 <b>وضعیت پایش کانال‌های یوتیوب روبینو</b>"]
        found = 0
        for account in (control.get("accounts") or []):
            if not isinstance(account, dict):
                continue
            for channel in (account.get("channels") or []):
                if not isinstance(channel, dict):
                    continue
                found += 1
                account_id = str(account.get("id") or "")
                key = _channel_key(account, channel, pipeline)
                cursor = (state.get("channels") or {}).get(key, {})
                handle = html.escape(str(channel.get("handle") or channel.get("title") or channel.get("slug") or "کانال"))
                enabled = "فعال" if account.get("enabled", True) and channel.get("enabled", True) else "غیرفعال"
                last_scan = int(cursor.get("last_successful_scan") or cursor.get("last_scan") or 0)
                last_scan_text = (
                    datetime.fromtimestamp(last_scan, ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M:%S")
                    if last_scan > 0 else "هنوز اسکن موفقی ثبت نشده"
                )
                lines.append(f"\n<b>{handle}</b> — {enabled}")
                lines.append("آخرین بررسی: " + html.escape(last_scan_text))
                if cursor.get("manual_scan_requested_at"):
                    manual_at = int(cursor.get("manual_scan_requested_at") or 0)
                    lines.append("درخواست بررسی دستی: " + (
                        datetime.fromtimestamp(manual_at, ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M:%S")
                        if manual_at > 0 else "ثبت‌شده"
                    ))
                if cursor.get("needs_manual_recovery"):
                    lines.append("⚠️ نقطهٔ بررسی در فهرست اخیر پیدا نشده؛ از رد شدن ویدیوها جلوگیری شده است.")
                if cursor.get("last_error"):
                    lines.append("خطای آخر: <code>" + html.escape(str(cursor.get("last_error"))[:220]) + "</code>")
                channel_jobs = [
                    job for job in jobs
                    if str(job.get("account_id") or "") == account_id
                    and str(job.get("channel_slug") or "") == str(channel.get("slug") or "")
                ]
                active = None
                for job in reversed(channel_jobs):
                    job_id = str(job.get("id") or "")
                    remote_status = (remote_jobs.get(job_id) or {}).get("status") if isinstance(remote_jobs.get(job_id), dict) else None
                    status = str(remote_status or job.get("status") or "unknown").casefold()
                    if status not in {"published", "failed"}:
                        active = (job, status)
                        break
                if active:
                    job, status = active
                    lines.append(
                        "اکنون: <b>" + html.escape(status_labels.get(status, status)) + "</b> — "
                        + html.escape(str(job.get("title") or job.get("youtube_id") or "ویدیو")[:100])
                    )
                else:
                    lines.append("اکنون: در حال پایش کانال؛ کار انتشاریِ باز وجود ندارد.")

                counts: dict[str, int] = {}
                for job in channel_jobs:
                    remote_status = (remote_jobs.get(str(job.get("id") or "")) or {}).get("status") if isinstance(remote_jobs.get(str(job.get("id") or "")), dict) else None
                    status = str(remote_status or job.get("status") or "unknown").casefold()
                    counts[status] = counts.get(status, 0) + 1
                if counts:
                    lines.append("آمار Jobها: " + " | ".join(
                        f"{html.escape(status_labels.get(k, k))}: {v}" for k, v in sorted(counts.items())
                    ))

                recent = [x for x in (cursor.get("recent_videos") or []) if isinstance(x, dict)]
                if recent:
                    lines.append("ویدیوهای شناسایی‌شده از نقطهٔ شروع:")
                    for item in recent[:_REPORT_LIMIT]:
                        video_id = str(item.get("id") or "")
                        job = next((x for x in reversed(channel_jobs) if str(x.get("youtube_id") or "") == video_id), None)
                        if job:
                            jid = str(job.get("id") or "")
                            remote_item = remote_jobs.get(jid) if isinstance(remote_jobs.get(jid), dict) else {}
                            status = str((remote_item or {}).get("status") or job.get("status") or "unknown").casefold()
                            label = status_labels.get(status, status)
                        else:
                            label = "شناسایی شده؛ منتظر ورود به صف"
                        title = html.escape(str(item.get("title") or video_id)[:95])
                        url = str(item.get("url") or "")
                        if url.startswith("https://www.youtube.com/"):
                            title = f'<a href="{html.escape(url, quote=True)}">{title}</a>'
                        lines.append(f"• {title} — {html.escape(label)}")
                else:
                    lines.append("ویدیوهای اخیر: پس از اولین اسکن موفق اینجا نمایش داده می‌شوند.")
        if not found:
            lines.append("هیچ کانالی به حساب‌های روبینو متصل نیست.")
        lines.append("\nفرمان بررسی فوری: <code>/rubino_check</code>")
        text = "\n".join(lines)
        if len(text) > 3900:
            text = text[:3800] + "\n… برای جزئیات کانال‌های دیگر دوباره فرمان را اجرا کن."
        await message.answer(text, disable_web_page_preview=True)

    router.message.register(rubino_check_command, Command("rubino_check"))
    router.message.register(rubino_watch_command, Command("rubino_watch"))
    router._tlp_channel_monitor_commands = True


def install_channel_monitor(pipeline) -> None:
    """Install once after the existing runtime reliability patches."""
    global _INSTALLED
    if _INSTALLED:
        return
    import src.youtube_channels as youtube_channels

    pipeline.CHANNEL_SCAN_SECONDS = SCAN_SECONDS
    youtube_channels.POLL_SECONDS = SCAN_SECONDS
    _install_proxy_rss(youtube_channels)
    _install_full_channel_extractor(youtube_channels)
    _install_capture(pipeline)
    _install_scan_while_pending(pipeline)
    _install_commands(pipeline)
    _INSTALLED = True
    LOG.info(
        "TLP channel monitor v1.3.5 installed: 5-minute polling, pending-safe discovery, uploads-playlist history, manual scan and /rubino_watch"
    )
