"""Compact owner-facing progress for the GitHub-to-Runflare publishing queue.

Only the human-readable Telegram status is simplified here. Internal control
states and the safety lock that prevents duplicate publication remain intact.
"""
from __future__ import annotations

import os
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
    "queued": "در صف انتظار برای شروع",
    "youtube_info": "دریافت اطلاعات ویدیو از یوتیوب",
    "quality": "انتخاب کیفیت ویدیو",
    "download": "دانلود ویدیو از یوتیوب",
    "archive": "ذخیره و آرشیو در GitHub",
    "github_ready": "آماده‌سازی فایل برای Runflare",
    "runflare_download": "دریافت فایل در Runflare",
    "rubino_preflight": "بررسی صفحه روبینو",
    "rubino_upload": "آپلود در روبینو",
    "rubino_verify": "بررسی نتیجه انتشار در روبینو",
    "complete": "انتشار کامل شد",
    "retry": "تلاش دوباره پس از خطای موقت",
    "failed": "ناموفق",
    # This is an internal control state. It is deliberately presented as an
    # ongoing verification step, never as the word "unknown" to the owner.
    "unknown": "بررسی نتیجه انتشار در روبینو",
    "duplicate": "این ویدیو قبلاً منتشر شده است",
}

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


def _bar(percent: int, width: int = 10) -> str:
    amount = max(0, min(width, int(round(max(0, min(100, percent)) / 100 * width))))
    return "█" * amount + "░" * (width - amount)


def _last_completed_stage(stages: dict[str, dict[str, Any]]) -> str:
    completed = [
        stage for stage in _STAGE_ORDER
        if stage != "complete" and int((stages.get(stage) or {}).get("percent") or 0) > 0
    ]
    return completed[-1] if completed else "queued"


def render_progress(
    *,
    title: str,
    stages: dict[str, dict[str, Any]],
    current_stage: str,
    percent: int,
    detail: str = "",
    final: dict[str, Any] | None = None,
    next_title: str = "",
) -> str:
    """Render exactly one of: in progress, failed, duplicate, or published."""
    safe_title = escape(str(title or "ویدیوی یوتیوب")[:180])
    lines: list[str]

    if current_stage == "complete":
        lines = ["✅ <b>آپلود شد</b>", f"ویدیو: {safe_title}"]
        lines.append("مرحله: انتشار در روبینو با موفقیت تأیید شد.")
        if final:
            rubino_url = final.get("rubino_url")
            if isinstance(rubino_url, str) and rubino_url.startswith("https://") and len(rubino_url) < 1500:
                lines.append(f"لینک روبینو: {escape(rubino_url)}")
            if final.get("quality"):
                lines.append(f"کیفیت: {escape(str(final['quality']))}p")
            if final.get("publish_mode"):
                mode = "استوری" if final.get("publish_mode") == "story" else "پست"
                lines.append(f"نوع انتشار: {mode}")
    elif current_stage == "failed":
        lines = ["❌ <b>ناموفق</b>", f"ویدیو: {safe_title}"]
        stopped_at = _last_completed_stage(stages)
        lines.append(f"بخش: {escape(_STAGE_LABELS.get(stopped_at, 'آماده‌سازی/انتشار'))}")
        if detail:
            lines.append(f"علت: {escape(str(detail)[:500])}")
    elif current_stage == "duplicate":
        lines = ["⏭️ <b>تکراری؛ دوباره منتشر نشد</b>", f"ویدیو: {safe_title}"]
        if detail:
            lines.append(escape(str(detail)[:350]))
    else:
        if current_stage == "queued":
            lines = ["⏳ <b>در صف انتظار</b>", f"ویدیو: {safe_title}"]
        elif current_stage == "unknown":
            lines = ["⚠️ <b>نتیجه انتشار هنوز تأیید نشده</b>", f"ویدیو: {safe_title}"]
        else:
            lines = ["🔄 <b>در حال انجام</b>", f"ویدیو: {safe_title}"]
        display_stage = "rubino_verify" if current_stage == "unknown" else current_stage
        label = _STAGE_LABELS.get(display_stage, "در حال پردازش")
        safe_percent = max(0, min(100, int(percent)))
        if current_stage == "queued":
            lines.append(f"مرحله: {escape(label)}")
        else:
            lines.append(f"مرحله: {escape(label)} — {safe_percent}%")
            lines.append(f"<code>{_bar(safe_percent)}</code>")
        if current_stage == "unknown" and not detail:
            detail = "در حال بررسی نتیجه روبینو؛ برای جلوگیری از انتشار تکراری، ارسال مجدد متوقف است."
        if detail:
            lines.append(escape(str(detail)[:450]))

    if next_title and current_stage not in {"complete", "failed", "duplicate"}:
        lines.extend(["", f"ویدیوی بعدی در صف: {escape(str(next_title)[:180])}"])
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
    next_title: str = "",
) -> None:
    """Create one bubble per video and edit it while that video moves forward."""
    job_id = str(job_id or "").strip()
    if not job_id:
        return
    stage = stage if stage in _STAGE_LABELS else "retry"
    percent = max(0, min(100, int(percent)))
    next_title = str(next_title or "").strip()

    async with _lock(job_id):
        current = _MESSAGES.get(job_id)
        now = time.monotonic()
        if current:
            same_stage = current.get("stage") == stage
            percent_gap = abs(percent - int(current.get("percent") or 0))
            elapsed = now - float(current.get("updated_at") or 0)
            attempt_changed = attempt is not None and int(attempt) != int(current.get("attempt") or 0)
            next_changed = next_title != str(current.get("next_title") or "")
            if not force and not attempt_changed and not next_changed and same_stage and percent_gap < 3 and elapsed < 4:
                return

        if not current and os.getenv("RUBINO_PROGRESS_BUBBLES", "0") != "1":
            return  # progress bubbles are off by default (only new videos/errors are reported)
        if current:
            chat_id = int(current["chat_id"])
        else:
            from src.log_router import group_id as _log_group_id
            chat_id = _log_group_id() or await asyncio.to_thread(_owner_id)
        if not chat_id:
            LOG.warning("Progress pending but Telegram owner chat is not known yet (job=%s)", job_id)
            return

        stages = dict(current.get("stages") or {}) if current else {}
        previous_attempt = int(current.get("attempt") or 0) if current else 0
        if attempt is not None and previous_attempt and int(attempt) > previous_attempt:
            for retry_stage in ("runflare_download", "rubino_preflight", "rubino_upload", "rubino_verify", "complete"):
                stages.pop(retry_stage, None)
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
            next_title=next_title,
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
                    "stages": stages, "title": title,
                    "attempt": attempt or previous_attempt, "next_title": next_title,
                }
                return
            except Exception as exc:
                if "message is not modified" in str(exc).casefold():
                    _MESSAGES[job_id].update({
                        "stage": stage, "percent": percent, "updated_at": now,
                        "stages": stages, "attempt": attempt or previous_attempt,
                        "next_title": next_title,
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
                "next_title": next_title,
            }
        except Exception:
            LOG.exception("Could not send progress bubble for job %s", job_id)


def _next_queued_title(jobs: list[dict[str, Any]], current_job_id: str) -> str:
    """Return the next queued/ready title after the current job, if present."""
    eligible = {"queued", "ready"}
    current_index = next(
        (i for i, item in enumerate(jobs) if str(item.get("id") or "") == current_job_id),
        None,
    )
    start = (current_index + 1) if current_index is not None else 0
    candidates = jobs[start:] + (jobs[:start] if current_index is not None else [])
    for item in candidates:
        if not isinstance(item, dict) or str(item.get("id") or "") == current_job_id:
            continue
        if str(item.get("status") or "") in eligible:
            title = str(item.get("title") or item.get("youtube_id") or "").strip()
            if title:
                return title
    return ""


async def rubino_status_loop(bot: Any) -> None:
    """Convert Runflare events into concise, one-bubble-per-video updates."""
    from src import rubino_control as control

    cursor = {"last_event_id": ""}
    initialized = False
    while True:
        try:
            status = await asyncio.to_thread(control._read_remote_status)
            events = [x for x in status.get("events", []) if isinstance(x, dict) and x.get("id")]
            ids = [str(x.get("id")) for x in events]
            last_id = str(cursor.get("last_event_id") or "")

            if not initialized:
                # Restore the latest event for still-relevant jobs after a runner restart.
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
                pending = events[-30:]
            else:
                pending = []

            try:
                local_control = await asyncio.to_thread(control.load_control)
            except Exception:
                LOG.debug("Could not read local queue for next-video display", exc_info=True)
                local_control = {"jobs": []}
            jobs = [item for item in (local_control.get("jobs") or []) if isinstance(item, dict)]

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
                elif kind != "progress":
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
                    attempt=latest_attempt or None,
                    next_title=_next_queued_title(jobs, job_id),
                )

            for job_id, event in final_events.items():
                if progress_positions.get(job_id, -1) >= final_positions.get(job_id, -1):
                    continue
                kind = str(event.get("type") or "")
                title = str(event.get("title") or "ویدیوی روبینو")
                if kind == "uploaded":
                    await update_job_progress(
                        bot, job_id, title, "complete", 100,
                        "انتشار با موفقیت در صفحه روبینو تأیید شد.",
                        final=event, force=True,
                    )
                elif kind == "uncertain":
                    await update_job_progress(
                        bot, job_id, title, "unknown", 0,
                        "در حال بررسی نتیجه انتشار؛ برای جلوگیری از انتشار تکراری، ارسال دوباره متوقف است.",
                        final=event, force=True,
                        next_title=_next_queued_title(jobs, job_id),
                    )
                elif kind == "error":
                    await update_job_progress(
                        bot, job_id, title, "failed", 100,
                        str(event.get("message") or event.get("error_detail") or event.get("error") or "عملیات انتشار ناموفق شد."),
                        final=event, force=True,
                    )
                elif kind == "warning":
                    await update_job_progress(
                        bot, job_id, title, "retry", 0,
                        str(event.get("message") or "در حال تلاش دوباره پس از خطای موقت."),
                        final=event, force=True,
                        next_title=_next_queued_title(jobs, job_id),
                    )
                elif kind == "duplicate":
                    await update_job_progress(
                        bot, job_id, title, "duplicate", 100,
                        str(event.get("message") or "عنوان یا ویدیوی مشابه قبلاً در صفحه منتشر شده است."),
                        final=event, force=True,
                    )

            # Show queued/ready titles without creating a noisy message for every item.
            waiting_jobs = [
                item for item in jobs
                if str(item.get("status") or "") in {"queued", "ready"} and item.get("id")
            ]
            for job in waiting_jobs[:3]:
                job_id = str(job.get("id"))
                if job_id not in _MESSAGES:
                    stage = "queued" if str(job.get("status")) == "queued" else "github_ready"
                    await update_job_progress(
                        bot, job_id, str(job.get("title") or job.get("youtube_id") or "ویدیوی یوتیوب"),
                        stage, 0,
                        "در صف؛ پس از پایان ویدیوی قبلی به‌ترتیب انجام می‌شود.",
                        next_title=_next_queued_title(jobs, job_id),
                    )

            digest_events = [x for x in digest_events if not x.get("job_id")]
            if digest_events:
                _digest_text = control._format_status_batch(digest_events, max_items=3)
                # Only problems are reported (new videos are announced elsewhere); quota pauses etc. stay silent.
                if "❌" in _digest_text or "⚠️" in _digest_text:
                    from src.log_router import group_id as _log_group_id
                    owner_id = await asyncio.to_thread(_owner_id)
                    if owner_id:
                        await bot.send_message(
                            owner_id,
                            "#خطا\n" + _digest_text,
                            disable_web_page_preview=True,
                            parse_mode="HTML",
                        )
                        _gid = _log_group_id()
                        if _gid:
                            try:
                                await bot.send_message(_gid, "#خطا\n" + _digest_text, disable_web_page_preview=True, parse_mode="HTML")
                            except Exception:
                                pass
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
