"""Telegram conversational interface and outbound notification delivery."""
import csv
import io
import json
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from client import Client, ClientError

MOSCOW = timezone(timedelta(hours=3))
STATUSES = {'open': 'Идёт запись', 'closed': 'Запись закрыта', 'finished': 'Итоги рассчитаны',
            'canceled': 'Закупка отменена. Платить не нужно'}
PROFILE_DESCRIPTION = ('Здесь можно заказать товары вместе. Выберите закупку, посмотрите полную цену '
                       'и укажите количество. Когда и где забрать заказ, можно спросить у закупщика прямо в боте.')
PROFILE_SHORT = 'Совместные закупки. Цены, заказы и связь с закупщиком.'


def rubles(cents):
    return f'{cents // 100},{cents % 100:02d}'


def money(cents):
    amount = rubles(cents) if cents % 100 else str(cents // 100)
    return f'{amount} ₽'


def money_input(text):
    if not re.fullmatch(r'[0-9]{1,12}([,.][0-9]{1,2})?', text):
        raise ValueError('Введите сумму в рублях. Например, 120,50.')
    whole, _, fraction = text.replace(',', '.').partition('.')
    return int(whole) * 100 + int(fraction.ljust(2, '0'))


def number_input(text):
    if not re.fullmatch(r'[0-9]{1,7}', text) or int(text) < 1:
        raise ValueError('Введите целое положительное количество.')
    return int(text)


def deadline_input(text):
    try:
        return int(datetime.strptime(text, '%d.%m.%Y %H:%M').replace(tzinfo=MOSCOW).timestamp())
    except (ValueError, OverflowError, OSError):
        raise ValueError('Введите срок в формате ДД.ММ.ГГГГ ЧЧ:ММ по Москве.') from None


def keyboard(*rows):
    return [[{'text': label, 'callback_data': action} for label, action in row] for row in rows]


def report_csv(report):
    """Use a semicolon and comma decimals for Russian spreadsheet locales."""
    output = io.StringIO(newline='')
    writer = csv.writer(output, delimiter=';')
    writer.writerow(['Закупка', 'Заявка', 'Участник', 'Количество, шт.', 'Товары, ₽',
                     'Расходы, ₽', 'Вознаграждение, ₽', 'Начислено, ₽', 'Оплачено, ₽', 'Остаток, ₽'])

    def safe_text(text):
        return "'" + text if text.lstrip().startswith(('=', '+', '-', '@')) else text

    def amounts(row):
        return [row['quantity']] + [rubles(row[key]) for key in ('goods', 'expense', 'reward', 'total', 'paid', 'due')]

    for row in report['rows']:
        writer.writerow([safe_text(report['product']), row['id'], safe_text(row['name']), *amounts(row)])
    writer.writerow([safe_text(report['product']), '', 'ИТОГО', *amounts(report['totals'])])
    return output.getvalue().encode('utf-8-sig')


class TelegramError(Exception):
    def __init__(self, method, status=0):
        self.status = status
        super().__init__(f'Telegram {method}: код {status or "сеть"}')


class Telegram:
    def __init__(self, token):
        self.base = 'https://api.telegram.org/bot' + token + '/'

    def call(self, method, connection_timeout=12, upload=None, **data):
        if upload:
            filename, content = upload
            boundary = secrets.token_hex(16)
            fields = [
                f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode('utf-8')
                for key, value in data.items()
            ]
            fields.append((f'--{boundary}\r\nContent-Disposition: form-data; name="document"; '
                           f'filename="{filename}"\r\nContent-Type: text/csv\r\n\r\n').encode('ascii'))
            body = b''.join(fields) + content + f'\r\n--{boundary}--\r\n'.encode('ascii')
            header = 'multipart/form-data; boundary=' + boundary
        else:
            body = json.dumps(data).encode('utf-8')
            header = 'application/json'
        request = Request(self.base + method, body, {'Content-Type': header})
        try:
            with urlopen(request, timeout=connection_timeout) as response:
                result = json.load(response)
        except HTTPError as error:
            with error:
                raise TelegramError(method, error.code) from None
        except (URLError, TimeoutError, OSError, ValueError):
            raise TelegramError(method) from None
        if not result.get('ok'):
            raise TelegramError(method, result.get('error_code', 0))
        return result['result']

    def send(self, chat, text, rows=None):
        data = {'reply_markup': {'inline_keyboard': rows}} if rows else {}
        self.call('sendMessage', chat_id=chat, text=text, **data)

    def document(self, chat, filename, content):
        self.call('sendDocument', chat_id=chat, upload=(filename, content))

    def fill_profile(self):
        for field, method, default in [('description', 'MyDescription', PROFILE_DESCRIPTION),
                                       ('short_description', 'MyShortDescription', PROFILE_SHORT)]:
            try:
                if not self.call('get' + method)[field]:
                    self.call('set' + method, **{field: default})
            except TelegramError as error:
                print(f'Не удалось проверить описание бота. {error}')


class Conversation:
    def __init__(self, client, telegram):
        self.api = client
        self.telegram = telegram
        self.forms = {}
        self.next_notice_retry = {}

    def handle(self, update):
        callback = update.get('callback_query')
        message = callback.get('message') if callback else update.get('message')
        if not message or message['chat']['type'] != 'private':
            if callback:
                self.telegram.call('answerCallbackQuery', callback_query_id=callback['id'])
            return
        user = callback['from'] if callback else message['from']
        actor = user['id']
        name = ' '.join(filter(None, [user.get('first_name'), user.get('last_name')])) or str(actor)
        chat = message['chat']['id']

        def api(action, **parameters):
            return self.api(action, actor, name, **parameters)

        def send(text, rows=None):
            self.telegram.send(chat, text, rows)

        try:
            if callback:
                self.telegram.call('answerCallbackQuery', callback_query_id=callback['id'])
                self.action(actor, callback.get('data', ''), api, send, chat)
            else:
                value = message.get('text', '').strip()
                command = value.split(maxsplit=1)[0].split('@')[0] if value else ''
                if command == '/id':
                    send(f'Ваш Telegram ID: {actor}')
                elif command in ('/start', '/menu', '/cancel'):
                    self.forms.pop(actor, None)
                    self.menu(api, send, welcome=command == '/start')
                else:
                    self.input(actor, value, api, send, update['update_id'])
        except (ClientError, ValueError) as error:
            rows = []
            form = self.forms.get(actor, {})
            if form.get('kind') == 'quantity':
                slot_id = form['slot']
                rows.append([('Ввести заново', f'qty:{slot_id}'), ('Карточка', f'view:{slot_id}')])
            send(str(error), keyboard(*rows, [('В меню', 'menu')]))

    def menu(self, api, send, welcome=False):
        info = api('identity')
        rows = [[('Выбрать закупку', 'list')], [('Мои заказы', 'orders'), ('История', 'history')]]
        if info['organizer']:
            rows.append([('Создать закупку', 'new'), ('Мои закупки', 'owned')])
        text = 'Что хотите сделать?'
        if welcome:
            text = ('Добро пожаловать в совместные закупки! 🛒\n\n'
                    'Вы выбираете товар и количество. Закупщик забирает общий заказ у поставщика '
                    'и передаёт вам вашу часть.\n\nНажмите «Выбрать закупку». В карточке видна полная '
                    'цена, а кнопка «Написать закупщику» поможет договориться о выдаче.')
        send(text, keyboard(*rows))

    def action(self, actor, action, api, send, chat):
        kind, *parts = action.split(':')
        if kind == 'settle':
            form = self.forms.get(actor, {})
            if form.get('kind') != 'finish' or len(parts) != 1 or form.get('nonce') != parts[0]:
                raise ValueError('Этот расчёт устарел. Откройте закупку заново.')
            api('finish', slot_id=form['slot'])
            self.forms.pop(actor, None)
            send('Итоги сохранены. Теперь можно отмечать переводы от покупателей и скачать таблицу заказов.',
                 keyboard([('К закупке', f"manage:{form['slot']}")]))
            return
        if kind == 'confirm':
            form = self.forms.get(actor, {})
            if form.get('kind') != 'quantity' or len(parts) != 1 or form.get('nonce') != parts[0]:
                raise ValueError('Это подтверждение устарело. Начните оформление заново.')
            order = api('reserve', slot_id=form['slot'], quantity=form['quantity'])
            self.forms.pop(actor, None)
            send(f"Заказ №{order['id']} принят\n{order['product']} · {order['quantity']} шт. · {money(order['total'])}"
                 "\n\nПока запись открыта, заказ можно изменить или отменить.",
                 keyboard([('Мои заказы', 'orders'), ('В меню', 'menu')]))
            return

        self.forms.pop(actor, None)
        if kind == 'menu':
            self.menu(api, send)
        elif kind in ('list', 'owned'):
            slots = api('slots', owned=kind == 'owned')
            target = 'manage' if kind == 'owned' else 'view'
            entries = []
            for slot in slots:
                detail = STATUSES[slot['status']] if kind == 'owned' else f"{money(slot['unit_total'])}/шт."
                entries.append((f"№{slot['id']} {slot['product'][:35]} · {detail}", f"{target}:{slot['id']}"))
            empty = 'Вы пока не создали закупку.' if kind == 'owned' else 'Сейчас нет открытых закупок. Загляните позже.'
            self.list_buttons(send, 'Ваши закупки' if kind == 'owned' else 'Что хотите заказать?', entries, empty)
        elif kind in ('orders', 'history'):
            orders = api('my_orders')
            selected = [o for o in orders if (o['canceled'] or o['status'] == 'finished') == (kind == 'history')]
            empty = ('Здесь появятся завершённые и отменённые заказы.' if kind == 'history'
                     else 'У вас пока нет текущих заказов. В меню нажмите «Выбрать закупку».')
            self.list_buttons(send, 'Выберите заказ', [
                (f"№{o['id']} {o['product'][:35]} ({o['quantity']} шт.)", f"order:{o['slot_id']}") for o in selected
            ], empty)
        elif kind == 'new':
            if not api('identity')['organizer']:
                raise ValueError('Действие доступно организатору.')
            self.forms[actor] = {'kind': 'new', 'fields': []}
            send('Что закупаем? Введите название товара, например «Чай, пачка 100 г». Для выхода — /cancel.')
        elif kind in ('ask', 'reply') and len(parts) == 1:
            target = int(parts[0])
            if kind == 'ask':
                route = api('contact', slot_id=target)
            else:
                route = api('reply_contact', dialog_id=target)
            self.forms[actor] = {'kind': kind, 'target': target}
            prompt = ('Напишите вопрос закупщику. Например, «Где забрать заказ?»' if kind == 'ask'
                      else 'Напишите ответ покупателю.')
            send(f"{route['product']}\n\n{prompt} Бот передаст сообщение. Для выхода — /cancel.")
        elif kind in ('view', 'manage', 'qty', 'order', 'cancel', 'drop', 'close', 'finish', 'report',
                      'paylist', 'pay', 'void', 'voidyes') and parts:
            self.slot_action(actor, kind, int(parts[0]), parts[1:], api, send, chat)
        else:
            self.menu(api, send)

    def list_buttons(self, send, heading, entries, empty):
        if not entries:
            send(empty, keyboard([('В меню', 'menu')]))
            return
        for start in range(0, len(entries), 10):
            rows = [[entry] for entry in entries[start:start + 10]]
            send(heading, keyboard(*rows, [('В меню', 'menu')]))

    def slot_action(self, actor, kind, slot_id, parts, api, send, chat):
        back = [('В меню', 'menu')]
        if kind in ('view', 'manage'):
            slot = api('slot', slot_id=slot_id)
            deadline = datetime.fromtimestamp(slot['deadline'], MOSCOW).strftime('%d.%m.%Y %H:%M')
            status = STATUSES[slot['status']] if slot['accepting'] or slot['status'] != 'open' else 'Срок записи истёк'
            rows = []
            if kind == 'view' and slot['accepting']:
                rows.append([('Указать количество', f'qty:{slot_id}')])
            if kind == 'manage' and slot['organizer_id'] == actor:
                commands = {
                    'open': [('Закрыть запись', f'close:{slot_id}')],
                    'closed': [('Рассчитать итоги', f'finish:{slot_id}')],
                    'finished': [('Скачать таблицу', f'report:{slot_id}'), ('Отметить оплату', f'paylist:{slot_id}')],
                    'canceled': [],
                }
                if commands[slot['status']]:
                    rows.append(commands[slot['status']])
                if slot['status'] in ('open', 'closed'):
                    rows.append([('Отменить закупку', f'void:{slot_id}')])
            if kind == 'view' and slot['organizer_id'] != actor:
                rows.append([('Написать закупщику', f'ask:{slot_id}')])
            if slot['unit_total'] is None:
                price = f"Цена товара у поставщика — {money(slot['price'])}/шт.\nПолная сумма — в вашем заказе."
            else:
                price = f"{money(slot['unit_total'])} за 1 шт."
                if slot['unit_expense'] or slot['unit_reward']:
                    price += (f"\n\nТовар у поставщика — {money(slot['price'])}"
                              f"\nДоставка — {money(slot['unit_expense'])}"
                              f"\nРабота закупщика — {money(slot['unit_reward'])}")
            availability = (f"Свободно {slot['remaining']} из {slot['capacity']} шт.\n"
                            f"Запись до {deadline} (мск)" if slot['accepting'] else status)
            send(f"{slot['product']} · закупка №{slot_id}\n{price}\n\n{availability}", keyboard(*rows, back))
        elif kind == 'qty':
            self.forms[actor] = {'kind': 'quantity', 'slot': slot_id}
            send('Сколько штук вам нужно? При изменении заказа введите новое общее количество.')
        elif kind == 'order':
            order = next((o for o in api('my_orders') if o['slot_id'] == slot_id), None)
            if not order:
                raise ValueError('Заказ не найден.')
            status = 'Заказ отменён' if order['canceled'] else STATUSES[order['status']]
            if order['status'] == 'canceled':
                status = STATUSES['canceled']
            slot = api('slot', slot_id=slot_id)
            if not order['canceled'] and slot['status'] == 'open' and not slot['accepting']:
                status = 'Срок записи истёк'
            rows = []
            if not order['canceled'] and slot['accepting']:
                rows.append([('Изменить', f'qty:{slot_id}'), ('Отменить', f'cancel:{slot_id}')])
            if slot['organizer_id'] != actor:
                rows.append([('Написать закупщику', f'ask:{slot_id}')])
            if order['status'] == 'finished' and not order['canceled']:
                amounts = (f"Сумма заказа — {money(order['total'])}\nОплачено — {money(order['paid'])}\n"
                           f"Осталось оплатить — {money(order['due'])}")
            elif order['canceled']:
                amounts = 'К оплате — 0 ₽'
            else:
                amounts = f"Сумма заказа — {money(order['total'])}"
            send(f"Заказ №{order['id']} · {order['product']}\n{status}\n\n"
                 f"Количество — {order['quantity']} шт.\n{amounts}", keyboard(*rows, back))
        elif kind == 'cancel':
            send('Отменить ваш заказ?', keyboard([('Да, отменить', f'drop:{slot_id}'), ('Назад', f'order:{slot_id}')]))
        elif kind == 'drop':
            api('cancel', slot_id=slot_id)
            send('Заказ отменён. Товар снова доступен другим покупателям.', keyboard([('История', 'history')], back))
        elif kind == 'close':
            api('close', slot_id=slot_id)
            send('Запись закрыта. Теперь можно подвести итоги по принятым заказам.',
                 keyboard([('К закупке', f'manage:{slot_id}')], back))
        elif kind == 'finish':
            totals = api('preview_settlement', slot_id=slot_id)
            nonce = secrets.token_hex(6)
            self.forms[actor] = {'kind': 'finish', 'slot': slot_id, 'nonce': nonce}
            send(f"Все заказы вместе — {money(totals['total'])}\n\nТовары — {money(totals['goods'])}\n"
                 f"Доставка — {money(totals['expense'])}\nРабота закупщика — {money(totals['reward'])}",
                 keyboard([('Сохранить итоги', f'settle:{nonce}')], back))
        elif kind == 'void':
            send('Отменить всю закупку? Все заявки будут отменены. Участники получат уведомление.',
                 keyboard([('Да, отменить закупку', f'voidyes:{slot_id}'), ('Назад', f'manage:{slot_id}')]))
        elif kind == 'voidyes':
            api('cancel_slot', slot_id=slot_id)
            send('Закупка отменена. Если условия изменились, можно открыть новую закупку.',
                 keyboard([('Создать закупку', 'new')], back))
        elif kind in ('report', 'paylist'):
            report = api('report', slot_id=slot_id)
            if kind == 'report':
                self.telegram.document(chat, f'purchase-{slot_id}.csv', report_csv(report))
                total = report['totals']
                send(f"В таблице видно, кто сколько заказал и оплатил.\n\nВсего по заказам — {money(total['total'])}"
                     f"\nУже получено — {money(total['paid'])}\nОсталось собрать — {money(total['due'])}",
                     keyboard([('К закупке', f'manage:{slot_id}')]))
            else:
                self.list_buttons(send, 'От кого пришла оплата?', [
                    (f"№{o['id']} {o['name'][:30]} · {money(o['due'])}", f"pay:{slot_id}:{o['id']}")
                    for o in report['rows'] if o['due'] > 0
                ], 'В этой закупке всё оплачено.')
        elif kind == 'pay' and parts:
            self.forms[actor] = {'kind': 'pay', 'slot': slot_id, 'order': int(parts[0])}
            send('Сколько рублей перевёл покупатель? Введите сумму этого перевода.')

    def input(self, actor, value, api, send, update_id):
        form = self.forms.get(actor)
        if not form:
            send('Откройте меню командой /menu.')
            return
        kind = form['kind']
        if kind == 'new':
            fields = form['fields']
            if not fields:
                if not 1 <= len(value) <= 80:
                    raise ValueError('Введите название товара длиной от 1 до 80 символов.')
                fields.append(value)
                send('Сколько штук всего можно заказать у поставщика?')
            elif len(fields) == 1:
                quantity = number_input(value)
                if quantity > 1_000_000:
                    raise ValueError('Максимальный объём — 1 000 000 шт.')
                fields.append(quantity)
                send('Сколько у поставщика стоит 1 штука? Введите цену товара в рублях.')
            elif len(fields) == 2:
                price = money_input(value)
                if not 1 <= price <= 10**10:
                    raise ValueError('Цена должна быть от 0,01 до 100 000 000 ₽.')
                fields.append(price)
                send('Сколько добавить за доставку одной штуки? Если доставка бесплатная, введите 0.')
            elif len(fields) in (3, 4):
                amount = money_input(value)
                if amount > 10**10:
                    raise ValueError('Допустимая сумма — до 100 000 000 ₽ за штуку.')
                fields.append(amount)
                if len(fields) == 4:
                    send('Сколько добавить к цене одной штуки за вашу работу? Это плата за то, что вы '
                         'съездите за товаром и передадите его покупателям. Можно ввести 0.')
                else:
                    total = sum(fields[2:5])
                    send(f'Цена для покупателя — {money(total)} за 1 шт. После публикации цена фиксируется.\n\n'
                         'Чтобы открыть закупку, введите дату и время окончания записи по Москве '
                         'в формате ДД.ММ.ГГГГ ЧЧ:ММ. Для выхода — /cancel.')
            else:
                product, capacity, price, unit_expense, unit_reward = fields
                slot = api('create', product=product, capacity=capacity, price=price,
                           deadline=deadline_input(value), unit_expense=unit_expense, unit_reward=unit_reward)
                self.forms.pop(actor, None)
                send(f'Закупка №{slot} открыта.', keyboard([('К закупке', f'manage:{slot}')]))
        elif kind == 'quantity':
            form.pop('nonce', None)
            quantity = number_input(value)
            quote = api('quote', slot_id=form['slot'], quantity=quantity)
            form.update(quantity=quantity, nonce=secrets.token_hex(6))
            send(f"Проверьте заказ\n\n{quote['product']} · {quantity} шт. × {money(quote['unit_total'])}\n"
                 f"Итого — {money(quote['total'])}\n\nНажмите «Подтвердить», чтобы забронировать товар.",
                 keyboard([(f"Подтвердить за {money(quote['total'])}", f"confirm:{form['nonce']}")],
                          [('Изменить количество', f"qty:{form['slot']}"), ('В меню', 'menu')]))
        elif kind in ('ask', 'reply'):
            if not 1 <= len(value) <= 1500:
                raise ValueError('Введите сообщение длиной от 1 до 1500 символов.')
            if kind == 'ask':
                route = api('contact', slot_id=form['target'])
                sender = 'Вопрос покупателя'
                button = ('Ответить покупателю', f"reply:{route['dialog_id']}")
            else:
                route = api('reply_contact', dialog_id=form['target'])
                sender = 'Ответ закупщика'
                button = ('Написать закупщику', f"ask:{route['slot_id']}")
            try:
                self.telegram.send(route['recipient'], f"{sender} по закупке «{route['product']}»:\n\n{value}",
                                   keyboard([button]))
            except TelegramError:
                raise ValueError('Telegram не подтвердил доставку. Попробуйте позже.') from None
            self.forms.pop(actor, None)
            send('Сообщение отправлено.', keyboard([('В меню', 'menu')]))
        elif kind == 'pay':
            due = api('payment', slot_id=form['slot'], order_id=form['order'], amount=money_input(value),
                      receipt=f'tg:{actor}:{update_id}')
            self.forms.pop(actor, None)
            send(f'Оплата записана. Осталось оплатить — {money(due)}.',
                 keyboard([('К закупке', f"manage:{form['slot']}")]))

    def deliver_notices(self):
        for notice in self.api('pending', 0, 'bot'):
            notice_id = notice['id']
            if self.next_notice_retry.get(notice_id, 0) > time.monotonic():
                continue
            try:
                self.telegram.send(notice['user_id'], f"№{notice['slot_id']} {notice['product']}\n{STATUSES[notice['status']]}.",
                                   keyboard([('Открыть заказ', f"order:{notice['slot_id']}")]))
                self.api('acknowledge', 0, 'bot', notice_id=notice_id)
                self.next_notice_retry.pop(notice_id, None)
            except TelegramError as error:
                self.next_notice_retry[notice_id] = time.monotonic() + (3600 if error.status in (400, 403) else 60)


def main():
    token = os.environ.get('BOT_TOKEN')
    if not token:
        raise SystemExit('Задайте BOT_TOKEN в переменной окружения.')
    tg = Telegram(token)
    app = Conversation(Client(os.environ.get('PURCHASE_URL', 'http://127.0.0.1:8765')), tg)
    me = tg.call('getMe')
    tg.fill_profile()
    print(f"Бот @{me['username']} запущен.")
    offset = 0
    while True:
        try:
            updates = tg.call('getUpdates', connection_timeout=32, timeout=20, offset=offset,
                              allowed_updates=['message', 'callback_query'])
            for update in updates:
                try:
                    app.handle(update)
                except TelegramError as error:
                    print(error)
                offset = update['update_id'] + 1
            app.deliver_notices()
        except (ClientError, TelegramError) as error:
            print(error)
            time.sleep(3)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        pass
