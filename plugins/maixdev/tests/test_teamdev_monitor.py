import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/teamdev/monitor.py'
SPEC = importlib.util.spec_from_file_location('teamdev_monitor', SCRIPT)
monitor = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(monitor)


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.watch = monitor.Watch(3, 'boot', 0, 1800)
        self.state = {'phase': 'design', 'boot_id': 'boot', 'monitor_generation': 3, 'updated': 0,
                      'pending': {'r1': {'acked': False, 'deadline': 120}}}

    def tick(self, now):
        return [(e['event'], e.get('request_id')) for e in self.watch.check(self.state, now)]

    def test_alert_retry_and_stop_have_finite_deadlines(self):
        self.assertEqual(self.tick(119), [])
        self.assertEqual(self.tick(120), [('no-ack', 'r1')])
        self.assertEqual(self.tick(179), [])
        self.assertEqual(self.tick(180), [('reminder', 'r1')])
        self.assertEqual(self.tick(239), [])
        self.assertEqual(self.tick(240), [('unhandled', 'r1')])
        self.assertTrue(self.watch.done)

    def test_three_parallel_reviews_have_independent_timers(self):
        requests = self.state['pending']
        requests['r2'] = {'acked': True, 'deadline': 600}
        requests['r3'] = {'acked': False, 'deadline': 150}
        self.assertEqual(self.tick(120), [('no-ack', 'r1')])
        requests['r1'].update(acked=True, deadline=725)
        del requests['r3']
        self.assertEqual(self.tick(300), [])
        self.assertEqual(self.tick(599), [])
        self.assertEqual(self.tick(600), [('no-progress', 'r2')])
        requests['r2']['deadline'] = 1200
        self.assertEqual(self.tick(720), [])
        self.assertEqual(self.tick(725), [('no-progress', 'r1')])

    def test_renewal_uses_original_deadline_and_stale_watch_exits(self):
        self.state['pending']['r1'].update(acked=True, deadline=1750)
        self.assertEqual(self.tick(1739), [])
        self.assertEqual(self.tick(1740), [('renew', None)])
        self.assertEqual(self.tick(1741), [])
        self.state['monitor_generation'] = 4
        self.assertEqual(self.tick(1745), [])
        self.assertTrue(self.watch.done)
        self.watch = monitor.Watch(4, 'boot', 1745, 1800)
        self.assertEqual(self.tick(1750), [('no-progress', 'r1')])

    def test_stop_deadline_supersedes_stale_request_timer(self):
        request = self.state['pending']['r1']
        request.update(frozen='unknown exit', stop_deadline=170)
        self.assertEqual(self.tick(169), [])
        self.assertEqual(self.tick(170), [('exit-unverified', 'r1')])
        request['exit'] = {'terminal': 'stopped'}
        self.assertEqual(self.tick(230), [])

    def test_approval_and_cancel_are_not_failures(self):
        for phase in ['cancelled', 'closed', 'approval', 'summary']:
            with self.subTest(phase=phase):
                self.setUp()
                self.state['phase'] = phase
                self.assertEqual(self.tick(900), [])
                self.assertTrue(self.watch.done)

    def test_clock_and_state_faults_are_not_success(self):
        self.tick(20)
        with self.assertRaises(ValueError):
            self.tick(19)
        self.state['boot_id'] = 'reboot'
        with self.assertRaises(ValueError):
            self.tick(30)
        self.state['boot_id'] = 'boot'
        for value in [None, True, float('nan'), float('inf'), -1, 'secret']:
            self.state['pending']['r1']['deadline'] = value
            with self.assertRaises(ValueError):
                self.tick(30)

    def test_supported_versions_and_report_clock(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / '.runtime/state.json'
            path.parent.mkdir()
            for version in (1, 2, 3, True, 2.0):
                state = dict(self.state, task_dir=temp, schema=version)
                checksum = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
                path.write_text(json.dumps(dict(state, checksum=checksum)))
                if type(version) is int and version in (1, 2):
                    self.assertEqual(monitor.load(Path(temp)), state)
                else:
                    with self.assertRaises(ValueError):
                        monitor.load(Path(temp))
            self.state['pending']['r1'].update(acked=True, deadline=900, member_hard_deadline=130)
            self.assertEqual(self.tick(899), [])
            self.assertEqual(self.tick(900), [('no-progress', 'r1')])

    def test_command_rejects_links_and_emits_no_raw_data(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / '.runtime/state.json'
            path.parent.mkdir()
            other = Path(temp) / 'other'
            other.write_text('private test payload')
            path.symlink_to(other)
            with self.assertRaises(ValueError):
                monitor.load(Path(temp))
            for dest in [path, other]:
                if dest == other:
                    path.unlink()
                    path.write_text(other.read_text())
                result = subprocess.run([sys.executable, '-I', '-B', str(SCRIPT), temp, '3'],
                                        capture_output=True, text=True, timeout=5)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn('private', result.stdout + result.stderr)
                self.assertEqual(json.loads(result.stdout)['event'], 'watch-error')


if __name__ == '__main__':
    unittest.main()
