"""Offline Linux tests. All commands and records belong to the temporary task."""

import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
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
ZOMBIE = """
import os
child = os.fork()
if not child:
    os._exit(0)
os.waitid(os.P_PID, child, os.WEXITED | os.WNOWAIT)
"""
DETACHED = (
    "import os,time; from pathlib import Path; "
    "Path('detached.pid').write_text(str(os.getpid())); "
    "Path('marker').write_text('started'); time.sleep(60)"
)


def cleanup_pid_file(path):
    try:
        pid = int(path.read_text())
    except (OSError, ValueError):
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def identity(path):
    info = path.stat()
    return [info.st_dev, info.st_ino]


class TaskFixture(unittest.TestCase):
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


class RunnerTest(TaskFixture):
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

    def test_adopted_zombie_is_not_residual(self):
        self.command["argv"][-1] = ZOMBIE
        self.save()
        outcome = self.invoke()
        record = self.record()
        self.assertEqual(record["exit_code"], 0)
        self.assertTrue(record["group_empty"])
        self.assertEqual(record["status"], "exited")
        self.assertEqual(outcome.returncode, 0, outcome)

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

    def test_detached_descendant_timeout_is_reaped(self):
        self.addCleanup(cleanup_pid_file, self.work / "detached.pid")
        self.command["argv"][-1] = (
            "import subprocess,sys,time; "
            f"subprocess.Popen([sys.executable,'-I','-B','-c',{DETACHED!r}], start_new_session=True); "
            "time.sleep(60)")
        self.command["timeout"] = 2
        self.save()
        result = self.invoke()
        self.assertEqual(result.returncode, 1, result)
        self.assertEqual(self.record()["status"], "timed_out")
        self.assertTrue(self.record()["group_empty"])
        pid = int((self.work / "detached.pid").read_text())
        self.assertFalse(Path(f"/proc/{pid}").exists())
        self.assertEqual(self.marker.read_text(), "started")

    def test_detached_adopted_descendant_is_reaped(self):
        self.addCleanup(cleanup_pid_file, self.work / "detached.pid")
        grandchild = (
            "import os,time; from pathlib import Path; "
            "Path('detached.pid').write_text(str(os.getpid())); "
            "Path('marker').write_text('started'); time.sleep(60)")
        child = (
            "import subprocess,sys; "
            f"subprocess.Popen([sys.executable,'-I','-B','-c',{grandchild!r}], start_new_session=True)")
        self.command["argv"][-1] = (
            "import subprocess,sys,time; from pathlib import Path; "
            f"subprocess.Popen([sys.executable,'-I','-B','-c',{child!r}]); "
            "deadline=time.time()+3\n"
            "while not Path('marker').exists() and time.time()<deadline: time.sleep(.01)")
        self.save()
        result = self.invoke()
        self.assertEqual(result.returncode, 1, result)
        self.assertEqual(self.record()["status"], "residual")
        self.assertTrue(self.record()["group_empty"])
        pid = int((self.work / "detached.pid").read_text())
        self.assertFalse(Path(f"/proc/{pid}").exists())


def build(cid, source, cwd, *requires):
    capture = dict(format="build", stream=None, mapping=None, rules=[], approval_ref="approved",
                   limits=dict(event_bytes=4096, output_bytes=2000000, buffer_bytes=16384))
    return dict(id=cid, argv=PYTHON + ["-c", source], cwd=str(cwd), timeout=5,
                kind="build", capture=capture, requires=list(requires))


def fingerprint(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class BatchFixture(TaskFixture):
    def setUp(self):
        super().setUp()
        self.folder = self.receipt.parent
        self.intent = self.folder / ".batch.json"
        self.source = self.work / "asset.opaque"
        self.source.write_bytes(b"version 1")
        self.later = self.work / "later"
        self.first = build("c1", WRITE, self.work)
        self.second = build("c2", WRITE.replace("marker", "later"), self.work)
        self.check = dict(id="one", command="c1", kind="build", cases=[])
        self.plan = dict(input_id="v1", files={str(self.source): fingerprint(self.source),
                                             str(self.work / "missing"): None},
                         dirs={str(self.work): identity(self.work)}, conditions="offline",
                         checks=[self.check, dict(self.check, id="two", command="c2", cases=[])])
        self.state.update(schema=2, revision=9, session_generation=1, phase_revision=2,
                          scope="unit", unit="U01", plan=self.plan, history={}, monitor=None)
        owner = {k: self.state[k] for k in ("schema", "task_dir", "task_id", "session_id",
                                           "session_generation", "workspace")}
        for name in ("task_dir", "workspace", "session_id"):
            (self.data / f"{name}-{digest(owner[name])}.json").write_text(json.dumps(owner))
        self.spec = {k: self.state[k] for k in ("task_dir", "task_id", "session_id", "session_generation",
                                               "boot_id", "phase", "phase_revision", "scope", "unit")}
        self.spec.update(version=2, request_id="r1", generation=1, agent_id="agent1", input_id="v1",
                         checks=["one", "two"], commands=[self.first, self.second], batch_budget=7,
                         host_timeout=72, stop_method="cancel", effects_ref="offline",
                         report=str(self.folder / "verify.md"))
        del self.pending["command"]
        self.pending.update(batch=self.spec, task_id="host", session_id="session", unit="U01",
                            phase_revision=2, scope="unit", input_id="v1", dispatched=time.monotonic(),
                            files={self.spec["report"]: [str(self.task), identity(self.task)]})
        self.register()

    def register(self):
        self.spec.update(plan_sha256=digest(self.plan), input_stamp=digest(self.plan["files"]))
        self.batch_hash = self.pending["batch_sha256"] = digest(self.spec)
        self.pending.update(ack_time=time.monotonic(), checks=self.spec["checks"], report=self.spec["report"],
                            plan_sha256=self.spec["plan_sha256"], input_stamp=self.spec["input_stamp"])
        self.state["updated"] = time.monotonic()
        self.save()

    def cli(self, action="run-batch", *extra):
        return super().cli(action, command=self.batch_hash) + list(extra)

    def batch(self):
        return json.loads(self.intent.read_text())

    def launch(self, inject="", action='run-batch'):
        cmd = self.cli(action)
        if inject:
            code = ("import importlib.util,os,sys,time; sys.argv.pop(0); "
                    "s=importlib.util.spec_from_file_location('runner',sys.argv[0]); "
                    "r=importlib.util.module_from_spec(s); s.loader.exec_module(r); "
                    + inject + "; sys.exit(r.main())")
            cmd = PYTHON + ["-c", code] + cmd[len(PYTHON):]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.communicate, timeout=8)
        return proc

    def wait_for(self, proc, predicate):
        until = time.monotonic() + 4
        while not predicate():
            if proc.poll() is not None or time.monotonic() >= until:
                self.fail(proc.communicate(timeout=8))
            time.sleep(0.005)

    def revoke(self):
        self.pending.update(stopped_batch=self.pending.pop("batch"), frozen="revoked")
        self.state["revision"] += 1
        self.save()


class BatchTest(BatchFixture):
    def test_reject_batch_publishes_only_a_terminal_receipt_once(self):
        before = self.state_file.read_bytes()
        proc = subprocess.Popen(self.cli("reject-batch"), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        stdout, stderr = proc.communicate(timeout=8)
        self.assertEqual(proc.returncode, 0, stderr)
        self.assertNotIn(WRITE.encode(), stdout + stderr)
        batch = self.batch()
        self.assertEqual(batch["executor"]["pid"], proc.pid)
        self.assertEqual(batch["batch_sha256"], self.batch_hash)
        self.assertEqual(batch["status"], "stopped")
        self.assertFalse(batch["cancel_requested"])
        self.assertEqual(batch["reason"], "preflight_rejected")
        self.assertLessEqual(batch["started_at"], batch["finished_at"])
        self.assertLessEqual(batch["finished_at"], batch["batch_hard_deadline"])
        self.assertEqual(batch["members"], [dict(id=c, status="not_run", receipt_sha256=None,
                                                 reason="preflight_rejected") for c in ("c1", "c2")])
        for action in ("run-batch", "reject-batch"):
            self.assertEqual(self.invoke(action).returncode, 2)
        self.assertEqual(self.batch(), batch)
        self.assertEqual(list(self.folder.iterdir()), [self.intent])
        self.assertFalse(self.marker.exists() or self.later.exists())
        self.assertEqual(self.state_file.read_bytes(), before)

    def test_reject_batch_requires_authority_and_pristine_evidence(self):
        self.source.write_bytes(b"changed")
        self.assertEqual(self.invoke("reject-batch").returncode, 2)
        self.source.write_bytes(b"version 1")
        self.folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.receipt.symlink_to(self.marker)
        self.assertEqual(self.invoke("reject-batch").returncode, 2)
        self.receipt.unlink()
        self.pending["acked"] = False
        self.save()
        self.assertEqual(self.invoke("reject-batch").returncode, 2)
        self.pending["acked"] = True
        self.revoke()
        self.assertEqual(self.invoke("reject-batch").returncode, 2)
        self.assertFalse(self.intent.exists() or self.marker.exists())

    def test_reject_and_run_batch_race_has_exactly_one_publisher(self):
        procs = [subprocess.Popen(self.cli(action), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                 for action in ("run-batch", "reject-batch")]
        for proc in procs:
            self.addCleanup(proc.communicate, timeout=8)
        run, reject = [proc.wait(timeout=8) for proc in procs]
        self.assertCountEqual([run, reject], [0, 2])
        self.assertEqual(self.batch()["executor"]["pid"], procs[int(run != 0)].pid)
        self.assertEqual(self.batch()["status"], "finished" if not run else "stopped")
        for path in (self.marker, self.later, self.receipt, self.folder / "c2.results.jsonl"):
            self.assertEqual(path.exists(), not run)

    def test_documented_capture_examples_register_and_collect(self):
        guide = RUNNER.parents[2] / "skills/teamdev/references/runner.md"
        examples = [json.loads(part.split("```", 1)[0]) for part in guide.read_text().split("```json\n")[1:]]
        self.assertEqual([ex["format"] for ex in examples], ["json-lines", "text-lines", "build"])
        self.spec["checks"][0] = self.check["id"] = "check-1"
        for capture in examples:
            with self.subTest(fmt=capture["format"]):
                self.first["capture"] = capture
                self.first["kind"] = self.check["kind"] = "build" if capture["format"] == "build" else "test"
                self.check["cases"] = []
                source = WRITE
                if self.check["kind"] == "test":
                    self.check["cases"] = [dict(suite="stock", test="case-1", attempts=1)]
                    source = "import sys; print('case-1 PASS\\n1 passed', file=sys.stderr)"
                    if capture["stream"] == "stdout":
                        rows = [dict(group="stock", state="opened"),
                                dict(group="stock", name="case-1", state="opened"),
                                dict(group="stock", name="case-1", state="ok"), dict(group="stock", state="ok")]
                        source = "; ".join(f"print({json.dumps(row)!r})" for row in rows)
                self.first["argv"][-1] = source
                self.register()
                result = self.invoke()
                self.assertEqual(result.returncode, 0, result)
                self.assertEqual(self.record()["capture_status"], "complete")
                self.folder.rename(self.folder.with_name(capture["format"]))

    def test_nonzero_continues_in_order_and_binds_raw_bytes(self):
        self.first["argv"][-1] = WRITE + "; raise SystemExit(23)"
        self.second["argv"][-1] = (
            "import json; from pathlib import Path; "
            "r=json.loads(Path('task-01/verification/r1/c1.json').read_bytes()); "
            "assert r['group_empty'] and r['exit_code']==23; Path('later').touch()")
        self.register()
        before = self.state_file.read_bytes()
        outcome = self.invoke()
        self.assertEqual(outcome.returncode, 1, outcome)
        self.assertTrue(self.later.exists())
        batch = self.batch()
        self.assertEqual(batch["status"], "finished")
        self.assertEqual(batch["batch_hard_deadline"], batch["started_at"] + 7)
        self.assertEqual(self.state_file.read_bytes(), before)
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual(len(list(self.folder.iterdir())), 5)
        for path in self.folder.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.stat().st_nlink, 1)
        for i, member in enumerate(batch["members"], 1):
            path = self.folder / f"c{i}.json"
            record = json.loads(path.read_bytes())
            self.assertEqual(member, dict(id=f"c{i}", status="exited", reason=None,
                                          receipt_sha256=fingerprint(path)))
            self.assertEqual(record["command_sha256"], digest(self.spec["commands"][i - 1]))
            self.assertEqual(record["ordinal"], i)
            self.assertEqual(record["capture_status"], "complete")
            self.assertEqual(record["result_sha256"], fingerprint(self.folder / f"c{i}.results.jsonl"))
            self.assertEqual(record["executor"], batch["executor"])
            self.assertLessEqual(record["deadline"], batch["batch_hard_deadline"])
        self.assertGreater(record["deadline"], self.record()["deadline"])
        self.assertEqual(self.invoke().returncode, 2)
        self.assertEqual(self.batch(), batch)

    def test_failed_dependency_skips_only_that_branch(self):
        self.first["argv"][-1] = "raise SystemExit(1)"
        self.second["requires"] = ["c1"]
        self.spec["commands"].append(build("c3", WRITE, self.work))
        self.spec["checks"].append("three")
        self.plan["checks"].append(dict(self.check, id="three", command="c3"))
        self.register()
        self.assertEqual(self.invoke().returncode, 2)
        self.assertTrue(self.marker.exists())
        self.assertFalse(self.later.exists())
        self.assertFalse(list(self.folder.glob("*c2*")))
        self.assertEqual(self.batch()["members"][1], dict(id="c2", status="not_run",
                                                         receipt_sha256=None, reason="dependency"))
        self.assertEqual(self.batch()["status"], "stopped")

    def test_validate_entire_batch_before_first_side_effect(self):
        alias = self.work / "alias"
        alias.symlink_to(self.work)
        for obj, key, bad in ((self.pending, "acked", False), (self.pending, "task_id", ""),
                              (self.spec, "host_timeout", 71.9), (self.spec, "generation", True),
                              (self.second, "id", "c1"), (self.second, "cwd", str(alias)),
                              (self.second, "timeout", True), (self.first, "requires", ["c2"]),
                              (self.second, "kind", "test"), (self.second, "argv", []),
                              (self.second["capture"], "format", "unknown"),
                              (self.plan["dirs"], str(self.work), [0, 1])):
            with self.subTest(key=key, bad=bad):
                old, obj[key] = obj[key], bad
                self.register()
                self.assertEqual(self.invoke().returncode, 2)
                self.assertFalse(self.intent.exists())
                obj[key] = old
        self.register()
        self.spec["commands"].reverse()
        self.save()
        self.assertEqual(self.invoke().returncode, 2)
        self.spec["commands"].reverse()
        self.pending["command"] = self.command
        self.save()
        self.assertEqual(self.invoke().returncode, 2)
        self.assertEqual(subprocess.run(super().cli(), capture_output=True, timeout=8).returncode, 2)
        del self.pending["command"]
        self.save()
        wrong = self.cli()
        wrong[-2] = "2"
        self.assertEqual(subprocess.run(wrong, capture_output=True, timeout=8).returncode, 2)
        self.folder.mkdir(mode=0o700, parents=True)
        target = self.folder / "c2.results.jsonl"
        target.symlink_to(self.later)
        self.assertEqual(self.invoke().returncode, 2)
        self.assertTrue(target.is_symlink())
        self.assertFalse(self.marker.exists())

    def test_preflight_and_postflight_detect_asset_drift(self):
        self.source.write_text("different")
        self.assertEqual(self.invoke().returncode, 2)
        self.assertFalse(self.marker.exists())
        self.source.write_bytes(b"version 1")
        self.first["argv"][-1] = WRITE + "; Path('missing').touch()"
        self.register()
        self.assertEqual(self.invoke().returncode, 2)
        self.assertTrue(self.marker.exists())
        self.assertFalse(self.later.exists())
        self.assertTrue(self.record()["group_empty"])

    def test_replay_and_cancel_running_after_freeze(self):
        self.first["argv"][-1] = WAIT
        self.register()
        proc = self.launch()
        self.wait_for(proc, self.marker.exists)
        self.assertEqual(self.invoke("reject-batch").returncode, 2)
        self.assertEqual(self.batch()["status"], "running")
        self.assertEqual(self.invoke().returncode, 2)
        self.assertEqual(self.invoke("cancel-batch").returncode, 2)
        folder = os.open(self.folder, os.O_DIRECTORY)
        try:
            fcntl.flock(folder, fcntl.LOCK_EX)
            proc.send_signal(signal.SIGSTOP)
        finally:
            os.close(folder)
        try:
            self.revoke()
            self.assertEqual(self.invoke("cancel-batch").returncode, 0)
            self.assertTrue(self.batch()["cancel_requested"])
        finally:
            proc.send_signal(signal.SIGCONT)
        self.assertEqual(proc.wait(timeout=6), 2)
        self.assertEqual(self.record()["status"], "cancelled")
        self.assertTrue(self.record()["group_empty"])
        self.assertFalse(self.later.exists())
        self.assertEqual(self.batch()["members"][1]["reason"], "cancelled")

    def test_gate_freeze_and_between_members_cancel(self):
        for gate in (True, False):
            with self.subTest(gate=gate):
                # Pause after the running/terminal member commit but outside the directory lock.
                condition = "'running'" if gate else "'exited'"
                path = self.work / ("gate" if gate else "between")
                hook = f"""
original = r.Receipt.lock
@r.contextmanager
def pause(self):
    with original(self):
        yield
    if self.name == 'c1.json' and self.record and self.record.get('status') == {condition} and not os.path.exists({str(path)!r}):
        open({str(path)!r},'w').close()
        time.sleep(0.5)
r.Receipt.lock = pause
"""
                proc = self.launch("exec(" + repr(hook) + ")")
                self.wait_for(proc, path.exists)
                self.revoke()
                if not gate:
                    self.assertEqual(self.invoke("cancel-batch").returncode, 0)
                self.assertEqual(proc.wait(timeout=6), 2)
                self.assertEqual(self.marker.exists(), not gate)
                self.assertFalse(self.later.exists())
                self.assertTrue(self.record()["group_empty"])
                self.assertEqual(self.record()["status"], "revoked" if gate else "exited")
                self.assertEqual(self.batch()["members"][1]["reason"], "revoked" if gate else "cancelled")
                if gate:
                    self.folder.rename(self.folder.with_name("first"))
                    self.pending["batch"] = self.pending.pop("stopped_batch")
                    del self.pending["frozen"]
                    self.save()

    def test_two_full_pipes_and_safe_pagination(self):
        sentinel = "PRIVATE_SENTINEL"
        mapping = dict(event_key="action", suite_key="group", case_key="name", attempt_key=None,
                       detail_key="note", events=[dict(value=e, level="either", event=e)
                                                  for e in ("begin", "pass", "fail")])
        events = []
        self.first["kind"] = self.check["kind"] = "test"
        cap = self.first["capture"]
        cap.update(format="json-lines", stream="stdout", mapping=mapping)
        expected = {}
        for group in ("A", "B", "C"):
            events.append(dict(group=group, action="begin"))
            for n in range(80):
                name = f"case-{group}-{n}"
                self.check["cases"].append(dict(suite=group, test=name, attempts=1))
                events.append(dict(group=group, name=name, action="begin"))
                if n:
                    source = f"{group}:{n}"
                    expected[(group, name, 1)] = (source, f"CODE-{name}")
                    cap["rules"].append(dict(stream="stdout", check_id="one", test_id=name, event="detail",
                                             match="contains", token="wrong total", code=f"CODE-{name}", source=source))
                events.append(dict(group=group, name=name, action="fail" if n else "pass",
                                   note=f"{group}:{n} wrong total {sentinel}" if n else "ok"))
            events.append(dict(group=group, action="fail"))
        payload = self.work / "events"
        payload.write_text("".join(json.dumps(e) + "\n" for e in events))
        self.first["argv"][-1] = (
            "import os; from pathlib import Path; Path('marker').open('a').write('1'); "
            f"[(os.write(2, b'{sentinel} fake-receipt\\n'*50), os.write(1, e)) "
            "for e in open('events','rb')]; raise SystemExit(1)")
        self.register()
        outcome = self.invoke()
        self.assertEqual(outcome.returncode, 1, outcome)
        self.assertLess(len(outcome.stdout), 1024)
        self.assertNotIn(sentinel, outcome.stdout + outcome.stderr)
        for path in self.folder.iterdir():
            self.assertNotIn(sentinel.encode(), path.read_bytes())
        results = self.folder / "c1.results.jsonl"
        rows = [json.loads(line) for line in results.read_bytes().splitlines()]
        self.assertEqual({(e["suite"], e["test"], e["attempt"]): (e["source"], e["code"])
                          for e in rows if e["event"] == "detail"}, expected)
        self.assertEqual({(e["suite"], e["test"]) for e in rows if e["event"] == "pass"},
                         {(g, f"case-{g}-0") for g in "ABC"})
        actual, offset = [], 0
        while offset is not None:
            page = self.invoke("results", "c1", str(offset), "100")
            self.assertEqual(page.returncode, 0, page)
            data = json.loads(page.stdout)
            self.assertLessEqual(len(data["records"]), 100)
            actual.extend(data["records"])
            offset = data["next_offset"]
            if offset is not None:
                self.assertEqual(offset, len(actual))
                self.assertLessEqual(offset, len(rows))
        self.assertEqual(actual, rows)
        for extra in (("c1", "0", "101"), ("c1", "-1", "1"), ("../c1", "0", "1")):
            self.assertEqual(self.invoke("results", *extra).returncode, 2)
        results.write_bytes(results.read_bytes() + b'{"secret":"PRIVATE_SENTINEL"}\n')
        damaged = self.invoke("results", "c1", str(len(rows)), "1")
        self.assertEqual(damaged.returncode, 2)
        self.assertNotIn(sentinel, damaged.stdout + damaged.stderr)
        self.assertEqual(self.marker.read_text(), "1")

    def test_adopted_zombie_allows_complete_capture(self):
        self.first["argv"][-1] = ZOMBIE
        self.register()
        outcome = self.invoke()
        record = self.record()
        self.assertEqual(record["exit_code"], 0)
        self.assertTrue(record["group_empty"])
        self.assertEqual(record["status"], "exited")
        self.assertEqual(record["capture_status"], "complete")
        result = json.loads((self.folder / "c1.results.jsonl").read_bytes())
        self.assertEqual((result["level"], result["event"]), ("build", "pass"))
        self.assertTrue(self.later.exists())
        self.assertEqual(self.batch()["status"], "finished")
        self.assertEqual(outcome.returncode, 0, outcome)

    def test_adopted_zombie_does_not_hide_detached_writer(self):
        pid_file = self.work / "detached.pid"
        self.first["argv"][-1] = ZOMBIE + """
import signal
from pathlib import Path
reader, ready = os.pipe()
if not os.fork():
    os.setsid()
    os.close(1)
    os.close(2)
    signal.alarm(30)
    Path('detached.pid').write_text(str(os.getpid()))
    os.write(ready, b'!')
    signal.pause()
os.close(ready)
assert os.read(reader, 1) == b'!'
"""
        self.register()
        outcome = self.invoke()
        record = self.record()
        self.assertEqual(record["exit_code"], 0)
        self.assertEqual(record["status"], "residual")
        self.assertEqual(record["capture_status"], "incomplete")
        self.assertTrue(record["group_empty"])
        self.assertFalse(Path(f"/proc/{int(pid_file.read_text())}").exists())
        self.assertEqual(self.batch()["reason"], "residual")
        self.assertFalse(self.later.exists())
        self.assertEqual(outcome.returncode, 2, outcome)

    def test_timeout_signal_start_failure_and_writer_with_held_pipes(self):
        for i, (source, expected) in enumerate((
                (WAIT, "timed_out"), ("import os; os.kill(os.getpid(), 15)", "exited"),
                (None, "exited"), ("import os,time; time.sleep(3) if os.fork()==0 else None", "residual"))):
            with self.subTest(i=i):
                self.spec["batch_budget"] = 0.5 if not i else 4
                self.first["argv"] = PYTHON + ["-c", source] if source else [str(self.work / "not-installed")]
                self.register()
                self.assertEqual(self.invoke().returncode, 2)
                self.assertFalse(self.later.exists())
                record = self.record()
                self.assertEqual(record["status"], expected)
                self.assertTrue(record["group_empty"])
                self.assertEqual(record["deadline"], self.batch()["batch_hard_deadline"])
                self.assertEqual(self.batch()["status"], "stopped")
                self.assertLess(self.batch()["finished_at"] - self.batch()["started_at"], 2)
                self.folder.rename(self.folder.with_name(str(i)))

    def test_preclaim_slow_hash_does_not_block_revocation(self):
        hook = f"""
original = r.inputs
def pause(files, hash_content=False):
    result = original(files, hash_content)
    if hash_content:
        open({str(self.work / 'hashing')!r},'w').close()
        time.sleep(.4)
    return result
r.inputs = pause
"""
        proc = self.launch("exec(" + repr(hook) + ")")
        self.wait_for(proc, (self.work / "hashing").exists)
        root = os.open(self.data, os.O_DIRECTORY)
        try:
            fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.revoke()
        finally:
            os.close(root)
        self.assertNotEqual(proc.wait(timeout=5), 0)
        self.assertFalse(self.intent.exists())
        self.assertFalse(self.marker.exists())

    def test_new_dangling_tail_at_gate_blocks_release_and_automatic_proof(self):
        hook = """
original = r.Receipt.lock
@r.contextmanager
def inject(self):
    with original(self):
        yield
    if self.name == 'c1.json' and self.record and self.record['status'] == 'running':
        link = self.folder + '/c2.results.jsonl'
        if not os.path.lexists(link):
            os.symlink('missing', link)
r.Receipt.lock = inject
"""
        proc = self.launch("exec(" + repr(hook) + ")")
        self.assertNotEqual(proc.wait(timeout=6), 0)
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.later.exists())
        self.assertTrue(self.record()["group_empty"])
        self.assertTrue((self.folder / "c2.results.jsonl").is_symlink())
        self.assertEqual(self.batch()["members"][1]["status"], "pending")

    def test_history_page_rejects_rewritten_digest_chain(self):
        self.assertEqual(self.invoke().returncode, 0)
        inventory = {p.name: fingerprint(p) for p in self.folder.iterdir()}
        self.pending["exit"] = dict(inventory=inventory)
        self.state["history"]["r1"] = self.state["pending"].pop("r1")
        self.save()
        self.assertEqual(self.invoke("results", "c1", "0", "1").returncode, 0)
        result = self.folder / "c1.results.jsonl"
        result.write_text('{"command_id":"c1","seq":1,"event":"PRIVATE_SENTINEL"}\n')
        record = dict(self.record(), result_sha256=fingerprint(result))
        self.receipt.write_text(json.dumps(record, sort_keys=True))
        batch = self.batch()
        batch["members"][0]["receipt_sha256"] = fingerprint(self.receipt)
        self.intent.write_text(json.dumps(batch, sort_keys=True))
        page = self.invoke("results", "c1", "0", "1")
        self.assertEqual(page.returncode, 2)
        self.assertNotIn("PRIVATE_SENTINEL", page.stdout + page.stderr)

    def test_result_fsync_and_deadline_failures_preserve_exit_proof(self):
        for mode in ("fsync", "deadline"):
            with self.subTest(mode=mode):
                if self.folder.exists():
                    self.folder.rename(self.folder.with_name("prior-output"))
                hook = f"""
original = os.fsync
clock = time.monotonic
def fail(fd):
    if '/.c1.results.jsonl-' in os.readlink('/proc/self/fd/' + str(fd)):
        if {mode!r} == 'fsync':
            raise OSError(28, 'result disk full')
        r.time.monotonic = lambda: clock() + 5
    original(fd)
os.fsync = fail
"""
                proc = self.launch("exec(" + repr(hook) + ")")
                _, stderr = proc.communicate(timeout=6)
                self.assertEqual(self.batch()["status"], "stopped", (stderr.splitlines()[-1:], os.listdir(self.folder)))
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(self.batch()["reason"], "timed_out" if mode == "deadline" else "incomplete")
                self.assertEqual(self.batch()["members"][0]["receipt_sha256"], fingerprint(self.receipt))
                self.assertEqual(self.batch()["members"][1]["status"], "not_run")
                self.assertEqual(self.record()["capture_status"], "incomplete")
                self.assertIsNone(self.record()["result_sha256"])
                self.assertEqual(self.record()["exit_code"], 0)
                self.assertTrue(self.record()["group_empty"])
                self.assertEqual(set(self.folder.iterdir()), {self.intent, self.receipt})
                self.assertFalse(self.later.exists())
                self.folder.rename(self.folder.with_name(mode))

    def test_normal_reap_timeout_shares_one_stop_window_without_signalling(self):
        for reaped in (False, True):
            with self.subTest(reaped=reaped):
                if self.folder.exists():
                    self.folder.rename(self.folder.with_name("prior-reap"))
                hook = f"""
original = r.reap
publish = r.Output.publish
clock = time.monotonic
def reap(proc, until=None):
    def retry(proc, stop):
        assert stop == until + 55
        original(proc, stop)
    def finish(output, stop):
        assert stop == until + 60
        return publish(output, stop)
    r.reap = retry
    r.Output.publish = finish
    if {reaped!r}:
        original(proc, until)
    r.time.monotonic = lambda: clock() + 5
    raise r.subprocess.TimeoutExpired('test', 0)
def forbidden(*args):
    raise AssertionError('already exited; must not signal')
r.reap = reap
r.stop = os.killpg = forbidden
"""
                proc = self.launch("exec(" + repr(hook) + ")")
                _, stderr = proc.communicate(timeout=6)
                self.assertEqual(self.batch()["status"], "stopped", (stderr.splitlines()[-1:], os.listdir(self.folder)))
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(self.batch()["reason"], "timed_out")
                self.assertEqual(self.batch()["members"][1]["status"], "not_run")
                self.assertTrue(self.record()["group_empty"])
                self.assertEqual(self.record()["exit_code"], 0)
                self.assertEqual(self.record()["capture_status"], "incomplete")
                self.assertFalse(self.later.exists())
                self.folder.rename(self.folder.with_name(str(reaped)))

    def test_failed_result_cleanup_keeps_conflicting_evidence(self):
        for collision in ("temp", "published"):
            with self.subTest(collision=collision):
                hook = f"""
def replace(self, deadline):
    name = self.temp if {collision!r} == 'temp' else self.name
    if name == self.temp:
        os.rename(name, 'moved', src_dir_fd=self.batch.fd, dst_dir_fd=self.batch.fd)
    with open(self.batch.folder + '/' + name, 'xb') as conflicting:
        conflicting.write(b'unrelated')
    raise OSError('conflict')
r.Output.publish = replace
"""
                proc = self.launch("exec(" + repr(hook) + ")")
                self.assertNotEqual(proc.wait(timeout=6), 0)
                self.assertTrue(any(p.read_bytes() == b"unrelated" for p in self.folder.iterdir()))
                self.assertEqual(self.batch()["status"], "running")
                self.assertFalse(self.later.exists())
                self.folder.rename(self.folder.with_name(collision))

    def test_partial_tail_and_result_write_error_are_incomplete(self):
        for i, hook in enumerate(("", "from unittest.mock import Mock; r.Output.emit=Mock(side_effect=OSError(28,'disk full'))")):
            with self.subTest(hook=hook):
                self.first["argv"][-1] = "print('PRIVATE_SENTINEL',end='')" if not i else WRITE
                self.register()
                proc = self.launch(hook)
                stdout, stderr = proc.communicate(timeout=6)
                self.assertEqual(proc.returncode, 2)
                self.assertNotIn("PRIVATE_SENTINEL", stdout + stderr)
                self.assertTrue(self.record()["group_empty"])
                self.assertEqual(self.record()["capture_status"], "incomplete")
                self.assertFalse(self.later.exists())
                self.folder.rename(self.folder.with_name(str(i)))

    def test_detached_descendant_is_reaped_in_batch(self):
        self.addCleanup(cleanup_pid_file, self.work / "detached.pid")
        self.first["argv"][-1] = (
            "import subprocess,sys,time; "
            f"subprocess.Popen([sys.executable,'-I','-B','-c',{DETACHED!r}], start_new_session=True); "
            "time.sleep(60)")
        self.first["timeout"] = 2
        self.register()
        outcome = self.invoke()
        self.assertEqual(outcome.returncode, 2, outcome)
        self.assertNotIn("runner blocked", outcome.stderr)
        record = self.record()
        self.assertEqual(record["status"], "timed_out")
        self.assertTrue(record["group_empty"])
        self.assertEqual(self.batch()["status"], "stopped")
        pid = int((self.work / "detached.pid").read_text())
        self.assertFalse(Path(f"/proc/{pid}").exists())

    def test_capture_failure_does_not_block_reaping_or_leak_bytes(self):
        for n, limit in enumerate(("event_bytes", "output_bytes")):
            with self.subTest(limit=limit):
                self.first["capture"]["limits"].update(event_bytes=4096, output_bytes=2000000)
                self.first["capture"]["limits"][limit] = 8
                self.first["argv"][-1] = "print('PRIVATE_SENTINEL',flush=True)"
                if limit == "event_bytes":
                    self.first["argv"][-1] += "; import time; time.sleep(3)"
                self.register()
                outcome = self.invoke()
                self.assertEqual(outcome.returncode, 2)
                self.assertNotIn("PRIVATE_SENTINEL", outcome.stdout + outcome.stderr)
                self.assertFalse(self.later.exists())
                self.assertTrue(self.record()["group_empty"])
                self.assertEqual(self.record()["capture_status"], "incomplete")
                self.assertEqual(self.batch()["members"][0]["reason"], "incomplete")
                if limit == "event_bytes":
                    self.assertEqual(self.record()["status"], "revoked")
                    self.assertLess(self.record()["exit_code"], 0)
                self.assertLess(self.batch()["finished_at"] - self.batch()["started_at"], 2)
                self.folder.rename(self.folder.with_name(str(n)))


class OrdinaryBatchTest(BatchFixture):
    def setUp(self):
        super().setUp()
        spec = importlib.util.spec_from_file_location('runner', RUNNER)
        self.runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.runner)
        self.policy = self.runner.local_module('authority')
        self.home = self.work / 'private home'
        self.home.mkdir(mode=0o700)
        # Keep the complete local input set separate from control and evidence.
        self.work = self.work / 'flat fixture'
        self.work.mkdir(mode=0o700)
        self.marker = self.work / 'marker'
        self.source = self.source.rename(self.work / 'asset.opaque')
        self.state.update(workspace=str(self.work), workspace_identity=identity(self.work))
        self.first['cwd'] = str(self.work)
        self.plan.update(dirs={str(self.work): identity(self.work)}, files={str(self.source): fingerprint(self.source)})
        self.script = self.work / 'reviewed script.py'
        self.attempt, self.witness = [self.state_file.parent / name / 'r1.json'
                                      for name in ('attempts', 'witnesses')]
        for path in (self.attempt, self.witness):
            path.parent.mkdir(mode=0o700)
        self.state.update(schema=3, approval='ordinary', progress=dict(version=1, plan_sha256='approved'),
                          monitor_generation=1, monitor_candidate=None, monitor_hold=None,
                          authority=dict(mandatory={}, issues={}, inspected={}, reservations={}, diagnostics={}),
                          monitor=dict(ready=True, expires=time.monotonic() + 1710))
        for path in list(self.data.iterdir()):
            owner = dict(json.loads(path.read_text()), schema=3, workspace=str(self.work))
            if path.name.startswith('workspace-'):
                path = path.rename(self.data / f'workspace-{digest(str(self.work))}.json')
            path.write_text(json.dumps(owner))
        self.spec.update(version=3, commands=[self.first], checks=['one'])
        self.plan['checks'] = [self.check]
        self.pending.update(execution_task_id='work', ack_revision=8, purpose='formal', deadline_epoch=2,
                            alert_level=0, checks=['one'], window=dict(preflight=600, report=600,
                                                                      interaction=0, margin=30))
        self.first['argv'] = [self.runner.SYSTEM_PYTHON, '-I', '-B', str(self.script)]
        self.prepare("from pathlib import Path; Path('marker').open('a').write('1')")

    def prepare(self, script):
        self.script.write_text(script)
        self.plan['files'][str(self.script)] = fingerprint(self.script)
        for cmd in self.spec['commands']:
            cmd['exec_profile'] = self.runner.ordinary_profile(cmd['argv'], str(self.home))
        self.bind_commands()

    def bind_commands(self):
        self.plan['conditions'] = self.policy.ordinary_conditions(self.plan['checks'], self.spec['commands'])
        ledger = self.state['authority']
        ledger['mandatory']['U01:verify'] = self.policy.coverage(self.plan)
        ledger['scope'] = self.policy.scope(self.state)
        ledger['reservations'].clear()
        now = time.monotonic()
        self.policy.authorize(self.state, self.pending, 'r1', self.spec, now)
        self.policy.admit(self.state, self.pending, now, 'dispatch')
        self.pending.update(execution_time=now, deadline=now + 600, launch_deadline=now + 600)
        self.register()

    def test_minimal_environment_and_terminal_inventory(self):
        bait = self.work.parent / 'unapproved'
        bait.mkdir()
        (bait / 'bait').touch()
        self.prepare("import os,json; from pathlib import Path; "
                     "Path('bait-accessed').touch() if (Path.home() / 'bait').exists() else None; "
                     "Path('marker').write_text(json.dumps(dict(os.environ)))")
        env = dict(os.environ, HOME=str(bait), PATH=str(bait), HTTPS_PROXY='PRIVATE_SENTINEL',
                   SUDO_UID='12345', PYTHONSTARTUP='/unapproved', USER_TOKEN='PRIVATE_SENTINEL')
        result = subprocess.run(self.cli(), env=env, capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(json.loads(self.marker.read_text()), self.first['exec_profile']['env'])
        self.assertFalse((self.work / 'bait-accessed').exists())
        attempt, witness = [json.loads(path.read_text()) for path in (self.attempt, self.witness)]
        self.assertEqual(attempt['executor'], self.batch()['executor'])
        self.assertLessEqual(attempt['attempted_at'], self.batch()['started_at'])
        self.assertLessEqual(self.batch()['finished_at'], witness['observed_at'])
        self.assertEqual(witness['inventory'], {p.name: fingerprint(p) for p in self.folder.iterdir()})
        self.assertEqual(witness['batch_sha256'], self.batch_hash)
        self.assertEqual((self.batch()['version'], self.record()['version']), (2, 2))
        for path in (self.witness, self.attempt):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn('PRIVATE_SENTINEL', path.read_text())
        self.state['monitor_hold'] = {'boundary': None}
        self.state['authority']['reservations'].clear()
        self.script.unlink()
        self.save()
        self.assertEqual(self.invoke('results', 'c1', '0', '1').returncode, 0)
        self.assertEqual(self.invoke().returncode, 2)

    def test_entry_rejects_mixed_versions_or_missing_round(self):
        for obj, key, value in [(self.state, 'schema', 2), (self.spec, 'version', 2),
                                (self.pending, 'ack_revision', True), (self.pending, 'execution_task_id', None),
                                (self.pending, 'acked', False), (self.pending, 'deadline', time.monotonic()),
                                (self.state, 'monitor_hold', {'boundary': None}),
                                (self.state, 'monitor_candidate', {'generation': 2}),
                                (self.state['monitor'], 'expires', time.monotonic() + 240),
                                (self.spec['grant'], 'launcher', 'broker')]:
            with self.subTest(key=key):
                original, obj[key] = obj[key], value
                self.register()
                self.assertEqual(self.invoke().returncode, 2)
                self.assertFalse(self.attempt.exists() or self.marker.exists())
                obj[key] = original
        self.spec['privilege'] = {'mode': 'root'}
        self.register()
        self.assertEqual(self.invoke().returncode, 2)
        self.assertFalse(self.attempt.exists() or self.marker.exists())

    def config_entry(self, listed):
        config = self.work / 'settings.ini'
        config.write_text('reviewed')
        if listed:
            self.plan['files'][str(config)] = fingerprint(config)
        self.prepare("from pathlib import Path; Path('marker').write_text(Path('settings.ini').read_text())")
        return config

    def test_path_arguments_are_limited_to_the_reviewed_directory(self):
        outside = self.work.parent / 'external.ini'
        outside.write_text('original')
        base = self.first['argv']
        for extra in ([str(outside)], ['../external.ini'], ['--config=' + str(outside)], ['@external.ini'],
                      [str(self.work) + '/./asset.opaque'], ['a', 'b', 'c'], ['a', str(self.source)],
                      ['x' * 17], ['--config', 'init']):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.runner.ordinary_profile([*base, *extra], str(self.home))
        self.assertFalse(self.marker.exists() or self.attempt.exists())

    def test_external_config_rejected_even_with_matching_legacy_argument_digest(self):
        outside = self.work.parent / 'external.ini'
        outside.write_text('original')
        self.prepare("import sys; from pathlib import Path; Path('marker').write_text(Path(sys.argv[1]).read_text())")
        # Simulate a previously accepted unchecked argument, not a stale batch hash.
        self.first['argv'].append(str(outside))
        self.first['exec_profile']['argv_sha256'] = digest(self.first['argv'])
        self.bind_commands()
        outside.write_text('changed after ACK')
        self.assertEqual(self.invoke().returncode, 2)
        self.assertTrue(self.attempt.exists())
        self.assertFalse(self.marker.exists() or self.intent.exists())

    def test_plan_bound_absolute_argument_can_run(self):
        self.first['argv'].append(str(self.source))
        self.prepare("import sys; from pathlib import Path; Path('marker').write_bytes(Path(sys.argv[1]).read_bytes())")
        self.assertEqual(self.invoke().returncode, 0)
        self.assertEqual(self.marker.read_bytes(), b'version 1')
        self.assertTrue(self.witness.exists())

    def test_complete_local_inventory_allows_business_output_and_witness(self):
        self.config_entry(True)
        self.runner.validate_profile(self.first, self.plan['files'])
        self.assertEqual(self.invoke().returncode, 0)
        self.assertEqual(self.marker.read_text(), 'reviewed')
        self.assertEqual(self.batch()['status'], 'finished')
        self.assertTrue(self.witness.is_file())

    def test_unlisted_configuration_is_not_an_implicit_input(self):
        with mock.patch.object(self.runner, 'regular', wraps=self.runner.regular) as reads:
            self.config_entry(False)
            with self.assertRaises(ValueError):
                self.runner.validate_profile(self.first, self.plan['files'])
            self.assertNotIn('settings.ini', [call.args[1] for call in reads.call_args_list])
        self.assertEqual(self.invoke().returncode, 2)
        self.assertTrue(self.attempt.exists())
        self.assertFalse(self.marker.exists() or self.intent.exists())

    def test_unlisted_config_drift_after_ack_never_launches(self):
        config = self.config_entry(False)
        config.write_text('not reviewed')
        self.assertEqual(self.invoke().returncode, 2)
        self.assertFalse(self.marker.exists() or self.intent.exists())

    def test_only_listed_config_changes_after_ack_never_launches(self):
        config = self.config_entry(True)
        config.write_text('modified')
        self.assertEqual(self.invoke().returncode, 2)
        self.assertFalse(self.marker.exists() or self.intent.exists())

    def test_missing_replaced_or_aliased_local_entry_is_refused(self):
        config = self.config_entry(True)
        config.unlink()
        with self.assertRaises(ValueError):
            self.runner.validate_profile(self.first, self.plan['files'])
        config.write_text('reviewed')
        with self.assertRaises(ValueError):
            self.runner.validate_profile(self.first, self.plan['files'])
        config.unlink()
        config.symlink_to(self.source)
        with self.assertRaises(ValueError):
            self.runner.validate_profile(self.first)
        config.unlink()
        config.mkdir()
        self.assertEqual(self.invoke().returncode, 2)
        self.assertFalse(self.marker.exists() or self.intent.exists())

    def append_members(self, target):
        self.first['argv'].append('init')
        for name in ('a', 'b'):
            argv = self.first['argv'][:-1] + [name]
            self.spec['commands'].append(dict(self.first, id=name, argv=argv, requires=['c1']))
            self.spec['checks'].append(name)
            self.plan['checks'].append(dict(self.check, id=name, command=name))
        self.pending['checks'] = self.spec['checks']
        self.spec.update(batch_budget=15, host_timeout=80)
        self.prepare(f"import sys\nwith open({target!r}, 'a') as stream: stream.write(sys.argv[1])\n")

    def test_intermediate_output_cannot_become_an_unreviewed_input(self):
        self.append_members('counter')
        self.assertEqual(self.invoke().returncode, 2)
        self.assertEqual((self.work / 'counter').read_text(), 'init')
        self.assertEqual([m['status'] for m in self.batch()['members']], ['exited', 'not_run', 'not_run'])

    def test_separate_output_allows_three_members_in_order(self):
        self.append_members('../counter')
        self.assertEqual(self.invoke().returncode, 0)
        self.assertEqual((self.work.parent / 'counter').read_text(), 'initab')
        self.assertTrue(self.witness.exists())

    def test_new_local_input_at_worker_barrier_blocks_release(self):
        hook = f'''
original = r.await_worker
def inject(*args):
    original(*args)
    r.Path({str(self.work / 'ambient.ini')!r}).write_text('late')
r.await_worker = inject
'''
        proc = self.launch('exec(' + repr(hook) + ')')
        self.assertEqual(proc.wait(timeout=6), 2)
        self.assertFalse(self.marker.exists())
        self.assertTrue(self.record()['group_empty'])

    def test_drift_after_ack_consumes_attempt_before_rejection(self):
        self.source.write_bytes(b'changed')
        self.assertEqual(self.invoke('reject-batch').returncode, 2)
        self.assertEqual(json.loads(self.attempt.read_text())['action'], 'reject-batch')
        self.source.write_bytes(b'version 1')
        self.assertEqual(self.invoke().returncode, 2)
        self.assertFalse(self.intent.exists() or self.marker.exists() or self.witness.exists())

    def test_competing_actions_consume_one_attempt(self):
        procs = [subprocess.Popen(self.cli(action), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                 for action in ('run-batch', 'reject-batch')]
        for proc in procs:
            self.addCleanup(proc.communicate, timeout=8)
        run, reject = [p.wait(timeout=8) for p in procs]
        self.assertCountEqual([run, reject], [0, 2])
        self.assertEqual(self.marker.exists(), run == 0)
        self.assertEqual(json.loads(self.attempt.read_text())['executor']['pid'], procs[int(run != 0)].pid)
        self.assertEqual(json.loads(self.witness.read_text())['inventory']['.batch.json'], fingerprint(self.intent))
        self.assertEqual(self.invoke().returncode, 2)
        if not run:
            self.assertEqual(self.marker.read_text(), '1')

    def test_injected_worker_environment_keeps_gate_closed(self):
        inject = '''
original = r.subprocess.Popen
def replaced(*args, **kwargs):
    kwargs['env']['HOME'] = '/unapproved'
    return original(*args, **kwargs)
r.subprocess.Popen = replaced
'''
        proc = self.launch('exec(' + repr(inject) + ')')
        self.assertEqual(proc.wait(timeout=6), 2)
        self.assertTrue(self.record()['group_empty'])
        self.assertFalse(self.marker.exists())

    def test_script_replaced_at_gate_never_runs(self):
        hook = f'''
original = r.await_worker
def replace(*args):
    original(*args)
    script = r.Path({str(self.script)!r})
    script.rename(script.with_suffix('.old'))
    script.write_text({WRITE!r})
r.await_worker = replace
'''
        proc = self.launch('exec(' + repr(hook) + ')')
        self.assertEqual(proc.wait(timeout=6), 2)
        self.assertTrue(self.record()['group_empty'])
        self.assertFalse(self.marker.exists())

    def test_hold_stops_running_member_without_witness(self):
        self.prepare(WAIT)
        proc = self.launch()
        self.wait_for(proc, self.marker.exists)
        self.state.update(monitor_hold={'boundary': None}, revision=10)
        self.save()
        self.assertEqual(proc.wait(timeout=6), 2)
        self.assertEqual(self.record()['status'], 'revoked')
        self.assertTrue(self.record()['group_empty'])
        self.assertFalse(self.witness.exists())

    def test_cancel_after_input_drift_uses_original_executor(self):
        self.prepare(WAIT)
        proc = self.launch()
        self.wait_for(proc, self.marker.exists)
        folder = os.open(self.folder, os.O_DIRECTORY)
        try:
            fcntl.flock(folder, fcntl.LOCK_EX)
            proc.send_signal(signal.SIGSTOP)
        finally:
            os.close(folder)
        try:
            self.script.unlink()
            self.state['authority']['reservations'].clear()
            self.revoke()
            self.assertEqual(self.invoke('cancel-batch').returncode, 0)
            self.assertTrue(self.batch()['cancel_requested'])
        finally:
            proc.send_signal(signal.SIGCONT)
        self.assertEqual(proc.wait(timeout=6), 2)
        self.assertTrue(self.record()['group_empty'])
        self.assertEqual(self.record()['status'], 'cancelled')
        self.assertFalse(self.witness.exists())

    def test_monitor_expires_between_terminal_sync_and_witness(self):
        inject = '''
previous = r.Batch.witness
def expire(batch):
    assert batch.record['status'] == 'finished'
    r.time.monotonic = lambda: batch.state['monitor']['expires']
    previous(batch)
r.Batch.witness = expire
'''
        proc = self.launch('exec(' + repr(inject) + ')')
        self.assertNotEqual(proc.wait(timeout=6), 0)
        self.assertEqual(self.batch()['status'], 'finished')
        self.assertFalse(self.witness.exists())
        self.assertEqual(self.invoke().returncode, 2)
        self.assertEqual(self.marker.read_text(), '1')

    def test_revocation_during_preflight_does_not_erase_attempt(self):
        paused = self.work.parent / 'paused'
        hook = f'''
original = r.validate_commands
def pause(*args):
    r.Path({str(paused)!r}).touch()
    time.sleep(.5)
    return original(*args)
r.validate_commands = pause
'''
        proc = self.launch('exec(' + repr(hook) + ')')
        self.wait_for(proc, paused.exists)
        self.assertTrue(self.attempt.exists())
        root = os.open(self.data, os.O_DIRECTORY)
        try:
            fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.revoke()
        finally:
            os.close(root)
        self.assertNotEqual(proc.wait(timeout=6), 0)
        self.assertFalse(self.intent.exists() or self.marker.exists() or self.witness.exists())
        self.assertTrue(self.attempt.exists())

    def test_failed_rejection_does_not_allow_second_action(self):
        inject = "from unittest.mock import Mock; r.Batch.save=Mock(side_effect=OSError('no space'))"
        proc = self.launch(inject, 'reject-batch')
        self.assertNotEqual(proc.wait(timeout=6), 0)
        self.assertEqual(json.loads(self.attempt.read_text())['action'], 'reject-batch')
        self.assertFalse(self.intent.exists() or self.witness.exists())
        self.assertEqual(self.invoke().returncode, 2)
        self.assertFalse(self.marker.exists())

    def test_revoke_before_attempt(self):
        self.revoke()
        self.assertEqual(self.invoke().returncode, 2)
        self.assertEqual(self.invoke('reject-batch').returncode, 2)
        self.assertFalse(self.attempt.exists() or self.marker.exists() or self.intent.exists())

    def test_reject_path_and_interpreter_substitution(self):
        alias = self.work / 'alias.py'
        alias.symlink_to(self.script)
        argv = self.first['argv']
        for invalid in (['python3', *argv[1:]], ['/usr/bin/sh', str(self.script)],
                        [argv[0], '-c', WRITE], [*argv[:3], str(alias)], [str(self.script)]):
            with self.subTest(invalid=invalid), self.assertRaises((OSError, ValueError)):
                self.runner.ordinary_profile(invalid, str(self.home))
        self.first['exec_profile']['env']['HTTP_PROXY'] = 'unregistered'
        with self.assertRaises(ValueError):
            self.runner.validate_profile(self.first)


if __name__ == "__main__":
    unittest.main()
