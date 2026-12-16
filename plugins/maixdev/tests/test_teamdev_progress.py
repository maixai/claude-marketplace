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
