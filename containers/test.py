import io
import os
import runpy
import shutil
import subprocess
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, 'app')
CHART = os.path.join(HERE, '..', 'charts', 'my-app')
sys.path.insert(0, APP)

import webbot  # noqa: E402
from telegram.ext import Application  # noqa: E402

REAL_OPEN = open
FILES = {'/creds/apikey': '123:dummy\n', '/config/botname': 'bot'}
DEFAULT_PRE_URL = 'https://www.pre.cz/cs/moje-pre/neprihlaseny-uzivatel/prihlaseni-uzivatele/'


def fake_open(path, *args, **kwargs):
    if path in FILES:
        return io.StringIO(FILES[path])
    return REAL_OPEN(path, *args, **kwargs)


class TelegramBaseUrlTest(unittest.TestCase):
    def bot_url(self, env):
        apps = []
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch('builtins.open', fake_open), \
                mock.patch.object(Application, 'run_polling',
                                  lambda app, **kwargs: apps.append(app)), \
                mock.patch('sys.stdout', io.StringIO()):
            runpy.run_path(os.path.join(APP, 'telega.py'), run_name='__main__')
        return apps[0].bot.base_url

    def test_unset_uses_telegram(self):
        self.assertEqual(self.bot_url({}), 'https://api.telegram.org/bot123:dummy')

    def test_override_gets_token_appended(self):
        self.assertEqual(self.bot_url({'TELEGRAM_BASE_URL': 'http://mock:8080/bot'}),
                         'http://mock:8080/bot123:dummy')


class PreUrlTest(unittest.TestCase):
    def visited_url(self, env):
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(webbot, 'get_creds', return_value={}), \
                mock.patch.object(webbot, 'read_file', return_value={}), \
                mock.patch.object(webbot, 'cache_file'), \
                mock.patch.object(webbot, 'get_timepage'), \
                mock.patch.object(webbot, 'find_dates', return_value=['a', 'b']), \
                mock.patch.object(webbot, 'find_intervals', return_value=list('01234567')), \
                mock.patch.object(webbot.time, 'sleep'), \
                mock.patch.object(webbot.webdriver, 'Remote') as remote:
            webbot.main()
        return remote.return_value.get.call_args[0][0]

    def test_unset_uses_pre(self):
        self.assertEqual(self.visited_url({}), DEFAULT_PRE_URL)

    def test_override(self):
        self.assertEqual(self.visited_url({'PRE_URL': 'http://mock:8080/pre/login'}),
                         'http://mock:8080/pre/login')


@unittest.skipUnless(shutil.which('helm'), 'helm is not installed')
class ChartTest(unittest.TestCase):
    def test_bot_deployment_is_recreated(self):
        # --show-only: the chart directory holds real secrets
        rendered = subprocess.check_output(
            ['helm', 'template', 'my-app', CHART,
             '--show-only', 'templates/my-app.yaml'], text=True, timeout=60)
        self.assertIn('  strategy:\n    type: Recreate\n', rendered)


if __name__ == '__main__':
    unittest.main()
