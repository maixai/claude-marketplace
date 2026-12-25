"""Exercise the real file contracts without launching a Claude session."""

import fcntl
import hashlib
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


def module(name, root=ROOT):
    spec = importlib.util.spec_from_file_location(name, root / (name + '.py'))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


runtime = module('runtime')
monitor = module('monitor')


class SendMessageGuideTests(unittest.TestCase):
    """Check the shared prompt contract, not live delivery by Claude Code."""

    def setUp(self):
        skill = ROOT.parents[1] / 'skills/teamdev'
        self.entry = (skill / 'SKILL.md').read_text()
        self.runtime = (skill / 'references/runtime.md').read_text()
        text = (skill / 'references/coordination.md').read_text()
        self.delivery = text.split('## SendMessage 投递核对', 1)[-1].split('\n## ', 1)[0]

    def test_local_message_examples_omit_session_only_options(self):
        self.assertIn('coordination.md#sendmessage-投递核对', self.entry)
        self.assertIn('不传 `notify_when_idle`', self.entry)
        self.assertIn('省略 `notify_when_idle`', self.delivery)
        examples = [json.loads(block.split('\n```', 1)[0])
                    for block in self.delivery.split('```json\n')[1:]]
        self.assertEqual({item['to'] for item in examples}, {'<原角色 ID>', 'main'})
        for item in examples:
            self.assertTrue({'to', 'message'} <= item.keys() <= {'to', 'message', 'summary'})
            self.assertTrue(item['message'].strip())

    def test_failed_delivery_and_old_completion_cannot_advance_a_round(self):
        self.assertIn('coordination.md#sendmessage-投递核对', self.runtime)
        self.assertRegex(self.delivery, r'tool_error=false.*success=false.*未投递')
        self.assertRegex(self.delivery, r'投递不明.*不得重发')
        self.assertRegex(self.delivery, r'success=true.*resumedAgentId.*目标')
        self.assertRegex(self.delivery, r'task-id.*tool-use-id.*终态')
        self.assertRegex(self.delivery, r'`main`.*不要求.*resumedAgentId')


class WireContractTests(unittest.TestCase):
    def test_command_digest_uses_the_same_fixed_wire_bytes_in_both_processes(self):
        # Use literal wire bytes rather than the production serializer as the oracle.
        expected = (b'{"argv": ["check", "a b", "\\u00e9"], "capture": {"approval_ref": "plan-1", '
                    b'"format": "build", "limits": {"buffer_bytes": 512, "event_bytes": 256, '
                    b'"output_bytes": 1024}, "mapping": null, "rules": [], "stream": null}, '
                    b'"cwd": "/fixture", "id": "test-1", "kind": "build", "requires": [], "timeout": 2}')
        digest = hashlib.sha256(expected).hexdigest()
        runner = module('runner')
        for encode in (runtime.digest, runner.digest):
            command = json.loads(expected)
            self.assertEqual(encode(command), digest)
            self.assertNotEqual(encode(dict(command, timeout=2.0)), digest)
            self.assertNotEqual(encode(dict(command, argv=command['argv'][::-1])), digest)
            command['capture']['limits']['event_bytes'] += 1
            self.assertNotEqual(encode(command), digest)


class MonitorHandoffTests(unittest.TestCase):
    def setUp(self):
        self.request = dict(acked=True, deadline=100, deadline_epoch=3, alert_level=0, dispatched=1)
        self.state = dict(schema=3, phase='verify', boot_id='boot', updated=1, pending={'r1': self.request},
                          monitor_generation=1, monitor_serial=1, monitor_hold=None, monitor_candidate=None,
                          monitor_failures=0, retiring=[], events=[], monitor=dict(
                              generation=1, started=1, ready_deadline=31, ready=True, ready_at=2,
                              expires=1000, task_id='watch1', timer_id='timer1'))
        self.watch = monitor.Watch(1, 'boot', 2, 1800)

    def apply(self, action, now, **fields):
        runtime.monitor_v3(self.state, dict(action=action, **fields), now)

    def alert(self, now, level):
        event, = self.watch.check(self.state, now)
        self.assertEqual(event['level'], level)
        msg = {key: event[key] for key in ('request_id', 'monitor_generation', 'deadline_epoch', 'reason', 'level')}
        msg['evidence'] = event['event_id']
        self.apply('monitor-alert', now, **msg)
        with self.assertRaises(runtime.Invalid):
            self.apply('monitor-alert', now, **msg)
        self.assertEqual(self.request['alert_level'], level)

    def handover(self, now, generation):
        self.apply('monitor-start', now, overlap_evidence='isolated fixture')
        incoming = monitor.Watch(generation, 'boot', now, 1800)
        self.assertEqual(incoming.check(self.state, now), [])
        previous = self.state['monitor']
        self.apply('monitor-ready', now + 1, monitor_generation=generation, duration=1800,
                   task_id=f'watch{generation}', timer_id=f'timer{generation}')
        self.assertEqual(self.watch.check(self.state, now + 2), [])
        self.assertTrue(self.watch.done)
        self.apply('monitor-exited', now + 2, monitor_generation=previous['generation'], evidence='exited',
                   task_id=previous['task_id'], timer_id=previous['timer_id'])
        self.watch = incoming

    def test_monitor_consumer_acts_once_per_due_level_across_handover(self):
        self.alert(100, 1)
        self.handover(145, 2)
        with self.assertRaises(runtime.Invalid):
            self.apply('monitor-alert', 160, monitor_generation=1, request_id='r1', deadline_epoch=3,
                       reason='no-progress', level=2, evidence='late')
        self.alert(160, 2)
        self.handover(190, 3)
        self.alert(220, 3)
        alerts = [e['level'] for e in self.state['events'] if e.get('action') == 'monitor-alert']
        self.assertEqual(alerts, [1, 2, 3])
        self.assertEqual(self.request['deadline'], 100)

    def test_late_candidate_does_not_replace_active_monitor(self):
        self.apply('monitor-start', 102, overlap_evidence='isolated fixture')
        with self.assertRaises(runtime.Invalid):
            self.apply('monitor-ready', 132, monitor_generation=2, duration=1800,
                       task_id='watch2', timer_id='timer2')
        self.apply('monitor-failed', 133, monitor_generation=2, evidence='timeout')
        self.assertEqual(self.state['monitor_generation'], 1)
        self.assertEqual(self.state['monitor_failures'], 1)
        self.alert(160, 2)


class HandoffFixture(unittest.TestCase):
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
        self.prepare()
        for phase in ('design', 'review', 'approval', 'plan'):
            self.apply('phase', phase=phase, evidence='fixture only', approval='fixture only')
        if self.state['schema'] == 2:
            tasks = self.task / 'tasks.md'
            tasks.write_text('<!-- teamdev-progress: 0 -->\n## U01 Stock\n<!-- depends: - -->\n'
                             '- [ ] U01-T1 Red\n- [ ] U01-T2 Implement\n- [ ] U01-T3 Verify\n'
                             '## 最终验收\n- [ ] F01 Suite\n- [ ] F02 AC\n- [ ] F03 Review\n- [ ] F04 Handoff\n')
            self.baseline['tasks_sha256'] = hashlib.sha256(tasks.read_bytes()).hexdigest()
        self.apply('phase', phase='baseline', evidence='fixture only', **self.baseline)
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


class HandoffTests(HandoffFixture):
    def prepare(self):
        # Seed an existing owner and all three indexes without exposing a downgrade switch.
        original = runtime.initial

        def legacy(*args):
            state = dict(original(*args), schema=1)
            state.pop('progress')
            return state

        with patch.object(runtime, 'initial', legacy):
            self.apply('init', workspace=str(self.workspace))
        self.baseline = {}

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


class BatchFixture(HandoffFixture):
    """Use the actual state, hook, monitor, runner and result files in a single task."""

    def prepare(self):
        self.apply('init', workspace=str(self.workspace))
        self.assertEqual(self.state['schema'], 2)
        self.source = self.workspace / 'stock'
        self.source.write_text('available = 0\n')
        self.case = self.workspace / 'check.unusual'
        self.case.write_text('''import json, sys, time
from pathlib import Path

if '--wait' in sys.argv:
    Path('started').touch()
    while not Path('release').exists():
        time.sleep(.01)

def event(action, **fields):
    print(json.dumps(dict(group='orders', state=action, **fields)))

event('open')
event('open', name='stock')
expected = int(sys.argv[1])
actual = int(Path('stock').read_text().split()[-1])
if expected != actual:
    event('note', name='stock', message='check:1 stock mismatch: 0 != 1')
result = 'ok' if expected == actual else 'bad'
event(result, name='stock')
event(result)
sys.exit(int(expected != actual))
''')
        self.baseline = dict(plan=self.plan('baseline'))

    def plan(self, phase):
        return dict(input_id=phase + '-v1', files=[str(self.case), str(self.source)],
                    dirs=[str(self.workspace)], conditions='offline', checks=[
                        dict(id='inventory', command='cases', kind='test',
                             cases=[dict(suite='orders', test='stock', attempts=1)]),
                        dict(id='syntax', command='compile', kind='build', cases=[])])

    def commands(self, phase):
        mapping = dict(event_key='state', suite_key='group', case_key='name', attempt_key=None,
                       detail_key='message', events=[
                           dict(value=value, level=level, event=event) for value, level, event in (
                               ('open', 'either', 'begin'), ('ok', 'either', 'pass'),
                               ('bad', 'either', 'fail'), ('note', 'case', 'detail'))])
        rule = dict(stream='stdout', check_id='inventory', test_id='stock', event='detail',
                    match='contains', token='stock mismatch: 0 != 1', source='check:1', code='STOCK_LOW')
        common = dict(approval_ref='fixture-only', limits=dict(event_bytes=4096, output_bytes=65536,
                                                             buffer_bytes=65536))
        test = dict(common, format='json-lines', stream='stdout', mapping=mapping, rules=[rule])
        build = dict(common, format='build', stream=None, mapping=None, rules=[])
        base = dict(cwd=str(self.workspace), timeout=5, requires=[])
        python = [sys.executable, '-I', '-B']
        expected = '0' if phase == 'baseline' else '1'
        return [dict(base, id='cases', kind='test', capture=test, argv=python + [str(self.case), expected]),
                dict(base, id='compile', kind='build', capture=build, argv=python + [
                    '-c', "compile(open('stock').read(), 'stock', 'exec')"])]

    def dispatch(self, phase, commands=None, **authorization):
        rid = phase + '-1'
        self.identity['input_id'] = phase + '-v1'
        self.folder = self.task / 'verification' / rid
        self.report = self.folder / (phase + '.md')
        self.apply('request', mode='work', request_id=rid, step=rid, role=runtime.RUNNER,
                   input_id=self.identity['input_id'], files=[str(self.report)])
        self.apply('authorize-batch', request_id=rid, checks=[c['id'] for c in self.state['plan']['checks']],
                   commands=commands or self.commands(phase), batch_budget=20, host_timeout=120,
                   stop_method='cancel-batch', effects_ref='temporary workspace', **authorization)
        self.apply('dispatched', request_id=rid)
        self.apply('launched', request_id=rid, task_id='host-' + rid)
        self.batch_hash = self.state['pending'][rid]['batch_sha256']
        self.apply('ack', request_id=rid, **self.identity, evidence='runner ack', batch_sha256=self.batch_hash)
        return [sys.executable, '-I', '-B', str(ROOT / 'runner.py'), 'run-batch',
                str(self.task), rid, '1', self.batch_hash]

    def execute(self, phase):
        rid = phase + '-1'
        args = self.dispatch(phase)
        result = subprocess.run(args, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, int(phase == 'red'), result.stderr)
        self.assertEqual(self.events(), [])
        batch = json.loads((self.folder / '.batch.json').read_bytes())
        self.assertEqual(batch['status'], 'finished')
        self.assertEqual([m['id'] for m in batch['members']], ['cases', 'compile'])
        for member in batch['members']:
            raw = (self.folder / (member['id'] + '.json')).read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), member['receipt_sha256'])
            receipt = json.loads(raw)
            self.assertTrue(receipt['group_empty'])
            events = (self.folder / (member['id'] + '.results.jsonl')).read_bytes()
            self.assertEqual(hashlib.sha256(events).hexdigest(), receipt['result_sha256'])
            if member['id'] == 'cases':
                self.assertEqual(receipt['exit_code'], int(phase == 'red'))
                self.assertEqual(b'STOCK_LOW' in events, phase == 'red')
                self.assertNotIn(b'stock mismatch:', events)
            else:
                self.assertEqual(receipt['exit_code'], 0)
        return self.finish(rid, 'Evidence: inventory and syntax\n')

    def finish(self, rid, evidence):
        event = dict(hook_event_name='PreToolUse', session_id='session', agent_id='runner-1',
                     agent_type=runtime.RUNNER, tool_name='Write', tool_input=dict(file_path=str(self.report)))
        self.assertIsNone(runtime.edit(event))
        self.report.write_text(evidence)
        report_sha = hashlib.sha256(self.report.read_bytes()).hexdigest()
        self.apply('finish', **self.identity, request_id=rid, outcome='complete', evidence='files verified',
                   task_id='host-' + rid, terminal='completed', side_effects='none', no_writers='verified',
                   command_exit='both process groups reaped',
                   batch_sha256=self.batch_hash, report_sha256=report_sha)
        self.assertEqual(list(self.folder.glob('*.md')), [self.report])
        self.assertFalse(self.state['pending'])
        return [dict(request_id=rid, report_sha256=report_sha,
                     check_ids=[item['id'] for item in self.state['plan']['checks']],
                     decision_ref='verified against fixture')]


class BatchHandoffTests(BatchFixture):
    def test_four_stages_collect_once_per_snapshot(self):
        refs = self.execute('baseline')
        self.apply('phase', phase='test', evidence='before', unit='U01', batch_refs=refs)
        self.apply('protect', files=[str(self.case)])
        self.apply('phase', phase='red', evidence='test first', plan=self.plan('red'))
        refs = self.execute('red')
        self.apply('task-complete', item='U01-T1', decision='pass', evidence='stock mismatch', batch_refs=refs)
        self.apply('phase', phase='develop', evidence='expected stock mismatch', batch_refs=refs)
        dev = dict(role=runtime.DEV, input_id='stock', generation=1, agent_id='developer', evidence='checked')
        for mode, rid in [('ready', 'dev-ready'), ('work', 'dev-work')]:
            self.apply('request', mode=mode, request_id=rid, role=runtime.DEV, step='stock', input_id='stock',
                       files=[] if mode == 'ready' else [str(self.source)])
            self.apply('dispatched', request_id=rid)
            self.apply('launched', request_id=rid, task_id='host-' + rid)
            if mode == 'ready':
                runtime.observe(dict(hook_event_name='SubagentStart', session_id='session',
                                     agent_id='developer', agent_type=runtime.DEV))
                self.apply('bind', request_id=rid, **dev)
            else:
                self.apply('ack', request_id=rid, **dev)
        self.source.write_text('available = 1\n')
        self.apply('finish', request_id='dev-work', task_id='host-dev-work', outcome='complete',
                   terminal='completed', side_effects='stock only', **dev)
        self.apply('task-complete', item='U01-T2', decision='pass', evidence='stock updated', request_id='dev-work')
        self.apply('phase', phase='verify', evidence='implementation', plan=self.plan('verify'))
        refs = self.execute('verify')
        self.apply('task-complete', item='U01-T3', decision='pass', evidence='verified', batch_refs=refs)
        self.apply('phase', phase='final', evidence='verified', plan=self.plan('final'), batch_refs=refs)
        self.assertIsNone(self.state['unit'])
        refs = self.execute('final')
        self.apply('task-complete', item='F01', decision='pass', evidence='full suite', batch_refs=refs)
        self.apply('task-complete', item='F02', decision='pass', evidence='stock reconciled')
        self.apply('monitor-stop', monitor_generation=self.watch.generation, evidence='done')
        self.apply('task-complete', item='F03', decision='pass', evidence='no review', user_ref='fixture decision')
        self.apply('phase', phase='summary', evidence='full suite', batch_refs=refs)
        self.assertEqual(set(self.state['history']), {'prepare', 'baseline-1', 'red-1', 'verify-1', 'final-1',
                                                      'dev-ready', 'dev-work'})
        summary = self.task / 'summary.md'
        summary.write_text('Stock verified.\n')
        self.apply('task-complete', item='F04', decision='pass', evidence='handoff checked',
                   summary_sha256=hashlib.sha256(summary.read_bytes()).hexdigest())
        self.apply('close')

    def test_monitor_handoff_between_members_does_not_revoke_execution(self):
        # Hold the first command until the previous monitor has stopped. The next
        # command must start even though the replacement is not yet ready.
        commands = self.commands('baseline')
        commands[0]['argv'].append('--wait')
        commands[1]['argv'][-1] += "; open('second', 'x').close()"
        args = self.dispatch('baseline', commands)
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                until = time.monotonic() + 4
                while not (self.workspace / 'started').exists():
                    self.assertIsNone(proc.poll())
                    self.assertLess(time.monotonic(), until)
                    time.sleep(.01)
                self.apply('monitor-stop', monitor_generation=self.watch.generation, evidence='renew')
                self.apply('monitor-start')
                self.assertFalse(self.state['monitor']['ready'])
            finally:
                (self.workspace / 'release').touch()
                _, err = proc.communicate(timeout=8)
            self.assertEqual(proc.returncode, 0, err)
        self.assertTrue((self.workspace / 'second').is_file())
        self.apply('monitor-ready', monitor_generation=self.state['monitor_generation'],
                   duration=1800, task_id='renewed', timer_id='timer2')
        batch = json.loads((self.folder / '.batch.json').read_bytes())
        self.assertEqual(batch['status'], 'finished')
        self.apply('progress', request_id='baseline-1', **self.identity,
                   batch_sha256=self.batch_hash, evidence='two command receipts')
        self.assertLessEqual(self.state['pending']['baseline-1']['deadline'], batch['finished_at'] + 600)

    def test_skipped_dependency_can_be_reconciled_but_not_counted_as_complete(self):
        commands = self.commands('baseline')
        commands[0]['argv'][-1] = '1'
        commands[1]['requires'] = ['cases']
        result = subprocess.run(self.dispatch('baseline', commands), capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 2, result.stderr)
        batch = json.loads((self.folder / '.batch.json').read_bytes())
        self.assertEqual(batch['members'][1]['status'], 'not_run')
        self.assertFalse((self.folder / 'compile.json').exists())
        self.check_blocked(['inventory'], 'dependency')

    def test_failed_result_publish_still_allows_blocked_handoff(self):
        args = self.dispatch('baseline')
        inject = '''import os, runpy, sys
sys.argv.pop(0)
sync = os.fsync
def fault(fd):
    if '/.cases.results.jsonl-' in os.readlink(f'/proc/self/fd/{fd}'):
        raise OSError('controlled result failure')
    sync(fd)
os.fsync = fault
runpy.run_path(sys.argv[0], run_name='__main__')
'''
        run = subprocess.run([*args[:3], '-c', inject, *args[3:]], capture_output=True, timeout=10)
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertEqual({f.name for f in self.folder.iterdir()}, {'.batch.json', 'cases.json'})
        self.check_blocked([], 'result publication failed')

    def check_blocked(self, usable, reason):
        self.report.write_text(reason + '\n')
        proof = dict(self.identity, request_id='baseline-1', task_id='host-baseline-1',
                     batch_sha256=self.batch_hash, terminal='stopped', command_exit='one reaped',
                     side_effects='none', no_writers='verified', evidence=reason,
                     report_sha256=hashlib.sha256(self.report.read_bytes()).hexdigest())
        with self.assertRaises(runtime.Invalid):
            self.apply('finish', outcome='complete', **proof)
        self.apply('finish', outcome='blocked', **proof)
        self.assertEqual(self.state['history']['baseline-1']['exit']['usable'], usable)

    def test_modified_evidence_cannot_advance(self):
        refs = self.execute('baseline')
        with (self.folder / 'cases.results.jsonl').open('ab') as stream:
            stream.write(b'\n')
        with self.assertRaises(runtime.Invalid):
            self.apply('phase', phase='test', unit='U01', evidence='tampered', batch_refs=refs)


@unittest.skipUnless(Path('/usr/bin/ruby').is_file(), 'local Ruby fixture unavailable')
class MixedProjectTests(BatchFixture):
    def prepare(self):
        # Reuse the real assertion/crash fixtures, but pass through both CLIs'
        # file contracts instead of feeding test output directly to Collector.
        self.apply('init', workspace=str(self.workspace))
        fixtures = module('test_teamdev_results', Path(__file__).resolve().parent)
        files, directories, checks = [], [], []
        self.members = []
        for cid, source, prefix, fmt in (
                ('first', fixtures.PYTHON_CASES, [sys.executable, '-I', '-B'], 'json-lines'),
                ('second', fixtures.RUBY_CASES, ['/usr/bin/ruby'], 'text-lines')):
            folder = self.workspace / cid
            folder.mkdir()
            entry = folder / 'check.unknown'
            entry.write_text(source)
            directories.append(str(folder))
            files.append(str(entry))
            checks.append(dict(id=cid, command=cid, kind='test', cases=[
                dict(suite='s', test=name, attempts=1) for name in ('control', 'diff', 'crash')]))
            rules = [fixtures.rule('expected 4', 'detail', name, match='contains', source='price:',
                                   code='PRICE', name=cid) for name in ('diff', 'crash')]
            if fmt == 'text-lines':
                rules.extend(fixtures.rule(f"{event} {name or 'suite'}", event, name, name=cid)
                             for name in (None, 'control', 'diff', 'crash') for event in ('begin', 'pass', 'fail'))
            cmd = fixtures.command(fmt, rules)
            cmd.update(id=cid, cwd=str(folder), argv=prefix + [str(entry), 'op'])
            self.members.append(cmd)
        self.baseline = dict(plan=dict(input_id='baseline-v1', files=files, dirs=directories,
                                       conditions='two offline components', checks=checks))

    def test_one_request_handles_both_project_languages_and_distinguishes_failures(self):
        args = self.dispatch('baseline', self.members)
        with patch.dict(os.environ, {'HOME': str(self.workspace), 'PATH': '/usr/bin:/bin'}, clear=True):
            result = subprocess.run(args, capture_output=True, timeout=12)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)['nonzero'], 2)
        for member in self.members:
            raw = (self.folder / (member['id'] + '.results.jsonl')).read_bytes()
            self.assertNotIn(b'SENTINEL', raw + result.stdout + result.stderr)
            rows = [json.loads(line) for line in raw.splitlines()]
            self.assertEqual([r['test'] for r in rows if r.get('code') == 'PRICE'], ['diff'])
            self.assertEqual([r['test'] for r in rows if r.get('test') and r['event'] == 'pass'], ['control'])
            self.assertEqual([r['test'] for r in rows if r['event'] == 'fail' and
                              r.get('code') == 'unclassified'], ['crash'])
        refs = self.finish('baseline-1', 'Both components: control passed; PRICE failed; crash unclassified.\n')
        self.assertEqual(refs[0]['check_ids'], ['first', 'second'])
        self.assertEqual(self.state['phase'], 'baseline')


class NativeOutputTests(BatchFixture):
    def prepare(self):
        self.apply('init', workspace=str(self.workspace))
        self.case = self.workspace / 'inventory.checks'
        self.case.write_text('''import json, sys, unittest
from pathlib import Path

Path('once').touch(exist_ok=False)
for group in ('stock', 'paid', 'orders'):
    methods = {f'test_{group}_{i:03}': lambda self, n=i: self.assertGreaterEqual(n, 0) for i in range(150)}
    globals()[group] = type(group, (unittest.TestCase,), methods)
if '--matrix' not in sys.argv:
    unittest.main(verbosity=2)

def event(state, **fields):
    print(json.dumps(dict(group='inventory', state=state, **fields)))

event('open')
for group in ('stock', 'paid', 'orders'):
    for i in range(150):
        name = f'test_{group}_{i:03}'
        event('open', name=name)
        if i:
            event('note', name=name, message='check:1 mismatch SENTINEL')
        event('bad' if i else 'ok', name=name)
event('bad')
sys.exit(1)
''')
        checks = []
        rules = []
        for group in ('stock', 'paid', 'orders'):
            cases = []
            for i in range(150):
                name = f'test_{group}_{i:03}'
                cases.append(dict(suite='inventory', test=name, attempts=1))
                rules.append(dict(stream='stderr', check_id=group, test_id=name, match='exact', event='pass',
                                  token=f'{name} (__main__.{group}.{name}) ... ok', code='OK', source=None))
            checks.append(dict(id=group, command='cases', kind='test', cases=cases))
        rules.append(dict(stream='stderr', check_id='orders', test_id=None, match='exact',
                          event='pass', token='OK', code='DONE', source=None))
        self.rules = rules
        self.baseline = dict(plan=dict(input_id='baseline-v1', files=[str(self.case)],
                                       dirs=[str(self.workspace)], conditions='offline', checks=checks))

    def test_one_large_nonzero_run_preserves_each_difference_and_control(self):
        cmd = self.commands('baseline')[0]
        cmd['argv'][-1] = '--matrix'
        cmd['capture']['limits']['output_bytes'] = 1048576
        cmd['capture']['rules'] = [dict(r, stream='stdout', event='detail', source='check:1',
                                        token='mismatch', match='contains', code='DIFF')
                                   for r in self.rules if r['test_id']]
        args = self.dispatch('baseline', [cmd])
        run = subprocess.run(args, capture_output=True, timeout=15)
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertLess(len(run.stdout) + len(run.stderr), 4096)
        results = (self.folder / 'cases.results.jsonl').read_bytes()
        self.assertNotIn(b'SENTINEL', results + run.stdout + run.stderr)
        rows = [json.loads(line) for line in results.splitlines()]
        diff = [r['test_id'] for r in self.rules if r['test_id'] and not r['test_id'].endswith('_000')]
        self.assertCountEqual([r['test'] for r in rows if r.get('code') == 'DIFF'], diff)
        self.assertCountEqual([r['test'] for r in rows if r.get('test') and r['event'] == 'fail'], diff)
        self.assertCountEqual([r['test'] for r in rows if r['event'] == 'pass'],
                              ['test_stock_000', 'test_paid_000', 'test_orders_000'])
        page = [*args[:4], 'results', *args[5:], 'cases', str(len(rows) - 3), '3']
        last = subprocess.run(page, capture_output=True, timeout=5, check=True)
        self.assertEqual(json.loads(last.stdout)['records'], rows[-3:])
        self.assertIsNone(json.loads(last.stdout)['next_offset'])
        self.assertEqual((self.folder / 'cases.results.jsonl').read_bytes(), results)

    def test_one_native_command_collects_the_whole_matrix_without_replaying(self):
        capture = dict(format='text-lines', stream='stderr', mapping=None, approval_ref='offline',
                       limits=dict(event_bytes=4096, output_bytes=1048576, buffer_bytes=1048576), rules=self.rules)
        cmd = dict(id='cases', kind='test', cwd=str(self.workspace), timeout=10, requires=[], capture=capture,
                   argv=[sys.executable, '-I', '-B', str(self.case)])
        args = self.dispatch('baseline', [cmd])
        run = subprocess.run(args, capture_output=True, timeout=15)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertLess(len(run.stdout) + len(run.stderr), 4096)
        data = (self.folder / 'cases.results.jsonl').read_bytes()
        self.assertGreater(len(data), 20000)
        rows = [json.loads(line) for line in data.splitlines()]
        passed = [r['test'] for r in rows if r.get('test') and r['event'] == 'pass']
        self.assertCountEqual(passed, [r['test_id'] for r in self.rules if r['test_id']])
        self.assertTrue((self.workspace / 'once').exists())
        self.assertEqual(len(json.loads((self.folder / '.batch.json').read_bytes())['members']), 1)


if __name__ == '__main__':
    unittest.main()
