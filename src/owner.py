"""Owner identity and persisted private-chat lookup."""
from __future__ import annotations

from src.config import ADMIN, OWNER_USERNAME

_OWNER_CHAT_ID: int | None = None


def is_owner_user(user) -> bool:
    """Authorize by @username first, with numeric ADMIN as a fallback."""
    if user is None:
        return False
    username = (getattr(user, "username", None) or "").strip().lstrip("@").casefold()
    if OWNER_USERNAME and username == OWNER_USERNAME:
        return True
    try:
        return bool(ADMIN and int(getattr(user, "id", 0)) == ADMIN)
    except (TypeError, ValueError):
        return False


def get_owner_chat_id() -> int | None:
    """Get the owner's numeric private chat ID learned from an incoming message."""
    if _OWNER_CHAT_ID:
        return _OWNER_CHAT_ID
    try:
        from src.repository import load_bot_config
        value = load_bot_config().get("owner_chat_id")
        if value:
            return int(value)
    except Exception:
        pass
    return ADMIN if ADMIN > 0 else None


def remember_owner_chat_id(chat_id: int) -> tuple[bool, str]:
    """Persist the private chat ID after the owner starts/messages the bot."""
    global _OWNER_CHAT_ID
    from src.repository import load_bot_config, save_bot_config

    config = load_bot_config()
    try:
        normalized = int(chat_id)
    except (TypeError, ValueError):
        return False, "شناسه گفت‌وگوی مالک معتبر نیست."
    _OWNER_CHAT_ID = normalized
    if int(config.get("owner_chat_id") or 0) == normalized:
        return True, "شناسه گفت‌وگوی مالک قبلاً ثبت شده است."
    config["owner_chat_id"] = normalized
    return save_bot_config(config)
