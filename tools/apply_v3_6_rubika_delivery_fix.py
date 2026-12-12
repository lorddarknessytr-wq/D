#!/usr/bin/env python3
"""Apply TLP v3.6 Rubika keypad/delivery hotfix to src/rubika.py only."""
from __future__ import annotations

import os
import re
from pathlib import Path

ROOT = Path.cwd()

KEYBOARD_FUNCTION = '''def _size_keyboard(key: str, sizes: dict[int, str], audio_sizes: dict[int, str]):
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
'''


TEXT_QUALITY_FUNCTIONS = '''async def _handle_text_quality_fallback(bot, event, text: str) -> bool:
    """Resolve old text-style keypad presses and typed quality labels safely."""
    chat_id = str(_field(event, "chat_id", "") or "")
    author_id = _event_user_id(event)
    raw = str(text or "").strip().casefold()
    # Accept Persian/Arabic numerals copied from localized Rubika clients.
    raw = raw.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    normalized = re.sub(r"[\\s\\u200c\\u200f\\u202a-\\u202e]+", "", raw)
    if not chat_id or not normalized:
        return False

    video_match = re.match(r"^(\\d{2,4})p(?:\\||$)", normalized)
    audio_match = re.match(r"^(?:mp3)?(128|320)(?:kbps)?(?:\\||$)", normalized)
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


'''

UPLOAD_HELPERS = '''async def _upload_rubika_file_id(bot, file_path: Path, file_type: str, request: dict) -> str:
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
            detail = f"{type(exc).__name__}: {str(exc or '')}".replace("\\n", " ")[:220]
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


'''


def replace_function(source: str, start_marker: str, end_marker: str, replacement: str, name: str) -> str:
    start = source.find(start_marker)
    end = source.find(end_marker, start + 1)
    if start < 0 or end < 0:
        raise RuntimeError(f"مرز تابع {name} در src/rubika.py پیدا نشد؛ فایل بدون تغییر باقی ماند.")
    return source[:start] + replacement + source[end:]


def patch_source(source: str) -> str:
    updated = source

    # 1) The keypad must be a documented rows/buttons object with callback IDs.
    updated = replace_function(
        updated,
        "def _size_keyboard(",
        "def _inline_button_count(",
        KEYBOARD_FUNCTION + "\n",
        "_size_keyboard",
    )

    # 2) Remove the long duplicated quality/size list from the image caption.
    preview_start = updated.find("async def _send_preview(")
    thumb_anchor = updated.find("    thumb_url = _thumbnail_url(info)", preview_start)
    lines_anchor = updated.find('    lines = [f"**{title[:350]}**"]', preview_start)
    if preview_start < 0 or thumb_anchor < 0 or lines_anchor < 0:
        raise RuntimeError("بخش متن پیش‌نمایش در src/rubika.py پیدا نشد.")
    compact_caption = '''    lines = [f"**{title[:350]}**"]
    if duration:
        lines.append(f"مدت: {minutes}:{seconds:02d}")
    text = "\\n".join(lines)
'''
    updated = updated[:lines_anchor] + compact_caption + updated[thumb_anchor:]

    # 3) Replace the old parser; this also keeps compatibility with old visible-text buttons.
    updated = replace_function(
        updated,
        "async def _handle_text_quality_fallback(",
        "def build_rubika_bot(",
        TEXT_QUALITY_FUNCTIONS,
        "_handle_text_quality_fallback/_EventButton",
    )

    # 3b) Read custom IDs returned by EventData/ChatKeypad as well as InlineMessage.
    callback_helper = '''def _callback_button_id(event) -> str:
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
'''
    updated = replace_function(
        updated,
        "def _callback_button_id(event)",
        "def _remember_owner_chat_id(",
        callback_helper,
        "_callback_button_id",
    )

    # 4) Keep the proper MAXRubika upload API even if an old branch was checked out.
    upload_start = updated.find("async def _upload_rubika_file_id(")
    download_start = updated.find("async def _download_choice(", upload_start)
    if upload_start < 0 or download_start < 0:
        raise RuntimeError("توابع آپلود/دانلود روبیکا پیدا نشدند.")
    updated = updated[:upload_start] + UPLOAD_HELPERS + updated[download_start:]

    # 5) A server disconnect is transient; include MAXRubika/httpx transport errors in retries.
    if '"server disconnected"' not in updated:
        updated = updated.replace(
            '"timeout", "timed out", "temporarily unavailable",',
            '"timeout", "timed out", "temporarily unavailable", "server disconnected",\n'
            '    "remoteprotocolerror", "connection reset by peer", "connection aborted", "transport error",',
            1,
        )
    # Preserve old markers if this was already patched; add required markers idempotently.
    marker_anchor = '"server disconnected"'
    if marker_anchor not in updated:
        marker_line = '    "status 500", "status 502", "status 503", "status 504",\n'
        if marker_line not in updated:
            raise RuntimeError("فهرست خطاهای گذرا برای آپلود روبیکا پیدا نشد.")
        updated = updated.replace(marker_line, marker_line + '    "server disconnected", "remoteprotocolerror", "connection reset by peer", "connection aborted", "transport error",\n', 1)

    # Explain transient transport failures to the user if helper exists in this branch.
    user_error_anchor = '    elif "timeout" in lowered or "timed out" in lowered:\n'
    if user_error_anchor in updated and 'elif "server disconnected" in lowered' not in updated:
        updated = updated.replace(
            user_error_anchor,
            '    elif "server disconnected" in lowered or "remoteprotocolerror" in lowered:\n'
            '        explanation = "ارتباط با سرور روبیکا هنگام ارسال قطع شد. فایل ذخیره شده است؛ همان کیفیت را دوباره انتخاب کن تا ارسال با همان فایل ادامه یابد."\n'
            + user_error_anchor,
            1,
        )

    # Every Rubika video must pass moderation, including owner requests.
    updated = updated.replace(
        'if media_type == "video" and not bool(request.get("is_owner", False)):',
        'if media_type == "video":',
    )
    updated = updated.replace(
        'if media_type == "video" and request.get("is_owner") is not True:',
        'if media_type == "video":',
    )

    # 6) A failed progress notification must not escape before the download try/except.
    old_progress = '''    request["processing"] = True
    logger.info(
        "Rubika delivery selected: media_type=%s quality=%s",
        media_type, selected,
    )
    await _send_text(bot, chat_id, "⏳ در حال دانلود و آماده‌سازی فایل…")
    try:
'''
    new_progress = '''    request["processing"] = True
    logger.info(
        "Rubika delivery selected: media_type=%s quality=%s",
        media_type, selected,
    )
    try:
        await _send_text(bot, chat_id, "⏳ در حال دانلود و آماده‌سازی فایل…")
    except Exception:
        logger.warning("Could not send Rubika download-progress message; continuing the media job.", exc_info=True)
    try:
'''
    if old_progress in updated:
        updated = updated.replace(old_progress, new_progress, 1)
    else:
        old_progress_legacy = '''    request["processing"] = True
    await _send_text(bot, chat_id, "⏳ در حال دانلود و آماده‌سازی فایل…")
    try:
'''
        new_progress_legacy = '''    request["processing"] = True
    try:
        await _send_text(bot, chat_id, "⏳ در حال دانلود و آماده‌سازی فایل…")
    except Exception:
        logger.warning("Could not send Rubika download-progress message; continuing the media job.", exc_info=True)
    try:
'''
        if old_progress_legacy in updated:
            updated = updated.replace(old_progress_legacy, new_progress_legacy, 1)

    # 7) Make duplicate callbacks harmless; the first handler owns the download.
    updated = updated.replace(
        '''    if request.get("processing"):
        await _send_text(bot, chat_id, "این دانلود قبلاً شروع شده است؛ لطفاً صبر کن.")
        return
''',
        '''    if request.get("processing"):
        logger.info("Ignoring duplicate Rubika quality selection while request is processing: key=%s", key)
        return
''',
        1,
    )

    # 8) callback handler accepts button_id callbacks and legacy text payloads.
    callback_start = updated.find("    @bot.on_callback()")
    callback_end = updated.find("    @bot.on_message()", callback_start)
    if callback_start < 0 or callback_end < 0:
        raise RuntimeError("هندلر callback در src/rubika.py پیدا نشد.")
    callback_block = updated[callback_start:callback_end]
    old_no_button = '''        if not button_id:
            logger.error("MAXRubika callback event has no button_id: %r", event)
            return
'''
    new_no_button = '''        if not button_id:
            callback_text = str(_field(event, "text", "") or "").strip()
            if callback_text and await _handle_text_quality_fallback(bot, event, callback_text):
                return
            logger.warning("MAXRubika callback has no button_id or recognized quality text: %r", event)
            return
        if not button_id.startswith("rbdl:") and await _handle_text_quality_fallback(bot, event, button_id):
            return
'''
    if old_no_button in callback_block:
        callback_block = callback_block.replace(old_no_button, new_no_button, 1)
    elif "recognized quality text" not in callback_block:
        raise RuntimeError("بخش تشخیص button_id در callback_handler با الگوی مورد انتظار فرق دارد.")
    updated = updated[:callback_start] + callback_block + updated[callback_end:]

    # 8b) Log button IDs/EventData explicitly so missing keypad events are diagnosable.
    old_middleware_log = '''                "MAXRubika update received: type=%s chat=%s author=%s text=%s",
                getattr(event, "update_type", None),
                getattr(event, "chat_id", None),
                _event_user_id(event),
                str(getattr(event, "text", "") or "")[:100],
'''
    new_middleware_log = '''                "MAXRubika update received: type=%s event_type=%s button_id=%s chat=%s author=%s text=%s",
                _field(event, "update_type", None),
                _field(event, "event_type", None),
                _callback_button_id(event),
                _field(event, "chat_id", None),
                _event_user_id(event),
                str(_field(event, "text", "") or "")[:100],
'''
    if old_middleware_log in updated:
        updated = updated.replace(old_middleware_log, new_middleware_log, 1)
    elif "event_type=%s button_id=%s" not in updated:
        raise RuntimeError("قالب لاگ رویدادهای روبیکا پیدا نشد؛ فایل بدون تغییر باقی ماند.")

    # 9) Route quality selections from normal chat-keypad messages and InlineMessage.
    old_header = '''        # Bot.on_message() receives NewMessage, UpdatedMessage, RemovedMessage
        # and InlineMessage. Only a new private message should enter the
        # conversation state machine; callbacks have their own handler.
        update_type = str(_field(event, "update_type", "") or "").replace("_", "").casefold()
        if update_type and update_type not in {"newmessage", "message"}:
            logger.debug("Ignoring non-new Rubika update in message handler: %s", update_type)
            return
        chat_id = str(_field(event, "chat_id", "") or "")
        if not chat_id or not _is_private_event(event):
            return
        author_id = _event_user_id(event)
        text = str(getattr(event, "text", "") or "").strip()
'''
    new_header = '''        update_type = str(_field(event, "update_type", "") or "").replace("_", "").casefold()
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
'''
    if old_header in updated:
        updated = updated.replace(old_header, new_header, 1)
    elif 'Rubika quality button received through on_message' not in updated:
        raise RuntimeError("سرآیند message_handler با ساختار شناخته‌شده تفاوت دارد.")

    # Remove the old later fallback so each selection is dispatched exactly once.
    updated = updated.replace('''        if await _handle_text_quality_fallback(bot, event, text):
            return

        url = _extract_url(text)
''', '''        url = _extract_url(text)
''', 1)
    if 'Rubika quality button received through on_message' not in updated:
        raise RuntimeError("مسیر دریافت دکمه در on_message نصب نشد.")
    if "Rubika text keypad selection resolved" not in updated:
        raise RuntimeError("ثبت لاگ انتخاب کیفیت نصب نشد.")

    # Do not let a temporary transport failure while sending the error reply crash the handler.
    choice_start = updated.find("async def _download_choice(")
    choice_end = updated.find("def _broadcast_confirmation_keypad(", choice_start)
    choice_region = updated[choice_start:choice_end]
    error_anchor = '    except Exception as exc:\n        logger.exception("MAXRubika download/send failed")'
    error_pos = choice_region.find(error_anchor)
    if error_pos < 0:
        raise RuntimeError("بلوک مدیریت خطای دانلود روبیکا پیدا نشد.")
    tail = choice_region[error_pos:]
    send_pos = tail.find("        await _send_text(\n")
    if send_pos >= 0 and "Could not report Rubika media delivery failure" not in tail:
        absolute_send = error_pos + send_pos
        call_start = absolute_send
        call_end = tail.find("\n        )", send_pos)
        if call_end < 0:
            raise RuntimeError("پایان پیام خطای ارسال روبیکا پیدا نشد.")
        call_end = error_pos + call_end + len("\n        )")
        original_call = choice_region[call_start:call_end]
        indented_call = "\n".join("    " + line if line else line for line in original_call.split("\n"))
        wrapped_call = (
            "        try:\n" + indented_call
            + "\n        except Exception:\n"
            + "            logger.exception(\"Could not report Rubika media delivery failure because the API connection is unavailable.\")"
        )
        choice_region = choice_region[:call_start] + wrapped_call + choice_region[call_end:]
        updated = updated[:choice_start] + choice_region + updated[choice_end:]

    # 10) Keep Rubika polling alive after temporary network disconnections.
    polling_start = updated.find("        async def serve():", updated.find("def start_rubika_bot()"))
    polling_end_marker = "\n\n        try:\n            asyncio.run(serve())"
    polling_end = updated.find(polling_end_marker, polling_start)
    if polling_start < 0 or polling_end < 0:
        raise RuntimeError("بخش راه‌اندازی polling روبیکا پیدا نشد؛ فایل بدون تغییر باقی ماند.")
    polling_loop = '''        async def serve():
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
'''
    updated = updated[:polling_start] + polling_loop + updated[polling_end:]

    # Do not allow an obsolete upload_url= keyword to survive.
    upload_region = updated[updated.find("async def _upload_rubika_file_id("):updated.find("async def _download_choice(")]
    if "url=upload_url" in upload_region or re.search(r"bot\\.upload_file\\s*,\\s*url\\s*=", upload_region):
        raise RuntimeError("پارامتر منسوخ url= در آپلودر روبیکا باقی مانده است.")
    if 'f"rbdl:v:{key}:{height}"' not in updated or 'f"rbdl:a:{key}:{rate}"' not in updated:
        raise RuntimeError("شناسهٔ اختصاصی دکمه‌های کیپد کیفیت ساخته نشده است.")
    polling_region = updated[updated.find("        async def serve():", updated.find("def start_rubika_bot()")):updated.find("def start_rubika_bot()") + 5000]
    if "while True:" not in polling_region or "reconnecting in" not in polling_region:
        raise RuntimeError("حلقهٔ اتصال مجدد polling روبیکا نصب نشد.")
    if 'کیفیت‌های واقعاً قابل دانلود' in updated:
        raise RuntimeError("متن تکراری فهرست کیفیت هنوز در پیش‌نمایش باقی مانده است.")
    return updated


def main() -> None:
    path = ROOT / "src/rubika.py"
    if not path.is_file():
        raise SystemExit("فایل src/rubika.py پیدا نشد؛ مخزن را از ریشه باز کن.")
    original = path.read_text(encoding="utf-8")
    updated = patch_source(original)
    if updated != original:
        path.write_text(updated, encoding="utf-8", newline="\n")
        print("اصلاح شد: src/rubika.py")
    else:
        print("src/rubika.py از قبل با v3.6 هماهنگ است.")
    print("TLP v3.6 Rubika keypad/delivery fix applied.")


if __name__ == "__main__":
    main()
