from __future__ import annotations

import asyncio
import logging
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from src.branding import branding_request_middleware
from src.config import TOKEN, validate_config
from src.repository import flush_platform_states
from src.rubika import start_rubika_bot
from src.rubino_control import router as rubino_router, rubino_status_loop
from src.rubino_pipeline import rubino_dispatch_loop
from src.telegram import rt as telegram_router
from src.youtube_channels import watcher_loop

logger = logging.getLogger(__name__)


async def _state_flush_loop() -> None:
    while True:
        await asyncio.sleep(300)
        try:
            ok, detail = await asyncio.to_thread(flush_platform_states)
            if not ok:
                logger.warning("State files could not be pushed to GitHub: %s", detail)
        except Exception:
            logger.exception("Periodic state persistence failed")


async def main() -> None:
    validate_config()
    dispatcher = Dispatcher()
    bot = Bot(
        token=TOKEN,
        timeout=180,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    bot.session.middleware(branding_request_middleware)

    # Register the owner-only Rubino router before the general Telegram router
    # so its FSM handlers receive the owner's replies first. This does not
    # replace any existing Telegram or Rubika handlers.
    dispatcher.include_router(rubino_router)
    dispatcher.include_router(telegram_router)

    # MAXRubika runs native long polling on its own event loop/thread so
    # Telegram's aiogram asyncio loop remains independent and responsive.
    try:
        rubika_thread = start_rubika_bot()
    except Exception:
        # A Rubika library/token/API problem must never prevent Telegram startup.
        logger.exception("Rubika could not be initialized; continuing with Telegram")
        rubika_thread = None

    watcher = asyncio.create_task(watcher_loop(bot), name="youtube-channel-watcher")
    state_flusher = asyncio.create_task(_state_flush_loop(), name="platform-state-flusher")
    rubino_status = asyncio.create_task(rubino_status_loop(bot), name="rubino-status-forwarder")
    rubino_dispatch = asyncio.create_task(rubino_dispatch_loop(bot), name="rubino-github-preparation")
    try:
        await bot.delete_webhook(drop_pending_updates=False)
        await dispatcher.start_polling(bot, allowed_updates=dispatcher.resolve_used_update_types())
    finally:
        for task in (watcher, state_flusher, rubino_status, rubino_dispatch):
            task.cancel()
        for task in (watcher, state_flusher, rubino_status, rubino_dispatch):
            try:
                await task
            except asyncio.CancelledError:
                pass
        try:
            ok, detail = await asyncio.to_thread(flush_platform_states)
            if not ok:
                logger.warning("Final state persistence failed: %s", detail)
        except Exception:
            logger.exception("Final state persistence failed")
        await bot.session.close()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stdout,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    asyncio.run(main())
