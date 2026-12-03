"""Purchase rules independent of Telegram and HTTP."""

import time

from storage import ORDER_DETAILS, SLOT_LIST, remaining


class RuleError(ValueError):
    pass


def integer(value, label, minimum=1, maximum=10**10):
    if type(value) is not int or not minimum <= value <= maximum:
        raise RuleError(f'{label} должно быть целым числом от {minimum} до {maximum}.')
    return value


def split_money(amount, orders):
    """Largest remainder, with the order ID as a deterministic tie breaker."""
    units = sum(order['quantity'] for order in orders)
    if not units:
        return {}
    shares = {}
    remainders = []
    for order in orders:
        order_id = order['id']
        shares[order_id], remainder = divmod(amount * order['quantity'], units)
        remainders.append((-remainder, order_id))
    extra_cents = amount - sum(shares.values())
    for _, order_id in sorted(remainders)[:extra_cents]:
        shares[order_id] += 1
    return shares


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

    def create(self, actor, name, product, capacity, price, deadline):
        self._organizer(actor)
        if not isinstance(product, str) or not 1 <= len(product.strip()) <= 80:
            raise RuleError('Введите название товара длиной от 1 до 80 символов.')
        integer(capacity, 'Количество', maximum=1_000_000)
        integer(price, 'Цена в копейках')
        integer(deadline, 'Срок', maximum=4_102_444_800)
        if deadline <= self.clock():
            raise RuleError('Срок записи должен быть в будущем.')
        with self.db.transaction(write=True) as db:
            self._user(db, actor, name)
            return db.execute(
                'INSERT INTO slots(organizer_id, product, capacity, price, deadline) VALUES (?, ?, ?, ?, ?)',
                (actor, product.strip(), capacity, price, deadline),
            ).lastrowid

    def _slot_view(self, db, slot):
        result = dict(slot)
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
            return {'goods': slot['price'] * quantity}

    def reserve(self, actor, name, slot_id, quantity):
        with self.db.transaction(write=True) as db:
            slot = self._slot(db, slot_id)
            self._quantity(db, slot, actor, quantity)
            self._user(db, actor, name)
            db.execute(
                '''INSERT INTO orders(slot_id, user_id, quantity) VALUES (?, ?, ?)
                   ON CONFLICT(slot_id, user_id) DO UPDATE SET quantity = excluded.quantity, canceled = 0''',
                (slot_id, actor, quantity),
            )
            return order_view(db.execute(ORDER_DETAILS + ' WHERE o.slot_id = ? AND o.user_id = ?', (slot_id, actor)).fetchone())

    def cancel(self, actor, name, slot_id):
        with self.db.transaction(write=True) as db:
            self._open(self._slot(db, slot_id))
            row = db.execute('UPDATE orders SET canceled = 1 WHERE slot_id = ? AND user_id = ?', (slot_id, actor))
            if not row.rowcount:
                raise RuleError('У вас нет заявки на эту закупку.')
            return True

    def my_orders(self, actor, name):
        with self.db.transaction() as db:
            return [order_view(row) for row in db.execute(ORDER_DETAILS + ' WHERE o.user_id = ? ORDER BY o.id DESC', (actor,))]

    def _queue(self, db, slot_id, status):
        db.execute(
            'INSERT INTO notices(slot_id, user_id, status) SELECT slot_id, user_id, ? FROM orders WHERE slot_id = ? AND canceled = 0',
            (status, slot_id),
        )

    def close(self, actor, name, slot_id):
        self._organizer(actor)
        with self.db.transaction(write=True) as db:
            slot = self._slot(db, slot_id, actor)
            if slot['status'] != 'open':
                raise RuleError('Запись уже закрыта.')
            db.execute("UPDATE slots SET status = 'closed' WHERE id = ?", (slot_id,))
            self._queue(db, slot_id, 'closed')
            return True

    def _settlement(self, db, actor, slot_id, expense, reward):
        self._organizer(actor)
        integer(expense, 'Расходы в копейках', 0)
        integer(reward, 'Вознаграждение в копейках', 0)
        slot = self._slot(db, slot_id, actor)
        if slot['status'] != 'closed':
            raise RuleError('Сначала закройте запись. Итоги можно сохранить один раз.')
        orders = db.execute('SELECT id, quantity FROM orders WHERE slot_id = ? AND canceled = 0 ORDER BY id', (slot_id,)).fetchall()
        if not orders and (expense or reward):
            raise RuleError('Для распределения расходов нужна хотя бы одна заявка.')
        expenses = split_money(expense, orders)
        rewards = split_money(reward, orders)
        shares = [(expenses[o['id']], rewards[o['id']], o['id']) for o in orders]
        goods = sum(o['quantity'] for o in orders) * slot['price']
        return {'goods': goods, 'expense': expense, 'reward': reward, 'total': goods + expense + reward}, shares

    def preview_settlement(self, actor, name, slot_id, expense, reward):
        with self.db.transaction() as db:
            totals, _ = self._settlement(db, actor, slot_id, expense, reward)
            return totals

    def finish(self, actor, name, slot_id, expense, reward):
        with self.db.transaction(write=True) as db:
            _, shares = self._settlement(db, actor, slot_id, expense, reward)
            db.executemany('UPDATE orders SET expense = ?, reward = ? WHERE id = ?', shares)
            db.execute("UPDATE slots SET status = 'finished', expense = ?, reward = ? WHERE id = ?", (expense, reward, slot_id))
            self._queue(db, slot_id, 'finished')
            return True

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
