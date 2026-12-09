"""Add the official bold signature to all user-visible bot messages."""
from __future__ import annotations

from html import escape


BRAND_HTML = "<b>✨️ TLP Downloader Bot</b>"
BRAND_PLAIN = "✨️ TLP Downloader Bot"

_TEXT_METHODS = {"SendMessage", "EditMessageText"}
_CAPTION_METHODS = {"SendPhoto", "SendVideo", "SendAudio", "SendDocument", "EditMessageCaption"}


def add_brand(value: str | None, *, parse_mode: object = "HTML") -> str:
    text = value or ""
    if BRAND_PLAIN.casefold() in text.casefold():
        return text
    if parse_mode is None:
        text = escape(text, quote=False)
    return f"{text.rstrip()}\n\n{BRAND_HTML}" if text.strip() else BRAND_HTML


def brand_method(method):
    """Return a copied Telegram method with the footer appended, when applicable."""
    method_name = type(method).__name__
    if method_name not in _TEXT_METHODS and method_name not in _CAPTION_METHODS:
        return method

    field = "text" if method_name in _TEXT_METHODS else "caption"
    value = getattr(method, field, None)
    parse_mode = getattr(method, "parse_mode", "HTML")

    # Photos/media without a caption still receive the required footer.
    if not value and field == "caption":
        value = ""
    elif not value:
        return method

    updates = {field: add_brand(value, parse_mode=parse_mode)}
    # Some legacy broadcast messages explicitly disable parsing. Escape their
    # body and switch only that request to HTML so the footer remains bold.
    if parse_mode is None:
        updates["parse_mode"] = "HTML"
    try:
        return method.model_copy(update=updates)
    except Exception:
        for key, updated in updates.items():
            setattr(method, key, updated)
        return method


async def branding_request_middleware(make_request, bot, method):
    """aiogram client-session middleware; covers messages and media captions."""
    branded = brand_method(method)
    return await make_request(bot, branded)
