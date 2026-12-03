"""Connections, transaction boundaries and queries shared by the service."""

import sqlite3
from contextlib import contextmanager
from pathlib import Path


class Database:
    def __init__(self, path):
        self.path = path
        schema = Path(__file__).with_name('schema.sql').read_text(encoding='utf-8')
        with self.transaction() as connection:
            connection.executescript(schema)

    @contextmanager
    def transaction(self, write=False):
        connection = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute('PRAGMA foreign_keys = ON')
            connection.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()


def remaining(connection, slot_id, capacity, except_user=0):
    taken = connection.execute(
        '''SELECT COALESCE(SUM(quantity), 0) FROM orders
           WHERE slot_id = ? AND canceled = 0 AND user_id != ?''',
        (slot_id, except_user),
    ).fetchone()[0]
    return capacity - taken


ORDER_DETAILS = '''
    SELECT o.*, u.name, s.product, s.price, s.status, s.deadline,
           COALESCE((SELECT SUM(p.amount) FROM payments p WHERE p.order_id = o.id), 0) AS paid
    FROM orders o JOIN slots s ON s.id = o.slot_id JOIN users u ON u.id = o.user_id
'''


SLOT_LIST = '''
    SELECT s.*, s.capacity - COALESCE(SUM(o.quantity), 0) AS remaining
    FROM slots AS s
    LEFT JOIN orders AS o ON o.slot_id = s.id AND o.canceled = 0
'''
