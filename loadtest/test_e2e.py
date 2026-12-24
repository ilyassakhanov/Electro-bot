"""The real telega.py against the mock, with a pre-filled cache (no Selenium).

The app reads absolute paths, so the child process redirects open() to a temp dir.
Needs the app requirements installed.
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, '..', 'containers', 'app')
sys.path.insert(0, HERE)

import mock as mockserver  # noqa: E402

HARNESS = '''
import builtins, runpy, sys
root, app = sys.argv[1], sys.argv[2]
real_open = builtins.open

def redirected(path, *args, **kwargs):
    if str(path).startswith(('/creds/', '/config/', '/app/data/')):
        path = root + str(path)
    return real_open(path, *args, **kwargs)

builtins.open = redirected
sys.path.insert(0, app)
runpy.run_path(app + '/telega.py', run_name='__main__')
'''


class BotAgainstMockTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        today = date.today().strftime('%d.%m')
        files = {
            'creds/apikey': '123:dummy\n', 'creds/login': 'u\n', 'creds/password': 'p\n',
            'creds/users': 'someone,' + mockserver.USERNAME + '\n',
            'config/botname': 'loadtest_bot',
            'app/data/times.json': json.dumps({today: ['01:00 - 01:45', '03:00 - 03:45']}),
        }
        for name, content in files.items():
            path = os.path.join(tmp.name, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w') as f:
                f.write(content)

        server = mockserver.make_server(0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = 'http://127.0.0.1:{}'.format(server.server_address[1])

        env = dict(os.environ, TELEGRAM_BASE_URL=self.url + '/bot',
                   PYTHONDONTWRITEBYTECODE='1')
        log = open(os.path.join(tmp.name, 'bot.log'), 'w+')
        self.addCleanup(log.close)
        self.log = log
        bot = subprocess.Popen([sys.executable, '-c', HARNESS, tmp.name, APP],
                               env=env, stdout=log, stderr=log)
        self.addCleanup(bot.wait, 20)
        self.addCleanup(bot.terminate)

    def bot_log(self):
        self.log.seek(0)
        return self.log.read()

    def test_times_is_answered_from_cache(self):
        self.assertTrue(mockserver.wait_polling(self.url, 30), self.bot_log())
        stats = mockserver.drive(self.url, n=5, rate=0, timeout=30)
        self.assertTrue(stats['drained'], self.bot_log())
        self.assertEqual((stats['replied'], stats['errors'], stats['unmatched']), (5, 0, 0))


if __name__ == '__main__':
    unittest.main()
