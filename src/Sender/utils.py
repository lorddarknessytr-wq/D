from aiogram import html
from aiogram.enums import ParseMode
from aiogram.fsm.context import FSMContext
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message


async def show_summary(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    raw_text = data.get("text", "")
    preview_text = raw_text if len(raw_text) <= 3000 else raw_text[:3000] + "… (پیش‌نمایش کوتاه شده است)"
    text = html.quote(preview_text)
    link = data.get("link")
    photo = data.get("photo")

    summary = f"<b>پیش‌نمایش پیام همگانی</b>\n\n<b>متن:</b>\n{text}\n\n"
    summary += f"<b>لینک:</b> {html.quote(link) if link else 'ندارد'}\n"
    summary += f"<b>عکس:</b> {'دارد' if photo else 'ندارد'}"

    if photo:
        await message.answer_photo(photo)
    await message.answer(summary, parse_mode=ParseMode.HTML)

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="تأیید و ارسال", callback_data="broadcast:yes")],
            [InlineKeyboardButton(text="لغو", callback_data="broadcast:no")],
        ]
    )
    await message.answer("پیام برای همه کاربران ارسال شود؟", reply_markup=keyboard)
