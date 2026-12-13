"""Offline Linux tests. All commands and records belong to the temporary task."""

import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock


RUNNER = Path(__file__).resolve().parents[1] / "scripts/teamdev/runner.py"
PYTHON = [sys.executable, "-I", "-B"]
ROLE = "maixdev:teamdev-test-runner"
WRITE = "from pathlib import Path; Path('marker').write_text('started')"
WAIT = WRITE + "; import time; time.sleep(3)"


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def identity(path):
    info = path.stat()
    return [info.st_dev, info.st_ino]


class RunnerTest(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.work = Path(sandbox.name).resolve()
        self.task, self.data = self.work / "task-01", self.work / "data"
        self.data.mkdir()
        self.state_file = self.task / ".runtime/state.json"
        self.state_file.parent.mkdir(parents=True)
        self.marker = self.work / "marker"
        self.receipt = self.task / "verification/r1/c1.json"
        self.command = dict(id="c1", argv=PYTHON + ["-c", WRITE], cwd=str(self.work), timeout=5)
        self.pending = dict(generation=1, role=ROLE, agent_id="agent1", acked=True, mode="work",
                            phase="verify", command=self.command)
        self.state = dict(schema=1, task_dir=str(self.task), task_id="task", session_id="session",
                          workspace=str(self.work), data_root=str(self.data), updated=time.monotonic(),
                          task_identity=identity(self.task), workspace_identity=identity(self.work),
                          data_identity=identity(self.data), phase="verify", generations={ROLE: 1},
                          roles={ROLE: "agent1"}, pending={"r1": self.pending},
                          boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip())
        self.save()

    def save(self):
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(self.state, checksum=digest(self.state))))
        tmp.replace(self.state_file)

    def cli(self, action="run", request="r1", generation="1", command="c1"):
        return PYTHON + [str(RUNNER), action, str(self.task), request, generation, command]

    def invoke(self, *args):
        return subprocess.run(self.cli(*args), capture_output=True, text=True, timeout=8)

    def record(self):
        return json.loads(self.receipt.read_text())

    def start(self, program=WAIT):
        self.command["argv"][-1] = program
        self.save()
        proc = subprocess.Popen(self.cli(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.communicate, timeout=8)
        until = time.monotonic() + 4
        while not self.marker.exists():
            if proc.poll() is not None or time.monotonic() >= until:
                self.fail(proc.communicate(timeout=8))
            time.sleep(0.01)
        return proc

    def test_receipt_precedes_exec_and_arguments_are_literal(self):
        self.command["argv"] = PYTHON + ["-c", (
            "import json,os,sys; from pathlib import Path; "
            "r=json.loads(Path('task-01/verification/r1/c1.json').read_text()); "
            "assert r['status']=='running' and r['child']['pid']==os.getpid()==os.getpgrp(); "
            "assert r['executor']['pid']==os.getppid(); Path('marker').write_text(sys.argv[1])"
        ), "literal ; $HOME $(anything)"]
        self.save()
        before = self.state_file.read_bytes()
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(self.marker.read_text(), self.command["argv"][-1])
        record = self.record()
        self.assertEqual(record["command_sha256"], digest(self.command))
        self.assertEqual(record["status"], "exited")
        self.assertTrue(record["group_empty"])
        self.assertLess(record["finished_at"], record["deadline"])
        self.assertNotIn("literal", self.receipt.read_text())
        self.assertEqual(self.state_file.read_bytes(), before)
        self.marker.unlink()
        self.assertEqual(self.invoke().returncode, 2)
        self.assertEqual(self.invoke("cancel").returncode, 2)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.record(), record)

    def test_reject_wrong_identity_and_invalid_command(self):
        for args in (("run", ".."), ("run", "r1", "2"), ("run", "r1", "1", "../c1"),
                     ("run", "r1", "1", "other")):
            self.assertEqual(self.invoke(*args).returncode, 2)
        for obj, key, bad in ((self.pending, "acked", False), (self.pending, "role", "other"),
                              (self.pending, "mode", "ready"), (self.command, "argv", WRITE),
                              (self.command, "timeout", -1), (self.command, "timeout", True),
                              (self.command, "timeout", float("inf")), (self.command, "cwd", "."),
                              (self.state, "boot_id", "old"), (self.state, "schema", 0)):
            with self.subTest(key=key, bad=bad):
                original = obj[key]
                obj[key] = bad
                self.save()
                self.assertEqual(self.invoke().returncode, 2)
                obj[key] = original
        self.save()
        self.state_file.write_text(self.state_file.read_text().replace("started", "changed"))
        self.assertEqual(self.invoke().returncode, 2)
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.receipt.exists())

    def test_reject_linked_state_cwd_and_evidence(self):
        alias = self.work / "alias"
        os.link(self.state_file, alias)
        self.assertEqual(self.invoke().returncode, 2)
        alias.unlink()
        alias.symlink_to(self.work)
        self.command["cwd"] = str(alias)
        self.save()
        self.assertEqual(self.invoke().returncode, 2)
        self.command["cwd"] = str(self.work)
        self.save()
        folder = self.receipt.parent.parent
        folder.symlink_to(self.data)
        self.assertEqual(self.invoke().returncode, 2)
        self.assertFalse(list(self.data.iterdir()))
        folder.unlink()
        self.receipt.parent.mkdir(parents=True)
        target = self.work / "target"
        self.receipt.symlink_to(target)
        self.assertEqual(self.invoke().returncode, 2)
        self.assertFalse(target.exists())
        self.assertFalse(self.marker.exists())

    def hold_state_lock(self):
        fd = os.open(self.data, os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd

    def test_gate_retries_transient_state_lock_contention(self):
        fd = self.hold_state_lock()
        proc = subprocess.Popen(self.cli(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(proc.communicate, timeout=8)
        until = time.monotonic() + 3
        while not self.receipt.exists() or self.record()["status"] != "running":
            self.assertLess(time.monotonic(), until)
            time.sleep(0.01)
        time.sleep(0.1)
        self.assertFalse(self.marker.exists())
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.assertEqual(proc.wait(timeout=4), 0)
        self.assertEqual(self.marker.read_text(), "started")
        self.assertEqual(self.record()["status"], "exited")
        self.assertTrue(self.record()["group_empty"])

    def test_gate_never_released_if_state_lock_is_unavailable(self):
        self.hold_state_lock()
        result = self.invoke()
        self.assertFalse(self.marker.exists())
        record = self.record()
        self.assertEqual(record["status"], "revoked")
        self.assertEqual(record["exit_code"], 125)
        self.assertTrue(record["group_empty"])
        self.assertLess(record["finished_at"], record["deadline"])
        self.assertEqual(result.returncode, 1)

    def test_failed_running_receipt_commit_keeps_gate_closed(self):
        inject = (
            "import os,runpy,sys; from unittest.mock import Mock; "
            "os.replace=Mock(side_effect=OSError('injected commit failure')); "
            "sys.argv.pop(0); runpy.run_path(sys.argv[0],run_name='__main__')"
        )
        result = subprocess.run(PYTHON + ["-c", inject] + self.cli()[len(PYTHON):],
                                capture_output=True, timeout=8)
        self.assertEqual(result.returncode, 2, result)
        self.assertEqual(self.record()["status"], "starting")
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.invoke().returncode, 2)

    def test_reused_pid_cannot_be_signalled(self):
        spec = importlib.util.spec_from_file_location("runner", RUNNER)
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        supervisor = runner.identity(os.getpid())
        child = dict(pid=123, ppid=os.getpid(), pgid=123, sid=123, start_ticks=7)
        receipt = mock.MagicMock()
        receipt.record = dict(boot_id=self.state["boot_id"], executor=supervisor, child=child)
        with mock.patch.object(runner, "identity", side_effect=[dict(child, start_ticks=8), supervisor]), \
                mock.patch.object(runner.os, "killpg") as send:
            with self.assertRaisesRegex(ValueError, "ownership"):
                runner.stop(receipt, child["pid"])
            send.assert_not_called()

    def test_racing_replay_and_cancel(self):
        proc = self.start()
        self.assertEqual(self.invoke().returncode, 2)
        self.assertEqual(self.invoke("cancel", "r1", "2").returncode, 2)
        self.assertFalse(self.record()["cancel_requested"])
        result = self.invoke("cancel")
        self.assertEqual(result.returncode, 0, result)
        self.assertIn("exit not confirmed", result.stdout)
        self.assertEqual(proc.wait(timeout=6), 1)
        self.assertEqual(self.record()["status"], "cancelled")
        self.assertTrue(self.record()["group_empty"])

    def test_revoke_generation_or_command_while_running(self):
        for change in ("generation", "freeze", "argv"):
            with self.subTest(change=change):
                proc = self.start()
                if change == "generation":
                    self.state["generations"][ROLE] += 1
                elif change == "freeze":
                    self.pending["stopped_command"] = self.pending.pop("command")
                else:
                    self.command["argv"][-1] = WRITE
                self.save()
                self.assertEqual(proc.wait(timeout=6), 1)
                self.assertEqual(self.record()["status"], "revoked")
                self.assertTrue(self.record()["group_empty"])
                self.assertLess(self.record()["exit_code"], 0)
                self.marker.unlink()
                self.receipt.unlink()
                self.state["generations"][ROLE] = 1
                self.pending["command"] = self.command

    def test_timeout_and_unexpected_residual_writer_are_reaped(self):
        writer = "import time; f=open('marker','a'); [(f.write('x'),f.flush(),time.sleep(.01)) for i in range(300)]"
        for duration, timeout, reason in ((3, 1, "timed_out"), (0.3, 4, "residual")):
            with self.subTest(reason=reason):
                self.command["timeout"] = timeout
                proc = self.start(f"import subprocess,time; subprocess.Popen({PYTHON + ['-c', writer]!r}); time.sleep({duration})")
                self.assertEqual(proc.wait(timeout=6), 1)
                self.assertEqual(self.record()["status"], reason)
                self.assertTrue(self.record()["group_empty"])
                data = self.marker.read_bytes()
                self.assertGreater(len(data), 0)
                time.sleep(0.1)
                self.assertEqual(self.marker.read_bytes(), data)
                self.receipt.unlink()
                self.marker.unlink()

    def test_damaged_pid_evidence_blocks_without_signalling(self):
        proc = self.start(WAIT.replace("sleep(3)", "sleep(.6)") + "; Path('marker').write_text('finished')")
        record = self.record()
        record["child"]["start_ticks"] -= 1
        tmp = self.receipt.with_suffix(".tmp")
        tmp.write_text(json.dumps(record))
        tmp.replace(self.receipt)
        self.assertEqual(proc.wait(timeout=5), 2)
        self.assertEqual(self.marker.read_text(), "finished")
        self.assertNotIn("group_empty", self.record())
        self.assertEqual(self.invoke().returncode, 2)
        self.assertEqual(self.invoke("cancel").returncode, 2)

    def test_nonzero_exit_is_not_success(self):
        self.command["argv"][-1] = "raise SystemExit(23)"
        self.save()
        self.assertEqual(self.invoke().returncode, 1)
        self.assertEqual(self.record()["exit_code"], 23)
        self.assertTrue(self.record()["group_empty"])


if __name__ == "__main__":
    unittest.main()
