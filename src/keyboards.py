from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

main = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="ارتباط با پشتیبانی")],
        [KeyboardButton(text="راهنما")],
    ],
    resize_keyboard=True,
    input_field_placeholder="لینک ویدیوی یوتیوب را بفرستید",
)
