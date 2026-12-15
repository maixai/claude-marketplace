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
    if (type(state['schema']) is not int or state['schema'] not in (1, 2)
            or state['task_dir'] != str(task) or hashlib.sha256(raw).hexdigest() != checksum):
        raise ValueError('invalid state')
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

    def check(self, state, now):
        if state['boot_id'] != self.boot or now < self.last or now < state['updated']:
            raise ValueError('clock discontinuity')
        self.last = now
        if type(state['monitor_generation']) is not int or not isinstance(state['phase'], str):
            raise ValueError('invalid registration')
        if state['monitor_generation'] != self.generation or state['phase'] in {
            'cancelled', 'closed', 'approval', 'summary',
        }:
            self.done = True
            return []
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
            if now < deadline:
                continue
            # A new deadline acknowledges the last alert. Unrelated revisions do not.
            reason = 'exit-unverified' if frozen else ('no-progress' if acked else 'no-ack')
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
        elif not self.renewed and now >= self.end - 60:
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
