"""Ordinary protocol tests. No production switch, host role, network or elevation."""

import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

import test_teamdev_runtime as fixture


rt = fixture.rt
policy = rt.authority
runner = rt.helper('runner')
WINDOW = dict(preflight=100, interaction=0, report=170, margin=20)


def fresh(r):
    # This is intentionally not an init parameter or a migration command.
    root = rt.store()
    with rt.lock(root, create=True):
        s = rt.initial(root, r.task, r.session, r.work, r.boot)
        policy.initialize(s)
        for name in ('attempts', 'witnesses'):
            (r.task / '.runtime' / name).mkdir(mode=0o700)
        s.update(revision=1, updated=r.now)
        rt.save(r.state, dict(s, checksum=rt.digest(s)))
        for p in rt.indexes(root, s):
            rt.save(p, rt.owner(s))
        r.s = s
    for phase in ('design', 'review', 'approval', 'plan'):
        r.stage(phase)


def coverage(plan, count=1):
    keys = ['baseline', 'final'] + [f'U{i:02}:{phase}' for i in range(1, count + 1) for phase in ('red', 'verify')]
    return {k: policy.coverage(plan) for k in keys}


def issue(code='CAPTURE_INCOMPLETE', observation=True, **changes):
    return dict(dict(code=code, observation=observation, effects='none', group='check-a', resource='a',
                     evidence='visibility', owner='author', remedy='review observations'), **changes)


class Protocol(unittest.TestCase):
    def setUp(self):
        r = self.r = fixture.Runtime()
        r.setUp()
        self.addCleanup(r.doCleanups)
        self.call, self.refuse = r.call, r.refuse
        r.boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        r.now = time.monotonic()
        fresh(r)
        self.home = r.root / 'private home'
        self.home.mkdir(mode=0o700)
        self.script = r.work / 'counter.py'
        self.script.write_bytes(b"with open('../counter', 'a') as f: f.write('x')\n")
        self.probe = r.work / 'probe.py'
        self.probe.write_bytes(policy.PROBE)
        self.count = r.root / 'counter'
        self.formal = self.command([runner.SYSTEM_PYTHON, '-I', '-B', str(self.script)])
        self.diag = self.command([runner.SYSTEM_PYTHON, '-I', '-B', str(self.probe), str(self.script)])
        checks = [dict(id='check-a', kind='build', command='a', cases=[])]
        conditions = policy.ordinary_conditions(checks, [self.formal])
        conditions['diagnostics']['a'] = policy.entry(self.diag)
        self.plan = dict(input_id='v1', files=[str(self.script), str(self.probe)], dirs=[str(r.work)],
                         conditions=conditions, checks=checks)
        self.handoff = dict(phase='baseline', evidence='verified', plan=self.plan,
                            tasks_sha256=r.task_plan(), coverage=coverage(self.plan))

    def command(self, argv):
        cap = dict(format='build', stream=None, approval_ref='read', rules=[], mapping=None,
                   limits=dict(event_bytes=1024, output_bytes=65536, buffer_bytes=8192))
        return dict(id='a', argv=argv, cwd=str(self.r.work), timeout=5, kind='build', capture=cap,
                    requires=[], exec_profile=runner.ordinary_profile(argv, str(self.home)))

    @property
    def s(self):
        return self.r.s

    def start(self):
        self.call('phase', **self.handoff)
        self.r.monitor()
        self.r.bind(rt.RUNNER, 'runner')

    def request(self, rid='run', **kwargs):
        self.r.commands = [self.diag if 'diagnostic' in kwargs else self.formal]
        self.r.register_v2(rid, window=WINDOW, **kwargs)
        self.r.auth.update(checks=['check-a'], batch_budget=5, host_timeout=70)

    def ready(self, rid='run', host=70, **kwargs):
        self.request(rid, **kwargs)
        self.call('authorize-batch', **dict(self.r.auth, host_timeout=host))
        self.call('dispatched', request_id=rid)
        self.call('launched', request_id=rid, task_id='first')
        self.msg = dict(self.r.msg, batch_sha256=self.s['pending'][rid]['batch_sha256'])
        self.ack = dict(self.msg, task_id='first', terminal='ack delivered')
        self.call('ack', **self.ack)
        self.launch = dict(self.msg, ack_revision=self.s['revision'], task_id='second')
        self.exit = dict(self.launch, task_id='first', execution_task_id='second', terminal='done',
                         command_exit='foreground exited', no_writers='checked', side_effects='none',
                         process_audit='host task exited')

    def cli(self, action='run-batch', success=True):
        r = self.r
        result = subprocess.run([sys.executable, '-I', '-B', str(fixture.SCRIPT.with_name('runner.py')),
                                 action, str(r.task), self.msg['request_id'], '1', self.msg['batch_sha256']],
                                capture_output=True, timeout=8, env={})
        self.assertEqual(result.returncode == 0, success, result.stderr)
        r.now = time.monotonic()

    def finish(self, issues=None, **changes):
        rt.edit(self.r.event(self.r.report, rt.RUNNER, 'runner'))
        self.r.report.write_bytes(b'checked')
        self.r.deny(self.r.report, rt.RUNNER, 'runner')
        args = dict(self.exit, report_sha256=hashlib.sha256(b'checked').hexdigest(),
                    outcome='blocked' if issues else 'complete', issues=issues or [], **changes)
        self.call('finish', **args)

    def inspect(self, rid, invalid=(), checks=None, **extra):
        args = dict(role=rt.RUNNER, mode='inspect', request_id=rid, step='review', input_id='v1',
                    window=WINDOW, checks=checks or ['check-a'])
        self.call('request', **args)
        self.call('dispatched', request_id=rid)
        self.call('launched', request_id=rid, task_id='review')
        msg = dict(args, agent_id='runner', generation=1, task_id='review', evidence='bound')
        self.call('ack', **msg)
        self.r.deny(self.r.task / 'verification' / rid / 'baseline.md', rt.RUNNER, 'runner')
        for resolution in invalid:
            self.refuse('finish', **msg, terminal='done', review='checked', outcome='ready', resolutions=resolution)
        self.call('finish', **msg, terminal='done', review='checked', **extra)

    def test_approval_preserves_actions_not_repaired_fixture_bytes(self):
        self.start()
        for kind in ('entries', 'diagnostics'):
            for field, value in (('repeat', 'once'), ('action', '0' * 64), ('resource', 'other')):
                changed = copy.deepcopy(self.plan)
                changed['conditions'][kind]['a'][field] = value
                self.refuse('phase', phase='baseline', evidence='reopen', reopen_ref='modified', plan=changed)
        before = policy.coverage(self.plan)
        self.script.write_bytes(b'pass\n')
        repaired = self.command(self.formal['argv'])
        self.assertNotEqual(policy.entry(repaired)['sha256'], policy.entry(self.formal)['sha256'])
        self.plan['conditions']['entries']['a'] = policy.entry(repaired)
        self.assertEqual(policy.coverage(self.plan), before)

    def browser_cancel(self, execute=False, lost=False, resource=None):
        checks = [dict(id='screen', kind='browser', command=None, cases=[])]
        self.plan.update(checks=checks, conditions=policy.ordinary_conditions(checks, []))
        if resource:
            self.plan['conditions']['browser_resources'] = {'screen': str(resource)}
        self.handoff.update(coverage=coverage(self.plan))
        self.start()
        r = self.r
        r.commands = []
        r.register_v2('browser', interaction=['screen'], window=dict(WINDOW, interaction=60))
        self.call('dispatched', request_id='browser')
        self.call('launched', request_id='browser', task_id='ack')
        msg = dict(r.msg, task_id='ack', interaction_sha256=self.s['pending']['browser']['interaction_sha256'])
        self.call('ack', **msg, terminal='ack ended')
        msg['ack_revision'] = self.s['revision']
        if execute:
            self.call('execution-launched', **dict(msg, task_id='interactive'))
            msg.update(execution_task_id='interactive', execution_terminal='browser stopped')
        if lost:
            self.call('monitor-hold', monitor_generation=1, boundary=None, evidence='unexpected exit')
            msg.update(not_cancelled=True)
        else:
            self.call('cancel', evidence='cancelled')
        r.deny(r.report, rt.RUNNER, 'runner')
        return dict(msg, terminal='host exited', process_audit='no active sessions', process_state='absent',
                    effects_absent=True, side_effects='none', no_writers='closed', report_sha256=None,
                    interaction_audit='no remaining interactions')

    def test_cancelled_browser_before_execution_can_exit_without_a_report(self):
        ex = self.browser_cancel()
        for changes in (dict(task_id='wrong'), dict(ack_revision=-1), dict(no_writers=''), dict(effects_absent=False),
                        dict(process_state='active'), dict(interaction_sha256='bad'), dict(usable=['screen'])):
            self.refuse('exit', **dict(ex, **changes))
        self.call('exit', **ex)
        self.call('monitor-exited', monitor_generation=1, task_id='mon', timer_id='timer', evidence='exited')
        self.call('close')
        self.assertEqual(self.s['phase'], 'closed')
        self.assertFalse(self.r.report.exists())
        self.assertEqual(self.s['history']['browser']['exit']['usable'], [])
        self.assertEqual(self.s['authority']['reservations']['browser']['state'], 'consumed')

    def test_cancelled_browser_after_execution_needs_both_host_terminals(self):
        ex = self.browser_cancel(execute=True)
        args = dict(previous_session_id=self.r.session, workspace=str(self.r.work), owner_exit='ended',
                    evidence='audited', user_confirmation='confirmed',
                    monitor_exits={'1': dict(task_id='mon', timer_id='timer', terminal='ended')})
        for changes in (dict(execution_task_id='other'), dict(execution_terminal=''), dict(interaction_audit='')):
            self.refuse('archive-cancelled', exits={'browser': dict(ex, **changes)}, **args)
        self.call('archive-cancelled', exits={'browser': ex}, **args)
        self.assertEqual(self.s['phase'], 'closed')
        self.assertEqual(self.s['history']['browser']['exit']['usable'], [])
        self.assertEqual(self.s['authority']['reservations']['browser']['state'], 'consumed')

    def test_browser_monitor_loss_preserves_unaudited_exit_and_requires_explicit_reentry(self):
        r = self.r
        ex = self.browser_cancel(execute=True, lost=True)
        original = r.report
        for change in (dict(execution_terminal=''), dict(effects_absent=False), dict(not_cancelled=False),
                       dict(report_sha256='invented'), dict(outcome='complete')):
            self.refuse('exit', **dict(ex, **change))
        self.call('exit', **ex)
        self.assertFalse(self.s['pending'] or self.s['recoveries'] or rt.sources(self.s))
        self.assertEqual(self.s['history']['browser']['outcome'], 'interaction-interrupted')
        self.assertEqual(self.s['history']['browser']['exit']['usable'], [])
        self.assertEqual(self.s['authority']['reservations']['browser']['state'], 'consumed')
        self.call('monitor-exited', monitor_generation=1, task_id='mon', timer_id='timer', evidence='exited')
        r.monitor()
        args = dict(role=rt.RUNNER, request_id='again', step='again', input_id='v1', mode='work',
                    files=[str(r.task / 'verification/again/baseline.md')], interaction=['screen'],
                    window=dict(WINDOW, interaction=60))
        self.refuse('request', **args)
        self.refuse('phase', phase='test', unit='U01', evidence='no results', batch_refs=[])
        self.call('phase', phase='baseline', evidence='same input', plan=self.plan, reopen_ref='review loss')
        self.refuse('request', **args)
        self.inspect('review-loss', checks=['screen'], outcome='ready', resume_interactions=['browser'])
        self.call('request', **args)
        self.assertFalse(rt.sources(self.s) or original.exists())
        self.assertEqual(self.s['authority']['reservations']['browser']['state'], 'consumed')

    def test_browser_monitor_loss_can_be_reconciled_on_takeover_without_replaying(self):
        ex = self.browser_cancel(lost=True)
        args = dict(previous_session_id=self.r.session, workspace=str(self.r.work), owner_exit='ended',
                    evidence='verified exit', user_confirmation='confirmed',
                    monitor_exits={'1': dict(task_id='mon', timer_id='timer', terminal='ended')})
        self.r.session = 'replacement'
        self.refuse('resume', exits={'browser': dict(ex, process_state='unknown')}, **args)
        self.call('resume', exits={'browser': ex}, **args)
        self.assertFalse(self.s['pending'] or self.s['recoveries'] or rt.sources(self.s))
        self.assertEqual(self.s['history']['browser']['outcome'], 'interaction-interrupted')
        self.assertEqual(self.s['authority']['reservations']['browser']['state'], 'consumed')
        self.r.monitor()
        self.r.bind(rt.RUNNER, 'replacement-runner')
        self.assertFalse(self.r.report.exists())

    def reapprove(self):
        m = self.s['monitor']
        self.call('monitor-stop', monitor_generation=m['generation'], task_id=m['task_id'],
                  timer_id=m['timer_id'], evidence='exited')
        for stage in ('design', 'review', 'approval'):
            self.r.stage(stage)
        self.call('phase', phase='plan', approval='reviewed-revision-2', evidence='approved revision')
        self.call('phase', phase='baseline', evidence='new reviewed plan', tasks_sha256=self.r.task_plan(),
                  plan=self.plan, coverage=coverage(self.plan))
        self.r.monitor()

    def test_browser_exit_crosses_reapproval_only_with_a_matching_resource_review(self):
        ex = self.browser_cancel(execute=True, lost=True, resource=self.script)
        self.call('exit', **ex)
        self.call('monitor-exited', monitor_generation=1, task_id='mon', timer_id='timer', evidence='exited')
        self.r.monitor()
        old_scope = self.s['authority']['scope']
        checks = [dict(id=name, kind='browser', command=None, cases=[]) for name in ('renamed', 'unrelated')]
        conditions = policy.ordinary_conditions(checks, [])
        conditions['browser_resources'] = dict(renamed=str(self.script), unrelated=str(self.probe))
        self.plan.update(checks=checks, conditions=conditions)
        self.reapprove()
        self.assertNotEqual(old_scope, self.s['authority']['scope'])
        args = dict(role=rt.RUNNER, request_id='again', step='new', input_id='v1', mode='work',
                    files=[str(self.r.task / 'verification/again/baseline.md')], interaction=['renamed'],
                    window=dict(WINDOW, interaction=60))
        self.refuse('request', **args)
        self.call('request', **dict(args, request_id='other', interaction=['unrelated'],
                                    files=[str(self.r.task / 'verification/other/baseline.md')]))
        self.call('withdraw', request_id='other', evidence='not dispatched')
        with self.assertRaises(rt.Invalid):
            self.inspect('unrelated-review', checks=['unrelated'], outcome='ready', resume_interactions=['browser'])
        self.call('finish', role=rt.RUNNER, request_id='unrelated-review', input_id='v1', agent_id='runner',
                  generation=1, task_id='review', evidence='reviewed', terminal='done', review='verified', outcome='ready')
        self.refuse('request', **args)
        self.inspect('new-review', checks=['renamed'], outcome='ready', resume_interactions=['browser'])
        self.call('request', **args)
        self.assertEqual(self.s['pending']['again']['grant']['scope'], self.s['authority']['scope'])
        self.assertEqual(self.s['history']['browser']['grant']['scope'], old_scope)
        self.assertEqual(self.s['authority']['reservations']['browser']['state'], 'consumed')
        self.assertFalse(rt.sources(self.s))

    def test_repaired_foreground_after_reapproval_checks_old_receipts_and_new_profile(self):
        self.start()
        self.ready()
        self.call('execution-launched', **self.launch)
        self.cli('reject-batch')
        self.finish([issue('SUPERVISION_UNSUPPORTED', False)])
        old_scope = self.s['authority']['scope']
        key, = self.s['authority']['issues']
        previous = self.formal
        self.script.write_bytes(b"with open('../counter', 'a') as f: f.write('repaired')\n")
        self.formal = self.command(previous['argv'])
        self.plan['conditions']['entries']['a'] = policy.entry(self.formal)
        self.reapprove()
        self.assertNotEqual(old_scope, self.s['authority']['scope'])
        self.assertNotEqual(self.s['history']['run']['input_stamp'], rt.context(self.s)['input_stamp'])
        self.request('premature')
        self.refuse('authorize-batch', **self.r.auth)
        self.call('withdraw', request_id='premature', evidence='await review')
        proof = dict(kind='foreground', difference='reviewed replacement fixture', commands=[self.formal],
                     batch_budget=5, host_timeout=80, stop_method='cancel-batch')
        self.inspect('new-conditions', outcome='ready', resolutions={key: proof},
                     invalid=[{key: dict(proof, commands=[previous])}, {key: dict(kind='foreground', difference='changed')}])
        self.ready('repaired', host=80)
        self.call('execution-launched', **self.launch)
        self.cli()
        self.finish()
        self.assertEqual(self.count.read_bytes(), b'repaired')
        self.assertEqual(self.s['authority']['issues'][key]['scope'], old_scope)
        self.assertEqual(set(rt.sources(self.s)), {'repaired'})

    def test_supervision_reinspection_checks_concrete_foreground_envelope(self):
        self.start()
        self.inspect('first', outcome='blocked', issues=[issue('SUPERVISION_UNSUPPORTED', False)])
        key, = self.s['authority']['issues']
        proof = dict(kind='foreground', difference='registered foreground time and cleanup', commands=[self.formal],
                     batch_budget=5, host_timeout=70, stop_method='cancel-batch')
        invalid = [{key: dict(proof, **change)} for change in (dict(host_timeout=69), dict(batch_budget=4),
                   dict(commands=[self.diag]), dict(commands=[]), dict(stop_method='kill'), dict(host_timeout=True))]
        invalid.append({key: dict(kind='foreground', difference='trust me')})
        self.inspect('second', outcome='ready', invalid=invalid, resolutions={key: proof})
        self.request('changed')
        self.refuse('authorize-batch', **dict(self.r.auth, host_timeout=80))
        self.call('withdraw', request_id='changed', evidence='unreviewed')
        self.inspect('revised', outcome='ready', resolutions={key: dict(proof, host_timeout=80)},
                     invalid=[{key: dict(proof, host_timeout=69)}])
        self.request('obsolete')
        self.refuse('authorize-batch', **self.r.auth)
        self.call('withdraw', request_id='obsolete', evidence='previous envelope')
        self.ready('valid', host=80)
        self.call('execution-launched', **self.launch)
        self.cli()
        self.finish()
        self.assertEqual(self.count.read_bytes(), b'x')

    def test_supervision_rejection_requires_the_original_witness_and_no_business_execution(self):
        self.start()
        self.ready()
        self.call('execution-launched', **self.launch)
        self.cli('reject-batch')
        self.finish([issue('SUPERVISION_UNSUPPORTED', False)])
        self.assertFalse(self.count.exists())
        key, = self.s['authority']['issues']
        proof = dict(kind='foreground', difference='confirmed foreground bounds', commands=[self.formal],
                     batch_budget=5, host_timeout=80, stop_method='cancel-batch')
        witness = self.r.task / '.runtime/witnesses/run.json'
        sealed = witness.read_bytes()
        witness.write_bytes(b'{}')
        with self.assertRaises(rt.Invalid):
            self.inspect('recheck', outcome='ready', resolutions={key: proof})
        self.assertNotIn('resolved', self.s['authority']['issues'][key])
        witness.write_bytes(sealed)
        self.call('finish', role=rt.RUNNER, request_id='recheck', input_id='v1', agent_id='runner', generation=1,
                  task_id='review', evidence='reviewed', terminal='done', review='verified', outcome='ready',
                  resolutions={key: proof})
        self.ready('retry', host=80, supplements=[dict(request_id='run', reason='supervised', check_ids=['check-a'])])
        self.call('execution-launched', **self.launch)
        self.cli()
        self.finish()
        self.assertEqual(self.count.read_bytes(), b'x')

    def test_completed_execution_is_not_a_supervision_rejection(self):
        self.start()
        self.ready()
        self.call('execution-launched', **self.launch)
        self.cli()
        self.finish([issue('SUPERVISION_UNSUPPORTED', False)])
        key, = self.s['authority']['issues']
        proof = dict(kind='foreground', difference='updated', commands=[self.formal],
                     batch_budget=5, host_timeout=80, stop_method='cancel-batch')
        self.inspect('recheck', outcome='ready', invalid=[{key: proof}])
        self.assertNotIn('resolved', self.s['authority']['issues'][key])
        self.assertEqual(self.count.read_bytes(), b'x')

    def test_supervision_review_can_follow_the_same_resource_to_a_larger_check_set(self):
        commands, checks = self.shared()
        self.inspect('first', outcome='blocked', issues=[issue('SUPERVISION_UNSUPPORTED', False)])
        key, = self.s['authority']['issues']
        proof = dict(kind='foreground', difference='verified dependency', commands=commands[:2],
                     batch_budget=10, host_timeout=75, stop_method='cancel-batch')
        self.inspect('limited', outcome='ready', resolutions={key: proof})
        ids = [c['id'] for c in checks]
        self.call('phase', phase='baseline', evidence='same plan', reopen_ref='full set', plan=self.plan)
        self.inspect('expanded', outcome='ready', checks=ids, invalid=[{key: proof}],
                     resolutions={key: dict(proof, commands=commands, batch_budget=15, host_timeout=80)})
        self.request('all')
        self.call('authorize-batch', **dict(self.r.auth, checks=ids, commands=commands, batch_budget=15, host_timeout=80))
        self.assertEqual(self.s['authority']['reservations']['all']['state'], 'reserved')

    def test_supervision_proof_cannot_clear_host_scope_or_unknown_effects(self):
        self.start()
        self.inspect('first', outcome='blocked', issues=[issue('HOST_PERMISSION_DENIED', False),
                     issue('APPROVAL_SCOPE_MISMATCH', False), issue('SUPERVISION_UNSUPPORTED', False, effects='unknown')])
        proof = dict(kind='foreground', difference='budget', commands=[self.formal],
                     batch_budget=5, host_timeout=70, stop_method='cancel-batch')
        invalid = [{key: proof} for key in self.s['authority']['issues']]
        self.inspect('second', outcome='ready', invalid=invalid)
        self.request('blocked')
        self.refuse('authorize-batch', **self.r.auth)
        self.assertFalse(self.count.exists() or self.s['authority']['reservations'])

    def test_mixed_plan_requires_separate_browser_and_command_grants(self):
        self.plan['checks'].append(dict(id='screen', kind='browser', command=None, cases=[]))
        self.plan['conditions']['groups']['screen'] = 'screen'
        self.handoff['coverage'] = coverage(self.plan)
        self.start()
        self.request('mixed')
        self.refuse('authorize-batch', **dict(self.r.auth, checks=['check-a', 'screen']))
        self.refuse('dispatched', request_id='mixed')
        self.assertIsNone(self.s['pending']['mixed']['dispatched'])
        self.assertFalse(self.s['authority']['reservations'] or self.count.exists())
        self.call('withdraw', request_id='mixed', evidence='split work')
        self.ready('build')
        self.call('execution-launched', **self.launch)
        self.cli()
        self.finish()
        self.assertEqual(self.s['history']['build']['exit']['usable'], ['check-a'])
        self.r.register_v2('browser', interaction=['screen'], window=dict(WINDOW, interaction=60))
        self.call('dispatched', request_id='browser')
        self.assertEqual(self.s['pending']['browser']['interaction'], ['screen'])
        self.assertEqual(set(self.s['authority']['reservations']), {'build', 'browser'})

    def test_protocol_isolation_and_offline_only(self):
        for change in (dict(launcher='broker'), dict(effects=['paid']), dict(kind='root'), dict(extra=True)):
            plan = dict(self.plan, conditions=dict(self.plan['conditions'], **change))
            self.refuse('phase', **dict(self.handoff, plan=plan))
        self.start()
        self.request()
        self.refuse('authorize-batch', **self.r.auth, privilege=dict(mode='root', approval_ref='forged'))
        self.refuse('authorize-batch', **dict(self.r.auth, commands=[self.diag]))
        self.assertFalse(self.s['authority']['reservations'])
        self.call('authorize-batch', **self.r.auth)
        for target in (1, 2, 4, True):
            damaged = dict(self.s, schema=target)
            rt.save(self.r.state, dict(damaged, checksum=rt.digest(damaged)))
            with self.assertRaises(rt.Invalid):
                rt.read_state(self.r.task)

    def test_commit_wait_and_exactly_one_execution(self):
        self.start()
        self.ready()
        original = self.r.state.read_bytes()
        self.call('ack', **self.ack)
        self.call('ack', expected_revision=self.launch['ack_revision'] - 1, **self.ack)
        self.assertEqual(original, self.r.state.read_bytes())
        self.refuse('ack', **dict(self.ack, task_id='other'))
        self.refuse('execution-launched', **dict(self.launch, generation=2))
        self.r.deny(self.r.report, rt.RUNNER, 'runner')
        self.cli(success=False)
        self.assertFalse(self.count.exists())
        self.call('redeliver', **self.launch, inactive=True, host_audit='not delivered')
        self.refuse('redeliver', **self.launch, inactive=True, host_audit='again')
        wait = dict(request_id='run', task_dir=str(self.r.task), session_id=self.r.session, phase='baseline',
                    agent_id='runner', generation=1, batch_sha256=self.msg['batch_sha256'],
                    ack_revision=self.launch['ack_revision'])
        with patch.object(rt.time, 'sleep', side_effect=lambda _: self.call('execution-launched', **self.launch)):
            self.assertEqual(rt.wait_ready(wait)['pending']['execution_task_id'], 'second')
        cli = subprocess.run([sys.executable, '-I', '-B', str(fixture.SCRIPT), 'pending', '--wait-ready'],
                             input=json.dumps(wait), text=True, capture_output=True, timeout=5, env={})
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertTrue(json.loads(cli.stdout)['pending']['grant']['active'])
        self.assertNotIn('argv', cli.stdout)
        with self.assertRaises(rt.Invalid):
            rt.wait_ready(dict(wait, generation=2))
        self.refuse('execution-launched', **self.launch)
        self.cli()
        self.cli(success=False)
        self.finish()
        self.assertEqual(self.count.read_bytes(), b'x')
        self.assertEqual(self.s['history']['run']['exit']['usable'], ['check-a'])
        self.assertEqual(self.s['authority']['reservations']['run']['state'], 'consumed')

    def test_serial_window_and_exact_boundary(self):
        self.start()
        self.request()
        self.r.now = self.s['monitor']['expires'] - 480
        self.refuse('authorize-batch', **dict(self.r.auth, host_timeout=1500))
        self.call('authorize-batch', **self.r.auth)
        for remaining in (480, 240):
            self.r.now = self.s['monitor']['expires'] - remaining
            self.refuse('dispatched', request_id='run')
        self.call('monitor-stop', monitor_generation=1, task_id='mon', timer_id='timer', evidence='stopped')
        self.r.monitor()
        self.call('dispatched', request_id='run')
        self.refuse('dispatched', request_id='run')
        self.call('launched', request_id='run', task_id='first')
        self.r.now += 120
        self.refuse('ack', **self.r.msg, task_id='first', terminal='late',
                    batch_sha256=self.s['pending']['run']['batch_sha256'])
        self.assertFalse(self.s['pending']['run']['acked'])

    def test_drift_revocation_before_claim_no_fake_rejection(self):
        self.start()
        self.ready()
        self.call('execution-launched', **self.launch)
        self.script.write_bytes(b'changed')
        self.call('stop-before-launch', **self.msg, issues=[issue('UNSAFE_FIXTURE', False)])
        self.cli(success=False)
        audit = dict(self.exit, process_state='absent', not_cancelled=True, call_audit='host audit',
                     call_state='none', effects_absent=True)
        self.refuse('archive-no-launch', **dict(audit, execution_task_id='unknown'))
        self.call('archive-no-launch', **audit)
        self.assertEqual(self.s['history']['run']['outcome'], 'revoked-unstarted')
        self.assertEqual(self.s['authority']['reservations']['run']['state'], 'returned')
        self.assertTrue(self.s['authority']['issues'])
        self.assertFalse(self.r.folder.exists())

    def test_claim_then_drift_is_not_unstarted(self):
        self.start()
        self.ready()
        self.call('execution-launched', **self.launch)
        self.script.write_bytes(b'changed')
        self.cli('reject-batch', success=False)
        self.assertTrue((self.r.task / '.runtime/attempts/run.json').is_file())
        self.call('stop-before-launch', **self.msg, issues=[issue('UNSAFE_FIXTURE', False)])
        audit = dict(self.exit, process_state='absent', not_cancelled=True, call_audit='host audit',
                     call_state='none', effects_absent=True)
        self.refuse('archive-no-launch', **audit)
        self.call('archive-uncertain', **audit, attempt_action='reject-batch', independent='exit reviewed',
                  user_confirmation='audit', barrier_audit='unreleased', identity_audit='verified', boot_id=self.r.boot,
                  command_digests={'a': rt.digest(self.formal)},
                  inventory={k: None for k in ('baseline.md', '.batch.json', 'a.json', 'a.results.jsonl')})
        self.assertEqual(self.s['history']['run']['outcome'], 'execution_unknown')
        self.assertEqual(self.s['authority']['reservations']['run']['state'], 'consumed')

    def test_issues_diagnostic_reservation_and_reinspection(self):
        self.start()
        self.ready()
        self.call('execution-launched', **self.launch)
        self.cli('reject-batch')
        self.finish([issue()])
        original, = self.s['authority']['issues'].values()
        self.assertEqual(self.s['authority']['reservations']['run']['state'], 'returned')
        for i in range(5):
            rid = f'retry{i}'
            self.request(rid)
            self.refuse('authorize-batch', **self.r.auth)
            self.call('withdraw', request_id=rid, evidence='blocked')
        self.assertFalse(self.count.exists())
        self.inspect('review', outcome='ready')
        diagnostic = dict(issue_id=original['id'], request_id='run', group='check-a', version=1)
        self.ready('probe', purpose='diagnostic', diagnostic=diagnostic)
        self.call('execution-launched', **self.launch)
        self.cli()
        self.finish()
        self.assertFalse(self.count.exists())
        self.assertEqual(self.s['history']['probe']['exit']['usable'], [])
        self.assertNotIn('probe', rt.sources(self.s))
        self.request('again', purpose='diagnostic', diagnostic=diagnostic)
        self.refuse('authorize-batch', **self.r.auth)
        self.call('withdraw', request_id='again', evidence='duplicate')
        self.inspect('proof', outcome='ready', resolutions={original['id']: dict(kind='diagnostic', request_id='probe',
                                                                               difference='observed size')})
        self.ready('supplement', supplements=[dict(request_id='run', reason='facts checked', check_ids=['check-a'])])
        self.call('execution-launched', **self.launch)
        self.cli()
        self.finish()
        self.assertEqual(self.count.read_bytes(), b'x')

    def shared(self):
        self.script.write_bytes(b"import sys\nwith open('../counter', 'a') as f: f.write(sys.argv[1])\n")
        commands = []
        for name in ('init', 'a', 'b'):
            cmd = self.command([runner.SYSTEM_PYTHON, '-I', '-B', str(self.script), name])
            commands.append(dict(cmd, id=name, requires=[] if name == 'init' else ['init']))
        checks = [dict(id='check-' + c['id'], kind='build', command=c['id'], cases=[]) for c in commands]
        self.plan.update(checks=checks, conditions=policy.ordinary_conditions(checks, commands))
        self.plan['conditions']['entries']['init']['repeat'] = 'once'
        self.handoff['coverage'] = coverage(self.plan)
        self.start()
        return commands, checks

    def test_shared_initialization_and_dependency_lock_survive_new_id(self):
        r = self.r
        commands, checks = self.shared()
        self.inspect('safety', outcome='blocked', issues=[issue('UNSAFE_FIXTURE', False, fixture=str(self.probe))])
        self.request('locked')
        ids = [c['id'] for c in checks]
        r.auth.update(commands=commands, checks=ids)
        self.refuse('authorize-batch', **r.auth)
        self.refuse('authorize-batch', **dict(r.auth, checks=['check-b'], commands=[commands[-1]]))
        self.assertFalse(self.count.exists() or self.s['authority']['reservations'])
        self.call('withdraw', request_id='locked', evidence='locked')
        self.probe.write_bytes(b'changed fixture data')
        # Baseline inputs may not be silently replaced, even after refusal.
        self.refuse('phase', phase='baseline', evidence='reissue', reopen_ref='draft', plan=self.plan)
        self.probe.write_bytes(policy.PROBE)
        self.assertFalse(self.count.exists())

    def test_shared_initialization_executes_once_in_plan_order(self):
        commands, checks = self.shared()
        self.request('shared')
        self.r.auth.update(commands=commands, checks=[c['id'] for c in checks])
        self.refuse('authorize-batch', **dict(self.r.auth, commands=commands[1:]))
        self.call('authorize-batch', **self.r.auth)
        self.call('dispatched', request_id='shared')
        self.call('launched', request_id='shared', task_id='first')
        self.msg = dict(self.r.msg, batch_sha256=self.s['pending']['shared']['batch_sha256'])
        self.call('ack', **self.msg, task_id='first', terminal='ack')
        ack_revision = self.s['revision']
        self.call('execution-launched', **self.msg, task_id='second', ack_revision=ack_revision)
        self.exit = dict(self.msg, task_id='first', execution_task_id='second', terminal='done',
                         ack_revision=ack_revision, command_exit='exited', no_writers='checked', side_effects='none')
        self.cli()
        self.finish()
        changed = copy.deepcopy(self.plan)
        changed_argv = [*commands[0]['argv'], 'irrelevant']
        renamed = dict(commands[0], argv=changed_argv, exec_profile=runner.ordinary_profile(changed_argv, str(self.home)))
        changed['conditions']['entries']['init'] = dict(policy.entry(renamed), resource='renamed-resource')
        self.refuse('phase', phase='baseline', evidence='same approval', reopen_ref='renamed', plan=changed)
        self.assertEqual(self.count.read_text(), 'initab')
        self.call('phase', phase='baseline', evidence='same baseline', reopen_ref='repeat', plan=self.plan)
        self.request('renamed')
        self.r.auth.update(commands=commands, checks=[c['id'] for c in checks])
        self.refuse('authorize-batch', **self.r.auth)
        self.assertEqual(set(self.s['authority']['reservations']), {'shared'})
        self.assertEqual(self.count.read_text(), 'initab')

    def test_safety_locks_take_precedence_over_diagnostic_exception(self):
        self.start()
        self.inspect('review', outcome='blocked', issues=[issue()])
        self.inspect('recheck', outcome='ready')
        original, = self.s['authority']['issues'].values()
        diagnostic = dict(issue_id=original['id'], request_id='review', group='check-a', version=1)
        self.request('probe', purpose='diagnostic', diagnostic=diagnostic)
        for blocker in (issue('HOST_PERMISSION_DENIED', False), issue('APPROVAL_SCOPE_MISMATCH', False),
                        issue('EXECUTION_UNKNOWN', False, effects='unknown'), issue('TECHNICAL_PROOF_MISSING', False)):
            with self.subTest(blocker=blocker['code']):
                state = copy.deepcopy(self.s)
                policy.record_issues(state, 'review', state['history']['review'], [blocker])
                with self.assertRaises(rt.Invalid):
                    rt.authorize_batch(state, state['pending']['probe'], self.r.auth)
                self.assertFalse(state['authority']['diagnostics'] or state['authority']['reservations'])
        self.assertFalse(self.count.exists())

    def test_multiple_issues_cross_purpose(self):
        self.start()
        self.inspect('review', outcome='blocked', issues=[issue(), issue('UNSAFE_FIXTURE', False),
                                                         issue('SUPERVISION_UNSUPPORTED', False)])
        self.assertEqual(len(self.s['authority']['issues']), 3)
        self.assertFalse(self.s['authority']['reservations'] or self.count.exists())
        self.inspect('second', outcome='ready')
        original = next(i for i in self.s['authority']['issues'].values() if i['observation'])
        diagnostic = dict(issue_id=original['id'], request_id='review', group='check-a', version=1)
        self.request('attempt', purpose='diagnostic', diagnostic=diagnostic)
        self.refuse('authorize-batch', **self.r.auth)
        self.assertFalse(self.s['authority']['reservations'])

    def test_loss_after_witness_seal_and_report_recovery(self):
        self.start()
        self.ready()
        self.call('execution-launched', **self.launch)
        self.cli()
        originals = {p: p.read_bytes() for p in self.r.folder.iterdir()}
        self.call('monitor-hold', monitor_generation=1, boundary=self.r.now, evidence='verified exit time')
        self.assertFalse(self.s['pending']['run'].get('frozen'))
        self.r.deny(self.r.report, rt.RUNNER, 'runner')
        self.call('seal-report', **self.exit)
        self.r.deny(self.r.report, rt.RUNNER, 'runner')
        self.call('monitor-exited', monitor_generation=1, task_id='mon', timer_id='timer', evidence='checked')
        self.r.monitor()
        self.r.deny(self.r.report, rt.RUNNER, 'runner')
        self.call('report-only', **dict(self.launch, task_id='third', command_exit='checked'))
        self.cli(success=False)
        self.finish(report_task_id='third')
        self.assertEqual(self.count.read_bytes(), b'x')
        self.assertTrue(all(p.read_bytes() == data for p, data in originals.items()))

    def test_loss_without_witness_freezes(self):
        self.start()
        self.ready()
        self.call('execution-launched', **self.launch)
        self.call('monitor-hold', monitor_generation=1, boundary=None, evidence='unknown exit time')
        self.assertTrue(self.s['pending']['run']['frozen'])
        self.refuse('seal-report', **self.exit)
        self.cli(success=False)
        self.assertFalse(self.count.exists())
