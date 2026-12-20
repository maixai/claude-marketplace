#!/usr/bin/env python3
"""Teamdev control record, identity observation and Write/Edit preflight."""

from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
import hashlib
import importlib.util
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
VERIFICATION = {'baseline', 'red', 'verify', 'final'}
PREFLIGHT = ContextVar('preflight', default=None)
COMMON = {'action', 'task_dir', 'session_id', 'expected_revision'}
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


# Isolated CLI mode must never resolve a helper from the workspace.
_progress_spec = importlib.util.spec_from_file_location(
    'teamdev_progress', path(str(Path(__file__).resolve().with_name('progress.py'))))
progress = importlib.util.module_from_spec(_progress_spec)
_progress_spec.loader.exec_module(progress)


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
    obj = json.loads(path(str(p)).read_text(encoding='utf-8'), object_pairs_hook=unique_fields)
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
        check(digest(load(p)) == digest(owner(s)), 'inconsistent ownership; reconcile before continuing')


def read_state(task):
    s = load(task / '.runtime' / 'state.json')
    checksum = s.pop('checksum')
    check(type(s['schema']) is int and s['schema'] in (1, 2) and checksum == digest(s)
          and s['task_dir'] == str(task) and s['phase'] in set(NEXT) | END, 'unknown or damaged control record')
    if 'progress' in s:
        p = s['progress']
        check(s['schema'] == 2 and type(p['version']) is int and p['version'] == 1
              and type(p['revision']) is int and 0 <= p['revision'] <= s['revision']
              and isinstance(p['completed'], dict) and isinstance(p['units'], list)
              and (s['phase'] not in {'baseline', 'test', 'red', 'develop', 'verify', 'final', 'code-review', 'summary'}
                   or p['units'] and s['plan_handed_off']), 'invalid task progress record')
    legacy = {'command', 'stopped_command'}
    batch = {'batch', 'stopped_batch', 'batch_sha256', 'interaction', 'supplements'}
    for q in s['pending'].values():
        check(not (legacy if s['schema'] == 2 else batch).intersection(q), 'mixed request versions')
        for key in ('batch', 'stopped_batch'):
            if key in q and 'privilege' in q[key]:
                check(q[key]['task_dir'] == str(task) and digest(q[key]) == q['batch_sha256'],
                      'privileged batch binding changed')
                batch_privilege(q[key])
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
    s = dict(schema=2, revision=0, phase_revision=None, scope=None, plan=None, units=[], exemptions={},
             baseline_taken=False, task_id=uuid.uuid4().hex, task_dir=str(task), workspace=str(workspace),
             workspace_identity=identity(workspace), data_root=str(root), data_identity=identity(root),
             session_id=session, session_generation=1, phase='requirements', unit=None, approval=None,
             boot_id=boot, monitor_generation=0, monitor=None, monitor_failures=0, pending={}, history={},
             roles={}, retired=[], generations={r: 1 for r in ROLES}, retries={}, recoveries={}, protected=[], main_files={},
             route_checks=[], events=[], plan_handed_off=False, frozen_tests=None,
             progress=dict(version=1, revision=0, units=[], completed={}, invalidated=[], prior_plans=[]))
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
            if s['schema'] == 2 and s['unit'] in s['exemptions']:
                check(raw in s['exemptions'][s['unit']]['files'], 'outside approved documentation scope')
            check(raw not in s['protected'] and not TEST.search(name), 'protected test asset')
            check(s['frozen_tests'], 'missing frozen test evidence')
        else:
            check(raw in s['protected'], 'test asset not registered')
        return
    rel = str(p.relative_to(task))
    if role == 'main':
        check(p.suffix == '.md' and p.relative_to(task).parts[0] not in
              {'.runtime', 'verification', 'reviews', 'research', 'issues', 'architecture.md'}
              and (rel != 'tasks.md' or ('progress' not in s and s['plan_handed_off']))
              and not (rel == 'summary.md' and 'F04' in s.get('progress', {}).get('completed', {})),
              'not a Main document')
        return
    if role == RUNNER and s['schema'] == 2:
        check(rel == f"verification/{rid}/{s['phase']}.md", 'expected the exact phase report')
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


def marker(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def track(p, folder=False):
    path(str(p), folder)
    try:
        info = p.lstat()
    except FileNotFoundError:
        value = None
    else:
        value = marker(info)
    seen = PREFLIGHT.get()
    if seen is not None:
        check(seen.setdefault((p, folder), value) == value, 'artifact changed during preflight')
    return value


def evidence_metadata(info, privilege, mode):
    check((info.st_uid, info.st_gid) == (privilege['uid'], privilege['gid'])
          and stat.S_IMODE(info.st_mode) == mode, 'unsafe privileged evidence metadata')


def artifact(p, read=False, privilege=None):
    """Bind exact bytes and file identity; never hold the ownership lock while hashing."""
    expected = track(p)
    if expected is None:
        return None, None
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(fd)
        check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and marker(info) == expected,
              'artifact identity changed')
        if privilege:
            evidence_metadata(info, privilege, 0o600)
        h = hashlib.sha256()
        raw = stream.read() if read else None
        if read:
            h.update(raw)
        else:
            for block in iter(lambda: stream.read(131072), b''):
                h.update(block)
        check(marker(os.fstat(fd)) == expected, 'artifact changed while hashing')
    return h.hexdigest(), raw


def stamp(s, files):
    check(isinstance(files, list) and files, 'missing explicit artifact inventory')
    manifest = {}
    for raw in files:
        p = path(raw)
        if Path(s['task_dir']) not in p.parents:
            project_file(s, p)
        check('.runtime' not in p.parts, 'control records are not artifacts')
        manifest[raw] = artifact(p)[0]
    return dict(files=manifest, fingerprint=digest(manifest))


def fields(obj, names):
    check(isinstance(obj, dict) and set(obj) == set(names), 'unexpected or missing fields')


def unique(values, empty=False):
    check(isinstance(values, list) and (empty or values) and all(text(v) for v in values)
          and len(values) == len(set(values)), 'expected a unique, explicit list')
    return set(values)


def plan_checks(s):
    return {item['id']: item for item in s['plan']['checks']}


def plan_dirs(s, dirs):
    result = {}
    for raw in dirs:
        cwd = directory(raw)
        check(Path(s['workspace']) in (cwd, *cwd.parents), 'command outside workspace')
        result[raw] = list(track(cwd, True)[:2])
    return result


def current_plan(s):
    plan = s['plan']
    check(plan['files'] == stamp(s, list(plan['files']))['files']
          and plan['dirs'] == plan_dirs(s, plan['dirs']), 'phase inputs changed')
    if s['frozen_tests']:
        check(stamp(s, s['protected']) == s['frozen_tests'], 'frozen tests changed')


def enter_plan(s, a, new):
    plan = a['plan']
    fields(plan, ('input_id', 'files', 'dirs', 'checks', 'conditions'))
    text(plan['input_id'])
    text(plan['conditions'])
    files = unique(plan['files'])
    for raw in files:
        project_file(s, path(raw))
    check(set(s['protected']) <= files, 'missing protected files in verification plan')
    dirs = plan_dirs(s, unique(plan['dirs'], empty=True))
    items = plan['checks']
    check(isinstance(items, list), 'expected a check list')
    ids, cases, kinds = set(), set(), {}
    for item in items:
        fields(item, ('id', 'kind', 'command', 'cases'))
        cid, kind, cmd = text(item['id']), item['kind'], item['command']
        check(cid not in ids and kind in {'test', 'build', 'browser'}, 'invalid check identity')
        ids.add(cid)
        if kind == 'browser':
            check(cmd is None, 'unexpected browser command')
        else:
            check(dirs and kinds.setdefault(segment(cmd), kind) == kind, 'inconsistent command mapping')
        check(isinstance(item['cases'], list) and bool(item['cases']) == (kind == 'test'), 'invalid test list')
        for case in item['cases']:
            fields(case, ('suite', 'test', 'attempts'))
            key = cmd, text(case['suite']), text(case['test'])
            check(key not in cases and type(case['attempts']) is int and case['attempts'] > 0,
                  'duplicate case or invalid attempts')
            cases.add(key)
    scope = 'project' if new in {'baseline', 'final'} else 'unit'
    if scope == 'project':
        s['unit'] = None
    if new == 'baseline':
        check(not s['baseline_taken'], 'cannot recreate a pre-change baseline')
    if new == 'red' and s['unit'] in s['exemptions']:
        check(not items and set(s['exemptions'][s['unit']]['files']) <= files
              and s['pre_red_tests'] == stamp(s, s['protected']), 'invalid documentation exemption')
    else:
        check(items, 'missing mandatory checks')
    s.update(phase_revision=s['revision'] + 1, scope=scope,
             plan=dict(plan, files=stamp(s, plan['files'])['files'], dirs=dirs))


def context(s):
    return dict(phase_revision=s['phase_revision'], scope=s['scope'], unit=s['unit'],
                phase='final' if s['phase'] == 'code-review' else s['phase'],
                input_id=s['plan']['input_id'], plan_sha256=digest(s['plan']), input_stamp=digest(s['plan']['files']))


def sources(s):
    expected = context(s)
    return {rid: q for rid, q in s['history'].items() if q['role'] == RUNNER and q['mode'] == 'work'
            and q['outcome'] in {'complete', 'blocked', 'need-info'}
            and all(q.get(k) == v for k, v in expected.items())}


def check_history(s, rid, q):
    prior = q['exit']
    report = Path(q['report'])
    check(artifact(report)[0] == prior['report_sha256'], 'report changed')
    if 'batch' in q:
        check(inventory(report.parent, q['batch'])[0] == prior['inventory'], 'batch evidence changed')
        check(digest(q['batch']) == q['batch_sha256'], 'batch changed')
    return set(prior['usable'])


def gate(s, a):
    current_plan(s)
    checks = plan_checks(s)
    if not checks:
        exemption = s['exemptions'][s['unit']]
        check(s['phase'] == 'red' and a['phase'] == 'develop' and not a.get('batch_refs')
              and a['not_applicable'] == exemption['approval_ref']
              and s['pre_red_tests'] == stamp(s, s['protected']), 'unapproved exemption')
        return
    verify_refs(s, a['batch_refs'], checks)


def verify_refs(s, refs, checks):
    check(isinstance(refs, list) and refs, 'expected current batch references')
    if s['phase'] == 'code-review':
        check(refs == s['final_refs'], 'final references changed')
    current = sources(s)
    expected = {}
    for rid, q in current.items():
        usable = check_history(s, rid, q)
        if usable:
            expected[rid] = usable
    seen = set()
    for ref in refs:
        fields(ref, ('request_id', 'report_sha256', 'check_ids', 'decision_ref'))
        rid = segment(ref['request_id'])
        ids = unique(ref['check_ids'])
        check(text(ref['decision_ref']) and expected.pop(rid, None) == ids and not seen.intersection(ids)
              and ref['report_sha256'] == current[rid]['exit']['report_sha256'], 'invalid evidence reference')
        seen.update(ids)
    check(not expected and seen == set(checks), 'verification coverage incomplete')
    if s['phase'] == 'final':
        s['final_refs'] = refs


def baseline_ref(s):
    return dict(phase_revision=s['phase_revision'], plan_sha256=digest(s['plan']),
                input_stamp=digest(s['plan']['files']))


def reuse_baseline(s, a):
    anchor = s['baseline_ref']
    check(s['approval'] and text(a['scope_ref']) and digest(a['baseline_ref']) == digest(anchor)
          and a['batch_refs'] == s['baseline_refs'], 'missing or changed baseline reference')
    entries = [event for event in s['events'] if event.get('phase') == 'baseline'
               and event['phase_revision'] == anchor['phase_revision']]
    check(len(entries) == 1, 'missing original baseline plan')
    # The workspace may now contain implementation changes. Recheck the original
    # inputs against their sealed manifest, not against the post-change files.
    original = dict(s, phase='baseline', phase_revision=anchor['phase_revision'],
                    plan=entries[0]['plan'], unit=None, scope='project')
    check(baseline_ref(original) == anchor, 'baseline inputs changed')
    plan, checks = original['plan'], plan_checks(original)
    scope = a['baseline_scope']
    fields(scope, ('conditions', 'files', 'dirs', 'checks'))
    check(scope['conditions'] == plan['conditions'] and unique(scope['files']) <= set(plan['files'])
          and unique(scope['dirs'], empty=True) <= set(plan['dirs']) and isinstance(scope['checks'], list),
          'uncovered baseline scope')
    selected = unique([item['id'] for item in scope['checks']])
    for item in scope['checks']:
        check(item['id'] in checks and digest(item) == digest(checks[item['id']]), 'uncovered baseline check')
    verify_refs(original, a['batch_refs'], checks)
    for ref in a['batch_refs']:
        request = s['history'][ref['request_id']]
        needed = {checks[k]['command'] for k in selected.intersection(ref['check_ids'])}
        for cmd in request.get('batch', {}).get('commands', []):
            check(cmd['id'] not in needed or cmd['cwd'] in scope['dirs'], 'missing baseline command directory')
    s['plan_handed_off'] = True


def unresolved(s, rework=False):
    check(not s['pending'], 'unresolved requests')
    check(not s['route_checks'], 'unresolved route checks')
    if rework:
        check(s['schema'] == 2 and set(s['recoveries']) == {RUNNER}, 'expected a single runner recovery')
    else:
        check(not s['recoveries'], 'unresolved role recovery')


def frozen_assets(s):
    frozen = stamp(s, s['protected'])
    check(any(frozen['files'].values()), 'missing test assets')
    return frozen


def handoff(s, a, role):
    # A complete result from another entry, or one superseded by a later
    # blocked handoff, is not the current delivery, even for the same unit.
    work = {rid: q for rid, q in s['history'].items() if q['role'] == role and q['mode'] == 'work'
            and q.get('entry_revision') == s['progress']['entry_revision'] and q['dispatched'] is not None}
    rid = segment(a['request_id'])
    check(work and rid == max(work, key=lambda r: work[r]['finished_revision'])
          and work[rid]['outcome'] == 'complete', 'missing current complete handoff')
    q = work[rid]
    check(q['phase'] == s['phase'] and q['unit'] == s['unit'] and q['exit'] and q['files']
          and q['delivery'] == stamp(s, list(q['files'])), 'delivery changed or missing')
    return q


def summary_hash(s):
    fingerprint, raw = artifact(Path(s['task_dir']) / 'summary.md', True)
    check(raw and raw.decode('utf-8').strip(), 'missing or empty summary')
    return fingerprint


def check_decisions(s, entering=None):
    """Recheck sealed originals, but not pre-change inputs against later development."""
    p = s['progress']
    done = p['completed']
    for record in done.values():
        check(record['plan_revision'] == p['plan_revision'] and record['plan_sha256'] == p['plan_sha256']
              and record['approval'] == s['approval'], 'obsolete task decision')
        for ref in record.get('batch_refs', []):
            rid = ref['request_id']
            check_history(s, rid, s['history'][rid])
    if s['baseline_taken'] and s['plan_handed_off']:
        for ref in s['baseline_refs']:
            rid = ref['request_id']
            check_history(s, rid, s['history'][rid])
    if s['frozen_tests']:
        check(stamp(s, s['protected']) == s['frozen_tests'], 'frozen tests changed')
    if s['unit']:
        t1, t2, t3 = progress.tasks(s['unit'])
        if t2 in done:
            inputs = done[t2]['inputs']
            check(inputs == stamp(s, list(inputs['files'])), 'accepted implementation changed')
        if (s['phase'] == 'red' and t1 in done) or (s['phase'] == 'verify' and t3 in done):
            current_plan(s)
    if (entering or s['phase']) in {'final', 'code-review', 'summary'}:
        # A later unit can legitimately supersede a shared source file. Never
        # compare a pre-change RED manifest to the final implementation.
        delivered = {}
        for record in sorted(done.values(), key=lambda r: r['revision']):
            for raw in record.get('business', []):
                delivered[raw] = record['inputs']['files'][raw]
        if delivered:
            check(stamp(s, list(delivered))['files'] == delivered, 'accepted business files changed; reopen the unit')
    if 'F01' in done:
        current_plan(s)
    if 'F03' in done and 'request_id' in done['F03']:
        q = s['history'][done['F03']['request_id']]
        check(q['delivery'] == stamp(s, list(q['files'])), 'review changed')
    if 'F04' in done:
        check(summary_hash(s) == done['F04']['summary_sha256'], 'summary changed')


def task_complete(s, a):
    unresolved(s)
    p = s['progress']
    done, phase, unit = p['completed'], s['phase'], s['unit']
    item, decision = text(a['item']), text(a['decision'])
    check(s['approval'] and p['units'] and item not in done, 'unknown plan or already completed task')
    check_decisions(s)
    order = progress.tasks(unit) if unit else progress.FINAL
    check(item == next((k for k in order if k not in done), None), 'unexpected task order')
    extra = set()
    record = dict(phase=phase, unit=unit, revision=s['revision'] + 1, entry_revision=p['entry_revision'],
                  plan_sha256=p['plan_sha256'], plan_revision=p['plan_revision'], approval=s['approval'],
                  task_id=s['task_id'], session_generation=s['session_generation'], phase_revision=s['phase_revision'],
                  decision=decision, evidence=text(a['evidence']))
    if item.endswith('-T1') or item.endswith('-T3') or item == 'F01':
        expected = 'red' if item.endswith('-T1') else 'verify' if unit else 'final'
        check(phase == expected, 'wrong verification phase')
        exempt = phase == 'red' and not s['plan']['checks']
        check(decision == ('not-applicable' if exempt else 'pass'), 'explicit verification decision required')
        extra.add('not_applicable' if exempt else 'batch_refs')
        gate(s, dict(a, phase='develop' if exempt else phase))
        if phase == 'red':
            s['frozen_tests'] = frozen_assets(s)
            record['frozen_tests'] = s['frozen_tests']
        record['verification'] = context(s)
    elif item.endswith('-T2'):
        check(phase in {'red', 'develop'}, 'not an implementation handoff')
        if phase == 'red':
            check(decision == 'no-change' and s['plan']['checks'] and text(a['counterexample_ref']),
                  'counterexample required for direct verification')
            extra.add('counterexample_ref')
            inputs = list(s['plan']['files'])
        else:
            initial = p['develop_inputs']
            inputs = list(initial['files'])
            if decision == 'no-change':
                check(text(a['no_change_ref']) and stamp(s, inputs) == initial and not any(
                    q.get('entry_revision') == p['entry_revision'] and q['mode'] == 'work'
                    and q['dispatched'] is not None for q in s['history'].values()), 'unverified no-change decision')
                extra.add('no_change_ref')
            else:
                check(decision == 'pass', 'implementation approval required')
                q = handoff(s, a, DEV)
                business = [raw for raw in q['files'] if Path(s['workspace']) in Path(raw).parents
                            and Path(s['task_dir']) not in Path(raw).parents]
                check(business, 'missing business delivery')
                record['business'] = business
                inputs.extend(business)
                extra.add('request_id')
        record['inputs'] = stamp(s, inputs)
    else:
        check(decision == 'pass', 'explicit final approval required')
        if item == 'F02':
            check(phase == 'final', 'reconcile before code review')
        elif item == 'F03':
            check(phase in {'final', 'code-review'} and text(a['user_ref']), 'missing user decision')
            extra.add('user_ref')
            if phase == 'code-review':
                q = handoff(s, a, CODE)
                for raw in q['files']:
                    _, report = artifact(Path(raw), True)
                    check(report and report.decode('utf-8').strip(), 'missing or empty code review')
                text(a['resolution_ref'])
                extra.update(('request_id', 'resolution_ref'))
        else:
            check(phase == 'summary' and not s['monitor'] and a['summary_sha256'] == summary_hash(s),
                  'summary not ready for handoff')
            extra.add('summary_sha256')
            s['main_files'] = {}
    fields(a, COMMON | {'item', 'decision', 'evidence'} | extra)
    record.update({key: a[key] for key in extra})
    done[item] = record
    p['revision'] = record['revision']


def progress_phase(s, a, old, new):
    p = s['progress']
    p['entry_revision'] = s['revision'] + 1
    if not p['units']:
        return
    if new in {'requirements', 'design'}:
        progress.invalidate(s, a, start=0)
        s['plan_handed_off'] = False
        return
    if new == 'plan':
        p['prior_plans'].append({k: p[k] for k in ('plan_sha256', 'plan_revision', 'units')})
        p.update(units=[], completed={})
        for key in ('plan_sha256', 'plan_revision', 'before_sha256', 'before_marker', 'after_sha256', 'develop_inputs'):
            p.pop(key, None)
        return
    done = p['completed']
    unit = s['unit']
    if new == 'test':
        target = segment(a['unit'])
        if old in {'baseline', 'plan'} or (old == 'verify' and target != unit):
            check(target == progress.next_unit(p), 'expected the first unfinished unit')
            if old == 'verify':
                check(unit + '-T3' in done and done[unit + '-T3']['batch_refs'] == a['batch_refs'],
                      'current verification not accepted')
        else:
            check(target in {row['id'] for row in p['units']}, 'unplanned rework unit')
            progress.invalidate(s, a, target)
            s['frozen_tests'] = None
            return
    elif new == old and new in {'red', 'verify', 'final'}:
        progress.invalidate(s, a, unit, 3 if new == 'verify' else 1)
        if new == 'red':
            s['frozen_tests'] = None
    elif new == 'develop':
        target = segment(a['unit']) if old == 'final' else unit
        check(target + '-T1' in done, 'test development not accepted')
        if old == 'red':
            check(target + '-T2' not in done, 'reopen before changing a sealed implementation')
        else:
            progress.invalidate(s, a, target, 2)
        # A later unit may have created a previously absent protected file.
        # Preserve every asset that existed at T1; check_decisions also checks
        # the entire current freeze against disk, including the newer files.
        frozen = done[target + '-T1']['frozen_tests']['files']
        check(all(s['frozen_tests']['files'].get(raw) == value for raw, value in frozen.items() if value is not None),
              'accepted test assets changed; reopen tests')
        inputs = s['plan'] or p['develop_inputs']
        p['develop_inputs'] = stamp(s, list(inputs['files']))
    elif new == 'verify':
        check(unit + '-T2' in done, 'implementation not accepted')
        if old == 'red':
            check(a['counterexample_ref'] == done[unit + '-T2']['counterexample_ref'], 'counterexample changed')
    elif new == 'final':
        check(progress.next_unit(p) is None and done[unit + '-T3']['batch_refs'] == a['batch_refs'],
              'unfinished units or changed verification references')
    elif new in {'code-review', 'summary'}:
        check('F02' in done and done['F01']['batch_refs'] == a['batch_refs']
              and ('F03' in done) == (new == 'summary'), 'final decisions missing or changed')
    if old == 'red' and new in {'develop', 'verify'}:
        accepted = done[unit + '-T1']
        check(accepted.get('batch_refs') == a.get('batch_refs')
              and accepted.get('not_applicable') == a.get('not_applicable'), 'red references changed')
    check_decisions(s, entering=new)


def phase_v2(s, a, old, new):
    if 'not_applicable' in a:
        check(old == 'red' and new == 'develop' and not s['plan']['checks'], 'unexpected exemption')
    if new == old:
        check((new in VERIFICATION or ('progress' in s and new == 'develop'))
              and s['approval'] and text(a['reopen_ref']), 'invalid phase reopening')
        if new == 'baseline':
            current_plan(s)
    if new == 'plan':
        s.update(exemptions={}, first_unit=None, first_assets=None)
        check(isinstance(a.get('exemptions', []), list), 'expected a list of exemptions')
        for item in a.get('exemptions', []):
            fields(item, ('unit', 'files', 'approval_ref', 'preservation_ref'))
            unit = segment(item['unit'])
            check(unit not in s['exemptions'] and text(item['approval_ref']) and text(item['preservation_ref']),
                  'unapproved documentation scope')
            for raw in unique(item['files']):
                project_file(s, path(raw))
            s['exemptions'][unit] = item
        if s['exemptions']:
            s['first_unit'] = segment(a['first_unit'])
            if s['first_unit'] in s['exemptions']:
                for raw in unique(a['existing_tests']):
                    project_file(s, path(raw))
                s['first_assets'] = stamp(s, a['existing_tests'])
                check(any(s['first_assets']['files'].values()), 'no assets to freeze for the first unit')
    if ((old, new) in {('baseline', 'test'), ('red', 'develop'), ('red', 'verify'), ('verify', 'final'),
                       ('final', 'code-review'), ('final', 'summary'), ('code-review', 'summary')}
            or (old == 'verify' and new == 'test' and a['unit'] != s['unit'])):
        gate(s, a)
        if old == 'red' and new == 'verify':
            text(a['counterexample_ref'])
    if new == 'test':
        if old == 'baseline':
            s.update(baseline_ref=baseline_ref(s), baseline_refs=a['batch_refs'])
        elif old == 'plan':
            reuse_baseline(s, a)
        unit = segment(a['unit'])
        if old in {'baseline', 'plan'} and s.get('first_unit'):
            check(unit == s['first_unit'], 'unexpected first unit')
            if s['first_assets']:
                check(s['first_assets'] == stamp(s, s['protected']), 'missing approved test inventory')
        if old in ('final', 'code-review'):
            check(unit in s['units'], 'unknown rework unit')
        elif old in ('develop', 'red'):
            check(unit == s['unit'], 'cannot skip unit verification')
        if unit not in s['units']:
            s['units'].append(unit)
        s.update(baseline_taken=True, scope='unit', pre_red_tests=None)
        if unit in s['exemptions']:
            s['pre_red_tests'] = stamp(s, s['protected'])
            check(any(s['pre_red_tests']['files'].values()), 'no existing assets for documentation work')
    if old == 'final' and new == 'develop':
        check(segment(a['unit']) in s['units'], 'unknown rework unit')
        s.update(scope='unit', unit=a['unit'])
    if new in VERIFICATION:
        enter_plan(s, a, new)
    elif new not in ('code-review', 'summary'):
        s.update(plan=None, phase_revision=None)
        if new in ('requirements', 'design'):
            s['scope'] = None


def recovery_source(s, a):
    old, new = s['phase'], a['phase']
    rid = segment(a['recovery_request_id'])
    recovery = s['recoveries'][RUNNER]
    check(old in VERIFICATION and s['approval'] and text(a['reopen_ref'])
          and recovery['mode'] == 'work' and recovery.get('request_id', rid) == rid,
          'expected the original runner work recovery')
    target = a.get('unit', s['unit'])
    check((new == old and target == s['unit'])
          or (old == 'red' and new == 'test' and target == s['unit'])
          or (old == 'verify' and new in {'test', 'develop'} and target == s['unit'])
          or (old == 'final' and new in {'test', 'develop'} and target in s['units']),
          'runner recovery permits only same-entry reopening or upstream rework')

    # Legacy markers have no request ID. Never select by request name, or skip
    # a later dispatched failure just because its outcome or evidence is bad.
    work = {k: q for k, q in s['history'].items() if q['role'] == RUNNER and q['mode'] == 'work'
            and q['dispatched'] is not None}
    check(rid in work and all(type(q['finished_revision']) is int and 0 < q['finished_revision'] <= s['revision']
                              for q in work.values()), 'missing runner recovery history')
    q = work[rid]
    check(q['step'] == recovery['step'] and q['outcome'] in {'restore', 'rebuild', 'manual-resume'}
          and 'batch_sha256' in q and text(q['evidence']), 'obsolete or ambiguous runner recovery')
    for k, later in work.items():
        if k == rid or later['finished_revision'] < q['finished_revision']:
            continue
        # Only an audited non-start can leave an earlier recovery authoritative.
        check(later['finished_revision'] > q['finished_revision'] and later['outcome'] == 'abandoned-unstarted',
              'obsolete or ambiguous runner recovery')
        audit = later['unstarted']
        fields(audit, UNSTARTED_FIELDS | {'inventory'})
        entry = {key: later[key] for key in context(s)}
        check(audit['evidence'] == later['evidence']
              and audit['inventory'] == unstarted_inventory(s, k, later, audit, entry), 'changed non-start audit')
    counts = s['retries'][RUNNER][q['step']]
    check(type(counts['restores']) is int and 0 <= counts['restores'] <= 1
          and type(counts['rebuilds']) is int and 0 <= counts['rebuilds'] <= 2
          and counts['restores' if q['outcome'] == 'restore' else 'rebuilds'], 'missing recovery budget')

    # Reopened plans may differ. Trace the original evidence through each
    # explicit same-phase transition rather than rebinding it to the new plan.
    origin = q['phase_revision']
    entries = [e for e in s['events'] if e.get('phase_revision', 0) >= origin]
    check(entries and entries[0]['phase_revision'] == origin < q['finished_revision']
          and recovery.get('phase_revision', origin) == s['phase_revision'] == entries[-1]['phase_revision']
          and digest(entries[-1]['plan']) == digest(s['plan'])
          and all(e['phase'] == old and e['scope'] == s['scope'] and e['unit'] == s['unit']
                  and e['approval'] == s['approval'] for e in entries), 'recovery entry changed')
    for previous, entry in zip(entries, entries[1:]):
        check(entry['recovery_request_id'] == rid and text(entry['reopen_ref'])
              and previous['phase_revision'] == entry['previous_phase_revision'] < entry['phase_revision']
              and q['finished_revision'] < entry['phase_revision'], 'broken recovery chain')
    original = context(dict(s, plan=entries[0]['plan'], phase_revision=origin))
    spec = batch_binding(s, rid, q, original)
    current_plan(s)
    check_recovery_exit(s, q, spec)
    return rid


def check_recovery_exit(s, q, spec):
    prior = q['exit']
    report = Path(q['report'])
    files, records = inventory(report.parent, spec)
    check(prior['batch_sha256'] == q['batch_sha256'] and files == prior['inventory']
          and files[report.name] == prior['report_sha256'] and prior['usable'] == []
          and all(text(prior[k]) for k in ('terminal', 'command_exit', 'no_writers', 'side_effects')),
          'runner recovery exit or evidence changed')
    if q['outcome'] == 'manual-resume':
        audit_batch(q, prior, files, records, s['boot_id'], prior['user_confirmation'])
        if 'task_id' not in q:
            check(all(value is None for value in files.values()), 'execution traces without host registration')
        elif '.batch.json' not in records:
            # A sealed manual inventory permits rework, never a claim of non-execution.
            check(not q['progress'] and not any(v for k, v in files.items() if k != report.name),
                  'unresolved execution traces without a batch receipt')
    else:
        check(q.get('frozen') and '.batch.json' in records, 'missing verified frozen exit')
        if spec['boot_id'] == s['boot_id']:
            batch_result(q, files, records, clock()[1])
        else:
            # The sealed exit still binds these bytes; neither the old monotonic
            # clock nor its PID namespace can be rechecked after a reboot.
            validate_record(records['.batch.json'], receipt_keys(q), BATCH_KEYS, False)


def phase(s, a):
    old, new = s['phase'], a['phase']
    rework = 'recovery_request_id' in a
    unresolved(s, rework)
    if rework:
        rid = recovery_source(s, a)
        previous = s['phase_revision']
    check(new in NEXT[old] or new in {'requirements', 'design'}
          or ('progress' in s and old == new == 'develop')
          or (s['schema'] == 2 and new == old and old in VERIFICATION)
          or (s['schema'] == 2 and old == 'plan' and new == 'test' and s['baseline_taken']),
          'invalid phase transition')
    evidence = text(a['evidence'])
    check(new in WORK or not s['monitor'], 'stop monitoring before a human gate or summary')
    if 'progress' in s:
        progress_phase(s, a, old, new)
    if s['schema'] == 2:
        phase_v2(s, a, old, new)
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
        s['frozen_tests'] = frozen_assets(s)
    if new in {'develop', 'verify', 'final'}:
        check(s['frozen_tests'] and stamp(s, s['protected']) == s['frozen_tests'], 'frozen tests changed')
    event = dict(phase=new, evidence=evidence, approval=s['approval'], unit=s['unit'])
    if rework:
        event.update(recovery_request_id=rid, previous_phase_revision=previous)
        if new == old:
            s['recoveries'][RUNNER].update(request_id=rid, phase_revision=s['phase_revision'])
        else:
            del s['recoveries'][RUNNER]
    if s['schema'] == 2:
        event.update({k: a[k] for k in ('reopen_ref', 'counterexample_ref', 'not_applicable', 'batch_refs',
                                        'exemptions') if k in a})
        if old == 'plan' and new == 'test':
            event.update(baseline_ref=s['baseline_ref'], baseline_scope=a['baseline_scope'], scope_ref=a['scope_ref'])
        if new in VERIFICATION:
            event.update(phase_revision=s['phase_revision'], plan=s['plan'], scope=s['scope'])
    s['events'].append(event)
    s.update(phase=new, main_files={})


def live(s, now):
    m = s['monitor']
    check(m and m.get('ready') and now < m['expires'], 'no current ready monitor')


def monitor(s, a, now):
    action, m = a['action'], s['monitor']
    if action == 'monitor-reset':
        fields(a, COMMON | {'evidence', 'user_confirmation'})
        check(m is None and not s['pending'], 'active monitor or pending requests')
        s['events'].append(dict(event=action, previous_failures=s['monitor_failures'],
                                evidence=text(a['evidence']), user_confirmation=text(a['user_confirmation'])))
        s['monitor_failures'] = 0
        return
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
    if 'progress' in s:
        p = s['progress']
        sealed = {'red': 'T1', 'develop': 'T2', 'verify': 'T3', 'final': 'F01', 'code-review': 'F03'}.get(s['phase'])
        if sealed:
            item = s['unit'] + '-' + sealed if s['unit'] else sealed
            check(item not in p['completed'], 'task sealed; advance or reopen explicitly')
        q['entry_revision'] = p['entry_revision']
    if mode == 'consult-readonly':
        check(role in REVIEWS and ARCH in s['roles'], 'consult requires a reviewer and architect')
        q.update(peer_id=s['roles'][ARCH], peer_generation=s['generations'][ARCH], frozen_review=text(a['evidence']))
    if mode == 'work':
        q['files'] = grants(s, role, rid, a['files'])
    else:
        check(not a.get('files'), 'read-only request')
    if s['schema'] == 2 and role == RUNNER and mode == 'work':
        check(set(a) <= COMMON | {'role', 'mode', 'request_id', 'step', 'input_id', 'files', 'evidence',
                                  'interaction', 'supplements'}, 'unknown runner request field')
        check(len(a['files']) == 1 and q['input_id'] == s['plan']['input_id'], 'invalid report or input')
        report = path(a['files'][0])
        check(track(report) is None, 'report already exists')
        q.update(context(s), report=str(report), supplements=a.get('supplements', []))
        if 'interaction' in a:
            q['interaction'] = a['interaction']
            assign_checks(s, q, a['interaction'], interaction=True)
    else:
        check(not {'interaction', 'supplements'}.intersection(a), 'unexpected batch fields')
    s['pending'][rid] = q


def assign_checks(s, q, ids, interaction=False):
    current_plan(s)
    checks = plan_checks(s)
    selected = unique(ids)
    check(selected <= set(checks) and (not interaction or all(checks[k]['kind'] == 'browser' for k in selected)),
          'checks outside scope')
    previous = sources(s)
    # State objects are serialized with sorted keys. Use commit revisions for precedence.
    latest = {cid: rid for rid in sorted(previous, key=lambda r: previous[r]['finished_revision'])
              for cid in previous[rid]['checks']}
    overlaps = selected.intersection(latest)
    check(isinstance(q['supplements'], list) and (not q['supplements'] or overlaps == selected),
          'expected exact supplemental checks')
    for ref in q['supplements']:
        fields(ref, ('request_id', 'check_ids', 'reason'))
        rid = segment(ref['request_id'])
        old = previous.get(rid)
        covered = unique(ref['check_ids'])
        check(old and old['outcome'] in {'blocked', 'need-info'} and not old['exit'].get('unresolved')
              and text(ref['reason']) and old['step'] == q['step']
              and covered <= overlaps and all(latest[k] == rid for k in covered)
              and not covered.intersection(check_history(s, rid, old)), 'invalid supplemental checks')
        overlaps -= covered
    check(not overlaps, 'check already assigned; reconcile the original request')
    q['checks'] = ids


def batch_privilege(spec):
    if 'privilege' not in spec:
        return None
    privilege = spec['privilege']
    fields(privilege, ('mode', 'approval_ref', 'uid', 'gid'))
    check(privilege['mode'] == 'root' and text(privilege['approval_ref'])
          and all(type(privilege[k]) is int and 0 < privilege[k] < 2**32 - 1 for k in ('uid', 'gid')),
          'invalid batch privilege')
    task = directory(spec['task_dir'])
    track(task, True)
    check(task.lstat().st_uid == privilege['uid'], 'task owner changed')
    return privilege


def authorize_batch(s, q, a):
    optional = {'privilege'} & a.keys()
    fields(a, COMMON | optional | {'request_id', 'checks', 'commands', 'batch_budget', 'host_timeout',
                                   'stop_method', 'effects_ref'})
    if optional:
        fields(a['privilege'], ('mode', 'approval_ref'))
        uid, gid = os.getuid(), os.getgid()
        check(uid == os.geteuid() and gid == os.getegid(), 'unexpected caller credentials')
    check(q['role'] == RUNNER and q['mode'] == 'work' and q['dispatched'] is None
          and 'batch' not in q and 'interaction' not in q, 'batch cannot be authorized')
    budget, host = positive(a['batch_budget']), positive(a['host_timeout'])
    check(host - budget >= 65, 'insufficient host timeout margin')
    assign_checks(s, q, a['checks'])
    commands = a['commands']
    check(isinstance(commands, list) and commands, 'missing commands')
    trusted = path(str(Path(__file__).resolve().with_name('results.py')))
    module = importlib.util.spec_from_file_location('teamdev_results', trusted)
    results = importlib.util.module_from_spec(module)
    module.loader.exec_module(results)
    assigned = set()
    for c in commands:
        fields(c, ('id', 'argv', 'cwd', 'timeout', 'kind', 'capture', 'requires'))
        cid = segment(c['id'])
        check(cid not in assigned and unique(c['requires'], empty=True) <= assigned, 'invalid command order')
        assigned.add(cid)
        check(isinstance(c['argv'], list) and c['argv'] and all(text(x) for x in c['argv'])
              and Path(c['argv'][0]).name != 'sudo', 'invalid argv or nested sudo')
        check(c['cwd'] in s['plan']['dirs'] and positive(c['timeout']), 'invalid command location or timeout')
        items = [item for item in s['plan']['checks'] if item['command'] == cid]
        check(items and all(item['id'] in q['checks'] and item['kind'] == c['kind'] for item in items),
              'command does not match planned checks')
        try:
            results.validate_capture(c, items)
        except ValueError as exc:
            raise Invalid('invalid capture specification') from exc
    check(assigned == {item['command'] for item in s['plan']['checks']
                       if item['id'] in q['checks'] and item['command']}, 'missing planned command')
    spec = dict(context(s), version=2, task_id=s['task_id'], task_dir=s['task_dir'], session_id=s['session_id'],
                session_generation=s['session_generation'], request_id=a['request_id'], agent_id=q['agent_id'],
                generation=q['generation'], boot_id=s['boot_id'], checks=q['checks'], commands=commands,
                batch_budget=budget, host_timeout=host, stop_method=text(a['stop_method']),
                effects_ref=text(a['effects_ref']), report=q['report'])
    if optional:
        spec['privilege'] = dict(a['privilege'], uid=uid, gid=gid)
        batch_privilege(spec)
    q.update(batch=spec, batch_sha256=digest(spec))


def match(q, a):
    check(type(a['generation']) is int and all(q[k] == a[k] for k in ('role', 'agent_id', 'generation', 'input_id')),
          'stale or mismatched request identity')


def freeze(q, reason, now):
    if not q.get('frozen'):
        q.update(frozen=reason, stop_deadline=now + 60)
        if 'command' in q:
            q['stopped_command'] = q.pop('command')
        if 'batch' in q:
            q['stopped_batch'] = q.pop('batch')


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


BATCH_KEYS = set('executor started_at batch_hard_deadline cancel_requested status members finished_at reason'.split())
MEMBER_KEYS = set('executor child deadline status cancel_requested exit_code group_empty finished_at '
                  'result_sha256 capture_status'.split())
TERMINAL = {'exited', 'cancelled', 'revoked', 'timed_out', 'residual'}


def evidence_directory(folder, spec):
    privilege = batch_privilege(spec)
    expected = track(folder, True)
    if expected and privilege:
        fd = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            check(marker(info) == expected, 'evidence directory changed')
            evidence_metadata(info, privilege, 0o700)
        finally:
            os.close(fd)
    return expected, privilege


def evidence_file(p, read, privilege):
    return artifact(p, read, privilege) if privilege else artifact(p, read)


def execution_ids(privilege, rejected=False):
    if not privilege:
        return {}
    return dict(executor_euid=privilege['uid'] if rejected else 0, evidence_uid=privilege['uid'])


def inventory(folder, spec, manual=False):
    """Account for absent names too. Unexpected entries can never prove non-execution."""
    names = {'.batch.json', Path(spec['report']).name}
    receipts = {'.batch.json'}
    for cmd in spec['commands']:
        receipts.add(cmd['id'] + '.json')
        names.add(cmd['id'] + '.results.jsonl')
    names.update(receipts)
    expected, privilege = evidence_directory(folder, spec)
    actual = {p.name for p in folder.iterdir()} if expected else set()
    check(manual or actual <= names, 'unresolved batch files')
    files, records = {}, {}
    for name in names | actual:
        machine = name in names and name != Path(spec['report']).name
        files[name], raw = evidence_file(folder / name, name in receipts, privilege if machine else None)
        if raw is not None:
            try:
                obj = json.loads(raw.decode('utf-8'), object_pairs_hook=unique_fields)
            except (UnicodeDecodeError, json.JSONDecodeError):
                check(manual, 'damaged execution receipt')
                continue
            check(isinstance(obj, dict), 'invalid execution receipt')
            rejected = name == '.batch.json' and obj.get('reason') == 'preflight_rejected'
            ids = {k: obj[k] for k in ('executor_euid', 'evidence_uid') if k in obj}
            check(digest(ids) == digest(execution_ids(privilege, rejected)), 'invalid execution credentials')
            records[name] = obj
    return files, records


def process(proc, absent):
    fields(proc, ('pid', 'ppid', 'pgid', 'sid', 'start_ticks'))
    check(all(type(n) is int and n >= 0 for n in proc.values()) and proc['pid'] and proc['start_ticks'],
          'invalid process identity')
    if absent:
        try:
            os.stat('/proc/' + str(proc['pid']))
        except FileNotFoundError:
            return
        raise Invalid('registered process still present or PID reused')


def confirm_terminal_exit(proc):
    # Only a sealed terminal receipt permits distinguishing an unrelated new
    # process. An interrupted run or manual audit still requires an absent PID.
    pid = str(proc['pid'])
    try:
        raw = Path('/proc', pid, 'stat').read_bytes()
    except FileNotFoundError:
        return
    # The command name can include both spaces and right parentheses.
    name, separator, rest = raw.rpartition(b')')
    values = rest.split()
    check(separator and name.startswith(pid.encode() + b' (') and len(values) > 19 and values[19].isdigit()
          and int(values[19]) > 0 and int(values[19]) != proc['start_ticks'],
          'registered process still present or unconfirmed')


def receipt_keys(q, cmd=None, ordinal=None):
    spec = q.get('batch') or q['stopped_batch']
    expected = dict(version=2, task=spec['task_dir'], request_id=spec['request_id'], generation=spec['generation'],
                    boot_id=spec['boot_id'], batch_sha256=q['batch_sha256'])
    expected.update(execution_ids(batch_privilege(spec)))
    if cmd:
        expected.update(command_id=cmd['id'], command_sha256=digest(cmd), ordinal=ordinal,
                        format=cmd['capture']['format'])
    return expected


def validate_record(record, expected, keys, absent):
    fields(record, keys | expected.keys())
    if 'evidence_uid' in expected and keys == BATCH_KEYS and record['reason'] == 'preflight_rejected':
        expected = dict(expected, executor_euid=expected['evidence_uid'])
    check(all(type(record[k]) is type(v) and record[k] == v for k, v in expected.items())
          and type(record['cancel_requested']) is bool, 'execution identity mismatch')
    process(record['executor'], absent)
    if 'child' in record:
        child = record['child']
        if child is None:
            check(record['status'] == 'starting', 'missing child identity')
        else:
            process(child, absent)
            check(child['ppid'] == record['executor']['pid'] and child['pid'] == child['pgid'] == child['sid'],
                  'conflicting process group')


def audit_batch(q, a, files, records, boot, confirmation):
    spec = q.get('batch') or q['stopped_batch']
    commands = spec['commands']
    check(a['boot_id'] == spec['boot_id'] and a['process_state'] == 'absent' and a['inventory'] == files
          and a['command_digests'] == {c['id']: digest(c) for c in commands}, 'incomplete execution inventory')
    absent = boot == spec['boot_id']
    executor = None
    if '.batch.json' in records:
        batch = records['.batch.json']
        validate_record(batch, receipt_keys(q), BATCH_KEYS, absent)
        executor = batch['executor']
        check([m['id'] for m in batch['members']] == [c['id'] for c in commands], 'conflicting member identities')
    for i, cmd in enumerate(commands, 1):
        record = records.get(cmd['id'] + '.json')
        if record is not None:
            validate_record(record, receipt_keys(q, cmd, i), MEMBER_KEYS, absent)
            executor = executor or record['executor']
            check(executor == record['executor'] and record['group_empty'] is not False, 'unresolved processes')
    return dict(inventory=files, command_digests=a['command_digests'], boot_id=spec['boot_id'], usable=[],
                identity_audit=text(a['identity_audit']), process_audit=text(a['process_audit']),
                process_state='absent', user_confirmation=text(confirmation))


def batch_header(q, batch, now, absent):
    spec = q.get('batch') or q['stopped_batch']
    validate_record(batch, receipt_keys(q), BATCH_KEYS, absent)
    start, hard = positive(batch['started_at']), positive(batch['batch_hard_deadline'])
    check(q['acked'] and q['ack_time'] <= start <= now and hard == start + spec['batch_budget']
          and hard == q.get('batch_hard_deadline', hard), 'invalid batch clock')
    check(isinstance(batch['members'], list) and len(batch['members']) == len(spec['commands']),
          'wrong number of batch members')
    for m, cmd in zip(batch['members'], spec['commands']):
        fields(m, ('id', 'status', 'receipt_sha256', 'reason'))
        check(m['id'] == cmd['id'] and (m['reason'] is None or text(m['reason'])), 'wrong member order')
    return hard


def batch_result(q, files, records, now):
    spec = q.get('batch') or q['stopped_batch']
    batch = records.get('.batch.json')
    terminal = isinstance(batch, dict) and batch.get('status') in ('finished', 'stopped')
    hard = batch_header(q, batch, now, not terminal)
    check('terminal_sha256' not in q or q['terminal_sha256'] == files['.batch.json'], 'batch terminal changed')
    status = batch['status']
    if status == 'running':
        check(q.get('frozen') and batch['finished_at'] is None and batch['reason'] is None,
              'executor did not close the batch')
    else:
        check(status in {'finished', 'stopped'} and batch['started_at'] <= positive(batch['finished_at']) <= now,
              'invalid batch terminal state')
        if status == 'finished':
            check(not batch['cancel_requested'] and batch['reason'] in (None, 'dependency')
                  and batch['finished_at'] <= hard, 'invalid normal traversal')
        else:
            text(batch['reason'])
    if batch['reason'] == 'preflight_rejected' or any(m['reason'] == 'preflight_rejected' for m in batch['members']):
        # The ordinary tail checks below also require absent receipts and results.
        check(batch['reason'] == 'preflight_rejected' and status == 'stopped'
              and not batch['cancel_requested'] and batch['finished_at'] <= hard
              and not {'ordinal', 'command_id', 'member_hard_deadline', 'batch_hard_deadline'}.intersection(q)
              and not any('ordinal' in item for item in q['progress'])
              and all(m['status'] == 'not_run' and m['reason'] == batch['reason'] for m in batch['members']),
              'conflicting preflight rejection')
    success, collected = set(), set()
    tail = False
    last = batch['started_at']
    checkpoints = {item['ordinal']: item for item in q['progress'] if 'ordinal' in item}
    for i, (m, cmd) in enumerate(zip(batch['members'], spec['commands']), 1):
        cid, state = cmd['id'], m['status']
        receipt_name, result_name = cid + '.json', cid + '.results.jsonl'
        depends = set(cmd['requires']) <= success
        if state in {'pending', 'not_run'}:
            check(i not in checkpoints and files[receipt_name] is None and files[result_name] is None
                  and m['receipt_sha256'] is None, 'unstarted member has execution evidence')
            if state == 'pending':
                check(status == 'running' and m['reason'] is None, 'invalid pending tail')
                tail = True
            elif m['reason'] == 'dependency':
                check(not tail and not depends, 'invalid dependency skip')
            else:
                check(status == 'stopped' and m['reason'] == batch['reason'], 'invalid stopped tail')
                tail = True
            continue
        check(not tail and depends and state in TERMINAL and files[receipt_name]
              and files[receipt_name] == m['receipt_sha256'], 'missing or inconsistent member receipt')
        record = records[receipt_name]
        validate_record(record, receipt_keys(q, cmd, i), MEMBER_KEYS, not terminal)
        deadline, end = positive(record['deadline']), positive(record['finished_at'])
        check(record['executor'] == batch['executor'] and record['status'] == state
              and type(record['exit_code']) is int and record['group_empty'] is True
              and record['capture_status'] in {'complete', 'incomplete'} and last <= end <= (batch['finished_at'] or now)
              and last <= deadline <= min(hard, end + cmd['timeout'])
              and (i not in checkpoints or deadline == checkpoints[i]['member_hard_deadline']),
              'inconsistent member exit or deadline')
        last = end
        normal = (state == 'exited' and record['exit_code'] >= 0 and not record['cancel_requested']
                  and record['capture_status'] == 'complete' and end <= deadline and m['reason'] is None)
        if not normal:
            check(status == 'stopped', 'abnormal member in a completed batch')
            tail = True
        elif record['exit_code'] == 0:
            success.add(cid)
        if normal and files[result_name] and files[result_name] == record['result_sha256']:
            size = (Path(spec['report']).parent / result_name).stat().st_size
            if 0 < size <= cmd['capture']['limits']['output_bytes']:
                collected.add(cid)
    if batch['reason'] == 'dependency':
        check(any(m['reason'] == 'dependency' and m['status'] == 'not_run' for m in batch['members']),
              'missing dependency skip')
    if terminal:
        confirm_terminal_exit(batch['executor'])
        for name, record in records.items():
            if name != '.batch.json':
                confirm_terminal_exit(record['child'])
    return collected, status == 'finished' and len(collected) == len(spec['commands'])


def batch_binding(s, rid, q, entry):
    """Bind the original authorization, not the replacement session's identity."""
    frozen = bool(q.get('frozen'))
    spec = q['stopped_batch' if frozen else 'batch']
    report = str(Path(s['task_dir']) / 'verification' / rid / (entry['phase'] + '.md'))
    expected = dict(entry, version=2, task_id=s['task_id'], task_dir=s['task_dir'], request_id=rid,
                    session_id=text(q['session_id']), agent_id=text(q['agent_id']), generation=q['generation'],
                    checks=q['checks'], report=report)
    if 'task_id' not in q:
        # A dispatch interrupted before host registration is only eligible for
        # rework after the sealed manual exit and empty inventory are rechecked.
        traces = {'ack_time', 'ack_evidence', 'ordinal', 'command_id', 'member_hard_deadline',
                  'batch_hard_deadline', 'terminal_sha256', 'report_started', 'report_renewed'}
        check(q.get('outcome') == 'manual-resume' and q['acked'] is False and not traces.intersection(q)
              and q['progress'] == [], 'unverified interruption before host registration')
    else:
        text(q['task_id'])
    check(not {'interaction', 'batch' if frozen else 'stopped_batch'}.intersection(q)
          and q['role'] == RUNNER and q['mode'] == 'work' and positive(q['dispatched'])
          and (q['acked'] is False or q['acked'] is True and q['dispatched'] <= positive(q['ack_time']))
          and q['report'] == report and list(q['files']) == [report] and spec['commands'] and text(spec['boot_id'])
          and type(q['generation']) is int and 0 < q['generation'] <= s['generations'][RUNNER]
          and type(spec['session_generation']) is int and 0 < spec['session_generation'] <= s['session_generation']
          and ('progress' not in s or q['entry_revision'] == entry['phase_revision'])
          and digest({k: q[k] for k in entry}) == digest(entry)
          and digest({k: spec[k] for k in expected}) == digest(expected)
          and digest(spec) == q['batch_sha256'], 'invalid original batch binding')
    return spec


UNSTARTED_FIELDS = set('request_id role generation agent_id input_id evidence task_id batch_sha256 report_sha256 '
                       'terminal process_audit no_writers side_effects not_cancelled process_state'.split())


def unstarted_inventory(s, rid, q, audit, entry):
    match(q, audit)
    traces = {'ordinal', 'command_id', 'member_hard_deadline', 'batch_hard_deadline', 'terminal_sha256',
              'report_started', 'report_renewed', 'terminal', 'command_exit', 'receipt_sha256', 'exit',
              'interaction_ref', 'usable'}
    check(q['phase'] in VERIFICATION and text(q['frozen']) and q['acked'] is True and text(q['ack_evidence'])
          and q['progress'] == [] and not traces.intersection(q),
          'expected a frozen acknowledged request without execution traces')
    spec = batch_binding(s, segment(rid), q, entry)
    unique([segment(c['id']) for c in spec['commands']])
    check(audit['request_id'] == rid and audit['task_id'] == q['task_id'] and audit['batch_sha256'] == q['batch_sha256']
          and audit['not_cancelled'] is True and audit['process_state'] == 'absent'
          and all(text(audit[k]) for k in ('evidence', 'terminal', 'process_audit', 'no_writers', 'side_effects')),
          'missing non-start or side-effect audit')
    report = Path(q['report'])
    folder = report.parent
    # A replacement ancestor can hide receipts even when the request directory is absent.
    anchor, expected = q['files'][str(report)]
    check(anchor in (str(folder), str(folder.parent), s['task_dir']) and track(Path(anchor), True)
          and identity(Path(anchor)) == expected, 'report grant directory changed')
    if track(folder, True):
        check(stat.S_IMODE(folder.lstat().st_mode) == 0o700 and all(p == report for p in folder.iterdir()),
              'unsafe directory or unexpected execution evidence')
    files, _ = inventory(folder, spec)
    check(files[report.name] == audit['report_sha256'] and all(v is None for k, v in files.items() if k != report.name),
          'report changed or execution evidence present')
    return files


def archive_unstarted(s, rid, q, a):
    fields(a, COMMON | UNSTARTED_FIELDS)
    check(s['schema'] == 2 and s['phase'] in VERIFICATION and rid not in s['history']
          and q.get('frozen') and q.get('stopped_batch') and 'task_id' in q and q['acked'] is True
          and positive(q['ack_time']) <= s['updated'] and not {'outcome', 'unstarted', 'finished_revision'}.intersection(q)
          and q['session_id'] == s['session_id'] and q['generation'] == s['generations'][RUNNER]
          and q['agent_id'] == s['roles'][RUNNER] and q['agent_id'] not in s['retired']
          and q['stopped_batch']['session_generation'] == s['session_generation']
          and q['stopped_batch']['boot_id'] == s['boot_id']
          and ('progress' not in s or s['progress']['entry_revision'] == s['phase_revision']),
          'expected the current frozen runner batch')
    audit = {k: a[k] for k in UNSTARTED_FIELDS}
    audit['inventory'] = unstarted_inventory(s, rid, q, audit, context(s))
    q['unstarted'] = audit
    archive(s, rid, 'abandoned-unstarted', a['evidence'])


def runner_proof(s, q, a, manual_boot, confirmation):
    match(q, a)
    check(not {'command_id', 'command', 'command_sha256', 'receipt_sha256', 'stopped_command'}.intersection(a),
          'mixed exit evidence')
    spec = q.get('batch') or q.get('stopped_batch')
    report = Path(q['report'])
    proof = dict(report_sha256=artifact(report)[0], usable=[])
    check(proof['report_sha256'] == a['report_sha256'], 'incorrect report fingerprint')
    complete = q['acked'] and bool(proof['report_sha256']) and report.stat().st_size > 0
    checks = plan_checks(s)
    collected = set()
    reuse = bool(manual_boot and 'outcome' in a)
    if spec:
        check(digest(spec) == q['batch_sha256'] == a['batch_sha256'], 'invalid batch identity')
        proof.update(batch_sha256=q['batch_sha256'], command_exit=text(a['command_exit']),
                     no_writers=text(a['no_writers']))
        files, records = inventory(report.parent, spec, bool(manual_boot and not reuse))
        if manual_boot:
            proof.update(audit_batch(q, a, files, records, manual_boot, confirmation))
            if not reuse:
                return proof
        collected, full = batch_result(q, files, records, clock()[1])
        proof['inventory'] = files
        rejected = records['.batch.json']['reason'] == 'preflight_rejected'
        if rejected:
            check(a.get('interaction_ref') is None, 'unexpected interaction evidence for a rejected batch')
        if reuse or (rejected and not q.get('frozen')):
            batch_binding(s, a['request_id'], q, context(s))
            raw = artifact(report, True)[1]
            check(raw and raw.decode('utf-8').strip(), 'missing or empty batch report')
            if reuse:
                check(a['outcome'] == ('blocked' if rejected else 'complete'), 'incompatible resume outcome')
                if rejected:
                    current_plan(s)
            if rejected:
                check(a['outcome'] in {'blocked', 'need-info'}, 'rejection cannot complete a batch')
                return proof
        complete = complete and full
    if any(checks[k]['kind'] == 'browser' for k in q['checks']):
        if a.get('interaction_ref') is not None:
            proof['interaction_ref'] = text(a['interaction_ref'])
            collected.add(None)
        else:
            complete = False
    if not q.get('frozen') and (not manual_boot or reuse):
        if a['outcome'] == 'complete':
            check(complete, 'incomplete execution, evidence or report')
            current_plan(s)
        if proof['report_sha256'] and report.stat().st_size:
            proof['usable'] = [k for k in q['checks'] if checks[k]['command'] in collected]
            if a['outcome'] != 'complete' and len(proof['usable']) == len(q['checks']):
                # A fully collected, unresolved batch needs a new entry, not a selective replay.
                proof['usable'] = []
                proof['unresolved'] = True
    return proof


def proof(s, q, a, manual_boot=None, confirmation=None):
    result = dict(terminal=text(a['terminal']), side_effects=text(a['side_effects']))
    if manual_boot and 'task_id' not in q:
        result['process_audit'] = text(a['process_audit'])
    else:
        check(a['task_id'] == q['task_id'], 'host task mismatch')
    if s['schema'] == 2 and q['mode'] == 'work' and q['role'] == RUNNER:
        result.update(runner_proof(s, q, a, manual_boot, confirmation))
        return result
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
    if s['schema'] == 2:
        q['finished_revision'] = s['revision'] + 1
    s['history'][rid] = q
    recovery = s['recoveries'].get(q['role'])
    if recovery and (outcome in {'complete', 'blocked', 'need-info'} or
                     (outcome == 'bound' and recovery['mode'] == 'ready')):
        if s['schema'] != 2 or q['role'] != RUNNER or (
                q['mode'] == recovery['mode'] and q['step'] == recovery['step']):
            del s['recoveries'][q['role']]
    if q['mode'] == 'consult-readonly' and q['dispatched'] is not None:
        s['route_checks'] = [ARCH]
    elif q['mode'] == 'check-route' and outcome == 'complete':
        s['route_checks'].remove(q['role'])


def retire(s, role):
    if role in s['roles']:
        s['retired'].append(s['roles'].pop(role))
    s['generations'][role] += 1


def retry(s, rid, q, rebuild):
    if s['schema'] == 2 and q['role'] == RUNNER and q['mode'] == 'work':
        s['recoveries'][RUNNER] = dict(step=q['step'], mode='work', request_id=rid, phase_revision=q['phase_revision'])
    elif q['mode'] in {'work', 'ready', 'check-route'}:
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


def batch_progress(q, a, now, evidence):
    spec = q['batch']
    folder = Path(q['report']).parent
    event = dict(time=now, evidence=evidence, batch_sha256=q['batch_sha256'])
    if a['action'] == 'checkpoint':
        i = a['ordinal']
        check('report_started' not in q and type(i) is int and 1 <= i <= len(spec['commands'])
              and i >= q.get('ordinal', 1), 'obsolete execution checkpoint')
        cmd = spec['commands'][i - 1]
        check(cmd['id'] == a['command_id'], 'wrong member')
        _, privilege = evidence_directory(folder, spec)
        batch = json.loads(evidence_file(folder / '.batch.json', True, privilege)[1], object_pairs_hook=unique_fields)
        hard = batch_header(q, batch, now, False)
        check(batch['status'] == 'running' and not batch['cancel_requested'] and batch['finished_at'] is None
              and batch['reason'] is None and all(m['status'] in ({'exited', 'not_run'} if j < i else
              {'claimed'} if j == i else {'pending'}) for j, m in enumerate(batch['members'], 1)),
              'expected an active claim')
        r = json.loads(evidence_file(folder / (cmd['id'] + '.json'), True, privilege)[1],
                       object_pairs_hook=unique_fields)
        validate_record(r, receipt_keys(q, cmd, i), MEMBER_KEYS, False)
        limit = positive(r['deadline'])
        check(r['status'] == 'running' and r['executor'] == batch['executor'] and not r['cancel_requested']
              and r['capture_status'] == 'pending' and r['finished_at'] is None and r['group_empty'] is None
              and r['exit_code'] is None and r['result_sha256'] is None and now < limit <= min(now + cmd['timeout'], hard)
              and (q.get('ordinal') != i or q['member_hard_deadline'] == limit), 'invalid member deadline')
        point = dict(ordinal=i, command_id=cmd['id'], batch_hard_deadline=hard, member_hard_deadline=limit)
        q.update(point)
        event.update(point)
        q['deadline'] = min(now + positive(a['seconds']), limit, hard)
    else:
        check(a['action'] == 'progress' and not q.get('report_renewed'), 'no additional report time available')
        files, records = inventory(folder, spec)
        batch_result(q, files, records, now)
        batch = records['.batch.json']
        check(batch['status'] in {'finished', 'stopped'}
              and files['.batch.json'] == q.setdefault('terminal_sha256', files['.batch.json']),
              'batch not closed or changed')
        end = batch['finished_at']
        if 'report_started' not in q:
            q.update(report_started=end, deadline=end + 600)
        else:
            check(now < end + 1200, 'reporting period elapsed')
            q.update(report_renewed=True, deadline=min(end + 1200, now + 600))
    q['progress'].append(dict(event, deadline=q['deadline']))


def update_request(root, s, a, now):
    action, rid = a['action'], segment(a['request_id'])
    check(rid in s['pending'], 'request not pending')
    q = s['pending'][rid]
    role = q['role']
    if s['schema'] == 2:
        legacy = {'command', 'stopped_command', 'command_sha256', 'receipt_sha256'}
        check(not legacy.intersection(a) and ('command_id' not in a or action == 'checkpoint'),
              'legacy fields in a batch task')
        if 'interaction' in q:
            check(not {'commands', 'batch', 'batch_sha256', 'command_exit', 'no_writers'}.intersection(a),
                  'command fields for interactive work')
    else:
        check(not {'commands', 'batch', 'batch_sha256', 'interaction', 'supplements'}.intersection(a),
              'batch fields in a legacy task')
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
    if action == 'archive-unstarted':
        archive_unstarted(s, rid, q, a)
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
        retry(s, rid, q, action == 'rebuild')
        archive(s, rid, action, text(a['evidence']))
        if action == 'rebuild':
            retire(s, role)
        return
    check(not q.get('frozen') and q['phase'] == s['phase'], 'frozen or obsolete request')
    runner = s['schema'] == 2 and role == RUNNER and q['mode'] == 'work'
    if action == 'authorize-batch':
        check(runner, 'batch authorization requires a v2 runner')
        authorize_batch(s, q, a)
        return
    if action == 'authorize-command':
        check(s['schema'] == 1, 'single-command authorization requires a legacy task')
        if q['dispatched'] is not None:
            live(s, now)
        authorize(s, q, a)
        return
    if action == 'add-files':
        check(q['mode'] == 'work' and not runner, 'read-only request or fixed report')
        q['files'].update(grants(s, role, rid, a['files']))
        return
    if action == 'dispatched':
        live(s, now)
        check(q['dispatched'] is None, 'already dispatched')
        if runner:
            check(('batch' in q) != ('interaction' in q) and not path(q['report']).exists(),
                  'missing authorization or report already exists')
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
    if 'batch' in q:
        check(a['batch_sha256'] == q['batch_sha256'] == digest(q['batch']), 'batch digest mismatch')
    evidence = text(a['evidence'])
    if action == 'finish':
        outcome = a['outcome']
        check(outcome in {'complete', 'blocked', 'need-info'}, 'invalid outcome')
        q['exit'] = proof(s, q, a)
        if ('progress' in s and role in {DEV, CODE} and q['mode'] == 'work'
                and outcome == 'complete' and q['files']):
            q['delivery'] = stamp(s, list(q['files']))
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
    if 'batch' in q:
        batch_progress(q, a, now, evidence)
        return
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
    reuse = {rid for rid, ex in a.get('exits', {}).items() if 'outcome' in ex}
    if reuse:
        check(s['schema'] == 2, 'explicit resume outcomes require a v2 batch')
        current(s, boot, now)
        check(not closing and reuse <= s['pending'].keys(), 'expected pending batches for resume')
    for rid, q in list(s['pending'].items()):
        outcome = 'cancelled' if closing else 'manual-resume'
        if rid in reuse:
            outcome = a['exits'][rid]['outcome']
            check(outcome in {'blocked', 'complete'} and q['role'] == RUNNER and q['mode'] == 'work'
                  and q['dispatched'] is not None and q['acked'] is True and 'batch' in q and not q.get('frozen')
                  and q['generation'] == s['generations'][RUNNER] and q['agent_id'] == s['roles'][RUNNER]
                  and q['session_id'] == s['session_id'] and q['batch']['session_generation'] == s['session_generation']
                  and q['batch']['boot_id'] == boot, 'cannot reuse this request on resume')
        if q['dispatched'] is not None:
            ex = a['exits'][rid]
            check(ex['request_id'] == rid and (closing or ex['not_cancelled'] is True), 'missing manual exit evidence')
            q['exit'] = proof(s, q, ex, boot, a.get('user_confirmation'))
            if q.get('peer_id'):
                q['peer_exit'] = text(ex['peer_exit'])
            if outcome == 'manual-resume':
                retry(s, rid, q, True)
        archive(s, rid, outcome, record['evidence'])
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
    elif action == 'task-complete':
        check('progress' in s, 'unmanaged task')
        task_complete(s, a)
    elif action == 'sync-progress':
        fields(a, COMMON)
        check('progress' in s and s['progress']['units'], 'no managed plan')
        check_decisions(s)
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
        if 'progress' in s and s['phase'] != 'cancelled':
            unresolved(s)
            p = s['progress']
            check(not progress.next_unit(p) and all(k in p['completed'] for k in progress.FINAL),
                  'missing final acceptance')
            check_decisions(s)
        for role in list(s['roles']):
            retire(s, role)
        s.update(phase='closed', main_files={})
    else:
        update_request(root, s, a, now)


PROGRESS_ACTIONS = {'phase', 'request', 'authorize-batch', 'dispatched', 'ack', 'add-files', 'protect',
                    'task-complete', 'sync-progress', 'resume', 'close'}


def document(s, a):
    if 'progress' not in s or a['action'] not in PROGRESS_ACTIONS or s['phase'] in END:
        return None
    if a['action'] == 'phase' and s['phase'] == 'plan' and a['phase'] in {'baseline', 'test'}:
        doc = progress.Document(s, artifact, track, check)
        doc.register(s, a)
        return doc
    if not s['progress']['units']:
        return None
    doc = progress.Document(s, artifact, track, check)
    pending = doc.inspect() == 'pending'
    if a['action'] == 'resume' and 'defer_progress' in a:
        check(pending and a['defer_progress'] is True, 'expected a pending projection for deferred recovery')
        # reconcile has already checked the old owner and execution exits. The
        # new owner needs to invalidate damaged evidence, not publish it first.
        s['events'][-1]['defer_progress'] = True
        return None
    if pending:
        check(a['action'] in {'sync-progress', 'resume'} or
              (a['action'] == 'phase' and text(a.get('reopen_ref'))), 'progress pending; reconcile before continuing')
        if a['action'] == 'resume':
            check_decisions(s)
    elif a['action'] in {'request', 'dispatched', 'authorize-batch'}:
        check_decisions(s)
    return doc


def preflight(root, task, session, a):
    action = a['action']
    original = {'phase', 'request', 'authorize-batch', 'checkpoint', 'progress', 'finish', 'exit',
                'resume', 'archive-cancelled', 'archive-unstarted'}
    if action not in original | PROGRESS_ACTIONS:
        return None
    s = read_state(task)
    if s['schema'] == 1 or (action not in original and ('progress' not in s or s['phase'] in END)):
        return None
    registered(root, s)
    check(s['revision'] == a['expected_revision'] and (s['phase'] not in END or
          (s['phase'] == 'cancelled' and action in {'exit', 'archive-cancelled'})), 'obsolete request')
    before = digest(s)
    boot, now = clock()
    markers = {}
    token = PREFLIGHT.set(markers)
    try:
        revision = s.get('progress', {}).get('revision')
        if action in {'resume', 'archive-cancelled'}:
            reconcile(root, s, a, session, boot, now)
            doc = document(s, a)
        else:
            check(session == s['session_id'], 'wrong session')
            current(s, boot, now)
            doc = document(s, a)
            change(root, s, a, now)
            if action == 'phase' and doc and doc.target is not None:
                # Only a real rollback may supersede a pending projection. Even
                # with a reopen reference, a forward transition must not pass.
                lost = s['progress']['invalidated']
                check(lost and lost[-1]['revision'] == s['revision'] + 1, 'pending progress requires invalidation')
                check_decisions(s)
        if doc and revision != s['progress']['revision']:
            doc.prepare()
    finally:
        PREFLIGHT.reset(token)
    return before, boot, now, s, markers, doc


def scalar(value):
    check(not isinstance(value, (dict, list)), 'expected a scalar field')
    return value


def pending_command(c, batch=False):
    result = dict(id=segment(c['id']), cwd=text(c['cwd']), timeout=positive(c['timeout']), command_sha256=digest(c))
    if batch:
        unique(c['requires'], empty=True)
        cap = c['capture']
        limits = {k: positive(cap['limits'][k]) for k in ('event_bytes', 'output_bytes', 'buffer_bytes')}
        result.update(kind=text(c['kind']), requires=c['requires'],
                      capture=dict(format=scalar(cap['format']), stream=scalar(cap['stream']), limits=limits))
    return result


def pending(a):
    fields(a, ('task_dir', 'request_id'))
    rid = segment(a['request_id'])
    s = read_state(path(a['task_dir'], True))
    check(rid in s['pending'], 'request not pending')
    q = s['pending'][rid]
    role = q['role']
    result = {k: scalar(s[k]) for k in ('schema', 'revision', 'task_id', 'task_dir', 'workspace', 'session_id',
                                        'session_generation', 'phase', 'unit')}
    result.update(phase_revision=scalar(s.get('phase_revision')), scope=scalar(s.get('scope')), request_id=rid,
                  bound_agent_id=scalar(s['roles'].get(role)), current_generation=scalar(s['generations'][role]))
    if 'entry_revision' in s.get('progress', {}):
        result['entry_revision'] = scalar(s['progress']['entry_revision'])

    view = {k: scalar(q[k]) for k in ('role', 'mode', 'generation', 'agent_id', 'session_id', 'input_id', 'step',
                                      'phase', 'unit', 'acked', 'dispatched', 'deadline')}
    for k in ('task_id', 'ack_time', 'phase_revision', 'entry_revision', 'scope', 'plan_sha256', 'input_stamp',
              'report', 'batch_sha256'):
        if k in q:
            view[k] = scalar(q[k])
    for k in ('checks', 'interaction'):
        if k in q:
            unique(q[k])
            view[k] = q[k]
    view.update(files=list(q['files'].keys()), frozen=bool(q.get('frozen')))
    if 'batch' in q:
        b = q['batch']
        view['batch'] = dict(batch_budget=positive(b['batch_budget']), host_timeout=positive(b['host_timeout']),
                             commands=[pending_command(c, batch=True) for c in b['commands']])
        if 'privilege' in b:
            view['batch']['privilege'] = b['privilege']
    if 'command' in q:
        view['command'] = pending_command(q['command'])
    return dict(result, pending=view)


def apply(a):
    action = text(a['action'])
    check('privilege' not in a or action == 'authorize-batch', 'unexpected privilege request')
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
        if action == 'stamp':
            return stamp(s, a['files'])
        if 'progress' in s and s['progress']['units']:
            try:
                s['progress_status'] = progress.Document(s, artifact, track, check).inspect()
            except (Invalid, OSError, UnicodeError):
                s['progress_status'] = 'conflict'
            try:
                check_decisions(s)
            except (Invalid, OSError, ValueError, KeyError):
                s['progress_status'] = 'invalid-evidence'
        return s
    session, root = text(a['session_id']), store()
    check(type(a['expected_revision']) is int, 'expected integer revision')
    prepared = preflight(root, task, session, a)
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
            if prepared:
                before, checked_boot, checked_at, proposal, markers, doc = prepared
                check(boot == checked_boot and now >= checked_at and digest(s) == before,
                      'control record changed during preflight')
                for (p, folder), value in markers.items():
                    check(track(p, folder) == value, 'artifact changed during preflight')
                if action in {'resume', 'archive-cancelled'}:
                    previous = indexes(root, s)[0]
                    check(session == s['session_id'] or not path(str(index(root, 'session_id', session))).exists(),
                          'new session already registered')
                if action == 'checkpoint':
                    check(now < proposal['pending'][a['request_id']]['deadline'], 'checkpoint expired')
                s = proposal
            elif action in {'resume', 'archive-cancelled'}:
                previous = indexes(root, s)[0]
                reconcile(root, s, a, session, boot, now)
            else:
                check(session == s['session_id'], 'wrong session')
                current(s, boot, now)
                change(root, s, a, now)
        s.update(revision=s['revision'] + 1, updated=now)
        syncing = prepared and doc and doc.target is not None
        try:
            save(task / '.runtime' / 'state.json', dict(s, checksum=digest(s)))
            if action in {'init', 'resume'}:
                for p in indexes(root, s):
                    save(p, owner(s))
                if previous and previous != indexes(root, s)[0]:
                    previous.unlink()
            elif action in {'close', 'archive-cancelled'}:
                for p in indexes(root, s):
                    p.unlink()
        except (Invalid, OSError) as exc:
            if syncing:
                raise Invalid('state may be committed; check status and ownership before continuing; do not replay') from exc
            raise
        if syncing:
            try:
                doc.publish()
            except Exception as exc:
                raise Invalid('state committed; check status and reconcile progress before continuing; do not replay') from exc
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
        handler = {'observe': observe, 'apply': apply, 'pending': pending, 'hook': edit}[command]
        result = handler(json.load(sys.stdin, object_pairs_hook=unique_fields))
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
