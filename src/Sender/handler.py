import logging

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.Sender.broadcast import BroadcastState
from src.Sender.utils import show_summary
from src.db import Database
from src.user_manager import UserService

logger = logging.getLogger(__name__)
rt = Router()
db = Database()
service = UserService(db)


def is_admin_message(message: Message) -> bool:
    return bool(message.from_user and service.is_admin(message.from_user.id))


@rt.message(Command("sender"))
async def start_broadcast(message: Message, state: FSMContext):
    if not is_admin_message(message):
        await message.reply("این دستور فقط برای مدیر ربات فعال است.")
        return

    await state.clear()
    await state.set_state(BroadcastState.text)
    await message.reply("متن پیام همگانی را ارسال کن:")


@rt.message(Command("cancel"))
@rt.message(F.text.casefold() == "لغو")
async def cancel_handler(message: Message, state: FSMContext) -> None:
    if await state.get_state() is None:
        return
    await state.clear()
    await message.answer("عملیات لغو شد.")


@rt.message(BroadcastState.text)
async def process_text(message: Message, state: FSMContext) -> None:
    clean_text = (message.text or "").strip()
    if not clean_text:
        await message.answer("لطفاً متن پیام را به‌صورت متنی ارسال کن.")
        return
    await state.update_data(text=clean_text)
    await state.set_state(BroadcastState.photo)
    await message.answer("حالا عکس پیام را ارسال کن. برای رد کردن عکس، «بدون عکس» را بفرست.")


@rt.message(BroadcastState.photo)
async def process_photo(message: Message, state: FSMContext) -> None:
    if message.photo:
        await state.update_data(photo=message.photo[-1].file_id)
    elif message.text and message.text.strip() == "بدون عکس":
        await state.update_data(photo=None)
    else:
        await message.answer("یک عکس بفرست یا برای رد کردن این مرحله «بدون عکس» را ارسال کن.")
        return
    await state.set_state(BroadcastState.link)
    await message.answer("لینک دکمه را بفرست؛ اگر لینک نمی‌خواهی «بدون لینک» را ارسال کن.")


@rt.message(BroadcastState.link)
async def process_link(message: Message, state: FSMContext) -> None:
    link = (message.text or "").strip()
    if link == "بدون لینک":
        link = ""
    elif link and not link.startswith(("https://", "http://")):
        await message.answer("لینک باید با https:// یا http:// شروع شود، یا «بدون لینک» را بفرست.")
        return
    await state.update_data(link=link or None)
    await state.set_state(BroadcastState.confirmation)
    await show_summary(message, state)


@rt.callback_query(BroadcastState.confirmation, F.data == "broadcast:yes")
async def process_send_broadcast(callback_query: CallbackQuery, state: FSMContext):
    if not callback_query.from_user or not service.is_admin(callback_query.from_user.id):
        await callback_query.answer("دسترسی ندارید.", show_alert=True)
        return

    data = await state.get_data()
    text = data.get("text", "")
    photo = data.get("photo")
    link = data.get("link")
    markup = None
    if link:
        markup = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="باز کردن لینک", url=link)]]
        )

    await callback_query.answer("ارسال همگانی شروع شد.")
    sent = 0
    failed = 0
    for user_id in db.get_all_users():
        try:
            if photo:
                await callback_query.bot.send_photo(user_id, photo=photo)

            # Send long text as plain text in safe-sized chunks. The link button
            # is attached only to the final message for that user.
            chunks = [text[index:index + 4000] for index in range(0, len(text), 4000)]
            if not chunks and markup:
                chunks = ["برای مشاهده لینک روی دکمه زیر بزنید."]
            for index, chunk in enumerate(chunks):
                is_last = index == len(chunks) - 1
                await callback_query.bot.send_message(
                    user_id,
                    text=chunk,
                    reply_markup=markup if is_last else None,
                    parse_mode=None,
                )
            sent += 1
        except Exception:
            failed += 1
            logger.exception("Broadcast failed for user_id=%s", user_id)

    await callback_query.message.answer(
        f"ارسال همگانی تمام شد.\nموفق: {sent}\nناموفق: {failed}"
    )
    await state.clear()


@rt.callback_query(BroadcastState.confirmation, F.data == "broadcast:no")
async def process_cancel(callback_query: CallbackQuery, state: FSMContext):
    if not callback_query.from_user or not service.is_admin(callback_query.from_user.id):
        await callback_query.answer("دسترسی ندارید.", show_alert=True)
        return
    await callback_query.answer("لغو شد.")
    await callback_query.message.answer("ارسال همگانی لغو شد.")
    await state.clear()
