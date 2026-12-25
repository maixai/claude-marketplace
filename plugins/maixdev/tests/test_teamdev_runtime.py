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
import threading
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

    def task_plan(self, dependencies=('-',)):
        lines = ['# Tasks', '<!-- teamdev-progress: 0 -->']
        for i, deps in enumerate(dependencies, 1):
            unit = f'U{i:02}'
            lines.extend([f'## {unit} Outcome', f'<!-- depends: {deps} -->'])
            lines.extend(f'- [ ] {unit}-T{j} Item {j}' for j in (1, 2, 3))
        lines.append('## 最终验收')
        lines.extend(f'- [ ] F0{j} Final {j}' for j in (1, 2, 3, 4))
        self.tasks = self.task / 'tasks.md'
        raw = ('\r\n'.join(lines) + '\r\n').encode()
        self.tasks.write_bytes(raw)
        return hashlib.sha256(raw).hexdigest()

    def stage(self, phase):
        self.call('phase', phase=phase, evidence='verified-doc', approval='approved-v1', unit='U1')

    def monitor(self):
        self.call('monitor-start')
        self.call('monitor-ready', monitor_generation=self.s['monitor_generation'], task_id='mon',
                  timer_id='timer', duration=1800)

    def start(self, phase='design'):
        self.init()
        if phase in {'test', 'baseline'}:
            # Reconstruct the persisted v1 record and indexes in an isolated root.
            for key in ('scope', 'phase_revision', 'plan', 'units', 'exemptions', 'baseline_taken', 'progress'):
                self.s.pop(key, None)
            self.s['schema'] = 1
            rt.save(self.state, dict(self.s, checksum=rt.digest(self.s)))
            for p in rt.indexes(rt.store(), self.s):
                rt.save(p, rt.owner(self.s))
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

    def test_v3_candidate_switch_preserves_deadline_and_alert_epoch(self):
        from test_teamdev_authority import fresh
        fresh(self)
        self.monitor()
        self.request(rt.PLANNER, 'initial', 'ready')
        q = self.s['pending']['initial']
        deadline, epoch = q['deadline'], q['deadline_epoch']

        def alert(level):
            args = dict(request_id='initial', reason='no-ack', deadline_epoch=epoch, level=level,
                        monitor_generation=self.s['monitor_generation'], evidence='host inspection')
            self.call('monitor-alert', **args)
            self.refuse('monitor-alert', **args)

        def renew():
            old = self.s['monitor']
            self.call('monitor-start', overlap_evidence='isolated host simulation')
            self.assertEqual(old, self.s['monitor'])
            generation = self.s['monitor_candidate']['generation']
            self.call('monitor-ready', monitor_generation=generation, duration=1800,
                      task_id=f'host-{generation}', timer_id=f'timer-{generation}')
            self.refuse('monitor-alert', request_id='initial', reason='no-ack', deadline_epoch=epoch,
                        monitor_generation=old['generation'], level=2, evidence='late alert')
            self.call('monitor-exited', monitor_generation=old['generation'], task_id=old['task_id'],
                      timer_id=old['timer_id'], evidence='exited')
            self.assertEqual(self.s['pending']['initial']['deadline'], deadline)
            self.assertEqual(self.s['pending']['initial']['deadline_epoch'], epoch)

        self.now = deadline
        alert(1)
        self.now += 45
        renew()
        self.now += 15
        alert(2)
        self.now += 30
        renew()
        self.now += 30
        alert(3)
        self.refuse('monitor-start', overlap_evidence='too late')
        self.call('cancel', evidence='cancelled')
        self.assertIsNone(self.s['monitor'])
        self.assertEqual(self.s['retiring'][0]['generation'], 3)
        self.refuse('monitor-ready', monitor_generation=3, duration=1800, task_id='late', timer_id='late')

    def test_v3_failed_candidate_does_not_replace_an_active_monitor(self):
        from test_teamdev_authority import fresh
        fresh(self)
        self.monitor()
        live = self.s['monitor']
        for candidate in (2, 3):
            self.call('monitor-start', overlap_evidence='simulated')
            self.now += 31
            self.refuse('monitor-ready', monitor_generation=candidate, task_id='late', timer_id='late', duration=1800)
            self.call('monitor-failed', monitor_generation=candidate, evidence='confirmed exit')
            self.assertEqual(self.s['monitor'], live)
        self.refuse('monitor-start', overlap_evidence='budget exhausted')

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

    def test_init_cli_refuses_protocol_selectors_without_creating_any_state(self):
        command = [sys.executable, '-I', '-B', str(SCRIPT), 'apply']
        base = self.payload('init', workspace=str(self.work))
        for option in (dict(version=3), dict(schema=3), dict(launcher='broker'), dict(privilege='root'),
                       dict(grant={}), dict(authority={}), dict(purpose='diagnostic')):
            with self.subTest(option=option):
                result = subprocess.run(command, input=json.dumps(dict(base, **option)), timeout=5,
                                        text=True, capture_output=True)
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertFalse(self.task.exists() or self.data.exists())
        self.init()
        self.assertEqual(self.s['schema'], 2)
        for option in (dict(window={}), dict(launcher='runner'), dict(coverage={}), dict(ack_revision=1)):
            self.refuse('phase', phase='design', evidence='cannot downgrade', **option)
        self.stage('design')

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

    def query_pending(self, rid, expected=0, **extra):
        before = self.state.read_bytes(), rt.marker(self.state.stat())
        payload = dict(task_dir=str(self.task), request_id=rid, **extra)
        result = subprocess.run([sys.executable, '-I', '-B', str(SCRIPT), 'pending'],
                                input=json.dumps(payload), text=True, capture_output=True, timeout=5, env={})
        self.assertEqual((self.state.read_bytes(), rt.marker(self.state.stat())), before)
        self.assertNotIn('PRIVATE', result.stdout + result.stderr)
        self.assertEqual(result.returncode, expected, result.stderr)
        if expected:
            self.assertEqual(result.stdout, '')
            return result.stderr
        self.assertEqual(result.stderr, '')
        self.assertLess(len(result.stdout), 4096)
        return json.loads(result.stdout)

    def test_pending_cli_projects_runner_after_large_single_line_history(self):
        self.setup_v2()
        self.register_v2()
        self.commands.reverse()
        self.commands[1]['requires'] = ['b']
        self.commands[0]['argv'].append('--token=PRIVATE')
        self.commands[0]['capture']['approval_ref'] = 'PRIVATE'
        self.auth['effects_ref'] = 'PRIVATE'
        self.dispatch_v2(write_report=False)
        self.s['history']['PRIVATE'] = {'evidence': 'x' * 300_000}
        self.s['pending']['run']['api_key'] = 'PRIVATE'
        rt.save(self.state, dict(self.s, checksum=rt.digest(self.s)))
        raw = self.state.read_bytes()
        self.assertEqual(len(raw.splitlines()), 1)
        self.assertGreater(raw.index(b'"pending":'), 300_000)

        view = self.query_pending('run')
        for key in ('schema', 'task_id', 'task_dir', 'workspace', 'session_id', 'session_generation',
                    'revision', 'phase', 'unit', 'scope', 'phase_revision'):
            self.assertEqual(view[key], self.s[key])
        self.assertEqual(view['entry_revision'], self.s['progress']['entry_revision'])
        self.assertEqual((view['request_id'], view['bound_agent_id'], view['current_generation']),
                         ('run', 'runner', 1))
        q = view['pending']
        for key in ('role', 'mode', 'generation', 'agent_id', 'session_id', 'task_id', 'input_id', 'phase',
                    'unit', 'phase_revision', 'entry_revision', 'acked', 'dispatched', 'deadline',
                    'plan_sha256', 'input_stamp', 'batch_sha256', 'checks', 'report'):
            self.assertEqual(q[key], self.s['pending']['run'][key])
        self.assertIs(q['frozen'], False)
        self.assertEqual(q['files'], [str(self.report)])
        batch = q['batch']
        self.assertEqual((batch['batch_budget'], batch['host_timeout']), (160, 225))
        self.assertEqual([c['id'] for c in batch['commands']], ['b', 'a'])
        for item, cmd in zip(batch['commands'], self.commands):
            capture = {k: cmd['capture'][k] for k in ('format', 'stream', 'limits')}
            self.assertEqual(item, dict(id=cmd['id'], cwd=cmd['cwd'], timeout=cmd['timeout'], kind=cmd['kind'],
                                        requires=cmd['requires'], capture=capture, command_sha256=self.sha(cmd)))
        self.assertFalse(self.folder.exists())

        self.call('freeze', request_id='run', evidence='PRIVATE')
        frozen = self.query_pending('run')['pending']
        self.assertIs(frozen['frozen'], True)
        self.assertNotIn('batch', frozen)
        self.assertNotIn('stopped_batch', frozen)

    def test_pending_cli_isolates_concurrent_roles_and_fails_closed(self):
        self.start()
        self.stage('review')
        for role, rid in zip(rt.REVIEWS, ('PRIVATE', 'mine')):
            self.bind(role, 'agent-' + rid)
            msg = self.request(role, rid)
        self.assertIs(self.query_pending('mine')['pending']['acked'], False)
        self.call('ack', **msg)
        view = self.query_pending('mine')
        self.assertEqual(view['bound_agent_id'], 'agent-mine')
        self.assertIs(view['pending']['acked'], True)
        self.assertEqual(view['pending']['input_id'], 'v1')
        self.assertNotIn('batch', view['pending'])
        for rid in ('missing', 'startup-agent-mine'):
            self.assertIn('request not pending', self.query_pending(rid, expected=2))
        self.query_pending('mine', expected=2, action='status')
        self.state.write_bytes(self.state.read_bytes().replace(b'agent-mine', b'forged'))
        self.assertIn('damaged control record', self.query_pending('mine', expected=2))

    def test_pending_cli_browser_without_batch(self):
        self.setup_v2(browser=True)
        self.register_v2(interaction=['screen'])
        self.dispatch_v2(interaction=True, write_report=False)
        q = self.query_pending('run')['pending']
        self.assertEqual(q['interaction'], ['screen'])
        self.assertNotIn('batch', q)
        self.assertNotIn('batch_sha256', q)

    def test_pending_cli_legacy_command_without_arguments(self):
        self.start('baseline')
        self.bind(rt.RUNNER, 'runner')
        msg = self.request(rt.RUNNER, 'run1', files=[self.task / 'verification/run1/report.md'])
        cmd = dict(id='c1', argv=['example', 'PRIVATE'], timeout=10, cwd=str(self.work))
        self.call('authorize-command', request_id='run1', command=cmd, stop_method='cancel')
        self.call('ack', **msg)
        view = self.query_pending('run1')
        self.assertEqual(view['schema'], 1)
        self.assertNotIn('entry_revision', view)
        self.assertEqual(view['pending']['command'], dict(id='c1', cwd=str(self.work), timeout=10,
                                                        command_sha256=self.sha(cmd)))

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
        audit = dict(evidence='timer fixed; no residual processes', user_confirmation='approved reset')
        self.refuse('monitor-reset', **audit)
        self.call('withdraw', request_id='r1', evidence='never dispatched')
        for key in audit:
            self.refuse('monitor-reset', **{k: v for k, v in audit.items() if k != key})
            for value in ('', ' ', 'bad\ntext', True):
                self.refuse('monitor-reset', **{**audit, key: value})
        self.refuse('monitor-reset', **audit, role=rt.ARCH)
        self.refuse('monitor-reset', **audit, session_id='s2')
        self.refuse('monitor-reset', **audit, expected_revision=self.s['revision'] - 1)
        self.now -= 1
        self.refuse('monitor-reset', **audit)
        self.now += 1
        self.call('cancel', evidence='user')
        self.refuse('monitor-reset', **audit)
        self.call('close')
        self.refuse('monitor-start')
        # Restore the fixture indexes so only the closed phase blocks the reset.
        for p in rt.indexes(rt.store(), self.s):
            rt.save(p, rt.owner(self.s))
        self.refuse('monitor-reset', **audit)

    def test_monitor_reset_preserves_state_and_requires_fresh_readiness(self):
        self.start()
        self.bind()
        audit = dict(evidence='fault resolved; all tasks exited', user_confirmation='reset approved')
        self.call('monitor-failed', monitor_generation=1, evidence='watch error')
        self.monitor()
        self.refuse('monitor-reset', **audit)
        self.call('monitor-failed', monitor_generation=2, evidence='unexpected exit')
        self.refuse('monitor-start')
        before = self.s
        self.assertEqual(before['monitor_failures'], 2)
        self.now += 1
        self.call('monitor-reset', **audit)
        event = dict(event='monitor-reset', previous_failures=2, **audit)
        expected = dict(before, monitor_failures=0, events=before['events'] + [event],
                        revision=before['revision'] + 1, updated=self.now)
        self.assertEqual(self.s, expected)
        self.assertEqual(rt.read_state(self.task), expected)

        self.call('request', role=rt.ARCH, request_id='work', step='U1', input_id='v1', mode='work', files=[])
        self.call('monitor-start')
        self.assertEqual(self.s['monitor_generation'], 3)
        ready = dict(task_id='new-monitor', timer_id='new-timer', duration=1800)
        self.refuse('monitor-ready', monitor_generation=2, **ready)
        self.refuse('dispatched', request_id='work')
        self.call('monitor-ready', monitor_generation=3, **ready)
        self.call('dispatched', request_id='work')
        self.call('monitor-failed', monitor_generation=3, evidence='watch error')
        self.refuse('monitor-reset', **audit)
        self.call('freeze', request_id='work', evidence='checking exit')
        self.refuse('monitor-reset', **audit)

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
        self.refuse('resume', **dict(fields, exits={'run1': dict(ex, outcome='complete')}))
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

    @staticmethod
    def sha(obj):
        return hashlib.sha256(json.dumps(obj, sort_keys=True, allow_nan=False).encode()).hexdigest()

    def setup_v2(self, browser=False, dependencies=('-',), legacy=False):
        self.init()
        self.assertEqual(self.s['schema'], 2)
        if legacy:
            # Schema 2 owners created before the progress protocol have the same indexes.
            self.s.pop('progress')
            rt.save(self.state, dict(self.s, checksum=rt.digest(self.s)))
        for p in rt.indexes(rt.store(), self.s):
            self.assertEqual(json.loads(p.read_text())['schema'], 2)
        for name in ('design', 'review', 'approval', 'plan'):
            self.stage(name)
        self.asset = self.work / 'sample.unspecified'
        self.asset.write_bytes(b'original')
        checks = [dict(id='screen', kind='browser', command=None, cases=[])] if browser else [
            dict(id='check-' + c, kind='build', command=c, cases=[]) for c in ('a', 'b')]
        self.plan = dict(input_id='v1', files=[str(self.asset), str(self.work / 'missing')],
                         dirs=[str(self.work)], conditions='approval#scope', checks=checks)
        extra = {} if legacy else dict(tasks_sha256=self.task_plan(dependencies))
        self.call('phase', phase='baseline', evidence='plan', plan=self.plan, **extra)
        self.assertEqual(self.s['phase_revision'], self.s['revision'])
        self.assertEqual(self.s['scope'], 'project')
        self.monitor()
        self.bind(rt.RUNNER, 'runner')
        capture = dict(format='build', stream=None, approval_ref='read', rules=[], mapping=None,
                       limits=dict(event_bytes=1024, output_bytes=65536, buffer_bytes=8192))
        self.commands = [dict(id=c, argv=['local-entry'], cwd=str(self.work), timeout=90,
                              kind='build', capture=capture, requires=[]) for c in ('a', 'b')]
        self.executor = dict(pid=2147483646, start_ticks=100, ppid=1, sid=2, pgid=2)

    def register_v2(self, rid='run', **extra):
        self.folder = self.task / 'verification' / rid
        self.report = self.folder / (self.s['phase'] + '.md')
        self.msg = dict(role=rt.RUNNER, input_id='v1', request_id=rid)
        arg = dict(self.msg, files=[str(self.report)], step='U1', mode='work', **extra)
        self.refuse('request', **dict(arg, files=[str(self.report), str(self.folder / 'other.md')]))
        self.call('request', **arg)
        self.refuse('add-files', request_id=rid, files=[str(self.folder / 'extra.md')])
        self.msg.update(agent_id=self.s['roles'][rt.RUNNER], generation=self.s['generations'][rt.RUNNER],
                        evidence='current')
        self.auth = dict(request_id=rid, commands=self.commands, checks=['check-a', 'check-b'],
                         batch_budget=160, host_timeout=225, stop_method='cancel-batch', effects_ref='scope')

    def dispatch_v2(self, interaction=False, write_report=True):
        rid = self.msg['request_id']
        if not interaction:
            self.call('authorize-batch', **self.auth)
            self.msg['batch_sha256'] = self.s['pending'][rid]['batch_sha256']
        self.call('dispatched', request_id=rid)
        self.call('launched', request_id=rid, task_id='host')
        if not interaction:
            self.refuse('ack', **dict(self.msg, batch_sha256='bad'))
            self.refuse('authorize-batch', **self.auth)
        self.call('ack', **self.msg)
        self.assertIsNone(rt.edit(self.event(self.report, rt.RUNNER, self.msg['agent_id'])))
        self.deny(self.folder / 'other.md', rt.RUNNER, self.msg['agent_id'])
        if write_report:
            self.folder.mkdir(parents=True, mode=0o700)
            self.report.write_bytes(b'decision\r\n')
        self.ex = dict(self.msg, task_id='host', terminal='done', side_effects='none',
                       report_sha256=hashlib.sha256(b'decision\r\n').hexdigest())
        if interaction:
            self.ex.update(interaction_ref='screenshots')
        else:
            self.ex.update(command_exit='all', no_writers='checked')

    def write_batch(self, statuses=('exited', 'exited'), status='finished', reason=None):
        common = dict(version=2, task=str(self.task), request_id=self.msg['request_id'], generation=self.msg['generation'],
                      boot_id=self.boot, batch_sha256=self.msg['batch_sha256'], executor=self.executor,
                      cancel_requested=False)
        started = self.s['pending'][self.msg['request_id']]['ack_time']
        members = []
        for i, (c, state) in enumerate(zip(self.auth['commands'], statuses), 1):
            cid = c['id']
            r = dict(id=cid, status=state, reason=None, receipt_sha256=None)
            members.append(r)
            if state in ('pending', 'not_run'):
                r['reason'] = reason
                continue
            running = state == 'claimed'
            record = dict(common, command_id=cid, command_sha256=self.sha(c), ordinal=i,
                          child=dict(pid=2147483645, ppid=self.executor['pid'], sid=2147483645,
                                     pgid=2147483645, start_ticks=101), deadline=1089 + i,
                          status='running' if running else state, exit_code=None if running else 1,
                          group_empty=None if running else True, finished_at=None if running else started + i - 1,
                          format='build', result_sha256=None, capture_status='pending' if running else 'complete')
            if not running:
                (self.folder / (cid + '.results.jsonl')).write_bytes(b'{}\n')
                record['result_sha256'] = hashlib.sha256(b'{}\n').hexdigest()
            raw = json.dumps(record).encode() + b'\n'
            (self.folder / (cid + '.json')).write_bytes(raw)
            if not running:
                r['receipt_sha256'] = hashlib.sha256(raw).hexdigest()
        batch = dict(common, started_at=started, batch_hard_deadline=started + 160, status=status,
                     members=members, finished_at=None if status == 'running' else self.now, reason=reason)
        (self.folder / '.batch.json').write_text(json.dumps(batch))

    def takeover(self, **extra):
        paths = self.folder.iterdir() if self.folder.exists() else ()
        files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
        for name in ['.batch.json', self.report.name, 'a.json', 'b.json', 'a.results.jsonl', 'b.results.jsonl']:
            files.setdefault(name, None)
        ex = dict(self.ex, boot_id=self.s['boot_id'], identity_audit='verified', process_audit='drained',
                  process_state='absent', inventory=files, not_cancelled=True,
                  command_digests={c['id']: self.sha(c) for c in self.commands}, **extra)
        return dict(previous_session_id=self.s['session_id'], workspace=str(self.work), owner_exit='ended',
                    evidence='reviewed', exits={ex['request_id']: ex}, user_confirmation='confirmed')

    def prepare_batch(self, mixed=False):
        self.setup_v2()
        if mixed:
            self.plan['checks'].append(dict(id='screen', kind='browser', cases=[], command=None))
            self.call('phase', phase='baseline', evidence='mixed', plan=self.plan, reopen_ref='UI')
        self.register_v2()
        if mixed:
            self.auth['checks'].append('screen')
        self.dispatch_v2()
        self.now += 5

    def test_preflight_rejection_requires_whole_batch_and_nonempty_report(self):
        self.prepare_batch(mixed=True)
        self.write_batch(('exited', 'not_run'), 'stopped', 'preflight_rejected')
        self.refuse('finish', outcome='blocked', **self.ex)
        for path in ('a.json', 'a.results.jsonl'):
            (self.folder / path).unlink()
        self.write_batch(('not_run', 'not_run'), 'stopped', 'preflight_rejected')
        intent = self.folder / '.batch.json'
        batch = json.loads(intent.read_bytes())
        self.now += 200
        for changes in (dict(cancel_requested=True), dict(finished_at=self.now), dict(finished_at=999),
                        dict(executor=dict(self.executor, pid=0)), dict(status='finished'),
                        dict(members=[batch['members'][0], dict(batch['members'][1], reason='other')])):
            intent.write_text(json.dumps(dict(batch, **changes)))
            self.refuse('finish', outcome='blocked', **self.ex)
        intent.write_text(json.dumps(batch))
        for file in ('b.json', 'b.results.jsonl', 'unknown'):
            (self.folder / file).write_text('{}')
            self.refuse('finish', outcome='blocked', **self.ex)
            (self.folder / file).unlink()
        self.report.write_bytes(b'')
        self.refuse('finish', outcome='blocked', **dict(self.ex, report_sha256=hashlib.sha256(b'').hexdigest()))
        self.report.unlink()
        self.refuse('finish', outcome='need-info', **dict(self.ex, report_sha256=None))
        self.report.write_bytes(b'decision\r\n')
        self.refuse('finish', outcome='complete', **self.ex, interaction_ref='not proof')
        self.refuse('finish', outcome='need-info', **self.ex, interaction_ref='not proof')
        self.call('finish', outcome='need-info', **self.ex)
        self.assertEqual(self.s['history']['run']['exit']['usable'], [])

    def test_rejection_after_checkpoint_or_missing_receipt_does_not_prove_nonexecution(self):
        self.prepare_batch()
        self.refuse('finish', outcome='blocked', **self.ex)
        self.write_batch(('claimed', 'pending'), 'running')
        self.call('checkpoint', **dict(self.msg, ordinal=1, seconds=20, command_id='a', evidence='running'))
        (self.folder / 'a.json').unlink()
        self.write_batch(('not_run', 'not_run'), 'stopped', 'preflight_rejected')
        self.refuse('finish', outcome='blocked', **self.ex)

    def test_resume_rejection_is_explicit_blocked_without_rebuild(self):
        self.prepare_batch()
        self.write_batch(('not_run', 'not_run'), 'stopped', 'preflight_rejected')
        self.session = 'new'
        self.refuse('resume', **self.takeover(outcome='complete'))
        self.refuse('resume', **self.takeover(outcome='blocked', interaction_ref='not proof'))
        self.call('resume', **self.takeover(outcome='blocked'))
        q = self.s['history']['run']
        self.assertEqual(q['outcome'], 'blocked')
        self.assertEqual(q['exit']['usable'], [])
        self.assertEqual(q['exit']['user_confirmation'], 'confirmed')
        self.assertFalse(self.s['retries'] or self.s['recoveries'] or self.s['roles'])
        self.monitor()
        self.bind(rt.RUNNER, 'replacement')
        self.register_v2('duplicate')
        self.refuse('authorize-batch', **self.auth)
        self.call('withdraw', request_id='duplicate', evidence='supplement required')
        self.register_v2('fixed', supplements=[dict(request_id='run', check_ids=self.auth['checks'], reason='fixed')])
        self.call('authorize-batch', **self.auth)

    def test_resume_collection_strict_audit_and_no_implicit_acceptance(self):
        self.prepare_batch(mixed=True)
        self.write_batch()
        self.session = 'new'
        fields = self.takeover(outcome='complete', interaction_ref='checked')
        for key in ('interaction_ref', 'inventory', 'command_digests', 'identity_audit', 'process_audit',
                    'side_effects', 'no_writers', 'not_cancelled'):
            ex = fields['exits']['run'].copy()
            del ex[key]
            self.refuse('resume', **dict(fields, exits={'run': ex}))
        self.refuse('resume', **dict(fields, user_confirmation=''))
        self.refuse('resume', **self.takeover(outcome='blocked'))
        self.refuse('resume', **self.takeover(outcome='need-info'))
        self.boot = 'rebooted'
        self.refuse('resume', **fields)
        self.boot = 'boot-a'
        self.now -= 10
        self.refuse('resume', **fields)
        self.now += 10
        (self.folder / 'stray').write_text('conflict')
        self.refuse('resume', **self.takeover(outcome='complete', interaction_ref='checked'))
        (self.folder / 'stray').unlink()
        self.asset.write_bytes(b'changed')
        self.refuse('resume', **fields)
        self.asset.write_bytes(b'original')
        for name in ('a.results.jsonl', 'a.json', '.batch.json', self.report.name):
            path = self.folder / name
            raw = path.read_bytes()
            path.unlink()
            self.refuse('resume', **self.takeover(outcome='complete', interaction_ref='checked'))
            path.write_bytes(raw)
        self.call('resume', **fields)
        q = self.s['history']['run']
        self.assertEqual(q['outcome'], 'complete')
        self.assertEqual(q['exit']['usable'], self.auth['checks'])
        self.assertFalse(self.s['retries'] or self.s['recoveries'] or self.s['progress']['completed'])
        self.assertEqual(self.s['phase'], 'baseline')
        ref = dict(request_id='run', report_sha256=self.ex['report_sha256'], check_ids=self.auth['checks'],
                   decision_ref='reviewed nonzero')
        (self.folder / 'a.json').unlink()
        self.refuse('phase', phase='test', unit='U01', evidence='damaged', batch_refs=[ref])

    def test_reuse_refuses_clock_rollback_even_when_receipts_predate_now(self):
        self.prepare_batch()
        self.write_batch()
        self.now += 10
        self.call('progress', **dict(self.msg, evidence='verified terminal batch'))
        self.now -= 1
        self.refuse('resume', session_id='new', **self.takeover(outcome='complete'))
        self.now += 1
        self.call('resume', session_id='new', **self.takeover(outcome='complete'))
        self.assertEqual(self.s['history']['run']['outcome'], 'complete')

    def test_missing_or_empty_report_prevents_reuse_and_cancelled_task_only_archives(self):
        self.prepare_batch()
        self.write_batch(('not_run', 'not_run'), 'stopped', 'preflight_rejected')
        for raw in (b'   ', b'', None):
            if raw is None:
                self.report.unlink()
            else:
                self.report.write_bytes(raw)
            self.ex['report_sha256'] = None if raw is None else hashlib.sha256(raw).hexdigest()
            self.refuse('resume', session_id='new', **self.takeover(outcome='blocked'))
        self.call('cancel', evidence='user cancelled')
        self.refuse('archive-cancelled', **self.takeover(outcome='blocked'))
        self.call('archive-cancelled', **self.takeover())
        self.assertEqual(self.s['history']['run']['outcome'], 'cancelled')
        self.assertFalse(self.s['retries'])

    def test_interaction_only_cannot_use_command_resume_or_rework(self):
        self.setup_v2(browser=True)
        self.register_v2(interaction=['screen'])
        self.dispatch_v2(interaction=True)
        fields = dict(previous_session_id='s1', workspace=str(self.work), owner_exit='verified', evidence='reviewed',
                      user_confirmation='confirmed', exits={'run': dict(self.ex, not_cancelled=True, outcome='complete')})
        self.session = 'new'
        self.refuse('resume', **fields)
        del fields['exits']['run']['outcome']
        self.call('resume', **fields)
        self.refuse('phase', phase='baseline', evidence='recheck', plan=self.plan, reopen_ref='verify',
                    recovery_request_id='run')

    def unstarted_audit(self):
        return dict(self.msg, task_id='host', evidence='host log: neither run nor rejection nor interaction',
                    terminal='host ended', process_audit='checked process tree', no_writers='workspace idle',
                    side_effects='reviewed diff and services', process_state='absent', not_cancelled=True,
                    report_sha256=self.ex['report_sha256'] if self.report.exists() else None)

    def test_archive_unstarted_seals_report_without_exit_or_verification(self):
        self.prepare_batch(mixed=True)
        self.call('freeze', request_id='run', evidence='revoked')
        pending, audit = self.s['pending']['run'], self.unstarted_audit()
        self.refuse('archive-unstarted', **dict(audit, report_sha256=None))
        self.call('archive-unstarted', **audit)
        inventory = {k: None for k in ('.batch.json', 'a.json', 'b.json', 'a.results.jsonl', 'b.results.jsonl')}
        inventory[self.report.name] = audit['report_sha256']
        self.assertEqual(self.s['history']['run'], dict(pending, unstarted=dict(audit, inventory=inventory),
                         outcome='abandoned-unstarted', evidence=audit['evidence'], finished_revision=self.s['revision']))
        self.assertFalse(self.s['pending'] or self.s['retries'] or self.s['recoveries'] or rt.sources(self.s))
        self.assertEqual(list(self.folder.iterdir()), [self.report])
        self.assertEqual(self.report.read_bytes(), b'decision\r\n')
        self.refuse('archive-unstarted', **audit)
        refs = [dict(request_id='run', report_sha256=audit['report_sha256'], check_ids=self.auth['checks'],
                     decision_ref='not executed')]
        self.refuse('phase', phase='test', unit='U01', evidence='no proof', batch_refs=refs)
        self.register_v2('fresh')
        self.call('authorize-batch', **dict(self.auth, checks=refs[0]['check_ids']))

    def test_archive_unstarted_requires_current_identity_and_complete_audit(self):
        self.setup_v2(legacy=True)
        self.register_v2()
        self.dispatch_v2(write_report=False)
        audit = self.unstarted_audit()
        self.refuse('archive-unstarted', **audit)
        self.call('freeze', request_id='run', evidence='revoked')
        for key in audit:
            with self.subTest(missing=key):
                self.refuse('archive-unstarted', **{k: v for k, v in audit.items() if k != key})
                self.refuse('archive-unstarted', **dict(audit, **{key: ' '}))
        for change in (dict(outcome='blocked'), dict(command_exit='none'), dict(interaction_ref='browser'),
                       dict(not_cancelled=1), dict(process_state='unknown'), dict(session_id='new'),
                       dict(expected_revision=1), dict(task_id='other'), dict(role=rt.DEV), dict(generation=True),
                       dict(agent_id='other'), dict(input_id='other'), dict(batch_sha256='bad')):
            self.refuse('archive-unstarted', **dict(audit, **change))
        self.boot = 'new'
        self.refuse('archive-unstarted', **audit)
        self.boot = self.s['boot_id']
        self.folder.mkdir(parents=True, mode=0o700)
        self.call('archive-unstarted', **audit)
        self.assertFalse(list(self.folder.iterdir()))
        self.assertIsNone(self.s['history']['run']['unstarted']['inventory'][self.report.name])

    def test_archive_unstarted_refuses_damaged_bindings_and_execution_traces(self):
        self.prepare_batch()
        self.call('freeze', request_id='run', evidence='revoked')
        audit, original = self.unstarted_audit(), self.state.read_bytes()
        for changes in (dict(acked=False), dict(ack_evidence=''), dict(dispatched=None), dict(frozen=''),
                        dict(mode='ready'), dict(phase_revision=1), dict(progress=[{}]), dict(ordinal=1),
                        dict(command_id='a'), dict(member_hard_deadline=1), dict(batch_hard_deadline=1),
                        dict(terminal_sha256='x'), dict(report_started=0), dict(report_renewed=False),
                        dict(terminal='done'), dict(command_exit='done'), dict(receipt_sha256='x'),
                        dict(exit={}), dict(interaction=['screen']), dict(batch={}), dict(task_id='')):
            with self.subTest(changes=changes):
                state = json.loads(original)
                state.pop('checksum')
                state['pending']['run'].update(changes)
                rt.save(self.state, dict(state, checksum=rt.digest(state)))
                self.refuse('archive-unstarted', **audit)
        for changes in (dict(session_id='previous'), dict(boot_id='old'), dict(session_generation=2),
                        dict(plan_sha256='other'), dict(request_id='other'), dict(commands=[])):
            state = json.loads(original)
            state.pop('checksum')
            q = state['pending']['run']
            q['stopped_batch'].update(changes)
            if 'session_id' in changes:
                q.update(changes)
            q['batch_sha256'] = self.sha(q['stopped_batch'])
            rt.save(self.state, dict(state, checksum=rt.digest(state)))
            self.refuse('archive-unstarted', **dict(audit, batch_sha256=q['batch_sha256']))
        for changes in (dict(generations={rt.RUNNER: 2}), dict(roles={rt.RUNNER: 'other'}), dict(retired=['runner'])):
            state = dict(self.s, **changes)
            rt.save(self.state, dict(state, checksum=rt.digest(state)))
            self.refuse('archive-unstarted', **audit)
        self.state.write_bytes(original)
        self.call('cancel', evidence='user cancelled')
        self.refuse('archive-unstarted', **audit)

    def test_archive_unstarted_rechecks_registered_report_parent(self):
        self.setup_v2()
        parent = self.task / 'verification'
        parent.mkdir(exist_ok=True)
        self.register_v2()
        self.dispatch_v2(write_report=False)
        self.call('freeze', request_id='run', evidence='revoked')
        audit = self.unstarted_audit()
        original = rt.preflight
        moved = self.task / 'moved'

        def replace_parent(*args):
            prepared = original(*args)
            parent.rename(moved)
            parent.mkdir()
            return prepared

        # The request directory is absent on both sides of the replacement.
        with patch.object(rt, 'preflight', replace_parent):
            self.refuse('archive-unstarted', **audit)
        receipt = moved / 'run' / '.batch.json'
        receipt.parent.mkdir(mode=0o700)
        receipt.write_bytes(b'{}')
        self.refuse('archive-unstarted', **audit)
        self.assertEqual(receipt.read_bytes(), b'{}')

    def test_archive_unstarted_refuses_unsafe_or_changing_inventory(self):
        self.setup_v2()
        self.register_v2()
        self.dispatch_v2(write_report=False)
        self.call('freeze', request_id='run', evidence='revoked')
        audit = self.unstarted_audit()
        original = rt.preflight

        def race(*args):
            prepared = original(*args)
            self.folder.mkdir(parents=True, mode=0o700, exist_ok=True)
            (self.folder / 'late').touch()
            return prepared

        for _ in range(2):
            with patch.object(rt, 'preflight', race):
                self.refuse('archive-unstarted', **audit)
            (self.folder / 'late').unlink()
        for name in ('.batch.json', 'a.json', 'b.results.jsonl', 'other.md', '.tmp'):
            p = self.folder / name
            p.write_bytes(b'{}')
            self.refuse('archive-unstarted', **audit)
            p.unlink()
        self.folder.chmod(0o755)
        self.refuse('archive-unstarted', **audit)
        self.folder.chmod(0o700)
        self.report.symlink_to('missing')
        self.refuse('archive-unstarted', **audit)
        self.report.unlink()
        os.mkfifo(self.report)
        self.refuse('archive-unstarted', **audit)
        self.report.unlink()
        os.link(self.asset, self.report)
        self.refuse('archive-unstarted', **dict(audit, report_sha256=hashlib.sha256(b'original').hexdigest()))
        self.report.unlink()
        self.folder.rmdir()
        self.folder.symlink_to('missing')
        self.refuse('archive-unstarted', **audit)
        self.folder.unlink()
        self.call('archive-unstarted', **audit)
        self.assertFalse(self.folder.exists())

    def test_archive_unstarted_cannot_erase_a_checkpoint_after_receipt_loss(self):
        self.prepare_batch()
        self.write_batch(('claimed', 'pending'), 'running')
        self.call('checkpoint', **dict(self.msg, ordinal=1, seconds=20, command_id='a', evidence='running'))
        self.call('freeze', request_id='run', evidence='revoked')
        for name in ('a.json', '.batch.json'):
            (self.folder / name).unlink()
        self.refuse('archive-unstarted', **self.unstarted_audit())

    def test_frozen_rejection_can_exit_without_report_but_cannot_be_reused(self):
        self.prepare_batch()
        self.write_batch(('not_run', 'not_run'), 'stopped', 'preflight_rejected')
        self.call('freeze', request_id='run', evidence='revoked')
        self.refuse('resume', session_id='new', **self.takeover(outcome='blocked'))
        self.report.unlink()
        self.call('exit', **dict(self.ex, report_sha256=None))
        self.call('restore', request_id='run', not_cancelled=True, evidence='verified exit')
        self.assertEqual(self.s['recoveries'][rt.RUNNER]['request_id'], 'run')
        self.boot, self.session = 'rebooted', 'new'
        self.call('resume', previous_session_id='s1', workspace=str(self.work), owner_exit='ended',
                  evidence='verified', exits={})
        self.call('phase', phase='baseline', plan=self.plan, reopen_ref='new entry',
                  recovery_request_id='run', evidence='unchanged inputs')
        self.assertEqual(self.s['recoveries'][rt.RUNNER]['phase_revision'], self.s['phase_revision'])
        self.assertEqual(self.s['retries'][rt.RUNNER]['U1'], dict(restores=1, rebuilds=0))

    def test_manual_resume_without_disposition_keeps_incomplete_work_pending_recovery(self):
        self.prepare_batch()
        self.write_batch()
        self.report.write_bytes(b'partial report')
        self.ex['report_sha256'] = hashlib.sha256(self.report.read_bytes()).hexdigest()
        self.session = 'new'
        self.call('resume', **self.takeover())
        self.assertEqual(self.s['history']['run']['outcome'], 'manual-resume')
        self.assertEqual(self.s['history']['run']['exit']['usable'], [])
        self.assertEqual(self.s['retries'][rt.RUNNER]['U1']['rebuilds'], 1)
        self.assertEqual(self.s['recoveries'][rt.RUNNER]['request_id'], 'run')

    @unittest.skipUnless(os.getuid(), 'requires a non-root task owner')
    def test_privilege_is_explicit_and_owner_is_not_supplied_by_the_request(self):
        self.setup_v2()
        self.register_v2()
        approval = dict(mode='root', approval_ref='review#fixture')
        for invalid in (None, True, 'root', {}, dict(mode='root'), dict(approval, approval_ref=' '),
                        dict(approval, mode='other'), dict(approval, uid=0), dict(approval, gid=os.getgid())):
            with self.subTest(invalid=invalid):
                self.refuse('authorize-batch', **self.auth, privilege=invalid)
        for extra in ({}, {'privilege': approval}):
            nested = dict(self.commands[0], argv=['/usr/bin/sudo', '-n', 'local-entry'])
            self.refuse('authorize-batch', **dict(self.auth, commands=[nested, self.commands[1]]), **extra)
        self.auth['privilege'] = approval
        self.dispatch_v2(write_report=False)
        spec = self.s['pending']['run']['batch']
        expected = dict(approval, uid=os.getuid(), gid=os.getgid())
        self.assertEqual(spec['privilege'], expected)
        self.assertEqual(self.query_pending('run')['pending']['batch']['privilege'], expected)
        self.assertEqual(self.sha(spec), self.msg['batch_sha256'])
        self.assertNotEqual(self.sha({k: v for k, v in spec.items() if k != 'privilege'}), self.msg['batch_sha256'])

    def test_atomic_batch_contract_and_raw_bytes(self):
        self.setup_v2()
        self.register_v2()
        self.refuse('authorize-command', request_id='run', command=self.commands[0], stop_method='cancel')
        self.refuse('dispatched', request_id='run')
        a, b = self.commands
        for changes in [dict(commands=[]), dict(commands=[a, a]), dict(commands=[a, dict(b, requires=['b'])]),
                        dict(commands=[a, dict(b, cwd=str(self.work) + '/')]), dict(commands=[a, dict(b, timeout=True)]),
                        dict(commands=[a, dict(b, unknown=True)]), dict(host_timeout=224.99), dict(batch_budget=True),
                        dict(checks=['check-a']), dict(command=a), dict(checks=['check-b', 'check-b'])]:
            self.refuse('authorize-batch', **dict(self.auth, **changes))
        self.dispatch_v2()
        dirs = self.work.stat()
        files = {str(self.asset): hashlib.sha256(b'original').hexdigest(), str(self.work / 'missing'): None}
        plan = dict(self.plan, files=files, dirs={str(self.work): [dirs.st_dev, dirs.st_ino]})
        spec = dict(self.auth, version=2, task_id=self.s['task_id'], task_dir=str(self.task), session_id='s1',
                    session_generation=1, agent_id='runner', generation=1, boot_id=self.boot, phase='baseline',
                    phase_revision=6, scope='project', unit=None, input_id='v1', input_stamp=self.sha(files),
                    plan_sha256=self.sha(plan), report=str(self.report))
        self.assertEqual(self.msg['batch_sha256'], self.sha(spec))
        self.now += 10
        self.write_batch()
        self.refuse('finish', **dict(self.ex, report_sha256='0' * 64), outcome='complete')
        self.call('finish', **self.ex, outcome='complete')
        ref = [dict(request_id='run', report_sha256=self.ex['report_sha256'], check_ids=self.auth['checks'],
                    decision_ref='baseline failures')]
        for file in ('a.results.jsonl', 'b.json', '.batch.json', 'baseline.md'):
            p = self.folder / file
            raw = p.read_bytes()
            p.write_bytes(raw + b' ')
            self.refuse('phase', phase='test', unit='U01', batch_refs=ref, evidence='changed')
            p.write_bytes(raw)
        self.call('phase', phase='test', unit='U01', batch_refs=ref, evidence='checked')

    def test_replan_requires_original_baseline_and_verified_scope(self):
        self.setup_v2(legacy=True)
        self.register_v2()
        self.dispatch_v2()
        self.now += 5
        self.write_batch()
        self.call('finish', **self.ex, outcome='complete')
        refs = [dict(request_id='run', report_sha256=self.ex['report_sha256'], check_ids=self.auth['checks'],
                     decision_ref='pre-change')]
        anchor = dict(phase_revision=self.s['phase_revision'], plan_sha256=self.sha(self.s['plan']),
                      input_stamp=self.sha(self.s['plan']['files']))
        self.call('protect', files=[str(self.asset)])
        self.call('phase', phase='test', evidence='baseline verified', unit='U1', batch_refs=refs)
        (self.work / 'missing').write_bytes(b'business change')
        self.call('monitor-stop', monitor_generation=1, evidence='replan')
        for phase in ('requirements', 'design', 'review', 'approval', 'plan'):
            self.stage(phase)
        self.refuse('phase', phase='baseline', plan=self.plan, evidence='not a new baseline')
        scope = {k: self.plan[k] for k in ('checks', 'dirs', 'files', 'conditions')}
        update = dict(phase='test', evidence='replanned', unit='U2', baseline_ref=anchor, batch_refs=refs,
                      baseline_scope=scope, scope_ref='approval#coverage')
        for field in ('scope_ref', 'baseline_ref', 'batch_refs', 'baseline_scope'):
            self.refuse('phase', **{k: v for k, v in update.items() if k != field})
        for override in [dict(batch_refs=[]), dict(batch_refs=[dict(refs[0], decision_ref='different')]),
                         dict(baseline_ref=dict(anchor, input_stamp='f' * 64)),
                         dict(baseline_scope=dict(scope, files=[str(self.work / 'new')])),
                         dict(baseline_scope=dict(scope, dirs=[])),
                         dict(baseline_scope=dict(scope, conditions='different')),
                         dict(baseline_scope=dict(scope, checks=[dict(scope['checks'][0], command='other')]))]:
            self.refuse('phase', **dict(update, **override))
        for path in (self.report, self.folder / '.batch.json', self.folder / 'a.json', self.folder / 'a.results.jsonl'):
            raw = path.read_bytes()
            path.write_bytes(raw + b' ')
            self.refuse('phase', **update)
            path.write_bytes(raw)
        self.call('phase', **update)
        self.assertEqual(self.s['units'], ['U1', 'U2'])
        self.assertEqual(self.s['protected'], [str(self.asset)])
        self.assertEqual(self.s['baseline_ref'], anchor)
        self.assertTrue(self.s['plan_handed_off'])
        self.assertEqual(self.s['events'][-1]['scope_ref'], 'approval#coverage')

    def test_initial_plan_cannot_skip_baseline_by_reference(self):
        self.init()
        for phase in ('design', 'review', 'approval', 'plan'):
            self.stage(phase)
        self.refuse('phase', phase='test', evidence='forged', unit='U1', baseline_ref={},
                    batch_refs=[], baseline_scope={}, scope_ref='none')

    def simulate_pids(self, ticks):
        # Only the two simulated receipt PIDs exist in this private process table.
        original_stat, original_read = os.stat, Path.read_bytes
        synthetic = {'/proc/2147483646': 100, '/proc/2147483645': 101}

        def fake_stat(p, *args, **kwargs):
            if str(p) in synthetic:
                return original_stat(self.root)
            return original_stat(p, *args, **kwargs)

        def fake_read(p):
            if p.name == 'stat' and str(p.parent) in synthetic:
                pid = p.parent.name
                value = ticks.get(pid, 222)
                return (pid + ' (test ) name) S ' + '1 ' * 18 + str(value) + ' 0').encode()
            return original_read(p)

        for mock in [patch.object(rt.os, 'stat', fake_stat), patch.object(Path, 'read_bytes', fake_read)]:
            mock.start()
            self.addCleanup(mock.stop)

    def test_terminal_pid_reuse_is_not_a_live_execution(self):
        self.setup_v2()
        self.register_v2()
        self.dispatch_v2()
        self.now += 5
        self.write_batch()
        ticks = {'2147483646': 100}
        self.simulate_pids(ticks)
        self.refuse('finish', outcome='complete', **self.ex)
        ticks.clear()
        ticks['2147483645'] = 101
        self.refuse('finish', outcome='complete', **self.ex)
        ticks['2147483645'] = 'unknown'
        self.refuse('finish', outcome='complete', **self.ex)
        ticks.clear()
        self.call('progress', **dict(self.msg, evidence='receipts'))
        self.call('finish', outcome='complete', **self.ex)

    def test_manual_audit_remains_strict_for_reused_pids(self):
        self.setup_v2()
        self.register_v2()
        self.dispatch_v2()
        self.now += 5
        self.call('cancel', evidence='stop')
        self.write_batch(('exited', 'not_run'), 'stopped', 'revoked')
        self.simulate_pids({})
        inventory = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.folder.iterdir()}
        inventory.update({'b.json': None, 'b.results.jsonl': None})
        ex = dict(self.ex, boot_id=self.boot, identity_audit='owner', process_audit='descendants',
                  process_state='absent', inventory=inventory,
                  command_digests={c['id']: self.sha(c) for c in self.commands})
        self.refuse('archive-cancelled', previous_session_id='s1', workspace=str(self.work), owner_exit='ended',
                    evidence='verified', exits={'run': ex}, user_confirmation='confirmed')
        self.call('exit', **self.ex)

    def test_pid_reuse_does_not_excuse_missing_or_conflicting_receipts(self):
        self.setup_v2()
        self.register_v2()
        self.dispatch_v2()
        self.now += 5
        self.call('freeze', request_id='run', evidence='revoke')
        self.simulate_pids({})
        self.write_batch(('exited', 'pending'), 'running')
        self.refuse('exit', **self.ex)
        self.write_batch(('exited', 'not_run'), 'stopped', 'revoked')
        p = self.folder / 'a.json'
        raw = p.read_bytes()
        p.write_bytes(raw + b' ')
        self.refuse('exit', **self.ex)
        p.write_bytes(raw)
        self.call('exit', **self.ex)

    def test_result_preflight_does_not_block_revocation(self):
        self.setup_v2()
        self.register_v2()
        self.dispatch_v2()
        self.now += 5
        self.write_batch()
        original = rt.artifact
        entered, release = threading.Event(), threading.Event()

        def delay(p, read=False):
            if p.name == 'a.results.jsonl':
                entered.set()
                self.assertTrue(release.wait(5))
            return original(p, read)

        with patch.object(rt, 'artifact', delay), concurrent.futures.ThreadPoolExecutor(2) as pool:
            finish = pool.submit(rt.apply, self.payload('finish', outcome='complete', **self.ex))
            try:
                self.assertTrue(entered.wait(2))
                revoke = pool.submit(rt.apply, self.payload('freeze', request_id='run', evidence='signal'))
                self.assertIn('stopped_batch', revoke.result(2)['pending']['run'])
            finally:
                release.set()
            self.assertIsInstance(finish.exception(2), rt.Invalid)

    def test_explicit_documentation_exemption_keeps_asset_protection(self):
        self.init()
        for stage in ('design', 'review', 'approval'):
            self.stage(stage)
        doc = str(self.work / 'notes')
        exemption = dict(unit='U01', files=[doc], approval_ref='approved#docs', preservation_ref='unchanged')
        fields = dict(phase='plan', evidence='plan', approval='confirmed', first_unit='U01', exemptions=[exemption])
        self.refuse('phase', **fields, existing_tests=[])
        asset = self.work / 'suite.nohint'
        asset.write_bytes(b'suite')
        self.call('phase', **fields, existing_tests=[str(asset)])
        base = dict(input_id='v1', files=[doc, str(asset)], dirs=[], conditions='browser tests',
                    checks=[dict(id='screen', command=None, kind='browser', cases=[])])
        self.call('phase', phase='baseline', plan=base, evidence='plan', tasks_sha256=self.task_plan())
        self.monitor()
        self.bind(rt.RUNNER, 'runner')
        self.commands = []
        self.register_v2(interaction=['screen'])
        self.dispatch_v2(interaction=True)
        self.call('finish', **self.ex, outcome='complete')
        refs = [dict(request_id='run', report_sha256=self.ex['report_sha256'], check_ids=['screen'], decision_ref='ok')]
        self.call('protect', files=[str(asset)])
        self.call('phase', phase='test', unit='U01', evidence='baseline', batch_refs=refs)
        asset.write_bytes(b'changed')
        red = dict(phase='red', plan=dict(base, checks=[]), evidence='doc only')
        self.refuse('phase', **red)
        asset.write_bytes(b'suite')
        self.call('phase', **red)
        self.refuse('task-complete', item='U01-T1', decision='pass', evidence='not run', batch_refs=[])
        self.call('task-complete', item='U01-T1', decision='not-applicable', evidence='preserved',
                  not_applicable='approved#docs')
        self.assertIn('- [x] U01-T1', self.tasks.read_text())
        self.refuse('phase', phase='develop', evidence='skip', not_applicable='free text')
        self.call('phase', phase='develop', evidence='docs', not_applicable='approved#docs')
        self.bind(rt.DEV, 'dev')
        self.refuse('request', role=rt.DEV, mode='work', request_id='dev', step='U1', input_id='v1',
                    files=[str(self.work / 'other')])
        msg = self.request(rt.DEV, 'dev', files=[doc])
        self.call('ack', **msg)
        self.assertIsNone(rt.edit(self.event(doc, rt.DEV, 'dev')))

    def test_missing_result_blocks_collection_not_recovery_and_no_legacy_mix(self):
        self.setup_v2()
        self.register_v2()
        self.dispatch_v2()
        self.now += 5
        self.write_batch()
        self.refuse('finish', **self.ex, command_id='a', outcome='complete')
        p = self.folder / 'a.results.jsonl'
        p.unlink()
        self.refuse('finish', **self.ex, outcome='complete')
        self.call('finish', **self.ex, outcome='blocked')
        self.assertEqual(self.s['history']['run']['exit']['usable'], ['check-b'])
        self.register_v2('cover')
        self.refuse('authorize-batch', **self.auth)

    def test_member_clock_replacement_and_report_bound(self):
        self.setup_v2()
        self.register_v2()
        self.dispatch_v2()
        self.now += 2
        self.write_batch(('claimed', 'pending'), 'running')
        for i in (1, 2):
            if i == 2:
                self.call('monitor-stop', monitor_generation=1, evidence='renew')
                self.write_batch(('exited', 'claimed'), 'running')
                self.monitor()
                self.refuse('checkpoint', **dict(cp, evidence='old member'))
            cp = dict(self.msg, ordinal=i, command_id='ab'[i - 1], seconds=600, evidence='point' + str(i))
            self.call('checkpoint', **cp)
            self.assertEqual(self.s['pending']['run']['deadline'], 1089 + i)
        self.refuse('progress', **dict(self.msg, evidence='not done'))
        self.write_batch()
        self.call('progress', **dict(self.msg, evidence='all done'))
        self.assertEqual(self.s['pending']['run']['deadline'], 1602)
        self.now += 600
        self.call('progress', **dict(self.msg, evidence='checked AC'))
        self.assertEqual(self.s['pending']['run']['deadline'], 2202)
        self.refuse('progress', **dict(self.msg, evidence='more'))
        self.refuse('checkpoint', **dict(cp, evidence='resurrect'))

    def test_manual_recovery_checks_every_receipt_even_with_broken_intent(self):
        self.setup_v2()
        self.register_v2()
        self.dispatch_v2()
        self.now += 2
        self.write_batch(('claimed', 'pending'), 'running')
        self.call('cancel', evidence='cancelled')
        self.assertIn('stopped_batch', self.s['pending']['run'])
        self.refuse('exit', **self.ex)
        (self.folder / '.batch.json').write_bytes(b'{')
        p = self.folder / 'a.json'
        raw = p.read_bytes()
        rec = json.loads(raw)
        rec['child']['pid'] = os.getpid()
        p.write_text(json.dumps(rec))
        audit = dict(self.ex, boot_id=self.boot, identity_audit='owner', process_audit='descendants',
                     process_state='absent', inventory={}, command_digests={c['id']: self.sha(c) for c in self.commands})
        fields = dict(previous_session_id='s1', workspace=str(self.work), owner_exit='ended', evidence='verified',
                      exits={'run': audit}, user_confirmation='confirmed')
        for live in [True, False]:
            if not live:
                p.write_bytes(raw)
            audit['inventory'] = {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in self.folder.iterdir()}
            audit['inventory'].update({'b.json': None, 'b.results.jsonl': None, 'a.results.jsonl': None})
            if live:
                self.refuse('archive-cancelled', **fields)
        self.refuse('archive-cancelled', **dict(fields, user_confirmation=False))
        self.call('archive-cancelled', **fields)
        self.assertEqual(self.s['phase'], 'closed')

    def test_pending_tail_dangling_link_and_missing_claim(self):
        self.setup_v2()
        self.register_v2()
        self.dispatch_v2()
        self.now += 4
        self.write_batch(('exited', 'claimed'), 'running')
        (self.folder / 'b.json').unlink()
        self.call('freeze', request_id='run', evidence='stalled')
        self.refuse('exit', **self.ex)
        self.write_batch(('exited', 'not_run'), 'stopped', 'cancelled')
        stray = self.folder / 'b.results.jsonl'
        stray.symlink_to('missing')
        self.refuse('exit', **self.ex)
        stray.unlink()
        self.call('exit', **self.ex)

    def test_supplement_only_replaces_unexecuted_checks(self):
        self.setup_v2()
        self.register_v2()
        self.commands[1]['requires'] = ['a']
        self.dispatch_v2()
        self.now += 3
        self.write_batch(('exited', 'not_run'), 'finished', 'dependency')
        self.refuse('finish', **self.ex, outcome='complete')
        self.call('finish', **self.ex, outcome='blocked')
        ref = dict(request_id='run', report_sha256=self.ex['report_sha256'], check_ids=['check-a'], decision_ref='AC')
        self.refuse('phase', phase='test', unit='U01', batch_refs=[ref], evidence='missing')
        self.register_v2('repair', supplements=[dict(request_id='run', check_ids=['check-b'], reason='resolved')])
        self.refuse('authorize-batch', **self.auth)
        self.auth.update(commands=[dict(self.commands[1], requires=[])], checks=['check-b'])
        self.dispatch_v2()
        self.write_batch(('exited',))
        self.call('finish', **self.ex, outcome='complete')
        refs = [ref, dict(ref, request_id='repair', check_ids=['check-b'])]
        self.call('phase', phase='test', unit='U01', batch_refs=refs, evidence='all checked')

    def test_browser_reentry_and_final_scope(self):
        self.setup_v2(browser=True)
        self.refuse('request', mode='work', role=rt.RUNNER, request_id='fake', input_id='v1', step='U1',
                    files=[str(self.task / 'verification/fake/baseline.md')], interaction=['other'])
        for i, stage in enumerate(('baseline', 'red', 'red', 'verify', 'final')):
            if i:
                self.call('phase', phase=stage, evidence='review', plan=self.plan,
                          batch_refs=refs if i >= 3 else [], reopen_ref='repeat' if i == 2 else None)
            if i == 2:
                self.refuse('phase', phase='develop', evidence='stale', batch_refs=refs)
            rid = 'screen-' + str(i)
            self.register_v2(rid, interaction=['screen'])
            self.dispatch_v2(interaction=True)
            self.refuse('finish', outcome='complete', **dict(self.ex, interaction_ref=''))
            self.call('finish', outcome='complete', **self.ex)
            refs = [dict(request_id=rid, report_sha256=self.ex['report_sha256'], check_ids=['screen'], decision_ref='ok')]
            if i == 0:
                self.call('protect', files=[str(self.asset)])
                self.call('phase', phase='test', unit='U01', evidence='review', batch_refs=refs)
            if i == 2:
                self.call('task-complete', item='U01-T1', decision='pass', evidence='red', batch_refs=refs)
                self.call('phase', phase='develop', evidence='red', batch_refs=refs)
                self.bind(rt.DEV, 'dev')
                self.refuse('request', role=rt.DEV, mode='work', request_id='modify', input_id='v1',
                            step='U1', files=[str(self.asset)])
                self.call('task-complete', item='U01-T2', decision='no-change', evidence='checked',
                          no_change_ref='decisions#no-change')
            if i in (3, 4):
                self.call('task-complete', item='U01-T3' if i == 3 else 'F01', decision='pass',
                          batch_refs=refs, evidence='verified')
        self.call('task-complete', item='F02', decision='pass', evidence='reconciled')
        self.assertIsNone(self.s['unit'])
        self.refuse('phase', phase='develop', evidence='who')
        self.refuse('phase', phase='develop', unit='U9', evidence='unknown')
        self.call('phase', phase='code-review', evidence='review', batch_refs=refs)
        self.bind(rt.CODE, 'reviewer')
        report = self.task / 'reviews/code-1.md'
        review = self.request(rt.CODE, 'review', files=[report])
        self.call('ack', **review)
        report.parent.mkdir()
        report.write_text('No findings')
        self.call('finish', outcome='complete', **review)
        self.call('task-complete', item='F03', decision='pass', evidence='review checked',
                  request_id='review', user_ref='confirmed', resolution_ref='none selected')
        self.call('monitor-stop', monitor_generation=1, evidence='summary')
        (self.work / 'missing').write_text('drift')
        self.refuse('phase', phase='summary', evidence='wrong stamp', batch_refs=refs)
        (self.work / 'missing').unlink()
        self.call('phase', phase='summary', evidence='final', batch_refs=refs)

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
