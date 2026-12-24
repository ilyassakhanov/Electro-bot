import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import counters  # noqa: E402


def snapshot(pod='bot-1', restarts=0, reason='', oom=0, throttled=0, usec=0, listed=None):
    return '\n'.join([
        'podinfo {} {} {}'.format(listed or pod, restarts, reason),
        'pod ' + pod,
        'memory.current:100',
        'memory.peak:200',
        'memory.events:oom 0',
        'memory.events:oom_kill {}'.format(oom),
        'cpu.stat:nr_throttled {}'.format(throttled),
        'cpu.stat:throttled_usec {}'.format(usec),
    ])


class CountersTest(unittest.TestCase):
    def test_reports_only_this_scenario(self):
        result = counters.diff(snapshot(oom=2, throttled=10, usec=1000, restarts=1,
                                        reason='OOMKilled'),
                               snapshot(oom=2, throttled=15, usec=1700, restarts=1,
                                        reason='OOMKilled'))
        self.assertEqual((result['oom_kill'], result['nr_throttled'], result['throttled_usec'],
                          result['restarts']), (0, 5, 700, 0))
        self.assertEqual(result['note'], '')

    def test_container_restart_resets_the_counters(self):
        result = counters.diff(snapshot(oom=3, throttled=100, usec=9000),
                               snapshot(restarts=1, reason='OOMKilled', throttled=4, usec=50))
        self.assertEqual((result['oom_kill'], result['nr_throttled'], result['restarts']),
                         (1, 4, 1))
        self.assertIn('restarted', result['note'])

    def test_replaced_pod_starts_from_zero(self):
        result = counters.diff(snapshot(throttled=100), snapshot(pod='bot-2', throttled=7))
        self.assertEqual((result['nr_throttled'], result['restarts']), (7, 0))
        self.assertIn('replaced', result['note'])

    def test_restart_is_seen_when_exec_fails(self):
        after = 'podinfo bot-1 2 OOMKilled\nerror: unable to upgrade connection'
        result = counters.diff(snapshot(), after)
        self.assertEqual((result['oom_kill'], result['restarts']), (1, 2))
        self.assertIsNone(result['nr_throttled'])

    def test_missing_baseline_is_unknown_not_zero(self):
        result = counters.diff('', snapshot(oom=1, throttled=9))
        self.assertIsNone(result['oom_kill'])
        self.assertIsNone(result['nr_throttled'])
        self.assertIn('oom_kill=?', counters.describe(result))


if __name__ == '__main__':
    unittest.main()
