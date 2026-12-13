#!/usr/bin/env python3
"""Teamdev control record, identity observation and Write/Edit preflight."""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time
import uuid


PREFIX = 'maixdev:teamdev-'
ARCH = PREFIX + 'architect'
REVIEWS = {PREFIX + 'architecture-reviewer-' + area: area
           for area in ('requirements', 'impact', 'feasibility')}
PLANNER = PREFIX + 'task-planner'
AUTHOR = PREFIX + 'test-developer'
DEV = PREFIX + 'developer'
RUNNER = PREFIX + 'test-runner'
CODE = PREFIX + 'code-reviewer'
ROLES = {ARCH, *REVIEWS, PLANNER, AUTHOR, DEV, RUNNER, CODE}
WORK = {'design': {ARCH}, 'review': set(REVIEWS), 'plan': {PLANNER},
        'baseline': {RUNNER}, 'test': {AUTHOR}, 'red': {RUNNER},
        'develop': {DEV}, 'verify': {RUNNER}, 'final': {RUNNER}, 'code-review': {CODE}}
NEXT = {'requirements': {'design'}, 'design': {'review', 'approval'},
        'review': {'design', 'approval'}, 'approval': {'design', 'plan'},
        'plan': {'baseline'}, 'baseline': {'test'}, 'test': {'red'},
        'red': {'test', 'develop', 'verify'}, 'develop': {'test', 'verify'},
        'verify': {'test', 'develop', 'final'}, 'final': {'test', 'develop', 'code-review', 'summary'},
        'code-review': {'test', 'summary'}, 'summary': set()}
END = {'cancelled', 'closed'}
SEGMENT = r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}'
TEST = re.compile(r'(^|[./_-])(tests?|specs?|e2e|testdata|__tests__|fixtures?|__fixtures__|'
                  r'snapshots?|snap|__snapshots__|golden|expected|coverage|conftest|pytest|'
                  r'jest|vitest|playwright|cypress|karma|mocha|tox|nyc|ava)([./_-]|$)', re.I)


class Invalid(Exception):
    pass


def check(ok, message):
    if not ok:
        raise Invalid(message)


def text(value):
    check(isinstance(value, str) and value.strip() and all(ord(c) >= 32 for c in value),
          'expected non-empty text without control characters')
    return value


def segment(value):
    check(re.fullmatch(SEGMENT, text(value)), 'expected a safe single identifier')
    return value


def positive(value):
    check(type(value) in (int, float) and math.isfinite(value) and value > 0, 'expected positive duration')
    return value


def path(raw, directory=False):
    p = Path(text(raw))
    check(p.is_absolute() and raw == str(p) and not raw.startswith('//') and '..' not in p.parts,
          'expected canonical absolute path')
    for item in (*reversed(p.parents), p):
        try:
            info = item.lstat()
        except FileNotFoundError:
            break
        if item != p or directory:
            check(stat.S_ISDIR(info.st_mode), 'directory missing or aliased')
        else:
            check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, 'not a unique regular file')
    return p


def directory(raw):
    p = path(raw, True)
    check(p.is_dir(), 'missing directory')
    return p


def identity(p):
    info = p.stat()
    return [info.st_dev, info.st_ino]


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def load(p):
    obj = json.loads(path(str(p)).read_text(encoding='utf-8'))
    check(isinstance(obj, dict), 'invalid record')
    return obj


def save(p, obj):
    path(str(p))
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix='.pending-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(obj, stream, ensure_ascii=False, allow_nan=False, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, p)
        fd = os.open(p.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        Path(tmp).unlink(missing_ok=True)


def store():
    root = path(os.environ.get('CLAUDE_PLUGIN_DATA'), True) / 'teamdev-v1'
    return path(str(root), True)


@contextmanager
def lock(root, create=False, shared=False):
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory(str(root)), os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def index(root, kind, key):
    return root / (kind + '-' + digest(key) + '.json')


def owner(s):
    return {k: s[k] for k in ('schema', 'task_dir', 'task_id', 'session_id', 'session_generation', 'workspace')}


def indexes(root, s):
    return [index(root, k, s[k]) for k in ('session_id', 'workspace', 'task_dir')]


def registered(root, s):
    check(s['data_root'] == str(root) and s['data_identity'] == identity(root), 'plugin data changed')
    for p in indexes(root, s):
        check(load(p) == owner(s), 'inconsistent ownership; reconcile before continuing')


def read_state(task):
    s = load(task / '.runtime' / 'state.json')
    checksum = s.pop('checksum')
    check(s['schema'] == 1 and checksum == digest(s) and s['task_dir'] == str(task)
          and s['phase'] in set(NEXT) | END, 'unknown or damaged control record')
    check(s['task_identity'] == identity(task) and s['workspace_identity'] == identity(directory(s['workspace'])),
          'task or workspace identity changed')
    return s


def clock():
    boot = str(uuid.UUID(Path('/proc/sys/kernel/random/boot_id').read_text().strip()))
    return boot, positive(time.monotonic())


def current(s, boot, now):
    check(boot == s['boot_id'] and now >= s['updated'], 'clock changed; freeze and reconcile manually')


def initial(root, task, session, workspace, boot):
    check(re.fullmatch(r'[a-z][a-z0-9-]*-[a-z0-9]+', task.name), 'expected short English task name and suffix')
    check(task not in workspace.parents and task != workspace and task not in root.parents and task != root
          and root not in task.parents, 'invalid task root')
    s = dict(schema=1, revision=0, task_id=uuid.uuid4().hex, task_dir=str(task), workspace=str(workspace),
             workspace_identity=identity(workspace), data_root=str(root), data_identity=identity(root),
             session_id=session, session_generation=1, phase='requirements', unit=None, approval=None,
             boot_id=boot, monitor_generation=0, monitor=None, monitor_failures=0, pending={}, history={},
             roles={}, retired=[], generations={r: 1 for r in ROLES}, retries={}, recoveries={}, protected=[], main_files={},
             route_checks=[], events=[], plan_handed_off=False, frozen_tests=None)
    for p in indexes(root, s):
        check(not path(str(p)).exists(), 'session, workspace or task already registered')
    task.mkdir(mode=0o700, parents=True, exist_ok=False)
    s['task_identity'] = identity(task)
    (task / '.runtime').mkdir(mode=0o700)
    return s


def observation(root, session, agent):
    return index(root, 'observed', [session, agent])


def observed(root, session, agent, role):
    check(load(observation(root, session, agent)) == dict(session_id=session, agent_id=agent, agent_type=role),
          'missing or conflicting observation')


def observe(e):
    check(e['hook_event_name'] == 'SubagentStart' and e['agent_type'] in ROLES, 'unexpected observation')
    root, session, agent = store(), text(e['session_id']), text(e['agent_id'])
    with lock(root, create=True):
        p = observation(root, session, agent)
        if p.exists():
            observed(root, session, agent, e['agent_type'])
        else:
            save(p, dict(session_id=session, agent_id=agent, agent_type=e['agent_type']))
    context = 'teamdev: read-only until bound and dispatched; session_id=' + session + '; agent_id=' + agent
    return {'hookSpecificOutput': {'hookEventName': 'SubagentStart', 'additionalContext': context}}


def project_file(s, p):
    check(Path(s['workspace']) in p.parents and Path(s['task_dir']) not in p.parents
          and Path(s['data_root']).parent not in p.parents and '.git' not in p.parts
          and '.runtime' not in p.parts, 'not an eligible project file')
    return str(p.relative_to(s['workspace']))


def permitted(s, role, rid, raw):
    p = path(raw)
    task = Path(s['task_dir'])
    if task not in p.parents:
        name = project_file(s, p)
        check(role in {AUTHOR, DEV}, 'project file not owned by this role')
        if role == DEV:
            check(raw not in s['protected'] and not TEST.search(name), 'protected test asset')
            check(s['frozen_tests'], 'missing frozen test evidence')
        else:
            check(raw in s['protected'], 'test asset not registered')
        return
    rel = str(p.relative_to(task))
    if role == 'main':
        check(p.suffix == '.md' and p.relative_to(task).parts[0] not in
              {'.runtime', 'verification', 'reviews', 'research', 'issues', 'architecture.md'}
              and (rel != 'tasks.md' or s['plan_handed_off']), 'not a Main document')
        return
    if role in REVIEWS:
        pattern = rf'reviews/{SEGMENT}/{REVIEWS[role]}\.md'
    else:
        pattern = {ARCH: r'architecture\.md|research/.+', PLANNER: r'tasks\.md',
                   AUTHOR: rf'issues/{SEGMENT}/decision-{SEGMENT}\.md',
                   DEV: rf'issues/{SEGMENT}/question\.md', CODE: rf'reviews/code-{SEGMENT}\.md',
                   RUNNER: rf'verification/{re.escape(rid)}/.+\.md'}[role]
    check(re.fullmatch(pattern, rel), 'not a role deliverable')


def grants(s, role, rid, files):
    check(isinstance(files, list), 'expected exact file list')
    grants = {}
    for raw in files:
        permitted(s, role, rid, raw)
        p = Path(raw)
        parent = next(a for a in p.parents if a.exists())
        grants[raw] = [str(parent), identity(parent)]
    return grants


def stamp(s, files):
    check(isinstance(files, list) and files, 'missing explicit artifact inventory')
    manifest = {}
    for raw in files:
        p = path(raw)
        if Path(s['task_dir']) not in p.parents:
            project_file(s, p)
        check('.runtime' not in p.parts, 'control records are not artifacts')
        manifest[raw] = hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None
    return dict(files=manifest, fingerprint=digest(manifest))


def phase(s, a):
    old, new = s['phase'], a['phase']
    check(not s['pending'] and not s['route_checks'] and not s['recoveries'], 'unresolved requests or routes')
    check(new in NEXT[old] or new in {'requirements', 'design'}, 'invalid phase transition')
    evidence = text(a['evidence'])
    check(new in WORK or not s['monitor'], 'stop monitoring before a human gate or summary')
    if new in {'requirements', 'design'}:
        s.update(approval=None, frozen_tests=None, unit=None)
    if new == 'plan':
        s.update(approval=text(a['approval']), plan_handed_off=False)
    if new == 'baseline':
        s['plan_handed_off'] = True
    if new == 'test':
        s.update(unit=segment(a['unit']), frozen_tests=None)
    if old == 'red' and new in {'verify', 'develop'}:
        check(s['protected'], 'missing test inventory')
        s['frozen_tests'] = stamp(s, s['protected'])
        check(any(s['frozen_tests']['files'].values()), 'missing test assets')
    if new in {'develop', 'verify', 'final'}:
        check(s['frozen_tests'] and stamp(s, s['protected']) == s['frozen_tests'], 'frozen tests changed')
    s['events'].append(dict(phase=new, evidence=evidence, approval=s['approval'], unit=s['unit']))
    s.update(phase=new, main_files={})


def live(s, now):
    m = s['monitor']
    check(m and m.get('ready') and now < m['expires'], 'no current ready monitor')


def monitor(s, a, now):
    action, m = a['action'], s['monitor']
    if action == 'monitor-start':
        check(s['phase'] in WORK, 'no monitoring during human gates or summary')
        check(not m and s['monitor_failures'] <= 1, 'monitor active or restart limit reached')
        check(not any(q['deadline'] is not None and now >= q['deadline'] and not q.get('frozen')
                      for q in s['pending'].values()), 'reconcile overdue requests first')
        s['monitor_generation'] += 1
        s['monitor'] = dict(started=now, ready=False, ready_deadline=now + 30)
        return
    check(m and a['monitor_generation'] == s['monitor_generation'], 'stale monitor event')
    if action == 'monitor-ready':
        expires = m['started'] + positive(a['duration'])
        check(not m['ready'] and now < m['ready_deadline'] and now < expires <= m['started'] + 1800,
              'invalid ready window or monitor duration')
        m.update(ready=True, expires=expires, task_id=text(a['task_id']), timer_id=text(a['timer_id']))
    elif action in {'monitor-stop', 'monitor-failed'}:
        s['events'].append(dict(monitor=m, event=action, evidence=text(a['evidence'])))
        s['monitor'] = None
        if action == 'monitor-failed':
            s['monitor_failures'] += 1
    else:
        raise Invalid('unknown monitor action')


def request(s, a):
    rid, role = segment(a['request_id']), a['role']
    mode = a['mode']
    check('.' not in rid and rid not in s['history'] and rid not in s['pending'] and role in ROLES,
          'invalid role or request identifier')
    check(s['phase'] in WORK and mode in {'ready', 'work', 'consult-readonly', 'check-route'},
          'invalid request mode or phase')
    check(not any(q.get('frozen') for q in s['pending'].values()), 'reconcile frozen requests first')
    check((role in s['roles']) == (mode != 'ready'), 'expected read-only startup or existing binding')
    if role in s['recoveries']:
        check(a['step'] == s['recoveries'][role]['step'], 'use the unresolved logical step')
    if s['route_checks']:
        check(s['phase'] == 'review' and role in s['route_checks'] and mode in {'ready', 'check-route'},
              'only read-only route recovery is allowed')
    else:
        check(mode != 'check-route' and role in WORK[s['phase']], 'role not allowed in this phase')
    if s['pending']:
        check(role in REVIEWS and mode in {'work', 'ready'} and all(
            q['role'] in REVIEWS and q['role'] != role and q['mode'] in {'work', 'ready'}
            for q in s['pending'].values()), 'role or team busy')
    q = dict(role=role, mode=mode, generation=s['generations'][role], agent_id=s['roles'].get(role),
             step=segment(a['step']), input_id=text(a['input_id']), phase=s['phase'], unit=s['unit'],
             # Keep the monitor's numeric deadline inactive until actual dispatch.
             acked=False, dispatched=None, deadline=sys.float_info.max, progress=[], files={}, session_id=s['session_id'])
    if mode == 'consult-readonly':
        check(role in REVIEWS and ARCH in s['roles'], 'consult requires a reviewer and architect')
        q.update(peer_id=s['roles'][ARCH], peer_generation=s['generations'][ARCH], frozen_review=text(a['evidence']))
    if mode == 'work':
        q['files'] = grants(s, role, rid, a['files'])
    else:
        check(not a.get('files'), 'read-only request')
    s['pending'][rid] = q


def match(q, a):
    check(all(q[k] == a[k] for k in ('role', 'agent_id', 'generation', 'input_id')),
          'stale or mismatched request identity')


def freeze(q, reason, now):
    if not q.get('frozen'):
        q.update(frozen=reason, stop_deadline=now + 60)
        if 'command' in q:
            q['stopped_command'] = q.pop('command')


def unique_fields(pairs):
    fields = dict(pairs)
    check(len(fields) == len(pairs), 'ambiguous receipt identity')
    return fields


def receipt(s, q, rid, command):
    p = Path(s['task_dir']) / 'verification' / rid / (command['id'] + '.json')
    try:
        raw = path(str(p)).read_bytes()
    except FileNotFoundError:
        return None, 'missing'
    fingerprint = hashlib.sha256(raw).hexdigest()
    try:
        r = json.loads(raw.decode('utf-8'), object_pairs_hook=unique_fields)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, fingerprint
    # A conflicting or ambiguous identity is never an overridable parse error.
    expected = dict(version=1, task=s['task_dir'], request_id=rid, generation=q['generation'],
                    command_id=command['id'], boot_id=s['boot_id'], command_sha256=digest(command))
    check(isinstance(r, dict) and all(type(r.get(k)) is type(v) and r[k] == v for k, v in expected.items()),
          'command receipt mismatch')
    return r, fingerprint


def manual_receipt(s, q, a, command, r, fingerprint, boot, confirmation):
    match(q, a)
    check(a['boot_id'] == s['boot_id'] and a['command_sha256'] == digest(command)
          and a['receipt_sha256'] == fingerprint and a['process_state'] == 'absent',
          'unconfirmed execution identity or process inventory')
    condition = 'missing' if fingerprint == 'missing' else 'damaged'
    if r is not None:
        check(r.get('group_empty') is not False, 'unresolved descendants')
        if r.get('status') in {'starting', 'running'}:
            condition = r['status']
        for key in ('executor', 'child'):
            if key not in r and not (condition == 'running' or (condition == 'starting' and key == 'executor')):
                continue
            proc = r.get(key)
            check(isinstance(proc, dict) and all(type(proc.get(k)) is int and proc[k] > 0
                  for k in ('pid', 'start_ticks')), 'unconfirmed process identity')
            if boot == s['boot_id']:
                # Even PID reuse needs independent resolution; never signal a recorded PID.
                try:
                    os.stat('/proc/' + str(proc['pid']))
                except FileNotFoundError:
                    continue
                raise Invalid('recorded process still present or PID reused')
    return dict(receipt_condition=condition, receipt_sha256=fingerprint, command_sha256=digest(command),
                boot_id=s['boot_id'], identity_audit=text(a['identity_audit']), process_audit=text(a['process_audit']),
                process_state='absent', user_confirmation=text(confirmation))


def proof(s, q, a, manual_boot=None, confirmation=None):
    result = dict(terminal=text(a['terminal']), side_effects=text(a['side_effects']))
    if manual_boot and 'task_id' not in q:
        result['process_audit'] = text(a['process_audit'])
    else:
        check(a['task_id'] == q['task_id'], 'host task mismatch')
    command = q.get('command') or q.get('stopped_command')
    if command:
        check(a['command_id'] == command['id'], 'wrong command exit evidence')
        result.update(command_exit=text(a['command_exit']), no_writers=text(a['no_writers']))
        r, fingerprint = receipt(s, q, a['request_id'], command)
        if (r and r.get('status') in {'exited', 'cancelled', 'revoked', 'timed_out', 'residual'}
                and r.get('group_empty') is True and type(r.get('exit_code')) is int):
            result['receipt_sha256'] = digest(r)
        else:
            check(manual_boot, 'missing command or descendant exit proof')
            result.update(manual_receipt(s, q, a, command, r, fingerprint, manual_boot, confirmation))
    return result


def archive(s, rid, outcome, evidence):
    q = s['pending'].pop(rid)
    q.update(outcome=outcome, evidence=evidence)
    s['history'][rid] = q
    recovery = s['recoveries'].get(q['role'])
    if recovery and (outcome in {'complete', 'blocked', 'need-info'} or
                     (outcome == 'bound' and recovery['mode'] == 'ready')):
        del s['recoveries'][q['role']]
    if q['mode'] == 'consult-readonly' and q['dispatched'] is not None:
        s['route_checks'] = [ARCH]
    elif q['mode'] == 'check-route' and outcome == 'complete':
        s['route_checks'].remove(q['role'])


def retire(s, role):
    if role in s['roles']:
        s['retired'].append(s['roles'].pop(role))
    s['generations'][role] += 1


def retry(s, q, rebuild):
    if q['mode'] in {'work', 'ready', 'check-route'}:
        s['recoveries'].setdefault(q['role'], dict(step=q['step'], mode=q['mode']))
    counts = s['retries'].setdefault(q['role'], {}).setdefault(q['step'], dict(restores=0, rebuilds=0))
    if rebuild:
        check(counts['rebuilds'] < 2, 'role rebuild limit reached')
        counts['rebuilds'] += 1
    else:
        check(not counts['restores'] and q['agent_id'], 'original role already retried or not bound')
        counts['restores'] += 1


def authorize(s, q, a):
    check(q['role'] == RUNNER and q['mode'] == 'work' and 'command' not in q,
          'expected a runner request without a command')
    c = a['command']
    check(set(c) == {'id', 'argv', 'cwd', 'timeout'}, 'invalid command fields')
    segment(c['id'])
    positive(c['timeout'])
    check(isinstance(c['argv'], list) and c['argv'] and all(text(x) for x in c['argv']), 'invalid command argv')
    cwd = directory(c['cwd'])
    check(Path(s['workspace']) in (cwd, *cwd.parents), 'command outside workspace')
    q.update(command=c, stop_method=text(a['stop_method']))


def update_request(root, s, a, now):
    action, rid = a['action'], segment(a['request_id'])
    check(rid in s['pending'], 'request not pending')
    q = s['pending'][rid]
    role = q['role']
    if action == 'withdraw':
        check(q['dispatched'] is None, 'cannot withdraw dispatched work')
        archive(s, rid, 'withdrawn', text(a['evidence']))
        return
    if action == 'freeze':
        check(q['dispatched'] is not None, 'withdraw undispatched work instead')
        freeze(q, text(a['evidence']), now)
        return
    if action == 'launched':
        check(q['dispatched'] is not None and 'task_id' not in q, 'unexpected host task')
        q['task_id'] = text(a['task_id'])
        return
    if action == 'exit':
        check(q.get('frozen') and 'exit' not in q, 'freeze before certifying exit')
        if q['mode'] == 'ready' and a.get('agent_id'):
            agent = text(a['agent_id'])
            observed(root, s['session_id'], agent, role)
            check(agent not in s['roles'].values(), 'conflicting identity')
            s['retired'].append(agent)
        q['exit'] = proof(s, q, a)
        if q.get('peer_id'):
            q['peer_exit'] = text(a['peer_exit'])
        if s['phase'] == 'cancelled':
            archive(s, rid, 'cancelled', q['exit'])
        return
    if action == 'end-consult':
        check(q['mode'] == 'consult-readonly' and 'exit' in q and 'peer_exit' in q,
              'both consultation endpoints must have exited')
        archive(s, rid, 'blocked', text(a['evidence']))
        return
    if action in {'restore', 'rebuild'}:
        check('exit' in q and a['not_cancelled'] is True, 'verified non-cancelled exit required')
        check(q['mode'] != 'consult-readonly', 'reconcile both consultation endpoints first')
        if action == 'rebuild' and q['agent_id']:
            check(s['retries'].get(role, {}).get(q['step'], {}).get('restores'), 'try the original identity first')
        retry(s, q, action == 'rebuild')
        archive(s, rid, action, text(a['evidence']))
        if action == 'rebuild':
            retire(s, role)
        return
    check(not q.get('frozen') and q['phase'] == s['phase'], 'frozen or obsolete request')
    if action == 'authorize-command':
        if q['dispatched'] is not None:
            live(s, now)
        authorize(s, q, a)
        return
    if action == 'add-files':
        check(q['mode'] == 'work', 'read-only request')
        q['files'].update(grants(s, role, rid, a['files']))
        return
    if action == 'dispatched':
        live(s, now)
        check(q['dispatched'] is None, 'already dispatched')
        q.update(dispatched=now, deadline=now + 120)
        return
    check(q['dispatched'] is not None and 'task_id' in q, 'missing dispatch or host task id')
    if action == 'bind':
        check(q['mode'] == 'ready' and q['agent_id'] is None, 'expected read-only readiness')
        agent = text(a['agent_id'])
        check(agent not in s['retired'] and agent not in s['roles'].values(), 'retired or reused identity')
        observed(root, s['session_id'], agent, role)
        q['agent_id'] = agent
        match(q, a)
        s['roles'][role] = agent
        q.update(acked=True, ack_time=now)
        archive(s, rid, 'bound', text(a['evidence']))
        return
    match(q, a)
    check(q['mode'] != 'ready', 'readiness requires binding')
    evidence = text(a['evidence'])
    if action == 'finish':
        outcome = a['outcome']
        check(outcome in {'complete', 'blocked', 'need-info'}, 'invalid outcome')
        q['exit'] = proof(s, q, a)
        if q.get('peer_id'):
            q['peer_exit'] = text(a['peer_exit'])
        if q['mode'] == 'check-route' and outcome != 'complete':
            # Keep the failed request pending so a fresh ID cannot bypass the retry budget.
            freeze(q, evidence, now)
            q['route_failure'] = outcome
        else:
            archive(s, rid, outcome, evidence)
        return
    if action == 'ack':
        live(s, now)
        check(not q['acked'], 'already acknowledged')
        q.update(acked=True, ack_time=now, ack_evidence=evidence,
                 deadline=(q['dispatched'] if q.get('peer_id') else now) + 600)
        return
    check(q['acked'] and not q.get('peer_id'), 'no progress extension for this request')
    check(evidence != q['ack_evidence'] and not any(ev['evidence'] == evidence for ev in q['progress']),
          'duplicate progress')
    if action == 'grace':
        check(not q.get('grace') and now >= q['deadline'] and 'command' not in q, 'no diagnostic grace available')
        q['grace'] = True
    elif action == 'checkpoint':
        check('command' in q, 'no authorized command')
        record, _ = receipt(s, q, rid, q['command'])
        check(record, 'missing or damaged command receipt')
        hard = positive(record['deadline'])
        check(record['status'] == 'running' and now < hard <= now + q['command']['timeout']
              and hard == q.setdefault('hard_deadline', hard), 'invalid or changed command deadline')
    else:
        check(action == 'progress' and 'command' not in q, 'expected progress or command checkpoint')
    deadline = now + (positive(a['seconds']) if action == 'checkpoint' else 600)
    q['deadline'] = min(deadline, q.get('hard_deadline', deadline))
    q['progress'].append(dict(time=now, evidence=evidence, deadline=q['deadline']))


def reconcile(root, s, a, session, boot, now):
    closing = a['action'] == 'archive-cancelled'
    check(closing == (s['phase'] == 'cancelled'), 'only a cancelled task may be archived without resuming')
    check(a['previous_session_id'] == s['session_id'] and a['workspace'] == s['workspace'], 'wrong previous owner')
    check(closing or session != s['session_id'] or boot != s['boot_id'] or now < s['updated'],
          'expected a new session or clock')
    check(not path(str(index(root, 'session_id', session))).exists() or session == s['session_id'],
          'new session already in use')
    record = dict(action=a['action'], previous_session=s['session_id'], previous_boot=s['boot_id'],
                  previous_monitor=s['monitor'], owner_exit=text(a['owner_exit']), evidence=text(a['evidence']))
    if closing:
        record.update(auditor=session, user_confirmation=text(a['user_confirmation']))
    for rid, q in list(s['pending'].items()):
        if q['dispatched'] is not None:
            ex = a['exits'][rid]
            check(ex['request_id'] == rid and (closing or ex['not_cancelled'] is True), 'missing manual exit evidence')
            q['exit'] = proof(s, q, ex, boot, a.get('user_confirmation'))
            if q.get('peer_id'):
                q['peer_exit'] = text(ex['peer_exit'])
            if not closing:
                retry(s, q, True)
        archive(s, rid, 'cancelled' if closing else 'manual-resume', record['evidence'])
    s['events'].append(record)
    if closing:
        # Release only the old owner's indexes. Never bind or grant the auditing session.
        change(root, s, {'action': 'close'}, now)
        s['boot_id'] = boot
        return
    for role in ROLES:
        retire(s, role)
    s.update(session_id=session, session_generation=s['session_generation'] + 1, boot_id=boot,
             monitor_generation=s['monitor_generation'] + 1, monitor=None, main_files={})


def change(root, s, a, now):
    action = a['action']
    if action == 'phase':
        phase(s, a)
    elif action == 'main-files':
        s['main_files'] = grants(s, 'main', '', a['files'])
    elif action == 'protect':
        check(s['phase'] in {'baseline', 'test'}, 'open the test phase first')
        check(isinstance(a['files'], list) and a['files'], 'missing test assets')
        for raw in a['files']:
            project_file(s, path(raw))
            if raw not in s['protected']:
                s['protected'].append(raw)
    elif action.startswith('monitor-'):
        monitor(s, a, now)
    elif action == 'request':
        request(s, a)
    elif action == 'cancel':
        for rid, q in list(s['pending'].items()):
            if q['dispatched'] is None or 'exit' in q:
                archive(s, rid, 'cancelled', text(a['evidence']))
            else:
                freeze(q, text(a['evidence']), now)
        s['events'].append(dict(cancel=text(a['evidence']), monitor=s['monitor']))
        s.update(phase='cancelled', monitor=None, main_files={})
    elif action == 'close':
        check(not s['pending'] and not s['monitor'] and s['phase'] in {'summary', 'cancelled'},
              'close requires a finished task with no active work')
        for role in list(s['roles']):
            retire(s, role)
        s.update(phase='closed', main_files={})
    else:
        update_request(root, s, a, now)


def apply(a):
    action = text(a['action'])
    if action == 'candidates':
        base = path(a['base_dir'], True)
        check(base.parts[-2:] == ('maixdev', 'teamdev'), 'expected the confirmed teamdev documentation root')
        candidates = []
        for child in sorted(base.iterdir()) if base.exists() else []:
            if child.is_symlink() or not child.is_dir():
                continue
            record = path(str(child / '.runtime' / 'state.json'))
            if record.exists():
                candidates.append(str(child))
        return {'task_dirs': candidates}
    if action == 'observation':
        return load(observation(store(), text(a['session_id']), text(a['agent_id'])))
    task = path(a['task_dir'], True)
    if action in {'status', 'stamp'}:
        s = read_state(task)
        return s if action == 'status' else stamp(s, a['files'])
    session, root = text(a['session_id']), store()
    check(type(a['expected_revision']) is int, 'expected integer revision')
    with lock(root, create=action == 'init'):
        boot, now = clock()
        previous = None
        if action == 'init':
            check(a['expected_revision'] == 0, 'initial revision must be zero')
            s = initial(root, task, session, directory(a['workspace']), boot)
        else:
            s = read_state(task)
            registered(root, s)
            check(a['expected_revision'] == s['revision'], 'stale revision; reconcile before retrying')
            check(s['phase'] != 'closed' and (s['phase'] != 'cancelled'
                  or action in {'exit', 'launched', 'close', 'archive-cancelled'}), 'task closed or cancelled')
            if action in {'resume', 'archive-cancelled'}:
                previous = indexes(root, s)[0]
                reconcile(root, s, a, session, boot, now)
            else:
                check(session == s['session_id'], 'wrong session')
                current(s, boot, now)
                change(root, s, a, now)
        s.update(revision=s['revision'] + 1, updated=now)
        save(task / '.runtime' / 'state.json', dict(s, checksum=digest(s)))
        if action in {'init', 'resume'}:
            for p in indexes(root, s):
                save(p, owner(s))
            if previous and previous != indexes(root, s)[0]:
                previous.unlink()
        elif action in {'close', 'archive-cancelled'}:
            for p in indexes(root, s):
                p.unlink()
        return s


def edit(e):
    check(e['hook_event_name'] == 'PreToolUse', 'unexpected edit event')
    if e.get('tool_name') not in {'Write', 'Edit'}:
        return
    role, agent, session = e.get('agent_type'), e.get('agent_id'), e.get('session_id')
    managed = role in ROLES
    check(managed or not isinstance(role, str) or not role.startswith((PREFIX, 'teamdev-')), 'unknown teamdev role')
    main = not role and not agent
    if managed:
        text(agent)
        text(session)
    try:
        root = store()
        idx = index(root, 'session_id', text(session))
    except (Invalid, OSError):
        if managed:
            raise
        return
    if not managed and not main and agent:
        marker = observation(root, session, agent)
        check(not marker.is_symlink() and not marker.exists(), 'conflicting observed identity')
    if not managed and not idx.exists() and not idx.is_symlink():
        return
    with lock(root, shared=True):
        s = read_state(directory(load(idx)['task_dir']))
        if not managed and not main:
            check(not agent or (agent not in s['roles'].values() and agent not in s['retired']),
                  'conflicting bound identity')
            return
        registered(root, s)
        check(s['session_id'] == session and s['phase'] not in END, 'not the active session')
        boot, now = clock()
        current(s, boot, now)
        if main:
            role, rid, files = 'main', '', s['main_files']
        else:
            observed(root, session, agent, role)
            check(s['roles'].get(role) == agent and agent not in s['retired'], 'unbound or retired identity')
            live(s, now)
            matches = [(k, v) for k, v in s['pending'].items() if v['role'] == role]
            check(len(matches) == 1 and role in WORK.get(s['phase'], set()), 'no current role request')
            rid, q = matches[0]
            check(q['mode'] == 'work' and not q.get('frozen') and q['acked'] and q['agent_id'] == agent
                  and q['generation'] == s['generations'][role] and q['phase'] == s['phase']
                  and not s['route_checks'], 'read-only or stale request')
            files = q['files']
            if role == DEV:
                # A new alias from a frozen path can also expose an allowed source file.
                for protected, fingerprint in s['frozen_tests']['files'].items():
                    check(path(protected).exists() == (fingerprint is not None), 'frozen path changed')
        raw = text(e['tool_input']['file_path'])
        if not os.path.isabs(raw):
            raw = str(directory(e['cwd']) / raw)
        permitted(s, role, rid, raw)
        check(raw in files, 'outside exact write list')
        ancestor, anchor = files[raw]
        check(identity(directory(ancestor)) == anchor, 'write parent changed')


def main():
    command = sys.argv[1] if len(sys.argv) == 2 else None
    try:
        result = {'observe': observe, 'apply': apply, 'hook': edit}[command](json.load(sys.stdin))
        if result is not None:
            print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 0
    except Exception as error:
        reason = str(error) if isinstance(error, Invalid) else 'invalid input or record (' + type(error).__name__ + ')'
        if command == 'hook':
            print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                                     'permissionDecisionReason': 'teamdev: ' + reason}}))
            return 0
        print('teamdev: ' + reason, file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
