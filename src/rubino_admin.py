"""Owner-only Telegram recovery commands for the GitHub/Runflare Rubino queue.

YouTube preparation stays in GitHub Actions. These commands only inspect or
repair control metadata; they never download or publish media on Telegram.
"""
from __future__ import annotations

import asyncio
import html
import uuid
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from src.owner import is_owner_user
import src.rubino_control as control
from src.rubino_admin_utils import channel_identifiers, youtube_video_id
from src.callbacks import answer_callback_once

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



@router.message(Command("check"))
async def check_youtube_channel(message: Message) -> None:
    """Return the N newest public videos for a YouTube channel handle/URL."""
    if not _is_owner_private(message):
        return
    parts = (message.text or "").strip().split()
    if len(parts) != 3:
        await message.answer(
            "فرمت صحیح:\n<code>/check @barbariio 10</code>\n"
            "عدد بین ۱ تا ۵۰ باشد. این دستور فقط عنوان و لینک ویدیوهای جدید کانال را گزارش می‌کند."
        )
        return
    reference = parts[1].strip()
    try:
        count = int(parts[2])
    except (TypeError, ValueError):
        count = 0
    if not 1 <= count <= 50:
        await message.answer("تعداد باید عددی بین ۱ تا ۵۰ باشد.")
        return

    await message.answer(f"🔎 در حال دریافت {count} ویدیوی جدید کانال {html.escape(reference)} از یوتیوب…")

    def fetch_latest() -> list[dict]:
        from src.rubino_pipeline import (
            _channel_entries_order,
            _channel_rss_entries,
            _entry_precise_upload_epoch,
            _raw_channel_entries,
        )

        channel = {"reference": reference, "handle": reference}
        try:
            rss_items = _channel_rss_entries(channel, 50)
        except Exception:
            rss_items = []
        if len(rss_items) >= count:
            return rss_items[:count]

        playlist_items = _raw_channel_entries(channel)
        direction = _channel_entries_order(playlist_items, rss_items)
        if direction == "newest_first":
            playlist_newest = list(playlist_items)
        elif direction == "oldest_first":
            playlist_newest = list(reversed(playlist_items))
        else:
            timed = [
                (item, _entry_precise_upload_epoch(item))
                for item in playlist_items if isinstance(item, dict)
            ]
            timed = [(item, epoch) for item, epoch in timed if epoch is not None]
            if not timed:
                # RSS is the only source with a documented newest-first order.
                return rss_items[:count]
            timed.sort(key=lambda pair: pair[1], reverse=True)
            playlist_newest = [item for item, _epoch in timed]

        # RSS can contain uploads newer than the playlist snapshot. Merge it
        # first, then fill from the proven newest-first uploads playlist.
        result: list[dict] = []
        seen: set[str] = set()
        for item in [*rss_items, *playlist_newest]:
            video_id = str(item.get("id") or "").strip()
            if not video_id or video_id in seen:
                continue
            seen.add(video_id)
            result.append(item)
            if len(result) >= count:
                break
        return result

    try:
        entries = await asyncio.to_thread(fetch_latest)
    except Exception as exc:
        await message.answer(
            "❌ دریافت فهرست کانال از یوتیوب ناموفق بود.\n"
            + html.escape(f"{type(exc).__name__}: {exc}"[:900])
        )
        return
    if not entries:
        await message.answer("برای این کانال ویدیوی عمومی قابل‌دسترسی پیدا نشد.")
        return

    lines = [f"<b>آخرین {len(entries)} ویدیوی {html.escape(reference)}</b>"]
    for index, item in enumerate(entries, 1):
        video_id = str(item.get("id") or "").strip()
        title = html.escape(str(item.get("title") or video_id or "بدون عنوان"))
        url = f"https://www.youtube.com/watch?v={video_id}"
        lines.append(f"{index}. <a href=\"{url}\">{title}</a>")
    text = "\n".join(lines)
    # Keep within Telegram's message limit without dropping a title/link pair.
    chunks: list[str] = []
    current = lines[0]
    for line in lines[1:]:
        if len(current) + len(line) + 1 > 3800:
            chunks.append(current)
            current = line
        else:
            current += "\n" + line
    if current:
        chunks.append(current)
    for chunk in chunks:
        await message.answer(chunk, disable_web_page_preview=True)


@router.message(Command("TLPhelp"))
@router.message(Command("tlphelp"))
async def tlp_help_owner(message: Message) -> None:
    """Owner help for the YouTube-to-Runflare queue and existing bot controls."""
    if not _is_owner_private(message):
        return
    from src.help_text import OWNER_HELP
    text = OWNER_HELP
    await message.answer(text, disable_web_page_preview=True)


@router.callback_query(F.data == "rb:resume")
async def resume_queue_and_rescan(callback: CallbackQuery) -> None:
    """Resume Runflare and force a fresh seed-based YouTube scan."""
    if not control._callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    token = uuid.uuid4().hex
    async with control._CONTROL_LOCK:
        saved = control.load_control()
        saved["resume_token"] = token
        saved["channel_rescan_token"] = token
        ok, detail = await asyncio.to_thread(
            control.save_control,
            saved,
            "ادامه صف روبینو و درخواست اسکن مجدد کانال‌های یوتیوب",
        )
    await answer_callback_once(
        callback,
        "ادامه صف و اسکن مجدد ثبت شد" if ok else "ذخیره فرمان ناموفق بود",
        show_alert=not ok,
    )
    if callback.message:
        try:
            await callback.message.edit_text(
                ("✅ Runflare برای ادامه صف علامت‌گذاری شد و GitHub اسکن دوباره را از لینک شروع انجام می‌دهد.\n"
                 if ok else "❌ ثبت فرمان ادامه و اسکن مجدد ناموفق بود.\n")
                + html.escape(str(detail)[:500])
            )
        except Exception:
            await callback.message.answer(
                ("✅ ادامه صف و اسکن مجدد درخواست شد.\n" if ok else "❌ درخواست ذخیره نشد.\n")
                + html.escape(str(detail)[:500])
            )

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
            "شناسه کانال را از /rubino_channels بردار. این لینک فقط مرز شروع است؛ خود ویدیو وارد صف نمی‌شود."
        )
        return
    channel_key, youtube_url = parts[1], parts[2]
    video_id = youtube_video_id(youtube_url)
    if not video_id:
        await message.answer("لینک یوتیوب معتبر نیست؛ لینک watch، youtu.be، shorts یا live بفرست.")
        return

    # Resolve the exact publication timestamp once when the owner changes the
    # seed. No YouTube Data API key is used; this is the existing yt-dlp path.
    seed_epoch = None
    metadata_warning = ""
    try:
        from src.downloader import extract_video_info
        from src.rubino_pipeline import _entry_precise_upload_epoch
        info = await asyncio.to_thread(extract_video_info, youtube_url)
        resolved_id = str((info or {}).get("id") or "").strip()
        if resolved_id and resolved_id != video_id:
            raise RuntimeError("شناسه ویدیوی برگشتی با لینک ارسالی یکسان نیست.")
        seed_epoch = _entry_precise_upload_epoch(info if isinstance(info, dict) else {})
        if seed_epoch is None:
            metadata_warning = "\nزمان دقیق ویدیو از یوتیوب دریافت نشد؛ GitHub در اولین اسکن دوباره تلاش می‌کند."
    except Exception as exc:
        metadata_warning = f"\nدریافت زمان دقیق فعلاً ناموفق بود؛ GitHub هنگام اسکن دوباره تلاش می‌کند: {type(exc).__name__}: {exc}"[:500]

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
        if seed_epoch is not None:
            channel["seed_upload_timestamp"] = int(seed_epoch)
            channel["seed_upload_timestamp_video_id"] = video_id
        else:
            channel.pop("seed_upload_timestamp", None)
            channel.pop("seed_upload_timestamp_video_id", None)
        channel["seed_changed_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        channel.pop("warned_seed_missing", None)
        # This token asks GitHub to re-check everything after the newly selected
        # seed, while Runflare receives the resume command in the same commit.
        token = uuid.uuid4().hex
        saved["channel_rescan_token"] = token
        saved["resume_token"] = token
        ok, detail = await asyncio.to_thread(
            control.save_control,
            saved,
            "تغییر لینک مرز شروع و درخواست اسکن مجدد کانال روبینو",
        )
    await message.answer(
        ("✅" if ok else "⚠️")
        + f" نقطه شروع کانال ثبت شد.\nقبلی: <code>{html.escape(previous or '-')}</code>\n"
        + f"جدید: <code>{html.escape(video_id)}</code>\n"
        + ("زمان دقیق ویدیو نیز ذخیره شد.\n" if seed_epoch is not None else "")
        + ("درخواست اسکن کامل از این مرز و ادامه صف ثبت شد." if ok else f"ذخیره GitHub ناموفق بود: {html.escape(str(detail)[:500])}")
        + html.escape(metadata_warning)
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


@router.message(Command("rubino_reset"))
async def rubino_reset(message: Message) -> None:
    """Delete ALL jobs and cached data of one Rubino page (account). Channels/settings stay."""
    if not _is_owner_private(message):
        return
    import re as _re
    import shutil as _shutil
    parts = (message.text or "").strip().split()
    saved_preview = control.load_control()
    names = ", ".join(str(a.get("username") or a.get("slug")) for a in saved_preview.get("accounts", []) if isinstance(a, dict))
    if len(parts) != 3 or parts[2] != "CONFIRM":
        await message.answer(
            "⚠️ این فرمان همه Jobها و کش اطلاعاتی یک صفحه روبینو را حذف می‌کند (تنظیمات و کانال‌ها می‌مانند؛ پست‌های روبینو حذف نمی‌شوند).\n\n"
            "<code>/rubino_reset @username CONFIRM</code>\n"
            f"صفحه‌ها: {html.escape(names or '-')}"
        )
        return
    target = parts[1].strip().lstrip("@").casefold()
    removed_files = 0
    async with control._CONTROL_LOCK:
        saved = control.load_control()
        account = next((a for a in saved.get("accounts", []) if isinstance(a, dict)
                        and target in {str(a.get("username") or "").lstrip("@").casefold(),
                                       str(a.get("slug") or "").casefold(), str(a.get("id") or "").casefold()}), None)
        if not account:
            await message.answer("❌ صفحه روبینو پیدا نشد.\nصفحه‌ها: " + html.escape(names or "-"))
            return
        account_id = str(account.get("id") or "")
        jobs = [j for j in (saved.get("jobs") or []) if isinstance(j, dict)]
        removed_ids = {str(j.get("id")) for j in jobs if str(j.get("account_id") or "") == account_id}
        saved["jobs"] = [j for j in jobs if str(j.get("id")) not in removed_ids]
        actions = [x for x in (saved.get("recovery_actions") or []) if isinstance(x, dict) and str(x.get("job_id") or "") not in removed_ids]
        actions.append({
            "id": uuid.uuid4().hex,
            "action": "clear_uploaded_history",
            "confirmation": "owner_confirmed_clear_uploaded_history",
            "issued_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "requested_by": str(message.from_user.id if message.from_user else "owner"),
        })
        saved["recovery_actions"] = actions[-50:]
        paths = ["rubino/control.json"]
        root = control.RUBINO_DIR.parent
        for channel in account.get("channels") or []:
            slug = str((channel or {}).get("slug") or "")
            if not _re.fullmatch(r"[A-Za-z0-9_.-]+", slug):
                continue
            for target_path in (root / "rubino" / slug, root / "downloads" / "rubino" / slug):
                if target_path.exists():
                    _shutil.rmtree(target_path, ignore_errors=True)
                    removed_files += 1
                    paths.append(str(target_path.relative_to(root)))
        ok, detail = await asyncio.to_thread(control.save_control, saved, "پاک‌سازی کامل Jobها و کش یک صفحه روبینو توسط مالک")
        if ok and len(paths) > 1:
            await asyncio.to_thread(control.commit_current_repo, paths[1:], "حذف کش و آرشیو کانال‌های یک صفحه روبینو")
    await message.answer(
        ("✅ " if ok else "❌ ") + f"Jobهای حذف‌شده: <b>{len(removed_ids)}</b> | پوشه‌های کش حذف‌شده: <b>{removed_files}</b>\n"
        + html.escape(str(detail)[:300])
    )


@router.message(Command("rubino_window"))
async def rubino_window(message: Message) -> None:
    """Set the upload quota of one Rubino page: /rubino_window @username <max videos> <hours>."""
    if not _is_owner_private(message):
        return
    parts = (message.text or "").strip().split()
    saved_preview = control.load_control()
    lines = []
    for a in saved_preview.get("accounts", []):
        if isinstance(a, dict):
            st = a.get("settings") or {}
            lines.append(f"{a.get('username') or a.get('slug')}: {st.get('window_limit') or 12} ویدیو / {st.get('window_hours') or 12} ساعت")
    if len(parts) != 4 or not parts[2].isdigit() or not parts[3].isdigit():
        await message.answer(
            "تنظیم سقف انتشار هر صفحه:\n<code>/rubino_window @username 12 12</code>\n"
            "(حداکثر ویدیو ۱ تا ۵۰، بازه ۱ تا ۲۴ ساعت)\n\nوضعیت فعلی:\n" + html.escape("\n".join(lines) or "-")
        )
        return
    limit, hours = max(1, min(50, int(parts[2]))), max(1, min(24, int(parts[3])))
    target = parts[1].strip().lstrip("@").casefold()
    async with control._CONTROL_LOCK:
        saved = control.load_control()
        account = next((a for a in saved.get("accounts", []) if isinstance(a, dict)
                        and target in {str(a.get("username") or "").lstrip("@").casefold(),
                                       str(a.get("slug") or "").casefold(), str(a.get("id") or "").casefold()}), None)
        if not account:
            await message.answer("❌ صفحه روبینو پیدا نشد.")
            return
        account.setdefault("settings", {}).update({"window_limit": limit, "window_hours": hours})
        ok, detail = await asyncio.to_thread(control.save_control, saved, "تغییر سقف انتشار صفحه روبینو")
    await message.answer(
        ("✅ " if ok else "❌ ") + f"سقف {html.escape(str(account.get('username') or target))}: <b>{limit}</b> ویدیو در هر <b>{hours}</b> ساعت\n"
        + html.escape(str(detail)[:300])
    )


_CHANNEL_MODES = {"video": "video", "ویدیو": "video", "link": "link", "لینک": "link",
                  "reply": "reply", "ریپلای": "reply", "post": "post", "پست": "post", "share": "post", "اشتراک": "post", "off": "off", "خاموش": "off"}


@router.message(Command("rubino_channel"))
async def rubino_channel(message: Message) -> None:
    """Self-bot posting to the main Rubika channel after each confirmed Rubino publish."""
    if not _is_owner_private(message):
        return
    parts = (message.text or "").strip().split(maxsplit=3)
    if len(parts) < 2:
        await message.answer("نمونه: <code>/rubino_channel @username mode video</code>\nراهنما: /TLPhelp")
        return
    target = parts[1].strip().lstrip("@").casefold()
    async with control._CONTROL_LOCK:
        saved = control.load_control()
        account = next((a for a in saved.get("accounts", []) if isinstance(a, dict)
                        and target in {str(a.get("username") or "").lstrip("@").casefold(),
                                       str(a.get("slug") or "").casefold(), str(a.get("id") or "").casefold()}), None)
        if not account:
            await message.answer("❌ صفحه روبینو پیدا نشد.")
            return
        st = account.setdefault("settings", {})
        if len(parts) >= 4:
            sub, value = parts[2].strip().lower(), parts[3].strip()
            if sub == "mode" and value.lower() in _CHANNEL_MODES:
                st["channel_post_mode"] = _CHANNEL_MODES[value.lower()]
            elif sub == "target":
                st["channel_target"] = value.split()[0]
            elif sub == "caption":
                if value == "-":
                    st.pop("channel_caption", None)
                else:
                    st["channel_caption"] = value
            elif sub in {"caption_long", "captionlong"}:
                if value == "-":
                    st.pop("channel_caption_long", None)
                else:
                    st["channel_caption_long"] = value
            elif sub == "link":
                st["channel_link"] = value.split()[0]
            else:
                await message.answer("❌ زیرفرمان نامعتبر. گزینه‌ها: mode | target | caption | caption_long | link")
                return
            ok, detail = await asyncio.to_thread(control.save_control, saved, "تنظیم ارسال به کانال اصلی سلف‌بات")
        else:
            ok, detail = True, ""
    mode_fa = {"video": "ارسال ویدیو", "link": "ارسال متن لینک", "post": "اشتراک‌گذاری خود پست", "reply": "اشتراک پست + ریپلای", "off": "خاموش"}
    cur = st.get("channel_post_mode") or "off"
    await message.answer(
        ("✅ " if ok else "❌ ") + f"<b>{html.escape(str(account.get('username') or target))}</b>\n"
        f"حالت: <b>{mode_fa.get(cur, cur)}</b>\n"
        f"مقصد: <code>{html.escape(str(st.get('channel_target') or '-'))}</code>\n"
        f"لینک کانال: <code>{html.escape(str(st.get('channel_link') or '-'))}</code>\n"
        f"کپشن اختصاصی: {html.escape(str(st.get('channel_caption') or '-')[:200])}\n"
        f"کپشن ویدیوی بلند (بالای ۵ دقیقه): {html.escape(str(st.get('channel_caption_long') or '-')[:200])}\n"
        + html.escape(str(detail)[:200])
    )


@router.message(Command("rubino_status"))
async def rubino_status(message: Message) -> None:
    """Status of every Rubino page: what it is doing, linked YouTube channels, queue and last upload."""
    if not _is_owner_private(message):
        return
    data = control.load_control()
    accounts = [a for a in data.get("accounts", []) if isinstance(a, dict)]
    if not accounts:
        await message.answer("هنوز صفحهٔ روبینو ثبت نشده است.")
        return
    for account in accounts:
        await message.answer(control.build_account_status(data, account))
