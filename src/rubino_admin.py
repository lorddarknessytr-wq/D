"""Owner-only Telegram recovery commands for the GitHub/Runflare Rubino queue.

YouTube preparation stays in GitHub Actions. These commands only inspect or
repair control metadata; they never download or publish media on Telegram.
"""
from __future__ import annotations

import asyncio
import html
import uuid
from datetime import datetime, timezone

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from src.owner import is_owner_user
import src.rubino_control as control
from src.rubino_admin_utils import channel_identifiers, youtube_video_id

router = Router(name="rubino-admin-recovery")


def _is_owner_private(message: Message) -> bool:
    return bool(
        message.chat
        and message.chat.type == "private"
        and message.from_user
        and is_owner_user(message.from_user)
    )


def _channel_rows(saved: dict) -> list[tuple[dict, dict]]:
    rows = []
    for account in saved.get("accounts", []) or []:
        if not isinstance(account, dict):
            continue
        for channel in account.get("channels", []) or []:
            if isinstance(channel, dict):
                rows.append((account, channel))
    return rows


@router.message(Command("rubino_queue"))
async def rubino_queue(message: Message) -> None:
    if not _is_owner_private(message):
        return
    saved = control.load_control()
    counts: dict[str, int] = {}
    for job in saved.get("jobs", []) or []:
        if isinstance(job, dict):
            status = str(job.get("status") or "unknown")
            counts[status] = counts.get(status, 0) + 1
    order = ("queued", "preparing", "ready", "publishing", "published", "unknown", "failed")
    lines = ["<b>وضعیت صف روبینو</b>"]
    for status in order:
        lines.append(f"• {status}: <b>{counts.get(status, 0)}</b>")
    lines.append(f"• مجموع: <b>{sum(counts.values())}</b>")
    lines.append("\nبرای جزئیات: <code>/rubino_jobs</code>")
    await message.answer("\n".join(lines))


@router.message(Command("rubino_jobs"))
async def rubino_jobs(message: Message) -> None:
    if not _is_owner_private(message):
        return
    saved = control.load_control()
    jobs = [item for item in (saved.get("jobs") or []) if isinstance(item, dict)]
    if not jobs:
        await message.answer("هیچ درخواست روبینویی ثبت نشده است.")
        return
    lines = ["<b>آخرین درخواست‌های روبینو</b>"]
    for job in jobs[-15:][::-1]:
        job_id = str(job.get("id") or "-")
        title = html.escape(str(job.get("title") or job.get("youtube_id") or job.get("youtube_url") or "بدون عنوان"))
        status = html.escape(str(job.get("status") or "نامشخص"))
        lines.append(f"• <code>{html.escape(job_id)}</code> | <b>{status}</b> | {title[:90]}")
    lines.append("\nبرای بازیابی Job نامشخص، ابتدا صفحه روبینو را بررسی کن؛ سپس /rubino_retry را با تأیید دستی بفرست.")
    lines.append("پاک‌کردن سابقهٔ انتشارهای تأییدشده: <code>/rubino_clear_uploaded CONFIRM</code>")
    await message.answer("\n".join(lines))


@router.message(Command("rubino_channels"))
async def rubino_channels(message: Message) -> None:
    if not _is_owner_private(message):
        return
    saved = control.load_control()
    rows = _channel_rows(saved)
    if not rows:
        await message.answer("هیچ کانال یوتیوبی به حساب‌های روبینو متصل نیست.")
        return
    lines = ["<b>کانال‌های متصل به روبینو</b>"]
    for account, channel in rows:
        channel_id = str(channel.get("channel_id") or channel.get("reference") or channel.get("id") or "-")
        local_id = str(channel.get("id") or "-")
        handle = html.escape(str(channel.get("handle") or channel.get("channel_slug") or channel.get("title") or "-"))
        seed = html.escape(str(channel.get("seed_video_id") or "تنظیم نشده"))
        enabled = "فعال" if channel.get("enabled", True) else "غیرفعال"
        account_name = html.escape(str(account.get("username") or account.get("name") or account.get("id") or "روبینو"))
        lines.append(
            f"• <b>{handle}</b> ({enabled})\n"
            f"حساب: {account_name}\n"
            f"شناسه کانال: <code>{html.escape(channel_id)}</code>\n"
            f"شناسه داخلی: <code>{html.escape(local_id)}</code>\n"
            f"ویدیوی شروع: <code>{seed}</code>"
        )
    lines.append("\nتغییر ویدیوی شروع: <code>/rubino_seed CHANNEL_ID YOUTUBE_URL</code>")
    await message.answer("\n\n".join(lines))


@router.message(Command("rubino_seed"))
async def rubino_seed(message: Message) -> None:
    if not _is_owner_private(message):
        return
    parts = (message.text or "").strip().split(maxsplit=2)
    if len(parts) != 3:
        await message.answer(
            "فرمت صحیح:\n<code>/rubino_seed CHANNEL_ID https://www.youtube.com/watch?v=VIDEO_ID</code>\n\n"
            "شناسه کانال را از /rubino_channels بردار. لینک ارسالی فقط مرز شروع است؛ خود آن ویدیو منتشر نمی‌شود و فقط ویدیوهای بعد از آن بررسی و صف‌بندی می‌شوند."
        )
        return
    channel_key, youtube_url = parts[1], parts[2]
    video_id = youtube_video_id(youtube_url)
    if not video_id:
        await message.answer("لینک یوتیوب معتبر نیست؛ لینک watch، youtu.be، shorts یا live بفرست.")
        return

    async with control._CONTROL_LOCK:
        saved = control.load_control()
        matches = [
            (account, channel) for account, channel in _channel_rows(saved)
            if channel_key in channel_identifiers(channel)
        ]
        if len(matches) != 1:
            await message.answer(
                "شناسه کانال پیدا نشد یا یکتا نیست. /rubino_channels را بفرست و شناسهٔ کامل کانال را استفاده کن."
            )
            return
        _account, channel = matches[0]
        previous = str(channel.get("seed_video_id") or "")
        channel["seed_video_id"] = video_id
        channel.pop("warned_seed_missing", None)
        ok, detail = await asyncio.to_thread(
            control.save_control,
            saved,
            "تغییر ویدیوی شروع پایش کانال روبینو از پنل مالک",
        )
    await message.answer(
        ("✅" if ok else "⚠️")
        + f" ویدیوی شروع کانال ثبت شد.\nقبلی: <code>{html.escape(previous or '-')}</code>\nجدید: <code>{html.escape(video_id)}</code>\n"
        + ("GitHub این تنظیم را ذخیره کرد؛ Actions فقط ویدیوهای بعد از این مرز را بررسی می‌کند."
           if ok else f"ذخیره GitHub ناموفق بود: {html.escape(str(detail)[:500])}")
    )


@router.message(Command("rubino_retry"))
async def rubino_retry(message: Message) -> None:
    if not _is_owner_private(message):
        return
    parts = (message.text or "").strip().split(maxsplit=2)
    if len(parts) != 3 or parts[2] != "CONFIRM_NOT_PUBLISHED":
        await message.answer(
            "این فرمان فقط پس از بررسی دستی صفحه روبینو مجاز است. اگر پست واقعاً منتشر نشده، بنویس:\n"
            "<code>/rubino_retry JOB_ID CONFIRM_NOT_PUBLISHED</code>\n\n"
            "برای جلوگیری از ارسال تکراری، این تأیید دستی اجباری است."
        )
        return
    job_id = parts[1].strip()
    async with control._CONTROL_LOCK:
        saved = control.load_control()
        job = next(
            (item for item in saved.get("jobs", []) if isinstance(item, dict) and str(item.get("id")) == job_id),
            None,
        )
        if job is None:
            await message.answer("شناسه Job پیدا نشد.")
            return
        if str(job.get("status") or "") != "unknown":
            await message.answer(f"این Job در وضعیت {html.escape(str(job.get('status')))} است؛ فقط Job با وضعیت unknown قابل بازیابی دستی است.")
            return
        has_file = bool(job.get("file_url") or job.get("raw_url") or job.get("github_raw_url"))
        try:
            size_bytes = int(job.get("size_bytes") or 0)
        except (TypeError, ValueError):
            size_bytes = 0
        has_integrity = bool(job.get("sha256") and size_bytes > 0)
        if not (has_file and has_integrity):
            await message.answer("این Job فایل آماده و اطلاعات SHA256/حجم کامل ندارد؛ باید در GitHub دوباره آماده‌سازی شود.")
            return
        job["status"] = "ready"
        job.pop("prepare_error", None)
        action_id = uuid.uuid4().hex
        action = {
            "id": action_id,
            "action": "retry_not_published",
            "job_id": job_id,
            "confirmation": "owner_checked_not_published",
            "issued_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        saved.setdefault("recovery_actions", []).append(action)
        saved["recovery_actions"] = saved["recovery_actions"][-50:]
        ok, detail = await asyncio.to_thread(
            control.save_control,
            saved,
            "بازیابی تأییدشده درخواست نامشخص روبینو توسط مالک",
        )
        if not ok:
            job["status"] = "unknown"
            saved["recovery_actions"] = [x for x in saved.get("recovery_actions", []) if x.get("id") != action_id]
    if not ok:
        await message.answer(f"ذخیره فرمان بازیابی در GitHub ناموفق بود؛ وضعیت Job به unknown برگردانده شد.\n{html.escape(str(detail)[:500])}")
        return
    await message.answer(
        "✅ فرمان بازیابی در GitHub ثبت شد. Runflare وضعیت محلی unknown را فقط برای همین Job پاک می‌کند و فایل آماده را دوباره دریافت می‌کند.\n"
        "شناسه: <code>" + html.escape(job_id) + "</code>"
    )

@router.message(Command("rubino_clear_uploaded"))
async def rubino_clear_uploaded(message: Message) -> None:
    """Clear only confirmed-published history; keep uncertain/active locks."""
    if not _is_owner_private(message):
        return
    parts = (message.text or "").strip().split()
    if len(parts) != 2 or parts[1] != "CONFIRM":
        await message.answer(
            "⚠️ این فرمان فقط سابقهٔ ویدیوهای منتشرشده را پاک می‌کند؛ پست‌های روبینو و فایل‌های آرشیو حذف نمی‌شوند.\n"
            "رزروهای نامشخص/درحال‌انتشار برای جلوگیری از انتشار تکراری حفظ می‌شوند.\n\n"
            "برای تأیید بنویس:\n<code>/rubino_clear_uploaded CONFIRM</code>"
        )
        return

    action_id = uuid.uuid4().hex
    async with control._CONTROL_LOCK:
        saved = control.load_control()
        jobs = [item for item in (saved.get("jobs") or []) if isinstance(item, dict)]
        published_jobs = [item for item in jobs if str(item.get("status") or "").casefold() == "published"]
        saved["jobs"] = [item for item in jobs if str(item.get("status") or "").casefold() != "published"]
        action = {
            "id": action_id,
            "action": "clear_uploaded_history",
            "confirmation": "owner_confirmed_clear_uploaded_history",
            "issued_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "requested_by": str(message.from_user.id if message.from_user else "owner"),
        }
        actions = [item for item in (saved.get("recovery_actions") or []) if isinstance(item, dict)]
        actions.append(action)
        saved["recovery_actions"] = actions[-50:]
        ok, detail = await asyncio.to_thread(
            control.save_control,
            saved,
            "درخواست پاک‌سازی سابقه ویدیوهای منتشرشده روبینو توسط مالک",
        )

    if not ok:
        await message.answer(
            "❌ درخواست پاک‌سازی در GitHub ذخیره نشد؛ هیچ سابقه‌ای از Runflare پاک نشده است.\n"
            + html.escape(str(detail)[:600])
        )
        return
    await message.answer(
        "✅ درخواست پاک‌سازی ثبت شد. Runflare در چرخهٔ بعدی سابقهٔ ویدیوهای تأییدشده را از حافظهٔ پایدار پاک می‌کند.\n"
        f"تعداد Jobهای published حذف‌شده از control.json: <b>{len(published_jobs)}</b>\n"
        "Jobهای درحال‌اجرا و وضعیت‌های نامشخص دست‌نخورده می‌مانند. این فرمان پست‌های روبینو یا فایل‌های ویدیویی آرشیو را حذف نمی‌کند."
    )
