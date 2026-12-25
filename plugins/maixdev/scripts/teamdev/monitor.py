"""Emit bounded diagnostic events for one interactive teamdev monitor generation."""

import argparse
import hashlib
import json
import math
import re
import sys
import time
from pathlib import Path


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate state field')
    return result


def load(task):
    path = task / '.runtime/state.json'
    if not task.is_absolute() or path.resolve(strict=True) != path or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError('unsafe state path')
    with path.open(encoding='utf-8') as stream:
        state = json.load(stream, object_pairs_hook=unique)
    checksum = state.pop('checksum')
    raw = json.dumps(state, sort_keys=True, allow_nan=False).encode()
    if (type(state['schema']) is not int or state['schema'] not in (1, 2, 3)
            or state['task_dir'] != str(task) or hashlib.sha256(raw).hexdigest() != checksum):
        raise ValueError('invalid state')
    if state['schema'] == 3:
        progress = state.get('progress')
        if (not isinstance(progress, dict) or type(progress.get('version')) is not int
                or progress['version'] != 1 or not {'monitor_candidate', 'monitor_hold', 'monitor'} <= state.keys()):
            raise ValueError('invalid monitor protocol')
    elif {'authority', 'monitor_candidate', 'monitor_hold'} & state.keys():
        raise ValueError('mixed monitor protocol')
    return state


class Watch:
    def __init__(self, generation, boot, start, ttl):
        self.generation = generation
        self.boot = boot
        self.last = start
        self.end = start + ttl
        self.renewed = False
        self.alerts = {}
        self.done = False

    def event(self, kind, **fields):
        return {'event': kind, 'monitor_generation': self.generation, **fields}

    def registered(self, state, now):
        """Only the current ready generation can observe business deadlines."""
        candidate = state['monitor_candidate']
        active = state['monitor']
        waiting = candidate and candidate['generation'] == self.generation
        selected = candidate if waiting else active
        if not selected or selected['generation'] != self.generation:
            self.done = True
            return False
        if (type(selected['generation']) is not int or type(selected['ready']) is not bool
                or selected['started'] > now or selected['ready_deadline'] != selected['started'] + 30
                or not waiting and state['monitor_generation'] != self.generation):
            raise ValueError('invalid generation')
        if waiting and (not active or not active['ready'] or active['expires'] <= now
                        or state['monitor_hold'] or selected['ready']):
            raise ValueError('lost predecessor')
        if not selected['ready']:
            if now >= min(self.end, selected['ready_deadline']):
                raise ValueError('ready window expired')
            return False
        if state['monitor_hold'] or not selected['started'] < selected['expires'] <= self.end:
            raise ValueError('invalid monitor window')
        self.end = selected['expires']
        return True

    def check(self, state, now):
        if state['boot_id'] != self.boot or now < self.last or now < state['updated']:
            raise ValueError('clock discontinuity')
        self.last = now
        if type(state['monitor_generation']) is not int or not isinstance(state['phase'], str):
            raise ValueError('invalid registration')
        v3 = state.get('schema') == 3
        if (not v3 and state['monitor_generation'] != self.generation) or state['phase'] in {
            'cancelled', 'closed', 'approval', 'summary',
        }:
            self.done = True
            return []
        if v3:
            if not self.registered(state, now):
                return []
            if now >= self.end:
                self.done = True
                return [self.event('expired')]
        events = []
        current = {}
        for request, item in state['pending'].items():
            if 'exit' in item:
                continue
            frozen = bool(item.get('frozen'))
            deadline = item['stop_deadline'] if frozen else item['deadline']
            acked = item['acked']
            if not re.fullmatch(r'[A-Za-z0-9_-]+', request) or type(acked) is not bool:
                raise ValueError('invalid request')
            if type(deadline) not in (int, float) or not math.isfinite(deadline) or deadline < 0:
                raise ValueError('invalid deadline')
            reason = 'exit-unverified' if frozen else ('no-progress' if acked else 'no-ack')
            if v3:
                epoch, handled = item['deadline_epoch'], item['alert_level']
                if type(epoch) is not int or epoch < 0 or type(handled) is not int or not 0 <= handled <= 3:
                    raise ValueError('invalid alert state')
                # Retry until acknowledged; neither a delayed poll nor handover
                # may advance the original reminder or escalation time.
                level = sum(now >= deadline + delay for delay in (0, 60, 120))
                if level > handled:
                    kind = (reason, 'reminder', 'unhandled')[level - 1]
                    events.append(self.event(kind, request_id=request, deadline=deadline,
                                             deadline_epoch=epoch, reason=reason, level=level,
                                             event_id=f'{request}:{epoch}:{reason}:{level}'))
                if level == 3:
                    self.done = True
                continue
            if now < deadline:
                continue
            # A new deadline acknowledges the last alert. Unrelated revisions do not.
            key = (request, deadline, reason)
            count, due = self.alerts.get(key, (0, deadline))
            if now >= due:
                kind = (reason, 'reminder', 'unhandled')[count]
                events.append(self.event(kind, request_id=request, deadline=deadline))
                count += 1
                due = now + 60
                if kind == 'unhandled':
                    self.done = True
            current[key] = count, due
        self.alerts = current
        if now >= self.end:
            self.done = True
            events.append(self.event('expired'))
        elif not self.renewed and now >= self.end - 60 and not (v3 and (self.done or state['monitor_candidate'])):
            self.renewed = True
            events.append(self.event('renew'))
        return events


def emit(event):
    print(json.dumps(event, allow_nan=False), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('task', type=Path)
    parser.add_argument('generation', type=int)
    parser.add_argument('--ttl', type=int, default=1800)
    args = parser.parse_args()
    if not 60 < args.ttl <= 1800:
        parser.error('ttl must be between 61 and 1800 seconds')
    try:
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        watch = Watch(args.generation, boot, time.monotonic(), args.ttl)
        first = True
        while not watch.done:
            events = watch.check(load(args.task), time.monotonic())
            if first and not watch.done:
                emit(watch.event('ready'))
                first = False
            for event in events:
                emit(event)
            if not watch.done:
                time.sleep(5)
        return int(any(event['event'] == 'unhandled' for event in events))
    except (OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError, OverflowError):
        # Neither the task path nor raw state belongs in an automatic chat message.
        emit({'event': 'watch-error', 'monitor_generation': args.generation})
        return 1


if __name__ == '__main__':
    sys.exit(main())
