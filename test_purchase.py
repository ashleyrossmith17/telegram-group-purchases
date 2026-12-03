import csv
import io
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from bot import money_input, number_input
from demo import run_demo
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


if __name__ == '__main__':
    unittest.main()
