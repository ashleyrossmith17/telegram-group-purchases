import csv
import io
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from bot import Conversation, money_input, number_input
from demo import LocalTelegram, run_demo
from service import Purchases, RuleError, split_money
from storage import Database


class PurchaseTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.database = Database(Path(folder.name) / 'test.sqlite3')
        self.now = 100
        self.service = Purchases(self.database, {1, 5}, lambda: self.now)
        self.slot = self.service.create(1, 'Организатор', 'Чай', 6, 10_000, 200)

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

    def test_shares_preserve_cents_with_tie_break(self):
        rows = [{'id': 8, 'quantity': 1}, {'id': 3, 'quantity': 1}, {'id': 9, 'quantity': 1}]
        self.assertEqual(split_money(100, rows), {8: 33, 3: 34, 9: 33})

    def test_payment_replay_and_overpayment(self):
        order = self.reserve(2, 2)
        self.service.close(1, '1', self.slot)
        self.service.finish(1, '1', self.slot, 0, 0)
        for _ in range(2):
            self.assertEqual(self.service.payment(1, '1', self.slot, order['id'], 5000, 'receipt-1'), 15000)
        with self.assertRaisesRegex(RuleError, 'превышает'):
            self.service.payment(1, '1', self.slot, order['id'], 15001, 'receipt-2')
        totals = self.service.report(1, '1', self.slot)['totals']
        self.assertEqual((totals['paid'], totals['due']), (5000, 15000))

    def test_foreign_keys_and_rollback(self):
        with self.assertRaises(sqlite3.IntegrityError):
            with self.database.transaction(write=True) as db:
                db.execute("INSERT INTO users VALUES (77, 'Проверка')")
                db.execute('INSERT INTO orders(slot_id, user_id, quantity) VALUES (999, 77, 2)')
        with self.database.transaction() as db:
            self.assertIsNone(db.execute('SELECT id FROM users WHERE id = 77').fetchone())

    def test_chat_input(self):
        self.assertEqual(money_input('10,05'), 1005)
        for invalid in ('0', '-1', '1.5', 'чай'):
            with self.assertRaises(ValueError):
                number_input(invalid)

    def test_end_to_end_offline(self):
        content, messages = run_demo(verbose=False)
        rows = list(csv.reader(io.StringIO(content.decode('utf-8-sig')), delimiter=';'))
        self.assertEqual(rows[1][-4:], ['30,00', '250,00', '250,00', '0,00'])
        self.assertEqual(rows[-1][3:], ['6', '600,00', '60,01', '90,01', '750,02', '350,00', '400,02'])
        self.assertTrue(any(chat == 3 and 'Итоги рассчитаны' in text for chat, text in messages))

    def test_preview_does_not_change_settlement(self):
        self.reserve(2, 2)
        self.reserve(3, 4)
        self.service.close(1, '1', self.slot)
        before = self.service.pending(0, 'bot')
        preview = self.service.preview_settlement(1, '1', self.slot, 6001, 9001)
        self.assertEqual(preview['total'], 75002)
        self.assertEqual(self.service.my_orders(2, '2')[0]['expense'], 0)
        self.assertEqual(self.service.slot(1, '1', self.slot)['status'], 'closed')
        self.assertEqual(self.service.pending(0, 'bot'), before)
        self.service.finish(1, '1', self.slot, 6001, 9001)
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
        self.service.finish(1, '1', self.slot, 0, 0)
        self.service.payment(1, '1', self.slot, order['id'], 5000, 'p')
        reopened = Purchases(Database(self.database.path), {1}, lambda: self.now)
        row, = reopened.my_orders(2, '2')
        self.assertEqual((row['quantity'], row['paid'], row['due']), (1, 5000, 5000))


if __name__ == '__main__':
    unittest.main()
