import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from src.Sender.handler import rt as sender_router
from src.admin import router as admin_router
from src.branding import branding_request_middleware
from src.config import TOKEN, validate_config
from src.download import rt as download_router
from src.handlers import router
from src.youtube_channels import watcher_loop

logger = logging.getLogger(__name__)


async def main() -> None:
    validate_config()
    dp = Dispatcher()
    bot = Bot(
        token=TOKEN,
        timeout=180,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    bot.session.middleware(branding_request_middleware)
    dp.include_routers(admin_router, sender_router, router, download_router)
    watcher_task = asyncio.create_task(watcher_loop(bot), name="youtube-channel-watcher")
    try:
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        watcher_task.cancel()
        try:
            await watcher_task
        except asyncio.CancelledError:
            pass
        await bot.session.close()
