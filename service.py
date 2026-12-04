"""Purchase rules independent of Telegram and HTTP."""

import time

from storage import ORDER_DETAILS, SLOT_LIST, remaining


class RuleError(ValueError):
    pass


def integer(value, label, minimum=1, maximum=10**10):
    if type(value) is not int or not minimum <= value <= maximum:
        raise RuleError(f'{label} должно быть целым числом от {minimum} до {maximum}.')
    return value


def order_view(row):
    order = dict(row)
    order['goods'] = 0 if row['canceled'] else row['quantity'] * row['price']
    order['total'] = order['goods'] + row['expense'] + row['reward']
    order['due'] = order['total'] - row['paid']
    return order


class Purchases:
    def __init__(self, database, organizers, clock=time.time):
        self.db = database
        self.organizers = set(organizers)
        self.clock = clock

    def _organizer(self, actor):
        if actor not in self.organizers:
            raise RuleError('Действие доступно организатору.')

    def _user(self, db, actor, name):
        db.execute(
            'INSERT INTO users VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET name = excluded.name',
            (actor, name[:100]),
        )

    def _slot(self, db, slot_id, owner=None):
        row = db.execute('SELECT * FROM slots WHERE id = ?', (slot_id,)).fetchone()
        if row is None:
            raise RuleError('Закупка не найдена.')
        if owner is not None and row['organizer_id'] != owner:
            raise RuleError('Управлять закупкой может её организатор.')
        return row

    def _open(self, slot):
        if slot['status'] != 'open' or slot['deadline'] <= self.clock():
            raise RuleError('Запись на закупку завершена.')

    def _quantity(self, db, slot, actor, quantity):
        self._open(slot)
        integer(quantity, 'Количество', maximum=1_000_000)
        available = remaining(db, slot['id'], slot['capacity'], actor)
        if quantity > available:
            raise RuleError(f'Доступно для вашей заявки: {available} шт.')

    def identity(self, actor, name):
        return {'id': actor, 'organizer': actor in self.organizers}

    def create(self, actor, name, product, capacity, price, deadline, unit_expense=0, unit_reward=0):
        self._organizer(actor)
        if not isinstance(product, str) or not 1 <= len(product.strip()) <= 80:
            raise RuleError('Введите название товара длиной от 1 до 80 символов.')
        integer(capacity, 'Количество', maximum=1_000_000)
        integer(price, 'Цена в копейках')
        integer(unit_expense, 'Доставка за штуку', 0)
        integer(unit_reward, 'Вознаграждение за штуку', 0)
        integer(deadline, 'Срок', maximum=4_102_444_800)
        if deadline <= self.clock():
            raise RuleError('Срок записи должен быть в будущем.')
        with self.db.transaction(write=True) as db:
            self._user(db, actor, name)
            return db.execute(
                '''INSERT INTO slots(organizer_id, product, capacity, price, deadline, unit_expense, unit_reward)
                   VALUES (?, ?, ?, ?, ?, ?, ?)''',
                (actor, product.strip(), capacity, price, deadline, unit_expense, unit_reward),
            ).lastrowid

    def _slot_view(self, db, slot):
        result = dict(slot)
        result['unit_total'] = (slot['price'] + slot['unit_expense'] + slot['unit_reward']
                                if slot['unit_expense'] is not None else None)
        if 'remaining' not in result:
            result['remaining'] = remaining(db, slot['id'], slot['capacity'])
        result['accepting'] = slot['status'] == 'open' and slot['deadline'] > self.clock()
        return result

    def slots(self, actor, name, owned=False):
        with self.db.transaction() as db:
            if owned:
                self._organizer(actor)
                rows = db.execute(SLOT_LIST + ' WHERE s.organizer_id = ? GROUP BY s.id ORDER BY s.id DESC', (actor,))
            else:
                rows = db.execute(SLOT_LIST + " WHERE s.status = 'open' AND s.deadline > ? GROUP BY s.id ORDER BY s.id DESC", (self.clock(),))
            return [self._slot_view(db, row) for row in rows]

    def slot(self, actor, name, slot_id):
        with self.db.transaction() as db:
            return self._slot_view(db, self._slot(db, slot_id))

    def quote(self, actor, name, slot_id, quantity):
        with self.db.transaction() as db:
            slot = self._slot(db, slot_id)
            self._quantity(db, slot, actor, quantity)
            unit_total = slot['price'] + slot['unit_expense'] + slot['unit_reward']
            return {'product': slot['product'], 'unit_total': unit_total, 'goods': slot['price'] * quantity,
                    'total': unit_total * quantity}

    def reserve(self, actor, name, slot_id, quantity):
        with self.db.transaction(write=True) as db:
            slot = self._slot(db, slot_id)
            self._quantity(db, slot, actor, quantity)
            self._user(db, actor, name)
            db.execute(
                '''INSERT INTO orders(slot_id, user_id, quantity, expense, reward) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(slot_id, user_id) DO UPDATE SET quantity = excluded.quantity, canceled = 0,
                       expense = excluded.expense, reward = excluded.reward''',
                (slot_id, actor, quantity, quantity * slot['unit_expense'], quantity * slot['unit_reward']),
            )
            return order_view(db.execute(ORDER_DETAILS + ' WHERE o.slot_id = ? AND o.user_id = ?', (slot_id, actor)).fetchone())

    def cancel(self, actor, name, slot_id):
        with self.db.transaction(write=True) as db:
            self._open(self._slot(db, slot_id))
            row = db.execute('UPDATE orders SET canceled = 1, expense = 0, reward = 0 WHERE slot_id = ? AND user_id = ?', (slot_id, actor))
            if not row.rowcount:
                raise RuleError('У вас нет заявки на эту закупку.')
            return True

    def my_orders(self, actor, name):
        with self.db.transaction() as db:
            return [order_view(row) for row in db.execute(ORDER_DETAILS + ' WHERE o.user_id = ? ORDER BY o.id DESC', (actor,))]

    def _queue(self, db, slot_id, status, confirmed_to=0):
        db.execute(
            '''INSERT INTO notices(slot_id, user_id, status) SELECT slot_id, user_id, ? FROM orders
               WHERE slot_id = ? AND canceled = 0 AND user_id != ?''',
            (status, slot_id, confirmed_to),
        )

    def close(self, actor, name, slot_id):
        self._organizer(actor)
        with self.db.transaction(write=True) as db:
            slot = self._slot(db, slot_id, actor)
            if slot['status'] != 'open':
                raise RuleError('Запись уже закрыта.')
            db.execute("UPDATE slots SET status = 'closed' WHERE id = ?", (slot_id,))
            self._queue(db, slot_id, 'closed', actor)
            return True

    def _settlement(self, db, actor, slot_id):
        self._organizer(actor)
        slot = self._slot(db, slot_id, actor)
        if slot['status'] != 'closed':
            raise RuleError('Сначала закройте запись. Итоги можно сохранить один раз.')
        quantity, expense, reward = db.execute(
            '''SELECT COALESCE(SUM(quantity), 0), COALESCE(SUM(expense), 0), COALESCE(SUM(reward), 0)
               FROM orders WHERE slot_id = ? AND canceled = 0''', (slot_id,)).fetchone()
        goods = quantity * slot['price']
        return {'goods': goods, 'expense': expense, 'reward': reward, 'total': goods + expense + reward}

    def preview_settlement(self, actor, name, slot_id):
        with self.db.transaction() as db:
            return self._settlement(db, actor, slot_id)

    def finish(self, actor, name, slot_id):
        with self.db.transaction(write=True) as db:
            totals = self._settlement(db, actor, slot_id)
            db.execute("UPDATE slots SET status = 'finished', expense = ?, reward = ? WHERE id = ?",
                       (totals['expense'], totals['reward'], slot_id))
            self._queue(db, slot_id, 'finished', actor)
            return True

    def cancel_slot(self, actor, name, slot_id):
        self._organizer(actor)
        with self.db.transaction(write=True) as db:
            slot = self._slot(db, slot_id, actor)
            if slot['status'] not in ('open', 'closed'):
                raise RuleError('Эту закупку уже нельзя отменить.')
            db.execute('DELETE FROM notices WHERE slot_id = ? AND delivered = 0', (slot_id,))
            self._queue(db, slot_id, 'canceled', actor)
            db.execute('UPDATE orders SET canceled = 1, expense = 0, reward = 0 WHERE slot_id = ?', (slot_id,))
            db.execute("UPDATE slots SET status = 'canceled' WHERE id = ?", (slot_id,))
            return True

    def contact(self, actor, name, slot_id):
        with self.db.transaction(write=True) as db:
            slot = self._slot(db, slot_id)
            if slot['organizer_id'] == actor:
                raise RuleError('Вы сами закупщик. Другие участники могут написать вам из карточки.')
            self._user(db, actor, name)
            db.execute('INSERT OR IGNORE INTO dialogs(slot_id, buyer_id) VALUES (?, ?)', (slot_id, actor))
            dialog_id = db.execute('SELECT id FROM dialogs WHERE slot_id = ? AND buyer_id = ?',
                                   (slot_id, actor)).fetchone()[0]
            return {'recipient': slot['organizer_id'], 'product': slot['product'], 'dialog_id': dialog_id}

    def reply_contact(self, actor, name, dialog_id):
        with self.db.transaction() as db:
            row = db.execute('''SELECT d.buyer_id AS recipient, s.product, s.id AS slot_id
                                FROM dialogs d JOIN slots s ON s.id = d.slot_id
                                WHERE d.id = ? AND s.organizer_id = ?''', (dialog_id, actor)).fetchone()
            if row is None:
                raise RuleError('Этот вопрос доступен только закупщику.')
            return dict(row)

    def payment(self, actor, name, slot_id, order_id, amount, receipt):
        self._organizer(actor)
        integer(amount, 'Платёж в копейках', maximum=10**14)
        if not isinstance(receipt, str) or not 1 <= len(receipt) <= 80:
            raise RuleError('Отсутствует идентификатор операции.')
        with self.db.transaction(write=True) as db:
            slot = self._slot(db, slot_id, actor)
            if slot['status'] != 'finished':
                raise RuleError('Платежи учитываются после расчёта итогов.')
            row = db.execute(ORDER_DETAILS + ' WHERE o.id = ? AND o.slot_id = ? AND o.canceled = 0', (order_id, slot_id)).fetchone()
            if row is None:
                raise RuleError('Заявка не входит в эту закупку.')
            existing = db.execute('SELECT order_id, amount FROM payments WHERE receipt = ?', (receipt,)).fetchone()
            order = order_view(row)
            if existing:
                if (existing['order_id'], existing['amount']) != (order_id, amount):
                    raise RuleError('Этот идентификатор платежа уже используется.')
                return order['due']
            if amount > order['due']:
                raise RuleError('Платёж превышает остаток к оплате.')
            db.execute('INSERT INTO payments(order_id, amount, receipt, recorded_at) VALUES (?, ?, ?, ?)',
                       (order_id, amount, receipt, int(self.clock())))
            return order['due'] - amount

    def report(self, actor, name, slot_id):
        self._organizer(actor)
        with self.db.transaction() as db:
            slot = self._slot(db, slot_id, actor)
            if slot['status'] != 'finished':
                raise RuleError('Итоговая ведомость доступна после расчёта.')
            rows = [order_view(row) for row in db.execute(ORDER_DETAILS + ' WHERE o.slot_id = ? AND o.canceled = 0 ORDER BY o.id', (slot_id,))]
            totals = {key: sum(row[key] for row in rows) for key in ('quantity', 'goods', 'expense', 'reward', 'total', 'paid', 'due')}
            return {'product': slot['product'], 'rows': rows, 'totals': totals}

    def pending(self, actor, name):
        with self.db.transaction(write=True) as db:
            for slot in db.execute("SELECT id FROM slots WHERE status = 'open' AND deadline <= ?", (self.clock(),)).fetchall():
                db.execute("UPDATE slots SET status = 'closed' WHERE id = ?", (slot['id'],))
                self._queue(db, slot['id'], 'closed')
            return [dict(row) for row in db.execute(
                '''SELECT n.*, s.product FROM notices n JOIN slots s ON s.id = n.slot_id
                   WHERE n.delivered = 0 ORDER BY n.id''')]

    def acknowledge(self, actor, name, notice_id):
        with self.db.transaction(write=True) as db:
            db.execute('UPDATE notices SET delivered = 1 WHERE id = ?', (notice_id,))
            return True
