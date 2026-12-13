"""Dependency-free validators for owner-only Rubino recovery commands."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

YOUTUBE_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "youtube-nocookie.com", "www.youtube-nocookie.com", "youtu.be", "www.youtu.be",
}


def youtube_video_id(url: str) -> str | None:
    try:
        parsed = urlparse(str(url or "").strip())
    except Exception:
        return None
    if parsed.scheme not in {"http", "https"}:
        return None
    host = (parsed.hostname or "").casefold().rstrip(".")
    if host not in YOUTUBE_HOSTS:
        return None
    value = ""
    if host in {"youtu.be", "www.youtu.be"}:
        value = parsed.path.strip("/").split("/", 1)[0]
    else:
        query = parse_qs(parsed.query)
        value = (query.get("v") or [""])[0]
        if not value:
            parts = [part for part in parsed.path.split("/") if part]
            if len(parts) >= 2 and parts[0] in {"shorts", "live", "embed", "v"}:
                value = parts[1]
    return value if re.fullmatch(r"[A-Za-z0-9_-]{11}", value or "") else None


def channel_identifiers(channel: dict) -> set[str]:
    """Return all stable identifiers accepted by /rubino_seed."""
    fields = ("id", "channel_id", "reference", "handle", "channel_slug", "slug")
    return {str(channel.get(key) or "").strip() for key in fields if str(channel.get(key) or "").strip()}
