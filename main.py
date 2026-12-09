import asyncio
import logging
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from src.branding import branding_request_middleware
from src.config import TOKEN, validate_config
from src.telegram import rt as telegram_router
from src.youtube_channels import watcher_loop


async def main() -> None:
    validate_config()
    dispatcher = Dispatcher()
    bot = Bot(
        token=TOKEN,
        timeout=180,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    bot.session.middleware(branding_request_middleware)
    dispatcher.include_router(telegram_router)
    watcher = asyncio.create_task(watcher_loop(bot), name="youtube-channel-watcher")
    try:
        await bot.delete_webhook(drop_pending_updates=False)
        await dispatcher.start_polling(bot, allowed_updates=dispatcher.resolve_used_update_types())
    finally:
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass
        await bot.session.close()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stdout,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    asyncio.run(main())
