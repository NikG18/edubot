"""Private Telegram admin access to a lesson's SBP link, including VK bookings."""

import logging
from html import escape
from urllib.parse import urlsplit

from aiogram import types

from legal_common import BEFORE_PAYMENT_DOC_TYPES, DOCS
from payment_reuse_telegram import get_admin_payment_link


async def _send_link(message, booking, url):
    # Keep the whole message forwardable, without the student's name or e-mail.
    docs = " · ".join(
        f'<a href="{escape(DOCS[key]["url"])}">{escape(DOCS[key]["title"])}</a>'
        for key in BEFORE_PAYMENT_DOC_TYPES
    )
    text = (
        f"Занятие №{booking['id']} · {escape(booking['subject'])}\n"
        f"{escape(booking['date'])} · {escape(booking['time_slot'])} МСК\n"
        f"К оплате через СБП {booking['amount'] / 100:.2f} ₽\n\n"
        f"{escape(url)}\n\n{docs}"
    )
    markup = None
    # Older supported aiogram releases lack CopyTextButton. The URL itself
    # remains selectable even there, and for links over Telegram's copy limit.
    if hasattr(types, "CopyTextButton") and len(url) <= 256:
        markup = types.InlineKeyboardMarkup(inline_keyboard=[[
            types.InlineKeyboardButton(
                text="📋 Скопировать ссылку", copy_text=types.CopyTextButton(text=url)
            )
        ]])
    await message.answer(text, parse_mode="HTML", disable_web_page_preview=True, reply_markup=markup)


def install_telegram_admin_payment_link(legacy):
    @legacy.dp.callback_query(legacy.F.data.regexp(r"^admin_booking_link_[1-9][0-9]{0,9}$"))
    async def admin_booking_link(call):
        message = call.message
        if (call.from_user.id != legacy.ADMING_ID or not isinstance(message, types.Message)
                or message.chat.type != "private" or message.chat.id != legacy.ADMING_ID):
            await legacy.safe_answer(call, "Доступно только администратору в личном чате.", show_alert=True)
            return
        await legacy.safe_answer(call, "Проверяю оплату…")
        bid = int(call.data.rsplit("_", 1)[1])
        try:
            result = await get_admin_payment_link(message, bid)
            if not result:
                return
            current, url = result
            parsed = urlsplit(url)
            if parsed.scheme != "https" or not parsed.hostname or any(c.isspace() for c in url):
                await message.answer("Банк не вернул корректную ссылку СБП. Повторите запрос позже.")
                return
            await _send_link(message, current, url)
        except Exception as exc:
            # Telegram errors may include the full payment link. Do not log them.
            logging.error("Admin payment link failed for booking=%s (%s)", bid, type(exc).__name__)
            await message.answer("Ссылку получить не удалось. Проверьте статус занятия и повторите запрос.")
