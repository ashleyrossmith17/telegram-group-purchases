"""Thin HTTP client shared by the Telegram interface and tests."""
import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class ClientError(ValueError):
    pass


class Client:
    def __init__(self, base_url):
        self.url = base_url.rstrip('/') + '/action'

    def __call__(self, action, actor, name, **parameters):
        payload = {'action': action, 'actor': actor, 'name': name, 'parameters': parameters}
        request = Request(self.url, json.dumps(payload).encode('utf-8'),
                          {'Content-Type': 'application/json'})
        try:
            with urlopen(request, timeout=8) as response:
                return json.load(response)['result']
        except HTTPError as error:
            try:
                with error:
                    message = json.load(error)['error']
            except (ValueError, KeyError):
                message = 'Сервер закупок вернул ошибку.'
            raise ClientError(message) from None
        except (URLError, TimeoutError, OSError):
            raise ClientError('Сервер закупок недоступен. Попробуйте ещё раз.') from None
