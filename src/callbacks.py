"""Safe, immediate acknowledgement for Telegram callback queries.

Telegram callback queries must be answered quickly. Long-running handlers may
continue in the background after the spinner is dismissed; their final result
is delivered in the normal chat message by the handler.
"""
from __future__ import annotations

import logging
import time
from collections import OrderedDict
from typing import Any, Awaitable, Callable

LOG = logging.getLogger("telegram-callbacks")
_ACKED: OrderedDict[str, float] = OrderedDict()
_MAX_ACKED = 4096


async def _send_fallback(callback: Any, text: str) -> None:
    message = getattr(callback, "message", None)
    if message is None:
        return
    try:
        await message.answer(text)
    except Exception:
        LOG.debug("Could not send callback fallback message", exc_info=True)


async def answer_callback_once(
    callback: Any,
    text: str | None = None,
    *,
    show_alert: bool = False,
) -> bool:
    """Answer each callback at most once and never fail a business handler.

    When an earlier middleware has already closed the callback spinner, a later
    alert is delivered as a regular chat message instead of making a stale API
    request. This keeps validation feedback visible without re-answering an
    expired Telegram query.
    """
    key = str(getattr(callback, "id", "") or "")
    if key and key in _ACKED:
        _ACKED.move_to_end(key)
        if show_alert and text:
            # The callback spinner is already closed. Validation failures are
            # therefore delivered as a normal chat message instead of an
            # expired Telegram alert. Successful handlers render their own UI.
            await _send_fallback(callback, f"⚠️ {text}")
        return False

    if key:
        _ACKED[key] = time.monotonic()
        while len(_ACKED) > _MAX_ACKED:
            _ACKED.popitem(last=False)

    try:
        await callback.answer(text=text, show_alert=show_alert)
        return True
    except Exception as exc:
        rendered = str(exc).casefold()
        expired = (
            "query is too old" in rendered
            or "query id is invalid" in rendered
            or "response timeout expired" in rendered
        )
        if expired:
            LOG.debug("Telegram callback expired before acknowledgement: %s", key)
        else:
            LOG.warning("Could not acknowledge Telegram callback %s: %s", key, exc)
        if show_alert and text:
            await _send_fallback(callback, f"⚠️ {text}")
        return False


async def callback_ack_middleware(
    handler: Callable[..., Awaitable[Any]],
    event: Any,
    data: dict[str, Any],
) -> Any:
    """Close callback spinners before any handler can perform slow I/O."""
    await answer_callback_once(event, "در حال انجام…")
    return await handler(event, data)
