"""Supervise registered foreground commands in private Linux sessions."""

import argparse
import ctypes
import fcntl
import hashlib
import importlib.util
import select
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
from contextlib import ExitStack, contextmanager, nullcontext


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
error_fd = int(sys.argv[4])
if error_fd >= 0:
    os.set_inheritable(error_fd, False)
try:
    os.execvp(sys.argv[5], sys.argv[5:])
except OSError:
    if error_fd >= 0:
        os.write(error_fd, b'!')
    sys.exit(126)
"""


# The v3 worker attests what Popen actually supplied. Never send environment
# values, user arguments or a command string back over the readiness channel.
ORDINARY_GATE = """
import ctypes, hashlib, json, os, sys, time
if ctypes.CDLL(None).prctl(38, 1, 0, 0, 0) != 0:
    sys.exit(125)
gate, error, ready, program = map(int, sys.argv[1:5])
deadline = float(sys.argv[5])
os.set_inheritable(error, False)
os.set_inheritable(program, False)
cwd = os.stat('.')
tool = os.fstat(program)
launcher = os.stat('/proc/self/exe')
actual = [os.getcwd(), cwd.st_dev, cwd.st_ino, os.getuid(), os.geteuid(), os.getgid(), os.getegid(),
          sorted(os.getgroups()), dict(os.environ), launcher.st_dev, launcher.st_ino, tool.st_dev, tool.st_ino,
          sys.argv[6:]]
os.write(ready, hashlib.sha256(json.dumps(actual, sort_keys=True).encode()).digest())
os.close(ready)
if os.read(gate, 1) != b'!' or time.monotonic() >= deadline:
    os.write(error, b'!')
    sys.exit(125)
os.close(gate)
try:
    os.execve(program, sys.argv[6:], dict(os.environ))
except OSError:
    os.write(error, b'!')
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


def marker(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns)


def evidence_metadata(info, privilege, mode):
    require(stat.S_IMODE(info.st_mode) == mode, "unsafe evidence permissions")
    if privilege:
        require((info.st_uid, info.st_gid) == (privilege["uid"], privilege["gid"]), "wrong evidence owner")


@contextmanager
def regular(parent, name, private=False, privilege=None):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "unsafe record")
        if private:
            evidence_metadata(info, privilege, 0o600)
        yield stream
        if private:
            require(marker(info) == at(parent, name), "record replaced during read")


def at(parent, name):
    return marker(os.stat(name, dir_fd=parent, follow_symlinks=False))


def read_json(parent, name, private=False, privilege=None):
    with regular(parent, name, private, privilege) as stream:
        raw = stream.read()
        obj = json.loads(raw, object_pairs_hook=unique)
        require(isinstance(obj, dict), "invalid record")
        if private:
            require(raw == encode(obj), "noncanonical receipt")
        return obj


def encode(record):
    return json.dumps(record, sort_keys=True, allow_nan=False).encode()


def legacy(state):
    return (type(state['schema']) is int and state['schema'] == 1
            and not {'authority', 'monitor_hold', 'monitor_candidate', 'progress'}.intersection(state))


def authorized(args):
    with directory(args.task + "/.runtime") as runtime:
        state = read_json(runtime, "state.json")
    checksum = state.pop("checksum")
    require(legacy(state) and hashlib.sha256(encode(state)).hexdigest() == checksum
            and state["task_dir"] == args.task and state["boot_id"] == args.boot_id
            and state["updated"] <= time.monotonic(), "invalid task state")
    for key, path in (("task", args.task), ("workspace", state["workspace"]), ("data", state["data_root"])):
        with directory(path) as fd:
            info = os.fstat(fd)
            require([info.st_dev, info.st_ino] == state[key + "_identity"], "directory identity changed")
    pending = state["pending"][args.request]
    require(not {"batch", "stopped_batch", "batch_sha256", "interaction"}.intersection(pending)
            and pending["role"] == ROLE and pending["acked"] is True and not pending.get("frozen")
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
    require('exec_profile' not in command and command["id"] == args.command
            and Path(state["workspace"]) in (cwd, *cwd.parents)
            and isinstance(argv, list) and argv and argv[0]
            and all(isinstance(arg, str) and "\0" not in arg for arg in argv)
            and type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0,
            "invalid command")
    return command


def proc_fields(pid):
    # The comm field may itself contain spaces, newlines and right parentheses.
    return Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()


def identity(pid):
    require(type(pid) is int and pid > 0, "invalid process identity")
    fields = proc_fields(pid)
    return dict(pid=pid, ppid=int(fields[1]), pgid=int(fields[2]), sid=int(fields[3]),
                start_ticks=int(fields[19]))


def scan_identity(pid):
    fields = proc_fields(pid)
    return dict(pid=pid, ppid=int(fields[1]), pgid=int(fields[2]), sid=int(fields[3]),
                start_ticks=int(fields[19]), state=fields[0])


def prepare_evidence(parent, name, fd, privilege):
    # This descriptor must still pin our unique O_EXCL temporary file. Never
    # transfer ownership by path or change an existing receipt in place.
    info = os.fstat(fd)
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
            and marker(info) == at(parent, name), "temporary evidence changed")
    evidence_metadata(info, None, 0o600)
    if os.geteuid() == 0:
        os.fchown(fd, privilege["uid"], privilege["gid"])
    evidence_metadata(os.fstat(fd), privilege, 0o600)


def published_evidence(parent, name, stream, privilege, checksum, deadline=math.inf):
    # A link or rename changes ctime. Take a fresh marker from the original
    # descriptor, not from a possibly substituted destination.
    fd = stream.fileno()
    info = os.fstat(fd)
    evidence_metadata(info, privilege, 0o600)
    require(info.st_nlink == 1 and marker(info) == at(parent, name), "published evidence replaced")
    stream.seek(0)
    actual = hashlib.sha256()
    for data in iter(lambda: stream.read(131072), b""):
        require(time.monotonic() < deadline, "evidence verification timed out")
        actual.update(data)
    require(actual.digest() == checksum and marker(info) == marker(os.fstat(fd)) == at(parent, name),
            "published evidence changed")
    return marker(info)


class Receipt:
    def __init__(self, args, fd, privilege=None):
        self.privilege = privilege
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
            self.check_folder()
            yield
        finally:
            fcntl.flock(self.fd, fcntl.LOCK_UN)

    def check_folder(self):
        with directory(self.folder) as current:
            require(os.path.sameopenfile(self.fd, current), "receipt directory changed")
            if self.privilege:
                evidence_metadata(os.fstat(current), self.privilege, 0o700)
                with directory(self.key["task"]) as task:
                    require(os.fstat(task).st_uid == self.privilege["uid"], "task owner changed")

    def save(self, **changes):
        initial = self.record is None
        if not initial:
            self.refresh()
        record = dict(self.record or self.key, **changes)
        temp = ".runner-" + secrets.token_hex(16)
        fd = os.open(temp, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=self.fd)
        with os.fdopen(fd, "w+b") as stream:
            try:
                raw = encode(record)
                stream.write(raw)
                stream.flush()
                if self.privilege:
                    prepare_evidence(self.fd, temp, fd, self.privilege)
                os.fsync(fd)
                if self.privilege:
                    self.check_folder()
                    require(marker(os.fstat(fd)) == at(self.fd, temp), "temporary receipt replaced")
                    require(initial or self.stamp == at(self.fd, self.name), "receipt changed before publication")
                if initial:
                    # Publishing by link fails even for a dangling pre-existing symlink.
                    os.link(temp, self.name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
                else:
                    os.replace(temp, self.name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
                    temp = None
            finally:
                if temp is not None and marker(os.fstat(fd)) == at(self.fd, temp):
                    os.unlink(temp, dir_fd=self.fd)
            os.fsync(self.fd)
            if self.privilege:
                self.stamp = published_evidence(self.fd, self.name, stream, self.privilege, hashlib.sha256(raw).digest())
                self.check_folder()
            elif self.key["version"] == 2:
                self.stamp = at(self.fd, self.name)
        self.record = record

    def refresh(self):
        private = self.key["version"] == 2
        actual = read_json(self.fd, self.name, private, self.privilege)
        expected = self.record.copy()
        if actual.get("cancel_requested") is True and (not private or self.name == ".batch.json"):
            expected["cancel_requested"] = True
        require(encode(actual) == encode(expected), "receipt changed")
        if private:
            stamp = at(self.fd, self.name)
            require(stamp == self.stamp or actual != self.record, "receipt identity changed")
            self.stamp = stamp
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


def exit_status(pid, until):
    # Keep the leader pinned for stop() and reap only exited adoptees.
    children = adopted(pid)
    if not children:
        return "exited"
    for child in children:
        if INTERRUPTED or time.monotonic() >= until:
            return None
        reaped, status = os.waitpid(child, os.WNOHANG)
        if not reaped or not (os.WIFEXITED(status) or os.WIFSIGNALED(status)):
            return "residual"
    # More orphans may have arrived. Retry through the supervision checks.
    return None


def process_table():
    table = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return table
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            info = scan_identity(int(entry))
        except (OSError, ValueError):
            continue
        table[info["pid"]] = info
    return table


def descendants(roots, table):
    children = {}
    for info in table.values():
        children.setdefault(info["ppid"], []).append(info)
    found = {}
    stack = list(dict.fromkeys(roots))
    while stack:
        pid = stack.pop()
        if pid in found:
            continue
        info = table.get(pid)
        if info is not None:
            found[pid] = info
        for child in children.get(pid, ()):
            if child["pid"] not in found:
                stack.append(child["pid"])
    return found


def signal_verified(info, pidfd_only=False):
    pid = int(info["pid"])
    try:
        current = identity(pid)
    except (FileNotFoundError, ProcessLookupError):
        return
    if current["start_ticks"] != info["start_ticks"]:
        return
    fd = None
    try:
        if hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"):
            try:
                fd = os.pidfd_open(pid)
            except (FileNotFoundError, ProcessLookupError):
                return
            current = identity(pid)
            if current["start_ticks"] != info["start_ticks"] or (
                    pidfd_only and any(current[k] != info[k] for k in ("ppid", "pgid", "sid"))):
                return
            signal.pidfd_send_signal(fd, signal.SIGKILL)
        else:
            require(not pidfd_only, "pidfd support required")
            os.kill(pid, signal.SIGKILL)
    except (FileNotFoundError, ProcessLookupError):
        pass
    finally:
        if fd is not None:
            os.close(fd)


def terminate(pid, until=None, pidfd_only=False):
    # Reap the whole descendant tree, including children that created a new
    # process group or session. The executor is a subreaper, so orphaned
    # descendants remain visible as direct children until reaped.
    if until is None:
        until = time.monotonic() + STOP_LIMIT
    dead = (b"Z", b"X", b"x")
    while True:
        table = process_table()
        roots = [pid, *adopted(pid)]
        if pidfd_only:
            roots = [root for root in roots if root in table and table[root]["ppid"] == os.getpid()]
        members = descendants(roots, table)
        live = [info for info in members.values() if info["state"] not in dead]
        leader_live = not finished(pid)
        if not live and not leader_live:
            # Leader exit may transfer children after either earlier snapshot.
            # Keep the leader pinned until every current adoptee is accounted for.
            if not pidfd_only or all(child in table and table[child]["ppid"] == os.getpid()
                                     and table[child]["state"] in dead for child in adopted(pid)):
                return
        else:
            for info in live:
                signal_verified(info, pidfd_only)
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if time.monotonic() >= until:
            raise ValueError("descendant cleanup timed out")
        time.sleep(0.01)


def confirm_group(record, pid, *, allow_reparent=False):
    # Only the original supervisor may signal its still-pinned, private session.
    child = identity(pid)
    executor = identity(os.getpid())
    if allow_reparent:
        # Loss of the supervisor's parent must not strand a released root command.
        executor = dict(executor, ppid=record["executor"]["ppid"])
    require(record["boot_id"] == BOOT.read_text().strip()
            and record["executor"] == executor and record["child"] == child
            and child["ppid"] == os.getpid() and child["pgid"] == child["sid"] == pid,
            "unconfirmed group ownership")


def stop(receipt, pid, until=None):
    with receipt.lock():
        receipt.refresh()
        confirm_group(receipt.record, pid)
        terminate(pid, until)


def reap(proc, until=None):
    if until is None:
        until = time.monotonic() + STOP_LIMIT
    proc.wait(timeout=max(0, until - time.monotonic()))
    # As subreaper we inherit even orphaned grandchildren. ECHILD proves there
    # are no remaining descendants without probing a possibly recycled PGID.
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if time.monotonic() >= until:
            raise subprocess.TimeoutExpired("descendant cleanup", STOP_LIMIT)
        if not pid:
            time.sleep(max(0, min(POLL, until - time.monotonic())))


def lock_before_release(root, deadline, *, exclusive=False):
    # A concurrent state update may briefly hold the exclusive lock.
    until = min(deadline, time.monotonic() + 0.5)
    while time.monotonic() < until:
        try:
            mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
            fcntl.flock(root, mode | fcntl.LOCK_NB)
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
                reason = exit_status(proc.pid, min(receipt.record["deadline"], time.monotonic() + POLL))
                if reason is None:
                    continue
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
             str(receipt.record["deadline"]), "-1", *command["argv"]],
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


# Schema 2. Authorization is state-owned; receipts never provide commands.
SEGMENT = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
SPEC_FIELDS = set("version task_id task_dir session_id session_generation request_id agent_id generation "
                  "boot_id phase phase_revision scope unit input_id input_stamp plan_sha256 checks commands "
                  "batch_budget host_timeout stop_method effects_ref report".split())
BATCH_FIELDS = set("version task request_id generation boot_id batch_sha256 executor started_at "
                   "batch_hard_deadline cancel_requested status members finished_at reason".split())
MEMBER_FIELDS = set("version task request_id generation boot_id batch_sha256 command_id command_sha256 "
                    "ordinal executor child deadline status cancel_requested exit_code group_empty finished_at "
                    "format result_sha256 capture_status".split())
INVALID = (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError, OverflowError)


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest()


def text(value):
    return isinstance(value, str) and value.strip() and "\0" not in value


def positive(value):
    return type(value) in (float, int) and math.isfinite(value) and value > 0


def check_dir(fd, expected):
    info = os.fstat(fd)
    require(encode([info.st_dev, info.st_ino]) == encode(expected), "directory identity changed")


def load_results():
    return local_module('results')


def local_module(name):
    path = Path(__file__).resolve().with_name(name + '.py')
    require(path.is_file() and not path.is_symlink(), 'missing trusted module')
    spec = importlib.util.spec_from_file_location('teamdev_' + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Stage A deliberately supports a small, reviewable offline toolchain. The
# script and its dependencies must still be reviewed; this is not a sandbox.
SYSTEM_PYTHON = os.path.realpath('/usr/bin/python3')


def trusted_path(raw, folder=False, reviewed=None):
    path = Path(raw)
    require(path.is_absolute() and str(path) == raw and '..' not in path.parts
            and not raw.startswith('//') and path.name, 'noncanonical profile path')
    chain = []
    private = False
    for parent in reversed(path.parents):
        info = parent.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid in (0, os.getuid())
                and (not info.st_mode & (0o002 if private else 0o022)
                     or (info.st_uid == 0 and info.st_mode & stat.S_ISVTX)), 'unsafe profile parent')
        # A private ancestor excludes group traversal even under umask 0002.
        private |= info.st_uid == os.getuid() and not info.st_mode & 0o077
        chain.append([info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode])
    with directory(str(path.parent)) as parent:
        with (directory(raw) if folder else regular(parent, path.name)) as handle:
            info = os.fstat(handle if folder else handle.fileno())
            require(info.st_uid in (0, os.getuid()) and not info.st_mode & (0o6002 if private else 0o6022),
                    'unsafe profile permissions')
            bound = dict(path=raw, parents=chain, dev=info.st_dev, ino=info.st_ino,
                         uid=info.st_uid, gid=info.st_gid, mode=info.st_mode)
            if folder:
                require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700
                        and not os.listdir(handle), 'expected a private empty home')
            else:
                require(reviewed is None or list(marker(info)) == reviewed, 'fixture entry replaced')
                checksum = hashlib.sha256()
                remaining = info.st_size
                for data in iter(lambda: handle.read(min(remaining + 1, 131072)), b''):
                    remaining -= len(data)
                    require(remaining >= 0, 'fixture entry grew during review')
                    checksum.update(data)
                require(not remaining, 'fixture entry truncated')
                bound.update(sha256=checksum.hexdigest(), stamp=list(marker(info)))
            require(marker(info) == at(parent, path.name), 'profile changed during review')
    return bound


def local_stamps(folder):
    """Stage A accepts only a bounded, flat, link-free fixture directory."""
    entries = {}
    remaining = 16 * 1024 * 1024
    with directory(folder) as parent, os.scandir(parent) as listing:
        before = marker(os.fstat(parent))
        for entry in listing:
            info = entry.stat(follow_symlinks=False)
            remaining -= info.st_size
            require(len(entries) < 128 and remaining >= 0 and stat.S_ISREG(info.st_mode)
                    and info.st_nlink == 1 and info.st_uid in (0, os.getuid()), 'unsupported fixture directory')
            entries[str(Path(folder) / entry.name)] = list(marker(info))
        require(before == marker(os.fstat(parent)), 'fixture directory changed during scan')
    return entries


def ordinary_profile(argv, home):
    require(os.getuid() == os.geteuid() != 0 and os.getgid() == os.getegid() != 0
            and isinstance(argv, list) and argv and all(text(a) for a in argv), 'invalid ordinary execution')
    script, local = None, {}
    if argv[0] == SYSTEM_PYTHON:
        require(len(argv) >= 4 and argv[1:3] == ['-I', '-B'] and argv[3].endswith('.py'),
                'expected an isolated interpreter and explicit script')
        folder = str(Path(argv[3]).parent)
        # Snapshot names and identities, not unreviewed neighboring file bytes.
        # The plan binds content hashes separately, checked before authorization.
        local = local_stamps(folder)
        # The exact tokens are bound by the approved command. Support at most
        # two short symbolic slots, or one canonical input from the same closed
        # directory (including the diagnostic probe). Never resolve a path
        # supplied as an option, through traversal, or from outside this set.
        extra = argv[4:]
        require((len(extra) <= 2 and all(re.fullmatch(r'[a-z][a-z0-9]{0,15}', token) for token in extra))
                or (len(extra) == 1 and extra[0] in local), 'unsupported ordinary script arguments')
        require(argv[3] in local, 'script not in reviewed directory')
        script = trusted_path(argv[3], reviewed=local[argv[3]])
    else:
        require(argv in (['/usr/bin/true'], ['/usr/bin/false']), 'unsupported offline executable')
    program = trusted_path(argv[0])
    launcher = program if argv[0] == SYSTEM_PYTHON else trusted_path(SYSTEM_PYTHON)
    for tool in (program, launcher):
        require(tool['uid'] == 0 and tool['mode'] & 0o001, 'untrusted toolchain')
        with open(tool['path'], 'rb') as stream:
            require(stream.read(4) == b'\x7fELF', 'implicit interpreter not allowed')
    return dict(program=program, launcher=launcher, script=script, argv_sha256=digest(argv),
                local_inputs=local,
                home=trusted_path(home, True), uid=os.getuid(), gid=os.getgid(), groups=sorted(os.getgroups()),
                env=dict(HOME=home, TMPDIR=home, PATH='/usr/bin', LANG='C.UTF-8', TZ='UTC'))


def check_profile_stamps(cmd):
    profile = cmd['exec_profile']
    if profile['script']:
        # Never adopt an earlier member's new output as a later member's input.
        # Finalization itself checks only the original, plan-bound file hashes.
        require(local_stamps(cmd['cwd']) == profile['local_inputs'], 'unreviewed local input')
    for entry in (profile['program'], profile['launcher'], profile['script']):
        if entry:
            path = Path(entry['path'])
            with directory(str(path.parent)) as parent:
                require(list(at(parent, path.name)) == entry['stamp'], 'profile file replaced')
            require(len(path.parents) == len(entry['parents']), 'profile chain changed')
            for parent, expected in zip(reversed(path.parents), entry['parents']):
                info = parent.lstat()
                require([info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode] == expected,
                        'profile parent changed')
    require(trusted_path(profile['home']['path'], True) == profile['home'], 'home changed')


def validate_profile(cmd, files=None):
    try:
        actual = cmd['exec_profile']
        if cmd['argv'][0] == SYSTEM_PYTHON:
            script = cmd['argv'][3]
            require(str(Path(script).parent) == cmd['cwd'], 'script must run in its reviewed directory')
            entries = local_stamps(cmd['cwd'])
            require(script in entries and entries == actual['local_inputs'], 'local fixture inventory changed')
            if files is not None:
                require(all(files.get(raw) for raw in entries), 'unlisted local dependency or configuration')
                for raw, stamp in entries.items():
                    entry = trusted_path(raw, reviewed=stamp)
                    require(entry['sha256'] == files[raw], 'local input changed')
        expected = ordinary_profile(cmd['argv'], actual['home']['path'])
        require(encode(expected) == encode(actual), 'execution profile changed')
    except INVALID as exc:
        raise ValueError('invalid execution profile') from exc


def check_privilege(args, spec, task):
    owner = os.fstat(task).st_uid
    internal = args.action == "run-root-batch"
    if "privilege" not in spec:
        require(not internal and (os.geteuid() != 0 or owner == 0), "missing root authorization")
        return
    privilege = spec["privilege"]
    require(isinstance(privilege, dict) and set(privilege) == {"mode", "approval_ref", "uid", "gid"}
            and privilege["mode"] == "root" and text(privilege["approval_ref"])
            and all(ord(c) >= 32 for c in privilege["approval_ref"])
            and all(type(privilege[k]) is int and 0 < privilege[k] < 2**32 - 1 for k in ("uid", "gid"))
            and privilege["uid"] == owner, "invalid root authorization")
    if internal:
        require(os.getuid() == os.geteuid() == 0 and os.environ.get("SUDO_UID") == str(owner)
                and os.environ.get("SUDO_GID") == str(privilege["gid"]), "unconfirmed sudo identity")
    else:
        require(os.getuid() == os.geteuid() == owner and os.getgid() == os.getegid() == privilege["gid"],
                "wrong batch caller")


def registration(args):
    # Read and hash potentially large records BEFORE taking the shared root lock.
    with directory(args.task + "/.runtime") as runtime:
        stamp = at(runtime, "state.json")
        state = read_json(runtime, "state.json")
    checksum = state.pop("checksum")
    version = state['schema']
    require(type(version) is int and version in (2, 3) and digest(state) == checksum
            and state["task_dir"] == args.task, "invalid task state")
    if version == 3:
        require(type(state['progress']['version']) is int and state['progress']['version'] == 1
                and args.action != 'run-root-batch', 'invalid v3 registration')
    history = args.action == "results" and args.request not in state["pending"]
    q = state["history" if history else "pending"][args.request]
    frozen = bool(q.get("frozen"))
    spec = q["stopped_batch" if frozen else "batch"]
    if version == 3:
        require(set(spec) == SPEC_FIELDS | {'purpose', 'grant'} and spec['purpose'] in ('formal', 'diagnostic')
                and q['purpose'] == spec['purpose'] and type(q['ack_revision']) is int
                and 0 < q['ack_revision'] <= state['revision'] and text(q['execution_task_id'])
                and type(q['deadline_epoch']) is int and type(q['alert_level']) is int
                and 0 <= q['alert_level'] <= 3, 'invalid v3 batch')
        grant = spec['grant']
        require(set(grant) == {'launcher', 'request_id', 'scope', 'review', 'plan_sha256', 'session_generation',
                               'generation', 'agent_id', 'bounds', 'expires'} and grant['launcher'] == 'runner'
                and all(encode(grant[k]) == encode(spec[k]) for k in ('request_id', 'agent_id', 'generation',
                                                                      'session_generation', 'plan_sha256')),
                'invalid ordinary grant binding')
    else:
        require(set(spec) in (SPEC_FIELDS, SPEC_FIELDS | {'privilege'})
                and not {'authority', 'monitor_hold', 'monitor_candidate'}.intersection(state)
                and not {'ack_revision', 'execution_task_id', 'deadline_epoch', 'grant'}.intersection(q),
                'invalid v2 batch')
    require(type(spec["version"]) is int and spec["version"] == version
            and digest(spec) == args.command == q["batch_sha256"]
            and not ({"command", "stopped_command", "interaction", "batch" if frozen else "stopped_batch"} & q.keys())
            and q["role"] == ROLE and q["mode"] == "work" and q["acked"] is True
            and positive(q["dispatched"]) and positive(q["ack_time"]) and q["dispatched"] <= q["ack_time"]
            and text(q["task_id"])
            and all(text(spec[k]) for k in ("task_id", "session_id", "agent_id", "input_id", "boot_id",
                                             "stop_method", "effects_ref"))
            and all(type(spec[k]) is int and spec[k] > 0 for k in ("generation", "session_generation", "phase_revision"))
            and spec["generation"] == args.generation and spec["request_id"] == args.request
            and spec["task_id"] == state["task_id"] and spec["task_dir"] == args.task
            and all(encode(q[k]) == encode(spec[k]) for k in (
                "session_id", "generation", "agent_id", "phase", "unit", "input_id", "scope", "phase_revision",
                "checks", "report", "plan_sha256", "input_stamp"))
            and spec["report"] == f"{args.task}/verification/{args.request}/{spec['phase']}.md"
            and list(q["files"]) == [spec["report"]], "invalid batch binding")
    with directory(args.task) as task:
        check_dir(task, state["task_identity"])
        check_privilege(args, spec, task)
        if version == 3:
            require(os.getuid() == os.geteuid() == os.fstat(task).st_uid != 0
                    and os.getgid() == os.getegid() != 0, 'wrong ordinary batch caller')
    if args.action in ('results', 'cancel-batch'):
        for command in spec['commands']:
            command_shape(command, version)
    if args.action == "results":
        return state, spec, stamp
    if version == 3 and args.action == 'cancel-batch':
        # Stopping a pinned executor does not require live inputs or a current grant.
        require(frozen and state['boot_id'] == spec['boot_id'] == args.boot_id
                and state['session_id'] == spec['session_id']
                and state['session_generation'] == spec['session_generation'], 'wrong cancellation context')
        return state, spec, stamp
    require((args.action == "cancel-batch") == frozen
            and state["boot_id"] == args.boot_id and state["updated"] <= time.monotonic()
            and all(encode(state[k]) == encode(spec[k]) for k in ("boot_id", "session_id", "session_generation",
                                                                 "phase_revision", "scope", "unit"))
            and spec["phase"] in ("baseline", "red", "verify", "final")
            and (state["phase"] == spec["phase"] or (frozen and state["phase"] == "cancelled"))
            and (spec["scope"] == "project" and spec["unit"] is None if spec["phase"] in ("baseline", "final")
                 else spec["scope"] == "unit" and text(spec["unit"]))
            and spec["agent_id"] == state["roles"][ROLE]
            and encode(spec["generation"]) == encode(state["generations"][ROLE])
            and spec["plan_sha256"] == digest(state["plan"])
            and spec["input_id"] == state["plan"]["input_id"]
            and spec["input_stamp"] == digest(state["plan"]["files"]), "stale batch authorization")
    with directory(state["workspace"]) as workspace:
        check_dir(workspace, state["workspace_identity"])
    return state, spec, stamp


def ownership(state, root):
    check_dir(root, state["data_identity"])
    owner = {k: state[k] for k in ("schema", "task_dir", "task_id", "session_id", "session_generation", "workspace")}
    for key in ("task_dir", "workspace", "session_id"):
        name = key + "-" + digest(owner[key]) + ".json"
        require(encode(read_json(root, name)) == encode(owner), "registration changed")


def command_shape(command, version):
    keys = {'id', 'argv', 'cwd', 'timeout', 'requires', 'kind', 'capture'}
    if version == 3:
        keys.add('exec_profile')
    require(set(command) == keys, 'unexpected command fields')


def validate_commands(spec, state, results):
    require(positive(spec["batch_budget"]) and positive(spec["host_timeout"])
            and spec["host_timeout"] - spec["batch_budget"] >= 65
            and isinstance(spec["commands"], list) and spec["commands"]
            and isinstance(spec["checks"], list) and spec["checks"]
            and all(text(cid) for cid in spec["checks"]) and len(set(spec["checks"])) == len(spec["checks"]),
            "invalid budget or checks")
    plan = state["plan"]
    by_id = {check["id"]: check for check in plan["checks"]}
    if spec['version'] == 3:
        authority = local_module('authority')
        authority.validate_plan(state, plan, spec['phase'])
        diagnostic = spec['purpose'] == 'diagnostic'
        entries = plan['conditions']['diagnostics' if diagnostic else 'entries']
        names = authority.footprint(plan, spec['checks'], diagnostic)[3]
        require(names == {cmd['id'] for cmd in spec['commands']}, 'incomplete plan dependency closure')
        for cmd in spec['commands']:
            entry = entries[cmd['id']]
            require(entry['sha256'] == digest(cmd) and entry['action'] == digest(cmd['argv'])
                    and entry['requires'] == cmd['requires'], 'unregistered plan entry')
    else:
        require(text(plan['conditions']), 'invalid conditions')
    require(len(by_id) == len(plan["checks"]) and plan["files"], "invalid plan")
    checks = [by_id[cid] for cid in spec["checks"]]
    commands = {}
    for command in spec["commands"]:
        cid, argv, deps = command["id"], command["argv"], command["requires"]
        cwd = Path(command["cwd"])
        command_shape(command, spec['version'])
        if spec['version'] == 3:
            validate_profile(command, plan['files'])
        require(re.fullmatch(SEGMENT, cid) and cid not in commands
                and command["kind"] in ("test", "build") and positive(command["timeout"])
                and isinstance(argv, list) and argv and all(text(arg) for arg in argv) and Path(argv[0]).name != "sudo"
                and isinstance(deps, list) and len(deps) == len(set(deps)) and all(dep in commands for dep in deps)
                and Path(state["workspace"]) in (cwd, *cwd.parents), "invalid command")
        with directory(command["cwd"]) as fd:
            check_dir(fd, plan["dirs"][command["cwd"]])
        selected = [check for check in plan["checks"] if check["command"] == cid]
        require(selected and all(check["kind"] == command["kind"] and check["id"] in spec["checks"]
                                 for check in selected), "check mismatch")
        results.validate_capture(command, selected)
        commands[cid] = selected
    require(all(check["command"] in commands or (check["command"] is None and check["kind"] == "browser")
                for check in checks), "unknown check command")
    return commands


def inputs(files, hash_content=False):
    stamps = {}
    for raw, expected in files.items():
        path = Path(raw)
        require(str(path) == raw and path.name not in ("", ".."), "invalid input path")
        try:
            with directory(str(path.parent)) as parent:
                stamp = at(parent, path.name)
                require(expected is not None, "unexpected input")
                if hash_content:
                    checksum = hashlib.sha256()
                    with regular(parent, path.name) as stream:
                        for chunk in iter(lambda: stream.read(131072), b""):
                            checksum.update(chunk)
                    require(checksum.hexdigest() == expected and stamp == at(parent, path.name), "input changed")
        except FileNotFoundError:
            require(expected is None, "missing input")
            stamp = None
        stamps[raw] = stamp
    return stamps


def batch_key(args, spec):
    key = dict(version=2, task=args.task, request_id=args.request, generation=args.generation,
               boot_id=spec["boot_id"], batch_sha256=args.command)
    if "privilege" in spec:
        uid = spec["privilege"]["uid"]
        key.update(executor_euid=uid if args.action == "reject-batch" else 0, evidence_uid=uid)
    return key


def member_key(key, cmd, ordinal):
    return dict(key, command_id=cmd["id"], ordinal=ordinal, command_sha256=digest(cmd),
                format=cmd["capture"]["format"])


def control_key(args):
    return dict(request_id=args.request, batch_sha256=args.command, generation=args.generation,
                boot_id=args.boot_id)


def publish_control(args, name, record):
    # O_EXCL also makes a partial write or interrupted sync a permanent stop.
    with directory(args.task + '/.runtime/' + name) as parent:
        info = os.fstat(parent)
        require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700,
                'unsafe control directory')
        filename = args.request + '.json'
        fd = os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(encode(record))
            stream.flush()
            os.fsync(fd)
            os.fsync(parent)
            require(marker(os.fstat(fd)) == at(parent, filename)
                    and encode(read_json(parent, filename, True)) == encode(record), 'control record changed')


def claim_attempt(args, state, spec, stamp):
    args.authority = local_module('authority')
    with directory(state['data_root']) as root, directory(args.task + '/.runtime') as runtime:
        require(lock_before_release(root, time.monotonic() + 0.5, exclusive=True), 'state lock unavailable')
        require(at(runtime, 'state.json') == stamp, 'registration changed')
        ownership(state, root)
        q = state['pending'][args.request]
        require(state['monitor_candidate'] is None and not q.get('progress') and 'exit' not in q
                and 'terminal_sha256' not in q and not q.get('frozen'), 'cannot start this request')
        anchor, expected = q['files'][spec['report']]
        require(Path(anchor) in Path(spec['report']).parents, 'invalid report anchor')
        with directory(anchor) as parent:
            check_dir(parent, expected)
        now = time.monotonic()
        args.authority.check_launch(state, q, spec, now)
        require(state['monitor']['ready'] is True and positive(q['execution_time'])
                and q['execution_time'] <= now < q['launch_deadline'] == q['deadline'], 'launch expired')
        args.attempt = dict(control_key(args), action=args.action, executor=identity(os.getpid()), attempted_at=now)
        publish_control(args, 'attempts', args.attempt)


class Batch(Receipt):
    def __init__(self, args, fd, state, spec, stamp):
        super().__init__(args, fd, spec.get("privilege"))
        self.args, self.state, self.spec, self.state_stamp = args, state, spec, stamp
        self.name = ".batch.json"
        self.key = batch_key(args, spec)
        self.published = {}
        self.stop_by = None
        self.v3 = spec['version'] == 3
        self.inventory = {}

    def live(self, starting=False):
        q = self.state['pending'][self.args.request]
        with directory(self.args.task + '/.runtime/attempts') as parent:
            actual = read_json(parent, self.args.request + '.json', True)
            require(encode(actual) == encode(self.args.attempt), 'attempt replaced')
        now = time.monotonic()
        require(self.state['updated'] <= now and self.state['monitor']['ready'] is True,
                'lost monitoring or clock')
        policy = self.args.authority
        policy.check_launch(self.state, q, self.spec, now)
        grant = self.spec['grant']
        require(grant['scope'] == self.state['authority']['scope'] == policy.scope(self.state)
                and grant['review'] == policy.permit(self.state, q, self.args.request), 'ordinary authority revoked')
        now = time.monotonic()
        require(type(self.state['monitor_generation']) is int and self.state['monitor_generation'] > 0
                and now < min(self.state['monitor']['expires'], grant['expires'], q['hard_deadline']),
                'supervision expired')
        if starting:
            require(self.state['monitor_candidate'] is None and now < q['launch_deadline'] == q['deadline'],
                    'launch window closed')
        elif self.record and self.record['status'] == 'running':
            # Count only the remaining part of the original execution window.
            w = self.spec['grant']['bounds']
            finish = self.record['started_at'] + w['execution'] + w['report'] + w['interaction']
            require(finish <= q['hard_deadline'] and finish + w['margin'] < min(
                self.state['monitor']['expires'], self.spec['grant']['expires']), 'lost supervision window')

    def witness(self):
        # Called only during the terminal commit, under evidence -> state locks.
        self.check_prefix()
        self.check_entries()
        self.refresh()
        self.live()
        m = self.state['monitor']
        observed = time.monotonic()
        require(not INTERRUPTED and not self.record['cancel_requested']
                and self.record['finished_at'] <= observed < m['expires']
                and set(self.inventory) == set(self.published), 'unwitnessed terminal')
        record = dict(control_key(self.args), monitor_generation=self.state['monitor_generation'],
                      expires=m['expires'], observed_at=observed,
                      inventory={self.name: digest(self.record), **self.inventory})
        publish_control(self.args, 'witnesses', record)

    def members(self, ordinal, status, reason=None, checksum=None):
        members = self.record["members"].copy()
        members[ordinal - 1] = dict(members[ordinal - 1], status=status, reason=reason, receipt_sha256=checksum)
        return members

    def check_entries(self, *active):
        # Directory entries include dangling links. Conflicts require manual
        # reconciliation, not a synthetic not_run certificate for the tail.
        if self.privilege:
            self.check_folder()
        require(stat.S_IMODE(os.fstat(self.fd).st_mode) == 0o700
                and set(os.listdir(self.fd)) == {self.name, *self.published, *active}, "unexpected evidence")

    def check_prefix(self):
        for name, stamp in self.published.items():
            require(at(self.fd, name) == stamp, "committed evidence changed")

    def check_state(self, runtime):
        if self.state_stamp == at(runtime, "state.json"):
            return
        state, _, stamp = registration(self.args)
        require(state["revision"] >= self.state["revision"]
                and all(state[key] == self.state[key] for key in ("workspace", "workspace_identity", "data_root",
                                                                  "data_identity", "task_identity"))
                and state["pending"][self.args.request]["task_id"] == self.state["pending"][self.args.request]["task_id"],
                "owner changed")
        if self.v3:
            require(all(state['pending'][self.args.request][key] == self.state['pending'][self.args.request][key]
                        for key in ('execution_task_id', 'ack_revision', 'hard_deadline')), 'execution round changed')
        self.state, self.state_stamp = state, stamp

    def reason(self, deadline):
        if INTERRUPTED or self.record and self.record["cancel_requested"]:
            return "cancelled"
        if time.monotonic() >= deadline:
            return "timed_out"
        return None

    def guard(self, deadline, commit=None, cmd=None, cwd=None):
        # With the evidence lock held, serialize only the commit with revocation.
        # Retry a concurrent monitor revision; readiness itself is not authority.
        with self.lock():
            if self.record:
                self.refresh()
            reason = self.reason(deadline)
            if reason:
                return reason
            until = min(deadline, time.monotonic() + 0.5)
            try:
                with directory(self.args.task + "/.runtime") as runtime:
                    while True:
                        self.check_state(runtime)
                        if commit is None:
                            if self.v3:
                                self.live()
                            if self.privilege or self.v3:
                                self.check_prefix()
                            with directory(self.state["data_root"]) as root:
                                ownership(self.state, root)
                            if cmd:
                                with directory(cmd["cwd"]) as current:
                                    require(os.path.sameopenfile(cwd, current), "cwd changed")
                            return self.reason(deadline)
                        with directory(self.state["data_root"]) as root:
                            if not lock_before_release(root, until):
                                return self.reason(deadline) or "revoked"
                            if self.state_stamp != at(runtime, "state.json"):
                                continue
                            ownership(self.state, root)
                            self.check_prefix()
                            require(inputs(self.files) == self.input_stamps, "inputs changed")
                            if cmd:
                                with directory(cmd["cwd"]) as current:
                                    check_dir(current, self.state["plan"]["dirs"][cmd["cwd"]])
                                    require(os.path.sameopenfile(cwd, current), "cwd changed")
                            if self.v3:
                                for reviewed in [cmd] if cmd else self.spec['commands']:
                                    check_profile_stamps(reviewed)
                                self.live(starting=self.record is None)
                            reason = self.reason(deadline)
                            if reason:
                                return reason
                            commit()
                            return None
            except INVALID:
                return "revoked"
        return None

    def start(self, reject=False, preflight=False):
        self.files = self.state["plan"]["files"]
        self.input_stamps = inputs(self.files, True)

        def publish():
            # A refusal competes for the same initial claim, never for an update.
            q = self.state["pending"][self.args.request]
            require(not os.listdir(self.fd) and not q.get("progress")
                    and not {"ordinal", "terminal_sha256", "report_started", "exit"}.intersection(q),
                    "existing evidence")
            if self.privilege:
                self.check_folder()
                if preflight:
                    # The ordinary caller checks readiness but never claims a root run.
                    return
                require(os.geteuid() == self.key["executor_euid"], "wrong executor identity")
            started = time.monotonic()
            reason = "preflight_rejected" if reject else None
            members = [dict(id=c["id"], status="not_run" if reject else "pending", receipt_sha256=None, reason=reason)
                       for c in self.spec["commands"]]
            self.save(status="stopped" if reject else "running", executor=identity(os.getpid()), started_at=started,
                      batch_hard_deadline=started + self.spec["batch_budget"], cancel_requested=False,
                      members=members, finished_at=started if reject else None, reason=reason)
            if reject and self.v3:
                self.witness()

        require(self.guard(math.inf, publish) is None, "batch not authorized")
        if not preflight:
            self.deadline = self.record["batch_hard_deadline"]

    def stop_window(self, deadline):
        # Recovery, drain and publication share one allowance, including a
        # timeout first observed after the child has already exited.
        if self.stop_by is None:
            self.stop_by = min(deadline, time.monotonic()) + 60
        return self.stop_by

    @contextmanager
    def terminal_lock(self):
        if not self.v3:
            yield True
            return
        with directory(self.args.task + '/.runtime') as runtime:
            while True:
                try:
                    self.check_state(runtime)
                    current = True
                except INVALID:
                    current = False
                with directory(self.state['data_root']) as root:
                    require(lock_before_release(root, self.stop_by or self.deadline + 60), 'cannot commit terminal')
                    if current and at(runtime, 'state.json') != self.state_stamp:
                        continue
                    if current:
                        try:
                            ownership(self.state, root)
                            self.live()
                        except INVALID:
                            current = False
                    yield current
                    return

    def close_batch(self, reason):
        with self.lock(), self.terminal_lock() as current:
            if not current:
                reason = reason or 'revoked'
            self.refresh()
            self.check_prefix()
            self.check_entries()
            reason = self.reason(self.deadline) or reason
            members = [dict(m, status="not_run", reason=reason) if m["status"] == "pending" else m
                       for m in self.record["members"]]
            require(not self.stop_by or time.monotonic() < self.stop_by, "stop window expired")
            self.save(status="stopped" if reason else "finished", reason=reason,
                      members=members, finished_at=time.monotonic())
            if self.v3 and current and reason not in ('revoked', 'cancelled'):
                self.witness()

    def execute(self, results, checks):
        self.start()
        passed, failed, skipped = set(), [], []
        reason = None
        for ordinal, cmd in enumerate(self.spec["commands"], 1):
            cid = cmd["id"]
            skip = not passed.issuperset(cmd["requires"])
            with ExitStack() as stack:
                try:
                    cwd = stack.enter_context(directory(cmd["cwd"]))
                except INVALID:
                    reason = "revoked"
                    break

                def claim():
                    self.check_entries()
                    status = "not_run" if skip else "claimed"
                    self.save(members=self.members(ordinal, status, "dependency" if skip else None))

                started = time.monotonic()
                reason = self.guard(self.deadline, claim, cmd, cwd)
                if reason:
                    break
                if skip:
                    skipped.append(cid)
                    continue
                receipt = Receipt(self.args, self.fd, self.privilege)
                receipt.key = member_key(self.key, cmd, ordinal)
                receipt.name = cid + ".json"
                deadline = min(self.deadline, started + cmd["timeout"])
                with receipt.lock():
                    receipt.save(status="starting", executor=self.record["executor"], deadline=deadline,
                                 child=None, exit_code=None, group_empty=None, finished_at=None,
                                 cancel_requested=False, result_sha256=None, capture_status="pending")
                reason = run_member(self, receipt, cmd, cwd, results, checks[cid])
                with self.lock():
                    self.refresh()
                    receipt.refresh()
                    record = receipt.record
                    self.published[receipt.name] = receipt.stamp
                    if self.v3:
                        self.inventory[receipt.name] = digest(record)
                        if record['result_sha256']:
                            self.inventory[cid + '.results.jsonl'] = record['result_sha256']
                    self.save(members=self.members(ordinal, record["status"], reason, digest(record)))
                if reason:
                    break
                if record["exit_code"] == 0:
                    passed.add(cid)
                else:
                    failed.append(cid)
        if not reason:
            try:
                require(inputs(self.files, True) == self.input_stamps, "input drift")
                reason = self.guard(self.deadline)
            except INVALID:
                reason = "incomplete"
        self.close_batch(reason or ("dependency" if skipped else None))
        abnormal = failed + [m["id"] for m in self.record["members"] if m["reason"]]
        print(json.dumps(dict(total=len(self.spec["commands"]), zero=len(passed), nonzero=len(failed),
                              abnormal=len(abnormal), ids=abnormal[:20], batch_sha256=self.args.command,
                              receipt_sha256=digest(self.record), path=f"verification/{self.args.request}/.batch.json")))
        return 2 if self.record["status"] == "stopped" else int(bool(failed))


class Output:
    """Charge and hash only approved, encoded facts, never project bytes."""
    def __init__(self, stack, batch, cmd, results, checks):
        self.batch = batch
        self.name = cmd["id"] + ".results.jsonl"
        self.temp = "." + self.name + "-" + secrets.token_hex(16)
        fd = os.open(self.temp, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600, dir_fd=batch.fd)
        self.stream = stack.enter_context(os.fdopen(fd, "w+b", buffering=0))
        self.checksum = hashlib.sha256()
        limits = cmd["capture"]["limits"]
        self.available = limits["output_bytes"]
        self.chunk = min(8192, limits["event_bytes"])
        self.collector = results.Collector(cmd, checks, self.emit)

    def emit(self, row):
        line = encode(row) + b"\n"
        require(len(line) <= self.available, "result limit exceeded")
        require(self.stream.write(line) == len(line), "incomplete result write")
        self.checksum.update(line)
        self.available -= len(line)

    def discard_unpublished(self, stamp):
        # A collision or a changed directory entry is evidence, not garbage.
        # Only unlink the private inode still pinned by this writer's open fd.
        with self.batch.lock():
            parent = self.batch.fd
            names = os.listdir(parent)
            if self.name in names or self.temp not in names:
                return
            info = os.fstat(self.stream.fileno())
            if (stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
                    and info.st_nlink == 1 and marker(info) == stamp == at(parent, self.temp)):
                os.unlink(self.temp, dir_fd=parent)
                os.fsync(parent)

    def publish(self, deadline):
        fd = self.stream.fileno()
        os.fsync(fd)
        self.stream.seek(0)
        actual = hashlib.sha256()
        for data in iter(lambda: self.stream.read(131072), b""):
            if time.monotonic() >= deadline:
                raise TimeoutError("result verification timed out")
            actual.update(data)
        info = os.fstat(fd)
        require(info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600
                and actual.digest() == self.checksum.digest(), "result changed")
        with self.batch.lock():
            parent = self.batch.fd
            require(marker(info) == at(parent, self.temp), "result replaced")
            if self.batch.privilege:
                prepare_evidence(parent, self.temp, fd, self.batch.privilege)
                os.fsync(fd)
                require(marker(os.fstat(fd)) == at(parent, self.temp), "result replaced")
            if time.monotonic() >= deadline:
                raise TimeoutError("result publication timed out")
            os.link(self.temp, self.name, src_dir_fd=parent, dst_dir_fd=parent)
            os.unlink(self.temp, dir_fd=parent)
            if not self.batch.privilege:
                self.batch.published[self.name] = at(parent, self.name)
            os.fsync(parent)
        if self.batch.privilege:
            stamp = published_evidence(parent, self.name, self.stream, self.batch.privilege, actual.digest(), deadline)
            self.batch.check_folder()
            self.batch.published[self.name] = stamp
        return actual.hexdigest()


def pump(streams, output, timeout):
    # One bounded read per ready channel prevents either writer starving control.
    for stream in select.select(list(streams), [], [], max(0, timeout))[0]:
        try:
            data = os.read(stream.fileno(), output.chunk if output else 8192)
        except BlockingIOError:
            continue
        if not data:
            del streams[stream]
        elif output:
            output.collector.feed(streams[stream], data)


def watch(batch, receipt, proc, streams, output, cmd, cwd):
    deadline = receipt.record["deadline"]
    poll_at = 0
    while True:
        now = time.monotonic()
        if now >= poll_at or now >= deadline or INTERRUPTED:
            reason = batch.guard(deadline, cmd=cmd, cwd=cwd)
            if reason:
                return reason
            with receipt.lock():
                receipt.refresh()
            poll_at = time.monotonic() + POLL
        if finished(proc.pid):
            status = exit_status(proc.pid, min(deadline, poll_at))
            if status is None:
                continue
            if status == "residual":
                return status
            if not streams:
                return None
        pump(streams, output, min(deadline, poll_at) - time.monotonic())


def stop_member(batch, receipt, proc, streams, released, pinned):
    stop_by = batch.stop_window(receipt.record["deadline"])
    until = stop_by - (60 - STOP_LIMIT)
    if (released or batch.v3 and pinned) and proc.returncode is None:
        if batch.privilege or batch.v3:
            # A damaged directory or receipt cannot veto shutdown. Only the
            # in-memory gate identities and our unreaped child authorize it.
            confirm_group(pinned, proc.pid, allow_reparent=True)
            terminate(proc.pid, until, pidfd_only=bool(batch.privilege))
        else:
            stop(receipt, proc.pid, until)
    reap(proc, until)
    # A failed parser cannot be reused; discard the bounded tail after shutdown.
    while streams and time.monotonic() < batch.stop_by - 1:
        pump(streams, None, POLL)


def ordinary_worker(stack, cmd, cwd, gate, error, deadline):
    profile = cmd['exec_profile']
    check_profile_stamps(cmd)
    path = Path(profile['program']['path'])
    with directory(str(path.parent)) as parent, regular(parent, path.name) as tool:
        program = tool.fileno()
        require(list(marker(os.fstat(program))) == profile['program']['stamp'], 'executable changed')
        reader, ready = os.pipe()
        channel = stack.enter_context(os.fdopen(reader, 'rb', buffering=0))
        try:
            proc = subprocess.Popen(
                [profile['launcher']['path'], '-I', '-B', '-S', '-c', ORDINARY_GATE,
                 str(gate), str(error), str(ready), str(program), str(deadline), *cmd['argv']],
                cwd=f'/proc/self/fd/{cwd}', pass_fds=(gate, error, ready, program), env=dict(profile['env']),
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True, bufsize=0)
        finally:
            os.close(ready)
    return proc, channel


def await_worker(batch, cmd, cwd, channel, deadline):
    profile = cmd['exec_profile']
    tool, launcher = profile['program'], profile['launcher']
    expected = [cmd['cwd'], *batch.state['plan']['dirs'][cmd['cwd']], profile['uid'], profile['uid'],
                profile['gid'], profile['gid'], profile['groups'], profile['env'], launcher['dev'],
                launcher['ino'], tool['dev'], tool['ino'], cmd['argv']]
    until = min(deadline, time.monotonic() + 5)
    while time.monotonic() < until:
        if select.select([channel], [], [], min(POLL, max(0, until - time.monotonic())))[0]:
            require(channel.read(33) == hashlib.sha256(encode(expected)).digest(), 'worker profile mismatch')
            return
        require(not batch.guard(deadline, cmd=cmd, cwd=cwd), 'worker no longer authorized')
    raise ValueError('worker readiness expired')


def run_member(batch, receipt, cmd, cwd, results, checks):
    deadline = receipt.record["deadline"]
    with ExitStack() as stack:
        output = Output(stack, batch, cmd, results, checks)
        gate, release = os.pipe()
        pipe = stack.enter_context(os.fdopen(release, "wb", buffering=0))
        read_error, write_error = os.pipe()
        errors = stack.enter_context(os.fdopen(read_error, "rb", buffering=0))
        try:
            # A dedicated close-on-exec pipe distinguishes exec failure from a
            # legitimately nonzero command, including a real exit code of 126.
            if batch.v3:
                proc, channel = ordinary_worker(stack, cmd, cwd, gate, write_error, deadline)
            else:
                proc = subprocess.Popen(
                    [sys.executable, "-I", "-B", "-c", GATE, str(gate), str(cwd),
                     str(deadline), str(write_error), *cmd["argv"]],
                    cwd=f"/proc/self/fd/{cwd}", pass_fds=(gate, cwd, write_error),
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    start_new_session=True, bufsize=0)
        finally:
            os.close(gate)
            os.close(write_error)
        streams = {proc.stdout: "stdout", proc.stderr: "stderr"}
        released = False
        pinned = None
        try:
            for stream in streams:
                stack.enter_context(stream)
                os.set_blocking(stream.fileno(), False)
            with receipt.lock():
                child = identity(proc.pid)
                require(child["pgid"] == child["sid"] == proc.pid and child["ppid"] == os.getpid(),
                        "missing private session")
                if batch.privilege or batch.v3:
                    pinned = dict(boot_id=batch.args.boot_id, executor=identity(os.getpid()), child=child.copy())
                    require(pinned["executor"] == batch.record["executor"], "executor changed")
                receipt.save(status="running", child=child)

            def release_gate():
                nonlocal released
                receipt.refresh()
                batch.check_entries(receipt.name, output.temp)
                if batch.privilege or batch.v3:
                    confirm_group(pinned, proc.pid)
                if batch.privilege:
                    require_pidfd(proc.pid)
                if batch.v3:
                    check_profile_stamps(cmd)
                    batch.live()
                require(not finished(proc.pid) and time.monotonic() < deadline, "gate expired")
                released = pipe.write(b"!") == 1
                require(released, "gate closed")

            if batch.v3:
                await_worker(batch, cmd, cwd, channel, deadline)
            reason = batch.guard(deadline, release_gate, cmd, cwd)
            if not reason:
                reason = watch(batch, receipt, proc, streams, output, cmd, cwd)
        except INVALID:
            reason = 'revoked' if batch.v3 and not released else 'incomplete'
        finally:
            pipe.close()
        if not reason:
            try:
                reap(proc, deadline)
            except subprocess.TimeoutExpired:
                # watch() already observed leader exit and EOF. Reap may even
                # have consumed the leader, so never signal this PID again.
                reason = "timed_out"
                released = False
        if reason:
            stop_member(batch, receipt, proc, streams, released, pinned)
        status = reason or "exited"
        if status == "incomplete":
            status = "exited" if proc.returncode >= 0 else "revoked"
        result_hash = None
        if not reason:
            try:
                require(not errors.read(1) and proc.returncode >= 0, "abnormal command exit")
                output.collector.finish(proc.returncode)
            except INVALID:
                reason = "incomplete"
        if reason:
            batch.stop_window(deadline)
        stamp = marker(os.fstat(output.stream.fileno()))
        try:
            result_hash = output.publish(batch.stop_by or deadline)
        except OSError as error:
            reason = reason or ("timed_out" if isinstance(error, TimeoutError) or time.monotonic() >= deadline
                                else "incomplete")
            batch.stop_window(deadline)
            output.discard_unpublished(stamp)
        except INVALID:
            # An integrity conflict is not a disposable failed write.
            reason = reason or "incomplete"
        if not reason:
            reason = batch.guard(deadline, cmd=cmd, cwd=cwd)
        with receipt.lock():
            end = time.monotonic()
            if batch.stop_by is None and end >= deadline:
                reason = "timed_out"
            if reason:
                require(end < batch.stop_window(deadline), "stop window expired")
            receipt.save(status=status, exit_code=proc.returncode, group_empty=True, finished_at=end,
                         cancel_requested=reason == "cancelled", result_sha256=result_hash,
                         capture_status="incomplete" if reason else "complete")
        return reason


def read_batch(batch):
    record = read_json(batch.fd, batch.name, True, batch.privilege)
    key = batch.key
    if batch.privilege and record["reason"] == "preflight_rejected":
        key = dict(key, executor_euid=batch.privilege["uid"])
    require(set(record) == BATCH_FIELDS | key.keys()
            and all(encode(record[k]) == encode(v) for k, v in key.items())
            and record["status"] in ("running", "stopped", "finished")
            and type(record["cancel_requested"]) is bool and positive(record["started_at"])
            and record["batch_hard_deadline"] == record["started_at"] + batch.spec["batch_budget"]
            and all(set(m) == {"id", "status", "receipt_sha256", "reason"} for m in record["members"])
            and [m["id"] for m in record["members"]] == [cmd["id"] for cmd in batch.spec["commands"]],
            "batch receipt mismatch")
    executor = record["executor"]
    require(set(executor) == {"pid", "ppid", "pgid", "sid", "start_ticks"}
            and all(type(v) is int and v >= 0 for v in executor.values()) and executor["pid"] and executor["start_ticks"],
            "invalid execution identity")
    return record


def cancel_batch(batch):
    with batch.lock(), directory(batch.state["data_root"]) as root:
        require(lock_before_release(root, time.monotonic() + 0.5), "state lock unavailable")
        ownership(batch.state, root)
        with directory(batch.args.task + "/.runtime") as runtime:
            require(batch.state_stamp == at(runtime, "state.json"), "state changed")
        batch.stamp = at(batch.fd, batch.name)
        batch.record = read_batch(batch)
        executor = batch.record["executor"]
        require(batch.record["status"] == "running" and batch.record["finished_at"] is None
                and batch.record["reason"] is None and encode(executor) == encode(identity(executor["pid"])),
                "inactive batch")
        if batch.privilege:
            status = Path(f"/proc/{executor['pid']}/status").read_bytes().splitlines()
            require(any(row.startswith(b"Uid:") and row.split()[1:3] == [b"0", b"0"] for row in status),
                    "unexpected executor credentials")
        if not batch.record["cancel_requested"]:
            batch.save(cancel_requested=True)
    print("cancellation requested; exit not confirmed")
    return 0


def page(batch, cid, offset, count):
    require(re.fullmatch(SEGMENT, cid) and offset >= 0 and 1 <= count <= 100, "invalid result page")
    with batch.lock():
        record = read_batch(batch)
        ordinal, = [i for i, cmd in enumerate(batch.spec["commands"], 1) if cmd["id"] == cid]
        cmd = batch.spec["commands"][ordinal - 1]
        member = record["members"][ordinal - 1]
        key = member_key(batch.key, cmd, ordinal)
        require(record["reason"] != "preflight_rejected", "rejected batch has no results")
        receipt = read_json(batch.fd, cid + ".json", True, batch.privilege)
        rid = batch.args.request
        q = batch.state["pending"].get(rid) or batch.state["history"][rid]
        if batch.v3 and record['status'] != 'running':
            with directory(batch.args.task + '/.runtime/witnesses') as parent:
                if rid + '.json' in os.listdir(parent):
                    witness = read_json(parent, rid + '.json', True)
                    binding = dict(control_key(batch.args), boot_id=batch.spec['boot_id'])
                    evidence = witness['inventory']
                    require(set(witness) == binding.keys() | {'monitor_generation', 'expires', 'observed_at', 'inventory'}
                            and all(encode(witness[k]) == encode(v) for k, v in binding.items())
                            and record['finished_at'] <= witness['observed_at'] < witness['expires']
                            and evidence[batch.name] == digest(record) and evidence[cid + '.json'] == digest(receipt)
                            and evidence[cid + '.results.jsonl'] == receipt['result_sha256'], 'witness mismatch')
        if rid in batch.state["history"] or "exit" in q:
            evidence = q["exit"]["inventory"]
            require(evidence[batch.name] == digest(record) and evidence[cid + ".json"] == digest(receipt)
                    and evidence[cid + ".results.jsonl"] == receipt["result_sha256"], "history mismatch")
        if "terminal_sha256" in q:
            require(q["terminal_sha256"] == digest(record), "terminal batch changed")
        require(set(receipt) == MEMBER_FIELDS | key.keys() and digest(receipt) == member["receipt_sha256"]
                and all(encode(receipt[k]) == encode(v) for k, v in key.items())
                and receipt["status"] == member["status"] and receipt["group_empty"] is True
                and encode(receipt["executor"]) == encode(record["executor"]), "result receipt mismatch")
    # Never hold the execution lock over a potentially large scan. No bytes
    # reach the caller until the entire immutable file has been authenticated.
    rows, total = [], 0
    remaining = cmd["capture"]["limits"]["output_bytes"]
    checksum = hashlib.sha256()
    with regular(batch.fd, cid + ".results.jsonl", True, batch.privilege) as stream:
        require(os.fstat(stream.fileno()).st_size <= remaining, "result limit exceeded")
        for raw in stream:
            remaining -= len(raw)
            require(remaining >= 0 and raw.endswith(b"\n"), "invalid result file")
            checksum.update(raw)
            row = json.loads(raw, object_pairs_hook=unique)
            require(row["command_id"] == cid and row["seq"] == total + 1, "invalid result row")
            if offset <= total < offset + count:
                rows.append(row)
            total += 1
    if batch.privilege:
        batch.check_folder()
    require(checksum.hexdigest() == receipt["result_sha256"], "result digest mismatch")
    print(json.dumps(dict(records=rows, next_offset=offset + count if total > offset + count else None),
                     allow_nan=False))
    return 0


def require_pidfd(pid):
    require(callable(getattr(os, "pidfd_open", None)) and callable(getattr(signal, "pidfd_send_signal", None)),
            "pidfd support required")
    fd = os.pidfd_open(pid)
    try:
        signal.pidfd_send_signal(fd, 0)
    finally:
        os.close(fd)


def batch_cli(args):
    require("." not in args.request and re.fullmatch(r"[0-9a-f]{64}", args.command), "invalid batch identity")
    internal = args.action == "run-root-batch"
    if internal:
        require(os.getuid() == os.geteuid() == 0, "root executor required")
    state, spec, stamp = registration(args)
    create = args.action in ("run-batch", "reject-batch")
    if create and spec['version'] == 3:
        claim_attempt(args, state, spec, stamp)
    if create or internal:
        results = load_results()
        checks = validate_commands(spec, state, results)
    with directory(args.task + "/verification/" + args.request, create) as fd:
        info = os.fstat(fd)
        evidence_metadata(info, spec.get("privilege"), 0o700)
        binding = [str(info.st_dev), str(info.st_ino)]
        if internal:
            require(args.page == binding, "evidence directory changed during elevation")
        batch = Batch(args, fd, state, spec, stamp)
        if args.action == "results":
            cid, offset, count = args.page
            return page(batch, cid, int(offset), int(count))
        if args.action == "cancel-batch":
            return cancel_batch(batch)
        if args.action == "reject-batch":
            batch.start(reject=True)
            print(json.dumps(dict(reason=batch.record["reason"], batch_sha256=args.command,
                                  receipt_sha256=digest(batch.record), path=f"verification/{args.request}/.batch.json")))
            return 0
        if batch.privilege:
            require_pidfd(os.getpid())
            if not internal:
                batch.start(preflight=True)
                os.execv("/usr/bin/sudo", ["/usr/bin/sudo", "-n", "-u", "root", "--", "/usr/bin/python3", "-I", "-B",
                                           str(Path(__file__).resolve(strict=True)), "run-root-batch", args.task,
                                           args.request, str(args.generation), args.command, *binding])
                raise ValueError("sudo did not replace executor")
        require(ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) == 0, "cannot supervise descendants")
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, interrupt)
        return batch.execute(results, checks)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("run", "cancel", "run-batch", "run-root-batch", "reject-batch",
                                           "cancel-batch", "results"))
    parser.add_argument("task")
    parser.add_argument("request")
    parser.add_argument("generation", type=int)
    parser.add_argument("command")
    parser.add_argument("page", nargs="*")
    args = parser.parse_args()
    require(args.generation > 0 and all(re.fullmatch(SEGMENT, value) for value in (args.request, args.command))
            and len(args.page) == {"results": 3, "run-root-batch": 2}.get(args.action, 0), "invalid identifier or page")
    args.boot_id = BOOT.read_text().strip()
    require(args.boot_id, "missing boot identity")
    if args.action not in ("run", "cancel"):
        return batch_cli(args)
    if args.action == "cancel":
        with directory(args.task + "/.runtime") as runtime:
            state = read_json(runtime, "state.json")
            require(legacy(state), "expected legacy task")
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
