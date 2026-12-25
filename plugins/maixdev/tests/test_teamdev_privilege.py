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
import sys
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


class PreflightGuideTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        plugin = Path(__file__).resolve().parents[1]
        refs = plugin / 'skills/teamdev/references'
        cls.agent = (plugin / 'agents/teamdev-test-runner.md').read_text().split('## 产出物写路径', 1)[1]
        cls.handoff = (refs / 'coordination.md').read_text().split('### Runner 的交接边界', 1)[1].split('\n## ', 1)[0]
        guide = (refs / 'runner.md').read_text()
        cls.before, cls.reject = guide.split('## 预检拒绝', 1)
        cls.reject, execute = cls.reject.split('## 前台执行', 1)
        cls.execute = execute.split('### 特权批次的证据', 1)[0]
        cls.root = cls.before.split('### 特权批次预检', 1)[1]

    def require_terms(self, section, *terms):
        for term in terms:
            with self.subTest(term=term):
                self.assertIn(term, section)

    def test_v2_handoff_guides_do_not_race_ack_registration(self):
        # This checks the distributed instructions, not host notification delivery.
        for section in (self.agent, self.handoff, self.before):
            with self.subTest(guide=section[:24]):
                self.assertLess(section.index('ACK_COMMITTED'), section.index('runtime.py pending'))
                self.assertNotIn('发出 ACK 后自行用 Bash 前台查询', section)
        self.require_terms(self.handoff, '只读接单短轮', '先 `launched` 再 `ack`', '不重放', '不能把接单通知当退出证明')
        self.require_terms(self.handoff, '已绑定且空闲', '无在途工作', '只读连通确认', '不猜 ID')
        self.require_terms(self.agent, '已绑定且空闲', '不发 ACK、不执行或写入')
        entry = Path(__file__).resolve().parents[1] / 'skills/teamdev/SKILL.md'
        self.assertRegex(entry.read_text(), r'仅 v2 Runner .*ACK_COMMITTED.*v1 .*不等待此通知')

    def test_v2_issue_routing_keeps_evidence_and_consent_distinct(self):
        refs = Path(__file__).resolve().parents[1] / 'skills/teamdev/references'
        handoff = (refs / 'coordination.md').read_text().split('## 阻塞分派', 1)[1].split('\n## ', 1)[0]
        rows = [row for row in handoff.splitlines() if row.startswith('| `')]
        for reason, action in [('USER_APPROVAL_REQUIRED', '请用户决定'),
                               ('HOST_PERMISSION_DENIED', '不换代理'),
                               ('TECHNICAL_PROOF_MISSING', '不能以扩大用户授权代替证明'),
                               ('UNSAFE_FIXTURE', '测试作者'), ('REPORT_PENDING', '不是重新启动业务的理由'),
                               ('EXECUTION_UNKNOWN', '冻结')]:
            with self.subTest(reason=reason):
                matches = [row for row in rows if f'`{reason}`' in row]
                self.assertEqual(len(matches), 1)
                self.assertIn(action, matches[0].split('|')[2])
        self.require_terms(handoff, '无相关新事实不得重派', '停止自动尝试', '跨用途有效')

    def test_registration_is_separate_from_limited_environment_probes(self):
        for name, section in [('agent', self.agent), ('handoff', self.handoff), ('runner', self.before)]:
            with self.subTest(document=name):
                self.require_terms(section, '首次只读准备', '不运行命令', 'ACK', 'runtime.py pending',
                                   '不用 Read、Grep、Glob', '其他方式查 `state.json`', '不调用 `apply`',
                                   'v2 root', 'acked=true', 'frozen=false', '角色绑定', '批准引用', '业务启动前',
                                   '普通账号', '宿主许可', '前台只读 Bash', '限本批对象', '固定参数',
                                   '不能代替核实', '逐项限时', '本轮截止点', '权限等待', '不用 `progress`',
                                   '`checkpoint` 续期', '冻结或超期')
                self.assertNotIn('只调用原有前台入口', section)
                self.assertNotIn('唯一 Bash 入口', section)
                self.assertRegex(section, r'(禁止|不得)[^。]*执行交接脚本[^。]*试跑[^。]*绕过')
        for section in (self.agent, self.root):
            self.require_terms(section, 'EACCES', '不是绕过', '/usr/bin/sudo -n -l', '修改文件或权限')
            self.assertRegex(section, r'禁止读取 `/etc/sudoers` 或测试账号 HOME 内容')

    def test_identity_gate_precedes_other_probes_and_both_launch_decisions(self):
        for name, section in [('agent', self.agent), ('handoff', self.handoff), ('runner', self.root)]:
            with self.subTest(document=name):
                registration, identity = section.split('仅核对时限和自身真实、有效 UID/GID', 1)
                self.require_terms(registration, 'acked=true', 'frozen=false', '角色绑定', '批准引用', '与交接一致')
                self.assertNotIn('授权和身份匹配', registration)
                identity, checks = identity.split('四项非零并匹配登记后，才允许', 1)
                self.require_terms(identity, '身份不明或不符交 Main', '不查其余对象、不启动、不拒批')
                checks, decision = checks.split('`run-batch` 或 `reject-batch` 二选一前', 1)
                self.assertIn('独立检查其余对象', checks)
                self.assertRegex(decision, r'重新调用同一 `runtime.py pending`.*复核绑定、批摘要、授权、ACK、冻结和剩余时限'
                                           r'.*再查同次启动的单调时钟')
                self.assertRegex(decision, r'复核失败、冻结或超期、时间不足.*不调用两入口、不写报告')
                self.require_terms(decision, '不是 ACK 补查', '不重复 ACK、不轮询', '不适用于批终态后的报告期')

    def test_expiry_during_preflight_blocks_even_rejection(self):
        first, checks = self.root.split('#### 账号、文件与现场', 1)
        self.require_terms(first, 'pending.deadline', '单调时钟绝对秒数', '`pending` 不返回 `boot_id`',
                           '/usr/bin/python3 -I -B -c', '/proc/sys/kernel/random/boot_id', 'time.monotonic()',
                           '短上限', '操作余量', '较小值', '无法确认时立即停', 'id -ru', 'id -u', 'id -rg', 'id -g')
        checks, refresh = checks.split('#### 执行或拒绝前复核', 1)
        self.require_terms(checks, 'sha256sum', 'os.pidfd_open', '/usr/bin/sudo -n -l')
        self.assertRegex(refresh, r'即使预检开始时未超期.*刚查到的 `pending.deadline`.*重新计算余量'
                                  r'.*超期.*不调用两入口、不写报告、不续期')

    def test_file_and_process_checks_are_scoped_and_fail_closed(self):
        files = self.root.split('#### 账号、文件与现场', 1)[1].split('\n#### ', 1)[0]
        self.require_terms(files, 'stat -c', 'ls -ld', 'ENOENT',
                           '悬空链接', 'pgrep -U', 'pgrep -u', 'ps -U', '可见范围内无匹配', '其他值是错误')
        gate, result = files.split('sha256sum', 1)
        self.require_terms(gate, '明确获准读取', '普通文件', '规范绝对路径', '可信父目录', '无符号链接', '预期身份')
        self.require_terms(result, 'SHA-256', '拒绝链接、设备和 FIFO', '漂移即停')

    def test_self_probes_and_verified_outer_interpreter(self):
        probes = self.root.split('#### 进程身份与解释器', 1)[1].split('\n#### ', 1)[0]
        self.require_terms(probes, '/proc/self/status', '/proc/1/status', '跨 UID', 'stat',
                           '/proc/thread-self/children', '样本不保证', '固定内层', '/usr/bin/python3 -I -B',
                           'os.pidfd_open(os.getpid())', 'signal.pidfd_send_signal(fd, 0)', 'os.close(fd)',
                           'prctl(36, 1, 0, 0, 0)', '无子进程', '禁止发送实际信号', 'PATH 默认',
                           '启动前选用已验证的绝对路径', '报告中记录实际解释器')
        self.assertRegex(self.execute, r"/usr/bin/python3 -I -B '[^']*/runner.py' run-batch ")

    def test_policy_covers_dynamic_arguments_without_trial_execution(self):
        policy = self.root.split('#### 非交互 sudo 策略', 1)[1]
        self.require_terms(policy, '/usr/bin/sudo -n -l', '不执行任何提权命令', '目标 root',
                           '/usr/bin/python3 -I -B', '规范绝对路径', 'run-root-batch', '批摘要',
                           '设备号和 inode', '覆盖这两个动态尾参', '无冲突的 `(ALL : ALL) NOPASSWD: ALL`',
                           '仅退出 0', '不相关的免密项', '仅覆盖固定参数均不足', '不能证明时按下节拒绝',
                           '禁止预创建目录', '猜值', '试跑', '改策略', '不降级', '不重试', '不补发拒绝凭据')

    def test_reject_and_run_are_mutually_exclusive(self):
        self.assertNotIn('在任何命令', self.reject)
        self.require_terms(self.reject, '未冻结且未超期', '业务命令', '普通账号前台二选一', '从未尝试启动',
                           '调用一次 `reject-batch`', '不依赖 pidfd', '不提权', '不得把 `reject-batch`')
        self.require_terms(self.execute, '仅在预检通过时', '调用一次 `run-batch`')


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

    def test_v2_handoff_needs_committed_ack_not_just_a_notification(self):
        # Stop at the actual commit boundary. This exercises the CLI, not a live agent.
        original = self.apply
        observed = []

        def query():
            result = subprocess.run(
                [sys.executable, '-I', '-B', str(fixture.ROOT / 'runtime.py'), 'pending'],
                input=json.dumps(dict(task_dir=str(self.task), request_id=REQUEST)), text=True,
                capture_output=True, check=True, timeout=5)
            return json.loads(result.stdout)['pending']

        def intercept(action, **fields):
            if action == 'ack':
                observed.append(query())
                self.invoke([sys.executable, '-I', '-B', str(fixture.ROOT / 'runner.py'),
                             'run-batch', str(self.task), REQUEST, '1', self.batch_hash], 2)
                self.assertFalse(self.folder.exists())
            original(action, **fields)

        with patch.object(self, 'apply', side_effect=intercept):
            args = self.dispatch('baseline')
        before, = observed
        after = query()
        self.assertFalse(before['acked'])
        self.assertTrue(after['acked'])
        for field in ('task_id', 'agent_id', 'generation', 'batch_sha256'):
            self.assertEqual(before[field], after[field])
        self.invoke(args)
        self.finish(REQUEST, 'Both checks completed after registration.\n')
        self.invoke(args, 2)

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
            for module, name in ((runner.os, 'pidfd_open'), (runner.signal, 'pidfd_send_signal')):
                with self.subTest(missing=name), patch.object(module, name, None, create=True):
                    with self.assertRaisesRegex(ValueError, 'pidfd support required'):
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
