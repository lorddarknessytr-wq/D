"""Routes bot notifications: owner PM only for NEW videos and ERRORS; everything else goes to the log group."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Awaitable, Callable

LOG = logging.getLogger("log-router")
_ROOT = Path(__file__).resolve().parent.parent
GROUP_FILE = _ROOT / "rubino" / "log_group.json"


def group_id() -> int | None:
    raw = os.getenv("TLP_LOG_GROUP_ID", "").strip()
    if not raw:
        try:
            raw = str(json.loads(GROUP_FILE.read_text(encoding="utf-8")).get("chat_id") or "")
        except Exception:
            raw = ""
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


def save_group(chat_id: int | None) -> None:
    if chat_id is None:
        GROUP_FILE.unlink(missing_ok=True)
    else:
        GROUP_FILE.parent.mkdir(parents=True, exist_ok=True)
        GROUP_FILE.write_text(json.dumps({"chat_id": int(chat_id)}), encoding="utf-8")


def classify(text: str) -> tuple[str, str]:
    """Return (kind, hashtag): kind is error | new | info."""
    t = (text or "").lstrip()
    if t.startswith(("❌", "⚠️", "⚠")):
        return "error", "#خطا"
    if t.startswith("📤") and "آپلود شد" in t[:200]:
        return "new", "#آپلود_شد"
    if "🆕" in t[:6] or "ویدیوی جدید" in t[:120]:
        return "new", "#ویدیو_جدید"
    if "آماده‌سازی ویدیو در GitHub کامل شد" in t or "ذخیره" in t[:60]:
        return "info", "#ذخیره_ویدیو"
    if "روبینو" in t[:80] or "Runflare" in t[:120]:
        return "info", "#ارسال_روبینو"
    if "عضو" in t[:80] and ("کاربر" in t[:80] or "👤" in t[:10]):
        return "info", "#عضویت_جدید"
    if "دانلود جدید" in t[:60]:
        return "info", "#دانلود_کاربر"
    return "info", "#گزارش"


async def to_group(bot: Any, text: str, tag: str | None = None) -> bool:
    gid = group_id()
    if not gid:
        return False
    body = f"{tag}\n{text}" if tag else text
    try:
        await bot.send_message(gid, body[:3900], disable_web_page_preview=True)
        return True
    except Exception as exc:
        try:
            await bot.send_message(gid, body[:3900], parse_mode=None, disable_web_page_preview=True)
            return True
        except Exception:
            LOG.warning("Could not send to log group: %s", exc)
            return False


async def route(bot: Any, text: str, send_owner: Callable[[str], Awaitable[None]]) -> None:
    kind, tag = classify(text)
    if kind in {"error", "new"} or os.getenv("TLP_GROUP_INFO", "0") == "1":
        await to_group(bot, text, tag)
    if kind in {"error", "new"} or os.getenv("TLP_PM_INFO", "0") == "1":
        await send_owner(text)
