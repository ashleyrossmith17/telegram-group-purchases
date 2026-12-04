"""Connections, transaction boundaries and queries shared by the service."""

import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path


class Database:
    def __init__(self, path):
        self.path = path
        schema = Path(__file__).with_name('schema.sql').read_text(encoding='utf-8')
        with closing(sqlite3.connect(path, timeout=5, isolation_level=None)) as connection:
            # Rebuild the two tables whose allowed statuses changed as one atomic update.
            connection.execute('PRAGMA foreign_keys = OFF')
            connection.execute('BEGIN IMMEDIATE')
            columns = {r[1] for r in connection.execute('PRAGMA table_info(slots)')}
            upgrade = bool(columns) and 'unit_expense' not in columns
            if upgrade:
                for table in ('slots', 'notices'):
                    connection.execute(f'CREATE TEMP TABLE saved_{table} AS SELECT * FROM {table}')
                    connection.execute(f'DROP TABLE {table}')
            statement = ''
            for line in schema.splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    connection.execute(statement)
                    statement = ''
            if upgrade:
                connection.execute("""INSERT INTO slots
                    (id, organizer_id, product, capacity, price, deadline, status, expense, reward, unit_expense)
                    SELECT id, organizer_id, product, capacity, price, deadline, status, expense, reward,
                           CASE WHEN status = 'finished' THEN NULL ELSE 0 END FROM saved_slots""")
                connection.execute('INSERT INTO notices SELECT * FROM saved_notices')
                if connection.execute('PRAGMA foreign_key_check').fetchone():
                    raise sqlite3.IntegrityError('Не удалось проверить связи при обновлении базы.')
            connection.commit()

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
