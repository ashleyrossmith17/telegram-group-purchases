import csv
import io
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import Mock, call

from bot import Conversation, PROFILE_DESCRIPTION, PROFILE_SHORT, Telegram, money, money_input, number_input
from demo import LocalTelegram, run_demo
from service import Purchases, RuleError
from storage import Database


class PurchaseTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.database = Database(Path(folder.name) / 'test.sqlite3')
        self.now = 100
        self.service = Purchases(self.database, {1, 5}, lambda: self.now)
        self.slot = self.service.create(1, 'Организатор', 'Чай', 6, 10_000, 200, 1_000, 1_000)

    def reserve(self, actor, qty):
        return self.service.reserve(actor, str(actor), self.slot, qty)

    def test_change_and_cancel_restore_capacity(self):
        self.reserve(2, 4)
        self.assertEqual(self.service.slot(3, '3', self.slot)['remaining'], 2)
        self.reserve(2, 2)
        self.assertEqual(self.service.slot(3, '3', self.slot)['remaining'], 4)
        self.service.cancel(2, '2', self.slot)
        self.assertEqual(self.service.slot(3, '3', self.slot)['remaining'], 6)
        self.assertTrue(self.service.my_orders(2, '2')[0]['canceled'])

    def test_one_user_has_one_order_per_slot(self):
        first = self.reserve(2, 4)
        second = self.reserve(2, 4)
        self.assertEqual(first['id'], second['id'])
        self.assertEqual(len(self.service.my_orders(2, '2')), 1)

    def test_simultaneous_reservations_cannot_oversell(self):
        ready = Barrier(2)

        def reserve(actor):
            ready.wait(timeout=5)
            try:
                self.reserve(actor, 4)
                return True
            except RuleError:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(reserve, (2, 3))), [False, True])
        self.assertEqual(self.service.slot(1, '1', self.slot)['remaining'], 2)

    def test_deadline_and_notification(self):
        self.reserve(2, 1)
        self.now = 200
        self.assertEqual(self.service.slots(2, '2'), [])
        with self.assertRaisesRegex(RuleError, 'запись|Запись'):
            self.reserve(2, 2)
        notice, = self.service.pending(0, 'bot')
        self.assertEqual((notice['user_id'], notice['status']), (2, 'closed'))
        self.service.acknowledge(0, 'bot', notice['id'])
        self.assertEqual(self.service.pending(0, 'bot'), [])

    def test_permissions_check_role_and_owner(self):
        for actor in (2, 5):
            with self.assertRaises(RuleError):
                self.service.close(actor, str(actor), self.slot)
        self.assertEqual(self.service.slot(1, '1', self.slot)['status'], 'open')

    def test_fixed_price_before_and_after_other_buyer_leaves(self):
        card = self.service.slot(2, 'Алиса', self.slot)
        self.assertEqual(card['unit_total'], 12000)
        self.assertEqual(self.service.quote(2, 'Алиса', self.slot, 2)['total'], 24000)
        order = self.reserve(2, 2)
        self.assertEqual((order['goods'], order['expense'], order['reward'], order['total']),
                         (20000, 2000, 2000, 24000))
        self.reserve(3, 4)
        self.service.cancel(3, '3', self.slot)
        with self.assertRaises(sqlite3.IntegrityError):
            with self.database.transaction(write=True) as db:
                db.execute('UPDATE slots SET unit_reward = 50000 WHERE id = ?', (self.slot,))
        self.service.close(1, '1', self.slot)
        self.service.finish(1, '1', self.slot)
        self.assertEqual(self.service.report(1, '1', self.slot)['totals']['total'], 24000)

    def test_payment_replay_and_overpayment(self):
        order = self.reserve(2, 2)
        self.service.close(1, '1', self.slot)
        self.service.finish(1, '1', self.slot)
        for _ in range(2):
            self.assertEqual(self.service.payment(1, '1', self.slot, order['id'], 5000, 'receipt-1'), 19000)
        with self.assertRaisesRegex(RuleError, 'превышает'):
            self.service.payment(1, '1', self.slot, order['id'], 19001, 'receipt-2')
        totals = self.service.report(1, '1', self.slot)['totals']
        self.assertEqual((totals['paid'], totals['due']), (5000, 19000))

    def test_foreign_keys_and_rollback(self):
        with self.assertRaises(sqlite3.IntegrityError):
            with self.database.transaction(write=True) as db:
                db.execute("INSERT INTO users VALUES (77, 'Проверка')")
                db.execute('INSERT INTO orders(slot_id, user_id, quantity) VALUES (999, 77, 2)')
        with self.database.transaction() as db:
            self.assertIsNone(db.execute('SELECT id FROM users WHERE id = 77').fetchone())

    def test_chat_input(self):
        self.assertEqual(money_input('10,05'), 1005)
        self.assertEqual((money(1005), money(12000)), ('10,05 ₽', '120 ₽'))
        for invalid in ('0', '-1', '1.5', 'чай'):
            with self.assertRaises(ValueError):
                number_input(invalid)

    def test_fill_only_empty_profile_fields(self):
        tg = Telegram('test')
        tg.call = Mock(side_effect=[{'description': ''}, True, {'short_description': 'Наш текст'}])
        tg.fill_profile()
        self.assertEqual(tg.call.call_args_list, [
            call('getMyDescription'), call('setMyDescription', description=PROFILE_DESCRIPTION),
            call('getMyShortDescription')])
        tg.call = Mock(side_effect=[{'description': 'Наш текст'}, {'short_description': ''}, True])
        tg.fill_profile()
        self.assertEqual(tg.call.call_args_list, [
            call('getMyDescription'), call('getMyShortDescription'),
            call('setMyShortDescription', short_description=PROFILE_SHORT)])

    def test_end_to_end_offline(self):
        content, messages = run_demo(verbose=False)
        rows = list(csv.reader(io.StringIO(content.decode('utf-8-sig')), delimiter=';'))
        self.assertEqual(rows[1][-4:], ['20,00', '240,00', '240,00', '0,00'])
        self.assertEqual(rows[-1][3:], ['6', '600,00', '60,00', '60,00', '720,00', '340,00', '380,00'])
        self.assertTrue(any(chat == 3 and 'Итоги рассчитаны' in text for chat, text in messages))
        alice = [text for chat, text in messages if chat == 2]
        self.assertTrue(any('Чай · закупка №1\n120 ₽ за 1 шт.' in text and 'Работа закупщика — 10 ₽' in text for text in alice))
        self.assertTrue(any('Чай · 2 шт. × 120 ₽\nИтого — 240 ₽' in text for text in alice))

    def test_preview_does_not_change_settlement(self):
        self.reserve(2, 2)
        self.reserve(3, 4)
        self.service.close(1, '1', self.slot)
        before = self.service.pending(0, 'bot')
        preview = self.service.preview_settlement(1, '1', self.slot)
        self.assertEqual(preview['total'], 72000)
        self.assertEqual(self.service.my_orders(2, '2')[0]['expense'], 2000)
        self.assertEqual(self.service.slot(1, '1', self.slot)['status'], 'closed')
        self.assertEqual(self.service.pending(0, 'bot'), before)
        self.service.finish(1, '1', self.slot)
        totals = self.service.report(1, '1', self.slot)['totals']
        self.assertEqual(preview, {key: totals[key] for key in preview})

    def test_list_matches_card_for_empty_active_and_canceled(self):
        other = self.service.create(5, 'Другой', 'Кофе', 9, 5000, 200)
        def verify(expected):
            public = {row['id']: row['remaining'] for row in self.service.slots(2, '2')}
            owned = self.service.slots(1, '1', owned=True)
            self.assertEqual(public, {self.slot: expected, other: 9})
            self.assertEqual([row['id'] for row in owned], [self.slot])
            self.assertEqual(self.service.slot(2, '2', self.slot)['remaining'], public[self.slot])
        verify(6)
        self.reserve(2, 3)
        verify(3)
        self.service.cancel(2, '2', self.slot)
        verify(6)

    def test_old_confirmation_is_rejected(self):
        transport = LocalTelegram(verbose=False)
        def call(action, actor, name, **parameters):
            return getattr(self.service, action)(actor, name, **parameters)
        app = Conversation(call, transport)
        user = {'id': 2, 'first_name': 'Алиса'}
        message = {'chat': {'id': 2, 'type': 'private'}, 'from': user}
        def click(action):
            app.handle({'callback_query': {'message': message, 'from': user, 'data': action, 'id': 'x'}})
        def enter(text):
            app.handle({'message': {**message, 'text': text}, 'update_id': 1})
        click(f'qty:{self.slot}')
        enter('3')
        old = transport.last[2][0]['callback_data']
        enter('2')
        current = transport.last[2][0]['callback_data']
        click(old)
        self.assertIn('устарело', transport.messages[-1][1])
        self.assertEqual(self.service.my_orders(2, '2'), [])
        click(current)
        self.assertEqual(self.service.my_orders(2, '2')[0]['quantity'], 2)

    def test_restart_preserves_payment(self):
        order = self.reserve(2, 1)
        self.service.close(1, '1', self.slot)
        self.service.finish(1, '1', self.slot)
        self.service.payment(1, '1', self.slot, order['id'], 5000, 'p')
        reopened = Purchases(Database(self.database.path), {1}, lambda: self.now)
        row, = reopened.my_orders(2, '2')
        self.assertEqual((row['quantity'], row['paid'], row['due']), (1, 5000, 7000))

    def test_contact_before_reserving_and_reply_permissions(self):
        route = self.service.contact(42, 'Покупатель', self.slot)
        self.assertEqual(route['recipient'], 1)
        self.assertEqual(self.service.my_orders(42, 'Покупатель'), [])
        self.assertEqual(self.service.reply_contact(1, '1', route['dialog_id'])['recipient'], 42)
        with self.assertRaises(RuleError):
            self.service.reply_contact(5, 'Другой организатор', route['dialog_id'])

    def test_cancel_slot_and_new_price_requires_new_order(self):
        self.reserve(2, 2)
        self.service.close(1, '1', self.slot)
        with self.assertRaises(RuleError):
            self.service.cancel_slot(5, 'Другой организатор', self.slot)
        self.service.cancel_slot(1, '1', self.slot)
        order, = self.service.my_orders(2, '2')
        self.assertEqual((order['status'], order['canceled'], order['due']), ('canceled', 1, 0))
        notices = self.service.pending(0, 'bot')
        self.assertEqual([(n['user_id'], n['status']) for n in notices], [(2, 'canceled')])
        with self.assertRaises(RuleError):
            self.service.finish(1, '1', self.slot)
        new = self.service.create(1, '1', 'Чай', 6, 10000, 200, 1000, 5000)
        self.assertEqual(self.service.slot(2, '2', new)['remaining'], 6)
        self.assertEqual(len(self.service.my_orders(2, '2')), 1)

    def test_self_order_gets_only_organizer_confirmation(self):
        self.reserve(1, 1)
        self.reserve(2, 1)
        self.service.close(1, '1', self.slot)
        self.assertEqual([n['user_id'] for n in self.service.pending(0, 'bot')], [2])

    def test_upgrade_preserves_old_orders_payments_and_notices(self):
        path = self.database.path.with_name('before-upgrade.sqlite3')
        connection = sqlite3.connect(path)
        try:
            fixture = Path(__file__).parent / 'fixtures' / 'schema_v1.sql'
            connection.executescript(fixture.read_text(encoding='utf-8'))
            connection.executescript("""
                INSERT INTO users VALUES (1, 'Организатор'), (2, 'Покупатель');
                INSERT INTO slots VALUES (1, 1, 'Архив', 6, 10000, 200, 'finished', 3000, 2000),
                                         (2, 1, 'Открытый', 6, 10000, 200, 'open', 0, 0);
                INSERT INTO orders VALUES (1, 1, 2, 2, 0, 3000, 2000), (2, 2, 2, 2, 0, 0, 0);
                INSERT INTO payments VALUES (1, 1, 10000, 'v1', 42);
                INSERT INTO notices VALUES (1, 1, 2, 'finished', 0);
            """)
        finally:
            connection.close()
        for _ in range(2):
            app = Purchases(Database(path), {1}, lambda: 100)
            self.assertIsNone(app.slot(2, '2', 1)['unit_total'])
            self.assertEqual(app.report(1, '1', 1)['totals']['due'], 15000)
            self.assertEqual(app.slot(2, '2', 2)['unit_total'], 10000)
            self.assertEqual(app.slot(2, '2', 2)['remaining'], 4)
            self.assertEqual(app.pending(0, 'bot')[0]['status'], 'finished')
            with app.db.transaction() as db:
                self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])


if __name__ == '__main__':
    unittest.main()
