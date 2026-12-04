"""Local HTTP entry point for the purchase service."""
import inspect
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from service import Purchases, RuleError, integer
from storage import Database

ACTIONS = {
    'identity', 'create', 'slots', 'slot', 'quote', 'reserve', 'cancel',
    'my_orders', 'close', 'preview_settlement', 'finish', 'payment', 'report', 'pending', 'acknowledge',
    'cancel_slot', 'contact', 'reply_contact',
}


def make_server(service, port=8765):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != '/action':
                self.reply(404, error='Маршрут не найден.')
                return
            try:
                length = int(self.headers.get('Content-Length', 0))
                if self.headers.get_content_type() != 'application/json' or not 1 <= length <= 16384:
                    raise RuleError('Ожидается небольшой JSON-запрос.')
                request = json.loads(self.rfile.read(length))
                action = request['action']
                if action not in ACTIONS:
                    raise RuleError('Неизвестное действие.')
                actor = integer(request['actor'], 'Идентификатор', 0, 2**52 - 1)
                name = request['name']
                if not isinstance(name, str) or not name.strip():
                    raise RuleError('Укажите имя пользователя.')
                internal = action in {'pending', 'acknowledge'}
                if internal != (actor == 0):
                    raise RuleError('Действие недоступно.')
                arguments = request.get('parameters', {})
                function = getattr(service, action)
                inspect.signature(function).bind(actor, name, **arguments)
            except (TypeError, KeyError, ValueError) as error:
                message = str(error) if isinstance(error, RuleError) else 'Некорректный запрос.'
                self.reply(400, error=message)
                return
            try:
                result = function(actor, name, **arguments)
            except (TypeError, OverflowError) as error:
                self.reply(400, error='Некорректные параметры.')
                return
            except RuleError as error:
                self.reply(409, error=str(error))
                return
            self.reply(200, result=result)

        def reply(self, status, **body):
            encoded = json.dumps(body, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format, *args):
            pass

    return ThreadingHTTPServer(('127.0.0.1', port), Handler)


if __name__ == '__main__':
    organizer_ids = {int(value) for value in os.environ.get('ORGANIZER_IDS', '').split(',') if value.strip()}
    if not organizer_ids:
        print('Список ORGANIZER_IDS пуст. Узнайте свой ID командой /id и перезапустите сервер.')
    service = Purchases(Database(os.environ.get('PURCHASE_DB', 'purchase.sqlite3')), organizer_ids)
    with make_server(service, int(os.environ.get('PURCHASE_PORT', '8765'))) as server:
        print(f'Сервер закупок запущен на http://127.0.0.1:{server.server_port}')
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
