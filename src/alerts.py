"""Owner PM alerts for session problems (YouTube cookies/IP, etc.), rate-limited per key."""
from __future__ import annotations

import threading
import time

_LOCK = threading.Lock()
_PENDING: list[str] = []
_LAST: dict[str, float] = {}


def queue_alert(key: str, text: str, cooldown: float = 6 * 3600) -> None:
    with _LOCK:
        if time.time() - _LAST.get(key, 0.0) < cooldown:
            return
        _LAST[key] = time.time()
        _PENDING.append(text)


def pop_alerts() -> list[str]:
    with _LOCK:
        items = list(_PENDING)
        _PENDING.clear()
    return items
