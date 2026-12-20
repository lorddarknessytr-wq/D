"""Telegram owner panel and GitHub JSON control channel for the Runflare Rubino worker."""
from __future__ import annotations

import asyncio
import json
import logging
from html import escape as _html_escape
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from aiogram import F, Router, html
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

from src.downloader import extract_video_info, normalize_youtube_url
from src.owner import get_owner_chat_id, is_owner_user, remember_owner_chat_id
from src.repository import commit_current_repo
from src.registration import register_private_user
from src.callbacks import answer_callback_once
import src.keyboards as _keyboards

logger = logging.getLogger(__name__)
router = Router(name="rubino-control")


_OWNER_PANEL_MESSAGE: tuple[int, int] | None = None


async def _save_prompt_target(state: FSMContext, message: Message | None) -> None:
    if message is None:
        return
    chat = getattr(message, "chat", None)
    message_id = getattr(message, "message_id", None)
    if chat is not None and message_id is not None:
        await state.update_data(prompt_chat_id=chat.id, prompt_message_id=message_id)


async def _update_input_prompt(message: Message, data: dict, text: str, **kwargs):
    """Update the original instruction bubble after user input; never delete the user's text."""
    kwargs.setdefault("reply_markup", InlineKeyboardMarkup(inline_keyboard=[]))
    chat_id = data.get("prompt_chat_id")
    message_id = data.get("prompt_message_id")
    if chat_id and message_id:
        try:
            return await message.bot.edit_message_text(
                chat_id=int(chat_id), message_id=int(message_id), text=text, **kwargs
            )
        except Exception as exc:
            if "message is not modified" in str(exc).casefold():
                return None
            logger.debug("Could not update input prompt; keeping the user message: %s", exc)
    return await message.answer(text, **kwargs)


async def _edit_callback_message(message: Message | None, text: str, **kwargs):
    """Update the existing inline-menu bubble instead of creating a new one.

    For text-input steps, the prompt is edited in place and intentionally kept
    visible. Old buttons are cleared unless the next menu supplies new buttons.
    If Telegram refuses an edit, send a fallback but never delete a needed prompt.
    """
    kwargs.setdefault("reply_markup", InlineKeyboardMarkup(inline_keyboard=[]))
    if message is None:
        return None
    try:
        return await message.edit_text(text, **kwargs)
    except Exception as exc:
        if "message is not modified" in str(exc).casefold():
            return message
        logger.debug("Could not edit Rubino inline-menu message; keeping fallback prompt: %s", exc)
        return await message.answer(text, **kwargs)

ROOT = Path.cwd()
RUBINO_DIR = ROOT / "rubino"
CONTROL_FILE = RUBINO_DIR / "control.json"
STATUS_FILE = RUBINO_DIR / "status.json"
CURSOR_FILE = RUBINO_DIR / "telegram_cursor.json"
CONTROL_REPO = (os.getenv("GITHUB_REPOSITORY") or "lorddarknessytr-wq/D").strip()
CONTROL_BRANCH = (os.getenv("GITHUB_REF_NAME") or "main").strip()
_CONTROL_LOCK = asyncio.Lock()
_DRAFTS: dict[str, dict] = {}


class RubinoState(StatesGroup):
    add_account = State()
    add_channel_seed = State()
    upload_url = State()
    edit_title = State()
    edit_caption = State()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _default_control() -> dict:
    return {
        "version": 1,
        "updated_at": None,
        "global": {"preferred_quality": 1080, "batch_limit": 8, "post_format": "Reels", "publish_mode": "post"},
        "accounts": [],
        "jobs": [],
        "resume_token": None,
    }


def _safe_slug(text: str, default: str = "rubino") -> str:
    value = (text or "").strip().lstrip("@").casefold()
    value = re.sub(r"[^a-z0-9_-]+", "-", value).strip("-_")
    return (value or default)[:48]


def _format_title(title: str) -> str:
    # Keep the existing title verbatim except for missing whitespace before tags.
    return re.sub(r"(?<=\S)#", " #", (title or "").strip())


def _read_json(path: Path, default: dict) -> dict:
    try:
        content = json.loads(path.read_text(encoding="utf-8-sig"))
        return content if isinstance(content, dict) else default.copy()
    except FileNotFoundError:
        return default.copy()
    except (OSError, json.JSONDecodeError) as exc:
        logger.exception("Cannot read %s", path)
        raise RuntimeError(f"فایل {path.name} قابل خواندن نیست: {exc}") from exc


def load_control() -> dict:
    return _read_json(CONTROL_FILE, _default_control())


def save_control(control: dict, message: str = "به‌روزرسانی کنترل روبینو") -> tuple[bool, str]:
    RUBINO_DIR.mkdir(parents=True, exist_ok=True)
    control["version"] = 1
    control["updated_at"] = _now()
    temporary = CONTROL_FILE.with_suffix(".json.tmp")
    with temporary.open("w", encoding="utf-8") as file:
        json.dump(control, file, ensure_ascii=False, indent=2)
        file.write("\n")
        file.flush()
        os.fsync(file.fileno())
    os.replace(temporary, CONTROL_FILE)
    return commit_current_repo(["rubino/control.json"], message)


def _owner_private(message: Message) -> bool:
    return bool(
        message.from_user
        and message.chat.type == "private"
        and is_owner_user(message.from_user)
    )


def _callback_owner_private(callback: CallbackQuery) -> bool:
    return bool(
        callback.from_user
        and is_owner_user(callback.from_user)
        and callback.message
        and getattr(getattr(callback.message, "chat", None), "type", None) == "private"
    )


def _owner_keyboard() -> ReplyKeyboardMarkup:
    rows = [list(row) for row in _keyboards.main.keyboard]
    if not any(button.text == "روبینو" for row in rows for button in row):
        rows.append([KeyboardButton(text="روبینو")])
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        input_field_placeholder="لینک ویدیوی یوتیوب را بفرستید",
    )


async def _remember(message: Message) -> None:
    if message.chat.type == "private" and message.from_user and is_owner_user(message.from_user):
        await asyncio.to_thread(remember_owner_chat_id, message.chat.id)


def _panel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📋 حساب‌ها و صفحه‌ها", callback_data="rb:accounts")],
        [InlineKeyboardButton(text="➕ افزودن حساب روبینو", callback_data="rb:addaccount")],
        [InlineKeyboardButton(text="🎬 ارسال یک ویدیو", callback_data="rb:chooseupload")],
        [InlineKeyboardButton(text="📡 افزودن کانال از ویدیوی شروع", callback_data="rb:choosechannel")],
        [InlineKeyboardButton(text="⚙️ تنظیمات پیش‌فرض", callback_data="rb:settings")],
        [InlineKeyboardButton(text="⏸ وضعیت / ▶️ ادامه", callback_data="rb:status")],
    ])


def build_account_status(control_data: dict[str, Any], account: dict[str, Any]) -> str:
    """Human-readable status of one Rubino page: settings, linked YouTube channels, queue, last upload."""
    from collections import Counter
    aid = str(account.get("id") or "")
    name = str(account.get("username") or account.get("slug") or aid)
    jobs = [j for j in control_data.get("jobs", []) if isinstance(j, dict) and str(j.get("account_id") or "") == aid]
    total = Counter(str(j.get("status") or "?") for j in jobs)
    st = account.get("settings") if isinstance(account.get("settings"), dict) else {}
    mode_fa = {"video": "ارسال ویدیو", "link": "متن لینک", "post": "اشتراک پست", "reply": "اشتراک پست + ریپلای", "off": "خاموش"}
    lines = [
        f"📊 <b>{html.quote(name)}</b> — {'🟢 فعال' if account.get('enabled', True) else '⚪ غیرفعال'}",
        f"سقف انتشار: {st.get('window_limit') or 12} ویدیو / {st.get('window_hours') or 12} ساعت",
        f"ارسال به کانال اصلی: {mode_fa.get(str(st.get('channel_post_mode') or 'off'), 'خاموش')}",
        "",
        "<b>کانال‌های یوتیوب متصل:</b>",
    ]
    channels = [c for c in account.get("channels", []) if isinstance(c, dict)]
    if not channels:
        lines.append("— هنوز کانالی متصل نشده —")
    for ch in channels:
        slug = str(ch.get("slug") or "")
        per = Counter(str(j.get("status") or "?") for j in jobs if str(j.get("channel_slug") or "") == slug)
        label = html.quote(str(ch.get("handle") or ch.get("title") or slug or ch.get("id")))
        lines.append(
            f"{'🟢' if ch.get('enabled', True) else '⚪'} {label} — در صف {per.get('queued', 0)} | آماده {per.get('ready', 0)} | "
            f"منتشر {per.get('published', 0)} | ناموفق {per.get('failed', 0)}"
        )
    lines += ["", f"<b>جمع صف این صفحه:</b> در صف {total.get('queued', 0)} | آماده ارسال {total.get('ready', 0)} | "
                  f"منتشرشده {total.get('published', 0)} | ناموفق {total.get('failed', 0)}"]
    queued = sorted((j for j in jobs if j.get("status") == "queued"), key=lambda j: str(j.get("created_at") or ""))
    ready = [j for j in jobs if j.get("status") == "ready"]
    if ready:
        try:
            from datetime import datetime as _dt, timezone as _tz
            _since = _dt.fromisoformat(str(ready[0].get("updated_at") or "").replace("Z", "+00:00"))
            _minutes = int((_dt.now(_tz.utc) - _since).total_seconds() // 60)
            _age = f" — {_minutes} دقیقه در انتظار Runflare" if _minutes >= 0 else ""
        except Exception:
            _age = ""
        lines.append(f"در حال ارسال به روبینو: «{html.quote(str(ready[0].get('title') or '')[:70])}»{_age}")
    if queued:
        lines.append(f"نوبت بعدی: «{html.quote(str(queued[0].get('title') or queued[0].get('youtube_id') or '')[:70])}»")
    published = sorted((j for j in jobs if j.get("status") == "published"), key=lambda j: str(j.get("updated_at") or ""))
    if published:
        last = published[-1]
        lines.append(f"آخرین آپلود: «{html.quote(str(last.get('title') or '')[:70])}» ({html.quote(str(last.get('channel_slug') or '-'))})")
    return "\n".join(lines)


def _account_keyboard(account: dict) -> InlineKeyboardMarkup:
    aid = str(account.get("id") or "")
    enabled = bool(account.get("enabled", True))
    label = "غیرفعال‌کردن حساب" if enabled else "فعال‌کردن حساب"
    channel_rows = []
    for _ch in (account.get("channels") or []):
        if isinstance(_ch, dict) and _ch.get("id"):
            _on = bool(_ch.get("enabled", True))
            _name = str(_ch.get("handle") or _ch.get("title") or _ch.get("slug") or _ch.get("id"))[:28]
            channel_rows.append([InlineKeyboardButton(
                text=f"{'🟢' if _on else '⚪'} {_name} ({'فعال' if _on else 'غیرفعال'})",
                callback_data=f"rb:chtoggle:{aid}:{_ch.get('id')}",
            )])
    return InlineKeyboardMarkup(inline_keyboard=[
        *channel_rows,
        [InlineKeyboardButton(text="📊 وضعیت این صفحه", callback_data=f"rb:status:{aid}")],
        [InlineKeyboardButton(text="🎬 ارسال ویدیو برای این حساب", callback_data=f"rb:upload:{aid}")],
        [InlineKeyboardButton(text="➕ افزودن کانال یوتیوب به این حساب", callback_data=f"rb:channel:{aid}")],
        [InlineKeyboardButton(text="✏️ تغییر کپشن پیش‌فرض کانال", callback_data=f"rb:caption:{aid}")],
        [InlineKeyboardButton(text=label, callback_data=f"rb:toggle:{aid}")],
        [InlineKeyboardButton(text="↩️ بازگشت", callback_data="rb:accounts")],
    ])


def _find_account(control: dict, account_id: str) -> dict | None:
    return next((x for x in control.get("accounts", []) if str(x.get("id")) == account_id), None)


def _available_heights(info: dict) -> list[int]:
    values = set()
    for item in info.get("formats") or []:
        try:
            height = int(item.get("height") or 0)
        except (TypeError, ValueError):
            continue
        if height and item.get("vcodec") != "none":
            values.add(height)
    return sorted(values, reverse=True)


def _quality_keyboard(key: str, heights: list[int]) -> InlineKeyboardMarkup:
    # 1080p is offered as a preference even when the current metadata exposes
    # only lower resolutions; the GitHub-side pipeline selects and downloads the best available.
    choices = [1080, 1920]
    choices.extend(x for x in heights if x not in choices and x <= 2160)
    rows, row = [], []
    for quality in choices[:8]:
        label = "1080p (ترجیحی؛ جایگزین خودکار)" if quality == 1080 else ("1920p (حداکثر کیفیت)" if quality == 1920 else f"{quality}p")
        row.append(InlineKeyboardButton(text=label[:60], callback_data=f"rb:q:{key}:{quality}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text="لغو", callback_data=f"rb:draftcancel:{key}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _preview_keyboard(key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ تأیید و قرار دادن در صف", callback_data=f"rb:confirm:{key}")],
        [InlineKeyboardButton(text="✏️ ویرایش عنوان", callback_data=f"rb:edittitle:{key}"), InlineKeyboardButton(text="✏️ ویرایش کپشن", callback_data=f"rb:editcaption:{key}")],
        [InlineKeyboardButton(text="🎚 تغییر کیفیت", callback_data=f"rb:editquality:{key}")],
        [InlineKeyboardButton(text="📤 تغییر نوع انتشار", callback_data=f"rb:editmode:{key}")],
        [InlineKeyboardButton(text="❌ لغو", callback_data=f"rb:draftcancel:{key}")],
    ])


def _preview_text(draft: dict) -> str:
    title = draft.get("title") or "ویدیوی یوتیوب"
    caption = draft.get("caption") or "بدون کپشن اضافی"
    final_caption = _format_title(str(title))
    if draft.get("caption"):
        final_caption += "\n\n" + _format_title(str(draft["caption"]))
    return (
        "<b>پیش‌نمایش کامل انتشار در روبینو</b>\n\n"
        f"<b>حساب:</b> {html.quote(str(draft.get('account_name') or '-'))}\n"
        f"<b>عنوان:</b> {html.quote(title)}\n"
        f"<b>کپشن ذخیره‌شده:</b> {html.quote(caption)}\n"
        f"<b>متن نهایی انتشار:</b>\n{html.quote(final_caption)}\n\n"
        f"<b>کیفیت درخواستی:</b> {int(draft.get('quality') or 1080)}p (دانلود در GitHub؛ در نبود آن بهترین کیفیت پایین‌تر انتخاب می‌شود)\n"
        f"<b>نوع انتشار:</b> {'استوری' if draft.get('publish_mode') == 'story' else 'پست'}\n"
        f"<b>قالب پست:</b> {html.quote(str(draft.get('post_format') or 'Reels')) if draft.get('publish_mode', 'post') == 'post' else 'برای استوری کاربرد ندارد'}\n"
        f"<b>کانال:</b> {html.quote(str(draft.get('channel_handle') or '-'))}\n"
        f"<b>لینک یوتیوب:</b> {html.quote(str(draft.get('youtube_url') or '-'))}\n\n"
        + ("متن نهایی فقط در پست به‌عنوان کپشن ارسال می‌شود." if draft.get("publish_mode", "post") == "post" else "در حالت استوری، نمایش متن به قابلیت‌های انتشار روبینو در self-bot رانفلر وابسته است؛ متن همچنان در آرشیو GitHub نگه‌داری می‌شود.")
    )


@router.message(CommandStart(), F.chat.type == "private", _owner_private)
async def owner_start_with_rubino(message: Message, state: FSMContext) -> None:
    """Give only the configured owner the extra reply-keyboard entry."""
    await state.clear()
    await _remember(message)
    await register_private_user(message)
    name = html.quote(message.from_user.full_name if message.from_user else "")
    await message.answer(
        f"سلام <b>{name}</b>! 👋\n\n"
        "لینک ویدیوی یوتیوب را بفرست تا تصویر و اطلاعات آن نمایش داده شود؛ سپس کیفیت ویدیو یا دریافت فقط صدا را انتخاب کن.\n"
        "برای مدیریت ارسال روبینو، دکمهٔ «روبینو» را بزن.",
        reply_markup=_owner_keyboard(),
    )


@router.message(F.chat.type == "private", F.text == "روبینو", _owner_private)
async def open_rubino_panel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await _remember(message)
    control = load_control()
    accounts = control.get("accounts", [])
    global _OWNER_PANEL_MESSAGE
    panel_text = (
        f"<b>مدیریت روبینو</b>\nحساب‌های ثبت‌شده: {len(accounts)}\n"
        f"ویدیوهای در صف: {sum(1 for x in control.get('jobs', []) if x.get('status') == 'queued')}"
    )
    if _OWNER_PANEL_MESSAGE and _OWNER_PANEL_MESSAGE[0] == message.chat.id:
        try:
            await message.bot.edit_message_text(
                chat_id=_OWNER_PANEL_MESSAGE[0], message_id=_OWNER_PANEL_MESSAGE[1],
                text=panel_text, reply_markup=_panel_keyboard(),
            )
            return
        except Exception:
            pass
    panel_message = await message.answer(panel_text, reply_markup=_panel_keyboard())
    _OWNER_PANEL_MESSAGE = (message.chat.id, panel_message.message_id)


@router.message(F.chat.type == "private", F.text == "/rubino_status", _owner_private)
async def rubino_status_command(message: Message) -> None:
    await _remember(message)
    control = load_control()
    status = await asyncio.to_thread(_read_remote_status)
    events = status.get("events", [])[-8:]
    lines = [f"حساب‌ها: {len(control.get('accounts', []))}", f"درخواست‌ها: {len(control.get('jobs', []))}"]
    for event in events:
        lines.append(f"• {event.get('time', '')}: {event.get('message', '')}")
    await message.answer("<b>وضعیت روبینو</b>\n" + html.quote("\n".join(lines)))


@router.callback_query(F.data == "rb:accounts")
async def list_accounts(callback: CallbackQuery) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    control = load_control()
    accounts = control.get("accounts", [])
    if not accounts:
        await _edit_callback_message(callback.message, "هنوز حسابی اضافه نشده است.", reply_markup=_panel_keyboard())
    else:
        rows = []
        for account in accounts[:50]:
            name = str(account.get("name") or account.get("username") or account.get("id"))
            status = "🟢" if account.get("enabled", True) else "⚪"
            rows.append([InlineKeyboardButton(text=f"{status} {name}"[:60], callback_data=f"rb:account:{account['id']}")])
        rows.append([InlineKeyboardButton(text="↩️ بازگشت", callback_data="rb:home")])
        await _edit_callback_message(callback.message, "<b>حساب‌های روبینو</b>\nبرای مدیریت هر صفحه، آن را انتخاب کن:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await answer_callback_once(callback, )


@router.callback_query(F.data.startswith("rb:account:"))
async def show_account(callback: CallbackQuery) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    account_id = callback.data.split(":", 2)[2]
    account = _find_account(load_control(), account_id)
    if not account:
        await answer_callback_once(callback, "حساب پیدا نشد", show_alert=True)
        return
    channels = account.get("channels", [])
    enabled = "فعال" if account.get("enabled", True) else "غیرفعال"
    await _edit_callback_message(
        callback.message,
        f"<b>{html.quote(str(account.get('name') or account.get('username') or account.get('id')))}</b>\n"
        f"شناسه: <code>{html.quote(str(account.get('id')))}</code>\nوضعیت: {enabled}\nکانال‌های یوتیوب: {len(channels)}",
        reply_markup=_account_keyboard(account),
    )
    await answer_callback_once(callback, )


@router.callback_query(F.data == "rb:addaccount")
async def add_account_start(callback: CallbackQuery, state: FSMContext) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    await state.clear()
    await state.set_state(RubinoState.add_account)
    await _save_prompt_target(state, callback.message)
    await _edit_callback_message(callback.message, "نام کاربری یا شناسه صفحه روبینو را بفرست؛ مثلاً <code>@my_page</code>.")
    await answer_callback_once(callback, )


@router.callback_query(F.data.startswith("rb:toggle:"))
async def toggle_account(callback: CallbackQuery) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    account_id = callback.data.split(":", 2)[2]
    async with _CONTROL_LOCK:
        control = load_control()
        account = _find_account(control, account_id)
        if not account:
            await answer_callback_once(callback, "حساب پیدا نشد", show_alert=True)
            return
        account["enabled"] = not bool(account.get("enabled", True))
        ok, detail = await asyncio.to_thread(save_control, control, "تغییر وضعیت حساب روبینو")
    await answer_callback_once(callback, "ذخیره شد" if ok else "ذخیره محلی؛ Push ناموفق", show_alert=not ok)
    if callback.message:
        await _edit_callback_message(
            callback.message,
            f"حساب {html.quote(str(account.get('username')))} {'فعال' if account['enabled'] else 'غیرفعال'} شد.\n{html.quote(detail[:300])}",
            reply_markup=_account_keyboard(account),
        )


@router.callback_query(F.data.startswith("rb:status:"))
async def show_account_status(callback: CallbackQuery) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    account_id = callback.data.split(":")[2]
    control = load_control()
    account = _find_account(control, account_id)
    if not account:
        await answer_callback_once(callback, "صفحه پیدا نشد", show_alert=True)
        return
    await answer_callback_once(callback, "")
    if callback.message:
        await _edit_callback_message(callback.message, build_account_status(control, account), reply_markup=_account_keyboard(account))


@router.callback_query(F.data.startswith("rb:chtoggle:"))
async def toggle_channel(callback: CallbackQuery) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    parts = callback.data.split(":")
    if len(parts) != 4:
        await answer_callback_once(callback, "درخواست نامعتبر", show_alert=True)
        return
    account_id, channel_id = parts[2], parts[3]
    async with _CONTROL_LOCK:
        control = load_control()
        account = _find_account(control, account_id)
        channel = next((c for c in (account or {}).get("channels", []) if isinstance(c, dict) and str(c.get("id")) == channel_id), None)
        if not account or not channel:
            await answer_callback_once(callback, "کانال پیدا نشد", show_alert=True)
            return
        channel["enabled"] = not bool(channel.get("enabled", True))
        ok, detail = await asyncio.to_thread(save_control, control, "تغییر وضعیت کانال یوتیوب روبینو")
    await answer_callback_once(callback, "ذخیره شد" if ok else "ذخیره محلی؛ Push ناموفق", show_alert=not ok)
    if callback.message:
        await _edit_callback_message(
            callback.message,
            f"کانال {html.quote(str(channel.get('handle') or channel.get('title') or channel_id))} {'فعال' if channel['enabled'] else 'غیرفعال'} شد.\n{html.quote(detail[:300])}",
            reply_markup=_account_keyboard(account),
        )


@router.callback_query(F.data.startswith("rb:upload:"))
async def start_upload_for_account(callback: CallbackQuery, state: FSMContext) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    account_id = callback.data.split(":", 2)[2]
    account = _find_account(load_control(), account_id)
    if not account or not account.get("enabled", True):
        await answer_callback_once(callback, "حساب فعال پیدا نشد", show_alert=True)
        return
    await state.clear()
    await state.update_data(account_id=account_id)
    await state.set_state(RubinoState.upload_url)
    await _save_prompt_target(state, callback.message)
    await _edit_callback_message(callback.message, "لینک ویدیوی یوتیوب را بفرست تا عنوان و کیفیت‌های موجود بررسی شود.")
    await answer_callback_once(callback, )


@router.callback_query(F.data.startswith("rb:channel:"))
async def add_channel_start(callback: CallbackQuery, state: FSMContext) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    account_id = callback.data.split(":", 2)[2]
    account = _find_account(load_control(), account_id)
    if not account or not account.get("enabled", True):
        await answer_callback_once(callback, "حساب فعال پیدا نشد", show_alert=True)
        return
    await state.clear()
    await state.update_data(account_id=account_id)
    await state.set_state(RubinoState.add_channel_seed)
    await _save_prompt_target(state, callback.message)
    await _edit_callback_message(callback.message, "لینک یک ویدیوی کانال یوتیوب را بفرست. خود همان ویدیو و ویدیوهای جدیدتر از آن به‌ترتیب وارد صف می‌شوند.")
    await answer_callback_once(callback, )


@router.callback_query(F.data == "rb:chooseupload")
async def choose_upload_account(callback: CallbackQuery) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    accounts = [x for x in load_control().get("accounts", []) if x.get("enabled", True)]
    if not accounts:
        await _edit_callback_message(callback.message, "ابتدا یک حساب روبینو اضافه و فعال کن.")
    else:
        rows = [[InlineKeyboardButton(text=str(x.get("name") or x.get("username"))[:60], callback_data=f"rb:upload:{x['id']}")] for x in accounts]
        rows.append([InlineKeyboardButton(text="↩️ بازگشت", callback_data="rb:home")])
        await _edit_callback_message(callback.message, "ویدیو در کدام صفحه روبینو منتشر شود؟", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await answer_callback_once(callback, )


@router.callback_query(F.data == "rb:choosechannel")
async def choose_channel_account(callback: CallbackQuery) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    accounts = [x for x in load_control().get("accounts", []) if x.get("enabled", True)]
    if not accounts:
        await _edit_callback_message(callback.message, "ابتدا یک حساب روبینو اضافه و فعال کن.")
    else:
        rows = [[InlineKeyboardButton(text=str(x.get("name") or x.get("username"))[:60], callback_data=f"rb:channel:{x['id']}")] for x in accounts]
        rows.append([InlineKeyboardButton(text="↩️ بازگشت", callback_data="rb:home")])
        await _edit_callback_message(callback.message, "کانال یوتیوب به کدام صفحه روبینو متصل شود؟", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await answer_callback_once(callback, )


@router.callback_query(F.data == "rb:settings")
async def rubino_settings_panel(callback: CallbackQuery) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    control = load_control()
    settings = control.setdefault("global", {"preferred_quality": 1080, "batch_limit": 8, "post_format": "Reels", "publish_mode": "post"})
    settings.setdefault("publish_mode", "post")
    quality = int(settings.get("preferred_quality") or 1080)
    post_format = str(settings.get("post_format") or "Reels")
    publish_mode = str(settings.get("publish_mode") or "post")
    mode_label = "استوری" if publish_mode == "story" else "پست"
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"نوع انتشار فعلی: {mode_label}", callback_data="rb:settings")],
        [InlineKeyboardButton(text="📌 پست", callback_data="rb:setmode:post"), InlineKeyboardButton(text="🟣 استوری", callback_data="rb:setmode:story")],
        [InlineKeyboardButton(text=f"کیفیت پیش‌فرض: {quality}p", callback_data="rb:settings")],
        [InlineKeyboardButton(text="1080p", callback_data="rb:setquality:1080"), InlineKeyboardButton(text="720p", callback_data="rb:setquality:720"), InlineKeyboardButton(text="1920p", callback_data="rb:setquality:1920")],
        [InlineKeyboardButton(text="Reels", callback_data="rb:setformat:Reels"), InlineKeyboardButton(text="Simple", callback_data="rb:setformat:Simple")],
        [InlineKeyboardButton(text=f"قالب پست فعلی: {post_format}", callback_data="rb:settings")],
        [InlineKeyboardButton(text="↩️ بازگشت", callback_data="rb:home")],
    ])
    await _edit_callback_message(callback.message, 
        "<b>تنظیمات پیش‌فرض روبینو</b>\n"
        "این تنظیمات برای کانال‌های جدید و پایش خودکار استفاده می‌شود. کیفیت هر ویدیوی دستی را هم جداگانه در زمان ارسال انتخاب می‌کنی.\n"
        "نوع انتشار پیش‌فرض پست است؛ از همین‌جا می‌توانی استوری را انتخاب کنی. قالب Reels یا Simple فقط برای پست کاربرد دارد.\n"
        "کیفیت ویدیو در GitHub Actions انتخاب و دانلود می‌شود؛ Runflare فقط فایل آماده را منتشر می‌کند.",
        reply_markup=keyboard,
    )
    await answer_callback_once(callback, )


@router.callback_query(F.data.startswith("rb:setquality:"))
async def set_global_quality(callback: CallbackQuery) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    quality = int(callback.data.rsplit(":", 1)[-1])
    if quality not in {720, 1080, 1920}:
        await answer_callback_once(callback, "کیفیت نامعتبر", show_alert=True)
        return
    async with _CONTROL_LOCK:
        control = load_control()
        settings = control.setdefault("global", {})
        settings["preferred_quality"] = quality
        for account in control.get("accounts", []):
            account.setdefault("settings", {})["quality"] = quality
        ok, detail = await asyncio.to_thread(save_control, control, "تغییر کیفیت پیش‌فرض روبینو")
    await answer_callback_once(callback, "ذخیره شد" if ok else "ذخیره محلی؛ Push ناموفق", show_alert=not ok)
    if callback.message:
        await _edit_callback_message(callback.message, f"کیفیت پیش‌فرض روی {quality}p تنظیم شد.\n{html.quote(detail[:300])}")


@router.callback_query(F.data.startswith("rb:setmode:"))
async def set_global_publish_mode(callback: CallbackQuery) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    mode = callback.data.rsplit(":", 1)[-1]
    if mode not in {"post", "story"}:
        await answer_callback_once(callback, "نوع انتشار نامعتبر است", show_alert=True)
        return
    async with _CONTROL_LOCK:
        control = load_control()
        settings = control.setdefault("global", {})
        settings["publish_mode"] = mode
        for account in control.get("accounts", []):
            account.setdefault("settings", {})["publish_mode"] = mode
        ok, detail = await asyncio.to_thread(save_control, control, "تغییر نوع انتشار پیش‌فرض روبینو")
    await answer_callback_once(callback, "ذخیره شد" if ok else "ذخیره محلی؛ Push ناموفق", show_alert=not ok)
    if callback.message:
        label = "پست" if mode == "post" else "استوری"
        await _edit_callback_message(callback.message, f"نوع انتشار پیش‌فرض روی «{label}» تنظیم شد.\nبرای تغییر دوباره، از پنل تنظیمات روبینو استفاده کن.\n{html.quote(detail[:300])}")


@router.callback_query(F.data.startswith("rb:setformat:"))
async def set_global_format(callback: CallbackQuery) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    post_format = callback.data.rsplit(":", 1)[-1]
    if post_format not in {"Reels", "Simple"}:
        await answer_callback_once(callback, "قالب نامعتبر", show_alert=True)
        return
    async with _CONTROL_LOCK:
        control = load_control()
        control.setdefault("global", {})["post_format"] = post_format
        for account in control.get("accounts", []):
            account.setdefault("settings", {})["format"] = post_format
        ok, detail = await asyncio.to_thread(save_control, control, "تغییر قالب پیش‌فرض روبینو")
    await answer_callback_once(callback, "ذخیره شد" if ok else "ذخیره محلی؛ Push ناموفق", show_alert=not ok)
    if callback.message:
        await _edit_callback_message(callback.message, f"قالب پیش‌فرض روی {post_format} تنظیم شد.\n{html.quote(detail[:300])}")


@router.callback_query(F.data == "rb:status")
async def rubino_status_panel(callback: CallbackQuery) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    control = load_control()
    status = await asyncio.to_thread(_read_remote_status)
    events = status.get("events", [])
    jobs = [item for item in (control.get("jobs") or []) if isinstance(item, dict)]
    uncertain = [
        item for item in jobs
        if str(item.get("status") or "").casefold() in {"unknown", "failed"}
        and item.get("file_url") and item.get("sha256")
    ][-5:]
    counts = {}
    for item in jobs:
        key = str(item.get("status") or "نامشخص")
        counts[key] = counts.get(key, 0) + 1
    lines = [
        f"حساب‌ها: {len(control.get('accounts', []))}",
        f"درخواست‌ها: {len(jobs)}",
        "وضعیت صف: " + "، ".join(f"{key}: {value}" for key, value in sorted(counts.items())),
    ]
    lines += [str(x.get("message") or "") for x in events[-5:] if isinstance(x, dict)]
    keyboard_rows = []
    for item in uncertain:
        title = str(item.get("title") or item.get("youtube_id") or item.get("id") or "ویدیو")[:28]
        job_id = str(item.get("id") or "")
        if job_id:
            keyboard_rows.append([InlineKeyboardButton(
                text=f"⚠️ بررسی شد؛ تلاش مجدد: {title}"[:60],
                callback_data=f"rb:recover:{job_id}",
            )])
    if uncertain:
        lines.append("\nبرای هر مورد نامشخص، ابتدا صفحه روبینو را دستی بررسی کن. فقط اگر منتشر نشده بود، دکمه همان مورد را بزن.")
    keyboard_rows.extend([
        [InlineKeyboardButton(text="▶️ ادامه صف", callback_data="rb:resume")],
        [InlineKeyboardButton(text="🔄 تازه‌سازی", callback_data="rb:status")],
        [InlineKeyboardButton(text="↩️ بازگشت", callback_data="rb:home")],
    ])
    keyboard = InlineKeyboardMarkup(inline_keyboard=keyboard_rows)
    await _edit_callback_message(callback.message, "<b>وضعیت روبینو</b>\n" + html.quote("\n".join(lines)), reply_markup=keyboard)
    await answer_callback_once(callback, )


@router.callback_query(F.data.startswith("rb:recover:"))
async def recover_prepared_job(callback: CallbackQuery) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    job_id = callback.data.rsplit(":", 1)[-1].strip()
    async with _CONTROL_LOCK:
        control = load_control()
        job = next((
            item for item in (control.get("jobs") or [])
            if isinstance(item, dict) and str(item.get("id") or "") == job_id
        ), None)
        if not isinstance(job, dict) or str(job.get("status") or "").casefold() not in {"unknown", "failed"}:
            await answer_callback_once(callback, "این درخواست دیگر در وضعیت قابل‌بازیابی نیست.", show_alert=True)
            return
        if not job.get("file_url") or not job.get("sha256"):
            await answer_callback_once(callback, "فایل آماده یا SHA256 موجود نیست؛ این مورد قابل تلاش مجدد نیست.", show_alert=True)
            return
        job.update({"status": "ready", "manual_recovery_requested_at": _now()})
        job.pop("error", None)
        actions = control.setdefault("recovery_actions", [])
        action_id = uuid.uuid4().hex
        actions.append({
            "id": action_id,
            "action": "retry_not_published",
            "job_id": job_id,
            "confirmation": "owner_checked_not_published",
            "created_at": _now(),
        })
        control["recovery_actions"] = actions[-200:]
        ok, detail = await asyncio.to_thread(save_control, control, "بازیابی دستی job آماده روبینو با تأیید مالک")
    await answer_callback_once(callback, "درخواست بازیابی ارسال شد" if ok else "ذخیره محلی؛ Push ناموفق بود", show_alert=not ok)
    if callback.message:
        await _edit_callback_message(
            callback.message,
            ("✅ درخواست آماده برای تلاش مجدد به Runflare ارسال شد.\n" if ok else "⚠️ درخواست محلی ذخیره شد اما Push ناموفق بود.\n")
            + "شناسه: " + html.quote(job_id) + "\n" + html.quote(detail[:300]),
        )


@router.callback_query(F.data == "rb:resume")
async def resume_queue(callback: CallbackQuery) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    async with _CONTROL_LOCK:
        control = load_control()
        control["resume_token"] = uuid.uuid4().hex
        ok, detail = await asyncio.to_thread(save_control, control, "درخواست ادامه صف روبینو")
    await answer_callback_once(callback, "فرمان ادامه ثبت شد" if ok else "ذخیره محلی انجام شد ولی Push ناموفق بود", show_alert=not ok)
    if callback.message:
        await _edit_callback_message(callback.message, "درخواست ادامه به Runflare فرستاده شد.\n" + html.quote(detail[:350]))


@router.callback_query(F.data == "rb:home")
async def rubino_home(callback: CallbackQuery) -> None:
    if _callback_owner_private(callback):
        await _edit_callback_message(callback.message, "مدیریت روبینو", reply_markup=_panel_keyboard())
    await answer_callback_once(callback, )


@router.callback_query(F.data.startswith("rb:caption:"))
async def account_caption_start(callback: CallbackQuery, state: FSMContext) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    account_id = callback.data.split(":", 2)[2]
    account = _find_account(load_control(), account_id)
    if not account:
        await answer_callback_once(callback, "حساب پیدا نشد", show_alert=True)
        return
    channels = account.get("channels", [])
    if not channels:
        await _edit_callback_message(callback.message, "برای این حساب هنوز کانالی ثبت نشده است.")
    else:
        rows = [[InlineKeyboardButton(text=str(x.get("handle") or x.get("title") or x.get("slug"))[:60], callback_data=f"rb:chcaption:{account_id}:{x['id']}")] for x in channels]
        await _edit_callback_message(callback.message, "کپشن کدام کانال را تغییر بدهم؟", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await answer_callback_once(callback, )


@router.callback_query(F.data.startswith("rb:chcaption:"))
async def edit_channel_caption_start(callback: CallbackQuery, state: FSMContext) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    _, _, account_id, channel_id = callback.data.split(":", 3)
    await state.clear()
    await state.update_data(account_id=account_id, channel_id=channel_id)
    await state.set_state(RubinoState.edit_caption)
    await _save_prompt_target(state, callback.message)
    await _edit_callback_message(callback.message, "کپشن جدید این کانال را بفرست. این کپشن برای آپلودهای بعدی همین کانال ذخیره می‌شود؛ برای پاک‌کردن، فقط /clear بفرست.")
    await answer_callback_once(callback, )


@router.message(RubinoState.add_account, F.text)
async def receive_account(message: Message, state: FSMContext) -> None:
    if not _owner_private(message):
        await state.clear()
        return
    data = await state.get_data()
    username = (message.text or "").strip()
    if not re.fullmatch(r"@?[A-Za-z0-9_.-]{2,100}", username) and not re.fullmatch(r"[0-9a-f]{24}", username):
        await _update_input_prompt(message, await state.get_data(), "شناسه معتبر نیست. نام کاربری با @ یا شناسه ۲۴ کاراکتری روبینو را بفرست.")
        return
    username = username if username.startswith("@") or re.fullmatch(r"[0-9a-f]{24}", username) else "@" + username
    async with _CONTROL_LOCK:
        control = load_control()
        if any(str(x.get("username", "")).casefold() == username.casefold() for x in control.get("accounts", [])):
            await _update_input_prompt(message, data, "این حساب قبلاً ثبت شده است؛ نام کاربری دیگری بفرست.")
            return
        global_settings = control.setdefault("global", {"preferred_quality": 1080, "post_format": "Reels", "batch_limit": 8, "publish_mode": "post"})
        global_settings.setdefault("publish_mode", "post")
        account = {
            "id": uuid.uuid4().hex[:10],
            "name": username,
            "username": username,
            "slug": _safe_slug(username),
            "enabled": True,
            "settings": {
                "quality": int(global_settings.get("preferred_quality") or 1080),
                "format": str(global_settings.get("post_format") or "Reels"),
                "publish_mode": str(global_settings.get("publish_mode") or "post"),
            },
            "channels": [],
            "created_at": _now(),
        }
        control.setdefault("accounts", []).append(account)
        ok, detail = await asyncio.to_thread(save_control, control, "افزودن حساب روبینو")
    await state.clear()
    await _update_input_prompt(message, data, f"حساب {html.quote(username)} ثبت شد.\nذخیره در GitHub: {'موفق' if ok else 'ناموفق'}\n{html.quote(detail[:400])}", reply_markup=_panel_keyboard())


@router.message(RubinoState.add_channel_seed, F.text)
async def receive_channel_seed(message: Message, state: FSMContext) -> None:
    if not _owner_private(message):
        await state.clear()
        return
    data = await state.get_data()
    account_id = str(data.get("account_id") or "")
    url_text = (message.text or "").strip()
    try:
        url = normalize_youtube_url(url_text)
        info = await asyncio.to_thread(extract_video_info, url)
    except Exception as exc:
        await _update_input_prompt(message, data, f"ویدیوی یوتیوب شناسایی نشد: {html.quote(str(exc)[:600])}\nلینک را دوباره بفرست.")
        return
    channel_id = str(info.get("channel_id") or "").strip()
    channel_url = str(info.get("channel_url") or info.get("uploader_url") or "").strip()
    if not channel_id:
        match = re.search(r"UC[A-Za-z0-9_-]{22}", channel_url)
        channel_id = match.group(0) if match else ""
    if not channel_id:
        await _update_input_prompt(message, data, "از اطلاعات یوتیوب شناسه پایدار کانال پیدا نشد. یک ویدیوی عمومی دیگر از همان کانال بفرست.")
        return
    handle = str(info.get("uploader_id") or info.get("channel") or "").strip()
    title = str(info.get("channel") or info.get("uploader") or handle or channel_id)
    video_id = str(info.get("id") or "").strip()
    if not video_id:
        await _update_input_prompt(message, data, "شناسه ویدیوی شروع پیدا نشد؛ لینک را بررسی کن و دوباره بفرست.")
        return
    channel = {
        "id": uuid.uuid4().hex[:10],
        "reference": channel_id,
        "channel_id": channel_id,
        "handle": handle or title,
        "title": title,
        "slug": _safe_slug(handle or title, channel_id[-8:].lower()),
        "seed_video_id": video_id,
        "caption": "",
        "enabled": True,
        "added_at": _now(),
    }
    async with _CONTROL_LOCK:
        control = load_control()
        account = _find_account(control, account_id)
        if not account:
            await _update_input_prompt(message, data, "حساب روبینو دیگر در تنظیمات وجود ندارد؛ از پنل دوباره انتخاب کن.")
            await state.clear()
            return
        if any(x.get("channel_id") == channel_id for x in account.get("channels", [])):
            await _update_input_prompt(message, data, "این کانال قبلاً به همین حساب روبینو اضافه شده است.")
            await state.clear()
            return
        account.setdefault("channels", []).append(channel)
        ok, detail = await asyncio.to_thread(save_control, control, "افزودن کانال یوتیوب به روبینو")
    await state.clear()
    await _update_input_prompt(message, data,
        "✅ کانال به حساب روبینو متصل شد.\n"
        f"کانال: <b>{html.quote(title)}</b>\nویدیوی شروع: <code>{html.quote(video_id)}</code>\n"
        "خود ویدیوی شروع و ویدیوهای جدیدتر به‌ترتیب پردازش می‌شوند؛ پس از ۸ انتشار موفق، صف متوقف خواهد شد.\n"
        f"ذخیره در GitHub: {'موفق' if ok else 'ناموفق'}\n{html.quote(detail[:350])}",
        reply_markup=_panel_keyboard(),
    )


@router.message(RubinoState.upload_url, F.text)
async def receive_upload_url(message: Message, state: FSMContext) -> None:
    if not _owner_private(message):
        await state.clear()
        return
    data = await state.get_data()
    account_id = str(data.get("account_id") or "")
    account = _find_account(load_control(), account_id)
    if not account:
        await state.clear()
        await _update_input_prompt(message, data, "حساب روبینو پیدا نشد؛ دوباره از پنل انتخابش کن.")
        return
    try:
        url = normalize_youtube_url((message.text or "").strip())
        info = await asyncio.to_thread(extract_video_info, url)
    except Exception as exc:
        await _update_input_prompt(message, data, f"بررسی لینک یوتیوب ناموفق بود: {html.quote(str(exc)[:600])}\nلینک را دوباره بفرست.")
        return
    title = _format_title(str(info.get("title") or "ویدیوی یوتیوب"))
    channel_id = str(info.get("channel_id") or "")
    channel_handle = str(info.get("uploader_id") or info.get("channel") or "")
    channels = account.get("channels", [])
    saved_channel = next((x for x in channels if (channel_id and x.get("channel_id") == channel_id) or (channel_handle and str(x.get("handle", "")).casefold() == channel_handle.casefold())), None)
    draft_key = uuid.uuid4().hex[:8]
    draft = {
        "id": draft_key,
        "account_id": account_id,
        "account_name": str(account.get("name") or account.get("username")),
        "youtube_url": url,
        "youtube_id": str(info.get("id") or ""),
        "title": title,
        "caption": str(saved_channel.get("caption") or "") if saved_channel else "",
        "channel_slug": str(saved_channel.get("slug") or _safe_slug(channel_handle or channel_id, (channel_id[-8:].lower() if channel_id else "manual"))) if saved_channel else _safe_slug(channel_handle or channel_id, (channel_id[-8:].lower() if channel_id else "manual")),
        "channel_handle": str(saved_channel.get("handle") or channel_handle) if saved_channel else channel_handle,
        "saved_channel_id": str(saved_channel.get("id")) if saved_channel else None,
        "quality": int((account.get("settings") or {}).get("quality") or (load_control().get("global") or {}).get("preferred_quality") or 1080),
        "post_format": str((account.get("settings") or {}).get("format") or (load_control().get("global") or {}).get("post_format") or "Reels"),
        "publish_mode": str((account.get("settings") or {}).get("publish_mode") or (load_control().get("global") or {}).get("publish_mode") or "post"),
        "heights": _available_heights(info),
        "created": time.time(),
    }
    _DRAFTS[draft_key] = draft
    await state.clear()
    await _update_input_prompt(
        message, data,
        f"ویدیو شناسایی شد:\n<b>{html.quote(title)}</b>\n\nکیفیت موردنظر را انتخاب کن. 1080p اولویت است؛ اگر موجود نبود GitHub Actions بهترین کیفیت پایین‌تر را دانلود می‌کند. Runflare فقط فایل آماده را منتشر می‌کند.",
        reply_markup=_quality_keyboard(draft_key, draft["heights"]),
    )


@router.callback_query(F.data.startswith("rb:q:"))
async def choose_quality(callback: CallbackQuery) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    _, _, key, quality = callback.data.split(":", 3)
    draft = _DRAFTS.get(key)
    if not draft:
        await answer_callback_once(callback, "پیش‌نمایش منقضی شده؛ لینک را دوباره بفرست.", show_alert=True)
        return
    draft["quality"] = int(quality)
    await _edit_callback_message(callback.message, _preview_text(draft), reply_markup=_preview_keyboard(key))
    await answer_callback_once(callback, "پیش‌نمایش آماده شد")


@router.callback_query(F.data.startswith("rb:editquality:"))
async def edit_quality(callback: CallbackQuery) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    key = callback.data.rsplit(":", 1)[-1]
    draft = _DRAFTS.get(key)
    if not draft:
        await answer_callback_once(callback, "پیش‌نمایش منقضی شده", show_alert=True)
        return
    await _edit_callback_message(callback.message, "کیفیت جدید را انتخاب کن:", reply_markup=_quality_keyboard(key, draft.get("heights", [])))
    await answer_callback_once(callback, )


@router.callback_query(F.data.startswith("rb:edittitle:"))
async def edit_title_start(callback: CallbackQuery, state: FSMContext) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    key = callback.data.rsplit(":", 1)[-1]
    if key not in _DRAFTS:
        await answer_callback_once(callback, "پیش‌نمایش منقضی شده", show_alert=True)
        return
    await state.clear()
    await state.update_data(draft_key=key)
    await state.set_state(RubinoState.edit_title)
    await _save_prompt_target(state, callback.message)
    await _edit_callback_message(callback.message, "عنوان جدید را بفرست.")
    await answer_callback_once(callback, )


@router.callback_query(F.data.startswith("rb:editcaption:"))
async def edit_caption_start(callback: CallbackQuery, state: FSMContext) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    key = callback.data.rsplit(":", 1)[-1]
    if key not in _DRAFTS:
        await answer_callback_once(callback, "پیش‌نمایش منقضی شده", show_alert=True)
        return
    await state.clear()
    await state.update_data(draft_key=key)
    await state.set_state(RubinoState.edit_caption)
    await _save_prompt_target(state, callback.message)
    await _edit_callback_message(callback.message, "کپشن جدید را بفرست؛ برای حذف کپشن /clear را بفرست.")
    await answer_callback_once(callback, )


@router.message(RubinoState.edit_title, F.text)
async def receive_edit_title(message: Message, state: FSMContext) -> None:
    if not _owner_private(message):
        await state.clear()
        return
    data = await state.get_data()
    draft = _DRAFTS.get(str(data.get("draft_key")))
    if not draft:
        await state.clear()
        await _update_input_prompt(message, data, "پیش‌نمایش منقضی شده؛ درخواست را دوباره بساز.")
        return
    draft["title"] = _format_title((message.text or "").strip())
    await state.clear()
    await _update_input_prompt(message, data, _preview_text(draft), reply_markup=_preview_keyboard(draft["id"]))


@router.message(RubinoState.edit_caption, F.text)
async def receive_edit_caption(message: Message, state: FSMContext) -> None:
    if not _owner_private(message):
        await state.clear()
        return
    data = await state.get_data()
    draft_key = str(data.get("draft_key") or "")
    draft = _DRAFTS.get(draft_key)
    if draft:
        value = (message.text or "").strip()
        draft["caption"] = "" if value.casefold() == "/clear" else value
        await _update_input_prompt(message, data, _preview_text(draft), reply_markup=_preview_keyboard(draft_key))
    elif data.get("account_id") and data.get("channel_id"):
        account_id, channel_id = str(data["account_id"]), str(data["channel_id"])
        async with _CONTROL_LOCK:
            control = load_control()
            account = _find_account(control, account_id)
            channel = next((x for x in (account or {}).get("channels", []) if str(x.get("id")) == channel_id), None)
            if not channel:
                await _update_input_prompt(message, data, "کانال دیگر در تنظیمات نیست.")
            else:
                raw = (message.text or "").strip()
                channel["caption"] = "" if raw.casefold() == "/clear" else raw
                ok, detail = await asyncio.to_thread(save_control, control, "تغییر کپشن پیش‌فرض کانال روبینو")
                await _update_input_prompt(message, data, f"کپشن کانال ذخیره شد.\nذخیره GitHub: {'موفق' if ok else 'ناموفق'}\n{html.quote(detail[:350])}")
    else:
        await _update_input_prompt(message, data, "درخواست ویرایش پیدا نشد.")
    await state.clear()


@router.callback_query(F.data.startswith("rb:editmode:"))
async def edit_publish_mode(callback: CallbackQuery) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    key = callback.data.rsplit(":", 1)[-1]
    draft = _DRAFTS.get(key)
    if not draft:
        await answer_callback_once(callback, "پیش‌نمایش منقضی شده", show_alert=True)
        return
    draft["publish_mode"] = "story" if draft.get("publish_mode") == "post" else "post"
    await _edit_callback_message(callback.message, _preview_text(draft), reply_markup=_preview_keyboard(key))
    await answer_callback_once(callback, "نوع انتشار تغییر کرد")


@router.callback_query(F.data.startswith("rb:confirm:"))
async def confirm_upload(callback: CallbackQuery) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    key = callback.data.rsplit(":", 1)[-1]
    draft = _DRAFTS.get(key)
    if not draft:
        await answer_callback_once(callback, "پیش‌نمایش منقضی شده؛ لینک را دوباره بفرست.", show_alert=True)
        return
    job = {
        "id": uuid.uuid4().hex,
        "type": "upload_video",
        "status": "queued",
        "account_id": draft["account_id"],
        "youtube_url": draft["youtube_url"],
        "youtube_id": draft.get("youtube_id"),
        "title": draft["title"],
        "caption": draft["caption"],
        "channel_slug": draft["channel_slug"],
        "channel_handle": draft["channel_handle"],
        "quality": int(draft.get("quality") or 1080),
        "post_format": str(draft.get("post_format") or "Reels"),
        "publish_mode": str(draft.get("publish_mode") or "post"),
        "created_at": _now(),
    }
    async with _CONTROL_LOCK:
        control = load_control()
        video_id = str(job.get("youtube_id") or "").strip()
        duplicate = next((
            item for item in (control.get("jobs") or [])
            if isinstance(item, dict)
            and str(item.get("account_id") or "") == str(job.get("account_id") or "")
            and video_id
            and str(item.get("youtube_id") or "") == video_id
            and str(item.get("status") or "").casefold() in {
                "queued", "ready", "downloading", "publishing", "unknown", "published"
            }
        ), None)
        if duplicate is not None:
            await answer_callback_once(callback, "این ویدیو قبلاً برای همین حساب در صف است یا انتشارش ثبت شده است.", show_alert=True)
            return
        if draft.get("saved_channel_id"):
            account = _find_account(control, str(draft["account_id"]))
            channel = next((x for x in (account or {}).get("channels", []) if str(x.get("id")) == str(draft["saved_channel_id"])), None)
            if channel is not None:
                channel["caption"] = str(draft.get("caption") or "")
        control.setdefault("jobs", []).append(job)
        # Keep the active queue bounded; the Runflare state file retains the
        # deduplication and completion history independently.
        control["jobs"] = control["jobs"][-300:]
        ok, detail = await asyncio.to_thread(save_control, control, "ثبت درخواست آپلود روبینو")
    _DRAFTS.pop(key, None)
    await answer_callback_once(callback, "درخواست ثبت شد" if ok else "ذخیره محلی؛ Push ناموفق", show_alert=not ok)
    await _edit_callback_message(callback.message, 
        f"{'✅ درخواست برای آماده‌سازی در GitHub Actions ثبت شد.' if ok else '⚠️ فایل محلی ذخیره شد اما Push به GitHub ناموفق بود.'}\n"
        f"عنوان: <b>{html.quote(job['title'])}</b>\nشناسه صف: <code>{job['id']}</code>\n{html.quote(detail[:400])}"
    )


@router.callback_query(F.data.startswith("rb:draftcancel:"))
async def cancel_draft(callback: CallbackQuery) -> None:
    if not _callback_owner_private(callback):
        await answer_callback_once(callback, "دسترسی غیرمجاز", show_alert=True)
        return
    key = callback.data.rsplit(":", 1)[-1]
    _DRAFTS.pop(key, None)
    await answer_callback_once(callback, "پیش‌نمایش لغو شد")
    if callback.message:
        await _edit_callback_message(callback.message, "درخواست لغو شد.")


def _read_remote_status() -> dict:
    """Read latest status from the public D repository; token is never exposed."""
    repo = CONTROL_REPO or "lorddarknessytr-wq/D"
    branch = CONTROL_BRANCH or "main"
    url = f"https://raw.githubusercontent.com/{repo}/{branch}/rubino/status.json?cache={int(time.time())}"
    request = Request(url, headers={"User-Agent": "TLP-Downloader-Rubino-Panel/1.0", "Cache-Control": "no-cache"})
    try:
        with urlopen(request, timeout=15) as response:
            value = json.loads(response.read().decode("utf-8-sig"))
            return value if isinstance(value, dict) else {"events": []}
    except HTTPError as exc:
        if exc.code == 404:
            return {"events": []}
        raise


def _load_status_cursor() -> dict:
    return _read_json(CURSOR_FILE, {"last_event_id": None, "updated_at": None})


def _save_status_cursor(cursor: dict) -> tuple[bool, str]:
    RUBINO_DIR.mkdir(parents=True, exist_ok=True)
    cursor["updated_at"] = _now()
    temporary = CURSOR_FILE.with_suffix(".json.tmp")
    with temporary.open("w", encoding="utf-8") as file:
        json.dump(cursor, file, ensure_ascii=False, indent=2)
        file.write("\n")
        file.flush()
        os.fsync(file.fileno())
    os.replace(temporary, CURSOR_FILE)
    return commit_current_repo(["rubino/telegram_cursor.json"], "ذخیره نقطه اعلان‌های روبینو در تلگرام")


def _format_status_event(event: dict) -> str:
    message = html.quote(str(event.get("message") or "رویداد جدید روبینو")[:170])
    details = []
    if event.get("title"):
        details.append("عنوان: " + html.quote(str(event["title"])[:70]))
    if event.get("rubino"):
        details.append("صفحه: " + html.quote(str(event["rubino"])[:40]))
    if event.get("channel"):
        details.append("کانال: " + html.quote(str(event["channel"])[:50]))
    if event.get("quality"):
        details.append("کیفیت: " + html.quote(str(event["quality"])[:5]) + "p")
    for field, label in (("github_url", "GitHub"), ("rubino_url", "روبینو"), ("youtube_url", "YouTube")):
        raw_url = str(event.get(field) or "").strip()
        # Do not emit a broken/truncated href; omit unusually long URLs from digest messages.
        if raw_url.startswith("https://") and len(raw_url) <= 180:
            details.append(f'<a href="{_html_escape(raw_url, quote=True)}">{label}</a>')
    if event.get("date"):
        details.append("تاریخ: " + html.quote(str(event["date"])[:32]))
    return "• " + message + ("\n  " + " | ".join(details) if details else "")


def _format_status_batch(events: list[dict], *, max_items: int = 4) -> str:
    """Render a bounded backlog in one Telegram message, never dozens of bubbles."""
    counts: dict[str, int] = {}
    for event in events:
        kind = str(event.get("type") or "other")
        counts[kind] = counts.get(kind, 0) + 1
    labels = {
        "uploaded": "موفق", "error": "خطا", "warning": "هشدار",
        "uncertain": "نامشخص", "paused": "توقف", "resumed": "ادامه",
    }
    summary = "، ".join(
        f"{labels.get(kind, kind)}: {count}" for kind, count in sorted(counts.items())
    )
    selected = events[-max(1, min(6, int(max_items))):]
    while True:
        omitted = max(0, len(events) - len(selected))
        lines = [f"📬 گزارش روبینو — {len(events)} رویداد جدید", summary]
        if omitted:
            lines.append(f"ℹ️ {omitted} رویداد قدیمی‌تر در این خلاصه ادغام شد.")
        lines.extend(_format_status_event(event) for event in selected)
        text = "\n\n".join(part for part in lines if part)
        if len(text) <= 3800 or len(selected) <= 1:
            return text
        selected = selected[1:]


async def rubino_status_loop(bot) -> None:
    """Forward Runflare events in bounded batches and persist one cursor update."""
    cursor = _load_status_cursor()
    initialized = bool(cursor.get("last_event_id"))
    while True:
        try:
            status = await asyncio.to_thread(_read_remote_status)
            events = [x for x in status.get("events", []) if isinstance(x, dict) and x.get("id")]
            ids = [str(x.get("id")) for x in events]
            last_id = str(cursor.get("last_event_id") or "")
            pending: list[dict] = []
            if not initialized:
                # First install: start at the current end, without forwarding history.
                if ids:
                    cursor["last_event_id"] = ids[-1]
                    await asyncio.to_thread(_save_status_cursor, cursor)
                initialized = True
            elif last_id in ids:
                pending = events[ids.index(last_id) + 1:]
            elif events:
                # The cursor fell outside the bounded 100-event ring. Send one
                # digest instead of a burst of individual messages.
                pending = events

            owner_chat = get_owner_chat_id()
            if owner_chat and pending:
                digest = _format_status_batch(pending)
                await bot.send_message(
                    owner_chat,
                    digest,
                    disable_web_page_preview=True,
                )
                # Advance only after the single digest has been accepted.
                cursor["last_event_id"] = str(pending[-1]["id"])
                ok, detail = await asyncio.to_thread(_save_status_cursor, cursor)
                if not ok:
                    logger.warning("Could not persist Rubino Telegram cursor: %s", detail)
            elif events and not owner_chat:
                logger.warning("Rubino events pending, but Telegram owner chat is not known yet.")
        except Exception:
            logger.exception("Rubino status polling failed")
        await asyncio.sleep(20)
