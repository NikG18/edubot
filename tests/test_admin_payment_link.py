"""Check the real admin card and SBP flow with offline Telegram and T-Bank responses."""
import asyncio
import os
import unittest
import uuid
from contextlib import nullcontext
from unittest.mock import AsyncMock, patch

from tests.test_records_accounting_integration import TelegramTestCase


class AdminPaymentLinkTests(TelegramTestCase):
    async def test_admin_link_requires_private_admin_chat_before_any_lookup(self):
        with patch.object(self.app._db, 'get_booking', AsyncMock()) as lookup:
            await self.feed(42, callback='admin_booking_link_80')
            await self.feed(callback='admin_booking_link_80', chat={'id': -10, 'type': 'group'})
            await self.feed(callback='admin_booking_link_80', chat={'id': 42, 'type': 'private'})
            await self.feed(callback='admin_booking_link_80_extra')
            lookup.assert_not_awaited()
        self.assertEqual(len(self.session.calls), 3)
        self.assertTrue(all(type(m).__name__ == 'AnswerCallbackQuery' and m.show_alert
                            for m in self.session.calls))

    async def test_admin_card_reuses_bank_payment_and_only_admin_gets_the_link(self):
        import payments
        import payment_reuse_telegram as payment
        booking = dict(id=80, tutor_id=7, status='confirmed', subject='Химия & ЕГЭ',
                       date='12.11.2026', time_slot='12:00-13:00', username='Ученица',
                       user_id=20, student_id=30, user_platform='vk', booking_type='regular',
                       amount=250050, tinkoff_payment_id='old', updated_at=None)
        url = 'https://qr.example.test/pay?x=1&y=2'
        with patch.multiple(self.app._db, get_booking=AsyncMock(return_value=booking),
                            get_all_tutors=AsyncMock(return_value={}),
                            set_booking_payment_delivery_state=AsyncMock()), \
             patch.multiple(self.legacy, send_to_user=AsyncMock(), send_to_tutor=AsyncMock(),
                            update_booking=AsyncMock(), create_and_send_payment=AsyncMock()), \
             patch.object(payment, '_distributed_lock', return_value=nullcontext()) as lock, \
             patch.object(payment, '_matching_package_candidate_exists', AsyncMock(return_value=False)), \
             patch.object(payments, 'api_call', AsyncMock(side_effect=[
                 {'Success': True, 'Status': 'NEW'}, {'Success': True, 'Data': url}])) as api:
            await self.feed(callback='admin_booking_view_80')
            self.assertEqual(self.callbacks(), {'admin_booking_link_80', 'admin_booking_cancel_80',
                                                'admin_booking_history_80', 'admin_bookings'})
            await self.feed(callback='admin_booking_link_80')
            lock.assert_called_once_with('booking-payment:80')
            self.assertEqual([x.args[0] for x in api.await_args_list], ['GetState', 'GetQr'])
            self.assertEqual(api.await_args.args[1]['PaymentId'], 'old')
            self.legacy.create_and_send_payment.assert_not_awaited()
            self.legacy.send_to_user.assert_not_awaited()
            self.legacy.send_to_tutor.assert_not_awaited()
            self.legacy.update_booking.assert_not_awaited()
            self.app._db.set_booking_payment_delivery_state.assert_not_awaited()
        self.assertEqual([m.chat_id for m in self.session.calls if type(m).__name__ == 'SendMessage'],
                         [self.admin])
        link = self.screen()
        self.assertIn('Химия &amp; ЕГЭ', link.text)
        self.assertIn('2500.50', link.text)
        self.assertIn('https://qr.example.test/pay?x=1&amp;y=2', link.text)
        self.assertNotIn('Ученица', link.text)
        if link.reply_markup:
            self.assertEqual(link.reply_markup.inline_keyboard[0][0].copy_text.text, url)


@unittest.skipUnless(os.getenv('TAX_TEST_DATABASE_URL'), 'requires disposable PostgreSQL')
class AdminPaymentLinkDatabaseTests(TelegramTestCase):
    """Run the actual dispatcher, locking, pricing, fiscal snapshot and booking SQL."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        import asyncpg
        import fiscal_agent
        import payment_reuse_telegram as payment
        import payments
        import subscription_hardening as subs
        self.db = self.app._db
        schema = 'link_test_' + uuid.uuid4().hex
        dsn = os.environ['TAX_TEST_DATABASE_URL']
        conn = await asyncpg.connect(dsn)
        self.addAsyncCleanup(conn.close)
        await conn.execute(f'CREATE SCHEMA {schema}')
        self.addAsyncCleanup(conn.execute, f'DROP SCHEMA {schema} CASCADE')
        self.pool = await asyncpg.create_pool(dsn, min_size=1, max_size=6,
                                              server_settings={'search_path': schema})
        self.addAsyncCleanup(self.pool.close)
        self.enterContext(patch.object(self.db._legacy, 'pool', None))
        self.enterContext(patch.object(self.db, '_sync_booking_record_safely', AsyncMock()))
        self.enterContext(patch.object(payment, '_schema_ready', False))
        self.enterContext(patch.object(subs, '_SCHEMA_READY', False))
        self.enterContext(patch.object(fiscal_agent, '_schema_ready', False))
        self.enterContext(patch.multiple(self.legacy, send_to_tutor=AsyncMock(), send_to_user=AsyncMock()))
        self.api = self.enterContext(patch.object(payments, 'api_call', AsyncMock(side_effect=self.bank)))
        with patch.object(asyncpg, 'create_pool', AsyncMock(return_value=self.pool)):
            await self.db.init_db()
        self.tid = await self.pool.fetchval(
            "INSERT INTO tutors(name, inn) VALUES('Tutor', '123456789012') RETURNING id")
        await fiscal_agent.set_tutor_phone(self.tid, '+79990000001')
        await self.db.add_subject(self.tid, 'Химия', 4000)
        self.bid = await self.db.add_booking(self.tid, 20, 'Student', 'Химия', '12.11.2026',
                                             '12:00-13:00', user_platform='vk')
        await self.db.change_booking_status(self.bid, 'confirmed')
        await self.db.set_booking_payment_delivery_state(self.bid, 'not_sent')
        await self.db.set_student_email('vk', 20, 'student@example.test')
        await self.db.set_student_email('telegram', 20, 'other@example.test')
        self.button = f'admin_booking_link_{self.bid}'

    async def bank(self, method, params):
        if method == 'GetState':
            status = 'DEADLINE_EXPIRED' if params['PaymentId'] == 'expired' else 'NEW'
            return {'Success': True, 'Status': status}
        if method == 'Init':
            return {'Success': True, 'PaymentId': 'fresh'}
        if method == 'GetQr':
            return {'Success': True, 'Data': 'https://qr.example.test/' + params['PaymentId']}
        if method == 'Cancel':
            return {'Success': True}
        raise AssertionError(method)

    async def test_first_admin_link_then_student_can_still_pay(self):
        await self.feed(callback=self.button)
        self.assertIn('https://qr.example.test/fresh', self.screen().text)
        self.assertEqual([c.args[0] for c in self.api.await_args_list], ['Init', 'GetQr'])
        params = self.api.await_args_list[0].args[1]
        self.assertTrue(params['OrderId'].startswith(f'booking_{self.bid}_'))
        self.assertEqual(params['Receipt']['Email'], 'student@example.test')
        self.assertEqual(params['Amount'], 400000)
        current = await self.db.get_booking(self.bid)
        self.assertEqual((current['status'], current['tinkoff_payment_id'], current['amount']),
                         ('confirmed', 'fresh', 400000))
        self.assertEqual(current['payment_delivery_state'], 'not_sent')
        self.assertIsNone(current['payment_msg_id'])
        self.legacy.send_to_user.assert_not_awaited()
        self.legacy.send_to_tutor.assert_not_awaited()
        self.assertEqual(await self.db.get_booking_id_by_payment_id('fresh'), self.bid)
        self.assertEqual(await self.pool.fetchval(
            "SELECT amount FROM fiscal_receipts WHERE payment_id='fresh'"), 400000)

    async def test_expired_concurrent_requests_keep_amount_commission_and_student_message(self):
        await self.db.update_booking(self.bid, tinkoff_payment_id='expired', amount=150000,
                                     commission_percent=15, payment_msg_id=232)
        await self.db.set_booking_payment_delivery_state(self.bid, 'sent')
        await asyncio.gather(self.feed(callback=self.button), self.feed(callback=self.button))
        calls = self.api.await_args_list
        self.assertEqual([c.args[0] for c in calls], ['GetState', 'Init', 'GetQr', 'GetState', 'GetQr'])
        self.assertEqual(calls[1].args[1]['Amount'], 150000)
        self.assertEqual(calls[-1].args[1]['PaymentId'], 'fresh')
        current = await self.db.get_booking(self.bid)
        self.assertEqual((current['amount'], current['commission_percent']), (150000, 15))
        self.assertEqual((current['payment_delivery_state'], current['payment_msg_id']), ('sent', 232))
        self.assertEqual(await self.pool.fetchval('SELECT COUNT(*) FROM fiscal_receipts'), 1)
        self.assertEqual(len([c for c in self.session.calls if type(c).__name__ == 'SendMessage'
                              and 'https://qr.example.test/fresh' in c.text]), 2)

    async def test_cancellation_during_first_init_never_reopens_booking(self):
        async def cancel_during_init(method, params):
            if method == 'Init':
                await self.db.change_booking_status(self.bid, 'cancelled')
            return await self.bank(method, params)
        self.api.side_effect = cancel_during_init
        await self.feed(callback=self.button)
        self.assertEqual([c.args[0] for c in self.api.await_args_list], ['Init', 'GetQr', 'Cancel'])
        self.assertNotIn('https://', self.screen().text)
        current = await self.db.get_booking(self.bid)
        self.assertEqual(current['status'], 'cancelled')
        self.assertIsNone(current['tinkoff_payment_id'])

    async def test_conflicting_package_and_missing_email_do_not_charge_or_message_student(self):
        await self.pool.execute('UPDATE student_profiles SET email=NULL')
        await self.feed(callback=self.button)
        self.assertIn('e-mail', self.screen().text)
        await self.db.set_student_email('vk', 20, 'student@example.test')
        await self.db.add_pending_subscription(20, self.tid, 'Химия', 12, 5, 12000, 'pkg', 'vk')
        await self.feed(callback=self.button)
        self.assertIn('абонемент', self.screen().text)
        self.assertEqual(await self.pool.fetchval('SELECT COUNT(*) FROM pending_subscriptions'), 1)
        self.api.assert_not_awaited()
        self.legacy.send_to_user.assert_not_awaited()
        self.legacy.send_to_tutor.assert_not_awaited()

    async def test_ineligible_cards_and_stale_buttons_never_reach_bank(self):
        for status, kind, subject in (
            ('pending', 'regular', 'Химия'), ('paid', 'regular', 'Химия'),
            ('completed', 'regular', 'Химия'), ('cancelled', 'regular', 'Химия'),
            ('confirmed', 'trial', 'Химия'), ('confirmed', 'regular', 'Пробное: Химия'),
        ):
            with self.subTest(status=status, kind=kind, subject=subject):
                await self.pool.execute('UPDATE bookings SET status=$1, booking_type=$2, subject=$3',
                                        status, kind, subject)
                await self.feed(callback=f'admin_booking_view_{self.bid}')
                self.assertNotIn(self.button, self.callbacks())
                await self.feed(callback=self.button)
                self.assertNotIn('https://', self.screen().text)
        self.api.assert_not_awaited()

    async def test_uncertain_processing_and_paid_bank_status_do_not_issue_links(self):
        await self.db.update_booking(self.bid, tinkoff_payment_id='existing', amount=200000)
        for status in ('AUTHORIZING', 'CONFIRMED', 'AUTHORIZED', 'CANCELED', 'UNKNOWN', None):
            with self.subTest(status=status):
                self.api.reset_mock()
                self.api.side_effect = [{'Success': bool(status), 'Status': status}]
                await self.feed(callback=self.button)
                self.api.assert_awaited_once_with('GetState', {'PaymentId': 'existing'})
                self.assertNotIn('https://', self.screen().text)
        self.assertEqual((await self.db.get_booking(self.bid))['status'], 'confirmed')

    async def test_student_still_receives_admin_initiated_payment_through_own_menu(self):
        bid = await self.db.add_booking(self.tid, 20, 'Student', 'Химия', '12.11.2026',
                                        '13:00-14:00', user_platform='telegram')
        await self.db.change_booking_status(bid, 'confirmed')
        await self.feed(callback=f'admin_booking_link_{bid}')
        self.assertIn('https://qr.example.test/fresh', self.screen().text)
        with patch('legal_telegram._send_student_legal_before_payment', AsyncMock()) as documents:
            await self.feed(20, callback=f'pay_single_{bid}')
            documents.assert_awaited_once_with(20, bid)
        self.assertEqual([c.args[0] for c in self.api.await_args_list],
                         ['Init', 'GetQr', 'GetState', 'GetQr'])
        messages = [m for m in self.session.calls if type(m).__name__ == 'SendMessage' and m.chat_id == 20]
        self.assertEqual(len(messages), 1)
        keys = messages[0].reply_markup.inline_keyboard
        self.assertEqual(keys[0][0].url, 'https://qr.example.test/fresh')
        self.assertEqual(keys[1][0].callback_data, f'pay_single_{bid}')
        self.assertEqual((await self.db.get_booking(bid))['payment_delivery_state'], 'sent')

    async def test_old_link_is_not_shown_if_payment_arrives_during_qr_request(self):
        await self.db.update_booking(self.bid, tinkoff_payment_id='existing', amount=200000)

        async def paid_during_qr(method, params):
            if method == 'GetQr':
                await self.db.change_booking_status(self.bid, 'paid')
            return await self.bank(method, params)

        self.api.side_effect = paid_during_qr
        await self.feed(callback=self.button)
        self.assertIn('изменились', self.screen().text)
        self.assertNotIn('https://', self.screen().text)
        self.assertEqual((await self.db.get_booking(self.bid))['status'], 'paid')

    async def test_missing_qr_retries_same_payment_and_does_not_send_failure_to_student(self):
        self.api.side_effect = [{'Success': True, 'PaymentId': 'fresh'}, {}, {}]
        await self.feed(callback=self.button)
        self.assertIn('Платёж создан', self.screen().text)
        self.assertNotIn('https://', self.screen().text)
        self.api.side_effect = self.bank
        await self.feed(callback=self.button)
        self.assertIn('https://qr.example.test/fresh', self.screen().text)
        self.assertEqual([c.args[0] for c in self.api.await_args_list],
                         ['Init', 'GetQr', 'GetQr', 'GetState', 'GetQr'])
        self.legacy.send_to_user.assert_not_awaited()
        self.legacy.send_to_tutor.assert_not_awaited()
