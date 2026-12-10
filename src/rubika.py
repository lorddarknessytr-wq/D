"""Rubika downloader bot powered by the official Rubka SDK; shares the YouTube engine."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import inspect
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import jdatetime
from cryptography.fernet import Fernet, InvalidToken

from src.downloader import (
    SUPPORTED_AUDIO_QUALITIES,
    download_audio,
    download_video,
    estimate_audio_sizes,
    estimate_quality_sizes,
    extract_video_info,
    friendly_download_error,
    normalize_youtube_url,
)
from src.repository import (
    append_main_download,
    cache_platform_video,
    download_counts,
    load_platform_state,
    record_platform_user,
    save_platform_state,
    load_bot_config,
    save_bot_config,
    record_platform_membership,
    test_all_file_connection,
)
from src.youtube_channels import resolve_channel, request_channels_check

logger = logging.getLogger("src.rubika")
OWNER_USERNAME = (os.getenv("RUBIKA_OWNER_USERNAME") or "Lord_Phantom").strip().lstrip("@").casefold()
YOUTUBE_LINK_RE = re.compile(r"https?://(?:www\.|m\.)?(?:youtube\.com|youtu\.be)/[^\s<>]+", re.I)
_PENDING: dict[str, dict] = {}
_PROFILE_CACHE: dict[str, tuple[float, dict]] = {}
_PROFILE_TTL = 600
_OWNER_IDS: set[str] = set()
_OWNER_CHAT_ID: str | None = None
_SUPPORT_WAITING: dict[str, dict] = {}
_SUPPORT_PENDING: dict[str, dict] = {}
_BROADCAST_WAITING: set[str] = set()
_BROADCAST_PENDING: dict[str, dict] = {}
_BRAND = "**✨️ TLP Downloader Bot**"


def _event_user_id(event) -> str:
    """Rubka Message and InlineMessage expose sender_id; retain old event fallbacks."""
    for name in ("sender_id", "author_guid", "author_id", "user_id"):
        value = getattr(event, name, None)
        if value:
            return str(value).strip()
    raw = getattr(event, "raw_data", None)
    if isinstance(raw, dict):
        for name in ("sender_id", "author_guid", "author_id", "user_id"):
            if raw.get(name):
                return str(raw[name]).strip()
    return ""


def _is_private_event(event) -> bool:
    """Use Rubka's Message.is_private/is_user flags with its documented b* fallback."""
    for name in ("is_private", "is_user"):
        value = getattr(event, name, None)
        if value is not None:
            return bool(value)
    chat_id = str(getattr(event, "chat_id", "") or "")
    return chat_id.startswith("b")


def _field(value, name: str, default=None):
    if value is None:
        return default
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


async def _call_api(target, *args, **kwargs):
    """Call Rubka async methods on their owning event loop (never move sessions to threads)."""
    result = target(*args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


def _brand(text: str | None) -> str:
    value = str(text or "")
    if "TLP Downloader Bot" in value:
        return value
    return f"{value.rstrip()}\n\n{_BRAND}" if value.strip() else _BRAND


def _owner_fernet() -> Fernet | None:
    """Derive a stable Fernet key from the Rubika bot token without storing it."""
    token = (os.getenv("RUBIKA_TOKEN") or "").strip()
    if not token:
        return None
    key = base64.urlsafe_b64encode(
        hashlib.sha256(("TLP-Rubika-owner-v2:" + token).encode("utf-8")).digest()
    )
    return Fernet(key)


def _decrypt_legacy_owner_chat_id(value: str) -> str | None:
    """Read owner IDs encrypted by v2.3's legacy authenticated format."""
    token = (os.getenv("RUBIKA_TOKEN") or "").strip()
    if not token or not value:
        return None
    try:
        raw = base64.urlsafe_b64decode(value.encode("ascii"))
        if len(raw) < 48:
            return None
        root = hashlib.sha512(("TLP-Rubika-owner:" + token).encode("utf-8")).digest()
        enc_key, mac_key = root[:32], root[32:]
        nonce, tag, cipher = raw[:16], raw[16:48], raw[48:]
        expected = hmac.new(mac_key, nonce + cipher, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected):
            return None
        stream = bytearray()
        counter = 0
        while len(stream) < len(cipher):
            stream.extend(hmac.new(enc_key, b"stream" + nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest())
            counter += 1
        return bytes(a ^ b for a, b in zip(cipher, stream)).decode("utf-8")
    except Exception:
        logger.debug("Legacy Rubika owner chat ID could not be decrypted", exc_info=True)
        return None


def _encrypt_owner_chat_id(chat_id: str) -> str | None:
    fernet = _owner_fernet()
    if not fernet:
        return None
    return fernet.encrypt(str(chat_id).encode("utf-8")).decode("ascii")


def _decrypt_owner_chat_id(value: str) -> str | None:
    fernet = _owner_fernet()
    if not fernet or not value:
        return None
    try:
        return fernet.decrypt(value.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError):
        # Preserve compatibility with owner IDs persisted by v2.3.
        return _decrypt_legacy_owner_chat_id(value)
    except Exception:
        logger.exception("Could not decrypt saved Rubika owner chat ID")
        return None


def _callback_button_id(event) -> str:
    """Read callback id from Rubka InlineMessage.aux_data and compatible event fields."""
    for name in ("button_id", "callback_button_id"):
        value = _field(event, name)
        if value is not None and not isinstance(value, (dict, list, tuple)):
            text = str(value).strip()
            if text:
                return text

    containers = [
        _field(event, "aux_data"),
        _field(event, "callback_payload"),
        _field(event, "callback_data"),
        _field(event, "original_data"),
    ]
    keys = ("button_id", "callback_button_id", "id")
    for container in containers:
        for key in keys:
            value = _field(container, key)
            if value is not None and not isinstance(value, (dict, list, tuple)):
                text = str(value).strip()
                if text:
                    return text
        for nested_name in ("data", "aux_data", "callback", "inline_message"):
            nested = _field(container, nested_name)
            for key in keys:
                value = _field(nested, key)
                if value is not None and not isinstance(value, (dict, list, tuple)):
                    text = str(value).strip()
                    if text:
                        return text
    return ""


def _remember_owner_chat_id(chat_id: str) -> None:
    global _OWNER_CHAT_ID
    _OWNER_CHAT_ID = str(chat_id)
    encrypted = _encrypt_owner_chat_id(_OWNER_CHAT_ID)
    if encrypted:
        state = load_platform_state("rubika")
        state.setdefault("settings", {})["owner_chat_id_encrypted"] = encrypted
        save_platform_state("rubika", state)


def _get_owner_chat_id() -> str | None:
    global _OWNER_CHAT_ID
    if _OWNER_CHAT_ID:
        return _OWNER_CHAT_ID
    state = load_platform_state("rubika")
    encrypted = state.get("settings", {}).get("owner_chat_id_encrypted")
    if encrypted:
        _OWNER_CHAT_ID = _decrypt_owner_chat_id(str(encrypted))
    return _OWNER_CHAT_ID


def _rubika_user_digest(user_id: str) -> str:
    secret = (os.getenv("RUBIKA_TOKEN") or os.getenv("STATE_HASH_SALT") or "TLP-state").encode("utf-8")
    return hmac.new(secret, str(user_id).encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def _record_rubika_user(user_id: str, chat_id: str) -> None:
    """Record privacy-preserving user stats and an encrypted private-chat target for /sender."""
    if not user_id:
        return
    record_platform_user("rubika", user_id)
    if not chat_id:
        return
    encrypted = _encrypt_owner_chat_id(chat_id)
    if not encrypted:
        return
    state = load_platform_state("rubika")
    user = state.setdefault("users", {}).get(_rubika_user_digest(user_id))
    if user is not None:
        user["chat_id_encrypted"] = encrypted
        save_platform_state("rubika", state)


def _message_id(event) -> str:
    value = getattr(event, "message_id", None) or getattr(event, "msg_id", None)
    if not value:
        raw = getattr(event, "raw_data", None)
        if isinstance(raw, dict):
            value = raw.get("message_id") or raw.get("msg_id")
    return str(value or "")


def _build_inline_keypad(rows: list[list[tuple[str, str]]]) -> dict:
    """Build inline buttons with Rubka's official InlineBuilder."""
    from rubka.button import InlineBuilder

    builder = InlineBuilder()
    for row in rows:
        buttons = [builder.button_simple(button_id, label) for button_id, label in row]
        if buttons:
            builder.row(*buttons)
    return builder.build()


def _build_chat_keypad(rows: list[list[tuple[str, str]]]) -> dict:
    """Build reply keyboards with Rubka's official ChatKeypadBuilder."""
    from rubka.button import ChatKeypadBuilder

    builder = ChatKeypadBuilder()
    for row in rows:
        buttons = [builder.button(button_id, label) for button_id, label in row]
        if buttons:
            builder.row(*buttons)
    return builder.build(resize_keyboard=True, on_time_keyboard=False)


def _main_chat_keypad() -> dict:
    return _build_chat_keypad([
        [("support", "ارتباط با پشتیبانی")],
        [("help", "راهنما")],
    ])


def _cancel_chat_keypad() -> dict:
    return _build_chat_keypad([[("cancel", "لغو /cancel")]])


async def _send_text(bot, chat_id: str, text: str, **kwargs):
    if kwargs.get("chat_keypad") and "chat_keypad_type" not in kwargs:
        kwargs["chat_keypad_type"] = "New"
    return await _call_api(bot.send_message, chat_id=chat_id, text=_brand(text), **kwargs)


async def _profile(bot, event) -> dict:
    """Resolve a Rubika profile using documented chat identifiers, with sender fallback."""
    chat_id = str(getattr(event, "chat_id", "") or "")
    sender_id = _event_user_id(event)
    cache_key = chat_id or sender_id
    cached = _PROFILE_CACHE.get(cache_key)
    if cached and time.monotonic() - cached[0] < _PROFILE_TTL:
        return cached[1]

    # Rubka documents get_chat/get_username/get_name as chat_id based methods.
    # Private messages can expose distinct chat_id (b0...) and sender_id (u0...),
    # so try the actual chat first, then sender_id as a compatibility fallback.
    lookup_ids = []
    for candidate in (chat_id, sender_id):
        candidate = str(candidate or "").strip()
        if candidate and candidate not in lookup_ids:
            lookup_ids.append(candidate)

    chat = {}
    username = None
    first_name = ""
    last_name = ""
    title = ""

    for lookup_id in lookup_ids:
        try:
            result = await _call_api(bot.get_chat, lookup_id)
            data = _field(result, "data", result)
            candidate_chat = _field(data, "chat", None) or _field(data, "user", None) or data or {}
            if candidate_chat:
                chat = candidate_chat
                username = _field(chat, "username", None) or _field(chat, "user_name", None)
                first_name = _field(chat, "first_name", "") or ""
                last_name = _field(chat, "last_name", "") or ""
                title = _field(chat, "title", "") or ""
                if username or first_name or last_name or title:
                    break
        except Exception:
            logger.debug("Rubka get_chat lookup failed for %s", lookup_id, exc_info=True)

    if not username:
        for lookup_id in lookup_ids:
            try:
                username = await _call_api(bot.get_username, lookup_id)
                if username:
                    break
            except Exception:
                logger.debug("Rubka get_username failed for %s", lookup_id, exc_info=True)

    if not first_name and not title:
        for lookup_id in lookup_ids:
            try:
                display_name = await _call_api(bot.get_name, lookup_id)
                if display_name:
                    first_name = str(display_name)
                    break
            except Exception:
                logger.debug("Rubka get_name failed for %s", lookup_id, exc_info=True)

    if not isinstance(username, str):
        username = _field(username, "username", "") or _field(username, "user_name", "") or ""
    profile = {
        "username": str(username or "").strip().lstrip("@"),
        "first_name": str(first_name),
        "last_name": str(last_name),
        "title": str(title),
    }
    _PROFILE_CACHE[cache_key] = (time.monotonic(), profile)
    return profile


async def _is_owner(bot, event) -> bool:
    if not _is_private_event(event):
        return False
    chat_id = str(getattr(event, "chat_id", "") or "")
    author_id = _event_user_id(event)
    if author_id and author_id in _OWNER_IDS:
        if chat_id:
            _remember_owner_chat_id(chat_id)
        return True
    try:
        profile = await _profile(bot, event)
    except Exception:
        logger.warning("Could not verify Rubika owner profile", exc_info=True)
        return False
    username = profile.get("username", "").casefold()
    if username == OWNER_USERNAME:
        if author_id:
            _OWNER_IDS.add(author_id)
        # The private chat GUID is encrypted before it is saved in state JSON.
        if chat_id:
            _remember_owner_chat_id(chat_id)
        return True
    return False


async def _reply(event, text: str, **kwargs):
    return await _call_api(event.reply, _brand(text), **kwargs)


def _extract_url(text: str) -> str | None:
    match = YOUTUBE_LINK_RE.search(text or "")
    if not match:
        return None
    candidate = match.group(0).rstrip(".,!؟)]}")
    try:
        return normalize_youtube_url(candidate)
    except ValueError:
        return None


def _thumbnail_url(info: dict) -> str:
    thumbs = info.get("thumbnails") or []
    for item in reversed(thumbs):
        if isinstance(item, dict) and item.get("url"):
            return str(item["url"])
    return str(info.get("thumbnail") or "")


def _download_thumbnail(url: str, path: Path) -> bool:
    if not url:
        return False
    try:
        request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urlopen(request, timeout=20) as response, path.open("wb") as out:
            out.write(response.read(8 * 1024 * 1024))
        return path.is_file() and path.stat().st_size > 0
    except Exception:
        logger.info("Rubika thumbnail download failed", exc_info=True)
        return False


def _size_keyboard(key: str, sizes: dict[int, str], audio_sizes: dict[int, str]) -> dict:
    buttons: list[tuple[str, str]] = []
    for height in sorted(sizes, reverse=True):
        buttons.append((f"rbdl:v:{key}:{height}", f"{height}p | {sizes[height]}"[:64]))
    for rate in SUPPORTED_AUDIO_QUALITIES:
        buttons.append((f"rbdl:a:{key}:{rate}", f"MP3 {rate} kbps | {audio_sizes.get(rate, 'نامشخص')}"[:64]))
    rows = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
    return _build_inline_keypad(rows)


def _inline_button_count(keypad: dict, prefix: str) -> int:
    return sum(
        1 for row in (keypad or {}).get("rows", [])
        for button in row.get("buttons", [])
        if str(button.get("id", "")).startswith(prefix)
    )


async def _send_preview(bot, chat_id: str, info: dict, keypad) -> None:
    title = str(info.get("title") or "ویدیوی یوتیوب")
    duration = int(info.get("duration") or 0)
    minutes, seconds = divmod(max(0, duration), 60)
    text = f"**{title[:350]}**"
    if duration:
        text += f"\nمدت: {minutes}:{seconds:02d}"
    quality_count = _inline_button_count(keypad, "rbdl:v:")
    text += f"\nکیفیت‌های واقعی قابل دانلود: {quality_count} مورد."
    text += "\nفقط کیفیت‌های واقعی موجود در دکمه‌ها نمایش داده شده‌اند؛ یکی را انتخاب کن."
    thumb_url = _thumbnail_url(info)
    with tempfile.TemporaryDirectory(prefix="rubika-thumb-") as tmp:
        thumb_path = Path(tmp) / "thumbnail.jpg"
        if await asyncio.to_thread(_download_thumbnail, thumb_url, thumb_path):
            try:
                await _call_api(
                    bot.send_image,
                    chat_id=chat_id,
                    path=str(thumb_path),
                    text=_brand(text),
                    inline_keypad=keypad,
                )
                return
            except Exception:
                logger.exception("Rubika preview image send failed; sending text fallback")
    await _send_text(bot, chat_id, text, inline_keypad=keypad)


def _rubika_join_settings() -> tuple[str | None, str | None]:
    config = load_bot_config()
    channels = config.get("forced_join_channels") or {}
    links = config.get("forced_join_links") or {}
    channel = channels.get("rubika")
    # Backward compatibility: a legacy forced_join_channel is only a Rubika
    # channel when it is a Rubika GUID (c0...), never a Telegram @username.
    legacy = config.get("forced_join_channel")
    if not channel and isinstance(legacy, str) and legacy.startswith("c0"):
        channel = legacy
    return (str(channel) if channel else None, str(links.get("rubika") or "") or None)


async def _rubika_membership(bot, event) -> tuple[bool, str | None, str | None, bool]:
    channel, join_link = _rubika_join_settings()
    if not channel:
        return True, None, None, False

    chat_id = str(getattr(event, "chat_id", "") or "")
    user_id = _event_user_id(event) or chat_id
    if not chat_id and not user_id:
        return False, channel, join_link, True

    # Rubka reference: check_join(channel_username, chat_id). Some examples use
    # sender_id, so try chat_id first and sender_id only as a compatibility fallback.
    candidates = []
    for candidate in (chat_id, user_id):
        candidate = str(candidate or "").strip()
        if candidate and candidate not in candidates:
            candidates.append(candidate)

    last_error = None
    for candidate in candidates:
        try:
            result = await _call_api(bot.check_join, channel, candidate)
            if isinstance(result, dict):
                result = _field(result, "is_joined", _field(result, "joined", _field(result, "is_member", False)))
            if bool(result):
                await asyncio.to_thread(record_platform_membership, "rubika", user_id, True, channel)
                return True, channel, join_link, False
        except Exception as exc:
            last_error = exc
            logger.debug("Rubka check_join failed for identifier %s", candidate, exc_info=True)

    if last_error is not None:
        logger.error("Rubka required-membership check failed for chat/user identifiers: %s", last_error)
    await asyncio.to_thread(record_platform_membership, "rubika", user_id, False, channel)
    return False, channel, join_link, last_error is not None


async def _prompt_rubika_join(bot, chat_id: str, channel: str | None, join_link: str | None, error: bool = False) -> None:
    if error:
        text = "بررسی عضویت در کانال فعلاً ناموفق بود. مطمئن شو ربات در کانال دسترسی لازم را دارد و دوباره تلاش کن."
    else:
        text = "برای استفاده از دانلودر ابتدا عضو کانال زیر شو و سپس دکمه بررسی عضویت را بزن."
    if join_link:
        text += "\n\nلینک عضویت: " + join_link
    elif channel:
        text += "\n\nشناسه کانال: " + channel
    keypad = _build_inline_keypad([[ ("rbjoin:check", "بررسی عضویت") ]])
    await _send_text(bot, chat_id, text, inline_keypad=keypad)


async def _handle_link(bot, event, url: str) -> None:
    chat_id = str(getattr(event, "chat_id", "") or "")
    author_id = _event_user_id(event) or chat_id
    if not chat_id or not author_id or not url or not _is_private_event(event):
        return
    joined, channel, join_link, join_error = await _rubika_membership(bot, event)
    if not joined and channel:
        await _prompt_rubika_join(bot, chat_id, channel, join_link, join_error)
        return
    try:
        profile = await _profile(bot, event)
    except Exception:
        profile = {"username": "", "first_name": "", "last_name": ""}
    status = await _reply(event, "در حال دریافت اطلاعات و کیفیت‌های واقعی ویدیو…")
    try:
        info = await asyncio.to_thread(extract_video_info, url)
        sizes = estimate_quality_sizes(info)
        audio_sizes = estimate_audio_sizes(info)
        await asyncio.to_thread(cache_platform_video, "rubika", url, info, sizes)
        key = uuid.uuid4().hex[:10]
        _PENDING[key] = {
            "chat_id": chat_id,
            "author_id": author_id,
            "url": url,
            "title": str(info.get("title") or "ویدیوی یوتیوب"),
            "description": str(info.get("description") or ""),
            "sizes": sizes,
            "created": time.monotonic(),
            "processing": False,
            "username": profile.get("username") or "",
            "name": " ".join(x for x in [profile.get("first_name"), profile.get("last_name")] if x).strip() or "کاربر روبیکا",
        }
        cutoff = time.monotonic() - 3 * 60 * 60
        for old_key in [k for k, value in _PENDING.items() if value.get("created", 0) < cutoff]:
            _PENDING.pop(old_key, None)
        keypad = _size_keyboard(key, sizes, audio_sizes)
        await _send_preview(bot, chat_id, info, keypad)
        status_data = _field(status, "data", status)
        status_message_id = _field(status_data, "message_id", None)
        if status_message_id:
            try:
                await _call_api(bot.delete_message, chat_id=chat_id, message_id=str(status_message_id))
            except Exception:
                logger.debug("Could not remove Rubika metadata status message", exc_info=True)
    except Exception as exc:
        logger.exception("Rubika YouTube metadata error")
        await _reply(event, friendly_download_error(exc))


def _support_chat_keypad() -> dict:
    return _main_chat_keypad()


def _support_confirmation_keypad(key: str) -> dict:
    return _build_inline_keypad([[
        (f"rbsup:send:{key}", "ارسال برای بررسی"),
        (f"rbsup:cancel:{key}", "انصراف"),
    ]])


async def _start_support(bot, event) -> None:
    chat_id = str(getattr(event, "chat_id", "") or "")
    author_id = _event_user_id(event) or chat_id
    if not chat_id or not _is_private_event(event):
        await _reply(event, "ارتباط با پشتیبانی فقط در پیوی ربات امکان‌پذیر است.")
        return
    _SUPPORT_WAITING[chat_id] = {"author_id": author_id, "created": time.monotonic()}
    await _send_text(
        bot, chat_id,
        "متن، تصویر یا ویدیوی موردنظرت را ارسال کن تا برای پشتیبانی بفرستم.\nبرای لغو، /cancel را بفرست.",
        chat_keypad=_cancel_chat_keypad(),
    )


async def _receive_support_content(bot, event, waiting: dict) -> bool:
    chat_id = str(getattr(event, "chat_id", "") or "")
    author_id = _event_user_id(event) or chat_id
    text = str(getattr(event, "text", "") or "").strip()

    # Rubka Message exposes File.file_name/file_id and derives is_photo/is_video
    # from the extension. Read both typed properties and raw API fields safely.
    file_obj = getattr(event, "file", None)
    raw_file = _field(getattr(event, "raw_data", None), "file", None)
    file_name = str(
        _field(file_obj, "file_name", "")
        or _field(raw_file, "file_name", "")
    ).casefold()
    file_type = str(getattr(event, "file_type", "") or "").casefold()
    if file_type not in {"image", "video"}:
        is_image = bool(getattr(event, "is_photo", False) or getattr(event, "is_image", False))
        is_video = bool(getattr(event, "is_video", False))
        if not is_image and not is_video:
            is_image = file_name.endswith((".jpg", ".jpeg", ".png", ".gif", ".webp"))
            is_video = file_name.endswith((".mp4", ".mov", ".avi", ".mkv", ".webm"))
        if is_image:
            file_type = "image"
        elif is_video:
            file_type = "video"
    is_media = file_type in {"image", "video"}
    if not (text and not text.startswith("/") or is_media):
        await _reply(event, "فقط متن، تصویر یا ویدیو قابل ارسال است. برای لغو /cancel را بفرست.")
        return True
    if waiting.get("author_id") and author_id and waiting["author_id"] != author_id:
        return True
    source_message_id = _message_id(event)
    if not source_message_id:
        await _reply(event, "شناسه پیام دریافت نشد؛ لطفاً محتوایت را یک‌بار دیگر ارسال کن.")
        return True
    key = uuid.uuid4().hex[:12]
    profile = {}
    try:
        profile = await _profile(bot, event)
    except Exception:
        pass
    _SUPPORT_PENDING[key] = {
        "chat_id": chat_id,
        "author_id": author_id,
        "message_id": source_message_id,
        "text": text[:500],
        "file_type": file_type,
        "username": profile.get("username") or "",
        "name": " ".join(x for x in [profile.get("first_name"), profile.get("last_name")] if x).strip() or profile.get("title") or "کاربر روبیکا",
        "created": time.monotonic(),
    }
    _SUPPORT_WAITING.pop(chat_id, None)
    await _send_text(
        bot, chat_id,
        "محتوای شما آماده ارسال برای بررسی پشتیبانی است. ارسال شود؟",
        inline_keypad=_support_confirmation_keypad(key),
        chat_keypad=_support_chat_keypad(),
    )
    return True


async def _handle_support_callback(bot, event, button_id: str) -> bool:
    parts = (button_id or "").split(":")
    if len(parts) != 3 or parts[0] != "rbsup" or parts[1] not in {"send", "cancel"}:
        return False
    key = parts[2]
    pending = _SUPPORT_PENDING.get(key)
    chat_id = str(getattr(event, "chat_id", "") or "")
    author_id = _event_user_id(event) or chat_id
    if not pending or pending.get("chat_id") != chat_id:
        await _send_text(bot, chat_id, "این دکمه منقضی شده یا متعلق به گفتگوی دیگری است.")
        return True
    if time.monotonic() - float(pending.get("created", 0)) > 3 * 60 * 60:
        _SUPPORT_PENDING.pop(key, None)
        await _send_text(bot, chat_id, "مهلت این درخواست تمام شده است؛ لطفاً دوباره از ارتباط با پشتیبانی استفاده کن.")
        return True
    if pending.get("author_id") and author_id and pending["author_id"] != author_id:
        await _send_text(bot, chat_id, "این دکمه برای درخواست کاربر دیگری است.")
        return True
    if parts[1] == "cancel":
        _SUPPORT_PENDING.pop(key, None)
        await _send_text(bot, chat_id, "درخواست پشتیبانی لغو شد.\nمی‌توانی لینک جدید یا درخواست دیگری بفرستی.", chat_keypad=_support_chat_keypad())
        return True

    if pending.get("processing"):
        await _send_text(bot, chat_id, "درخواست شما در حال ارسال است؛ لطفاً صبر کن.")
        return True
    owner_chat_id = _get_owner_chat_id()
    if not owner_chat_id:
        await _send_text(bot, chat_id, "مالک هنوز پیوی ربات روبیکا را فعال نکرده است. مالک باید یک‌بار /start را در روبیکا بفرستد.")
        return True
    pending["processing"] = True
    header = (
        "📩 درخواست جدید پشتیبانی روبیکا\n"
        f"نام: {pending.get('name', 'کاربر روبیکا')}\n"
        f"نام کاربری: @{pending.get('username') or 'ندارد'}\n"
        f"نوع محتوا: {pending.get('file_type') or 'متن'}\n"
        f"متن: {pending.get('text') or 'محتوای پیوست‌شده در پیام بعدی است.'}"
    )
    try:
        # Rubka signature: forward_message(from_chat_id, message_id, to_chat_id).
        await _call_api(bot.forward_message, pending["chat_id"], pending["message_id"], owner_chat_id)
        # Keep the branded metadata message last, directly under the forwarded content.
        await _send_text(bot, owner_chat_id, header)
    except Exception:
        pending["processing"] = False
        logger.exception("Rubika support forwarding failed")
        await _send_text(bot, chat_id, "ارسال درخواست انجام نشد. لطفاً دوباره تلاش کن؛ محتوایت حذف نشده است.")
        return True
    _SUPPORT_PENDING.pop(key, None)
    await _send_text(
        bot, chat_id,
        "✅ درخواستت برای پشتیبانی ارسال شد. می‌توانی پیام یا لینک جدید بفرستی.",
        chat_keypad=_support_chat_keypad(),
    )
    return True


async def _handle_rubika_channel_command(bot, event, text: str) -> bool:
    """Manage the same data/bot_config.json used by Telegram and its one watcher."""
    command, _, rest = text.partition(" ")
    command = command.casefold()
    if command not in {"/addchannel", "/channels", "/delchannel"}:
        return False
    if not await _is_owner(bot, event):
        await _reply(event, "این دستور فقط برای مالک ربات فعال است.")
        return True
    config = await asyncio.to_thread(load_bot_config)
    channels = config.setdefault("channels", [])
    if command == "/addchannel":
        args = rest.split()
        if len(args) != 2:
            await _reply(event, "فرمت: /addchannel @Handle slug\nنمونه: /addchannel @Barbari barbari")
            return True
        reference, slug = args[0], args[1].lower()
        if any(item.get("slug") == slug for item in channels):
            await _reply(event, "این نام پوشه قبلاً ثبت شده است.")
            return True
        try:
            resolved = await asyncio.to_thread(resolve_channel, reference)
            channels.append({
                "handle": reference if reference.startswith("@") else resolved.get("title", reference),
                "slug": slug,
                "channel_id": resolved["channel_id"],
                "last_video_id": resolved["last_video_id"],
                "title": resolved.get("title", reference),
            })
            ok, detail = await asyncio.to_thread(save_bot_config, config)
            await _reply(event, f"{('✅' if ok else '⚠️')} کانال به تنظیم مشترک تلگرام و روبیکا اضافه شد.\n{detail[:350]}")
        except Exception as exc:
            logger.exception("Rubika addchannel failed")
            await _reply(event, "ثبت کانال ناموفق بود: " + str(exc)[:500])
        return True
    if command == "/channels":
        if not channels:
            await _reply(event, "هیچ کانالی ثبت نشده است.")
        else:
            lines = ["کانال‌های مشترک تلگرام و روبیکا:"]
            for item in channels:
                lines.append(f"• {item.get('handle', '')} — {item.get('slug', '')} — آخرین ویدیو: {item.get('last_video_id', '-')}")
            await _reply(event, "\n".join(lines))
        return True
    slug = rest.strip().lower()
    if not slug:
        await _reply(event, "فرمت: /delchannel barbari")
        return True
    before = len(channels)
    config["channels"] = [item for item in channels if item.get("slug") != slug]
    if len(config["channels"]) == before:
        await _reply(event, "کانالی با این نام پیدا نشد.")
        return True
    ok, detail = await asyncio.to_thread(save_bot_config, config)
    await _reply(event, f"{('✅' if ok else '⚠️')} کانال از تنظیم مشترک حذف شد.\n{detail[:350]}")
    return True


async def _download_choice(bot, event) -> None:
    button_id = _callback_button_id(event)
    parts = button_id.split(":")
    if len(parts) != 4 or parts[0] != "rbdl" or parts[1] not in {"v", "a"}:
        return
    chat_id = str(getattr(event, "chat_id", "") or "")
    author_id = _event_user_id(event) or chat_id
    if not chat_id or not _is_private_event(event):
        return
    joined, channel, join_link, join_error = await _rubika_membership(bot, event)
    if not joined and channel:
        await _prompt_rubika_join(bot, chat_id, channel, join_link, join_error)
        return
    media_type = "video" if parts[1] == "v" else "audio"
    key = parts[2]
    try:
        selected = int(parts[3])
    except ValueError:
        await _send_text(bot, chat_id, "کیفیت انتخاب‌شده معتبر نیست.")
        return
    request = _PENDING.get(key)
    if not request or time.monotonic() - request.get("created", 0) > 3 * 60 * 60:
        await _send_text(bot, chat_id, "این پیش‌نمایش منقضی شده است؛ لینک را دوباره بفرست.")
        return
    if chat_id != request["chat_id"] or (author_id and author_id != request["author_id"]):
        await _send_text(bot, chat_id, "این دکمه متعلق به درخواست کاربر دیگری است.")
        return
    if request.get("processing"):
        await _send_text(bot, chat_id, "این دانلود قبلاً شروع شده است؛ لطفاً صبر کن.")
        return
    if media_type == "video" and selected not in request.get("sizes", {}):
        await _send_text(bot, chat_id, "این کیفیت در فهرست واقعی ویدیو نیست؛ لینک را دوباره ارسال کن.")
        return
    if media_type == "audio" and selected not in SUPPORTED_AUDIO_QUALITIES:
        await _send_text(bot, chat_id, "کیفیت صوت باید 128 یا 320 باشد.")
        return
    request["processing"] = True
    await _send_text(bot, chat_id, "⏳ در حال دانلود و آماده‌سازی فایل…")
    try:
        with tempfile.TemporaryDirectory(prefix="rubika-youtube-") as tmp:
            if media_type == "video":
                output = await asyncio.to_thread(download_video, request["url"], selected, tmp)
                quality_label = f"{selected}p"
            else:
                output = await asyncio.to_thread(download_audio, request["url"], tmp, selected)
                quality_label = f"MP3 {selected} kbps"
            requester_username = request.get("username") or "RubikaUser"
            saved_path, record, pushed, detail = await asyncio.to_thread(
                append_main_download,
                output,
                title=request["title"],
                url=request["url"],
                requester_username=requester_username,
                requester_name=request.get("name") or "کاربر روبیکا",
                quality=quality_label,
                media_type=media_type,
                description=request.get("description", ""),
                platform="rubika",
            )
            caption = _brand(f"{request['title'][:350]}\nکیفیت: {quality_label}")
            # Rubka 8.1.13 documents send_document(path=...) for generic files.
            # MP4 and MP3 are sent as generic files with their original names.
            # Rubka 8.1.13 documents send_document(path=...), not send_video(video=...).
            await _call_api(
                bot.send_document,
                chat_id=chat_id,
                path=str(saved_path),
                text=caption[:2000],
                file_name=Path(saved_path).name,
            )
            await _send_text(bot, chat_id, "✅ فایل ارسال شد. می‌توانید لینک جدید ارسال کنید.")
            if not pushed:
                await _send_text(bot, chat_id, "⚠️ ارسال انجام شد، اما ذخیره دائمی در مخزن اصلی ناموفق بود: " + detail[:300])
        _PENDING.pop(key, None)
    except Exception as exc:
        logger.exception("Rubika download/send failed")
        request["processing"] = False
        await _send_text(bot, chat_id, "❌ دانلود ناموفق بود: " + friendly_download_error(exc)[:700])


def _broadcast_confirmation_keypad(key: str) -> dict:
    return _build_inline_keypad([[
        (f"rbbroadcast:send:{key}", "تأیید و ارسال"),
        (f"rbbroadcast:cancel:{key}", "لغو"),
    ]])


async def _handle_broadcast_callback(bot, event, button_id: str) -> bool:
    parts = (button_id or "").split(":")
    if len(parts) != 3 or parts[0] != "rbbroadcast" or parts[1] not in {"send", "cancel"}:
        return False
    key = parts[2]
    pending = _BROADCAST_PENDING.get(key)
    chat_id = str(getattr(event, "chat_id", "") or "")
    if not pending or pending.get("owner_chat_id") != chat_id:
        await _send_text(bot, chat_id, "این درخواست ارسال همگانی منقضی شده یا معتبر نیست.")
        return True
    if not await _is_owner(bot, event):
        await _send_text(bot, chat_id, "این دکمه فقط برای مالک فعال است.")
        return True
    if parts[1] == "cancel":
        _BROADCAST_PENDING.pop(key, None)
        await _send_text(bot, chat_id, "ارسال همگانی لغو شد.", chat_keypad=_main_chat_keypad())
        return True
    if pending.get("processing"):
        await _send_text(bot, chat_id, "ارسال همگانی در حال اجراست؛ لطفاً صبر کن.")
        return True
    pending["processing"] = True
    state = load_platform_state("rubika")
    recipients = set()
    for user in (state.get("users") or {}).values():
        encrypted = user.get("chat_id_encrypted") if isinstance(user, dict) else None
        target = _decrypt_owner_chat_id(str(encrypted)) if encrypted else None
        if target and target != chat_id:
            recipients.add(target)
    sent = failed = 0
    for target in sorted(recipients):
        try:
            await _call_api(bot.forward_message, chat_id, pending["message_id"], target)
            await _send_text(bot, target, "✨️ TLP Downloader Bot")
            sent += 1
        except Exception:
            failed += 1
            logger.debug("Rubika broadcast failed for a recipient", exc_info=True)
        await asyncio.sleep(0.04)
    _BROADCAST_PENDING.pop(key, None)
    await _send_text(bot, chat_id, f"ارسال همگانی تمام شد.\n✅ موفق: {sent}\n❌ ناموفق: {failed}", chat_keypad=_main_chat_keypad())
    return True


def build_rubika_bot(token: str):
    try:
        from rubka import Robot
    except ModuleNotFoundError as exc:
        missing = exc.name or "نامشخص"
        if missing == "PIL":
            detail = "وابستگی Pillow نصب نیست؛ Pillow>=10.0.0 را در requirements.txt قرار بده."
        else:
            detail = f"ماژول وابسته {missing} نصب نیست؛ نصب Rubka==8.1.13 و وابستگی‌های requirements.txt را بررسی کن."
        raise RuntimeError(detail) from exc
    except ImportError as exc:
        raise RuntimeError(f"بارگذاری Rubka 8.1.13 ناموفق بود: {exc}") from exc

    # Use Rubka's async Robot. Its official on_message(commands=...) and
    # on_callback() decorators are used directly; no MAXRubika event adapters.
    bot = Robot(
        token=token,
        safeSendMode=True,
        max_cache_size=4000,
        max_msg_age=300,
        parse_mode="Markdown",
        retries=3,
        retry_delay=0.8,
    )

    @bot.on_message(commands=["start"])
    async def start_handler(bot, event):
        chat_id = str(getattr(event, "chat_id", "") or "")
        author_id = _event_user_id(event) or chat_id
        if author_id and chat_id and _is_private_event(event):
            await asyncio.to_thread(_record_rubika_user, author_id, chat_id)
        if _is_private_event(event):
            try:
                await _is_owner(bot, event)
            except Exception:
                logger.exception("Could not remember Rubika owner on /start")
        await _send_text(
            bot,
            str(getattr(event, "chat_id", "")),
            "سلام! لینک یوتیوب را بفرست تا تصویر و کیفیت‌های واقعی آن را نمایش بدهم.\nبرای ارتباط با پشتیبانی از دکمه پایین استفاده کن.",
            chat_keypad=_main_chat_keypad(),
        )

    @bot.on_message(commands=["rubikadiag"])
    async def rubikadiag_handler(bot, event):
        if not await _is_owner(bot, event):
            await _reply(event, "این دستور فقط برای مالک ربات فعال است.")
            return
        try:
            from importlib.metadata import version as package_version
            from rubka import Robot as _Robot
            from rubka.button import InlineBuilder, ChatKeypadBuilder
            from PIL import Image as _PILImage

            inline_builder = InlineBuilder()
            inline = inline_builder.row(
                inline_builder.button_simple("rubikadiag", "آزمایش")
            ).build()
            chat_builder = ChatKeypadBuilder()
            chat = chat_builder.row(
                chat_builder.button("rubikadiag", "آزمایش")
            ).build()
            if not inline.get("rows") or not chat.get("rows"):
                raise RuntimeError("ساختار یکی از کی‌پدها خالی است.")
            me = await _call_api(bot.get_me)
            api_status = str(_field(me, "status", "نامشخص"))
            if api_status != "OK":
                raise RuntimeError(f"پاسخ getMe روبیکا: {api_status}")
            installed = package_version("Rubka")
            await _reply(
                event,
                "✅ آزمایش Rubka موفق بود.\n"
                f"نسخه: {installed}\n"
                f"getMe: {api_status}\n"
                "InlineBuilder: سالم\n"
                "ChatKeypadBuilder: سالم\n"
                "Pillow: سالم"
            )
        except Exception as exc:
            logger.exception("Rubka SDK diagnostic failed")
            await _reply(event, "❌ آزمایش Rubka ناموفق بود: " + str(exc)[:500])

    @bot.on_message(commands=["TLPhelp", "tlphelp"])
    async def help_owner_handler(bot, event):
        if not await _is_owner(bot, event):
            await _reply(event, "این دستور فقط برای مالک ربات فعال است.")
            return
        await _reply(event,
            "**راهنمای مالک TLP در روبیکا**\n\n"
            "/start — شروع و نمایش کیبورد\n"
            "/status — آمار کاربران و دانلودها\n"
            "/TLPhelp — راهنمای مالک\n"
            "/sender — ارسال همگانی متن/عکس/ویدیو به کاربران ثبت‌شده\n"
            "/testallfile — آزمایش خواندن/نوشتن مخزن All-file\n"
            "/testbuttons — آزمایش زنده دکمه‌های شیشه‌ای روبیکا\n"
            "/setjoin c0... [لینک] — تنظیم عضویت اجباری روبیکا\n"
            "/unsetjoin — غیرفعال‌کردن عضویت اجباری روبیکا\n"
            "/joinstatus — نمایش وضعیت عضویت اجباری دو پلتفرم\n"
            "/addchannel @Handle slug — افزودن کانال مشترک یوتیوب\n"
            "/channels — نمایش کانال‌های مشترک\n"
            "/delchannel slug — حذف کانال\n"
            "/checkchannels — درخواست بررسی فوری کانال‌های مشترک\n"
            "ارتباط با پشتیبانی — ثبت پیام، عکس یا ویدیو برای مالک\n"
            "/cancel — لغو عملیات جاری\n"
            "ارسال لینک یوتیوب — نمایش پیش‌نمایش و کیفیت‌های واقعی\n"
            "MP3 — کیفیت‌های 128 و 320 kbps\n\n"
            "مالک: @Lord_Phantom")

    @bot.on_message(commands=["status"])
    async def status_owner_handler(bot, event):
        if not await _is_owner(bot, event):
            await _reply(event, "این دستور فقط برای مالک ربات فعال است.")
            return
        state = await asyncio.to_thread(load_platform_state, "rubika")
        stats = state.get("stats", {})
        config = await asyncio.to_thread(load_bot_config)
        now = datetime.now(ZoneInfo("Asia/Tehran"))
        jalali = jdatetime.datetime.fromgregorian(datetime=now.replace(tzinfo=None)).strftime("%Y/%m/%d - %H:%M")
        videos = int(stats.get("video_downloads", 0)) + int(config.get("channel_archived_count", 0))
        audios = int(stats.get("audio_downloads", 0))
        users = int(stats.get("users", 0))
        forced = (config.get("forced_join_channels") or {}).get("rubika") or "غیرفعال"
        await _reply(event, f"**وضعیت ربات روبیکا**\n\n👥 کاربران ثبت‌شده: {users}\n🎬 ویدیوها: {videos}\n🎵 صوت‌ها: {audios}\n📦 کل دانلودها: {int(stats.get('downloads', 0))}\n📺 کانال‌های تحت‌نظر: {len(config.get('channels', []))}\n🔒 عضویت اجباری روبیکا: {forced}\n🕒 {jalali}")

    @bot.on_message(commands=["setjoin"])
    async def setjoin_handler(bot, event):
        if not await _is_owner(bot, event):
            await _reply(event, "این دستور فقط برای مالک ربات فعال است.")
            return
        args = str(getattr(event, "text", "") or "").split()
        if len(args) not in {2, 3} or not re.fullmatch(r"c0[A-Za-z0-9_-]{20,40}", args[1]):
            await _reply(event, "فرمت: /setjoin c0CHANNELGUID [https://rubika.ir/ChannelHandle]\nشناسه کانال روبیکا باید با c0 شروع شود.")
            return
        channel = args[1]
        join_link = args[2] if len(args) == 3 and args[2].startswith("https://") else None
        try:
            await _call_api(bot.get_chat, channel)
        except Exception as exc:
            await _reply(event, "کانال روبیکا پیدا نشد یا ربات به آن دسترسی ندارد. ربات را در کانال ادمین کن.\n" + str(exc)[:250])
            return
        config = await asyncio.to_thread(load_bot_config)
        config.setdefault("forced_join_channels", {})["rubika"] = channel
        if join_link:
            config.setdefault("forced_join_links", {})["rubika"] = join_link
        else:
            config.setdefault("forced_join_links", {}).pop("rubika", None)
        ok, detail = await asyncio.to_thread(save_bot_config, config)
        await _reply(event, f"{'✅' if ok else '⚠️'} عضویت اجباری روبیکا روی {channel} تنظیم شد.\n{detail[:300]}")

    @bot.on_message(commands=["unsetjoin"])
    async def unsetjoin_handler(bot, event):
        if not await _is_owner(bot, event):
            await _reply(event, "این دستور فقط برای مالک ربات فعال است.")
            return
        config = await asyncio.to_thread(load_bot_config)
        config.setdefault("forced_join_channels", {}).pop("rubika", None)
        config.setdefault("forced_join_links", {}).pop("rubika", None)
        ok, detail = await asyncio.to_thread(save_bot_config, config)
        await _reply(event, f"عضویت اجباری روبیکا غیرفعال شد.\n{detail[:300]}")

    @bot.on_message(commands=["joinstatus"])
    async def joinstatus_handler(bot, event):
        if not await _is_owner(bot, event):
            await _reply(event, "این دستور فقط برای مالک ربات فعال است.")
            return
        config = await asyncio.to_thread(load_bot_config)
        channels = config.get("forced_join_channels") or {}
        telegram = channels.get("telegram") or config.get("forced_join_channel") or "غیرفعال"
        rubika = channels.get("rubika") or "غیرفعال"
        await _reply(event, f"عضویت اجباری\nتلگرام: {telegram}\nروبیکا: {rubika}")

    @bot.on_message(commands=["testbuttons"])
    async def testbuttons_handler(bot, event):
        if not await _is_owner(bot, event):
            await _reply(event, "این دستور فقط برای مالک ربات فعال است.")
            return
        keypad = _build_inline_keypad([[("rbtst:ping", "✅ آزمایش کلیک دکمه")]])
        await _send_text(
            bot,
            str(getattr(event, "chat_id", "") or ""),
            "روی دکمه شیشه‌ای زیر بزن. اگر Callback درست برسد، پیام تأیید دریافت می‌کنی.",
            inline_keypad=keypad,
        )

    @bot.on_message(commands=["testallfile"])
    async def testallfile_handler(bot, event):
        if not await _is_owner(bot, event):
            await _reply(event, "این دستور فقط برای مالک ربات فعال است.")
            return
        await _reply(event, "در حال آزمایش اتصال، ساخت فایل و Push به مخزن All-file…")
        try:
            ok, detail = await asyncio.to_thread(test_all_file_connection)
        except Exception as exc:
            logger.exception("Rubika All-file test failed")
            ok, detail = False, str(exc)
        await _reply(event, f"{'✅ آزمایش موفق بود.' if ok else '❌ آزمایش ناموفق بود.'}\n{detail[:600]}")

    @bot.on_message(commands=["checkchannels"])
    async def checkchannels_handler(bot, event):
        if not await _is_owner(bot, event):
            await _reply(event, "این دستور فقط برای مالک ربات فعال است.")
            return
        request_channels_check()
        await _reply(event, "درخواست بررسی فوری ثبت شد؛ watcher مشترک تلگرام/روبیکا آن را بدون اجرای watcher دوم انجام می‌دهد.")

    @bot.on_message(commands=["sender"])
    async def sender_handler(bot, event):
        if not await _is_owner(bot, event):
            await _reply(event, "این دستور فقط برای مالک ربات فعال است.")
            return
        chat_id = str(getattr(event, "chat_id", "") or "")
        _BROADCAST_WAITING.add(chat_id)
        await _send_text(bot, chat_id, "محتوای پیام همگانی (متن، عکس یا ویدیو) را بفرست. برای لغو /cancel را ارسال کن.", chat_keypad=_cancel_chat_keypad())

    @bot.on_callback()
    async def callback_handler(bot, event):
        button_id = _callback_button_id(event)
        logger.info(
            "Rubika callback received: update_type=%s button_id=%s chat_id=%s",
            getattr(event, "update_type", None), button_id, getattr(event, "chat_id", None),
        )
        if await _handle_support_callback(bot, event, button_id):
            return
        if await _handle_broadcast_callback(bot, event, button_id):
            return
        if button_id == "rbjoin:check":
            joined, channel, join_link, join_error = await _rubika_membership(bot, event)
            if joined:
                await _send_text(bot, str(getattr(event, "chat_id", "") or ""), "✅ عضویت تأیید شد. حالا لینک یوتیوب را دوباره بفرست.")
            else:
                await _prompt_rubika_join(bot, str(getattr(event, "chat_id", "") or ""), channel, join_link, join_error)
            return
        if button_id == "rbtst:ping":
            await _send_text(
                bot,
                str(getattr(event, "chat_id", "") or ""),
                "✅ Callback دکمه شیشه‌ای روبیکا سالم دریافت شد.",
            )
            return
        if button_id.startswith("rbdl:"):
            await _download_choice(bot, event)
            return
        logger.warning(
            "Rubika callback was received but button ID was not recognized: update_type=%s aux_data=%r payload=%r",
            getattr(event, "update_type", None),
            getattr(event, "aux_data", None),
            getattr(event, "callback_payload", None),
        )
        chat_id = str(getattr(event, "chat_id", "") or "")
        if chat_id:
            await _send_text(bot, chat_id, "دکمه شناسایی نشد. لطفاً لینک را دوباره ارسال کن.")

    @bot.on_message()
    async def message_handler(bot, event):
        # Rubka on_message handles incoming NewMessage updates.
        text = str(getattr(event, "text", "") or "").strip()
        chat_id = str(getattr(event, "chat_id", "") or "")
        if not chat_id or not _is_private_event(event):
            return
        author_id = _event_user_id(event) or chat_id
        if author_id and text.casefold() != "/start":
            try:
                await asyncio.to_thread(_record_rubika_user, author_id, chat_id)
            except Exception:
                logger.exception("Could not update Rubika user statistics")

        if text.casefold() in {"ارتباط با پشتیبانی", "پشتیبانی"}:
            await _start_support(bot, event)
            return
        if text.casefold() in {"راهنما", "/help"}:
            await _reply(event, "لینک ویدیوی یوتیوب را ارسال کن. ابتدا تصویر، عنوان و کیفیت‌های واقعی موجود نمایش داده می‌شود. برای ارتباط با پشتیبانی دکمه پایین را بزن.")
            return
        if text.casefold() in {"/cancel", "لغو /cancel", "لغو"}:
            _BROADCAST_WAITING.discard(chat_id)
            _SUPPORT_WAITING.pop(chat_id, None)
            for key, pending in list(_SUPPORT_PENDING.items()):
                if pending.get("chat_id") == chat_id:
                    _SUPPORT_PENDING.pop(key, None)
            await _send_text(bot, chat_id, "عملیات جاری لغو شد.\nمی‌توانی لینک یا درخواست جدید بفرستی.", chat_keypad=_main_chat_keypad())
            return

        if chat_id in _BROADCAST_WAITING:
            if text.startswith("/"):
                await _send_text(bot, chat_id, "لطفاً محتوای پیام همگانی را بفرست یا /cancel را ارسال کن.")
                return
            message_id = _message_id(event)
            if not message_id:
                await _send_text(bot, chat_id, "شناسه پیام دریافت نشد؛ دوباره ارسال کن یا /cancel را بزن.")
                return
            key = uuid.uuid4().hex[:12]
            _BROADCAST_WAITING.discard(chat_id)
            _BROADCAST_PENDING[key] = {"owner_chat_id": chat_id, "message_id": message_id, "created": time.monotonic(), "processing": False}
            await _send_text(bot, chat_id, "این محتوا برای کاربران ثبت‌شده ارسال شود؟", inline_keypad=_broadcast_confirmation_keypad(key))
            return

        waiting = _SUPPORT_WAITING.get(chat_id)
        if waiting:
            await _receive_support_content(bot, event, waiting)
            return

        if text.startswith("/"):
            if await _handle_rubika_channel_command(bot, event, text):
                return
            return
        url = _extract_url(text)
        if url:
            await _handle_link(bot, event, url)

    return bot


def start_rubika_bot() -> threading.Thread | None:
    token = (os.getenv("RUBIKA_TOKEN") or "").strip()
    if not token:
        logger.warning("RUBIKA_TOKEN تنظیم نشده است؛ فقط تلگرام اجرا می‌شود.")
        return None

    # Validate the exact Rubka SDK surface before spawning the worker. This
    # catches transitive import errors (for example missing Pillow) accurately.
    try:
        from importlib.metadata import version as package_version
        from rubka import Robot as _Robot
        from rubka.button import InlineBuilder, ChatKeypadBuilder
        from PIL import Image as _PILImage

        inline_builder = InlineBuilder()
        inline_probe = inline_builder.row(
            inline_builder.button_simple("preflight", "test")
        ).build()
        chat_builder = ChatKeypadBuilder()
        chat_probe = chat_builder.row(
            chat_builder.button("preflight", "test")
        ).build()
        if not inline_probe.get("rows") or not chat_probe.get("rows"):
            raise RuntimeError("Rubka keyboard builders returned an empty structure.")
        installed_version = package_version("Rubka")
        logger.info(
            "Rubka SDK preflight passed: version=%s InlineBuilder=OK ChatKeypadBuilder=OK Pillow=OK",
            installed_version,
        )
        if installed_version != "8.1.13":
            logger.warning("Expected Rubka 8.1.13 but found %s", installed_version)
    except ModuleNotFoundError as exc:
        missing = exc.name or "نامشخص"
        if missing == "PIL":
            detail = "Pillow نصب نشده است؛ Pillow>=10.0.0 را در requirements.txt بررسی کن."
        else:
            detail = f"ماژول وابسته {missing} نصب نشده است؛ requirements.txt را بررسی کن."
        raise RuntimeError(detail) from exc
    except Exception as exc:
        raise RuntimeError(f"آزمون اولیه کتابخانه Rubka ناموفق بود: {exc}") from exc

    def runner():
        bot = None
        try:
            bot = build_rubika_bot(token)

            async def serve():
                try:
                    # Authenticate before polling, using the same asyncio loop and
                    # aiohttp session that will be used by bot.run().
                    me = await _call_api(bot.get_me)
                    status = str(_field(me, "status", "نامشخص"))
                    if status != "OK":
                        raise RuntimeError(f"Rubika getMe failed: {status}; response={str(me)[:500]}")
                    logger.info("Rubika getMe authentication succeeded.")

                    # Rubka's official async Robot.run() returns a Task when called
                    # inside an active loop. Await that Task; do not create a second loop.
                    result = bot.run(sleep_time=0.15)
                    if inspect.isawaitable(result):
                        await result
                finally:
                    close_method = getattr(bot, "close", None)
                    if close_method:
                        close_result = close_method()
                        if inspect.isawaitable(close_result):
                            await close_result

            asyncio.run(serve())
        except Exception:
            logger.exception("Rubka bot stopped with an error; Telegram remains active")

    thread = threading.Thread(target=runner, name="rubka-bot", daemon=True)
    thread.start()
    logger.info("Rubka bot thread started for @%s", OWNER_USERNAME)
    return thread
