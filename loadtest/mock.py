"""Fake Telegram Bot API and fake PRE pages for load testing the bot.

    python mock.py                                  serve on $PORT (8080)
    python mock.py drive --n 50 --rate 5            inject messages, wait, print stats
    python mock.py wait-polling                     wait until a bot calls getUpdates
    python mock.py reset                            drop queued updates and counters
"""
import argparse
import json
import math
import os
import sys
import threading
import time
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit
from urllib.request import urlopen

# Must be listed in the bot's users file
USERNAME = 'loadtester'
BOT_USER = {'id': 1, 'is_bot': True, 'first_name': 'Loadtest', 'username': 'loadtest_bot'}
ERROR_PREFIXES = ('There was an error', "Sadly I don't talk")
# Sent before the answer by some versions of the bot, so not a reply
NOTICE_PREFIX = 'Fetching data'
MAX_TEXT = 4096

LOGIN_PAGE = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Fake PRE login</title></head><body>
<form method="post" action="/pre/result">
<input type="text" id="username" name="login">
<input type="password" id="password" name="password">
<button type="submit">Log in</button>
</form>
</body></html>
"""


def result_page():
    today = date.today()
    days = ''.join(
        '<div class="blue-text pull-left">{} {}.</div>\n'.format(label, day.strftime('%d.%m'))
        for label, day in (('Dnes', today), ('Zítra', today + timedelta(1))))
    spans = ''.join(
        '<span class="span-overflow" title="{0:02d}:00 - {0:02d}:45">x</span>\n'.format(hour)
        for hour in range(10))
    return ('<!DOCTYPE html>\n<html><head><meta charset="utf-8"><title>Fake PRE</title></head>'
            '<body>\n<div id="component-hdo-dnes">\n' + days + spans + '</div>\n</body></html>\n')


def percentile(values, percent):
    """Nearest-rank percentile, None if there are no values."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(math.ceil(percent / 100 * len(ordered)), 1) - 1]


class State:
    def __init__(self):
        self.cond = threading.Condition()
        # Never reset, so that a late reply can't be matched to a newer message
        self.next_id = 1
        self.generation = 0
        self.polls = 0
        self._clear()

    def _clear(self):
        self.pending = []  # updates not yet acknowledged, oldest first
        self.created = {}  # chat id -> creation time, until replied
        self.latencies = []
        self.sent = self.errors = self.unmatched = 0
        self.error_samples = []
        self.first_created = self.last_reply = None

    def reset(self):
        with self.cond:
            self.generation += 1
            self._clear()

    def inject(self, n, rate):
        """Create n updates, `rate` per second (0: all at once), in the background."""
        with self.cond:
            generation = self.generation
        threading.Thread(target=self._inject, args=(n, rate, generation), daemon=True).start()

    def _inject(self, n, rate, generation):
        start = time.monotonic()
        for i in range(n):
            if rate:
                time.sleep(max(start + i / rate - time.monotonic(), 0))
            with self.cond:
                if generation != self.generation:
                    return
                self._add_update()
                self.cond.notify_all()

    def _add_update(self):
        uid = self.next_id
        self.next_id += 1
        now = time.monotonic()
        user = {'id': uid, 'is_bot': False, 'first_name': 'Load', 'username': USERNAME}
        self.pending.append({'update_id': uid, 'message': {
            'message_id': uid,
            'date': int(time.time()),
            'chat': {'id': uid, 'type': 'private'},
            'from': user,
            'text': '/times',
            'entities': [{'type': 'bot_command', 'offset': 0, 'length': 6}],
        }})
        self.created[uid] = now
        self.sent += 1
        if self.first_created is None:
            self.first_created = now

    def get_updates(self, offset, limit, timeout):
        deadline = time.monotonic() + timeout
        with self.cond:
            self.polls += 1
            self.pending = [u for u in self.pending if u['update_id'] >= offset]
            while not self.pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.cond.wait(remaining)
            return self.pending[:limit]

    def reply(self, chat_id, text):
        now = time.monotonic()
        with self.cond:
            if text.startswith(NOTICE_PREFIX):
                return
            created = self.created.pop(chat_id, None)
            if created is None:
                self.unmatched += 1
                return
            self.latencies.append(now - created)
            self.last_reply = now
            if text.startswith(ERROR_PREFIXES) or len(text) > MAX_TEXT:
                self.errors += 1
                if len(self.error_samples) < 3:
                    self.error_samples.append(text[:500])

    def stats(self):
        with self.cond:
            replied = len(self.latencies)
            duration = self.last_reply - self.first_created if replied else None
            return {
                'sent': self.sent,
                'replied': replied,
                'errors': self.errors,
                'unmatched': self.unmatched,
                'polls': self.polls,
                'p50': percentile(self.latencies, 50),
                'p95': percentile(self.latencies, 95),
                'max': max(self.latencies) if replied else None,
                'duration': duration,
                'replies_per_s': replied / duration if duration else None,
                'error_samples': self.error_samples,
            }


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    disable_nagle_algorithm = True

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.route()

    def do_POST(self):
        self.route()

    def route(self):
        state = self.server.state
        url = urlsplit(self.path)
        body = self.rfile.read(int(self.headers.get('Content-Length') or 0)).decode()
        params = dict(parse_qsl(url.query))
        if 'json' in (self.headers.get('Content-Type') or ''):
            params.update(json.loads(body or '{}'))
        else:
            params.update(parse_qsl(body))

        path = url.path
        if path.startswith('/bot'):
            self.bot_api(path.rsplit('/', 1)[-1], params)
        elif path == '/pre/login':
            self.send(200, LOGIN_PAGE, 'text/html; charset=utf-8')
        elif path == '/pre/result':
            self.send(200, result_page(), 'text/html; charset=utf-8')
        elif path == '/control/inject':
            state.inject(int(params.get('n', 1)), float(params.get('rate', 0)))
            self.send_json(200, {'ok': True})
        elif path == '/control/reset':
            state.reset()
            self.send_json(200, {'ok': True})
        elif path == '/control/stats':
            self.send_json(200, state.stats())
        else:
            self.send_json(404, {'ok': False, 'error_code': 404, 'description': 'Not Found'})

    def bot_api(self, method, params):
        state = self.server.state
        if method == 'getMe':
            result = BOT_USER
        elif method == 'deleteWebhook':
            result = True
        elif method == 'getUpdates':
            result = state.get_updates(int(params.get('offset') or 0),
                                       int(params.get('limit') or 100),
                                       float(params.get('timeout') or 0))
        elif method == 'sendMessage':
            chat_id, text = int(params['chat_id']), params.get('text', '')
            state.reply(chat_id, text)
            if len(text) > MAX_TEXT:
                self.send_json(400, {'ok': False, 'error_code': 400,
                                     'description': 'Bad Request: message is too long'})
                return
            result = {'message_id': chat_id, 'date': int(time.time()),
                      'chat': {'id': chat_id, 'type': 'private'}, 'from': BOT_USER, 'text': text}
        else:
            self.send_json(404, {'ok': False, 'error_code': 404, 'description': 'Not Found'})
            return
        self.send_json(200, {'ok': True, 'result': result})

    def send_json(self, status, data):
        self.send(status, json.dumps(data), 'application/json')

    def send(self, status, text, content_type):
        body = text.encode()
        try:
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # A restarted bot leaves its long poll behind
            self.close_connection = True


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64


def make_server(port):
    server = Server(('0.0.0.0', port), Handler)
    server.state = State()
    return server


def control(url, path, data=None):
    with urlopen(url + path, data=data, timeout=10) as response:
        return json.load(response)


def drive(url, n, rate, timeout):
    """Run one load step and return its stats; 'drained' is False on timeout."""
    control(url, '/control/reset', b'')
    control(url, '/control/inject?n={}&rate={}'.format(n, rate), b'')
    deadline = time.monotonic() + timeout
    while True:
        stats = control(url, '/control/stats')
        stats['drained'] = stats['replied'] >= n
        if stats['drained'] or time.monotonic() >= deadline:
            return stats
        time.sleep(0.2)


def wait_polling(url, timeout):
    """True once getUpdates has been called after this function started."""
    deadline = time.monotonic() + timeout
    before = None
    while time.monotonic() < deadline:
        try:
            polls = control(url, '/control/stats')['polls']
        except OSError:
            polls = None
        if polls is not None:
            if before is None:
                before = polls
            elif polls > before:
                return True
        time.sleep(0.5)
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('command', nargs='?', default='serve',
                        choices=['serve', 'drive', 'wait-polling', 'reset'])
    parser.add_argument('--url', default='http://127.0.0.1:{}'.format(os.environ.get('PORT', 8080)))
    parser.add_argument('--n', type=int, default=1)
    parser.add_argument('--rate', type=float, default=0, help='messages per second, 0: all at once')
    parser.add_argument('--timeout', type=float, default=120)
    args = parser.parse_args()

    if args.command == 'serve':
        make_server(int(os.environ.get('PORT', 8080))).serve_forever()
    elif args.command == 'reset':
        control(args.url, '/control/reset', b'')
    elif args.command == 'drive':
        stats = drive(args.url, args.n, args.rate, args.timeout)
        print(json.dumps(stats))
        sys.exit(0 if stats['drained'] else 2)
    else:
        sys.exit(0 if wait_polling(args.url, args.timeout) else 2)


if __name__ == '__main__':
    main()
