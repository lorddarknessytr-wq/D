"""Owner-only commands for help, status, forced join, and YouTube channel watchers."""
import asyncio
import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo

import jdatetime
from aiogram import F, Router, html
from aiogram.filters import Command
from aiogram.types import Message

from src.owner import is_owner_user, remember_owner_chat_id
from src.db import Database
from src.repository import download_counts, load_bot_config, save_bot_config
from src.youtube_channels import poll_channels_once, resolve_channel

logger = logging.getLogger(__name__)
router = Router()
db = Database()


def _is_owner(message: Message) -> bool:
    return bool(message.from_user and message.chat.type == "private" and is_owner_user(message.from_user))


async def _remember_owner(message: Message) -> None:
    if message.chat.type == "private" and message.from_user and is_owner_user(message.from_user):
        await asyncio.to_thread(remember_owner_chat_id, message.chat.id)


def _persian_digits(value: str) -> str:
    return value.translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def _jalali_now() -> str:
    now = datetime.now(ZoneInfo("Asia/Tehran"))
    jalali = jdatetime.datetime.fromgregorian(datetime=now.replace(tzinfo=None))
    return _persian_digits(jalali.strftime("%Y/%m/%d - %H:%M"))


@router.message(F.text.regexp(r"^/(?:TLPhelp|tlphelp)(?:@[A-Za-z0-9_]+)?(?:\s|$)"))
async def tlp_help(message: Message) -> None:
    if not _is_owner(message):
        return
    await _remember_owner(message)
    text = (
        "<b>راهنمای اختصاصی مالک ربات TLP</b>\n\n"
        "<b>شروع و استفاده عمومی</b>\n"
        "/start — شروع ربات و ثبت کاربر\n"
        "ارسال لینک یوتیوب — نمایش تصویر، عنوان و فقط کیفیت‌های موجود\n"
        "راهنما — توضیح روش دانلود برای کاربران\n"
        "دریافت MP3 — انتخاب کیفیت 128 یا 320 کیلوبیت\n\n"
        "<b>مدیریت و آمار</b>\n"
        "/status — تعداد کاربران، کل ویدیوها (شامل آرشیو کانال‌ها)، فایل‌های صوتی و ساعت شمسی\n"
        "/TLPhelp — نمایش همین راهنما (فقط مالک)\n"
        "/sender — ساخت و ارسال پیام همگانی\n"
        "/cancel — لغو عملیات جاری ارسال همگانی\n\n"
        "<b>عضویت اجباری</b>\n"
        "/setjoin @Channel — فعال‌کردن عضویت اجباری در کانال عمومی\n"
        "/unsetjoin — غیرفعال‌کردن عضویت اجباری\n"
        "/joinstatus — نمایش کانال عضویت اجباری\n\n"
        "<b>دنبال‌کردن کانال‌های یوتیوب</b>\n"
        "/addchannel @Handle slug — افزودن کانال و انتخاب نام پوشه آرشیو\n"
        "نمونه: <code>/addchannel @Barbari barbari</code>\n"
        "/channels — نمایش کانال‌های ثبت‌شده\n"
        "/delchannel slug — حذف کانال از فهرست بررسی\n"
        "/checkchannels — بررسی فوری کانال‌ها\n\n"
        "پایش کانال‌ها هر ۱۰ دقیقه انجام می‌شود؛ فقط ویدیوهای جدید بعد از ثبت کانال آرشیو می‌شوند و تاریخچه قبلی دانلود نخواهد شد."
    )
    await message.answer(text)


@router.message(Command("status"))
async def status_command(message: Message) -> None:
    if not _is_owner(message):
        return
    await _remember_owner(message)
    videos, audios = download_counts()
    config = load_bot_config()
    videos += int(config.get("channel_archived_count", 0))
    await message.answer(
        "<b>وضعیت ربات TLP</b>\n\n"
        f"👥 تعداد کاربران خصوصی ثبت‌شده: <b>{db.count_users()}</b>\n"
        f"🎬 تعداد ویدیوهای دانلودشده: <b>{videos}</b>\n"
        f"🎵 تعداد فایل‌های صوتی دانلودشده: <b>{audios}</b>\n"
        f"📺 کانال‌های تحت‌نظر: <b>{len(config.get('channels', []))}</b>\n"
        f"🔒 عضویت اجباری: <b>{html.quote(config.get('forced_join_channel') or 'غیرفعال')}</b>\n\n"
        f"🕒 تاریخ و ساعت شمسی: <code>{_jalali_now()}</code>"
    )


@router.message(Command("setjoin"))
async def set_join(message: Message) -> None:
    if not _is_owner(message):
        return
    await _remember_owner(message)
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", parts[1].strip()):
        await message.answer("فرمت صحیح: <code>/setjoin @ChannelUsername</code>\nفقط کانال عمومی با نام کاربری قابل استفاده است.")
        return
    channel = parts[1].strip()
    try:
        chat = await message.bot.get_chat(channel)
        # A bot must be an administrator in the channel to reliably check membership.
        bot_member = await message.bot.get_chat_member(chat.id, message.bot.id)
        if getattr(bot_member, "status", None) not in {"creator", "administrator"}:
            await message.answer("ابتدا ربات را در کانال ادمین کن و سپس دوباره دستور را اجرا کن.")
            return
    except Exception as exc:
        await message.answer(
            "کانال پیدا نشد یا ربات دسترسی لازم را ندارد. ربات را ادمین کانال کن و مطمئن شو نام کاربری عمومی درست است.\n"
            f"جزئیات: {html.quote(str(exc)[:300])}"
        )
        return
    config = load_bot_config()
    config["forced_join_channel"] = channel
    ok, detail = await asyncio.to_thread(save_bot_config, config)
    await message.answer(
        f"عضویت اجباری روی {html.quote(channel)} فعال شد.\n"
        f"ذخیره تنظیمات در GitHub: {'موفق' if ok else 'ناموفق'}\n{html.quote(detail[:400])}"
    )


@router.message(Command("unsetjoin"))
async def unset_join(message: Message) -> None:
    if not _is_owner(message):
        return
    await _remember_owner(message)
    config = load_bot_config()
    config["forced_join_channel"] = None
    ok, detail = await asyncio.to_thread(save_bot_config, config)
    await message.answer(
        f"عضویت اجباری غیرفعال شد.\nذخیره در GitHub: {'موفق' if ok else 'ناموفق'}\n{html.quote(detail[:400])}"
    )


@router.message(Command("joinstatus"))
async def join_status(message: Message) -> None:
    if not _is_owner(message):
        return
    await _remember_owner(message)
    channel = load_bot_config().get("forced_join_channel")
    await message.answer(f"کانال عضویت اجباری: <b>{html.quote(channel or 'تنظیم نشده')}</b>")


@router.message(Command("addchannel"))
async def add_channel(message: Message) -> None:
    if not _is_owner(message):
        return
    await _remember_owner(message)
    import os
    if not os.getenv("ALL_FILE_TOKEN") or not os.getenv("ALL_FILE_REPO"):
        await message.answer("ابتدا Secretهای ALL_FILE_TOKEN و ALL_FILE_REPO را در GitHub تنظیم کن و اجرای ربات را دوباره شروع کن.")
        return
    parts = (message.text or "").split()
    if len(parts) not in {2, 3}:
        await message.answer("فرمت: <code>/addchannel @Handle slug</code>\nنمونه: <code>/addchannel @Barbari barbari</code>")
        return
    reference = parts[1]
    slug = parts[2].lower() if len(parts) == 3 else reference.lstrip("@").lower()
    if not re.fullmatch(r"[a-z0-9_-]{1,48}", slug):
        await message.answer("نام پوشه باید انگلیسی کوچک و شامل حروف، عدد، _ یا - باشد.")
        return
    await message.answer("در حال شناسایی کانال و ثبت آخرین ویدیوی فعلی به‌عنوان نقطه شروع…")
    try:
        resolved = await asyncio.to_thread(resolve_channel, reference)
        config = load_bot_config()
        if any(item.get("slug") == slug for item in config.get("channels", [])):
            await message.answer("این نام پوشه قبلاً ثبت شده است. ابتدا با /delchannel حذفش کن.")
            return
        handle = reference if reference.startswith("@") else reference
        config["channels"].append({
            "slug": slug,
            "handle": handle,
            "channel_id": resolved["channel_id"],
            "title": resolved["title"],
            "last_video_id": resolved["last_video_id"],
        })
        ok, detail = await asyncio.to_thread(save_bot_config, config)
        await message.answer(
            "✅ کانال ثبت شد.\n\n"
            f"نام پوشه در All-file: <code>{html.quote(slug)}</code>\n"
            f"کانال: {html.quote(handle)}\n"
            f"نام کانال: {html.quote(str(resolved['title']))}\n"
            "از این لحظه فقط ویدیوهای جدید بررسی می‌شوند؛ ویدیوی فعلی برای جلوگیری از دانلود تاریخچه، دانلود نخواهد شد.\n"
            f"ذخیره تنظیمات: {'موفق' if ok else 'ناموفق'}\n{html.quote(detail[:400])}"
        )
    except Exception as exc:
        logger.exception("Could not register YouTube channel")
        await message.answer(f"ثبت کانال ناموفق بود:\n{html.quote(str(exc)[:900])}")


@router.message(Command("channels"))
async def list_channels(message: Message) -> None:
    if not _is_owner(message):
        return
    await _remember_owner(message)
    channels = load_bot_config().get("channels", [])
    if not channels:
        await message.answer("هنوز کانال یوتیوبی برای بررسی ثبت نشده است.")
        return
    lines = ["<b>کانال‌های تحت‌نظر</b>"]
    for item in channels:
        lines.append(
            f"• {html.quote(item.get('handle', ''))} → پوشه <code>{html.quote(item.get('slug', ''))}</code>\n"
            f"  آخرین شناسه ثبت‌شده: <code>{html.quote(item.get('last_video_id', ''))}</code>"
        )
    await message.answer("\n\n".join(lines))


@router.message(Command("delchannel"))
async def delete_channel(message: Message) -> None:
    if not _is_owner(message):
        return
    await _remember_owner(message)
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("فرمت: <code>/delchannel barbari</code>")
        return
    slug = parts[1].strip().lower()
    config = load_bot_config()
    before = len(config.get("channels", []))
    config["channels"] = [item for item in config.get("channels", []) if item.get("slug") != slug]
    if len(config["channels"]) == before:
        await message.answer("کانالی با این نام پوشه پیدا نشد.")
        return
    ok, detail = await asyncio.to_thread(save_bot_config, config)
    await message.answer(f"کانال {html.quote(slug)} از فهرست بررسی حذف شد.\nذخیره GitHub: {'موفق' if ok else 'ناموفق'}\n{html.quote(detail[:350])}")


@router.message(Command("checkchannels"))
async def check_channels_now(message: Message) -> None:
    if not _is_owner(message):
        return
    await _remember_owner(message)
    await message.answer("بررسی فوری کانال‌های ثبت‌شده شروع شد. نتیجه هر ویدیوی جدید به همین پیوی ارسال می‌شود.")
    await poll_channels_once(message.bot)
    await message.answer("بررسی فوری تمام شد.")
