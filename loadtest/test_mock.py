import io
import json
import os
import sys
import threading
import time
import unittest
from unittest import mock
from datetime import date, timedelta
from urllib.parse import urlencode
from urllib.request import urlopen

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, '..', 'containers', 'app'))

import mock as mockserver  # noqa: E402  (loadtest/mock.py, shadows nothing used here)


class MockTest(unittest.TestCase):
    def setUp(self):
        self.server = mockserver.make_server(0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = 'http://127.0.0.1:{}'.format(self.server.server_address[1])

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def call(self, path, **params):
        data = urlencode(params).encode() if params else b''
        with urlopen(self.url + path, data=data, timeout=10) as r:
            return json.load(r)

    def api(self, method, **params):
        return self.call('/bot123:dummy/' + method, **params)['result']

    def inject(self, n, rate=0):
        self.call('/control/inject?n={}&rate={}'.format(n, rate))

    def updates(self, **params):
        params.setdefault('timeout', 0)
        return self.api('getUpdates', **params)

    def stats(self):
        return self.call('/control/stats')

    def test_get_me_and_delete_webhook(self):
        self.assertTrue(self.api('getMe')['is_bot'])
        self.assertIs(self.api('deleteWebhook'), True)

    def test_updates_are_commands_in_unique_chats(self):
        self.inject(2)
        first, second = self.updates(timeout=2)[:2]
        message = first['message']
        self.assertEqual(message['text'], '/times')
        self.assertEqual(message['entities'], [{'type': 'bot_command', 'offset': 0, 'length': 6}])
        self.assertEqual(message['from']['username'], 'loadtester')
        self.assertNotEqual(message['chat']['id'], second['message']['chat']['id'])

    def test_offset_acknowledges_updates(self):
        self.inject(3)
        time.sleep(0.2)
        ids = [u['update_id'] for u in self.updates()]
        self.assertEqual([u['update_id'] for u in self.updates()], ids)
        self.assertEqual([u['update_id'] for u in self.updates(offset=ids[1])], ids[1:])
        self.assertEqual(self.updates(offset=ids[-1] + 1), [])
        self.assertEqual(self.updates(), [])

    def test_limit_defaults_to_100(self):
        self.inject(130)
        time.sleep(0.3)
        self.assertEqual(len(self.updates()), 100)

    def test_long_poll_returns_as_soon_as_an_update_arrives(self):
        threading.Timer(0.3, self.inject, [1]).start()
        start = time.monotonic()
        self.assertEqual(len(self.updates(timeout=8)), 1)
        self.assertLess(time.monotonic() - start, 4)

    def test_replies_are_correlated_and_measured(self):
        self.inject(3)
        time.sleep(0.2)
        chats = [u['message']['chat']['id'] for u in self.updates()]
        time.sleep(0.1)
        self.api('sendMessage', chat_id=chats[1], text='Cheap electricity is ...')
        self.api('sendMessage', chat_id=chats[0], text='There was an error in retrieving data: boom')
        self.api('sendMessage', chat_id=chats[0], text='duplicate')
        self.api('sendMessage', chat_id=999, text='stranger')
        stats = self.stats()
        self.assertEqual(
            (stats['sent'], stats['replied'], stats['errors'], stats['unmatched']), (3, 2, 1, 2))
        self.assertGreaterEqual(stats['p50'], 0.1)
        self.assertGreaterEqual(stats['max'], stats['p95'])
        self.assertIn('boom', stats['error_samples'][0])

    def test_progress_notice_is_not_the_answer(self):
        self.inject(1)
        chat = self.updates(timeout=2)[0]['message']['chat']['id']
        self.api('sendMessage', chat_id=chat, text='Fetching data from PRE...')
        self.assertEqual(self.stats()['replied'], 0)

    def test_percentiles_use_nearest_rank(self):
        values = [float(v) for v in range(1, 101)]
        self.assertEqual(mockserver.percentile(values, 50), 50)
        self.assertEqual(mockserver.percentile(values, 95), 95)
        self.assertIsNone(mockserver.percentile([], 50))

    def test_reset_drops_queue_and_counters_but_not_ids(self):
        self.inject(1)
        old = self.updates(timeout=2)[0]
        self.call('/control/reset', x=1)
        self.assertEqual(self.updates(), [])
        self.assertEqual(self.stats()['sent'], 0)
        self.inject(1)
        new = self.updates(timeout=2)[0]
        self.assertGreater(new['update_id'], old['update_id'])
        self.assertNotEqual(new['message']['chat']['id'], old['message']['chat']['id'])

    def test_reset_command(self):
        self.inject(3)
        time.sleep(0.2)
        with mock.patch.object(sys, 'argv', ['mock.py', 'reset', '--url', self.url]):
            mockserver.main()
        self.assertEqual(self.updates(), [])
        self.assertEqual(self.stats()['sent'], 0)

    def test_poll_left_over_from_a_restarted_bot_consumes_nothing(self):
        left_over = threading.Thread(target=self.updates, kwargs={'timeout': 2})
        left_over.start()
        time.sleep(0.2)
        self.call('/control/reset', x=1)
        self.inject(1)
        left_over.join()
        self.assertEqual(len(self.updates(timeout=2)), 1)

    def test_drive_waits_for_all_replies(self):
        def bot():
            for update in self.updates(timeout=5):
                self.api('sendMessage', chat_id=update['message']['chat']['id'], text='ok')

        threading.Timer(0.3, bot).start()
        stats = mockserver.drive(self.url, n=1, rate=0, timeout=8)
        self.assertEqual((stats['drained'], stats['replied']), (True, 1))

    def test_drive_times_out(self):
        stats = mockserver.drive(self.url, n=1, rate=0, timeout=1)
        self.assertEqual((stats['drained'], stats['replied']), (False, 0))

    def test_result_page_satisfies_webbot(self):
        import webbot
        from bs4 import BeautifulSoup
        with urlopen(self.url + '/pre/result', data=b'login=a&password=b', timeout=10) as r:
            soup = BeautifulSoup(r.read().decode(), 'html.parser')
        today = date.today()
        self.assertEqual(webbot.find_dates(soup),
                         [today.strftime('%d.%m'), (today + timedelta(1)).strftime('%d.%m')])
        # HEAD reads index 7, origin/main reads index 8
        self.assertGreaterEqual(len(webbot.find_intervals(soup)), 9)
        self.assertIsNotNone(soup.find(id='component-hdo-dnes'))

    def test_parallel_sessions_scrape_without_touching_the_cache(self):
        import sessions
        import webbot
        with mock.patch.object(webbot, 'fetch_data') as fetch, \
                mock.patch.object(webbot, 'cache_file'), \
                mock.patch.object(sys, 'argv', ['sessions.py', '2']), \
                mock.patch('sys.stdout', io.StringIO()) as out:
            sessions.main()
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(json.loads(out.getvalue())['ok'], 2)

    def test_login_page_has_the_fields(self):
        with urlopen(self.url + '/pre/login', timeout=10) as r:
            page = r.read().decode()
        for needle in ('id="username"', 'id="password"', 'action="/pre/result"'):
            self.assertIn(needle, page)


if __name__ == '__main__':
    unittest.main()
