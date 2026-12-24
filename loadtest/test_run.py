"""run.sh against a stub kubectl: no cluster is contacted.

Needs helm and kubectl on PATH (both are used offline only).
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
RUN = os.path.join(HERE, 'run.sh')
CONTEXT = 'arn:aws:eks:eu-central-1:000000000000:cluster/electro-loadtest'

STUB = '''#!{python}
import json, os, re, shutil, subprocess, sys
args = sys.argv[1:]
line = ' '.join(args).replace(chr(10), ' ')
root = os.path.dirname(os.environ['STUB_LOG'])
with open(os.environ['STUB_LOG'], 'a') as log:
    log.write(line + chr(10))
if any(part in line for part in os.environ.get('STUB_FAIL', '').split(';') if part):
    sys.exit(7)


def count(name):
    path = os.path.join(root, name)
    with open(path, 'a') as f:
        f.write('x')
    return os.path.getsize(path)


if 'config current-context' in line:
    print(os.environ['STUB_CONTEXT'])
elif 'config view' in line:
    print(os.environ['STUB_CONTEXT'], end='')
elif ' patch --local ' in ' ' + line:
    i = args.index('--context')  # not in the empty kubeconfig
    out = subprocess.check_output([os.environ['REAL_KUBECTL']] + args[:i] + args[i + 2:],
                                  env=dict(os.environ, KUBECONFIG=os.devnull), text=True)
    drop = os.environ.get('STUB_DROP_ENV')
    if drop:
        out = re.sub(r' *(- )?name: ' + drop + r'\\n *value: .*\\n', '', out)
    print(out)
elif ' apply -f ' in line:
    source = args[args.index('-f') + 1]
    target = os.path.join(root, 'applied-%02d.yaml' % count('applies'))
    if source == '-':
        with open(target, 'w') as f:
            f.write(sys.stdin.read())
    else:
        shutil.copy(source, target)
elif 'mock.py drive' in line:
    call = count('drives')
    n = int(args[args.index('--n') + 1])
    stats = dict(sent=n, replied=n, errors=0, p50=1, p95=2, max=3, replies_per_s=1,
                 drained=True)
    if str(call) == os.environ.get('STUB_ERRORS_ON_DRIVE'):
        stats.update(errors=1)
    if str(call) == os.environ.get('STUB_TIMEOUT_ON_DRIVE'):
        stats.update(replied=n - 3, drained=False)
    print(json.dumps(stats))
    sys.exit(0 if stats['drained'] else 2)
elif 'python /code/sessions.py' in line:
    n = int(args[-1])
    errors = ['boom'] if str(n) == os.environ.get('STUB_FAIL_SESSIONS') else []
    print(json.dumps(dict(parallel=n, ok=n - len(errors), errors=errors, seconds=[1])))
elif 'maxSessions' in line:
    print(1)
elif 'jsonpath' in line and 'podinfo' in line:
    print('podinfo some-pod 0 ')
elif 'cd /sys/fs/cgroup' in line:
    # an old OOM kill, from before any scenario
    print('pod some-pod')
    print('memory.events:oom_kill 1')
    print('cpu.stat:nr_throttled 5')
    print('cpu.stat:throttled_usec 50')
elif ' logs ' in ' ' + line:
    if '--previous' in line and not os.environ.get('STUB_PREVIOUS'):
        sys.exit(1)
    print('a log line')
elif 'get events' in line or 'describe pods' in line:
    print('something happened')
elif ' cat /app/' in line:
    print('something else')
'''


@unittest.skipUnless(shutil.which('helm') and shutil.which('kubectl'), 'needs helm and kubectl')
class RunScriptTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        stub = os.path.join(self.tmp, 'kubectl')
        with open(stub, 'w') as f:
            f.write(STUB.replace('{python}', sys.executable))
        os.chmod(stub, 0o755)
        self.log = os.path.join(self.tmp, 'calls.log')
        kubeconfig = os.path.join(self.tmp, 'kubeconfig')
        open(kubeconfig, 'w').close()
        self.env = dict(os.environ, KUBECONFIG=kubeconfig, STUB_LOG=self.log,
                        STUB_CONTEXT=CONTEXT, REAL_KUBECTL=shutil.which('kubectl'),
                        PATH=self.tmp + os.pathsep + os.environ['PATH'])

    def run_sh(self, *args):
        return subprocess.run(['bash', RUN] + list(args), env=self.env, cwd=self.tmp,
                              capture_output=True, text=True, timeout=120)

    def calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as f:
            return f.read().splitlines()

    def assert_refused(self, result):
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse([c for c in self.calls() if not c.startswith('config ')])

    def test_refuses_without_kubeconfig(self):
        del self.env['KUBECONFIG']
        self.assert_refused(self.run_sh('--context', CONTEXT, 'cleanup'))

    def test_refuses_without_context(self):
        self.assert_refused(self.run_sh('cleanup'))

    def test_refuses_other_cluster_name(self):
        self.env['STUB_CONTEXT'] = 'prod'
        self.assert_refused(self.run_sh('--context', 'prod', 'cleanup'))

    def test_refuses_when_current_context_differs(self):
        self.env['STUB_CONTEXT'] = 'rancher-desktop'
        self.assert_refused(self.run_sh('--context', CONTEXT, 'cleanup'))

    def test_cleanup_deletes_only_the_namespace(self):
        result = self.run_sh('--context', CONTEXT, 'cleanup')
        self.assertEqual(result.returncode, 0, result.stderr)
        changes = [c for c in self.calls() if not c.startswith('config ')]
        self.assertEqual(len(changes), 1, changes)
        self.assertIn('delete namespace loadtest ', changes[0])

    def run_all(self, **stub):
        self.env.update(stub)
        self.results = os.path.join(self.tmp, 'results')
        return self.run_sh('--context', CONTEXT, self.results)

    def read(self, name):
        with open(os.path.join(self.results, name)) as f:
            return f.read()

    def index(self, part, after=0):
        for i, call in enumerate(self.calls()):
            if i >= after and part in call + '\n':
                return i
        self.fail('no call with {!r} after {}'.format(part, after))

    def applied(self):
        documents = []
        for name in sorted(os.listdir(self.tmp)):
            if name.startswith('applied-'):
                with open(os.path.join(self.tmp, name)) as f:
                    documents += f.read().split('\n---\n')
        return documents

    def document(self, kind, name):
        found = [d for d in self.applied()
                 if 'kind: ' + kind + '\n' in d and '  name: ' + name + '\n' in d]
        self.assertEqual(len(found), 1, (kind, name, self.applied()))
        return found[0]

    def test_all_scenarios_run(self):
        result = self.run_all()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        names = {f[:-5] for f in os.listdir(self.results) if f.endswith('.json')}
        scenarios = {'smoke', 'cached-1', 'cached-5', 'cached-20', 'cached-50',
                     'cold-1', 'cold-2', 'cold-3', 'burst',
                     'sessions-1', 'sessions-2', 'sessions-4'}
        self.assertEqual(names, scenarios)
        calls = self.calls()
        for call in calls:
            if not call.startswith('config '):
                self.assertIn('--context ' + CONTEXT, call)
            self.assertNotRegex(call, '(describe|get) [^|]*secret')
        self.assertEqual(
            len([c for c in calls if 'rm -f /app/data/times.json' in c]), 5)  # smoke, 3 cold, burst
        self.assertLess(self.index('test -f /app/data/times.json'), self.index('--n 15 '))
        self.assertIn('something else', self.read('image-vs-head.diff'))
        summary = self.read('summary.txt')
        self.assertIn('cached-50', summary)
        self.assertIn('unanswered', summary)
        self.assertIn('maxSessions: 1', summary)
        self.assertEqual(self.read('selenium-max-sessions.txt'), '1\n')
        for name in scenarios:
            self.assertEqual(self.read(name + '.bot.log'), 'a log line\n')
            self.assertEqual(self.read(name + '.selenium.log'), 'a log line\n')
            self.assertFalse(os.path.exists(
                os.path.join(self.results, name + '.bot.previous.log')))
            # the old OOM kill belongs to no scenario
            self.assertIn('oom_kill=0 nr_throttled=0', self.read(name + '.state.txt'))
        self.assertNotIn('OOM kill seen', result.stdout)
        for name in ('bot.log', 'selenium.log', 'events.txt', 'pods.txt'):
            self.assertTrue(self.read(name))

    def test_what_is_applied(self):
        self.assertEqual(self.run_all().returncode, 0)
        bot = self.document('Deployment', 'my-app-electro')
        driver = self.document('Pod', 'session-driver')
        for text, url in ((bot, 'TELEGRAM_BASE_URL\n +value: http://mock:8080/bot\n'),
                          (bot, 'PRE_URL\n +value: http://mock:8080/pre/login\n'),
                          (driver, 'PRE_URL\n +value: http://mock:8080/pre/login\n')):
            self.assertRegex(text, url)
        self.assertIn('namespace: loadtest', bot)
        self.assertIn('namespace: loadtest', driver)
        # the same image as the chart's bot, not whatever latest is
        image = re.search(r'image: "?(ilyassakhanov/my-app:[0-9]+)"?\n', bot).group(1)
        self.assertRegex(driver, 'image: "?' + image + '"?\\n')
        self.document('Deployment', 'my-app-electro-selenium')
        self.assertIn('botname: loadtest_bot', self.document('ConfigMap', 'my-app-config'))
        # only the dummy Secret: nothing from the chart's credentials templates
        self.assertEqual(len([d for d in self.applied() if 'kind: Secret\n' in d]), 1)
        self.assertFalse([d for d in self.applied() if '<path:' in d])
        for label in ('electro', 'my-app-electro-selenium'):
            self.index('get pods -l app.kubernetes.io/name=' + label + ' ')
        secret = self.document('Secret', 'my-app-credentials')
        self.assertIn('namespace: loadtest', secret)
        self.assertIn('apikey: "123456:loadtest-dummy\\n"', secret)
        self.assertIn('login: "loadtest\\n"', secret)
        self.assertIn('password: "loadtest\\n"', secret)
        self.assertNotIn('\n  data:', secret)
        for call in self.calls():
            if ' apply -f /' in call and 'manifests.yaml' not in call:
                self.assertIn('-n loadtest ', call)

    def test_refuses_a_bot_manifest_without_the_mock_urls(self):
        for name in ('TELEGRAM_BASE_URL', 'PRE_URL'):
            with self.subTest(name):
                result = self.run_all(STUB_DROP_ENV=name)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('refusing', result.stderr)
                self.assertFalse([d for d in self.applied() if 'name: my-app-electro\n' in d])

    def test_timed_out_scenario(self):
        result = self.run_all(STUB_TIMEOUT_ON_DRIVE='3', STUB_PREVIOUS='1')  # cached-5
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        failed = self.index('--n 75 ')
        logs = self.index('logs deploy/my-app-electro ', failed)
        previous = self.index('logs deploy/my-app-electro --previous', failed)
        reset = self.index('mock.py reset', failed)
        bot = self.index('rollout restart deploy/my-app-electro\n', failed)
        selenium = self.index('rollout restart deploy/my-app-electro-selenium', failed)
        self.assertLess(max(logs, previous), reset)
        self.assertLess(reset, bot)
        # the old bot could otherwise open a session on the new Selenium
        self.assertLess(bot, selenium)
        self.assertEqual(self.read('cached-5.bot.previous.log'), 'a log line\n')
        row = [line for line in self.read('summary.txt').splitlines()
               if line.startswith('cached-5 ')][0].split()
        self.assertEqual(row[1:8], ['75', '72', '3', 'no', '0', '>=1', '>=2'])

    def test_failed_smoke_scrape_stops_the_run(self):
        result = self.run_all(STUB_ERRORS_ON_DRIVE='1')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('smoke', result.stderr)
        self.assertEqual(len([c for c in self.calls() if 'mock.py drive' in c]), 1)
        self.assertTrue(self.read('bot.log'))

    def test_missing_cache_after_smoke_stops_the_run(self):
        result = self.run_all(STUB_FAIL='test -f /app/data/times.json')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('times.json', result.stderr)
        self.assertEqual(len([c for c in self.calls() if 'mock.py drive' in c]), 1)

    def test_failed_sessions_restart_selenium(self):
        result = self.run_all(STUB_FAIL_SESSIONS='2')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        failed = self.index('sessions.py 2')
        restart = self.index('rollout restart deploy/my-app-electro-selenium', failed)
        self.assertLess(self.index('logs deploy/my-app-electro-selenium', failed), restart)
        self.assertLess(restart, self.index('sessions.py 4'))

    def test_failed_rollout_is_not_ignored(self):
        for verb in ('restart', 'status'):
            with self.subTest(verb):
                # the restart after the errors of the second drive (cached-1)
                open(self.log, 'w').close()
                for name in ('drives', 'applies'):
                    if os.path.exists(os.path.join(self.tmp, name)):
                        os.remove(os.path.join(self.tmp, name))
                self.fail_after_first_drive(verb)

    def fail_after_first_drive(self, verb):
        with open(os.path.join(self.tmp, 'kubectl')) as f:
            stub = f.read()
        guard = ("if 'rollout " + verb + "' in line and os.path.exists(os.path.join(root, "
                 "'drives')) and os.path.getsize(os.path.join(root, 'drives')) == 2:\n"
                 "    sys.exit(7)\n\n\ndef count(name):")
        with open(os.path.join(self.tmp, 'kubectl'), 'w') as f:
            f.write(stub.replace('def count(name):', guard, 1))
        result = self.run_all(STUB_ERRORS_ON_DRIVE='2')
        with open(os.path.join(self.tmp, 'kubectl'), 'w') as f:
            f.write(stub)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('Selenium did not come back', result.stderr)

    def test_polling_failure_is_reported_and_evidence_kept(self):
        result = self.run_all(STUB_FAIL='mock.py wait-polling')
        self.assertEqual(result.returncode, 7)
        self.assertIn('did not start polling', result.stdout + result.stderr)
        self.assertTrue(self.read('bot.log'))

    def test_exit_code_survives_a_failing_collection(self):
        result = self.run_all(STUB_FAIL='rm -f /app/data;get events;describe pods; logs ')
        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self.index('describe pods')


if __name__ == '__main__':
    unittest.main()
