"""Run one registered foreground command in a private Linux session."""

import argparse
import ctypes
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import subprocess
import sys
import time
from contextlib import contextmanager, nullcontext


ROLE = "maixdev:teamdev-test-runner"
BOOT = Path("/proc/sys/kernel/random/boot_id")
POLL = 0.1
STOP_LIMIT = 55
INTERRUPTED = False

# The pipe closes without a release byte on registration failure or parent death.
# Only this constant is Python code. Command arguments never become source text.
GATE = """
import os, sys, time
os.close(int(sys.argv[2]))
if os.read(int(sys.argv[1]), 1) != b'!' or time.monotonic() >= float(sys.argv[3]):
    sys.exit(125)
os.close(int(sys.argv[1]))
try:
    os.execvp(sys.argv[4], sys.argv[4:])
except OSError:
    sys.exit(126)
"""


def require(ok, message):
    if not ok:
        raise ValueError(message)


def interrupt(*_):
    global INTERRUPTED
    INTERRUPTED = True


@contextmanager
def directory(path, create=False):
    require(isinstance(path, str) and path.startswith("/") and not path.startswith("//")
            and os.path.normpath(path) == path, "expected a canonical absolute directory")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        parts = Path(path).parts[1:]
        for index, part in enumerate(parts):
            if create and index >= len(parts) - 2:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def unique(items):
    result = dict(items)
    require(len(result) == len(items), "duplicate JSON key")
    return result


def read_json(parent, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "unsafe record")
        obj = json.load(stream, object_pairs_hook=unique)
        require(isinstance(obj, dict), "invalid record")
        return obj


def encode(record):
    return json.dumps(record, sort_keys=True, allow_nan=False).encode()


def authorized(args):
    with directory(args.task + "/.runtime") as runtime:
        state = read_json(runtime, "state.json")
    checksum = state.pop("checksum")
    require(state["schema"] == 1 and hashlib.sha256(encode(state)).hexdigest() == checksum
            and state["task_dir"] == args.task and state["boot_id"] == args.boot_id
            and state["updated"] <= time.monotonic(), "invalid task state")
    for key, path in (("task", args.task), ("workspace", state["workspace"]), ("data", state["data_root"])):
        with directory(path) as fd:
            info = os.fstat(fd)
            require([info.st_dev, info.st_ino] == state[key + "_identity"], "directory identity changed")
    pending = state["pending"][args.request]
    require(pending["role"] == ROLE and pending["acked"] is True and not pending.get("frozen")
            and pending["mode"] == "work" and pending["agent_id"] == state["roles"][ROLE]
            and pending["phase"] == state["phase"] in ("baseline", "red", "verify", "final")
            and type(pending["generation"]) is int
            and pending["generation"] == args.generation == state["generations"][ROLE],
            "request is not authorized")
    owner = (state["data_root"], state["task_id"], state["session_id"], pending["agent_id"])
    require(owner == getattr(args, "owner", owner), "request owner changed")
    args.owner = owner
    command = pending["command"]
    argv, timeout = command["argv"], command["timeout"]
    cwd = Path(command["cwd"])
    require(command["id"] == args.command and Path(state["workspace"]) in (cwd, *cwd.parents)
            and isinstance(argv, list) and argv and argv[0]
            and all(isinstance(arg, str) and "\0" not in arg for arg in argv)
            and type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0,
            "invalid command")
    return command


def identity(pid):
    require(type(pid) is int and pid > 0, "invalid process identity")
    # The comm field may itself contain spaces, newlines and right parentheses.
    fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()
    return dict(pid=pid, ppid=int(fields[1]), pgid=int(fields[2]), sid=int(fields[3]),
                start_ticks=int(fields[19]))


class Receipt:
    def __init__(self, args, fd):
        self.folder = args.task + "/verification/" + args.request
        self.fd = fd
        self.name = args.command + ".json"
        self.key = dict(version=1, task=args.task, request_id=args.request,
                        generation=args.generation, command_id=args.command, boot_id=args.boot_id)
        self.record = None

    @contextmanager
    def lock(self):
        # Lock the directory, not the receipt inode replaced on each transition.
        until = time.monotonic() + 1
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                require(time.monotonic() < until, "receipt lock unavailable")
                time.sleep(0.01)
        try:
            with directory(self.folder) as current:
                require(os.path.sameopenfile(self.fd, current), "receipt directory changed")
            yield
        finally:
            fcntl.flock(self.fd, fcntl.LOCK_UN)

    def save(self, **changes):
        initial = self.record is None
        if not initial:
            self.refresh()
        record = dict(self.record or self.key, **changes)
        temp = ".runner-" + secrets.token_hex(16)
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=self.fd)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(encode(record))
                stream.flush()
                os.fsync(fd)
            if initial:
                # Publishing by link fails even for a dangling pre-existing symlink.
                os.link(temp, self.name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
            else:
                os.replace(temp, self.name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
                temp = None
        finally:
            if temp is not None:
                os.unlink(temp, dir_fd=self.fd)
        os.fsync(self.fd)
        self.record = record

    def refresh(self):
        actual = read_json(self.fd, self.name)
        expected = self.record.copy()
        if actual.get("cancel_requested") is True:
            expected["cancel_requested"] = True
        require(encode(actual) == encode(expected), "receipt changed")
        self.record = actual

    def cancel(self):
        with self.lock():
            self.record = read_json(self.fd, self.name)
            require(all(self.record[k] == v for k, v in self.key.items())
                    and self.record["status"] in ("starting", "running"), "not an active command")
            executor = self.record["executor"]
            require(executor == identity(executor["pid"]), "executor identity changed")
            self.save(cancel_requested=True)


def still_authorized(args, command, cwd):
    try:
        if encode(command) != encode(authorized(args)):
            return False
        with directory(command["cwd"]) as current:
            return os.path.sameopenfile(cwd, current)
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return False


def finished(pid):
    # Do not reap the session leader until after the last possible group signal.
    return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def adopted(pid):
    children = Path("/proc/thread-self/children").read_text().split()
    return [int(child) for child in children if int(child) != pid]


def stop(receipt, pid):
    # Only the original supervisor may signal its still-pinned, private session.
    with receipt.lock():
        receipt.refresh()
        record = receipt.record
        child = identity(pid)
        require(record["boot_id"] == BOOT.read_text().strip()
                and record["executor"] == identity(os.getpid()) and record["child"] == child
                and child["ppid"] == os.getpid() and child["pgid"] == child["sid"] == pid,
                "unconfirmed group ownership")
        exited = finished(pid)
        others = adopted(pid)
        for other in others:
            member = identity(other)
            require(member["pgid"] == member["sid"] == pid, "detached descendant")
        if not exited or others:
            os.killpg(pid, signal.SIGKILL)


def reap(proc):
    until = time.monotonic() + STOP_LIMIT
    proc.wait(timeout=STOP_LIMIT)
    # As subreaper we inherit even orphaned grandchildren. ECHILD proves there
    # are no remaining descendants without probing a possibly recycled PGID.
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        require(time.monotonic() < until, "unconfirmed descendant exit")
        if not pid:
            time.sleep(POLL)


def lock_before_release(root, deadline):
    # A concurrent state update may briefly hold the exclusive lock.
    until = min(deadline, time.monotonic() + 0.5)
    while time.monotonic() < until:
        try:
            fcntl.flock(root, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            time.sleep(max(0, min(0.01, until - time.monotonic())))
    return False


def supervise(args, receipt, command, cwd, proc, release):
    with receipt.lock():
        child = identity(proc.pid)
        require(child["pgid"] == child["sid"] == proc.pid and child["ppid"] == os.getpid(),
                "missing private session")
        receipt.save(status="running", child=child)
    released = False
    while True:
        # Serialize the last authorization check and gate release with freeze.
        with receipt.lock(), (nullcontext() if released else directory(args.owner[0])) as root:
            if root is not None and not lock_before_release(root, receipt.record["deadline"]):
                reason = "revoked"
                break
            receipt.refresh()
            if INTERRUPTED or receipt.record["cancel_requested"]:
                reason = "cancelled"
                break
            if not still_authorized(args, command, cwd):
                reason = "revoked"
                break
            remaining = receipt.record["deadline"] - time.monotonic()
            if remaining <= 0:
                reason = "timed_out"
                break
            if finished(proc.pid):
                reason = "residual" if adopted(proc.pid) else "exited"
                break
            if not released:
                release.write(b"!")
                released = True
        time.sleep(min(POLL, remaining))
    if not released:
        # EOF makes the waiting child exit without executing the command.
        release.close()
    elif reason != "exited":
        stop(receipt, proc.pid)
    reap(proc)
    with receipt.lock():
        receipt.refresh()
        if receipt.record["cancel_requested"] and reason == "exited":
            reason = "cancelled"
        receipt.save(status=reason, exit_code=proc.returncode, group_empty=True,
                     finished_at=time.monotonic())
    return reason == "exited" and proc.returncode == 0


def run(args, receipt, command, cwd):
    # Linux PR_SET_CHILD_SUBREAPER keeps an exited leader's writers observable.
    require(ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) == 0, "cannot supervise descendants")
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, interrupt)
    with receipt.lock():
        receipt.save(status="starting", executor=identity(os.getpid()), cancel_requested=False,
                     command_sha256=hashlib.sha256(encode(command)).hexdigest(),
                     deadline=time.monotonic() + command["timeout"])
    gate, release = os.pipe()
    try:
        proc = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", GATE, str(gate), str(cwd),
             str(receipt.record["deadline"]), *command["argv"]],
            cwd=f"/proc/self/fd/{cwd}", pass_fds=(gate, cwd),
            stdin=subprocess.DEVNULL, start_new_session=True,
        )
    finally:
        os.close(gate)
    try:
        with os.fdopen(release, "wb", buffering=0) as pipe:
            return supervise(args, receipt, command, cwd, proc, pipe)
    finally:
        if proc.returncode is None:
            # A missing or damaged receipt must never turn into a blind kill.
            proc.wait(timeout=1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("run", "cancel"))
    parser.add_argument("task")
    parser.add_argument("request")
    parser.add_argument("generation", type=int)
    parser.add_argument("command")
    args = parser.parse_args()
    require(args.generation > 0 and all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value)
                                        for value in (args.request, args.command)), "invalid identifier")
    args.boot_id = BOOT.read_text().strip()
    require(args.boot_id, "missing boot identity")
    if args.action == "cancel":
        with directory(args.task + "/verification/" + args.request) as folder:
            Receipt(args, folder).cancel()
        print("cancellation requested; exit not confirmed")
        return 0
    command = authorized(args)
    with directory(command["cwd"]) as cwd, directory(args.task + "/verification/" + args.request, True) as folder:
        receipt = Receipt(args, folder)
        success = run(args, receipt, command, cwd)
        print(json.dumps(receipt.record))
        return 0 if success else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError,
            RecursionError, OverflowError, subprocess.SubprocessError) as error:
        print(f"runner blocked ({type(error).__name__}); reconcile command and receipt", file=sys.stderr)
        sys.exit(2)
