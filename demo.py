"""Replay a complete Telegram conversation through HTTP and SQLite, offline."""
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from bot import Conversation, MOSCOW
from client import Client
from server import make_server
from service import Purchases
from storage import Database


class LocalTelegram:
    def __init__(self, verbose=True):
        self.verbose = verbose
        self.last = {}
        self.documents = []
        self.messages = []

    def call(self, method, **data):
        if method != 'answerCallbackQuery':
            raise ValueError(method)

    def send(self, chat, text, rows=None):
        self.last[chat] = [button for row in (rows or []) for button in row]
        self.messages.append((chat, text))
        if self.verbose:
            print(f'[{chat}] {text}')

    def document(self, chat, filename, content):
        self.documents.append((chat, filename, content))
        if self.verbose:
            print(f'[{chat}] Файл {filename}')


def run_demo(verbose=True):
    with TemporaryDirectory() as folder:
        service = Purchases(Database(Path(folder) / 'demo.sqlite3'), {1})
        with make_server(service, 0) as server:
            worker = Thread(target=server.serve_forever)
            worker.start()
            try:
                fake = LocalTelegram(verbose)
                app = Conversation(Client(f'http://127.0.0.1:{server.server_port}'), fake)
                users = {1: 'Организатор', 2: 'Алиса', 3: 'Борис'}
                update_id = 0

                def step(actor, value, button=False):
                    nonlocal update_id
                    update_id += 1
                    user = {'id': actor, 'first_name': users[actor]}
                    message = {'chat': {'id': actor, 'type': 'private'}, 'from': user}
                    if button:
                        data = next(b['callback_data'] for b in fake.last[actor] if b['text'].startswith(value))
                        update = {'callback_query': {'id': str(update_id), 'message': message, 'from': user, 'data': data}}
                    else:
                        update = {'message': {**message, 'text': value}}
                    app.handle({**update, 'update_id': update_id})

                def click(actor, value):
                    step(actor, value, button=True)

                step(1, '/start')
                click(1, 'Создать')
                deadline = (datetime.now(MOSCOW) + timedelta(days=1)).strftime('%d.%m.%Y %H:%M')
                for value in ('Чай', '6', '100', '10', '10', deadline):
                    step(1, value)

                step(2, '/start')
                click(2, 'Выбрать закупку')
                click(2, '№1')
                click(2, 'Написать закупщику')
                step(2, 'Где можно забрать чай?')
                click(1, 'Ответить покупателю')
                step(1, 'У входа в магазин.')
                assert fake.messages[-2] == (2, 'Ответ закупщика по закупке «Чай»:\n\nУ входа в магазин.')
                step(2, '/menu')
                click(2, 'Выбрать закупку')
                click(2, '№1')
                click(2, 'Указать')
                step(2, '3')
                click(2, 'Подтвердить')

                step(3, '/start')
                click(3, 'Выбрать закупку')
                click(3, '№1')
                click(3, 'Указать')
                step(3, '4')  # Пока доступно только три.
                assert 'Доступно для вашей заявки: 3' in fake.messages[-1][1]

                click(2, 'Мои заказы')
                click(2, '№1')
                click(2, 'Изменить')
                step(2, '2')
                click(2, 'Подтвердить')

                step(3, '4')
                click(3, 'Подтвердить')

                step(1, '/menu')
                click(1, 'Мои закупки')
                click(1, '№1')
                click(1, 'Закрыть')
                app.deliver_notices()
                click(1, 'К закупке')
                click(1, 'Рассчитать')
                click(1, 'Сохранить итоги')
                app.deliver_notices()
                click(1, 'К закупке')
                click(1, 'Отметить оплату')
                click(1, '№1')
                step(1, '240')
                click(1, 'К закупке')
                click(1, 'Отметить оплату')
                click(1, '№2')
                step(1, '100')
                click(1, 'К закупке')
                click(1, 'Скачать таблицу')
                step(2, '/menu')
                click(2, 'История')
                click(2, '№1')
                return fake.documents[0][2], fake.messages
            finally:
                server.shutdown()
                worker.join()


if __name__ == '__main__':
    content, _ = run_demo()
    folder = Path('demo-output')
    folder.mkdir(exist_ok=True)
    (folder / 'purchase-1.csv').write_bytes(content)
    print(f'\nВедомость сохранена в {folder / "purchase-1.csv"}')
