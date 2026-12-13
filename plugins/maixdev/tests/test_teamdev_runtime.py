"""Offline teamdev state and hook tests in disposable, isolated roots."""

import concurrent.futures
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


PLUGIN = Path(__file__).resolve().parents[1]
SCRIPT = PLUGIN / 'scripts/teamdev/runtime.py'


def module(name, script):
    spec = importlib.util.spec_from_file_location(name, script)
    obj = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(obj)
    return obj


rt = module('teamdev_runtime', SCRIPT)
old = module('fastdev_guard', PLUGIN / 'scripts/guard.py')


class Runtime(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / 'data'
        self.task = self.root / 'docs/demo-01'
        self.state = self.task / '.runtime/state.json'
        self.work = self.root / 'work'
        self.work.mkdir()
        self.boot, self.now = 'boot-a', 1000.0
        for mock in [patch.dict(os.environ, CLAUDE_PLUGIN_DATA=str(self.data)),
                     patch.object(rt, 'clock', lambda: (self.boot, self.now))]:
            mock.start()
            self.addCleanup(mock.stop)
        self.s = {'revision': 0}
        self.session = 's1'

    def payload(self, action, **fields):
        return {'action': action, 'session_id': self.session, 'expected_revision': self.s['revision'],
                'task_dir': str(self.task), **fields}

    def call(self, action, **fields):
        self.s = rt.apply(self.payload(action, **fields))
        return self.s

    def refuse(self, action, **fields):
        before = self.state.read_bytes()
        with self.assertRaises((rt.Invalid, KeyError, OSError, json.JSONDecodeError)):
            rt.apply(self.payload(action, **fields))
        self.assertEqual(before, self.state.read_bytes())

    def init(self):
        self.call('init', workspace=str(self.work))

    def stage(self, phase):
        self.call('phase', phase=phase, evidence='verified-doc', approval='approved-v1', unit='U1')

    def monitor(self):
        self.call('monitor-start')
        self.call('monitor-ready', monitor_generation=self.s['monitor_generation'], task_id='mon',
                  timer_id='timer', duration=1800)

    def start(self, phase='design'):
        self.init()
        for name in ('design', 'review', 'approval', 'plan', 'baseline', 'test'):
            self.stage(name)
            if name == phase:
                break
        self.monitor()

    def request(self, role, rid, mode='work', files=()):
        self.call('request', mode=mode, request_id=rid, input_id='v1', step='U1', role=role,
                  evidence='frozen-review', files=list(map(str, files)))
        self.call('dispatched', request_id=rid)
        self.call('launched', request_id=rid, task_id='host-' + rid)
        return dict(role=role, generation=self.s['generations'][role], agent_id=self.s['roles'].get(role),
                    request_id=rid, input_id='v1', evidence='checked', task_id='host-' + rid,
                    terminal='verified-host-result', side_effects='checked-files-and-writers')

    def observe(self, role, agent):
        event = dict(hook_event_name='SubagentStart', session_id=self.session, agent_type=role, agent_id=agent)
        rt.observe(event)
        rt.observe(event)

    def bind(self, role=rt.ARCH, agent='a1'):
        ready = self.request(role, 'startup-' + agent, 'ready')
        self.observe(role, agent)
        ready['agent_id'] = agent
        self.call('bind', **ready)

    def event(self, p, role=rt.ARCH, agent='a1', tool='Write'):
        return dict(hook_event_name='PreToolUse', session_id=self.session, agent_type=role, agent_id=agent,
                    tool_name=tool, cwd=str(self.work), tool_input={'file_path': str(p)})

    def deny(self, *args):
        with self.assertRaises((rt.Invalid, OSError, KeyError)):
            rt.edit(self.event(*args))

    def test_static_sets_no_broad_bypass_and_both_identity_conflicts(self):
        hooks = json.loads((PLUGIN / 'hooks/hooks.json').read_text())['hooks']
        matcher = hooks['SubagentStart'][1]['matcher']
        self.assertEqual(len(rt.ROLES), 9)
        self.assertEqual(rt.ROLES, old.TEAMDEV_TYPES)
        for role in rt.ROLES:
            self.assertRegex(role, matcher)
            self.assertIsNone(old.check_edit(self.event('x', role)))
        for other in ('maixdev:teamdev-fake', 'x' + rt.ARCH, rt.ARCH + '-extra'):
            self.assertIsNone(re.search(matcher, other))
        self.deny('x', 'maixdev:teamdev-fake')
        self.deny('x', 'teamdev-architect')
        self.deny('x')
        self.assertIsNone(rt.edit(self.event('x', None, None)))
        self.assertIsNone(rt.edit(self.event('x', 'maixdev:developer')))
        self.assertFalse(self.data.exists())
        old.observe(dict(hook_event_name='SubagentStart', session_id=self.session, agent_type='maixdev:developer', agent_id='old'))
        with self.assertRaises(old.GuardError):
            old.check_edit(self.event('x', rt.ARCH, 'old'))
        self.observe(rt.ARCH, 'a1')
        self.deny('x', 'maixdev:developer')
        self.deny('x', None)

    def test_cli_failure_is_redacted_and_no_unrelated_override(self):
        for data, deny in [('{private', True), (json.dumps(self.event('private')), True),
                           (json.dumps(self.event('private', None, None)), False)]:
            result = subprocess.run([sys.executable, '-I', '-B', str(SCRIPT), 'hook'], text=True,
                                    input=data, timeout=5, capture_output=True, check=True)
            self.assertNotIn('private', result.stdout + result.stderr)
            if deny:
                self.assertEqual(json.loads(result.stdout)['hookSpecificOutput']['permissionDecision'], 'deny')
            else:
                self.assertEqual(result.stdout, '')
        self.assertFalse(self.data.exists())

    def test_apply_cli_canonical_checksum_and_linux_boot(self):
        command = [sys.executable, '-I', '-B', str(SCRIPT), 'apply']
        payload = self.payload('init', workspace=str(self.work))
        result = subprocess.run(command, input=json.dumps(payload), timeout=5, text=True, capture_output=True, check=True)
        state = json.loads(result.stdout)
        self.assertEqual(state['boot_id'], Path('/proc/sys/kernel/random/boot_id').read_text().strip())
        self.assertEqual(rt.digest(state), json.loads(self.state.read_text())['checksum'])
        self.assertEqual(rt.apply(self.payload('status')), state)
        duplicate = subprocess.run(command, input=json.dumps(payload), timeout=5, text=True, capture_output=True)
        self.assertEqual(duplicate.returncode, 2)
        self.assertEqual(rt.apply(self.payload('status')), state)

    def test_read_only_status_ownership_and_revision_contention(self):
        with self.assertRaises(FileNotFoundError):
            rt.apply(self.payload('status'))
        self.assertFalse(self.task.exists() or self.data.exists())
        self.init()
        status = {'action': 'status', 'task_dir': str(self.task)}
        with patch.object(rt, 'lock', side_effect=AssertionError):
            self.assertEqual(rt.apply(status), self.s)
        for session, workspace in [('s2', self.work), (self.session, self.root)]:
            self.refuse('init', session_id=session, workspace=str(workspace), task_dir=str(self.root / 'other-01'),
                        expected_revision=0)
        self.refuse('phase', phase='develop', evidence='skipped')
        payload = self.payload('phase', phase='design', evidence='approved')
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            attempts = [pool.submit(rt.apply, payload) for _ in range(2)]
        self.assertCountEqual([type(a.exception()) for a in attempts], [type(None), rt.Invalid])
        self.assertEqual(rt.apply(status)['revision'], 2)

    def test_candidate_search_and_stamp_do_not_create_records(self):
        base = self.root / 'docs/maixdev/teamdev'
        query = {'action': 'candidates', 'base_dir': str(base)}
        self.assertEqual(rt.apply(query), {'task_dirs': []})
        self.assertFalse(base.exists() or self.data.exists())
        self.task = base / 'demo-01'
        self.init()
        (base / 'alias').symlink_to(self.task, target_is_directory=True)
        self.assertEqual(rt.apply(query), {'task_dirs': [str(self.task)]})
        p = self.work / 'new.py'
        a = self.payload('stamp', files=[str(p)])
        before = rt.apply(a)
        p.write_text('changed')
        self.assertNotEqual(before['fingerprint'], rt.apply(a)['fingerprint'])
        p.unlink()
        self.assertEqual(before, rt.apply(a))

    def test_crash_before_replace_and_corruption_fail_closed(self):
        self.init()
        target = self.task / 'requirements.md'
        self.call('main-files', files=[str(target)])
        self.assertIsNone(rt.edit(self.event(target, None, None)))
        self.deny(self.work / 'x', None, None)
        for file in ('architecture.md', 'tasks.md', '.runtime/state.md', 'verification/R/results.md'):
            self.refuse('main-files', files=[str(self.task / file)])
        with patch.object(rt.os, 'replace', side_effect=OSError('crash')):
            self.refuse('main-files', files=[])
        self.assertEqual(len(list(self.state.parent.iterdir())), 1)
        self.state.write_text(self.state.read_text().replace('requirements', 'design'))
        self.deny(target, None, None)
        self.refuse('phase', phase='design', evidence='x')

    def test_startup_observation_not_binding_and_approval_guard(self):
        self.start()
        ready = self.request(rt.ARCH, 'ready', 'ready')
        ready['agent_id'] = 'a1'
        self.refuse('bind', **ready)
        self.observe(rt.ARCH, 'a1')
        self.deny(self.task / 'architecture.md')
        self.call('bind', **ready)
        self.refuse('request', mode='work', role=rt.DEV, request_id='r1', step='U1', files=[], input_id='v1')
        self.stage('review')
        self.refuse('phase', phase='approval', evidence='still monitored')
        self.call('monitor-stop', monitor_generation=1, evidence='gate')
        self.stage('approval')
        self.refuse('monitor-start')
        self.refuse('phase', phase='plan', evidence='no user approval')
        self.refuse('request', mode='work', role=rt.ARCH, request_id='r2', step='U1', files=[], input_id='v1')

    def test_deadlines_duplicates_monitor_replacement_boot_and_result_first(self):
        self.start()
        self.bind()
        target = self.task / 'architecture.md'
        msg = self.request(rt.ARCH, 'r1', files=[target])
        self.deny(target)
        due = lambda: self.s['pending']['r1']['deadline']
        self.assertLess(self.now + 119, due())
        self.assertEqual(self.now + 120, due())
        self.now += 119
        self.refuse('ack', **dict(msg, generation=9))
        self.refuse('ack', **dict(msg, input_id='v2'))
        self.call('ack', **msg)
        self.assertIsNone(rt.edit(self.event(target)))
        self.assertLess(self.now + 599, due())
        self.assertEqual(self.now + 600, due())
        self.now += 181
        self.assertIsNone(rt.edit(self.event(target)))
        self.refuse('ack', **msg)
        progress = dict(msg, evidence='new-fact')
        self.call('progress', **progress)
        deadline = due()
        self.now += 10
        self.refuse('progress', **progress)
        self.call('monitor-stop', monitor_generation=1, evidence='renew')
        self.deny(target)
        self.monitor()
        self.assertEqual(deadline, due())
        self.refuse('monitor-failed', monitor_generation=1, evidence='late')
        self.now = deadline
        self.call('grace', **dict(msg, evidence='diagnosis'))
        self.now = due()
        self.refuse('grace', **dict(msg, evidence='another'))
        self.boot = 'boot-b'
        self.deny(target)
        self.refuse('finish', **msg, outcome='complete')
        self.boot = 'boot-a'
        self.call('finish', **msg, outcome='complete')
        another = self.request(rt.ARCH, 'r2')
        self.call('finish', **another, outcome='complete')
        self.refuse('ack', **another)
        self.deny(target)

    def test_no_ready_and_abnormal_monitor_restart_limit(self):
        self.init()
        self.stage('design')
        self.call('request', role=rt.ARCH, request_id='r1', step='U1', input_id='i1', mode='ready')
        for gen in [1, 2]:
            self.call('monitor-start')
            self.refuse('dispatched', request_id='r1')
            self.now += 30
            self.refuse('monitor-ready', monitor_generation=gen, task_id='m', timer_id='timer', duration=1800)
            self.call('monitor-failed', monitor_generation=gen, evidence='timer')
        self.refuse('monitor-start')
        self.call('cancel', evidence='user')
        self.call('close')
        self.refuse('monitor-start')

    def test_three_reviewers_and_single_consult_readonly_until_route_check(self):
        self.start()
        self.bind()
        self.stage('review')
        msgs = []
        for number, (role, area) in enumerate(rt.REVIEWS.items()):
            self.bind(role, 'reviewer' + str(number))
            p = self.task / 'reviews/v1' / (area + '.md')
            msg = self.request(role, 'review' + str(number), files=[p])
            self.call('ack', **msg)
            self.assertIsNone(rt.edit(self.event(p, role, msg['agent_id'])))
            msgs.append(msg)
        self.assertEqual(len(self.s['pending']), 3)
        for msg in msgs:
            self.call('finish', **msg, outcome='complete')
        msg = self.request(role, 'consult', 'consult-readonly')
        self.now += 50
        self.call('ack', **msg)
        self.assertEqual(self.s['pending']['consult']['deadline'], self.now + 550)
        self.deny(p, role, msg['agent_id'])
        self.deny(self.task / 'architecture.md')
        self.refuse('progress', **dict(msg, evidence='more'))
        self.call('finish', **msg, outcome='complete', peer_exit='peer result')
        self.refuse('phase', phase='design', evidence='x')
        route = self.request(rt.ARCH, 'route', 'check-route')
        self.call('finish', **route, outcome='complete')
        self.stage('design')

    def consultation(self):
        self.start()
        self.bind()
        self.stage('review')
        role = next(iter(rt.REVIEWS))
        self.bind(role, 'reviewer')
        msg = self.request(role, 'consult', 'consult-readonly')
        self.call('finish', **msg, outcome='complete', peer_exit='peer returned')
        return self.request(rt.ARCH, 'route', 'check-route')

    def test_route_timeout_restore_rebuild_readonly_and_final_release(self):
        msg = self.consultation()
        self.now += 120
        self.call('freeze', **msg)
        self.refuse('restore', **msg, not_cancelled=True)
        self.call('exit', **msg)
        self.refuse('rebuild', **msg, not_cancelled=True)
        self.call('restore', **msg, not_cancelled=True)
        self.assertEqual(self.s['roles'][rt.ARCH], 'a1')
        self.refuse('request', request_id='escape', role=rt.ARCH, step='different', mode='check-route', input_id='v1')
        fail = self.request(rt.ARCH, 'retry', 'check-route')
        self.call('finish', **fail, outcome='blocked')
        self.refuse('restore', **fail, not_cancelled=True)
        self.call('rebuild', **fail, not_cancelled=True)
        self.assertIn('a1', self.s['retired'])
        self.refuse('phase', phase='design', evidence='early')
        self.bind(rt.ARCH, 'a2')
        self.assertEqual(self.s['route_checks'], [rt.ARCH])
        self.deny(self.task / 'architecture.md', rt.ARCH, 'a2')
        self.refuse('phase', phase='design', evidence='early')
        msg = self.request(rt.ARCH, 'route2', 'check-route')
        self.refuse('finish', **dict(msg, agent_id='a1'), outcome='complete')
        self.call('finish', **msg, outcome='complete')
        self.assertFalse(self.s['route_checks'])
        self.stage('design')

    def test_unresolved_route_cannot_loop_or_reset_limits(self):
        msg = self.consultation()
        for i, action in enumerate(['restore', 'rebuild', 'rebuild', 'rebuild']):
            self.call('finish', **msg, outcome='need-info' if i % 2 == 0 else 'blocked')
            self.refuse('request', request_id='repeat', role=rt.ARCH, step='U1', mode='check-route', input_id='v1')
            if i == 3:
                self.refuse(action, **msg, not_cancelled=True)
                break
            self.call(action, **msg, not_cancelled=True)
            if action == 'rebuild':
                self.bind(rt.ARCH, 'replacement' + str(i))
            msg = self.request(rt.ARCH, 'next' + str(i), 'check-route')
        self.assertEqual(self.s['retries'][rt.ARCH]['U1'], {'restores': 1, 'rebuilds': 2})
        self.refuse('phase', phase='design', evidence='early')

    def test_manual_resume_cannot_clear_route(self):
        msg = self.consultation()
        self.session = 's2'
        self.call('resume', previous_session_id='s1', owner_exit='source gone', workspace=str(self.work),
                  evidence='reviewed', exits={'route': dict(msg, not_cancelled=True)})
        self.assertEqual(self.s['route_checks'], [rt.ARCH])
        self.refuse('phase', phase='design', evidence='early')
        self.monitor()
        self.bind(rt.ARCH, 'a2')
        msg = self.request(rt.ARCH, 'new-route', 'check-route')
        self.call('finish', **msg, outcome='complete')
        self.stage('design')

    def test_protected_assets_exact_paths_aliases_and_reopen(self):
        self.start('test')
        self.bind(rt.AUTHOR, 'tester')
        names = ['foo_test.go', 'foo.spec.ts', 'config.toml', 'fixture.csv', 'expected.snap', 'helper.js']
        protected = [str(self.work / name) for name in names]
        self.call('protect', files=protected)
        author = self.request(rt.AUTHOR, 'tests', files=protected)
        self.call('ack', **author)
        for raw in protected:
            self.assertIsNone(rt.edit(self.event(raw, rt.AUTHOR, 'tester')))
            Path(raw).write_text('v1')
        self.call('finish', **author, outcome='complete')
        self.stage('red')
        self.stage('develop')
        self.deny(protected[0], rt.AUTHOR, 'tester')
        self.bind(rt.DEV, 'dev')
        for name in [*names, 'bar_test.go', 'test_bar.py', 'bar.spec.ts', 'jest.config.ts']:
            self.refuse('request', mode='work', role=rt.DEV, request_id='dev1', step='U1',
                        input_id='v1', files=[str(self.work / name)])
        source = self.work / 'foo.go'
        dev = self.request(rt.DEV, 'dev1', files=[source, self.work / 'foo.ts'])
        self.call('ack', **dev)
        for tool in ('Write', 'Edit'):
            self.assertIsNone(rt.edit(self.event('foo.ts', rt.DEV, 'dev', tool)))
            self.assertIsNone(rt.edit(self.event(source, rt.DEV, 'dev', tool)))
            self.deny('new.go', rt.DEV, 'dev', tool)
            self.deny('foo_test.go', rt.DEV, 'dev', tool)
            self.deny(self.state, rt.DEV, 'dev', tool)
        self.call('add-files', request_id='dev1', files=[str(self.work / 'new.go')])
        self.assertIsNone(rt.edit(self.event('new.go', rt.DEV, 'dev')))
        self.deny('../work/foo.go', rt.DEV, 'dev')
        source.symlink_to(protected[0])
        self.deny(source, rt.DEV, 'dev')
        source.unlink()
        os.link(protected[1], source)
        self.deny(source, rt.DEV, 'dev')
        source.unlink()
        fixture = Path(protected[-1])
        fixture.unlink()
        fixture.symlink_to(source)
        self.deny(source, rt.DEV, 'dev')
        fixture.unlink()
        fixture.write_text('v1')
        self.assertIsNone(rt.edit(self.event(source, rt.DEV, 'dev')))
        self.call('finish', **dev, outcome='complete')
        Path(protected[0]).unlink()
        self.refuse('phase', phase='verify', evidence='stale')
        self.stage('test')
        author = self.request(rt.AUTHOR, 'fix-tests', files=protected)
        self.call('ack', **author)
        self.assertIsNone(rt.edit(self.event(protected[0], rt.AUTHOR, 'tester')))

    def test_runner_authorization_deadline_and_actual_exit_record(self):
        self.start('baseline')
        self.bind(rt.RUNNER, 'runner')
        msg = self.request(rt.RUNNER, 'run1', files=[self.task / 'verification/run1/report.md'])
        cmd = dict(id='c1', argv=['example', 'literal argument'], timeout=1000, cwd=str(self.work))
        self.refuse('authorize-command', request_id='run1', command=dict(cmd, id='../bad'), stop_method='cancel')
        self.call('authorize-command', request_id='run1', command=cmd, stop_method='cancel')
        self.assertFalse(self.s['pending']['run1']['acked'])
        self.call('ack', **msg)
        self.refuse('authorize-command', request_id='run1', command=cmd, stop_method='cancel')
        receipt = self.task / 'verification/run1/c1.json'
        self.deny(receipt, rt.RUNNER, 'runner')
        receipt.parent.mkdir(parents=True)
        record = dict(version=1, task=str(self.task), request_id='run1', command_id='c1', boot_id=self.boot,
                      command_sha256=rt.digest(cmd), generation=1, deadline=self.now + 990, status='running')
        receipt.write_text(json.dumps(record))
        self.call('checkpoint', **dict(msg, evidence='seen running'), seconds=2000)
        self.assertEqual(self.s['pending']['run1']['deadline'], record['deadline'])
        self.call('freeze', request_id='run1', evidence='fault')
        self.assertNotIn('command', self.s['pending']['run1'])
        self.assertEqual(self.s['pending']['run1']['stopped_command'], cmd)
        ex = dict(msg, command_id='c1', command_exit='checked', no_writers='cleared')
        self.refuse('exit', **ex)
        self.refuse('restore', request_id='run1', not_cancelled=True, evidence='stop requested')
        receipt.write_text(json.dumps(dict(record, status='revoked', exit_code=-9, group_empty=True)))
        self.call('exit', **ex)
        self.call('restore', request_id='run1', not_cancelled=True, evidence='checked')
        self.assertIn('receipt_sha256', self.s['history']['run1']['exit'])

    def interrupted_runner(self, cancel=False):
        self.start('baseline')
        self.bind(rt.RUNNER, 'runner')
        msg = self.request(rt.RUNNER, 'run1')
        cmd = dict(id='c1', argv=['example'], timeout=1000, cwd=str(self.work))
        self.call('authorize-command', request_id='run1', command=cmd, stop_method='cancel')
        self.call('ack', **msg)
        self.call('cancel' if cancel else 'freeze', **msg)
        p = self.task / 'verification/run1/c1.json'
        p.parent.mkdir(parents=True)
        r = dict(version=1, task=str(self.task), request_id='run1', command_id='c1', boot_id=self.boot,
                 command_sha256=rt.digest(cmd), generation=1, status='running',
                 executor=dict(pid=2147483646, start_ticks=123), child=dict(pid=2147483645, start_ticks=124))
        ex = dict(msg, command_id='c1', command_exit='command audit', no_writers='group inventory',
                  process_audit='independent process and descendant audit', identity_audit='verified launch evidence',
                  process_state='absent', receipt_sha256='missing', command_sha256=rt.digest(cmd), boot_id=self.boot)
        if not cancel:
            ex['not_cancelled'] = True
        fields = dict(previous_session_id=self.session, workspace=str(self.work), owner_exit='old execution ended',
                      evidence='file and external actions checked', exits={'run1': ex}, user_confirmation='manual approval')
        return p, r, ex, fields

    @staticmethod
    def write_receipt(p, r, ex):
        raw = r if isinstance(r, bytes) else json.dumps(r).encode()
        p.write_bytes(raw)
        ex['receipt_sha256'] = hashlib.sha256(raw).hexdigest()
        return raw

    def test_manual_resume_broken_receipt_requires_confirmation_and_keeps_bytes(self):
        p, _, ex, fields = self.interrupted_runner()
        raw = self.write_receipt(p, b'{broken', ex)
        self.refuse('exit', **ex)
        self.session = 's2'
        self.boot = 'boot-b'
        for key in ('user_confirmation', 'owner_exit', 'evidence'):
            self.refuse('resume', **{k: v for k, v in fields.items() if k != key})
        for key in ('process_audit', 'identity_audit', 'process_state', 'no_writers', 'side_effects', 'receipt_sha256'):
            self.refuse('resume', **dict(fields, exits={'run1': {k: v for k, v in ex.items() if k != key}}))
        self.call('resume', **fields)
        self.assertEqual(p.read_bytes(), raw)
        self.assertEqual(self.s['history']['run1']['exit']['receipt_sha256'], ex['receipt_sha256'])
        self.assertEqual(self.s['history']['run1']['exit']['receipt_condition'], 'damaged')
        self.assertEqual(self.s['retries'][rt.RUNNER]['U1']['rebuilds'], 1)

    def test_manual_resume_missing_no_implicit_override(self):
        p, _, ex, fields = self.interrupted_runner()
        self.refuse('exit', **ex)
        self.session = 's2'
        self.refuse('resume', **dict(fields, user_confirmation=False))
        self.refuse('resume', **dict(fields, exits={'run1': dict(ex, process_state='unknown')}))
        self.call('resume', **fields)
        self.assertFalse(p.exists())
        self.assertEqual(self.s['history']['run1']['exit']['receipt_condition'], 'missing')

    def test_manual_running_rejects_live_process_foreign_receipt_and_alias(self):
        p, r, ex, fields = self.interrupted_runner()
        self.write_receipt(p, r, ex)
        self.refuse('exit', **ex)
        self.session = 's2'
        for changes in [dict(task='/elsewhere'), dict(command_id='other'), dict(request_id='another'),
                        dict(command_sha256='another'), dict(boot_id='unrelated'), dict(generation=99),
                        dict(child={'pid': os.getpid(), 'start_ticks': 1}), dict(executor={})]:
            self.write_receipt(p, dict(r, **changes), ex)
            self.refuse('resume', **fields)
        old = p.with_name('different')
        p.rename(old)
        p.symlink_to(old)
        self.refuse('resume', **fields)
        p.unlink()
        raw = self.write_receipt(p, r, ex)
        self.refuse('resume', **dict(fields, exits={'run1': dict(ex, receipt_sha256='outdated')}))
        self.refuse('resume', **dict(fields, exits={'run1': dict(ex, process_state='running')}))
        self.call('resume', **fields)
        self.assertEqual(p.read_bytes(), raw)
        self.assertEqual(self.s['history']['run1']['exit']['receipt_condition'], 'running')

    def test_cancelled_manual_release_only_after_reboot_audit(self):
        p, r, ex, fields = self.interrupted_runner(cancel=True)
        r.pop('child')
        raw = self.write_receipt(p, dict(r, status='starting'), ex)
        self.refuse('exit', **ex)
        old = rt.indexes(rt.store(), self.s)
        self.session, self.boot = 's2', 'boot-b'
        self.refuse('resume', **fields)
        self.refuse('close')
        self.refuse('archive-cancelled', **dict(fields, previous_session_id='forged'))
        self.refuse('archive-cancelled', **dict(fields, exits={}))
        self.refuse('archive-cancelled', **dict(fields, user_confirmation=''))
        self.assertTrue(all(p.exists() for p in old))
        self.call('archive-cancelled', **fields)
        self.assertEqual(p.read_bytes(), raw)
        self.assertEqual(self.s['session_id'], 's1')
        self.assertEqual(self.s['history']['run1']['outcome'], 'cancelled')
        self.assertEqual(self.s['phase'], 'closed')
        self.assertFalse(self.s['roles'] or self.s['pending'] or self.s['retries'])
        self.assertFalse(any(p.exists() for p in old))
        self.assertFalse(rt.index(rt.store(), 'session_id', 's2').exists())
        self.refuse('resume', **fields)

    def test_cancelled_same_session_missing_receipt_and_index_mismatch(self):
        p, _, ex, fields = self.interrupted_runner(cancel=True)
        self.refuse('exit', **ex)
        idx = rt.indexes(rt.store(), self.s)[1]
        original = idx.read_bytes()
        idx.write_text('{}')
        self.refuse('archive-cancelled', **fields)
        idx.write_bytes(original)
        self.refuse('archive-cancelled', **dict(fields, exits={'run1': dict(ex, identity_audit='')}))
        self.call('archive-cancelled', **fields)
        self.assertFalse(p.exists() or idx.exists())
        self.assertEqual(self.s['phase'], 'closed')

    def test_recovery_exit_first_bounded_rebuild_and_retired_ids(self):
        self.start()
        self.bind()
        for n, action in enumerate(['restore', 'rebuild', 'rebuild', 'rebuild']):
            msg = self.request(rt.ARCH, 'r' + str(n), files=[self.task / 'architecture.md'])
            self.call('ack', **msg)
            self.call('freeze', **msg)
            self.deny(self.task / 'architecture.md', rt.ARCH, msg['agent_id'])
            self.refuse(action, **msg, not_cancelled=True)
            self.refuse('exit', **dict(msg, task_id='wrong'))
            self.call('exit', **msg)
            if n == 3:
                self.refuse(action, **msg, not_cancelled=True)
                break
            self.call(action, **msg, not_cancelled=True)
            self.refuse('phase', phase='review', evidence='skip')
            if action == 'rebuild':
                self.assertIn(msg['agent_id'], self.s['retired'])
                self.bind(rt.ARCH, 'a' + str(n + 1))
                self.deny(self.task / 'architecture.md', rt.ARCH, msg['agent_id'])
        self.assertEqual(self.s['retries'][rt.ARCH]['U1'], dict(restores=1, rebuilds=2))

    def test_cross_boot_resume_proof_counts_and_cancel(self):
        self.start()
        self.bind()
        msg = self.request(rt.ARCH, 'old')
        self.now -= 1
        self.refuse('ack', **msg)
        self.boot = 'boot-b'
        self.session = 's2'
        resume = dict(previous_session_id='s1', owner_exit='manual audit', workspace=str(self.work), evidence='files')
        self.refuse('resume', **resume, exits={})
        self.call('resume', **resume, exits={'old': dict(msg, not_cancelled=True)})
        self.assertEqual(self.s['retries'][rt.ARCH]['U1']['rebuilds'], 1)
        self.assertEqual(self.s['history']['old']['deadline'], 1120)
        self.assertFalse(self.s['roles'])
        self.assertIn('a1', self.s['retired'])
        self.monitor()
        self.bind(rt.ARCH, 'a2')
        new = self.request(rt.ARCH, 'new', files=[self.task / 'architecture.md'])
        self.call('ack', **new)
        self.call('cancel', evidence='user')
        self.deny(self.task / 'architecture.md', rt.ARCH, 'a2')
        self.refuse('restore', **new, not_cancelled=True)
        self.call('exit', **new)
        self.call('close')

    def test_alias_and_plugin_index_loss(self):
        alias = self.root / 'docs'
        alias.symlink_to(self.work, target_is_directory=True)
        with self.assertRaises(rt.Invalid):
            self.init()
        alias.unlink()
        self.start()
        self.bind()
        target = self.task / 'architecture.md'
        msg = self.request(rt.ARCH, 'r1', files=[target])
        self.call('ack', **msg)
        self.assertIsNone(rt.edit(self.event(target)))
        rt.observation(rt.store(), self.session, 'a1').unlink()
        self.deny(target)
        self.deny(target, 'maixdev:developer')
        self.observe(rt.ARCH, 'a1')
        rt.indexes(rt.store(), self.s)[1].unlink()
        self.deny(target)
        self.refuse('finish', **msg, outcome='complete')


if __name__ == '__main__':
    unittest.main(verbosity=2)
