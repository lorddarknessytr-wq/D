from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from src.Sender.handler import rt as sender_router
from src.config import TOKEN, validate_config
from src.download import rt as download_router
from src.handlers import router


async def main() -> None:
    validate_config()
    dp = Dispatcher()
    bot = Bot(
        token=TOKEN,
        timeout=180,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp.include_routers(sender_router, router, download_router)

    try:
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await bot.session.close()
