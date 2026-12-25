"""Project the state-owned teamdev ledger onto one handed-off task plan."""

import hashlib
import io
import os
from pathlib import Path
import re
import tempfile


FENCE = re.compile(r' {0,3}(`{3,}|~{3,})(.*)')
INLINE_CODE = re.compile(r'(?<![\\`])(`+)(?!`).*?(?<!`)\1(?!`)')
RAW_HTML = re.compile(r'<(?:[!?]|/?[A-Za-z][A-Za-z0-9-]*(?=[\s/>]|$))')
VERSION = re.compile(r'<!-- teamdev-progress: ([0-9]+) -->')
UNIT = re.compile(r'## (U[0-9]+) \S.*')
DEPS = re.compile(r'<!-- depends: (-|U[0-9]+(?:,U[0-9]+)*) -->')
ITEM = re.compile(r'- \[([ x])\] (U[0-9]+-T[123]|F0[1-4]) \S.*')
BOX = re.compile(r'^\s*(?:>\s*)*(?:[-+*]|[0-9]+[.)])\s+\[[ xX]\]')
FINAL = ['F01', 'F02', 'F03', 'F04']


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def tasks(unit):
    return [unit + '-T' + str(i) for i in (1, 2, 3)]


def next_unit(p):
    for unit in p['units']:
        if unit['id'] + '-T3' not in p['completed']:
            return unit['id']
    return None


def closure(p, targets):
    """Propagate in plan order. A dependent always loses its complete suffix."""
    affected = {}
    for row in p['units']:
        name = row['id']
        if affected.keys() & set(row['depends']):
            affected[name] = 1
        elif name in targets:
            affected[name] = targets[name]
    return affected


def deliveries(p):
    latest = {}
    for record in sorted(p['completed'].values(), key=lambda r: r['revision']):
        for raw in record.get('business', []):
            latest[raw] = (record['unit'], record['inputs']['files'][raw])
    return latest


def invalidate(s, a, unit=None, start=1, targets=None):
    """Drop the affected suffix and transitive dependents, never the evidence."""
    p = s['progress']
    removed = set(FINAL)
    if targets is None:
        targets = {u['id']: 1 for u in p['units']} if start == 0 else {unit: start}
    for name, level in closure(p, targets).items():
        removed.update(tasks(name)[level - 1:])
    lost = {k: p['completed'].pop(k) for k in sorted(removed) if k in p['completed']}
    if lost:
        p['invalidated'].append(dict(revision=s['revision'] + 1, phase=a['phase'],
                                     evidence=a['evidence'], records=lost))
        p['revision'] = s['revision'] + 1
    s.pop('final_refs', None)


class Document:
    """Prepare with tracked reads only. Publish only after the owner commits state."""

    def __init__(self, s, artifact, track, check):
        self.path = Path(s['task_dir']) / 'tasks.md'
        self.task_identity = s['task_identity']
        self.p = s['progress']
        self.artifact, self.track, self.check = artifact, track, check
        self.marker = track(self.path)
        self.fingerprint, raw = artifact(self.path, True)
        check(raw is not None, 'missing tasks.md')
        # Markdown lines end only at CR, LF or CRLF. Preserve the exact terminators.
        self.lines = list(io.StringIO(raw.decode('utf-8'), newline=''))
        self.target = None
        self.boxes = {}
        self.units = []
        self.version = None
        self.parse()

    def parse(self):
        check = self.check
        expected, names = [], set()
        final = False
        fence = None
        for i, line in enumerate(self.lines):
            body = line.rstrip('\r\n')
            delimiter = FENCE.fullmatch(body)
            if delimiter:
                run, suffix = delimiter.groups()
                if fence is None and (run[0] == '~' or '`' not in suffix):
                    fence = run
                    continue
                if fence and run.startswith(fence) and not suffix.strip(' \t'):
                    fence = None
                    continue
            version, unit, deps, box = (pattern.fullmatch(body) for pattern in (VERSION, UNIT, DEPS, ITEM))
            # Restrict raw HTML rather than guessing which containers a renderer
            # will hide. Only exact protocol comments are markup in this template.
            if not (fence or version or deps):
                check(not RAW_HTML.search(INLINE_CODE.sub(' ', body)), 'raw HTML is not allowed in the task plan')
            check(not fence or not (version or unit or deps or box or body == '## 最终验收'),
                  'task declarations cannot appear in code fences')
            if version:
                check(self.version is None and not names, 'duplicate or misplaced progress marker')
                self.version = i
            elif unit:
                name = unit[1]
                check(not expected and not final and name == f'U{len(names) + 1:02}', 'invalid unit order')
                names.add(name)
                expected = ['depends', *tasks(name)]
            elif deps:
                values = [] if deps[1] == '-' else deps[1].split(',')
                check(expected and expected.pop(0) == 'depends' and len(set(values)) == len(values)
                      and set(values) <= names - {name}, 'missing, duplicate or forward dependency')
                self.units.append(dict(id=name, depends=values))
            elif body == '## 最终验收':
                check(names and not expected and not final, 'incomplete or duplicate task section')
                final = True
                expected = FINAL.copy()
            elif box:
                check(expected and expected.pop(0) == box[2], 'missing, duplicate or out-of-order task')
                self.boxes[box[2]] = i
            else:
                check(not BOX.match(body) and not re.match(r'\s*(?:##\s+U[0-9]|<!--\s*(?:teamdev-progress|depends):)', body),
                      'unexpected checkbox or malformed plan marker')
        check(self.version is not None and final and not expected, 'incomplete task plan')

    def render(self, revision, completed):
        lines = self.lines.copy()
        i = self.version
        lines[i] = VERSION.sub(f'<!-- teamdev-progress: {revision} -->', lines[i], count=1)
        for item, i in self.boxes.items():
            lines[i] = lines[i][:3] + ('x' if item in completed else ' ') + lines[i][4:]
        return ''.join(lines).encode('utf-8')

    def register(self, s, a):
        self.check(a['tasks_sha256'] == self.fingerprint == sha(self.render(0, {})),
                   'expected the reviewed, unchecked task plan at revision zero')
        self.check(set(s['exemptions']) <= {u['id'] for u in self.units}
                   and (not s.get('first_unit') or s['first_unit'] == self.units[0]['id']),
                   'exemptions do not match the task plan')
        self.p.update(units=self.units, plan_sha256=self.fingerprint, plan_revision=s['revision'] + 1,
                      revision=s['revision'] + 1)

    def inspect(self):
        p = self.p
        self.check(self.units == p['units'] and sha(self.render(0, {})) == p['plan_sha256'], 'task plan changed')
        target = self.render(p['revision'], p['completed'])
        self.check(sha(target) == p['after_sha256'], 'inconsistent task projection')
        if self.fingerprint == p['after_sha256']:
            return 'synced'
        self.check(self.fingerprint == p['before_sha256'] and list(self.marker) == p['before_marker'],
                   'task progress conflict; reconcile the original plan')
        self.target = target
        return 'pending'

    def prepare(self):
        p = self.p
        self.target = self.render(p['revision'], p['completed'])
        p.update(before_sha256=self.fingerprint, before_marker=list(self.marker), after_sha256=sha(self.target))

    def publish(self):
        if self.target is None:
            return
        path, check = self.path, self.check
        check(list(self.track(path.parent, True)[:2]) == self.task_identity, 'task directory changed')
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.tasks-')
        tmp = Path(tmp)
        with os.fdopen(fd, 'wb') as stream:
            info = os.fstat(fd)
            prepared = (info.st_dev, info.st_ino)
            try:
                stream.write(self.target)
                stream.flush()
                os.fsync(fd)
                # The ownership lock serializes cooperating writers only. Recheck both
                # names after fsync, immediately before replacing the reviewed file.
                check(self.artifact(tmp)[0] == self.p['after_sha256'] and self.track(tmp)[:2] == prepared
                      and self.artifact(path)[0] == self.fingerprint and self.track(path) == self.marker
                      and list(self.track(path.parent, True)[:2]) == self.task_identity, 'plan changed before publish')
                os.replace(tmp, path)
                folder = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(folder)
                finally:
                    os.close(folder)
                check(self.artifact(path)[0] == self.p['after_sha256'] and self.track(path)[:2] == prepared,
                      'task progress readback failed')
            finally:
                # Never remove a competing replacement, even at the temporary name.
                marker = self.track(tmp)
                if marker and marker[:2] == prepared:
                    tmp.unlink()
