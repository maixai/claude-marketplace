"""Exercise the real file contracts without launching a Claude session."""

import fcntl
import importlib.util
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / 'scripts/teamdev'


def module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / (name + '.py'))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


runtime = module('runtime')
monitor = module('monitor')


class HandoffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.task = root / 'docs/teamdev-01'
        self.workspace = root / 'example'
        self.workspace.mkdir()
        config = patch.dict(os.environ, CLAUDE_PLUGIN_DATA=str(root / 'plugin data'))
        config.start()
        self.addCleanup(config.stop)
        self.state = {'revision': 0}
        self.apply('init', workspace=str(self.workspace))
        for phase in ('design', 'review', 'approval', 'plan', 'baseline'):
            self.apply('phase', phase=phase, evidence='fixture only', approval='fixture only')
        self.apply('monitor-start')
        boot, now = runtime.clock()
        self.watch = monitor.Watch(self.state['monitor_generation'], boot, now, 1800)
        self.assertEqual(self.events(), [])
        self.apply('monitor-ready', monitor_generation=self.watch.generation,
                   duration=1800, task_id='watch', timer_id='timer')
        self.identity = dict(role=runtime.RUNNER, agent_id='runner-1', generation=1, input_id='baseline-v1')
        self.start('ready', 'prepare')
        runtime.observe(dict(hook_event_name='SubagentStart', session_id='session',
                             agent_id='runner-1', agent_type=runtime.RUNNER))
        self.apply('bind', **self.identity, request_id='prepare', evidence='ready')

    def apply(self, action, **fields):
        self.state = runtime.apply(dict(action=action, session_id='session', task_dir=str(self.task),
                                        expected_revision=self.state['revision'], **fields))

    def events(self):
        return self.watch.check(monitor.load(self.task), time.monotonic())

    def start(self, mode, rid, code=None):
        self.apply('request', mode=mode, request_id=rid, step=rid, role=runtime.RUNNER,
                   input_id='baseline-v1', files=[])
        if code:
            self.apply('authorize-command', request_id=rid, stop_method='cancel', command=dict(
                id='unit', argv=[sys.executable, '-I', '-B', '-c', code], cwd=str(self.workspace), timeout=10))
        self.apply('dispatched', request_id=rid)
        self.apply('launched', request_id=rid, task_id='host-' + rid)

    def command(self):
        return [sys.executable, '-I', '-B', str(ROOT / 'runner.py'), 'run', str(self.task), 'execute', '1', 'unit']

    def test_monitor_emits_ready_before_exit_and_rejects_damaged_state(self):
        args = [sys.executable, '-I', '-B', str(ROOT / 'monitor.py'), str(self.task), str(self.watch.generation)]
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as watcher:
            try:
                self.assertTrue(select.select([watcher.stdout], [], [], 3)[0])
                self.assertEqual(json.loads(watcher.stdout.readline()), self.watch.event('ready'))
                self.assertIsNone(watcher.poll())
            finally:
                watcher.terminate()
                watcher.communicate(timeout=3)
        state = self.task / '.runtime/state.json'
        tampered = json.loads(state.read_text())
        tampered['pending'] = {'forged': {'acked': True, 'deadline': 1}}
        state.write_text(json.dumps(tampered))
        proc = subprocess.run(args, capture_output=True, timeout=3)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout), self.watch.event('watch-error'))

    def test_registered_command_to_verified_handoff(self):
        self.start('work', 'execute', 'print(6 * 7)')
        refused = subprocess.run(self.command(), capture_output=True, timeout=5)
        self.assertEqual(refused.returncode, 2)
        self.assertFalse((self.task / 'verification/execute/unit.json').exists())
        self.apply('ack', request_id='execute', **self.identity, evidence='runner ack')
        self.assertEqual(self.events(), [])
        result = subprocess.run(self.command(), capture_output=True, text=True, timeout=5, check=True)
        self.assertEqual(result.stdout.splitlines()[0], '42')
        self.apply('finish', **self.identity, request_id='execute', outcome='complete', evidence='observed 42',
                   task_id='host-execute', terminal='completed', side_effects='none', command_id='unit',
                   command_exit='zero', no_writers='verified')
        self.assertEqual(self.state['history']['execute']['exit']['receipt_sha256'],
                         runtime.digest(json.loads((self.task / 'verification/execute/unit.json').read_text())))
        self.assertEqual(self.state['pending'], {})
        self.assertEqual(self.events(), [])
        self.assertNotEqual(subprocess.run(self.command(), capture_output=True, timeout=5).returncode, 0)

    def test_unreleased_gate_can_be_reconciled_without_replaying_the_command(self):
        self.start('work', 'execute', "open('unexpected', 'x').close()")
        self.apply('ack', request_id='execute', **self.identity, evidence='runner ack')
        fd = os.open(self.state['data_root'], os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            result = subprocess.run(self.command(), capture_output=True, timeout=5)
        finally:
            os.close(fd)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse((self.workspace / 'unexpected').exists())
        self.assertEqual(json.loads(result.stdout)['status'], 'revoked')
        self.apply('freeze', request_id='execute', evidence='launch blocked by writer')
        self.apply('exit', request_id='execute', task_id='host-execute', terminal='stopped',
                   side_effects='no marker', command_id='unit', command_exit='revoked', no_writers='verified')
        self.apply('restore', request_id='execute', not_cancelled=True, evidence='no launch')
        self.assertEqual(self.state['history']['execute']['outcome'], 'restore')
        self.assertFalse((self.workspace / 'unexpected').exists())

    def test_frozen_execution_cannot_reopen_before_exit_proof(self):
        self.start('work', 'execute', 'import time; time.sleep(15)')
        self.apply('ack', request_id='execute', **self.identity, evidence='runner ack')
        path = self.task / 'verification/execute/unit.json'
        with subprocess.Popen(self.command(), stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            until = time.monotonic() + 4
            while time.monotonic() < until:
                if path.exists() and json.loads(path.read_text())['status'] == 'running':
                    break
                time.sleep(.02)
            else:
                self.fail('runner did not publish a running receipt')
            self.apply('checkpoint', request_id='execute', **self.identity, evidence='running', seconds=2)
            self.apply('freeze', request_id='execute', evidence='test cancellation')
            with self.assertRaises(runtime.Invalid):
                self.apply('restore', request_id='execute', not_cancelled=True, evidence='unconfirmed')
            _, stderr = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 1, stderr)
        self.assertEqual(json.loads(path.read_text())['status'], 'revoked')
        self.apply('exit', request_id='execute', task_id='host-execute', terminal='stopped',
                   side_effects='none', command_id='unit', command_exit='revoked', no_writers='verified')
        self.assertEqual(self.events(), [])
        self.apply('restore', request_id='execute', not_cancelled=True, evidence='verified')
        self.assertEqual(self.state['pending'], {})


if __name__ == '__main__':
    unittest.main()
