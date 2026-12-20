"""Run as the task owner. Real sudo tests require explicit opt-in and existing test users."""

import argparse
import contextlib
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import pwd
import stat
import subprocess
import time
import unittest
from unittest.mock import Mock, patch

import test_teamdev_handoff as fixture


APPROVAL = dict(mode='root', approval_ref='fixture#three-uids')
REQUEST = 'baseline-1'
ROOT_TESTS = os.environ.get('TEAMDEV_TEST_ROOT') == '1'
SUDO = ['/usr/bin/sudo', '-n', '-u', 'root', '--']

# Escape the leader's session for one child. A group-only kill must fail this test.
# Alarms bound the fixture's lifetime even if supervision fails completely.
TREE = '''
import os, pwd, signal, time
assert os.getuid() == os.geteuid() == 0
signal.alarm(65)
for name in (None, 'sbtest1', 'sbtest2'):
    if not os.fork():
        signal.alarm(65)
        if name:
            account = pwd.getpwnam(name)
            os.setgroups([])
            os.setgid(account.pw_gid)
            os.setuid(account.pw_uid)
        if name == 'sbtest2':
            os.setsid()
        time.sleep(65)
        os._exit(1)
time.sleep(65)
'''


def uid(pid):
    for line in Path(f'/proc/{pid}/status').read_text().splitlines():
        if line.startswith('Uid:'):
            return int(line.split()[2])
    raise AssertionError('missing effective UID')


class ShutdownTests(unittest.TestCase):
    def test_new_adoptee_absent_from_first_snapshot_is_not_mistaken_for_exit(self):
        runner = fixture.module('runner')
        leader = dict(pid=901, ppid=os.getpid(), pgid=901, sid=901, state=b'Z', start_ticks=1)
        child = dict(pid=902, ppid=os.getpid(), pgid=902, sid=902, state=b'S', start_ticks=2)
        snapshots = [{901: leader}, {901: leader, 902: child}, {901: leader, 902: dict(child, state=b'Z')}]
        with patch.object(runner, 'process_table', side_effect=snapshots), \
                patch.object(runner, 'adopted', return_value=[902]), \
                patch.object(runner, 'finished', return_value=True), \
                patch.object(runner.os, 'killpg'), patch.object(runner, 'signal_verified') as send:
            runner.terminate(901, time.monotonic() + 1, pidfd_only=True)
            send.assert_called_once_with(child, True)

    def test_supervisor_reparenting_does_not_change_ownership_of_the_pinned_leader(self):
        runner = fixture.module('runner')
        executor = runner.identity(os.getpid())
        child = dict(pid=901, ppid=os.getpid(), pgid=901, sid=901, start_ticks=2)
        pinned = dict(boot_id=runner.BOOT.read_text().strip(), child=child,
                      executor=dict(executor, ppid=executor['ppid'] + 1))
        batch, receipt, proc = Mock(privilege=APPROVAL), Mock(record={'deadline': 1}), Mock(pid=901, returncode=None)
        batch.stop_window.return_value = 61
        with patch.object(runner, 'identity', side_effect={os.getpid(): executor, 901: child}.__getitem__), \
                patch.object(runner, 'terminate') as stop, patch.object(runner, 'reap') as reap:
            runner.stop_member(batch, receipt, proc, {}, True, pinned)
            stop.assert_called_once_with(901, 56, pidfd_only=True)
            reap.assert_called_once_with(proc, 56)
            for changed in (dict(pinned, executor=dict(executor, start_ticks=0)),
                            dict(pinned, child=dict(child, ppid=1)), dict(pinned, child=dict(child, sid=902))):
                with self.assertRaises(ValueError):
                    runner.stop_member(batch, receipt, proc, {}, True, changed)
            self.assertEqual(stop.call_count, 1)


@unittest.skipUnless(os.getuid(), 'start as the ordinary task owner')
class PrivilegeTests(fixture.BatchFixture):
    def prepare(self):
        super().prepare()
        self.tree = self.workspace / 'tree.py'
        self.tree.write_text(TREE)
        self.baseline['plan']['files'].append(str(self.tree))

    def invoke(self, args, expected=0, **kwargs):
        result = subprocess.run(args, capture_output=True, timeout=10, **kwargs)
        self.assertEqual(result.returncode, expected, result.stderr)
        return result.stdout

    def private(self):
        for path in [self.folder, *self.folder.iterdir()]:
            info = path.lstat()
            self.assertEqual((info.st_uid, info.st_gid), (os.getuid(), os.getgid()))
            self.assertEqual(stat.S_IMODE(info.st_mode), 0o700 if path == self.folder else 0o600)
            if path != self.folder:
                self.assertTrue(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
                path.read_bytes()

    def record(self, name='.batch.json'):
        return json.loads((self.folder / name).read_bytes())

    def test_default_batch_keeps_original_wire_and_permissions(self):
        args = self.dispatch('baseline')
        spec = self.state['pending'][REQUEST]['batch']
        self.assertNotIn('privilege', spec)
        self.assertEqual(self.batch_hash, hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest())
        self.invoke(args)
        self.private()
        for name in ('.batch.json', 'cases.json', 'compile.json'):
            self.assertFalse({'executor_euid', 'evidence_uid'} & self.record(name).keys())
        self.finish(REQUEST, 'Ordinary batch.\n')

    def test_root_authorization_does_not_elevate_rejection_or_allow_replay(self):
        args = self.dispatch('baseline', privilege=APPROVAL)
        args[4] = 'reject-batch'
        self.invoke(args)
        self.private()
        self.assertEqual(list(self.folder.iterdir()), [self.folder / '.batch.json'])
        batch = self.record()
        self.assertEqual(batch['executor_euid'], os.getuid())
        self.assertEqual(batch['evidence_uid'], os.getuid())
        self.assertEqual(batch['reason'], 'preflight_rejected')
        self.assertTrue(all(m['status'] == 'not_run' for m in batch['members']))
        self.invoke(args, 2)
        fixture.BatchHandoffTests.check_blocked(self, [], 'preflight rejected')

    def test_forged_sudo_environment_and_stale_digest_cannot_enter_root_path(self):
        args = self.dispatch('baseline', privilege=APPROVAL)
        self.folder.mkdir(mode=0o700, parents=True)
        info = self.folder.stat()
        forged = dict(os.environ, SUDO_UID=str(os.getuid()), SUDO_GID=str(os.getgid()))
        self.invoke([*args[:4], 'run-root-batch', *args[5:], str(info.st_dev), str(info.st_ino)], 2, env=forged)
        self.invoke([*args[:-1], '0' * 64], 2)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_only_pristine_active_registration_reaches_sudo(self):
        args = self.dispatch('baseline', privilege=APPROVAL)
        runner = fixture.module('runner')
        with patch.object(runner.sys, 'argv', args[3:]), \
                patch.object(runner.os, 'execv', side_effect=OSError('no sudo')) as launch:
            with patch.object(runner.signal, 'pidfd_send_signal', None), self.assertRaises(ValueError):
                runner.main()
            launch.assert_not_called()
            with self.assertRaises(OSError):
                runner.main()
            launch.assert_called_once()
            program, argv = launch.call_args.args
            self.assertEqual(program, SUDO[0])
            self.assertEqual(argv[:-2], [*SUDO, '/usr/bin/python3', '-I', '-B', args[3], 'run-root-batch', *args[5:]])
            self.assertEqual(list(self.folder.iterdir()), [])
            launch.reset_mock()
            self.source.write_text('changed')
            with self.assertRaises(ValueError):
                runner.main()
            self.source.write_text('available = 0\n')
            self.apply('freeze', request_id=REQUEST, evidence='authorization withdrawn')
            with self.assertRaises((KeyError, ValueError)):
                runner.main()
            launch.assert_not_called()
            self.assertEqual(list(self.folder.iterdir()), [])

    @unittest.skipUnless(ROOT_TESTS, 'set TEAMDEV_TEST_ROOT=1 for isolated sudo tests')
    def test_root_cannot_upgrade_an_ordinary_registration(self):
        args = self.dispatch('baseline')
        self.folder.mkdir(mode=0o700, parents=True)
        info = self.folder.stat()
        self.invoke(SUDO + args, 2)
        self.invoke([*SUDO, *args[:4], 'run-root-batch', *args[5:], str(info.st_dev), str(info.st_ino)], 2)
        self.assertEqual(list(self.folder.iterdir()), [])

    @unittest.skipUnless(ROOT_TESTS, 'set TEAMDEV_TEST_ROOT=1 for isolated sudo tests')
    def test_root_rechecks_directory_then_owner_can_page_and_archive(self):
        commands = self.commands('baseline')
        commands[1]['argv'][-1] = 'import os; assert os.getuid() == os.geteuid() == 0'
        args = self.dispatch('baseline', commands, privilege=APPROVAL)
        self.folder.mkdir(mode=0o700, parents=True)
        info = self.folder.stat()
        self.folder.rename(self.folder.with_name('original'))
        self.folder.mkdir(mode=0o700)
        self.invoke([*SUDO, *args[:4], 'run-root-batch', *args[5:], str(info.st_dev), str(info.st_ino)], 2)
        self.assertEqual(list(self.folder.iterdir()), [])
        self.invoke(args)
        self.private()
        for name in ('.batch.json', 'cases.json', 'compile.json'):
            record = self.record(name)
            self.assertEqual(record['executor_euid'], 0)
            self.assertEqual(record['evidence_uid'], os.getuid())
        page = [*args[:4], 'results', *args[5:], 'cases', '0', '100']
        self.assertTrue(json.loads(self.invoke(page))['records'])
        q = self.state['pending'][REQUEST]
        for path, mode in ((self.folder, 0o700), (self.folder / 'cases.results.jsonl', 0o600)):
            path.chmod(mode | 0o040)
            with self.assertRaises(fixture.runtime.Invalid):
                fixture.runtime.inventory(self.folder, q['batch'])
            self.invoke(page, 2)
            path.chmod(mode)
        # Use canonical bytes and no history seal: the authorization itself must reject a fake UID.
        intent = self.folder / '.batch.json'
        raw = intent.read_bytes()
        for fake in (False, os.getuid()):
            intent.write_bytes(json.dumps(dict(json.loads(raw), executor_euid=fake), sort_keys=True).encode())
            self.invoke(page, 2)
            with self.assertRaises(fixture.runtime.Invalid):
                self.apply('progress', **self.identity, request_id=REQUEST, batch_sha256=self.batch_hash,
                           evidence='invalid execution identity')
        intent.write_bytes(raw)
        self.finish(REQUEST, 'Root commands verified.\n')
        self.assertEqual(self.state['history'][REQUEST]['exit']['usable'], ['inventory', 'syntax'])
        self.assertTrue(json.loads(self.invoke(page))['records'])

    def wait_for_tree(self, proc, users):
        until = time.monotonic() + 4
        while time.monotonic() < until and proc.poll() is None:
            if (self.folder / 'cases.json').exists():
                member = self.record('cases.json')
                if member['child']:
                    leader = member['child']['pid']
                    children = Path(f'/proc/{leader}/task/{leader}/children').read_text().split()
                    if (len(children) == 3 and {uid(pid) for pid in children} == users | {0}
                            and any(os.getsid(int(pid)) == int(pid) for pid in children)):
                        self.assertEqual(uid(member['executor']['pid']), 0)
                        self.assertEqual(uid(leader), 0)
                        return [leader, *map(int, children)], member
            time.sleep(.01)
        self.fail('the root process and both test UIDs were not observed together')

    def cancel_active(self):
        # Hold the same open directory across freeze and cancel so watch() cannot win the race.
        runner = fixture.module('runner')
        with runner.directory(str(self.folder)) as fd:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.apply('freeze', request_id=REQUEST, evidence='stop fixture')
            args = argparse.Namespace(action='cancel-batch', task=str(self.task), request=REQUEST, generation=1,
                                      command=self.batch_hash, boot_id=self.state['boot_id'])
            batch = runner.Batch(args, fd, *runner.registration(args))
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(runner.cancel_batch(batch), 0)

    def stop_tree(self, trigger):
        users = {pwd.getpwnam(name).pw_uid for name in ('sbtest1', 'sbtest2')}
        self.assertEqual(len(users - {0, os.getuid()}), 2)
        commands = self.commands('baseline')
        commands[0].update(argv=['/usr/bin/python3', '-I', '-B', str(self.tree)],
                           timeout=5 if trigger == 'timeout' else 15)
        args = self.dispatch('baseline', commands, privilege=APPROVAL)
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            pids, member = self.wait_for_tree(proc, users)
            self.apply('checkpoint', **self.identity, request_id=REQUEST, command_id='cases', ordinal=1,
                       batch_sha256=self.batch_hash, seconds=4, evidence='three UIDs observed')
            start = time.monotonic()
            if trigger == 'cancel':
                self.cancel_active()
            elif trigger == 'damage':
                (self.folder / 'cases.json').write_bytes(b'{}')
            else:
                start = member['deadline']
            _, err = proc.communicate(timeout=61)
            self.assertEqual(proc.returncode, 2, err)
        self.assertLess(time.monotonic() - start, 55)
        for pid in pids + [member['executor']['pid']]:
            self.assertFalse(Path(f'/proc/{pid}').exists(), pid)
        self.assertFalse((self.folder / 'compile.json').exists())
        if trigger == 'damage':
            self.assertEqual(self.record('cases.json'), {})
            self.assertNotEqual(self.record()['status'], 'finished')
            return
        self.private()
        self.assertTrue(self.record('cases.json')['group_empty'])
        self.assertEqual(self.record('cases.json')['exit_code'], -9)
        self.assertEqual(self.record()['executor_euid'], 0)
        self.assertEqual(self.record()['executor'], member['executor'])
        self.assertEqual(self.record()['reason'], 'cancelled' if trigger == 'cancel' else 'timed_out')
        if trigger == 'cancel':
            self.assertTrue(self.record()['cancel_requested'])
            self.apply('exit', **self.identity, request_id=REQUEST, task_id='host-' + REQUEST,
                       batch_sha256=self.batch_hash, terminal='stopped', command_exit='cancelled',
                       no_writers='verified', side_effects='none', evidence='reaped', report_sha256=None)
        else:
            fixture.BatchHandoffTests.check_blocked(self, [], 'timed out')

    @unittest.skipUnless(ROOT_TESTS, 'set TEAMDEV_TEST_ROOT=1 for isolated sudo tests')
    def test_timeout_reaps_three_uids(self):
        self.stop_tree('timeout')

    @unittest.skipUnless(ROOT_TESTS, 'set TEAMDEV_TEST_ROOT=1 for isolated sudo tests')
    def test_ordinary_cancellation_reaps_three_uids(self):
        self.stop_tree('cancel')

    @unittest.skipUnless(ROOT_TESTS, 'set TEAMDEV_TEST_ROOT=1 for isolated sudo tests')
    def test_damaged_member_still_reaps_three_uids_without_repair(self):
        self.stop_tree('damage')
