"""Start the local server and the Telegram client from one terminal."""
import getpass
import os
import threading
from pathlib import Path

from bot import Telegram, TelegramError, main
from server import make_server
from service import Purchases
from storage import Database


def start():
    token = os.environ.get('BOT_TOKEN') or getpass.getpass('Введите токен от @BotFather (ввод скрыт): ').strip()
    if not token:
        raise SystemExit('Токен не введён.')
    try:
        profile = Telegram(token).call('getMe')
    except TelegramError as error:
        raise SystemExit(f'Проверка токена не удалась. {error}') from None

    directory = Path(__file__).resolve().parent
    service = Purchases(Database(directory / 'purchase.sqlite3'), set())
    os.environ['BOT_TOKEN'] = token
    with make_server(service, 0) as server:
        os.environ['PURCHASE_URL'] = f'http://127.0.0.1:{server.server_port}'
        web = threading.Thread(target=server.serve_forever, daemon=True)
        web.start()
        polling = threading.Thread(target=main, daemon=True)
        polling.start()
        try:
            print(f"Откройте https://t.me/{profile['username']} и отправьте /id с аккаунта организатора.")
            while True:
                answer = input('Введите полученный числовой ID организатора: ').strip()
                if answer.isascii() and answer.isdecimal() and 0 < int(answer) < 2**52:
                    service.organizers.add(int(answer))
                    break
                print('Введите только цифры положительного ID.')
            print('Готово. Организатор и участники могут отправить /start. Для остановки нажмите Ctrl+C.')
            while polling.is_alive():
                polling.join(timeout=1)
        finally:
            server.shutdown()
            web.join()


if __name__ == '__main__':
    try:
        start()
    except KeyboardInterrupt:
        pass
