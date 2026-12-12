"""Rubika downloader bot powered by MAXRubika polling; shares the YouTube engine."""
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
    archive_channel_video,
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
from src.moderation import moderate_video_file
from src.thumbnail import download_youtube_thumbnail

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
_TEST_UPLOAD_WAITING: dict[str, str] = {}
_RUBIKA_BOT = None
_RUBIKA_LOOP = None
_BRAND = "**✨️ TLP Downloader Bot**"



def _event_user_id(event) -> str:
    """Extract sender ID from MAXRubika Bot events and their raw payloads."""
    for name in ("author_id", "sender_id", "user_id", "author_guid", "sender_guid", "sender"):
        value = _field(event, name, None)
        if isinstance(value, dict):
            value = _field(value, "user_id", None) or _field(value, "guid", None) or _field(value, "id", None)
        if value:
            return str(value).strip()
    raw = _field(event, "raw_data", None)
    if isinstance(raw, dict):
        for name in ("author_id", "sender_id", "user_id", "author_guid", "sender_guid", "sender"):
            value = raw.get(name)
            if isinstance(value, dict):
                value = value.get("user_id") or value.get("guid") or value.get("id")
            if value:
                return str(value).strip()
    return ""


def _is_private_event(event) -> bool:
    """MAXRubika documents private user chat IDs with the b0 prefix."""
    chat_id = str(getattr(event, "chat_id", "") or "")
    return chat_id.startswith("b0")



def _find_plain_field(node, name: str):
    """Search raw dict/list payloads without constructing MAXRubika Data subclasses."""
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            if name in current:
                return current[name], True
            # Preserve the same depth-first preference used by MAXRubika Data.find_keys.
            for child in reversed(tuple(current.values())):
                if isinstance(child, (dict, list)):
                    stack.append(child)
        elif isinstance(current, list):
            for child in reversed(current):
                if isinstance(child, (dict, list)):
                    stack.append(child)
    return None, False


def _field(value, name: str, default=None):
    """Safely read MAXRubika Data, MessageResult, dict, or ordinary object fields.

    MAXRubika's Data.__getattr__ converts nested dicts into ``self.__class__``.
    That is unsafe for MessageResult because its constructor requires bot,
    chat_id and message_id. Read the raw ``_data`` mapping first and never let
    a broken dynamic property abort message handling.
    """
    if value is None:
        return default
    if isinstance(value, dict):
        return value.get(name, default)

    # MAXRubika Data subclasses keep the original JSON in _data. Bypass their
    # __getattr__/conversion logic and return ordinary Python values directly.
    try:
        raw_data = object.__getattribute__(value, "_data")
    except Exception:
        raw_data = None
    if isinstance(raw_data, (dict, list)):
        found, exists = _find_plain_field(raw_data, name)
        if exists:
            return found

    # MessageResult and event wrappers may expose real attributes/slots.
    try:
        return object.__getattribute__(value, name)
    except Exception:
        pass

    # Compatibility fallback for non-MAXRubika wrappers with dynamic fields.
    try:
        return getattr(value, name)
    except Exception:
        return default


def _message_result_id(result) -> str:
    """Extract a sent-message id without touching MAXRubika's unsafe .data wrapper."""
    for field_name in ("message_id", "msg_id"):
        value = _field(result, field_name, None)
        if value:
            return str(value)
    raw = _field(result, "_data", None)
    value, found = _find_plain_field(raw, "message_id") if isinstance(raw, (dict, list)) else (None, False)
    return str(value) if found and value else ""


async def _call_api(target, *args, **kwargs):
    """Call MAXRubika async methods on their owning event loop (never move sessions to threads)."""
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
    """Read MAXRubika button IDs from top-level and nested event payloads."""
    for name in ("button_id", "callback_button_id"):
        value = _field(event, name)
        if value is not None and not isinstance(value, (dict, list, tuple)):
            text = str(value).strip()
            if text:
                return text
    for container_name in ("callback_payload", "callback_data", "aux_data", "event_data"):
        container = _field(event, container_name)
        for key in ("button_id", "callback_button_id", "id"):
            value = _field(container, key)
            if value is None and isinstance(container, (dict, list)):
                value, exists = _find_plain_field(container, key)
                if not exists:
                    value = None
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


def notify_owner_in_rubika(text: str, timeout: float = 20.0) -> bool:
    """Send watcher notifications to the saved owner PM from the Rubika bot loop."""
    loop = _RUBIKA_LOOP
    bot = _RUBIKA_BOT
    chat_id = _get_owner_chat_id()
    if not loop or loop.is_closed() or bot is None or not chat_id:
        return False
    try:
        future = asyncio.run_coroutine_threadsafe(_send_text(bot, chat_id, text[:3500]), loop)
        future.result(timeout=timeout)
        return True
    except Exception:
        logger.exception("Could not send watcher notification to Rubika owner")
        return False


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


def _is_video_event(event) -> bool:
    file_type = str(_field(event, "file_type", "") or "").casefold()
    file_name = str(_field(event, "file_name", "") or "").casefold()
    mime_type = str(_field(event, "mime_type", "") or _field(event, "file_mime_type", "") or "").casefold()
    raw = _field(event, "raw_data", None)
    if isinstance(raw, dict):
        file_type = file_type or str(raw.get("file_type") or "").casefold()
        file_name = file_name or str(raw.get("file_name") or "").casefold()
        mime_type = mime_type or str(raw.get("mime_type") or raw.get("file_mime_type") or "").casefold()
    return (
        bool(_field(event, "is_video", False))
        or file_type in {"video", "videofile"}
        or mime_type.startswith("video/")
        or file_name.endswith((".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".3gp", ".mpeg", ".mpg"))
    )


def _rubika_file_path(download_result, target_dir: Path) -> Path | None:
    """Normalize documented Bot.download_file result and tolerate response wrappers."""
    candidates = [download_result, _field(download_result, "data", None), _field(download_result, "result", None)]
    for item in candidates:
        raw = _field(item, "file_path", None) or _field(item, "path", None)
        if raw:
            path = Path(str(raw))
            if not path.is_absolute():
                path = target_dir / path
            if path.is_file():
                return path
    files = [item for item in target_dir.rglob("*") if item.is_file()]
    if len(files) == 1:
        return files[0]
    return None


async def _handle_owner_test_upload(bot, event, slug: str) -> None:
    """Receive exactly one owner video and archive it in All-file/storage/youtuber/<slug>."""
    chat_id = str(_field(event, "chat_id", "") or "")
    file_id = str(_field(event, "file_id", "") or "")
    file_name = str(_field(event, "file_name", "owner-test-video.mp4") or "owner-test-video.mp4")
    reported_size = _field(event, "file_size", None)
    try:
        if reported_size and int(reported_size) > 95 * 1024 * 1024:
            await _send_text(bot, chat_id, "حجم ویدیو از محدودیت ۹۵ مگابایت GitHub بیشتر است؛ فایل کوچک‌تری بفرست یا /cancel را بزن.")
            return
    except (TypeError, ValueError):
        pass
    if not file_id:
        await _send_text(bot, chat_id, "شناسه فایل ویدیو از روبیکا دریافت نشد؛ دوباره ویدیو را بفرست یا /cancel را بزن.")
        return
    suffix = Path(file_name).suffix.lower()
    if suffix not in {".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".3gp", ".mpeg", ".mpg"}:
        suffix = ".mp4"
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(file_name).stem).strip("_")[:60] or "owner-test-video"
    await _send_text(bot, chat_id, f"⏳ ویدیو دریافت شد؛ در حال انتقال به All-file/storage/youtuber/{slug}/ …")
    try:
        with tempfile.TemporaryDirectory(prefix="rubika-owner-test-") as tmp:
            tmp_dir = Path(tmp)
            downloaded = await _call_api(
                bot.download_file,
                file_id,
                name=stem,
                path=str(tmp_dir),
                save_as=True,
            )
            source = _rubika_file_path(downloaded, tmp_dir)
            if source is None:
                raise RuntimeError("MAXRubika پاسخ file_path معتبر برای فایل دانلودشده برنگرداند.")
            if source.stat().st_size <= 0:
                raise RuntimeError("فایل دریافتی خالی است.")
            if source.stat().st_size > 95 * 1024 * 1024:
                raise ValueError("حجم ویدیو از سقف ۹۵ مگابایت GitHub بیشتر است.")
            # Keep a known video suffix even if the platform returns a generic .bin/.tmp path.
            allowed_suffixes = {".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".3gp", ".mpeg", ".mpg"}
            if source.suffix.lower() not in allowed_suffixes:
                renamed = source.with_suffix(suffix)
                source.rename(renamed)
                source = renamed
            relative, detail = await asyncio.to_thread(
                archive_channel_video,
                source,
                repository=os.getenv("ALL_FILE_REPO", ""),
                token=os.getenv("ALL_FILE_TOKEN", ""),
                slug=slug,
                channel_handle="@Lord_Phantom (Rubika test upload)",
                channel_title="آپلود آزمایشی مالک روبیکا",
                video_id="rubika-owner-test-" + uuid.uuid4().hex,
                title=file_name[:300],
                url="rubika-owner-upload://manual-test",
                upload_date=datetime.now(ZoneInfo("Asia/Tehran")).strftime("%Y%m%d"),
                description="Uploaded manually by the Rubika bot owner for All-file connection testing.",
            )
        await _send_text(bot, chat_id, f"✅ آپلود آزمایشی موفق بود.\nمسیر: {relative}\n{detail}")
        logger.info("Rubika owner test video archived: %s", relative)
    except Exception as exc:
        logger.exception("Rubika owner test video upload failed")
        await _send_text(bot, chat_id, "❌ آپلود ویدیوی آزمایشی ناموفق بود: " + str(exc)[:650])



def _build_inline_keypad(rows: list[list[tuple[str, str]]]) -> list[list[tuple[str, str, str]]]:
    """MAXRubika's documented tuple order is (button_text, button_id, type)."""
    return [
        [(str(label), str(button_id), "Simple") for button_id, label in row]
        for row in rows if row
    ]




def _build_chat_keypad(rows: list[list[tuple[str, str]]]) -> list[list[str]]:
    """Chat keypad buttons return their visible text as a new message."""
    return [[str(label) for _, label in row] for row in rows if row]




def _main_chat_keypad() -> list[list[str]]:
    return [["ارتباط با پشتیبانی"], ["راهنما"]]




def _cancel_chat_keypad() -> list[list[str]]:
    return [["لغو /cancel"]]




async def _send_text(bot, chat_id: str, text: str, **kwargs):
    """Send through MAXRubika's Bot.send_message (sync/async friendly API)."""
    kwargs.pop("chat_keypad_type", None)
    kwargs.pop("parse_mode", None)
    return await _call_api(
        bot.send_message,
        chat_id=str(chat_id),
        text=_brand(text),
        **kwargs,
    )




async def _profile(bot, event) -> dict:
    """Resolve user details via MAXRubika's documented get_chat_info(chat_id)."""
    chat_id = str(getattr(event, "chat_id", "") or "")
    sender_id = _event_user_id(event)
    cache_key = chat_id or sender_id
    cached = _PROFILE_CACHE.get(cache_key)
    if cached and time.monotonic() - cached[0] < _PROFILE_TTL:
        return cached[1]

    chat = {}
    try:
        result = await _call_api(bot.get_chat_info, chat_id)
        data = _field(result, "data", result)
        chat = (
            _field(data, "chat", None)
            or _field(data, "user", None)
            or _field(data, "chat_info", None)
            or data
            or {}
        )
    except Exception:
        logger.debug("MAXRubika get_chat_info failed for chat %s", chat_id, exc_info=True)

    username = (_field(chat, "username", None) or _field(chat, "user_name", None)
                or getattr(event, "username", None) or getattr(event, "author_username", None) or "")
    first_name = _field(chat, "first_name", "") or _field(chat, "name", "") or ""
    last_name = _field(chat, "last_name", "") or ""
    title = _field(chat, "title", "") or ""
    if isinstance(username, dict):
        username = _field(username, "username", "") or _field(username, "user_name", "")

    profile = {
        "username": str(username or "").strip().lstrip("@"),
        "first_name": str(first_name),
        "last_name": str(last_name),
        "title": str(title),
    }
    if any(profile.values()):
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



async def _reply(bot, event, text: str, **kwargs):
    """Reply using the documented Bot.send_message and event.message_id fields."""
    chat_id = str(getattr(event, "chat_id", "") or "")
    message_id = _message_id(event)
    if message_id and "reply_to_message_id" not in kwargs:
        kwargs["reply_to_message_id"] = message_id
    return await _send_text(bot, chat_id, text, **kwargs)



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




def _size_keyboard(key: str, sizes: dict[int, str], audio_sizes: dict[int, str]):
    """Build a bottom chat-keypad with stable per-preview callback IDs.

    MAXRubika supports (visible_text, button_id, button_type) tuples in
    chat_keypad. Explicit IDs avoid relying on the client echoing button text.
    """
    buttons = [
        (f"{height}p | {sizes[height]}", f"rbdl:v:{key}:{height}", "Simple")
        for height in sorted(sizes, reverse=True)
    ]
    buttons.extend(
        (f"MP3 {rate} kbps | {audio_sizes[rate]}", f"rbdl:a:{key}:{rate}", "Simple")
        for rate in SUPPORTED_AUDIO_QUALITIES if rate in audio_sizes
    )
    rows = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
    return rows or [[("راهنما", None, "Simple")], [("ارتباط با پشتیبانی", None, "Simple")]]

def _inline_button_count(keypad, prefix: str) -> int:
    count = 0
    for row in keypad or []:
        for button in row or []:
            # MAXRubika tuple format: (visible_text, callback_id, type).
            if isinstance(button, (tuple, list)) and len(button) >= 2:
                if str(button[1]).startswith(prefix):
                    count += 1
    return count





async def _send_preview(bot, chat_id: str, info: dict, keypad, sizes: dict[int, str], audio_sizes: dict[int, str]) -> None:
    """Send video preview with a reliable text-returning chat keypad, not inline callbacks."""
    title = str(info.get("title") or "ویدیوی یوتیوب")
    duration = int(info.get("duration") or 0)
    minutes, seconds = divmod(max(0, duration), 60)
    lines = [f"**{title[:350]}**"]
    if duration:
        lines.append(f"مدت: {minutes}:{seconds:02d}")
    text = "\n".join(lines)
    thumb_url = _thumbnail_url(info)
    with tempfile.TemporaryDirectory(prefix="rubika-thumb-") as tmp:
        thumb_path = Path(tmp) / "thumbnail.jpg"
        if await asyncio.to_thread(download_youtube_thumbnail, info, thumb_path):
            try:
                await _call_api(
                    bot.send_image,
                    chat_id=chat_id,
                    image=str(thumb_path),
                    text=_brand(text),
                    chat_keypad=keypad,
                    resize_keyboard=True,
                    one_time_keyboard=False,
                )
                return
            except Exception:
                logger.exception("MAXRubika preview image send failed; sending text fallback")
    await _send_text(
        bot, chat_id, text,
        chat_keypad=keypad,
        resize_keyboard=True,
        one_time_keyboard=False,
    )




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

    # MAXRubika docs: check_join(chat_id, user_id); chat_id is b0..., user_id is u0...
    user_id = _event_user_id(event)
    if not channel or not user_id:
        return False, channel, join_link, True
    try:
        result = await _call_api(bot.check_join, channel, user_id)
        if isinstance(result, dict):
            result = _field(result, "is_joined", _field(result, "joined", _field(result, "is_member", False)))
        joined = bool(result)
        await asyncio.to_thread(record_platform_membership, "rubika", user_id, joined, channel)
        return joined, channel, join_link, False
    except Exception:
        logger.exception("MAXRubika check_join failed for channel=%s user=%s", channel, user_id)
        await asyncio.to_thread(record_platform_membership, "rubika", user_id, False, channel)
        return False, channel, join_link, True




async def _prompt_rubika_join(bot, chat_id: str, channel: str | None, join_link: str | None, error: bool = False) -> None:
    if error:
        text = "بررسی عضویت در کانال فعلاً ناموفق بود. مطمئن شو ربات در کانال دسترسی لازم را دارد و دوباره تلاش کن."
    else:
        text = "برای استفاده از دانلودر ابتدا عضو کانال زیر شو و سپس دکمه «بررسی عضویت» را از کی‌پد پایین بزن."
    if join_link:
        text += "\\n\\nلینک عضویت: " + join_link
    elif channel:
        text += "\\n\\nشناسه کانال: " + channel
    await _send_text(
        bot, chat_id, text,
        chat_keypad=[["بررسی عضویت"], ["ارتباط با پشتیبانی"]],
        resize_keyboard=True,
        one_time_keyboard=False,
    )




async def _handle_link(bot, event, url: str) -> None:
    chat_id = str(getattr(event, "chat_id", "") or "")
    author_id = _event_user_id(event)
    if not chat_id or not author_id or not url or not _is_private_event(event):
        return
    joined, channel, join_link, join_error = await _rubika_membership(bot, event)
    if not joined and channel:
        await _prompt_rubika_join(bot, chat_id, channel, join_link, join_error)
        return
    try:
        profile = await _profile(bot, event)
    except Exception:
        profile = {"username": "", "first_name": "", "last_name": "", "title": ""}
    try:
        owner_request = await _is_owner(bot, event)
    except Exception:
        owner_request = bool(author_id and author_id in _OWNER_IDS)

    status = await _reply(bot, event, "در حال دریافت اطلاعات و کیفیت‌های واقعی ویدیو…")
    try:
        info = await asyncio.to_thread(extract_video_info, url)
        sizes = estimate_quality_sizes(info)
        audio_sizes = estimate_audio_sizes(info)
        await asyncio.to_thread(cache_platform_video, "rubika", url, info, sizes)
        # A new link replaces older unselected previews from the same private chat.
        for old_key, old_request in list(_PENDING.items()):
            if old_request.get("chat_id") == chat_id and old_request.get("author_id") == author_id and not old_request.get("processing"):
                _PENDING.pop(old_key, None)
        key = uuid.uuid4().hex[:10]
        _PENDING[key] = {
            "chat_id": chat_id,
            "author_id": author_id,
            "url": url,
            "title": str(info.get("title") or "ویدیوی یوتیوب"),
            "description": str(info.get("description") or ""),
            "sizes": sizes,
            "audio_sizes": audio_sizes,
            "created": time.monotonic(),
            "processing": False,
            "username": profile.get("username") or "",
            "name": " ".join(x for x in [profile.get("first_name"), profile.get("last_name")] if x).strip() or profile.get("title") or "کاربر روبیکا",
            "is_owner": bool(owner_request),
        }
        cutoff = time.monotonic() - 3 * 60 * 60
        for old_key in [k for k, value in _PENDING.items() if value.get("created", 0) < cutoff]:
            _PENDING.pop(old_key, None)
        keypad = _size_keyboard(key, sizes, audio_sizes)
        await _send_preview(bot, chat_id, info, keypad, sizes, audio_sizes)
        status_id = _message_result_id(status)
        if status_id:
            try:
                await _call_api(bot.delete_message, chat_id=chat_id, message_id=status_id)
            except Exception:
                # Failure to remove the temporary status message must never turn
                # a successfully-built preview into a failed YouTube request.
                logger.debug("Could not remove MAXRubika metadata status message", exc_info=True)
    except Exception as exc:
        logger.exception("MAXRubika YouTube metadata error")
        error_text = friendly_download_error(exc)
        status_id = _message_result_id(status)
        if status_id:
            try:
                await _call_api(bot.delete_message, chat_id=chat_id, message_id=status_id)
            except Exception:
                logger.debug("Could not remove MAXRubika metadata error status message", exc_info=True)
        try:
            with tempfile.TemporaryDirectory(prefix="rubika-thumb-fallback-") as tmp:
                thumb_path = Path(tmp) / "thumbnail.jpg"
                if await asyncio.to_thread(download_youtube_thumbnail, url, thumb_path):
                    try:
                        await _call_api(
                            bot.send_image,
                            chat_id=chat_id,
                            image=str(thumb_path),
                            text=_brand(error_text),
                        )
                        return
                    except Exception:
                        logger.exception("MAXRubika fallback thumbnail send failed")
        except Exception:
            logger.exception("Could not retrieve fallback YouTube thumbnail after metadata failure")
        await _reply(bot, event, error_text)



def _support_chat_keypad() -> dict:
    return _main_chat_keypad()



def _support_confirmation_keypad(key: str) -> list[list[str]]:
    # The confirmation key remains server-side; chat-keypad text is resolved to
    # the newest pending request for this chat in the message handler.
    return [["ارسال برای بررسی", "انصراف"]]



async def _start_support(bot, event) -> None:
    chat_id = str(getattr(event, "chat_id", "") or "")
    author_id = _event_user_id(event) or chat_id
    if not chat_id or not _is_private_event(event):
        await _reply(bot, event, "ارتباط با پشتیبانی فقط در پیوی ربات امکان‌پذیر است.")
        return
    _SUPPORT_WAITING[chat_id] = {"author_id": author_id, "created": time.monotonic()}
    await _send_text(
        bot, chat_id,
        "متن، تصویر یا ویدیوی موردنظرت را ارسال کن تا برای پشتیبانی بفرستم.\nبرای لغو، /cancel را بفرست.",
        chat_keypad=_cancel_chat_keypad(),
    )



async def _receive_support_content(bot, event, waiting: dict) -> bool:
    chat_id = str(getattr(event, "chat_id", "") or "")
    author_id = _event_user_id(event)
    text = str(getattr(event, "text", "") or "").strip()
    file_type = str(getattr(event, "file_type", "") or "").casefold()
    file_name = str(getattr(event, "file_name", "") or "").casefold()
    if file_type not in {"image", "video"}:
        is_image = bool(getattr(event, "is_image", False)) or file_name.endswith((".jpg", ".jpeg", ".png", ".gif", ".webp"))
        is_video = bool(getattr(event, "is_video", False)) or file_name.endswith((".mp4", ".mov", ".avi", ".mkv", ".webm"))
        file_type = "image" if is_image else "video" if is_video else ""
    is_media = file_type in {"image", "video"} and bool(getattr(event, "file_id", None) or file_name)
    if not ((text and not text.startswith("/")) or is_media):
        await _reply(bot, event, "فقط متن، تصویر یا ویدیو قابل ارسال است. برای لغو /cancel را بفرست.")
        return True
    if waiting.get("author_id") and author_id and waiting["author_id"] != author_id:
        return True
    source_message_id = _message_id(event)
    if not source_message_id:
        await _reply(bot, event, "شناسه پیام دریافت نشد؛ لطفاً محتوایت را یک‌بار دیگر ارسال کن.")
        return True
    key = uuid.uuid4().hex[:12]
    try:
        profile = await _profile(bot, event)
    except Exception:
        profile = {}
    _SUPPORT_PENDING[key] = {
        "chat_id": chat_id,
        "author_id": author_id,
        "message_id": source_message_id,
        "text": text[:500],
        "file_type": file_type,
        "username": profile.get("username") or "",
        "name": " ".join(x for x in [profile.get("first_name"), profile.get("last_name")] if x).strip() or profile.get("title") or "کاربر روبیکا",
        "created": time.monotonic(),
        "processing": False,
    }
    _SUPPORT_WAITING.pop(chat_id, None)
    await _send_text(
        bot, chat_id,
        "محتوای شما آماده ارسال برای بررسی پشتیبانی است. ارسال شود؟\nدکمه را بزن؛ یا برای تأیید «ارسال» و برای لغو «انصراف» را بفرست.",
        chat_keypad=_support_confirmation_keypad(key),
        resize_keyboard=True,
        one_time_keyboard=False,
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
        # MAXRubika signature: forward_message(from_chat_id, message_id, to_chat_id).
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
        await _reply(bot, event, "این دستور فقط برای مالک ربات فعال است.")
        return True
    config = await asyncio.to_thread(load_bot_config)
    channels = config.setdefault("channels", [])
    if command == "/addchannel":
        args = rest.split()
        if len(args) != 2:
            await _reply(bot, event, "فرمت: /addchannel @Handle slug\nنمونه: /addchannel @Barbari barbari")
            return True
        reference, slug = args[0], args[1].lower()
        if any(item.get("slug") == slug for item in channels):
            await _reply(bot, event, "این نام پوشه قبلاً ثبت شده است.")
            return True
        try:
            resolved = await asyncio.to_thread(resolve_channel, reference)
            channels.append({
                "handle": reference if reference.startswith("@") else resolved.get("title", reference),
                "slug": slug,
                "channel_id": resolved["channel_id"],
                "last_video_id": resolved["last_video_id"],
                "title": resolved.get("title", reference),
                "watch_baseline_version": 3,
                "watch_started_at": datetime.now(ZoneInfo("Asia/Tehran")).isoformat(timespec="seconds"),
            })
            ok, detail = await asyncio.to_thread(save_bot_config, config)
            await _reply(bot, event, f"{('✅' if ok else '⚠️')} کانال به تنظیم مشترک تلگرام و روبیکا اضافه شد.\n{detail[:350]}")
        except Exception as exc:
            logger.exception("Rubika addchannel failed")
            await _reply(bot, event, "ثبت کانال ناموفق بود: " + str(exc)[:500])
        return True
    if command == "/channels":
        if not channels:
            await _reply(bot, event, "هیچ کانالی ثبت نشده است.")
        else:
            lines = ["کانال‌های مشترک تلگرام و روبیکا:"]
            for item in channels:
                lines.append(f"• {item.get('handle', '')} — {item.get('slug', '')} — آخرین ویدیو: {item.get('last_video_id', '-')}")
            await _reply(bot, event, "\n".join(lines))
        return True
    slug = rest.strip().lower()
    if not slug:
        await _reply(bot, event, "فرمت: /delchannel barbari")
        return True
    before = len(channels)
    config["channels"] = [item for item in channels if item.get("slug") != slug]
    if len(config["channels"]) == before:
        await _reply(bot, event, "کانالی با این نام پیدا نشد.")
        return True
    ok, detail = await asyncio.to_thread(save_bot_config, config)
    await _reply(bot, event, f"{('✅' if ok else '⚠️')} کانال از تنظیم مشترک حذف شد.\n{detail[:350]}")
    return True


_TRANSIENT_RUBIKA_UPLOAD_MARKERS = (
    "server_error", "server error", "badgateway", "bad gateway",
    "timeout", "timed out", "temporarily unavailable", "server disconnected",
    "remoteprotocolerror", "connection reset by peer", "connection aborted", "transport error",
    "http_500", "http_502", "http_503", "http_504",
    "status 500", "status 502", "status 503", "status 504",
)


def _is_transient_rubika_upload_error(exc: BaseException) -> bool:
    text = f"{type(exc).__name__}: {exc}".casefold()
    return isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError, OSError)) or any(
        marker in text for marker in _TRANSIENT_RUBIKA_UPLOAD_MARKERS
    )


def _safe_rubika_exception_detail(exc: BaseException, limit: int = 420) -> str:
    detail = f"{type(exc).__name__}: {str(exc or '').strip()}"
    for key in ("RUBIKA_TOKEN", "TOKEN", "ALL_FILE_TOKEN", "YOUTUBE_COOKIES", "YOUTUBE_PROXY"):
        secret = (os.getenv(key) or "").strip()
        if secret and len(secret) >= 6:
            detail = detail.replace(secret, "[REDACTED]")
    detail = " ".join(detail.replace("\r", " ").replace("\n", " ").split())
    return detail[:limit] or type(exc).__name__


def _rubika_error_for_user(exc: BaseException) -> str:
    detail = _safe_rubika_exception_detail(exc)
    lowered = detail.casefold()
    if "server_error" in lowered or "server error" in lowered or "http_500" in lowered:
        explanation = "سرور آپلود روبیکا خطای داخلی ۵۰۰ (SERVER_ERROR) برگرداند. فایل دانلودشده حفظ شده؛ همان کیفیت را دوباره انتخاب کن تا آپلود دوباره امتحان شود."
    elif "badgateway" in lowered or "bad gateway" in lowered or "http_502" in lowered:
        explanation = "درگاه آپلود روبیکا موقتاً پاسخ معتبر نداد (۵۰۲). فایل در مخزن محلی حفظ شده؛ همان کیفیت را دوباره انتخاب کن."
    elif "server disconnected" in lowered or "remoteprotocolerror" in lowered:
        explanation = "ارتباط با سرور روبیکا هنگام ارسال قطع شد. فایل ذخیره شده است؛ همان کیفیت را دوباره انتخاب کن تا ارسال با همان فایل ادامه یابد."
    elif "timeout" in lowered or "timed out" in lowered:
        explanation = "ارسال فایل به روبیکا از مهلت پاسخ گذشت (Timeout). فایل دانلودشده حفظ شده؛ همان کیفیت را دوباره انتخاب کن."
    elif "unexpected keyword argument 'url'" in lowered:
        explanation = "ناسازگاری پارامترهای UploadFile در MAXRubika؛ این نسخه اصلاح شده و نباید دیگر رخ دهد."
    else:
        try:
            friendly = friendly_download_error(exc)
        except Exception:
            friendly = "عملیات دانلود یا ارسال روبیکا ناموفق بود."
        explanation = str(friendly or "عملیات دانلود یا ارسال روبیکا ناموفق بود.")
    return f"{explanation}\nجزئیات فنی: {detail}"


async def _upload_rubika_file_id(bot, file_path: Path, file_type: str, request: dict) -> str:
    """Upload through MAXRubika's public upload_file(file=...) API and cache its file_id."""
    existing = str(request.get("rubika_uploaded_file_id") or "").strip()
    if existing:
        return existing
    file_path = Path(file_path)
    if not file_path.is_file() or file_path.stat().st_size <= 0:
        raise FileNotFoundError("فایل خروجی برای آپلود روبیکا وجود ندارد یا خالی است.")

    last_error = None
    delays = (2, 5, 10, 20)
    for attempt in range(len(delays) + 1):
        try:
            file_id = await _call_api(
                bot.upload_file,
                file=str(file_path),
                file_name=file_path.name,
                file_type=file_type,
            )
            if isinstance(file_id, dict):
                data = file_id.get("data") or {}
                file_id = file_id.get("file_id") or (data.get("file_id") if isinstance(data, dict) else None)
            if not file_id:
                raise RuntimeError("MAXRubika upload_file شناسه file_id برنگرداند.")
            request["rubika_uploaded_file_id"] = str(file_id)
            logger.info(
                "Rubika upload completed: type=%s bytes=%s attempt=%s",
                file_type, file_path.stat().st_size, attempt + 1,
            )
            return str(file_id)
        except Exception as exc:
            last_error = exc
            if attempt >= len(delays) or not _is_transient_rubika_upload_error(exc):
                raise
            detail = f"{type(exc).__name__}: {str(exc or '')}".replace("\n", " ")[:220]
            for secret_name in ("RUBIKA_TOKEN", "TOKEN", "ALL_FILE_TOKEN"):
                secret = (os.getenv(secret_name) or "").strip()
                if secret:
                    detail = detail.replace(secret, "[REDACTED]")
            wait = delays[attempt]
            logger.warning("Rubika media upload failed (%s/%s): %s; retrying in %ss", attempt + 1, len(delays) + 1, detail, wait)
            await asyncio.sleep(wait)
    raise RuntimeError("آپلود روبیکا پس از چند تلاش ناموفق بود.") from last_error


async def _send_uploaded_rubika_media(
    bot, chat_id: str, file_id: str, file_type: str, file_name: str, caption: str
):
    """Use MAXRubika's media-specific sender with a file_id, then generic fallback."""
    method_name = "send_video" if file_type == "Video" else "send_music" if file_type == "Music" else "send_file"
    sender = getattr(bot, method_name, None)
    if callable(sender):
        return await _call_api(
            sender,
            chat_id=chat_id,
            file_id=file_id,
            text=caption[:2000],
            file_name=file_name,
        )
    return await _call_api(
        bot.send_file,
        chat_id=chat_id,
        file_id=file_id,
        file_type=file_type,
        text=caption[:2000],
        file_name=file_name,
    )


async def _download_choice(bot, event) -> None:
    button_id = _callback_button_id(event)
    parts = button_id.split(":")
    if len(parts) != 4 or parts[0] != "rbdl" or parts[1] not in {"v", "a"}:
        return
    chat_id = str(getattr(event, "chat_id", "") or "")
    author_id = _event_user_id(event)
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
        logger.info("Ignoring duplicate Rubika quality selection while request is processing: key=%s", key)
        return
    if media_type == "video" and selected not in request.get("sizes", {}):
        await _send_text(bot, chat_id, "این کیفیت در فهرست واقعی ویدیو نیست؛ لینک را دوباره ارسال کن.")
        return
    if media_type == "audio" and (selected not in SUPPORTED_AUDIO_QUALITIES or selected not in request.get("audio_sizes", {})):
        await _send_text(bot, chat_id, "این کیفیت صوت برای ویدیوی انتخاب‌شده موجود نیست.")
        return

    request["processing"] = True
    logger.info(
        "Rubika delivery selected: media_type=%s quality=%s",
        media_type, selected,
    )
    try:
        await _send_text(bot, chat_id, "⏳ در حال دانلود و آماده‌سازی فایل…")
    except Exception:
        logger.warning("Could not send Rubika download-progress message; continuing the media job.", exc_info=True)
    try:
        # If a previous send attempt failed after the file was archived, reuse
        # that persistent copy. This prevents duplicate downloads/data.json rows.
        cached_path = Path(str(request.get("saved_path") or "")) if request.get("saved_path") else None
        cached_valid = bool(cached_path and cached_path.is_file() and cached_path.stat().st_size > 0)

        if cached_valid:
            saved_path = cached_path
            quality_label = str(request.get("saved_quality") or (f"{selected}p" if media_type == "video" else f"MP3 {selected} kbps"))
            file_type = str(request.get("saved_file_type") or ("Video" if media_type == "video" else "Music"))
            record = request.get("saved_record") or {}
            pushed = bool(request.get("saved_pushed", True))
            detail = str(request.get("saved_detail") or "")
        else:
            with tempfile.TemporaryDirectory(prefix="rubika-youtube-") as tmp:
                if media_type == "video":
                    logger.info("Rubika video download started: quality=%sp", selected)
                    output = await asyncio.to_thread(download_video, request["url"], selected, tmp)
                    logger.info("Rubika video download completed: bytes=%s extension=%s", output.stat().st_size, output.suffix.lower())
                    quality_label = f"{selected}p"
                    file_type = "Video"
                else:
                    logger.info("Rubika audio download started: quality=%s kbps", selected)
                    output = await asyncio.to_thread(download_audio, request["url"], tmp, selected)
                    logger.info("Rubika audio download completed: bytes=%s extension=%s", output.stat().st_size, output.suffix.lower())
                    quality_label = f"MP3 {selected} kbps"
                    file_type = "Music"

                # Screen every Rubika video, including owner requests; errors fail closed.
                if media_type == "video":
                    await _send_text(bot, chat_id, "🛡 در حال بررسی محتوای تصویری ویدیو پیش از ارسال…")
                    moderation_started = time.monotonic()
                    logger.info("Rubika OpenModerate screening started: bytes=%s", output.stat().st_size)
                    allowed, moderation_detail = await asyncio.to_thread(moderate_video_file, output)
                    logger.info(
                        "Rubika OpenModerate screening returned: allowed=%s elapsed=%.1fs detail=%s",
                        allowed, time.monotonic() - moderation_started, str(moderation_detail)[:160],
                    )
                    if not allowed:
                        _PENDING.pop(key, None)
                        await _send_text(
                            bot,
                            chat_id,
                            "⛔ این ویدیو از بررسی محتوایی عبور نکرد یا بررسی کامل نشد؛ برای ایمنی به روبیکا ارسال نشد.\n"
                            + moderation_detail,
                            chat_keypad=_main_chat_keypad(),
                        )
                        return
                    logger.info("Rubika video passed OpenModerate screening: %s", request.get("url"))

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
                request["saved_path"] = str(saved_path)
                request["saved_quality"] = quality_label
                request["saved_file_type"] = file_type
                request["saved_record"] = record
                request["saved_pushed"] = bool(pushed)
                request["saved_detail"] = str(detail)

        caption = _brand(f"{request['title'][:350]}\nکیفیت: {quality_label}")
        if not request.get("delivery_sent"):
            logger.info(
                "Rubika media upload starting: type=%s bytes=%s extension=%s",
                file_type, Path(saved_path).stat().st_size, Path(saved_path).suffix.lower(),
            )
            file_id = await _upload_rubika_file_id(bot, saved_path, file_type, request)
            logger.info("Rubika media upload returned file_id; sending media message now.")
            await _send_uploaded_rubika_media(
                bot,
                chat_id=chat_id,
                file_id=file_id,
                file_type=file_type,
                file_name=Path(saved_path).name,
                caption=caption,
            )
            # Mark delivery before sending the follow-up text to avoid sending
            # the media twice if the confirmation message itself fails.
            request["delivery_sent"] = True
            logger.info("Rubika media delivery succeeded: chat=%s file=%s", chat_id, Path(saved_path).name)

        await _send_text(bot, chat_id, "✅ فایل ارسال شد. می‌توانید لینک جدید ارسال کنید.", chat_keypad=_main_chat_keypad())
        if not pushed:
            await _send_text(bot, chat_id, "⚠️ ارسال انجام شد، اما ذخیره دائمی در مخزن اصلی ناموفق بود: " + detail[:300])
        _PENDING.pop(key, None)
    except Exception as exc:
        logger.exception("MAXRubika download/send failed")
        request["processing"] = False
        error_text = _rubika_error_for_user(exc)
        try:
            await _send_text(
                bot,
                chat_id,
                "❌ دانلود یا ارسال ناموفق بود:\n" + error_text[:1100]
                + "\n\nبا انتخاب دوباره همان کیفیت، فایل از مخزن محلی استفاده می‌شود و رکورد تکراری ساخته نمی‌شود.",
                chat_keypad=_main_chat_keypad(),
            )
        except Exception:
            logger.exception("Could not report Rubika media delivery failure because the API connection is unavailable.")



def _broadcast_confirmation_keypad(key: str) -> list[list[str]]:
    return [["تأیید و ارسال", "انصراف"]]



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


def _owner_help_text() -> str:
    return (
        "**راهنمای مالک TLP در روبیکا**\n\n"
        "/start — شروع و نمایش کیبورد\n"
        "/status — آمار کاربران و دانلودها\n"
        "/TLPhelp — راهنمای مالک\n"
        "/sender — ارسال همگانی متن/عکس/ویدیو\n"
        "/testallfile — آزمایش مخزن All-file\n"
        "/testupload [slug] — ارسال یک ویدیوی تستی مالک به All-file\n"
        "/testbuttons — آزمایش کی‌پد معمولی روبیکا\n"
        "/rubikadiag — بررسی اتصال و نسخه کتابخانه\n"
        "/setjoin c0... [لینک] — تنظیم عضویت اجباری\n"
        "/unsetjoin — لغو عضویت اجباری\n"
        "/joinstatus — وضعیت عضویت اجباری\n"
        "/addchannel @Handle slug — افزودن کانال یوتیوب\n"
        "/channels — فهرست کانال‌ها\n"
        "/delchannel slug — حذف کانال\n"
        "/checkchannels — بررسی فوری کانال‌ها\n"
        "/cancel — لغو عملیات جاری\n\n"
        "مالک: @Lord_Phantom"
    )


async def _run_owner_command(bot, event, text: str) -> bool:
    command, _, rest = text.partition(" ")
    command = command.casefold()
    chat_id = str(getattr(event, "chat_id", "") or "")

    if command in {"/start", "/help", "/rubikahelp"}:
        if await _is_owner(bot, event):
            await _send_text(bot, chat_id, "سلام مالک عزیز! ربات روبیکا آماده است.\nبرای راهنما /TLPhelp را بفرست.", chat_keypad=_main_chat_keypad())
        else:
            await _send_text(bot, chat_id, "سلام! لینک یوتیوب را بفرست تا تصویر و کیفیت‌های واقعی قابل دانلود را نمایش بدهم.\nبرای ارتباط با پشتیبانی از کی‌پد پایین استفاده کن.", chat_keypad=_main_chat_keypad())
        return True

    if command in {"/tlphelp", "/status", "/rubikadiag", "/testbuttons", "/testallfile", "/testupload", "/setjoin", "/unsetjoin", "/joinstatus", "/checkchannels", "/sender", "/addchannel", "/channels", "/delchannel"}:
        if not await _is_owner(bot, event):
            await _reply(bot, event, "این دستور فقط برای مالک ربات فعال است.")
            return True

    if command == "/tlphelp":
        await _reply(bot, event, _owner_help_text())
        return True

    if command == "/status":
        state = await asyncio.to_thread(load_platform_state, "rubika")
        stats = state.get("stats", {})
        config = await asyncio.to_thread(load_bot_config)
        now = datetime.now(ZoneInfo("Asia/Tehran"))
        jalali = jdatetime.datetime.fromgregorian(datetime=now.replace(tzinfo=None)).strftime("%Y/%m/%d - %H:%M")
        videos = int(stats.get("video_downloads", 0)) + int(config.get("channel_archived_count", 0))
        audios = int(stats.get("audio_downloads", 0))
        users = int(stats.get("users", 0))
        forced = (config.get("forced_join_channels") or {}).get("rubika") or "غیرفعال"
        await _reply(bot, event, f"**وضعیت ربات روبیکا**\n\n👥 کاربران ثبت‌شده: {users}\n🎬 ویدیوها: {videos}\n🎵 صوت‌ها: {audios}\n📦 کل دانلودها: {int(stats.get('downloads', 0))}\n📺 کانال‌های تحت‌نظر: {len(config.get('channels', []))}\n🔒 عضویت اجباری روبیکا: {forced}\n🕒 {jalali}")
        return True

    if command == "/rubikadiag":
        try:
            from importlib.metadata import version as package_version
            version = package_version("maxrubika")
            me = await _call_api(bot.get_me)
            status = _field(me, "status", None)
            if status and str(status).upper() not in {"OK", "SUCCESS"}:
                raise RuntimeError(f"پاسخ getMe: {status}; {str(me)[:300]}")
            try:
                moderation_version = package_version("openmoderate")
                cache_dir = Path(os.getenv("OPENMODERATE_CACHE_DIR", ".cache/openmoderate"))
                model_ready = (cache_dir / ".tlp-model-ready").is_file()
                moderation_status = (
                    f"نصب است ({moderation_version})؛ کش مدل آماده است."
                    if model_ready else
                    f"نصب است ({moderation_version})؛ مدل هنوز آماده/کش نشده است."
                )
            except Exception:
                moderation_status = "نصب نیست؛ ارسال ویدیوی کاربران عادی مسدود می‌شود تا فیلتر ایمنی فعال شود."
            await _reply(
                bot,
                event,
                f"✅ تشخیص MAXRubika موفق بود.\\nنسخه: {version}\\ngetMe: {status or 'پاسخ دریافت شد'}"
                f"\\nPolling: فعال\\nHandler پیام: on_message"
                f"\\nکی‌پد: ChatKeypad ساده (انتخاب با پیام متنی)"
                f"\\nOpenModerate: {moderation_status}",
            )
        except Exception as exc:
            logger.exception("MAXRubika diagnostic failed")
            await _reply(bot, event, "❌ تشخیص روبیکا ناموفق بود: " + str(exc)[:500])
        return True

    if command == "/testbuttons":
        await _send_text(
            bot, chat_id,
            "روی دکمه کی‌پد پایین بزن. با دریافت پیام، مسیر ورودی روبیکا تأیید می‌شود.",
            chat_keypad=[["✅ تست دکمه روبیکا"]],
            resize_keyboard=True,
            one_time_keyboard=False,
        )
        return True

    if command == "/testallfile":
        await _reply(bot, event, "در حال آزمایش اتصال، ساخت فایل و Push به مخزن All-file…")
        try:
            ok, detail = await asyncio.to_thread(test_all_file_connection)
        except Exception as exc:
            logger.exception("Rubika All-file test failed")
            ok, detail = False, str(exc)
        await _reply(bot, event, f"{'✅ آزمایش موفق بود.' if ok else '❌ آزمایش ناموفق بود.'}\n{detail[:600]}")
        return True

    if command == "/testupload":
        args = rest.split()
        slug = (args[0] if args else "barbari").strip().lower()
        if not re.fullmatch(r"[a-z0-9_-]{1,48}", slug):
            await _reply(bot, event, "نام پوشه معتبر نیست. نمونه: /testupload barbari")
            return True
        _TEST_UPLOAD_WAITING[chat_id] = slug
        await _send_text(
            bot,
            chat_id,
            f"یک ویدیو بفرست تا فقط همان یک فایل در All-file/storage/youtuber/{slug}/ آپلود شود.\nبرای لغو /cancel را بفرست.",
            chat_keypad=_cancel_chat_keypad(),
        )
        return True

    if command == "/setjoin":
        args = rest.split()
        if len(args) not in {1, 2} or not re.fullmatch(r"c0[A-Za-z0-9_-]{20,40}", args[0]):
            await _reply(bot, event, "فرمت: /setjoin c0CHANNELGUID [https://rubika.ir/ChannelHandle]")
            return True
        channel = args[0]
        join_link = args[1] if len(args) == 2 and args[1].startswith("https://") else None
        try:
            await _call_api(bot.get_chat_info, channel)
        except Exception as exc:
            await _reply(bot, event, "کانال روبیکا در دسترس نیست. ربات را در کانال ادمین کن.\n" + str(exc)[:250])
            return True
        config = await asyncio.to_thread(load_bot_config)
        config.setdefault("forced_join_channels", {})["rubika"] = channel
        if join_link:
            config.setdefault("forced_join_links", {})["rubika"] = join_link
        else:
            config.setdefault("forced_join_links", {}).pop("rubika", None)
        ok, detail = await asyncio.to_thread(save_bot_config, config)
        await _reply(bot, event, f"{'✅' if ok else '⚠️'} عضویت اجباری روبیکا روی {channel} تنظیم شد.\n{detail[:300]}")
        return True

    if command == "/unsetjoin":
        config = await asyncio.to_thread(load_bot_config)
        config.setdefault("forced_join_channels", {}).pop("rubika", None)
        config.setdefault("forced_join_links", {}).pop("rubika", None)
        ok, detail = await asyncio.to_thread(save_bot_config, config)
        await _reply(bot, event, f"عضویت اجباری روبیکا غیرفعال شد.\n{detail[:300]}")
        return True

    if command == "/joinstatus":
        config = await asyncio.to_thread(load_bot_config)
        channels = config.get("forced_join_channels") or {}
        telegram = channels.get("telegram") or config.get("forced_join_channel") or "غیرفعال"
        rubika = channels.get("rubika") or "غیرفعال"
        await _reply(bot, event, f"عضویت اجباری\nتلگرام: {telegram}\nروبیکا: {rubika}")
        return True

    if command == "/checkchannels":
        request_channels_check()
        await _reply(bot, event, "درخواست بررسی فوری ثبت شد.")
        return True

    if command == "/sender":
        _BROADCAST_WAITING.add(chat_id)
        await _send_text(bot, chat_id, "محتوای پیام همگانی (متن، عکس یا ویدیو) را بفرست. برای لغو /cancel را ارسال کن.", chat_keypad=_cancel_chat_keypad())
        return True

    if command in {"/addchannel", "/channels", "/delchannel"}:
        return await _handle_rubika_channel_command(bot, event, text)

    return False



async def _handle_text_quality_fallback(bot, event, text: str) -> bool:
    """Resolve old text-style keypad presses and typed quality labels safely."""
    chat_id = str(_field(event, "chat_id", "") or "")
    author_id = _event_user_id(event)
    raw = str(text or "").strip().casefold()
    # Accept Persian/Arabic numerals copied from localized Rubika clients.
    raw = raw.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    normalized = re.sub(r"[\s\u200c\u200f\u202a-\u202e]+", "", raw)
    if not chat_id or not normalized:
        return False

    video_match = re.match(r"^(\d{2,4})p(?:\||$)", normalized)
    audio_match = re.match(r"^(?:mp3)?(128|320)(?:kbps)?(?:\||$)", normalized)
    if not video_match and not audio_match:
        return False

    candidates = sorted(
        (
            (key, request) for key, request in _PENDING.items()
            if request.get("chat_id") == chat_id
            and (not author_id or not request.get("author_id") or str(request.get("author_id")) == author_id)
        ),
        key=lambda item: item[1].get("created", 0),
        reverse=True,
    )
    if not candidates:
        logger.warning("Rubika quality text received without an active preview: %s", normalized[:40])
        await _send_text(bot, chat_id, "این پیش‌نمایش فعال نیست؛ لینک یوتیوب را دوباره بفرست.")
        return True

    for key, request in candidates:
        if video_match:
            height = int(video_match.group(1))
            if height in request.get("sizes", {}):
                logger.info("Rubika text keypad selection resolved: video=%sp key=%s", height, key)
                await _download_choice(bot, _EventButton(event, f"rbdl:v:{key}:{height}"))
                return True
        elif audio_match:
            rate = int(audio_match.group(1))
            if rate in request.get("audio_sizes", {}):
                logger.info("Rubika text keypad selection resolved: audio=%s kbps key=%s", rate, key)
                await _download_choice(bot, _EventButton(event, f"rbdl:a:{key}:{rate}"))
                return True

    logger.warning("Rubika quality selection did not match active options: %s", normalized[:40])
    await _send_text(bot, chat_id, "این کیفیت در پیش‌نمایش فعال وجود ندارد؛ لینک را دوباره بفرست.")
    return True


class _EventButton:
    """Adapter for legacy text-keypad messages."""
    def __init__(self, original, button_id: str):
        self._original = original
        self.button_id = button_id
        self.chat_id = str(_field(original, "chat_id", "") or "")
        self.author_id = _event_user_id(original)
        self.sender_id = self.author_id
        self.update_type = "InlineMessage"


def build_rubika_bot(token: str):
    try:
        from maxrubika import Bot
    except ImportError as exc:
        missing = getattr(exc, "name", None) or str(exc)
        raise RuntimeError(f"MAXRubika 1.22.1 نصب یا بارگذاری نشده است: {missing}") from exc

    bot = Bot(token, timeout=90, max_retries=5)

    # MAXRubika 1.22.1 attaches its decorator bridge to the Bot *instance*.
    # Checking these names on the Bot class is incorrect and caused a false
    # startup failure even when the constructed object supports the API.
    required_instance_methods = (
        "on_message",
        "on_callback",
        "middleware",
        "start",
        "send_message",
    )
    missing_instance_methods = [
        name
        for name in required_instance_methods
        if not callable(getattr(bot, name, None))
    ]
    if missing_instance_methods:
        raise RuntimeError(
            "MAXRubika Bot instance فاقد متدهای لازم است: "
            + ", ".join(missing_instance_methods)
        )

    @bot.middleware()
    async def diagnostic_middleware(bot, event, call_next):
        global _RUBIKA_LOOP
        try:
            _RUBIKA_LOOP = asyncio.get_running_loop()
            logger.info(
                "MAXRubika update received: type=%s event_type=%s button_id=%s chat=%s author=%s text=%s",
                _field(event, "update_type", None),
                _field(event, "event_type", None),
                _callback_button_id(event),
                _field(event, "chat_id", None),
                _event_user_id(event),
                str(_field(event, "text", "") or "")[:100],
            )
        except Exception:
            logger.debug("MAXRubika middleware logging failed", exc_info=True)
        try:
            await call_next()
        except Exception:
            logger.exception("MAXRubika update handler failed (type=%s chat=%s)", getattr(event, "update_type", None), getattr(event, "chat_id", None))
            chat_id = str(getattr(event, "chat_id", "") or "")
            if chat_id:
                try:
                    await _send_text(bot, chat_id, "❌ پردازش پیام با خطا مواجه شد. جزئیات در لاگ Actions ثبت شده است.")
                except Exception:
                    logger.exception("Could not send Rubika handler error notice")

    @bot.on_callback()
    async def callback_handler(bot, event):
        button_id = _callback_button_id(event)
        chat_id = str(getattr(event, "chat_id", "") or "")
        logger.info("MAXRubika callback received: button_id=%s chat_id=%s", button_id, chat_id)
        if not button_id:
            callback_text = str(_field(event, "text", "") or "").strip()
            if callback_text and await _handle_text_quality_fallback(bot, event, callback_text):
                return
            logger.warning("MAXRubika callback has no button_id or recognized quality text: %r", event)
            return
        if not button_id.startswith("rbdl:") and await _handle_text_quality_fallback(bot, event, button_id):
            return
        if await _handle_support_callback(bot, event, button_id):
            return
        if await _handle_broadcast_callback(bot, event, button_id):
            return
        if button_id == "rbjoin:check":
            joined, channel, join_link, join_error = await _rubika_membership(bot, event)
            if joined:
                await _send_text(bot, chat_id, "✅ عضویت تأیید شد. حالا لینک یوتیوب را بفرست.")
            else:
                await _prompt_rubika_join(bot, chat_id, channel, join_link, join_error)
            return
        if button_id == "rbtst:ping":
            await _send_text(bot, chat_id, "✅ Callback کی‌پد MAXRubika سالم دریافت شد.")
            return
        if button_id.startswith("rbdl:"):
            await _download_choice(bot, event)
            return
        logger.warning("Unknown MAXRubika callback: %s", button_id)
        if chat_id:
            await _send_text(bot, chat_id, "دکمه شناسایی نشد. لطفاً لینک را دوباره ارسال کن.")

    @bot.on_message()
    async def message_handler(bot, event):
        global _RUBIKA_LOOP
        _RUBIKA_LOOP = asyncio.get_running_loop()
        update_type = str(_field(event, "update_type", "") or "").replace("_", "").casefold()
        chat_id = str(_field(event, "chat_id", "") or "")
        inbound_text = str(_field(event, "text", "") or "").strip()
        inbound_button_id = _callback_button_id(event)

        # MAXRubika can surface keypad actions through either decorator.
        if inbound_button_id.startswith("rbdl:"):
            logger.info("Rubika quality button received through on_message: %s", inbound_button_id)
            await _download_choice(bot, event)
            return
        if update_type in {"inlinemessage", "eventdata"}:
            if inbound_text and await _handle_text_quality_fallback(bot, event, inbound_text):
                return
            logger.debug("Ignoring non-conversation Rubika update in message handler: %s", update_type)
            return
        if update_type and update_type not in {"newmessage", "message"}:
            logger.debug("Ignoring non-new Rubika update in message handler: %s", update_type)
            return
        if not chat_id or not _is_private_event(event):
            return
        author_id = _event_user_id(event)
        text = inbound_text
        # Chat-keypad selections arrive as text; resolve before other waiting states.
        if text and await _handle_text_quality_fallback(bot, event, text):
            return

        if author_id:
            try:
                await asyncio.to_thread(_record_rubika_user, author_id, chat_id)
            except Exception:
                logger.exception("Could not record MAXRubika user")

        if text.casefold() in {"✅ تست دکمه روبیکا", "تست دکمه روبیکا"}:
            await _send_text(bot, chat_id, "✅ کی‌پد روبیکا سالم است؛ لمس دکمه به پیام جدید تبدیل شد.", chat_keypad=_main_chat_keypad())
            return

        if text.casefold() in {"ارتباط با پشتیبانی", "پشتیبانی"}:
            await _start_support(bot, event)
            return
        if text.casefold() in {"ارسال", "ارسال برای بررسی", "انصراف"}:
            candidates = [
                (key, value) for key, value in _SUPPORT_PENDING.items()
                if value.get("chat_id") == chat_id and not value.get("processing")
            ]
            if candidates:
                key, pending_support = max(candidates, key=lambda item: item[1].get("created", 0))
                action = "send" if text.casefold() != "انصراف" else "cancel"
                await _handle_support_callback(bot, event, f"rbsup:{action}:{key}")
                return
        if text.casefold() in {"بررسی عضویت", "بررسی"}:
            joined, channel, join_link, join_error = await _rubika_membership(bot, event)
            if joined:
                await _send_text(bot, chat_id, "✅ عضویت تأیید شد. حالا لینک یوتیوب را ارسال کن.")
            else:
                await _prompt_rubika_join(bot, chat_id, channel, join_link, join_error)
            return
        if text.casefold() in {"راهنما", "/help"}:
            await _send_text(bot, chat_id, "لینک یوتیوب را بفرست. برای پشتیبانی از دکمه پایین استفاده کن.", chat_keypad=_main_chat_keypad())
            return
        if text.casefold() in {"/cancel", "لغو /cancel", "لغو"}:
            _BROADCAST_WAITING.discard(chat_id)
            _TEST_UPLOAD_WAITING.pop(chat_id, None)
            _SUPPORT_WAITING.pop(chat_id, None)
            for key, pending in list(_SUPPORT_PENDING.items()):
                if pending.get("chat_id") == chat_id:
                    _SUPPORT_PENDING.pop(key, None)
            await _send_text(bot, chat_id, "عملیات جاری لغو شد.\nمی‌توانی درخواست جدید ارسال کنی.", chat_keypad=_main_chat_keypad())
            return

        if text.startswith("/"):
            handled = await _run_owner_command(bot, event, text)
            if not handled:
                await _send_text(bot, chat_id, "دستور شناخته نشد. برای راهنما /help را بفرست.")
            return

        test_slug = _TEST_UPLOAD_WAITING.get(chat_id)
        if test_slug:
            if _is_video_event(event):
                _TEST_UPLOAD_WAITING.pop(chat_id, None)  # exactly one media item per command
                await _handle_owner_test_upload(bot, event, test_slug)
            else:
                await _send_text(bot, chat_id, "فقط یک فایل ویدیویی بفرست. برای لغو /cancel را ارسال کن.", chat_keypad=_cancel_chat_keypad())
            return

        if text.casefold() in {"تأیید و ارسال", "ارسال همگانی", "انصراف"}:
            candidates = [
                (key, value) for key, value in _BROADCAST_PENDING.items()
                if value.get("owner_chat_id") == chat_id and not value.get("processing")
            ]
            if candidates:
                key, pending_broadcast = max(candidates, key=lambda item: item[1].get("created", 0))
                action = "send" if text.casefold() != "انصراف" else "cancel"
                await _handle_broadcast_callback(bot, event, f"rbbroadcast:{action}:{key}")
                return

        if chat_id in _BROADCAST_WAITING:
            message_id = _message_id(event)
            if not message_id:
                await _send_text(bot, chat_id, "شناسه پیام دریافت نشد؛ دوباره ارسال کن یا /cancel را بزن.")
                return
            key = uuid.uuid4().hex[:12]
            _BROADCAST_WAITING.discard(chat_id)
            _BROADCAST_PENDING[key] = {"owner_chat_id": chat_id, "message_id": message_id, "created": time.monotonic(), "processing": False}
            await _send_text(bot, chat_id, "این محتوا برای کاربران ثبت‌شده ارسال شود؟", chat_keypad=_broadcast_confirmation_keypad(key), resize_keyboard=True, one_time_keyboard=False)
            return

        waiting = _SUPPORT_WAITING.get(chat_id)
        if waiting:
            await _receive_support_content(bot, event, waiting)
            return

        url = _extract_url(text)
        if url:
            await _handle_link(bot, event, url)


    return bot


def start_rubika_bot() -> threading.Thread | None:
    """Start MAXRubika Bot through its documented async long-polling entry point."""
    token = (os.getenv("RUBIKA_TOKEN") or "").strip()
    if not token:
        logger.warning("RUBIKA_TOKEN تنظیم نشده است؛ فقط تلگرام اجرا می‌شود.")
        return None

    try:
        from importlib.metadata import version as package_version
        from maxrubika import Bot as _Bot
        installed_version = package_version("maxrubika")
        if installed_version != "1.22.1":
            raise RuntimeError(f"نسخه MAXRubika باید 1.22.1 باشد؛ نسخه نصب‌شده: {installed_version}")
        # Do not inspect decorator methods on the Bot class here. In MAXRubika
        # 1.22.1 the decorator bridge is exposed by the constructed Bot instance.
        # build_rubika_bot() validates those bound methods immediately after
        # constructing the instance, before registering any handlers.
        if not callable(_Bot):
            raise RuntimeError("کلاس Bot در MAXRubika قابل ساخت نیست.")
    except Exception as exc:
        raise RuntimeError(f"راه‌اندازی MAXRubika ناموفق بود: {exc}") from exc

    def runner():
        global _RUBIKA_BOT, _RUBIKA_LOOP

        async def serve():
            global _RUBIKA_BOT, _RUBIKA_LOOP
            retry_delay = 2.0
            while True:
                bot = None
                try:
                    bot = build_rubika_bot(token)
                    _RUBIKA_BOT = bot
                    _RUBIKA_LOOP = asyncio.get_running_loop()
                    logger.info(
                        "MAXRubika %s initialized; handlers registered; starting native polling.",
                        installed_version,
                    )
                    await bot.start()
                    logger.warning("MAXRubika bot.start() returned; polling will reconnect.")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    error_text = f"{type(exc).__name__}: {exc}".casefold()
                    fatal_auth = any(marker in error_text for marker in (
                        "unauthorized", "invalid token", "token is invalid", "authentication failed",
                    ))
                    if fatal_auth:
                        logger.error("MAXRubika polling stopped because credentials were rejected: %s", str(exc)[:300])
                        break
                    logger.exception("MAXRubika polling disconnected; reconnecting in %.1fs", retry_delay)
                finally:
                    if bot is not None:
                        closer = getattr(bot, "close", None) or getattr(bot, "disconnect", None)
                        if callable(closer):
                            try:
                                close_result = closer()
                                if inspect.isawaitable(close_result):
                                    await close_result
                            except Exception:
                                logger.debug("MAXRubika connection cleanup failed", exc_info=True)
                    if _RUBIKA_BOT is bot:
                        _RUBIKA_BOT = None
                await asyncio.sleep(retry_delay)
                retry_delay = min(60.0, retry_delay * 2.0)


        try:
            asyncio.run(serve())
        except Exception:
            logger.exception("MAXRubika bot stopped with an error; Telegram remains active")
        finally:
            _RUBIKA_BOT = None
            _RUBIKA_LOOP = None

    thread = threading.Thread(target=runner, name="maxrubika-bot", daemon=True)
    thread.start()
    logger.info("MAXRubika polling thread started for @%s", OWNER_USERNAME)
    return thread
