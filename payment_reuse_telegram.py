"""Идемпотентная оплата занятия через СБП для Telegram entrypoint.

Действующий T-Bank PaymentId используется повторно. После DEADLINE_EXPIRED
создаётся новый платёж для той же брони с сохранением цены и комиссии. Кнопку СБП можно получать заново через
GetQr для того же PaymentId, поэтому потеря старого сообщения не требует нового Init
и не порождает повторных уведомлений преподавателю.
"""

import asyncio
import json

import database as _db
import Bot_test as app
import payments as _payments
from booking_visibility_rules import can_request_admin_link
from fiscal_agent import get_tutor_phone
from fiscal_receipts import snapshot_booking_prepayment
from runtime_hardening import _distributed_lock
from subscription_resolution import _matching_package_candidate_exists

legacy = app.legacy
_booking_locks: dict[int, asyncio.Lock] = {}
_schema_ready = False


def _lock_for(booking_id: int) -> asyncio.Lock:
    lock = _booking_locks.get(booking_id)
    if lock is None:
        lock = asyncio.Lock()
        _booking_locks[booking_id] = lock
    return lock


async def _ensure_payment_url_schema():
    global _schema_ready
    if _schema_ready:
        return
    await _db._ensure_pool()
    async with _db._legacy.pool.acquire() as conn:
        await conn.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS payment_url TEXT")
    _schema_ready = True


async def _save_payment_url(booking_id: int, payment_url: str):
    await _ensure_payment_url_schema()
    async with _db._legacy.pool.acquire() as conn:
        await conn.execute(
            "UPDATE bookings SET payment_url=$1, updated_at=NOW() WHERE id=$2",
            payment_url,
            booking_id,
        )


async def _respond(source, text: str):
    if isinstance(source, legacy.types.Message):
        await source.answer(text)
    elif isinstance(source, legacy.types.CallbackQuery):
        try:
            await source.message.edit_text(text)
        except legacy.TelegramBadRequest:
            await source.message.answer(text)


async def _send_payment_link(source, bot, booking, booking_id: int, payment_url: str, price_rub) -> bool:
    student_msg = (
        f"💳 Оплата через СБП — {price_rub:g} руб.:\n"
        f"📚 {booking['subject']}\n"
        f"📅 {booking['date']} (МСК) {booking['time_slot']}\n\n"
        "Нажмите кнопку ниже и выберите банк."
    )
    platform = booking.get("user_platform", "telegram")
    if platform == "telegram":
        keyboard = legacy.InlineKeyboardMarkup(inline_keyboard=[
            [legacy.InlineKeyboardButton(text="💳 Оплатить через СБП", url=payment_url)],
            [legacy.InlineKeyboardButton(
                text="🔄 Получить ссылку заново", callback_data=f"pay_single_{booking_id}",
            )],
        ])
        try:
            sent = await bot.send_message(booking["user_id"], student_msg, reply_markup=keyboard)
        except Exception:
            legacy.logging.exception("Не удалось отправить Telegram ссылку оплаты booking=%s", booking_id)
            return False
        await legacy.update_booking(booking_id, payment_msg_id=sent.message_id)
        return True

    keyboard = json.dumps({
        "inline": True,
        "buttons": [[{
            "action": {
                "type": "open_link",
                "link": payment_url,
                "label": "💳 Оплатить через СБП",
            }
        }]],
    })
    return bool(await legacy.send_to_user(
        booking["user_id"],
        platform,
        student_msg,
        keyboard_vk=keyboard,
    ))


async def _sbp_link_for_existing(payment_id: str):
    try:
        return await _payments.get_sbp_payment_link(str(payment_id))
    except Exception:
        legacy.logging.exception("Не удалось получить СБП-ссылку payment_id=%s", payment_id)
        return None


async def _idempotent_create_and_send_payment(source, bot, booking, email, booking_id):
    return await _booking_payment(source, booking_id, link_only=False, bot=bot, email=email)


async def get_admin_payment_link(message, booking_id: int):
    """Share the two student bots' payment lock, without running delivery hooks."""
    async with _distributed_lock(f"booking-payment:{booking_id}"):
        result = await _booking_payment(message, booking_id, link_only=True)
        if not result.get("payment_url"):
            return None  # The private chat already received the reason.
        current = await _db.get_booking(booking_id)
        if (not can_request_admin_link(current)
                or current.get("tinkoff_payment_id") != result["payment_id"]
                or (current.get("amount") or 0) <= 0
                or await _matching_package_candidate_exists(current)):
            await message.answer("Данные занятия изменились. Откройте карточку заново.")
            return None
        return current, result["payment_url"]


async def _booking_payment(source, booking_id, *, link_only, bot=None, email=None):
    """In link_only mode only the private admin chat receives errors."""
    booking_id = int(booking_id)
    async with _lock_for(booking_id):
        current = await _db.get_booking(booking_id)
        if not current or current.get("status") not in {"pending", "confirmed"}:
            await _respond(source, "Запись не найдена или её статус уже изменился.")
            return {"payment_id": None, "link_sent": False, "reason": "invalid_booking"}

        if link_only:
            if not can_request_admin_link(current) or not current.get("student_id"):
                await _respond(source, "Для этой записи отдельная оплата недоступна.")
                return {"link_sent": False, "reason": "invalid_booking"}
            # The normal subscription resolver can consume a unit. Looking up
            # a link must never reserve one or activate a pending package.
            if await _matching_package_candidate_exists(current):
                await _respond(source, "Проверьте абонемент ученика. Отдельная ссылка не выдана.")
                return {"link_sent": False, "reason": "subscription_conflict"}

        existing_payment_id = current.get("tinkoff_payment_id")
        renewing = False
        if existing_payment_id:
            if link_only and (current.get("amount") or 0) <= 0:
                await _respond(source, "Проверьте сумму платежа за занятие. Ссылка не выдана.")
                return {"link_sent": False, "reason": "price_missing"}
            action = await _payments.booking_payment_action(str(existing_payment_id))
            if action == "paid":
                if not link_only:
                    await legacy.process_booking_payment_status(booking_id, "CONFIRMED")
                await _respond(source, "✅ Оплата уже получена. Новая ссылка не требуется.")
                return {"payment_id": str(existing_payment_id), "link_sent": False, "reason": "already_paid"}
            if action not in {"renew", "reuse"}:
                await _respond(source, "Не удалось выдать ссылку: платёж обрабатывается или его статус недоступен. Попробуйте позже.")
                return {"payment_id": str(existing_payment_id), "link_sent": False, "reason": action}
            renewing = action == "renew"
        if existing_payment_id and not renewing:
            payment_url = await _sbp_link_for_existing(existing_payment_id)
            if not payment_url:
                await _respond(
                    source,
                    "Не удалось получить ссылку СБП для уже созданного платежа. "
                    "Попробуйте ещё раз через минуту или обратитесь в поддержку. "
                    "Новый платёж автоматически не создаётся, чтобы исключить двойную оплату.",
                )
                return {"payment_id": str(existing_payment_id), "link_sent": False, "reason": "no_sbp_url"}
            if link_only:
                return {"payment_id": str(existing_payment_id), "payment_url": payment_url, "link_sent": False}
            await _save_payment_url(booking_id, payment_url)
            amount_kop = int(current.get("amount") or 0)
            price_rub = amount_kop / 100 if amount_kop else 0
            delivered = await _send_payment_link(source, bot, current, booking_id, payment_url, price_rub)
            return {"payment_id": str(existing_payment_id), "link_sent": delivered, "reused": True}

        if link_only:
            platform = current.get("user_platform") or "telegram"
            email = await _db.get_student_email(platform, int(current["user_id"]))
            if not legacy.valid_email(email):
                await _respond(source, "Для чека нужен e-mail ученика. Попросите его указать адрес в разделе «Оплата».")
                return {"link_sent": False, "reason": "email_required"}

        tutors = await legacy.get_all_tutors()
        tutor = tutors.get(current["tutor_id"])
        if not tutor:
            await _respond(source, "Репетитор не найден.")
            return {"payment_id": None, "link_sent": False, "reason": "tutor_missing"}

        inn = (tutor.get("inn") or "").strip()
        if not inn:
            await _respond(source, "Запись к репетитору недоступна. Напишите в поддержку.")
            return {"payment_id": None, "link_sent": False, "reason": "inn_missing"}
        direct_service = _payments.is_operator_tutor(inn)
        supplier_phone = _payments.OPERATOR_PHONE if direct_service else await get_tutor_phone(current["tutor_id"])
        if not supplier_phone:
            await _respond(source, "Для репетитора не заполнен телефон для кассового чека. Напишите в поддержку.")
            return {"payment_id": None, "link_sent": False, "reason": "supplier_phone_missing"}

        if current.get("amount"):
            amount_kop = int(current["amount"])
            price_rub = amount_kop / 100
        else:
            price_rub = tutor["subjects"].get(current["subject"])
            if not price_rub:
                await _respond(source, "Не указана цена предмета.")
                return {"payment_id": None, "link_sent": False, "reason": "price_missing"}
            amount_kop = int(price_rub) * 100

        if direct_service:
            percent = 0
        else:
            now = legacy.now_msk_naive()
            if tutor.get("commission_mode") == "auto":
                percent, _ = await legacy.calculate_auto_commission(current["tutor_id"], now.year, now.month)
            else:
                percent = tutor.get("commission_percent", 25)

        if renewing:
            percent = current.get("commission_percent", percent)

        description = (
            f"Занятие: {current['subject']} с {tutor['name']} "
            f"{current['date']} {current['time_slot']}"
        )
        payment_url, payment_id = await _payments.create_payment(
            booking_id=booking_id,
            amount_kop=amount_kop,
            description=description,
            tutor_id=current["tutor_id"],
            tutor_name=tutor["name"],
            customer_email=email,
            inn=inn,
            supplier_phone=supplier_phone,
            order_id_prefix="booking",
        )

        if payment_id:
            if renewing or link_only:
                if renewing:
                    attached = await _db.replace_expired_booking_payment(
                        booking_id, str(existing_payment_id), str(payment_id),
                    )
                else:
                    attached = await _db.attach_initial_booking_payment(
                        current, str(payment_id), amount_kop, percent,
                    )
                if not attached:
                    await _payments.cancel_full_payment(str(payment_id))
                    await _respond(source, "Статус занятия изменился. Откройте оплату заново.")
                    return {"payment_id": None, "link_sent": False, "reason": "booking_changed"}
            else:
                await legacy.update_booking(
                    booking_id,
                    status="confirmed",
                    reminded=0,
                    amount=amount_kop,
                    commission_percent=percent,
                    tinkoff_payment_id=payment_id,
                )
            try:
                await snapshot_booking_prepayment(
                    booking_id=booking_id,
                    payment_id=payment_id,
                    amount_kop=amount_kop,
                    customer_email=email,
                    supplier_name=tutor["name"],
                    supplier_inn=inn,
                    supplier_phone=supplier_phone,
                    description=description,
                )
            except Exception:
                legacy.logging.exception("Не удалось сохранить фискальный snapshot booking=%s", booking_id)

        if not payment_id:
            if link_only:
                await _respond(source, "Не удалось создать платёж. Проверьте реквизиты для чека и статус в Т-Банке.")
                return {"payment_id": None, "link_sent": False, "reason": "payment_init_failed"}
            await legacy.send_to_user(
                current["user_id"],
                current.get("user_platform", "telegram"),
                "Ошибка создания платежа. Проверьте кассовые реквизиты или обратитесь в поддержку.",
            )
            return {"payment_id": None, "link_sent": False, "reason": "payment_init_failed"}

        if not payment_url:
            payment_url = await _sbp_link_for_existing(payment_id)
        if not payment_url:
            await _respond(
                source,
                "Платёж создан, но Т-Банк временно не вернул ссылку СБП. "
                "Откройте оплату ещё раз через минуту — будет использован тот же платёж.",
            )
            return {"payment_id": str(payment_id), "link_sent": False, "reason": "no_sbp_url"}

        await _save_payment_url(booking_id, payment_url)
        if link_only:
            return {"payment_id": str(payment_id), "payment_url": payment_url, "link_sent": False}
        refreshed = await _db.get_booking(booking_id) or current
        delivered = await _send_payment_link(source, bot, refreshed, booking_id, payment_url, price_rub)
        if delivered and not renewing:
            await legacy.send_to_tutor(
                refreshed["tutor_id"],
                f"✅ Занятие с {refreshed['username']} подтверждено. Ожидается оплата.",
            )
        return {"payment_id": str(payment_id), "link_sent": delivered, "reused": False, "renewed": renewing}


legacy.create_and_send_payment = _idempotent_create_and_send_payment
