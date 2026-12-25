"""Ordinary, offline schema-3 policy shared by Runtime and the batch executor.

Only isolated fixtures construct v3 records. Call initialize(s) on an initial
record, create .runtime/{attempts,witnesses} privately and save all three owners.
Register plan.conditions via ordinary_conditions(checks, commands) or an equivalent
closed object. Each entry binds a command digest, dependencies and stable resource;
diagnostic commands use the same check/command mapping but distinct digests and
never contribute coverage. The approved plan names mandatory checks by phase.
Runner request.window = {preflight, interaction, report, margin} in seconds;
dispatch=120 and execution=host_timeout are derived. Commands use interaction=0.
Grant.launcher='runner'; only check_launch(state, q, spec, now) permits execution.
Plan handoff requires coverage={key: coverage(plan)} for baseline, U01:red,
U01:verify, ... and final. Runner must accept plan.conditions as a dict for v3.
ACK requires task_id, terminal and batch_sha256 or interaction_sha256. Register
execution-launched with the new task_id, ack_revision and the same digest and
request identity. Initial monitor-start assigns monitor_generation as before.
"""

import hashlib
import json
import math
from pathlib import Path
import re


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def initialize(s):
    require(s['schema'] == 2 and s['revision'] == 0 and not s['pending'] and not s['history'],
            'only fresh isolated records can select the new protocol')
    s.update(schema=3, monitor_candidate=None, monitor_hold=None, monitor_serial=0, retiring=[],
             authority=dict(scope=None, reservations={}, issues={}, inspected={}, mandatory={}, diagnostics={}))


def ordinary_conditions(checks, commands):
    return dict(kind='offline', launcher='runner', effects=[], supervision='foreground',
                groups={item['id']: item['id'] for item in checks},
                entries={cmd['id']: entry(cmd) for cmd in commands}, diagnostics={})


def entry(cmd):
    return dict(sha256=digest(cmd), action=digest(cmd['argv']), requires=cmd['requires'],
                resource=cmd['id'], repeat='repeatable')


def identifier(value):
    require(isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', value),
            'invalid stable identity')
    return value


def coverage(plan):
    # File/profile bytes may change after a reviewed repair. The approved argv,
    # resources, repetition policy and dependency graph are not repair inputs.
    cond = plan['conditions']
    actions = {kind: {name: {k: node[k] for k in ('action', 'resource', 'repeat', 'requires')}
                      for name, node in cond[kind].items()} for kind in ('entries', 'diagnostics')}
    if 'browser_resources' in cond:
        actions['browser_resources'] = cond['browser_resources']
    return dict(checks=plan['checks'], groups=cond['groups'], actions=actions)


def scope(s):
    return digest([s['task_id'], s['workspace_identity'], s['approval'], s['progress']['plan_sha256'],
                   s['authority']['mandatory']])


def validate_plan(s, plan, phase):
    cond = plan['conditions']
    require(isinstance(cond, dict) and set(cond) - {'browser_resources'} == {
                'kind', 'launcher', 'effects', 'supervision', 'groups', 'entries', 'diagnostics'}
            and cond['kind'] == 'offline' and cond['launcher'] == 'runner' and cond['effects'] == []
            and cond['supervision'] in ('foreground', 'review-required'), 'ordinary offline execution required')
    if 'browser_resources' in cond:
        bindings = cond['browser_resources']
        require(isinstance(bindings, dict) and bindings.keys() == {c['id'] for c in plan['checks'] if c['kind'] == 'browser'}
                and all(v in plan['files'] for v in bindings.values()), 'unbound local browser resource')
    commands = {c['command'] for c in plan['checks'] if c['command']}
    require(set(cond['groups']) == {c['id'] for c in plan['checks']}
            and all(identifier(g) for g in cond['groups'].values()) and commands == set(cond['entries'])
            and set(cond['diagnostics']) <= commands, 'incomplete plan bindings')
    actions = set()
    for entries in (cond['entries'], cond['diagnostics']):
        for name, node in entries.items():
            deps = node['requires']
            require(set(node) == {'sha256', 'resource', 'requires', 'action', 'repeat'} and identifier(node['resource'])
                    and node['repeat'] in ('repeatable', 'once')
                    and all(re.fullmatch('[a-f0-9]{64}', node[k]) for k in ('action', 'sha256'))
                    and isinstance(deps, list) and len(set(deps)) == len(deps) and set(deps) <= entries.keys()
                    and (entries is cond['entries'] or node['action'] not in actions), 'invalid reviewed entry')
            actions.add(node['action'])
    key = phase if phase in ('baseline', 'final') else s['unit'] + ':' + phase
    policy = s['authority']
    require(policy['scope'] == scope(s) and digest(coverage(plan)) == digest(policy['mandatory'][key]),
            'mandatory checks, assertions or groups changed')


def footprint(plan, ids, diagnostic=False):
    cond = plan['conditions']
    nodes = cond['diagnostics' if diagnostic else 'entries']
    checks = {c['id']: c for c in plan['checks']}
    names = {checks[i]['command'] for i in ids} - {None}
    todo = list(names)
    while todo:
        for dep in nodes[todo.pop()]['requires']:
            if dep not in names:
                names.add(dep)
                todo.append(dep)
    groups = {cond['groups'][i] for i, c in checks.items() if i in ids or c['command'] in names}
    resources = {nodes[n]['resource'] for n in names} | {'browser' for i in ids if not checks[i]['command']}
    return groups, resources, {nodes[n]['action'] for n in names}, names


CODES = set('USER_APPROVAL_REQUIRED APPROVAL_SCOPE_MISMATCH HOST_PERMISSION_DENIED USER_CANCELLED '
            'TECHNICAL_PROOF_MISSING UNSAFE_FIXTURE SUPERVISION_UNSUPPORTED CAPTURE_INCOMPLETE '
            'EXECUTION_UNKNOWN'.split())


def facts(s, group, fixture=None):
    plan = s['plan']
    if fixture:
        require(fixture in plan['files'] and plan['files'][fixture], 'unbound fixture content')
        return plan['files'][fixture]
    ids = [i for i, g in plan['conditions']['groups'].items() if g == group]
    _, _, actions, _ = footprint(plan, ids)
    return digest([sorted(v for v in plan['files'].values() if v), sorted(actions)])


def record_issues(s, rid, q, issues):
    require(isinstance(issues, list) and issues, 'structured issues required')
    ledger = s['authority']['issues']
    groups, resources, actions, _ = footprint(s['plan'], q['checks'])
    seen = set()
    for issue in issues:
        require(set(issue) - {'fixture'} == {'code', 'group', 'resource', 'owner', 'evidence', 'remedy', 'effects', 'observation'}
                and issue['code'] in CODES and issue['group'] in groups and issue['resource'] in resources
                and issue['effects'] in ('none', 'reconciled', 'unknown') and type(issue['observation']) is bool
                and all(isinstance(issue[k], str) and issue[k].strip() and issue[k].isprintable()
                        for k in ('evidence', 'owner', 'remedy')), 'invalid issue or location')
        code, group = issue['code'], issue['group']
        require(not issue['observation'] or (issue['effects'] != 'unknown' and code in
                ('CAPTURE_INCOMPLETE', 'TECHNICAL_PROOF_MISSING')), 'not an observation-only gap')
        key = digest([s['task_id'], group, q['phase'], issue['resource'], code])
        require(key not in seen, 'duplicate issue')
        seen.add(key)
        old = ledger.get(key)
        if old and not old.get('resolved'):
            old['observation'] = old['observation'] and issue['observation']
            if issue['effects'] == 'unknown':
                old['effects'] = 'unknown'
            continue
        ledger[key] = dict(issue, id=key, request_id=rid, scope=s['authority']['scope'],
                           checks=q['checks'], actions=sorted(actions),
                           resources=sorted(resources), groups=sorted(groups), version=1 if not old else old['version'] + 1,
                           facts=facts(s, group, issue.get('fixture')), disputed=bool(old), phase_revision=q['phase_revision'])
    q['issues'] = issues


def relevant(s, q):
    groups, resources, actions, _ = footprint(s['plan'], q['checks'])
    if q.get('purpose') == 'diagnostic':
        more = footprint(s['plan'], q['checks'], True)
        groups.update(more[0])
        resources.update(more[1])
        actions.update(more[2])
        origin = s['authority']['issues'][q['diagnostic']['issue_id']]
        groups.update(origin['groups'])
        resources.update(origin['resources'])
        actions.update(origin['actions'])
    for issue in s['authority']['issues'].values():
        if (groups.intersection(issue['groups']) or resources.intersection(issue['resources'])
                or actions.intersection(issue['actions']) or issue['effects'] == 'unknown'
                or issue['code'] in ('USER_CANCELLED', 'HOST_PERMISSION_DENIED', 'EXECUTION_UNKNOWN')):
            yield issue


def inspection_key(s, q):
    return digest([s['authority']['scope'], s['plan'], sorted(q['checks']), q['agent_id'], q['generation'],
                   s['session_generation']])


def browser_assets(plan, ids):
    """Unspecified browser resources overlap, regardless of renamed checks."""
    cond = plan['conditions']
    assets = set()
    for check in plan['checks']:
        cid = check['id']
        if cid not in ids or check['kind'] != 'browser':
            continue
        raw = cond.get('browser_resources', {}).get(cid)
        if not raw:
            return ['*']
        fingerprint = plan['files'][raw]
        require(fingerprint, 'missing local browser input')
        assets.update(('group:' + cond['groups'][cid], 'path:' + raw, 'content:' + fingerprint))
    return sorted(assets)


def overlaps_browser(audit, plan, ids):
    prior, current = audit['resources'], browser_assets(plan, ids)
    return bool(prior and current and ('*' in prior or '*' in current or set(prior).intersection(current)))


def permit(s, q, rid):
    policy = s['authority']
    diagnostic = q['purpose'] == 'diagnostic'
    exception = None
    if diagnostic:
        d = q['diagnostic']
        issue = policy['issues'][d['issue_id']]
        require(issue['observation'] and not issue.get('resolved') and not issue['disputed']
                and issue['phase_revision'] == q['phase_revision'] and type(d['version']) is int
                and d == dict(issue_id=issue['id'], version=issue['version'], group=issue['group'],
                              request_id=issue['request_id']) and set(q['checks']) <= set(issue['checks'])
                and issue['group'] in footprint(s['plan'], q['checks'])[0], 'invalid diagnostic target')
        exception = issue['id']
        require(policy['diagnostics'].get(digest(d), rid) == rid, 'diagnostic already reserved')
    review = s['plan']['conditions']['supervision'] == 'review-required'
    if q.get('interaction'):
        browser_assets(s['plan'], q['checks'])
        for audit in policy.get('interrupted', {}).values():
            if overlaps_browser(audit, s['plan'], q['checks']):
                require(inspection_key(s, q) in audit['reviews'], 'review the interrupted browser exit before a new entry')
                review = True
    for issue in relevant(s, q):
        require(issue.get('resolved') or issue['id'] == exception, 'unresolved issue blocks this work')
        review = True
    key = inspection_key(s, q)
    require(not review or key in policy['inspected'], 'fresh read-only inspection required')
    return policy['inspected'].get(key, key)


PROBE = b'import os, sys\nsys.exit(0 if os.stat(sys.argv[1]).st_size else 1)\n'


def supervision(plan, checks, request):
    """Bind the reviewed foreground envelope, including ordered cleanup slack."""
    commands = request['commands']
    entries = plan['conditions']['entries']
    required = footprint(plan, checks)[3]
    budget, host = seconds(request['batch_budget']), seconds(request['host_timeout'])
    require(plan['conditions']['supervision'] == 'foreground' and required and request['stop_method'] == 'cancel-batch'
            and isinstance(commands, list) and sum(seconds(c['timeout']) for c in commands) <= budget
            and host >= budget + 65, 'insufficient foreground supervision or cleanup allowance')
    seen = set()
    for cmd in commands:
        cid = cmd['id']
        require(cid not in seen and cid in required and set(cmd['requires']) <= seen
                and digest(cmd) == entries[cid]['sha256'] and digest(cmd['argv']) == entries[cid]['action']
                and cmd['requires'] == entries[cid]['requires'] and cmd['cwd'] in plan['dirs'],
                'supervision evidence not bound to reviewed commands')
        seen.add(cid)
    require(seen == required, 'incomplete foreground coverage')
    return digest([commands, budget, host, request['stop_method']])


def authorize(s, q, rid, spec, now):
    policy = s['authority']
    require(policy['scope'] == scope(s) and rid not in policy['reservations'], 'obsolete or duplicate authorization')
    review = permit(s, q, rid)
    diagnostic = q['purpose'] == 'diagnostic'
    for issue in relevant(s, q):
        if issue['code'] == 'SUPERVISION_UNSUPPORTED':
            require(spec and not diagnostic and issue['resolved']['key'] == inspection_key(s, q)
                    and issue['resolved']['envelope'] == supervision(s['plan'], q['checks'], spec),
                    'changed foreground supervision requires reinspection')
    if spec:
        cond = s['plan']['conditions']
        nodes = cond['diagnostics' if diagnostic else 'entries']
        names = footprint(s['plan'], q['checks'], diagnostic)[3]
        require({cmd['id'] for cmd in spec['commands']} == names, 'missing transitive dependency')
        uses = {}
        for cmd in spec['commands']:
            node = nodes[cmd['id']]
            for key in ('action:' + node['action'], 'resource:' + node['resource']):
                for prior, mode in policy.get('uses', {}).get(key, {}).items():
                    require(mode == node['repeat'] == 'repeatable' or policy['reservations'][prior]['state'] == 'returned',
                            'one-shot resource already reserved or consumed')
                require(key not in uses or uses[key] == node['repeat'] == 'repeatable', 'duplicate one-shot operation')
                uses[key] = node['repeat']
            require(digest(cmd) == node['sha256'] and digest(cmd['argv']) == node['action']
                    and cmd['requires'] == node['requires'], 'unreviewed command or dependencies')
            if diagnostic:
                argv = cmd['argv']
                require(cmd['kind'] == 'build' and len(argv) == 5 and argv[1:3] == ['-I', '-B']
                        and s['plan']['files'].get(argv[3]) == hashlib.sha256(PROBE).hexdigest()
                        and s['plan']['files'].get(argv[4]) and not cmd['capture']['rules'],
                        'diagnostic must be a registered nonempty-file probe')
    bounds = window(q, spec)
    require(sum(bounds.values()) < 1800, 'work cannot fit even a fresh monitor')
    grant = dict(launcher='runner', request_id=rid, scope=policy['scope'], review=review,
                 plan_sha256=digest(s['plan']), session_generation=s['session_generation'],
                 generation=q['generation'], agent_id=q['agent_id'], bounds=bounds, expires=now + 1800)
    policy['reservations'][rid] = dict(grant=digest(grant), state='reserved')
    if spec:
        for key, repeat in uses.items():
            policy.setdefault('uses', {}).setdefault(key, {})[rid] = repeat
        if diagnostic:
            policy['diagnostics'][digest(q['diagnostic'])] = rid
        spec.update(grant=grant, purpose=q['purpose'])
    else:
        q.update(grant=grant, interaction_sha256=digest([grant, q['interaction']]))


def admit(s, q, now, stage):
    spec = q.get('batch')
    w = window(q, spec)
    m = s['monitor']
    require(m and m['ready'] and not s['monitor_hold'] and not s['monitor_candidate'], 'monitor not available')
    if stage == 'dispatch':
        q['hard_deadline'] = now + sum(w.values()) - w['margin']
    else:
        require(now < q['deadline'], 'request expired')
    remaining = sum(w.values()) - (0 if stage == 'dispatch' else w['dispatch'])
    if stage == 'launch':
        remaining -= w['preflight']
    until = m['expires']
    if q['mode'] == 'work':
        grant = (spec or q)['grant']
        rid = grant['request_id']
        policy = s['authority']
        require(grant['launcher'] == 'runner' and grant['scope'] == policy['scope'] == scope(s)
                and policy['reservations'][rid] == dict(grant=digest(grant), state='reserved')
                and grant['plan_sha256'] == digest(s['plan']) and grant['bounds'] == w
                and grant['review'] == permit(s, q, rid) and grant['session_generation'] == s['session_generation']
                and grant['generation'] == q['generation'] and grant['agent_id'] == q['agent_id'], 'invalid grant')
        until = min(until, grant['expires'])
    require(until - now > remaining and q['hard_deadline'] >= now + remaining - w['margin'],
            'insufficient serial monitor or request window')


def check_launch(state, q, spec, now):
    try:
        _check_launch(state, q, spec, now)
    except (AttributeError, KeyError, TypeError, OSError, OverflowError) as exc:
        raise ValueError('invalid launch binding') from exc


def _check_launch(state, q, spec, now):
    require(type(state['schema']) is type(spec['version']) is int and state['schema'] == spec['version'] == 3
            and 'privilege' not in spec and spec['grant']['launcher'] == 'runner'
            and q.get('batch') == spec and digest(spec) == q['batch_sha256']
            and spec['request_id'] == spec['grant']['request_id'] and q['purpose'] == spec['purpose']
            and q['acked'] is True and type(q.get('ack_revision')) is int and q.get('execution_task_id')
            and not q.get('frozen') and not q.get('sealed') and not q.get('report_started')
            and not state['monitor_hold'] and state['monitor']['ready'] and now < state['monitor']['expires']
            and state['phase'] == q['phase'] and state['session_id'] == q['session_id'], 'execution not authorized')
    # Once the batch is claimed the executor enforces its original hard limit;
    # do not charge elapsed work again, or interrupt a supervised handover.
    if (Path(spec['report']).parent / '.batch.json').exists():
        require(now < min(q['hard_deadline'], spec['grant']['expires'])
                and state['authority']['reservations'][spec['request_id']] ==
                dict(grant=digest(spec['grant']), state='reserved'), 'execution expired or revoked')
    else:
        admit(state, q, now, 'launch')


def seconds(value, zero=False):
    require(type(value) in (int, float) and math.isfinite(value) and (value > 0 or zero and value == 0),
            'invalid time bound')
    return value


def window(q, spec=None):
    w = q['window']
    require(set(w) == {'preflight', 'interaction', 'report', 'margin'} and seconds(w['preflight']) <= 600
            and seconds(w['report']) <= 600 and seconds(w['margin'])
            and bool(seconds(w['interaction'], True)) == bool(q.get('interaction')), 'invalid runner window')
    return dict(w, dispatch=120, execution=seconds(spec['host_timeout']) if spec else 0)
