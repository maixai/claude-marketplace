"""Offline teamdev task decisions, projection and recovery at actual commit boundaries."""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

import test_teamdev_runtime as fixture


rt = fixture.rt


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


class Progress(unittest.TestCase):
    def setUp(self):
        self.r = fixture.Runtime()
        self.r.setUp()
        self.addCleanup(self.r.doCleanups)
        self.call, self.refuse = self.r.call, self.r.refuse

    @property
    def s(self):
        return self.r.s

    def read(self):
        return rt.apply(self.r.payload('status'))

    def assert_checked(self, *items):
        data = self.r.tasks.read_bytes()
        p = self.s['progress']
        self.assertEqual(sha(data), p['after_sha256'])
        plain = re.sub(rb'<!-- teamdev-progress: [0-9]+ -->', b'<!-- teamdev-progress: 0 -->', data)
        self.assertEqual(sha(plain.replace(b'- [x] ', b'- [ ] ')), p['plan_sha256'])
        self.assertEqual([k.decode() for k in re.findall(rb'^- \[x\] (\S+)', data, re.M)], list(items))
        self.assertEqual(set(p['completed']), set(items))
        self.assertEqual(self.read()['progress_status'], 'synced')

    def batch(self):
        r = self.r
        rid = 'run-' + str(self.s['revision'])
        r.register_v2(rid, interaction=['screen'])
        r.dispatch_v2(interaction=True)
        self.call('finish', outcome='complete', **r.ex)
        return [dict(request_id=rid, report_sha256=r.ex['report_sha256'], check_ids=['screen'],
                     decision_ref='decisions#' + rid)]

    def phase(self, target, **extra):
        if target in rt.VERIFICATION:
            extra.setdefault('plan', self.r.plan)
        self.call('phase', phase=target, evidence='verified', **extra)

    def complete(self, item, **extra):
        extra.setdefault('decision', 'pass')
        self.call('task-complete', item=item, evidence='decisions#' + item, **extra)

    def start(self, deps=('-',)):
        r = self.r
        r.setup_v2(browser=True, dependencies=deps)
        self.assert_checked()
        self.refuse('main-files', files=[str(r.tasks)])
        refs = self.batch()
        self.call('protect', files=[str(r.asset)])
        self.refuse('phase', phase='test', evidence='skip', unit='U02', batch_refs=refs)
        self.phase('test', unit='U01', batch_refs=refs)
        self.phase('red')
        return self.batch()

    def direct(self, refs):
        unit = self.s['unit']
        self.complete(unit + '-T1', batch_refs=refs)
        self.complete(unit + '-T2', decision='no-change', counterexample_ref='proof')
        self.phase('verify', counterexample_ref='proof', batch_refs=refs)
        refs = self.batch()
        self.complete(unit + '-T3', batch_refs=refs)
        return refs

    def final(self):
        self.phase('final', batch_refs=self.direct(self.start()))
        refs = self.batch()
        self.complete('F01', batch_refs=refs)
        self.complete('F02')
        return refs

    def test_v3_drift_reopens_only_latest_owners_and_dependents_once(self):
        from test_teamdev_authority import fresh, coverage
        r = self.r
        fresh(r)
        asset = r.work / 'test.py'
        asset.write_bytes(b'locked')
        sources = [r.work / name for name in ('shared.py', 'independent.py', 'third.py', 'fourth.py')]
        checks = [dict(id='screen', kind='browser', command=None, cases=[])]
        r.plan = dict(files=list(map(str, [asset, *sources])), checks=checks, dirs=[], input_id='v1',
                      conditions=rt.authority.ordinary_conditions(checks, []))
        self.phase('baseline', coverage=coverage(r.plan, 4), tasks_sha256=r.task_plan(('-', '-', '-', 'U01')))
        r.monitor()
        r.bind(rt.RUNNER, 'runner')
        r.commands = []

        def interaction():
            rid = 'screen-' + str(self.s['revision'])
            r.register_v2(rid, interaction=['screen'], window=dict(preflight=90, interaction=120, report=600, margin=30))
            self.call('dispatched', request_id=rid)
            self.call('launched', request_id=rid, task_id='host')
            msg = dict(r.msg, interaction_sha256=self.s['pending'][rid]['interaction_sha256'], task_id='host')
            self.call('ack', **msg, terminal='ack')
            msg.update(ack_revision=self.s['revision'])
            self.call('execution-launched', **msg)
            rt.edit(r.event(r.report, rt.RUNNER, 'runner'))
            r.folder.mkdir(mode=0o700, parents=True)
            r.report.write_bytes(b'mocked browser evidence')
            h = sha(r.report.read_bytes())
            self.call('finish', **msg, outcome='complete', terminal='done', side_effects='none',
                      execution_task_id='host', report_sha256=h, interaction_ref='fixture')
            return [dict(request_id=rid, report_sha256=h, check_ids=['screen'], decision_ref='reviewed')]

        def deliver(unit, src):
            if rt.DEV not in self.s['roles']:
                r.bind(rt.DEV, 'developer')
            rid = 'dev-' + str(self.s['revision'])
            msg = r.request(rt.DEV, rid, files=[src])
            self.call('ack', **msg)
            src.write_text(rid)
            self.call('finish', **msg, outcome='complete')
            self.complete(unit + '-T2', request_id=rid)
            self.phase('verify')
            refs = interaction()
            self.complete(unit + '-T3', batch_refs=refs)
            return refs

        refs = interaction()
        self.call('protect', files=[str(asset)])
        for n, src in enumerate(sources, 1):
            unit = f'U{n:02}'
            self.phase('test', unit=unit, batch_refs=refs)
            self.phase('red')
            refs = interaction()
            self.complete(unit + '-T1', batch_refs=refs)
            self.phase('develop', batch_refs=refs)
            refs = deliver(unit, src)
        for src in sources[::2]:
            src.write_bytes(b'unattributed')
        drift = self.read()['drift']
        self.assertEqual(drift['targets'], {'U01': 2, 'U03': 2, 'U04': 1})
        self.assertEqual(drift['retained'], ['U02'])
        args = dict(phase='develop', unit='U01', targets=drift['targets'], evidence='reviewed',
                    reopen_ref='repair', audit='authorized origins', drift=drift['files'])
        self.refuse('reopen-units', **dict(args, targets={'U01': 2, 'U03': 2}))
        self.refuse('reopen-units', **dict(args, drift={}))
        asset.write_bytes(b'mutated')
        self.refuse('reopen-units', **args)
        asset.write_bytes(b'locked')
        with patch.object(rt.progress.Document, 'publish', side_effect=OSError('interruption')):
            with self.assertRaises(rt.Invalid):
                self.call('reopen-units', **args)
        r.s = rt.read_state(r.task)
        self.assertEqual(self.read()['progress_status'], 'pending')
        self.call('sync-progress')
        self.assert_checked('U01-T1', 'U02-T1', 'U02-T2', 'U02-T3', 'U03-T1')
        self.assertEqual(len(self.s['progress']['invalidated']), 1)
        self.refuse('task-complete', item='U01-T2', decision='no-change', evidence='stale', no_change_ref='forged')
        refs = deliver('U01', sources[0])
        self.refuse('next-unit', unit='U04', phase='test', evidence='skip', batch_refs=refs)
        self.call('next-unit', unit='U03', phase='develop', evidence='approved', batch_refs=refs)
        refs = deliver('U03', sources[2])
        self.call('next-unit', unit='U04', phase='test', evidence='approved', batch_refs=refs)
        self.phase('red')
        refs = interaction()
        self.complete('U04-T1', batch_refs=refs)
        self.phase('develop', batch_refs=refs)
        refs = deliver('U04', sources[3])
        self.phase('final', batch_refs=refs)
        self.refuse('task-complete', item='F01', decision='pass', evidence='empty', batch_refs=[])
        refs = interaction()
        self.complete('F01', batch_refs=refs)
        self.complete('F02')
        self.complete('F03', user_ref='declined optional review')
        self.call('monitor-stop', monitor_generation=1, evidence='exit', task_id='mon', timer_id='timer')
        self.phase('summary', batch_refs=refs)
        (r.task / 'summary.md').write_bytes(b'complete')
        self.complete('F04', summary_sha256=sha(b'complete'))
        self.call('close')
        self.assertEqual(self.s['phase'], 'closed')

    def test_handoff_is_bound_to_exact_order_and_reviewed_unchecked_bytes(self):
        r = self.r
        r.init()
        for phase in ('design', 'review', 'approval', 'plan'):
            r.stage(phase)
        plan = dict(files=[str(r.work / 'file')], dirs=[], conditions='baseline', input_id='v1',
                    checks=[dict(id='screen', kind='browser', cases=[], command=None)])
        args = dict(phase='baseline', plan=plan, evidence='handoff')
        self.refuse('phase', **args, tasks_sha256='missing')
        fingerprint = r.task_plan(('-', 'U01'))
        raw = r.tasks.read_bytes()
        self.refuse('phase', **args, tasks_sha256='wrong')
        for old, new in [(b'U01-T1', b'U01-T2'), (b'U02-T2', b'U01-T2'), (b'[ ]', b'[X]'), (b'[ ]', b'[x]'),
                         (b'## U02', b'## U03'), (b'F04', b'F03'), (b'F04', b'F05'), (b'progress: 0', b'progress: 9'),
                         (b'depends: -', b'depends: U02'), (b'depends: U01', b'depends: U01,U01'),
                         (b'depends: U01', b'depends: U02'), (b'depends: U01', b'other'),
                         (b'# Tasks', b'- [ ] unknown'), (b'# Tasks', b'  * [x] extra')]:
            with self.subTest(new=new):
                wrong = raw.replace(old, new, 1)
                r.tasks.write_bytes(wrong)
                self.refuse('phase', **args, tasks_sha256=sha(wrong))
                self.assertEqual(r.tasks.read_bytes(), wrong)
        r.tasks.write_bytes(raw)
        with patch.object(rt.os, 'replace', side_effect=AssertionError), patch.object(rt.tempfile, 'mkstemp', side_effect=AssertionError):
            rt.preflight(rt.store(), r.task, r.session, r.payload('phase', **args, tasks_sha256=fingerprint))
        self.assertEqual(r.tasks.read_bytes(), raw)
        self.call('phase', **args, tasks_sha256=fingerprint)
        self.assert_checked()

    def test_fenced_declarations_are_not_a_visible_plan(self):
        r = self.r
        r.init()
        for stage in ('design', 'review', 'approval', 'plan'):
            r.stage(stage)
        r.task_plan()
        lines = r.tasks.read_bytes().splitlines(keepends=True)
        args = dict(phase='baseline', evidence='reviewed', plan=dict(files=[str(r.work / 'file')],
                    dirs=[], conditions='baseline', input_id='v1',
                    checks=[dict(id='screen', kind='browser', cases=[], command=None)]))
        for fence in (b'```', b'~~~~'):
            for start, end in ((1, 2), (2, 3), (3, 4), (4, 7), (7, 8), (8, 12)):
                with self.subTest(fence=fence, start=start):
                    raw = b''.join(lines[:start] + [b'  ' + fence + b'markdown\n', b'~~~\n']
                                   + lines[start:end] + [fence + b'\n'] + lines[end:])
                    r.tasks.write_bytes(raw)
                    self.refuse('phase', **args, tasks_sha256=sha(raw))
                    self.assertEqual(r.tasks.read_bytes(), raw)
        raw = b'```text\nplain code\n````\n~~~text\nother\n~~~\n' + b''.join(lines)
        r.tasks.write_bytes(raw)
        self.call('phase', **args, tasks_sha256=sha(raw))
        self.assert_checked()

    def test_hidden_html_tasks_are_rejected_but_literal_code_is_preserved(self):
        r = self.r
        r.init()
        for stage in ('design', 'review', 'approval', 'plan'):
            r.stage(stage)
        r.task_plan()
        plan = r.tasks.read_bytes()
        first = plan.index(b'- [ ] F01')
        args = dict(phase='baseline', evidence='reviewed', plan=dict(files=[str(r.work / 'file')],
                    dirs=[], conditions='baseline', input_id='v1',
                    checks=[dict(id='screen', kind='browser', cases=[], command=None)]))
        wrappers = [(b'<!--', b'-->'), (b'comment <!-- hidden', b'-->'), (b'<![CDATA[', b']]>'),
                    ('Note ```text\n\n<!--\n```'.encode('utf-8'), b'-->'),
                    (b'<div hidden>', b'</div>'), (b'  <DeTaiLs open>', b'</DeTaiLs>'),
                    (b'<template', b'></template>'), (b'`literal` <!--', b'-->'), (b'\\`<!--`', b'-->')]
        for tag in (b'script', b'style', b'pre', b'template', b'details'):
            wrappers.append((b'<' + tag + b'>', b'</' + tag + b'>'))
        for opening, closing in wrappers:
            with self.subTest(opening=opening):
                raw = plan[:first] + opening + b'\n' + plan[first:] + closing + b'\n'
                r.tasks.write_bytes(raw)
                self.refuse('phase', **args, tasks_sha256=sha(raw))
                self.assertEqual(r.tasks.read_bytes(), raw)
        raw = (b'Use `<!-- example -->`, ``<div hidden>`</div>`` and `a < b`.\n'
               b'```html\n<!-- example -->\n<script>example</script>\n```\n'
               b'~~~html\n<details>example</details>\n~~~\n' + plan)
        r.tasks.write_bytes(raw)
        self.call('phase', **args, tasks_sha256=sha(raw))
        self.assert_checked()

    def test_each_decision_commits_before_next_phase_and_cannot_replay(self):
        refs = self.start()
        self.assert_checked()
        t1, t2, t3 = 'U01-T1', 'U01-T2', 'U01-T3'
        args = dict(item=t1, evidence='red', decision='pass', batch_refs=refs)
        before = self.r.tasks.read_bytes()
        for override in (dict(item='U02-T1'), dict(item=t2), dict(decision='fail'), dict(decision='complete'),
                         dict(evidence=' '), dict(batch_refs=[]), dict(session_id='foreign')):
            self.refuse('task-complete', **dict(args, **override))
        self.refuse('phase', phase='develop', evidence='no decision', batch_refs=refs)
        self.assertEqual(before, self.r.tasks.read_bytes())
        prior = self.s['revision']
        self.call('task-complete', **args)
        self.assert_checked(t1)
        self.assertEqual(self.s['phase'], 'red')
        self.refuse('task-complete', **args)
        self.refuse('task-complete', expected_revision=prior, **args)
        self.refuse('request', request_id='new', mode='work', role=rt.RUNNER, step='red', input_id='v1',
                    interaction=['screen'], files=[str(self.r.task / 'verification/new/red.md')])
        self.refuse('phase', phase='verify', evidence='early', batch_refs=refs, plan=self.r.plan, counterexample_ref='a')
        self.complete(t2, decision='no-change', counterexample_ref='a')
        self.assert_checked(t1, t2)
        self.refuse('phase', phase='verify', evidence='early', batch_refs=refs, plan=self.r.plan, counterexample_ref='b')
        self.phase('verify', batch_refs=refs, counterexample_ref='a')
        refs = self.batch()
        self.refuse('phase', phase='final', plan=self.r.plan, evidence='no decision', batch_refs=refs)
        self.complete(t3, batch_refs=refs)
        self.refuse('phase', phase='final', evidence='missing next plan', batch_refs=refs)
        self.assert_checked(t1, t2, t3)
        history = self.s['history']
        self.resume()
        self.assert_checked(t1, t2, t3)
        self.phase('final', batch_refs=refs)
        self.assertEqual(self.s['history'], history)

    def command_phase(self, phase='red'):
        r = self.r
        r.setup_v2(browser=True)
        refs = self.batch()
        self.call('protect', files=[str(r.asset)])
        self.phase('test', unit='U01', batch_refs=refs)
        if phase != 'red':
            self.phase('red')
            refs = self.batch()
            if phase == 'final':
                refs = self.direct(refs)
            else:
                self.complete('U01-T1', batch_refs=refs)
                self.complete('U01-T2', decision='no-change', counterexample_ref='proof')
        r.plan['checks'] = [dict(id='check-' + c, kind='build', command=c, cases=[]) for c in ('a', 'b')]
        self.phase(phase, batch_refs=refs, counterexample_ref='proof')

    def run_cli(self, rid, action):
        r = self.r
        r.register_v2(rid)
        r.dispatch_v2(write_report=False)
        result = subprocess.run([sys.executable, '-I', '-B', str(fixture.SCRIPT.with_name('runner.py')), action,
                                 str(r.task), rid, str(r.msg['generation']), r.msg['batch_sha256']],
                                capture_output=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr)
        r.now = time.monotonic()
        r.report.write_bytes(b'decision\r\n')
        return [dict(request_id=rid, check_ids=r.auth['checks'], report_sha256=r.ex['report_sha256'],
                     decision_ref='decisions#' + rid)]

    def test_real_reject_rework_reauthorize_and_accept_only_new_collection(self):
        r = self.r
        r.boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        r.now = time.monotonic()
        self.command_phase()
        for c in r.commands:
            c['argv'] = [sys.executable, '-I', '-B', '-c', "open('marker','a').write('x')"]
        old = self.run_cli('rejected', 'reject-batch')
        self.assertFalse((r.work / 'marker').exists())
        self.refuse('finish', outcome='complete', **r.ex)
        self.call('finish', outcome='blocked', **r.ex)
        self.assertFalse(self.s['recoveries'] or self.s['retries'] or self.s['history']['rejected']['exit']['usable'])
        self.refuse('task-complete', item='U01-T1', decision='pass', evidence='not run', batch_refs=old)
        self.phase('test', unit='U01', reopen_ref='repair')
        self.assert_checked()
        r.asset.write_bytes(b'corrected')
        self.phase('red')
        refs = self.run_cli('rerun', 'run-batch')
        self.assertEqual((r.work / 'marker').read_text(), 'xx')
        self.call('finish', outcome='complete', **r.ex)
        self.refuse('task-complete', item='U01-T1', decision='pass', evidence='stale', batch_refs=old)
        self.complete('U01-T1', batch_refs=refs)
        self.phase('develop', batch_refs=refs)
        self.assert_checked('U01-T1')

    def manual_recovery(self, phase='red'):
        r = self.r
        self.command_phase(phase)
        r.register_v2('source')
        r.dispatch_v2()
        self.refuse('finish', outcome='blocked', **r.ex)
        self.call('freeze', request_id='source', evidence='unknown launch')
        self.refuse('exit', **r.ex)
        r.session = 'replacement'
        self.call('resume', **r.takeover())
        r.monitor()
        return dict(recovery_request_id='source', reopen_ref='repair')

    def test_audited_prelaunch_interruption_can_reopen_and_return_to_tests(self):
        r = self.r
        self.command_phase()
        r.register_v2('source')
        self.call('authorize-batch', **r.auth)
        self.call('dispatched', request_id='source')
        q = self.s['pending']['source']
        self.assertNotIn('task_id', q)
        self.assertFalse(q['acked'])
        self.assertFalse(r.folder.exists())
        r.ex = dict(r.msg, batch_sha256=q['batch_sha256'], terminal='host audit', side_effects='checked',
                    report_sha256=None, command_exit='drained', no_writers='verified')
        r.session = 'replacement'
        fields = r.takeover()
        self.refuse('resume', **r.takeover(outcome='blocked'))
        self.refuse('resume', **dict(fields, user_confirmation=''))
        self.call('resume', **fields)
        args = dict(recovery_request_id='source', reopen_ref='repair')
        original = r.state.read_bytes()
        for changes in (dict(acked=True), dict(ack_time=r.now), dict(task_id=''), dict(outcome='restore'),
                        dict(ordinal=1), dict(progress=[dict(ordinal=1)])):
            state = json.loads(original)
            state.pop('checksum')
            state['history']['source'].update(changes)
            rt.save(r.state, dict(state, checksum=rt.digest(state)))
            self.refuse('phase', phase='test', unit='U01', evidence='inconsistent', **args)
        r.state.write_bytes(original)
        r.folder.mkdir(mode=0o700)
        r.report.write_bytes(b'unexpected')
        state = json.loads(original)
        state.pop('checksum')
        audit = state['history']['source']['exit']
        audit['inventory'][r.report.name] = audit['report_sha256'] = sha(r.report.read_bytes())
        rt.save(r.state, dict(state, checksum=rt.digest(state)))
        self.refuse('phase', phase='test', unit='U01', evidence='unexplained report', **args)
        r.report.unlink()
        r.state.write_bytes(original)
        self.phase('red', **args)
        self.assertEqual(self.s['recoveries'][rt.RUNNER]['request_id'], 'source')
        self.phase('test', unit='U01', **args)
        self.assertFalse(self.s['recoveries'])
        self.assertEqual(self.s['retries'][rt.RUNNER]['U1']['rebuilds'], 1)
        self.assert_checked()

    def test_legacy_red_recovery_with_ready_and_withdrawn_work_reopens_unchecked_t1(self):
        r = self.r
        args = self.manual_recovery()
        original_report = r.report
        r.bind(rt.RUNNER, 'fresh')
        r.register_v2('withdrawn')
        self.call('authorize-batch', **r.auth)
        self.call('withdraw', request_id='withdrawn', evidence='not sent')
        self.s['recoveries'][rt.RUNNER] = dict(mode='work', step='U1')
        self.s['revision'] = 234
        rt.save(r.state, dict(self.s, checksum=rt.digest(self.s)))
        before, history, retries = r.tasks.read_bytes(), self.s['history'], self.s['retries']
        for bad in (dict(unit='U02'), dict(reopen_ref=''), dict(recovery_request_id='withdrawn'),
                    dict(recovery_request_id='startup-fresh'), dict(recovery_request_id='missing')):
            self.refuse('phase', phase='test', evidence='bad', **dict(dict(args, unit='U01'), **bad))
        self.refuse('phase', phase='test', unit='U01', evidence='implicit', reopen_ref='repair')
        self.refuse('phase', phase='develop', evidence='forward', **args)
        self.refuse('task-complete', item='U01-T1', decision='pass', evidence='blocked', batch_refs=[])
        original_report.write_bytes(b'changed')
        self.refuse('phase', phase='test', unit='U01', evidence='changed', **args)
        original_report.write_bytes(b'decision\r\n')
        stray = original_report.with_name('a.json')
        stray.write_bytes(b'{}')
        self.refuse('phase', phase='test', unit='U01', evidence='late receipt', **args)
        stray.unlink()
        self.phase('test', unit='U01', **args)
        self.assertFalse(self.s['recoveries'])
        self.assertEqual((self.s['history'], self.s['retries']), (history, retries))
        self.assertEqual(self.s['events'][-1]['recovery_request_id'], 'source')
        self.assertEqual(r.tasks.read_bytes(), before)
        self.assert_checked()
        self.phase('red')
        r.register_v2('corrected')
        r.dispatch_v2()
        r.now += 5
        r.write_batch()
        self.call('finish', outcome='complete', **r.ex)
        refs = [dict(request_id='corrected', report_sha256=r.ex['report_sha256'],
                     check_ids=r.auth['checks'], decision_ref='confirmed')]
        self.complete('U01-T1', batch_refs=refs)
        self.phase('develop', batch_refs=refs)
        self.assert_checked('U01-T1')

    def test_reopen_preserves_origin_step_and_budget_across_ready_failure_and_session(self):
        r = self.r
        args = self.manual_recovery()
        ready = r.request(rt.RUNNER, 'failed', 'ready')
        self.refuse('phase', phase='test', unit='U01', evidence='pending', **args)
        self.call('freeze', **ready)
        self.call('exit', **ready)
        self.call('rebuild', **ready, not_cancelled=True)
        self.assertEqual(self.s['retries'][rt.RUNNER]['U1']['rebuilds'], 2)
        counts = self.s['retries']
        for n in (1, 2):
            r.plan['conditions'] = 'revised ' + str(n)
            self.phase('red', **args)
            self.assertEqual(self.s['recoveries'][rt.RUNNER]['request_id'], 'source')
            self.assertEqual(self.s['events'][-1]['recovery_request_id'], 'source')
            self.assertEqual(counts, self.s['retries'])
            self.refuse('request', role=rt.RUNNER, mode='ready', step='different', request_id='escape', input_id='v1')
            if n == 1:
                self.resume()
                r.monitor()
        r.bind(rt.RUNNER, 'fresh')
        self.refuse('request', role=rt.RUNNER, mode='work', step='different', request_id='escape', input_id='v1',
                    files=[str(r.task / 'verification/escape/red.md')])
        self.phase('test', unit='U01', **args)
        self.assertFalse(self.s['recoveries'])
        self.assertEqual(counts, self.s['retries'])

    def test_unstarted_archive_at_rebuild_limit_preserves_original_recovery(self):
        r = self.r
        args = self.manual_recovery()
        ready = r.request(rt.RUNNER, 'failed', 'ready')
        self.call('freeze', **ready)
        self.call('exit', **ready)
        self.call('rebuild', **ready, not_cancelled=True)
        r.bind(rt.RUNNER, 'fresh')
        r.register_v2('unstarted')
        r.dispatch_v2(write_report=False)
        self.call('freeze', request_id='unstarted', evidence='pause')
        before = self.s
        self.assertEqual(before['retries'][rt.RUNNER]['U1']['rebuilds'], 2)
        self.call('archive-unstarted', **r.unstarted_audit())
        self.assertFalse(r.folder.exists() or self.s['pending'])
        for key in ('recoveries', 'retries', 'roles', 'generations', 'progress', 'phase_revision'):
            self.assertEqual(self.s[key], before[key])
        self.assertEqual(self.s['recoveries'][rt.RUNNER]['request_id'], 'source')
        self.assert_checked()
        self.refuse('task-complete', item='U01-T1', decision='pass', evidence='no proof', batch_refs=[])
        r.register_v2('replacement')
        self.call('authorize-batch', **r.auth)
        self.call('withdraw', request_id='replacement', evidence='choose rework')
        self.s['recoveries'][rt.RUNNER] = dict(mode='work', step='U1')
        rt.save(r.state, dict(self.s, checksum=rt.digest(self.s)))
        self.refuse('phase', phase='test', unit='U01', evidence='wrong source', reopen_ref='repair',
                    recovery_request_id='unstarted')
        for change in (dict(unstarted={}), dict(finished_revision=0), dict(progress=[{}]),
                       dict(finished_revision=self.s['history']['source']['finished_revision'])):
            state = json.loads(json.dumps(self.s))
            state['history']['unstarted'].update(change)
            rt.save(r.state, dict(state, checksum=rt.digest(state)))
            self.refuse('phase', phase='test', unit='U01', evidence='ambiguous', **args)
        rt.save(r.state, dict(self.s, checksum=rt.digest(self.s)))
        self.phase('red', **args)
        self.assertEqual(self.s['recoveries'][rt.RUNNER]['request_id'], 'source')
        self.phase('test', unit='U01', **args)
        self.assertFalse(self.s['recoveries'])
        self.assertEqual(self.s['retries'], before['retries'])
        self.assert_checked()

    def test_same_phase_recovery_ends_only_after_current_work_concludes(self):
        r = self.r
        args = self.manual_recovery()
        self.phase('red', **args)
        r.bind(rt.RUNNER, 'new-runner')
        r.register_v2('replacement')
        r.dispatch_v2()
        r.now += 2
        r.write_batch()
        self.assertIn(rt.RUNNER, self.s['recoveries'])
        self.call('finish', outcome='complete', **r.ex)
        self.assertFalse(self.s['recoveries'])
        self.assertEqual(self.s['retries'][rt.RUNNER]['U1']['rebuilds'], 1)
        self.refuse('phase', phase='test', unit='U01', evidence='stale', **args)
        refs = [dict(request_id='replacement', report_sha256=r.ex['report_sha256'],
                     check_ids=r.auth['checks'], decision_ref='confirmed')]
        self.complete('U01-T1', batch_refs=refs)
        self.assert_checked('U01-T1')

    def test_consecutive_failures_require_latest_origin_and_do_not_reset_rebuild_limit(self):
        r = self.r
        self.command_phase()
        for i, action in enumerate(('restore', 'rebuild', 'rebuild', 'rebuild')):
            rid = 'failure-' + str(9 - i)
            r.register_v2(rid)
            r.dispatch_v2()
            r.now += 2
            r.write_batch(('not_run', 'not_run'), 'stopped', 'revoked')
            self.call('freeze', request_id=rid, evidence='timeout')
            self.call('exit', **r.ex)
            if i == 3:
                self.refuse(action, request_id=rid, not_cancelled=True, evidence='limit')
                break
            self.call(action, request_id=rid, not_cancelled=True, evidence='verified')
            self.assertEqual(self.s['recoveries'][rt.RUNNER]['request_id'], rid)
            if i:
                self.refuse('phase', phase='test', unit='U01', reopen_ref='old', evidence='obsolete',
                            recovery_request_id='failure-9')
                self.phase('red', reopen_ref='repair', recovery_request_id=rid)
                r.bind(rt.RUNNER, 'fresh-' + str(i))
        self.assertEqual(self.s['retries'][rt.RUNNER]['U1'], dict(restores=1, rebuilds=2))

    def test_legacy_history_cannot_skip_ambiguous_or_incomplete_manual_evidence(self):
        args = self.manual_recovery()
        request = dict(args, phase='test', unit='U01', evidence='repair')
        self.s['recoveries'][rt.RUNNER] = dict(mode='work', step='U1')
        original = json.dumps(self.s)
        for key in ('identity_audit', 'process_audit', 'process_state', 'user_confirmation', 'no_writers',
                    'side_effects', 'boot_id', 'inventory', 'report_sha256', 'command_digests'):
            state = json.loads(original)
            state['history']['source']['exit'][key] = ''
            rt.save(self.r.state, dict(state, checksum=rt.digest(state)))
            self.refuse('phase', **request)
        for offset in (0, 1):
            state = json.loads(original)
            src = state['history']['source']
            state['history']['later'] = dict(src, finished_revision=src['finished_revision'] + offset,
                                            outcome='blocked')
            rt.save(self.r.state, dict(state, checksum=rt.digest(state)))
            self.refuse('phase', **request)

    def test_recovery_rejects_damaged_history_and_route_conflicts(self):
        args = self.manual_recovery('verify')
        original = self.r.state.read_bytes()
        request = dict(args, phase='test', unit='U01', evidence='repair')
        self.refuse('phase', **dict(request, unit='U02'))
        self.refuse('phase', **dict(request, phase='develop', unit='U02'))
        self.refuse('phase', **dict(request, phase='final', plan=self.r.plan))
        for field, value in (('step', 'other'), ('generation', 9), ('unit', 'U02'), ('phase_revision', 1),
                             ('plan_sha256', 'x'), ('input_stamp', 'x'), ('outcome', 'complete'),
                             ('dispatched', None), ('batch_sha256', 'x'), ('exit', {}), ('mode', 'ready')):
            state = json.loads(original)
            state.pop('checksum')
            state['history']['source'][field] = value
            rt.save(self.r.state, dict(state, checksum=rt.digest(state)))
            self.refuse('phase', **request)
        for change in (dict(route_checks=[rt.ARCH]), dict(recoveries={**self.s['recoveries'], rt.DEV: {}})):
            state = dict(self.s, **change)
            rt.save(self.r.state, dict(state, checksum=rt.digest(state)))
            self.refuse('phase', **request)
        self.r.state.write_bytes(original)
        self.assert_checked('U01-T1', 'U01-T2')
        self.phase('develop', **args)
        self.assert_checked('U01-T1')
        self.assertFalse(self.s['recoveries'])

    def test_final_recovery_requires_known_unit_and_invalidation(self):
        args = self.manual_recovery('final')
        self.refuse('phase', phase='test', unit='U02', evidence='unknown', **args)
        self.phase('test', unit='U01', **args)
        self.assert_checked()

    def test_cancelled_recovery_cannot_reopen(self):
        args = self.manual_recovery()
        self.call('cancel', evidence='stop')
        self.refuse('phase', phase='test', unit='U01', evidence='cancelled', **args)
        self.call('close')

    def test_full_nonzero_runner_collection_does_not_approve_failed_verification(self):
        r = self.r
        r.setup_v2()
        for phase in ('baseline', 'red', 'verify'):
            r.register_v2(phase)
            r.dispatch_v2()
            r.now += 5
            # Both command receipts are complete and have nonzero exit codes.
            r.write_batch()
            self.call('finish', **r.ex, outcome='complete')
            refs = [dict(request_id=phase, report_sha256=r.ex['report_sha256'],
                         check_ids=r.auth['checks'], decision_ref='observed failures')]
            if phase == 'baseline':
                self.call('protect', files=[str(r.asset)])
                self.phase('test', unit='U01', batch_refs=refs)
                self.phase('red')
            elif phase == 'red':
                self.complete('U01-T1', batch_refs=refs)
                self.phase('develop', batch_refs=refs)
                self.complete('U01-T2', decision='no-change', no_change_ref='unchanged')
                self.phase('verify')
        self.refuse('task-complete', item='U01-T3', decision='fail', evidence='failed', batch_refs=refs)
        self.refuse('phase', phase='final', evidence='collected only', plan=r.plan, batch_refs=refs)
        self.assert_checked('U01-T1', 'U01-T2')

    def test_developer_delivery_requires_current_work_and_unchanged_input(self):
        refs = self.start()
        self.complete('U01-T1', batch_refs=refs)
        self.phase('develop', batch_refs=refs)
        args = dict(item='U01-T2', decision='pass', evidence='accepted', request_id='dev1')
        self.refuse('task-complete', **args)
        self.refuse('phase', phase='verify', evidence='no developer', plan=self.r.plan)
        self.r.bind(rt.DEV, 'dev')
        source = self.r.work / 'missing'
        for rid, outcome in [('dev1', 'blocked'), ('dev2', 'complete')]:
            msg = self.r.request(rt.DEV, rid, files=[source])
            self.call('ack', **msg)
            self.refuse('task-complete', **dict(args, request_id=rid))
            source.write_text('done')
            self.call('finish', outcome=outcome, **msg)
            self.refuse('task-complete', **args)
        self.refuse('task-complete', item='U01-T2', decision='no-change', evidence='wrong', no_change_ref='fake')
        source.write_text('other')
        self.refuse('task-complete', **dict(args, request_id='dev2'))
        source.write_text('done')
        self.complete('U01-T2', request_id='dev2')
        self.assert_checked('U01-T1', 'U01-T2')
        source.write_text('drift')
        self.refuse('phase', phase='verify', evidence='stale', plan=self.r.plan)
        self.phase('develop', reopen_ref='repair')
        self.assert_checked('U01-T1')
        self.refuse('task-complete', **dict(args, request_id='dev2'))

    def test_same_name_reentry_and_transitive_rework_preserve_independent_unit(self):
        refs = self.start(('-', 'U01', '-', 'U02'))
        self.complete('U01-T1', batch_refs=refs)
        self.phase('red', reopen_ref='repeat')
        self.assert_checked()
        self.refuse('task-complete', item='U01-T1', decision='pass', evidence='stale', batch_refs=refs)
        refs = self.direct(self.batch())
        self.refuse('phase', phase='test', unit='U03', batch_refs=refs, evidence='skip')
        self.refuse('phase', phase='final', plan=self.r.plan, batch_refs=refs, evidence='unfinished')
        for unit in ('U02', 'U03', 'U04'):
            self.phase('test', unit=unit, batch_refs=refs)
            self.phase('red')
            refs = self.direct(self.batch())
        self.phase('final', batch_refs=refs)
        refs = self.batch()
        self.complete('F01', batch_refs=refs)
        self.complete('F02')
        self.phase('code-review', batch_refs=refs)
        self.refuse('task-complete', item='F03', decision='pass', user_ref='yes', evidence='no review')
        self.phase('test', unit='U01')
        self.assert_checked('U03-T1', 'U03-T2', 'U03-T3')
        removed = self.s['progress']['invalidated'][-1]['records']
        self.assertIn('U04-T3', removed)
        self.assertIn('F01', removed)
        self.assertIn('batch_refs', removed['U01-T3'])
        self.phase('red')
        refs = self.direct(self.batch())
        for unit in ('U02', 'U04'):
            self.phase('test', unit=unit, batch_refs=refs)
            self.phase('red')
            refs = self.direct(self.batch())
        self.phase('final', batch_refs=refs)

    def two_units_with_new_test(self, change_existing=False):
        r = self.r
        r.setup_v2(browser=True, dependencies=('-', '-'))
        refs = self.batch()
        self.call('protect', files=r.plan['files'])
        self.phase('test', unit='U01', batch_refs=refs)
        self.phase('red')
        refs = self.direct(self.batch())
        new = r.work / 'missing'
        self.assertIsNone(self.s['progress']['completed']['U01-T1']['frozen_tests']['files'][str(new)])
        self.phase('test', unit='U02', batch_refs=refs)
        r.bind(rt.AUTHOR, 'author')
        msg = r.request(rt.AUTHOR, 'add-test', files=r.plan['files'])
        self.call('ack', **msg)
        rt.edit(r.event(new, rt.AUTHOR, 'author'))
        new.write_bytes(b'new test')
        if change_existing:
            rt.edit(r.event(r.asset, rt.AUTHOR, 'author'))
            r.asset.write_bytes(b'new version')
        self.call('finish', outcome='complete', **msg)
        self.phase('red')
        refs = self.direct(self.batch())
        self.phase('final', batch_refs=refs)
        return new

    def test_rework_allows_later_creation_but_enforces_current_freeze(self):
        new = self.two_units_with_new_test()
        for file in (new, self.r.asset):
            original = file.read_bytes()
            file.write_bytes(b'outside test phase')
            self.refuse('phase', phase='develop', unit='U01', evidence='drift')
            file.write_bytes(original)
        self.phase('develop', unit='U01')
        self.assert_checked('U01-T1', 'U02-T1', 'U02-T2', 'U02-T3')

    def test_rework_cannot_reuse_changed_original_test_even_if_refrozen(self):
        self.two_units_with_new_test(change_existing=True)
        self.refuse('phase', phase='develop', unit='U01', evidence='original test changed')
        self.phase('test', unit='U01')
        self.assert_checked('U02-T1', 'U02-T2', 'U02-T3')

    def test_reopen_verify_final_and_repair_business(self):
        refs = self.direct(self.start())
        self.phase('verify', reopen_ref='again')
        self.assert_checked('U01-T1', 'U01-T2')
        self.refuse('task-complete', item='U01-T3', decision='pass', evidence='old', batch_refs=refs)
        refs = self.batch()
        self.complete('U01-T3', batch_refs=refs)
        self.phase('final', batch_refs=refs)
        refs = self.batch()
        self.complete('F01', batch_refs=refs)
        self.complete('F02')
        self.phase('final', reopen_ref='rerun')
        self.assert_checked('U01-T1', 'U01-T2', 'U01-T3')
        self.refuse('task-complete', item='F01', decision='pass', evidence='stale', batch_refs=refs)
        self.phase('develop', unit='U01')
        self.assert_checked('U01-T1')
        self.phase('test', unit='U01')
        self.assert_checked()

    def test_final_decisions_close_rechecks_summary_and_original_reports(self):
        refs = self.final()
        items = ['U01-T1', 'U01-T2', 'U01-T3', 'F01', 'F02']
        self.assert_checked(*items)
        self.call('monitor-stop', monitor_generation=1, evidence='review decision')
        self.refuse('phase', phase='summary', evidence='skipped', batch_refs=refs)
        self.refuse('task-complete', item='F03', decision='pass', evidence='missing interaction')
        self.complete('F03', user_ref='no review')
        self.assert_checked(*items, 'F03')
        self.phase('summary', batch_refs=refs)
        self.refuse('close')
        summary = self.r.task / 'summary.md'
        for data in (None, b'  \n'):
            if data:
                summary.write_bytes(data)
            self.refuse('task-complete', item='F04', decision='pass', evidence='no summary', summary_sha256=sha(data or b''))
        summary.write_bytes(b'final')
        self.complete('F04', summary_sha256=sha(b'final'))
        self.assert_checked(*items, 'F03', 'F04')
        summary.write_bytes(b'edited')
        self.refuse('close')
        summary.write_bytes(b'final')
        report = self.r.report.read_bytes()
        self.r.report.write_bytes(report + b'!')
        self.refuse('close')
        self.r.report.write_bytes(report)
        self.call('close')
        self.refuse('sync-progress')

    def test_replan_baseline_reuse_does_not_reapply_old_checks(self):
        refs = self.start()
        self.complete('U01-T1', batch_refs=refs)
        self.call('monitor-stop', monitor_generation=1, evidence='changed design')
        self.phase('design')
        self.assert_checked()
        self.phase('approval')
        self.phase('plan', approval='second')
        fingerprint = self.r.task_plan()
        scope = {k: self.r.plan[k] for k in ('checks', 'dirs', 'files', 'conditions')}
        args = dict(phase='test', unit='U01', evidence='reuse', batch_refs=self.s['baseline_refs'],
                    baseline_ref=self.s['baseline_ref'], baseline_scope=scope, scope_ref='compared')
        self.refuse('phase', **args, tasks_sha256='different')
        self.call('phase', **args, tasks_sha256=fingerprint)
        self.assert_checked()
        self.assertEqual(len(self.s['progress']['prior_plans']), 1)
        self.assertEqual(self.s['progress']['invalidated'][0]['records']['U01-T1']['batch_refs'], refs)

    def resume(self):
        old = self.r.session
        self.r.session = 'new'
        self.call('resume', workspace=str(self.r.work), previous_session_id=old, owner_exit='confirmed',
                  evidence='files reviewed', exits={})

    def interrupt(self, refs):
        with patch.object(rt.progress.Document, 'publish', side_effect=OSError('interrupted')):
            with self.assertRaisesRegex(rt.Invalid, 'state committed'):
                self.complete('U01-T1', batch_refs=refs)
        self.r.s = self.read()
        self.assertEqual(self.s['progress_status'], 'pending')

    def test_pending_decision_with_lost_evidence_can_only_reopen_not_advance(self):
        refs = self.start()
        before = self.r.tasks.read_bytes()
        self.interrupt(refs)
        self.refuse('phase', phase='develop', batch_refs=refs, evidence='forward', reopen_ref='not rollback')
        self.r.report.unlink()
        self.refuse('sync-progress')
        self.refuse('phase', phase='test', unit='U01', evidence='missing reopen reference')
        self.assertEqual(self.r.tasks.read_bytes(), before)
        self.phase('red', reopen_ref='damaged report')
        self.assert_checked()
        self.assertIn('U01-T1', self.s['progress']['invalidated'][-1]['records'])
        self.refuse('task-complete', item='U01-T1', decision='pass', evidence='stale', batch_refs=refs)
        self.complete('U01-T1', batch_refs=self.batch())
        self.assert_checked('U01-T1')

    def test_deferred_takeover_does_not_publish_damaged_decision(self):
        refs = self.start()
        self.interrupt(refs)
        self.r.report.write_bytes(b'corrupt')
        before = self.r.tasks.read_bytes()
        history = self.s['history']
        args = dict(previous_session_id=self.r.session, workspace=str(self.r.work), owner_exit='confirmed',
                    evidence='lost evidence reviewed', exits={})
        self.r.session = 'new'
        self.refuse('resume', **args)
        self.refuse('resume', **dict(args, owner_exit=''), defer_progress=True)
        self.refuse('resume', **args, defer_progress='yes')
        self.call('resume', **args, defer_progress=True)
        self.assertEqual(self.s['session_id'], 'new')
        self.assertEqual(self.s['history'], history)
        self.assertEqual(self.read()['progress_status'], 'invalid-evidence')
        self.refuse('sync-progress')
        self.refuse('phase', phase='develop', batch_refs=refs, evidence='not accepted')
        self.assertEqual(self.r.tasks.read_bytes(), before)
        self.phase('test', unit='U01', reopen_ref='redo tests')
        self.assert_checked()

    def test_pending_rollback_rechecks_every_retained_decision(self):
        refs = self.direct(self.start(('-', '-')))
        old_report = self.r.report
        self.phase('test', unit='U02', batch_refs=refs)
        self.phase('red')
        refs = self.batch()
        with patch.object(rt.progress.Document, 'publish', side_effect=OSError('crash')):
            with self.assertRaises(rt.Invalid):
                self.complete('U02-T1', batch_refs=refs)
        self.r.s = self.read()
        old_report.unlink()
        self.r.report.unlink()
        self.refuse('phase', phase='test', unit='U02', evidence='bad retained decision', reopen_ref='redo U02')
        self.phase('design', reopen_ref='reset both')
        self.assert_checked()

    def test_pending_sync_blocks_advance_and_repair_requires_ownership(self):
        refs = self.start()
        self.interrupt(refs)
        self.refuse('phase', phase='develop', batch_refs=refs, evidence='early')
        self.refuse('request', role=rt.RUNNER, mode='work', request_id='more', step='red', input_id='v1',
                    files=[str(self.r.task / 'verification/more/red.md')])
        raw = self.r.report.read_bytes()
        self.r.report.write_bytes(raw + b'tampered')
        self.assertEqual(self.read()['progress_status'], 'invalid-evidence')
        self.refuse('sync-progress')
        self.r.report.write_bytes(raw)
        index = rt.indexes(rt.store(), self.s)[1]
        before = index.read_bytes()
        index.write_text('{}')
        self.refuse('sync-progress')
        index.write_bytes(before)
        self.resume()
        self.assert_checked('U01-T1')
        self.phase('develop', batch_refs=refs)

    def test_conflict_alias_and_cancellation_do_not_overwrite_the_plan(self):
        refs = self.start()
        self.interrupt(refs)
        tasks = self.r.tasks
        raw = tasks.read_bytes()
        other = self.r.task / 'saved'
        tasks.rename(other)
        tasks.symlink_to(other)
        self.refuse('sync-progress')
        tasks.unlink()
        os.link(other, tasks)
        self.refuse('sync-progress')
        tasks.unlink()
        for changed in (raw.replace(b'Outcome', b'Changed'), raw.replace(b'[ ]', b'[x]', 1), raw):
            tasks.write_bytes(changed)
            self.assertEqual(self.read()['progress_status'], 'conflict')
            self.refuse('phase', phase='test', unit='U01', evidence='unsafe', reopen_ref='cannot overwrite')
            self.refuse('resume', previous_session_id=self.r.session, session_id='new', workspace=str(self.r.work),
                        owner_exit='confirmed', evidence='unsafe', exits={}, defer_progress=True)
            self.refuse('sync-progress')
            self.assertEqual(tasks.read_bytes(), changed)
        self.call('monitor-stop', monitor_generation=1, evidence='stop')
        self.call('cancel', evidence='cancelled')
        self.call('close')
        self.assertEqual(tasks.read_bytes(), raw)

    def test_last_minute_competing_edit_after_state_commit_is_preserved(self):
        refs = self.start()
        publish = rt.progress.Document.publish
        def race(doc):
            self.r.tasks.write_bytes(b'concurrent edit')
            publish(doc)
        with patch.object(rt.progress.Document, 'publish', race):
            with self.assertRaisesRegex(rt.Invalid, 'state committed'):
                self.complete('U01-T1', batch_refs=refs)
        self.assertEqual(self.r.tasks.read_bytes(), b'concurrent edit')
        self.assertEqual(self.read()['progress_status'], 'conflict')

    def test_isolated_cli_faults_on_both_sides_of_document_replace(self):
        self.r.boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        self.r.now = time.monotonic()
        refs = self.start()
        injection = '''import os, runpy, sys
replace = os.replace
window = sys.argv.pop(1)
def interrupt(src, dst):
    if str(dst).endswith('/tasks.md'):
        if window == 'after':
            replace(src, dst)
        raise OSError('interrupted')
    replace(src, dst)
os.replace = interrupt
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name='__main__')
'''
        def cli(action, window=None, **fields):
            args = [sys.executable, '-I', '-B']
            if window:
                args.extend(['-c', injection, window])
            result = subprocess.run([*args, str(fixture.SCRIPT), 'apply'], text=True, capture_output=True,
                                    input=json.dumps(self.r.payload(action, **fields)), timeout=5)
            if window:
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn('state committed', result.stderr)
            else:
                self.assertEqual(result.returncode, 0, result.stderr)
                self.r.s = json.loads(result.stdout)
        cli('task-complete', 'before', item='U01-T1', decision='pass', evidence='red', batch_refs=refs)
        cli('status')
        self.assertEqual(self.s['progress_status'], 'pending')
        cli('sync-progress')
        self.assert_checked('U01-T1')
        cli('task-complete', 'after', item='U01-T2', decision='no-change', evidence='same', counterexample_ref='c')
        cli('status')
        self.assert_checked('U01-T1', 'U01-T2')
        stamp = self.r.tasks.stat()
        cli('sync-progress')
        self.assertEqual(self.r.tasks.stat(), stamp)
        self.assert_checked('U01-T1', 'U01-T2')

    def test_two_historical_versions_never_adopt_document_markers(self):
        r = self.r
        r.init()
        r.task_plan()
        original = r.tasks.read_bytes()
        r.s.pop('progress')
        for schema in (1, 2):
            r.s.update(schema=schema, phase='requirements')
            rt.save(r.state, dict(r.s, checksum=rt.digest(r.s)))
            for index in rt.indexes(rt.store(), r.s):
                rt.save(index, rt.owner(r.s))
            self.phase('design')
            self.assertNotIn('progress', self.read())
            self.refuse('task-complete', item='F01', decision='pass', evidence='obsolete')
            self.refuse('sync-progress')
            self.assertEqual(r.tasks.read_bytes(), original)
