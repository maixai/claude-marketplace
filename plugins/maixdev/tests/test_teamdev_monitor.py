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

    def v3(self):
        self.state.update(schema=3, progress={'version': 1}, monitor_candidate=None, monitor_hold=None,
                          monitor=dict(ready=True, generation=3, started=0, ready_deadline=30, expires=1000))
        request = self.state['pending']['r1']
        request.update(deadline_epoch=2, alert_level=0)
        return request

    def handover(self, generation, now):
        candidate = dict(ready=False, generation=generation, started=now, ready_deadline=now + 30)
        self.state['monitor_candidate'] = candidate
        incoming = monitor.Watch(generation, 'boot', now, 1800)
        self.assertEqual(incoming.check(self.state, now), [])
        self.assertFalse(incoming.done)
        self.state.update(monitor=dict(candidate, ready=True, expires=now + 1200),
                          monitor_generation=generation, monitor_candidate=None)
        self.assertEqual(self.tick(now), [])
        self.assertTrue(self.watch.done)
        self.watch = incoming

    def test_alert_epoch_survives_two_handovers(self):
        request = self.v3()
        initial, = self.watch.check(self.state, 120)
        self.assertEqual(initial['event_id'], 'r1:2:no-ack:1')
        self.assertEqual(self.watch.check(self.state, 121), [initial])
        request['alert_level'] = 1
        self.handover(4, 165)
        self.assertEqual(self.tick(179), [])
        reminder, = self.watch.check(self.state, 180)
        self.assertEqual((reminder['event_id'], reminder['level']), ('r1:2:no-ack:2', 2))
        request['alert_level'] = 2
        self.handover(5, 210)
        self.assertEqual(self.tick(239), [])
        terminal, = self.watch.check(self.state, 240)
        self.assertEqual((terminal['event_id'], terminal['event']), ('r1:2:no-ack:3', 'unhandled'))
        self.assertTrue(self.watch.done)

    def test_delayed_poll_skips_lower_levels_and_retries_across_generations(self):
        request = self.v3()
        first, = self.watch.check(self.state, 185)
        self.assertEqual(first['level'], 2)
        self.handover(4, 190)
        retry, = self.watch.check(self.state, 191)
        self.assertEqual(retry['event_id'], first['event_id'])
        request.update(frozen='revoked', stop_deadline=195, deadline_epoch=3, alert_level=0)
        event, = self.watch.check(self.state, 195)
        self.assertEqual(event['event_id'], 'r1:3:exit-unverified:1')
        request.update(alert_level=True)
        with self.assertRaises(ValueError):
            self.tick(196)

    def test_expired_candidate_and_expired_active_never_emit_business_alerts(self):
        self.v3()
        self.state['monitor_candidate'] = dict(ready=False, generation=4, started=110, ready_deadline=140)
        candidate = monitor.Watch(4, 'boot', 111, 1800)
        self.assertEqual(candidate.check(self.state, 120), [])
        with self.assertRaises(ValueError):
            candidate.check(self.state, 140)
        self.assertEqual(self.tick(140), [('no-ack', 'r1')])
        self.assertEqual(self.tick(1000), [('expired', None)])
        self.assertTrue(self.watch.done)

    def test_v3_loader_requires_v3_control_fields(self):
        self.v3()
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / '.runtime/state.json'
            path.parent.mkdir()
            for version in (3, 2, 1, 3.0):
                state = dict(self.state, task_dir=temp, schema=version)
                checksum = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
                path.write_text(json.dumps(dict(state, checksum=checksum)))
                if type(version) is int and version == 3:
                    self.assertEqual(monitor.load(Path(temp)), state)
                else:
                    with self.assertRaises(ValueError):
                        monitor.load(Path(temp))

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
