"""Live, single-message progress reporting for the Rubino preparation pipeline.

The progress bubble is deliberately edited in place. Normal inline-keyboard
callbacks are handled separately and continue to create a fresh message per
button press, as requested by the owner.
"""
from __future__ import annotations

import asyncio
import logging
import time
from html import escape
from typing import Any

from src.owner import get_owner_chat_id

LOG = logging.getLogger("rubino-progress")

_STAGE_ORDER = (
    "queued",
    "youtube_info",
    "quality",
    "download",
    "archive",
    "github_ready",
    "runflare_download",
    "rubino_preflight",
    "rubino_upload",
    "rubino_verify",
    "complete",
)
_STAGE_LABELS = {
    "queued": "در صف آماده‌سازی GitHub",
    "youtube_info": "استخراج اطلاعات ویدیو از یوتیوب",
    "quality": "انتخاب کیفیت ویدیو",
    "download": "دانلود ویدیو از یوتیوب",
    "archive": "ذخیره و آرشیو ویدیو در GitHub",
    "github_ready": "آماده‌سازی لینک فایل برای Runflare",
    "runflare_download": "دریافت فایل آماده از GitHub در Runflare",
    "rubino_preflight": "بررسی صفحه روبینو قبل از انتشار",
    "rubino_upload": "ارسال ویدیو به روبینو",
    "rubino_verify": "تأیید نهایی انتشار در صفحه روبینو",
    "complete": "انتشار و ثبت گزارش نهایی",
    "retry": "تلاش مجدد پس از خطای موقت",
    "failed": "آماده‌سازی یا انتشار ناموفق شد",
    "unknown": "نتیجه انتشار نیازمند بررسی است",
    "duplicate": "انتشار تکراری مسدود شد",
}

# job_id -> mutable data. This module runs on one aiogram event loop.
_MESSAGES: dict[str, dict[str, Any]] = {}
_LOCKS: dict[str, asyncio.Lock] = {}


def _lock(job_id: str) -> asyncio.Lock:
    value = _LOCKS.get(job_id)
    if value is None:
        value = asyncio.Lock()
        _LOCKS[job_id] = value
    return value


def _owner_id() -> int | None:
    try:
        value = get_owner_chat_id()
        return int(value) if value else None
    except Exception:
        LOG.exception("Could not resolve Telegram owner chat for progress")
        return None


def _bar(percent: int, width: int = 12) -> str:
    amount = max(0, min(width, int(round(max(0, min(100, percent)) / 100 * width))))
    return "█" * amount + "░" * (width - amount)


def render_progress(
    *,
    title: str,
    stages: dict[str, dict[str, Any]],
    current_stage: str,
    percent: int,
    detail: str = "",
    final: dict[str, Any] | None = None,
) -> str:
    """Pure renderer kept independent of Telegram for unit tests."""
    lines = ["🎬 <b>پیگیری آماده‌سازی و انتشار روبینو</b>", f"عنوان: {escape(str(title or 'ویدیوی یوتیوب')[:180])}"]
    terminal = current_stage in {"failed", "unknown", "retry", "duplicate"}
    current_idx = _STAGE_ORDER.index(current_stage) if current_stage in _STAGE_ORDER else -1
    if terminal:
        saved_indices = [i for i, stage in enumerate(_STAGE_ORDER) if int((stages.get(stage) or {}).get("percent") or 0) > 0]
        current_idx = max(saved_indices, default=-1)
    for idx, stage in enumerate(_STAGE_ORDER):
        label = _STAGE_LABELS[stage]
        saved = stages.get(stage) or {}
        saved_percent = int(saved.get("percent") or 0)
        if stage == "complete" and current_stage == "complete":
            lines.append(f"✅ {label}")
        elif idx < current_idx or saved_percent >= 100:
            lines.append(f"✅ {label}")
        elif stage == current_stage:
            safe_percent = max(0, min(100, int(percent)))
            lines.append(f"🔄 {label}: {safe_percent}%\n<code>{_bar(safe_percent)}</code>")
        elif idx > current_idx:
            lines.append(f"⏳ {label}")
        else:
            lines.append(f"⏳ {label}")
    if terminal:
        icon = "⛔" if current_stage == "duplicate" else ("⚠️" if current_stage in {"failed", "unknown"} else "🔁")
        terminal_label = _STAGE_LABELS.get(current_stage, current_stage)
        lines.extend(["", f"{icon} {terminal_label}"])
    if detail:
        lines.extend(["", escape(str(detail)[:700])])
    if final:
        links = (
            ("GitHub", final.get("github_url")),
            ("روبینو", final.get("rubino_url")),
            ("YouTube", final.get("youtube_url")),
        )
        lines.append("")
        for label, url in links:
            if isinstance(url, str) and url.startswith("https://") and len(url) < 1500:
                lines.append(f"{label}: {escape(url)}")
        page_name = final.get("account_key") or final.get("rubino")
        if page_name:
            lines.append(f"صفحه روبینو: {escape(str(page_name)[:100])}")
        if final.get("post_id") or final.get("story_id"):
            identifier = final.get("post_id") or final.get("story_id")
            label = "شناسه پست" if final.get("post_id") else "شناسه استوری"
            lines.append(f"{label}: <code>{escape(str(identifier)[:100])}</code>")
        if final.get("youtube_id"):
            lines.append(f"شناسه YouTube: <code>{escape(str(final['youtube_id'])[:80])}</code>")
        if final.get("date"):
            lines.append(f"تاریخ تأیید: {escape(str(final['date'])[:40])}")
        if final.get("quality"):
            lines.append(f"کیفیت: {escape(str(final['quality']))}p")
        if final.get("publish_mode"):
            mode = "استوری" if final.get("publish_mode") == "story" else "پست"
            lines.append(f"نوع انتشار: {mode}")
        if final.get("verification_status"):
            verification_text = {
                "verified": "✅ در صفحه روبینو تأیید شد",
                "pending": "⏳ در انتظار بررسی صفحه روبینو؛ ارسال مجدد ممنوع است",
                "pending_not_verified": "⚠️ هنوز تأیید نشده؛ ارسال مجدد خودکار ممنوع است",
                "not_verified": "⚠️ پس از بررسی‌ها تأیید نشد؛ ارسال خودکار انجام نشد",
            }.get(str(final.get("verification_status")), str(final.get("verification_status")))
            lines.append(f"وضعیت تأیید: {escape(verification_text[:180])}")
        if final.get("returned_item_id"):
            lines.append(f"شناسه برگشتی API: <code>{escape(str(final['returned_item_id'])[:100])}</code>")
        if final.get("duplicate_of"):
            lines.append(f"مورد مشابه: <code>{escape(str(final['duplicate_of'])[:100])}</code>")
        if final.get("error_type"):
            lines.append(f"نوع خطا: {escape(str(final['error_type'])[:100])}")
        if final.get("error_detail"):
            lines.append(f"جزئیات: {escape(str(final['error_detail'])[:600])}")
        if final.get("publish_attempt_count") is not None:
            lines.append(f"تعداد تلاش‌های انتشار این ویدیو: {int(final['publish_attempt_count'])}")
        if final.get("rate_count") is not None and final.get("rate_limit") is not None:
            lines.append(f"درخواست‌های انتشار این صفحه در ۶ ساعت: {int(final['rate_count'])}/{int(final['rate_limit'])}")
        if int(final.get("duplicate_match_count") or 0) > 1:
            lines.append(f"⚠️ تعداد پست‌های مشابه پیدا‌شده: {int(final['duplicate_match_count'])}")
    return "\n".join(lines)[:3900]


async def update_job_progress(
    bot: Any,
    job_id: str,
    title: str,
    stage: str,
    percent: int,
    detail: str = "",
    *,
    final: dict[str, Any] | None = None,
    force: bool = False,
    stage_history: dict[str, dict[str, Any]] | None = None,
    attempt: int | None = None,
) -> None:
    """Create the first bubble, then edit only that job's progress bubble."""
    job_id = str(job_id or "").strip()
    if not job_id:
        return
    stage = stage if stage in _STAGE_LABELS else "retry"
    percent = max(0, min(100, int(percent)))
    async with _lock(job_id):
        current = _MESSAGES.get(job_id)
        now = time.monotonic()
        if current:
            same_stage = current.get("stage") == stage
            percent_gap = abs(percent - int(current.get("percent") or 0))
            elapsed = now - float(current.get("updated_at") or 0)
            attempt_changed = attempt is not None and int(attempt) != int(current.get("attempt") or 0)
            if not force and not attempt_changed and same_stage and percent_gap < 3 and elapsed < 4:
                return
        chat_id = int(current["chat_id"]) if current else await asyncio.to_thread(_owner_id)
        if not chat_id:
            LOG.warning("Progress pending but Telegram owner chat is not known yet (job=%s)", job_id)
            return
        stages = dict(current.get("stages") or {}) if current else {}
        previous_attempt = int(current.get("attempt") or 0) if current else 0
        # A retry inside Runflare repeats only the transfer/preflight/publish
        # stages. Keep GitHub's completed preparation stages, but reset the
        # Runflare portion so the bubble never shows stale ✅ marks.
        if attempt is not None and previous_attempt and int(attempt) > previous_attempt:
            for retry_stage in ("runflare_download", "rubino_preflight", "rubino_upload", "rubino_verify", "complete"):
                stages.pop(retry_stage, None)
        # A new GitHub preparation attempt restarts the full pipeline.
        if stage == "youtube_info" and percent == 0:
            stages = {}
        if isinstance(stage_history, dict):
            for history_stage, history_value in stage_history.items():
                if history_stage in _STAGE_LABELS and isinstance(history_value, dict):
                    stages[history_stage] = dict(history_value)
        stages[stage] = {"percent": percent, "detail": detail}
        text = render_progress(
            title=title,
            stages=stages,
            current_stage=stage,
            percent=percent,
            detail=detail,
            final=final,
        )
        message_id = current.get("message_id") if current else None
        if message_id:
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=int(message_id),
                    text=text,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
                _MESSAGES[job_id] = {
                    "chat_id": chat_id, "message_id": message_id,
                    "stage": stage, "percent": percent, "updated_at": now,
                    "stages": stages, "title": title, "attempt": attempt or previous_attempt,
                }
                return
            except Exception as exc:
                if "message is not modified" in str(exc).casefold():
                    _MESSAGES[job_id].update({
                        "stage": stage, "percent": percent, "updated_at": now,
                        "stages": stages, "attempt": attempt or previous_attempt,
                    })
                    return
                LOG.warning("Could not edit progress bubble for job %s; sending one fallback bubble: %s", job_id, exc)
        try:
            sent = await bot.send_message(
                chat_id,
                text,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            _MESSAGES[job_id] = {
                "chat_id": chat_id,
                "message_id": getattr(sent, "message_id", None),
                "stage": stage,
                "percent": percent,
                "updated_at": now,
                "stages": stages,
                "title": title,
                "attempt": attempt or previous_attempt,
            }
        except Exception:
            LOG.exception("Could not send progress bubble for job %s", job_id)


async def rubino_status_loop(bot: Any) -> None:
    """Turn Runflare progress/status events into one edited bubble per job.

    Cursor persistence is local to the Actions runner; it is deliberately not
    committed to main, so it cannot race with media archives or control.json.
    """
    from src import rubino_control as control

    # The cursor file used to be committed to main and could be stale after
    # a previous worker wrote it concurrently. Each fresh Actions process starts
    # at the current tail and then follows only events generated during this run.
    cursor = {"last_event_id": ""}
    initialized = False
    while True:
        try:
            status = await asyncio.to_thread(control._read_remote_status)
            events = [x for x in status.get("events", []) if isinstance(x, dict) and x.get("id")]
            ids = [str(x.get("id")) for x in events]
            last_id = str(cursor.get("last_event_id") or "")
            if not initialized:
                # The Actions runner may restart after Runflare published a video.
                # Recreate only the latest event per job that still exists in the
                # control queue; never replay the whole historical event ring.
                try:
                    startup_control = await asyncio.to_thread(control.load_control)
                    relevant_ids = {
                        str(job.get("id")) for job in (startup_control.get("jobs") or [])
                        if isinstance(job, dict) and job.get("id")
                        and str(job.get("status") or "") in {"queued", "ready", "unknown", "failed", "published"}
                    }
                except Exception:
                    relevant_ids = set()
                latest_by_job: dict[str, tuple[int, dict[str, Any]]] = {}
                final_types = {"uploaded", "error", "uncertain", "warning", "duplicate"}
                for event_index, event in enumerate(events[-100:]):
                    job_id = str(event.get("job_id") or "").strip()
                    kind = str(event.get("type") or "")
                    if job_id and job_id in relevant_ids and kind in final_types | {"progress"}:
                        latest_by_job[job_id] = (event_index, event)
                pending = [pair[1] for pair in sorted(latest_by_job.values(), key=lambda pair: pair[0])[-10:]]
                initialized = True
                if ids:
                    cursor["last_event_id"] = ids[-1]
                    await asyncio.to_thread(control._save_status_cursor, cursor)
            elif last_id in ids:
                pending = events[ids.index(last_id) + 1:]
            elif events:
                # Cursor fell out of the bounded event ring. Keep only a small
                # recent tail; progress updates are grouped by job below.
                pending = events[-30:]
            else:
                pending = []

            progress_batches: dict[str, list[dict[str, Any]]] = {}
            progress_positions: dict[str, int] = {}
            final_events: dict[str, dict[str, Any]] = {}
            final_positions: dict[str, int] = {}
            digest_events: list[dict[str, Any]] = []
            for event_index, event in enumerate(pending):
                kind = str(event.get("type") or "")
                job_id = str(event.get("job_id") or "").strip()
                if kind == "progress" and job_id:
                    progress_batches.setdefault(job_id, []).append(event)
                    progress_positions[job_id] = event_index
                elif kind in {"uploaded", "error", "uncertain", "warning", "duplicate"} and job_id:
                    final_events[job_id] = event
                    final_positions[job_id] = event_index
                elif kind not in {"progress"}:
                    digest_events.append(event)

            progress_batches = dict(list(progress_batches.items())[-10:])
            final_events = dict(list(final_events.items())[-10:])
            for job_id, batch in progress_batches.items():
                event = batch[-1]
                latest_attempt = int(event.get("attempt") or 0)
                relevant_batch = [
                    old_event for old_event in batch
                    if not latest_attempt or int(old_event.get("attempt") or 0) == latest_attempt
                ]
                history: dict[str, dict[str, Any]] = {}
                for old_event in relevant_batch:
                    old_stage = str(old_event.get("stage") or "")
                    if old_stage in _STAGE_LABELS:
                        history[old_stage] = {
                            "percent": int(old_event.get("percent") or 0),
                            "detail": str(old_event.get("message") or ""),
                        }
                await update_job_progress(
                    bot, job_id, str(event.get("title") or "ویدیوی روبینو"),
                    str(event.get("stage") or "retry"), int(event.get("percent") or 0),
                    str(event.get("message") or ""),
                    stage_history=history,
                    attempt=int(event.get("attempt") or 0) or None,
                )
            for job_id, event in final_events.items():
                # Ignore an older warning/error if a newer progress event for
                # the same job already arrived in this batch.
                if progress_positions.get(job_id, -1) >= final_positions.get(job_id, -1):
                    continue
                kind = str(event.get("type") or "")
                if kind == "uploaded":
                    await update_job_progress(
                        bot, job_id, str(event.get("title") or "ویدیوی روبینو"),
                        "complete", 100,
                        str(event.get("message") or "✅ انتشار با موفقیت در صفحه روبینو تأیید شد."),
                        final=event,
                        force=True,
                    )
                elif kind == "uncertain":
                    await update_job_progress(
                        bot, job_id, str(event.get("title") or "ویدیوی روبینو"),
                        "unknown", 0,
                        str(event.get("message") or "نتیجه انتشار قطعی نیست؛ قبل از تلاش دوباره صفحه را بررسی کن."),
                        final=event,
                        force=True,
                    )
                elif kind == "error":
                    await update_job_progress(
                        bot, job_id, str(event.get("title") or "ویدیوی روبینو"),
                        "failed", 100, str(event.get("message") or "خطای انتشار"), final=event, force=True,
                    )
                elif kind == "warning":
                    await update_job_progress(
                        bot, job_id, str(event.get("title") or "ویدیوی روبینو"),
                        "retry", 0, str(event.get("message") or "تلاش مجدد زمان‌بندی شد."), final=event, force=True,
                    )
                elif kind == "duplicate":
                    await update_job_progress(
                        bot, job_id, str(event.get("title") or "ویدیوی روبینو"),
                        "duplicate", 100, str(event.get("message") or "ارسال تکراری مسدود شد."),
                        final=event, force=True,
                    )

            # Surface queued jobs even before the GitHub worker starts preparing
            # them. This makes the Telegram owner see that a queued job is alive.
            try:
                local_control = await asyncio.to_thread(control.load_control)
                queued_jobs = [
                    item for item in (local_control.get("jobs") or [])
                    if isinstance(item, dict) and item.get("status") == "queued" and item.get("id")
                ]
                for job in queued_jobs[:5]:
                    job_id = str(job.get("id"))
                    if job_id not in _MESSAGES:
                        await update_job_progress(
                            bot, job_id, str(job.get("title") or "ویدیوی یوتیوب"),
                            "queued", 0, "درخواست ثبت شده؛ منتظر شروع آماده‌سازی در GitHub Actions…",
                        )
            except Exception:
                LOG.debug("Could not read queued Rubino jobs for progress bubbles", exc_info=True)

            # Job-specific events are represented in the job's progress bubble.
            # Only global events (pause/resume, account configuration warnings)
            # create a separate compact notification.
            digest_events = [x for x in digest_events if not x.get("job_id")]
            if digest_events:
                owner_id = await asyncio.to_thread(_owner_id)
                if owner_id:
                    await bot.send_message(
                        owner_id,
                        control._format_status_batch(digest_events, max_items=4),
                        disable_web_page_preview=True,
                        parse_mode="HTML",
                    )
            if pending:
                cursor["last_event_id"] = str(pending[-1]["id"])
                await asyncio.to_thread(control._save_status_cursor, cursor)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception("Rubino status/progress polling failed")
        await asyncio.sleep(5)


async def run_pipeline_with_progress(bot: Any, dispatch_loop) -> None:
    """Install thread-safe progress hooks then run the original pipeline loop."""
    from src.rubino_runtime import activate_pipeline_progress

    activate_pipeline_progress(bot, asyncio.get_running_loop())
    await dispatch_loop(bot)
