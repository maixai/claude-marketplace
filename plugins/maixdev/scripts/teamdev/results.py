"""Collect bounded, plan-bound facts. Never emit a project's free-form output."""

import json


STREAMS = ("stdout", "stderr")
END = ("pass", "fail", "skip")
CONTROL = ("begin", "pause", "resume") + END
NOTICES = ("diagnostic", "build_error", "cached")
EVENTS = CONTROL + NOTICES + ("detail",)


def require(ok, message="invalid capture specification"):
    if not ok:
        raise ValueError(message)


def fields(obj, keys):
    require(isinstance(obj, dict) and obj.keys() == set(keys.split()))


def text(value):
    return isinstance(value, str) and value.isprintable() and bool(value.strip())


def positive(value):
    return type(value) is int and value > 0


def _id_char(char):
    return char.isalnum() or char == "_"


def contains_id(line, identity):
    # Do not accept a substring of another identifier as a standalone name.
    start = line.find(identity)
    while start >= 0:
        end = start + len(identity)
        if ((not start or not (_id_char(line[start - 1]) and _id_char(identity[0])))
                and (end == len(line) or not (_id_char(line[end]) and _id_char(identity[-1])))):
            return True
        start = line.find(identity, start + 1)
    return False


class _Plan:
    """Index only approved names. No index grows with unrecognized output."""

    def __init__(self, command, checks):
        require(isinstance(command, dict) and text(command.get("id")))
        self.command = command["id"]
        cap = command.get("capture")
        fields(cap, "format stream approval_ref limits mapping rules")
        self.fmt, self.stream = cap["format"], cap["stream"]
        self.mapping, self.limits = cap["mapping"], cap["limits"]
        fields(self.limits, "event_bytes output_bytes buffer_bytes")
        require(all(positive(n) for n in self.limits.values()))
        require(self.limits["buffer_bytes"] >= len(STREAMS) * self.limits["event_bytes"])
        require(text(cap["approval_ref"]) and isinstance(cap["rules"], list))
        require(self.fmt in ("build", "text-lines", "json-lines"))
        build = self.fmt == "build"
        require(command.get("kind") == ("build" if build else "test"))
        require(self.stream is None if build else self.stream in STREAMS)
        require(isinstance(checks, list) and checks)
        self.cases, self.owners, self.by_check = {}, {}, {}
        for check in checks:
            require(isinstance(check, dict) and text(check.get("id")))
            cid, cases = check["id"], check.get("cases")
            require(cid not in self.by_check and check.get("command") == self.command
                    and check.get("kind") == command["kind"] and isinstance(cases, list)
                    and bool(cases) != build)
            self.by_check[cid] = {}
            for case in cases:
                require(isinstance(case, dict) and text(case.get("suite")) and text(case.get("test"))
                        and positive(case.get("attempts")))
                key = (case["suite"], case["test"])
                require(key not in self.cases, "ambiguous case identity")
                self.cases[key] = (cid, case["attempts"])
                self.by_check[cid].setdefault(key[1], set()).add(key[0])
                self.owners.setdefault(key[0], set()).add(cid)
        self.events, self.controls, self.details = {}, {}, {}
        self.notices = {s: [] for s in STREAMS}
        self.suite_starts = set()
        if self.fmt == "json-lines":
            self._mapping()
        else:
            require(self.mapping is None)
        for rule in cap["rules"]:
            self._rule(rule)
        if self.fmt == "text-lines":
            self._text_controls()

    def _mapping(self):
        m = self.mapping
        keys = "event_key suite_key case_key attempt_key detail_key"
        fields(m, keys + " events")
        names = [m[k] for k in keys.split() if m[k] is not None]
        require(text(m["event_key"]) and text(m["case_key"]) and all(map(text, names))
                and len(names) == len(set(names)) and isinstance(m["events"], list) and m["events"])
        require(m["suite_key"] is not None or len(self.owners) == 1)
        for item in m["events"]:
            fields(item, "value level event")
            value, level, event = item["value"], item["level"], item["event"]
            require(text(value) and level in ("case", "suite", "either", "diagnostic") and event in EVENTS)
            require(level != "diagnostic" or event in NOTICES)
            require(event != "detail" or m["detail_key"] is not None)
            levels = ("case", "suite") if level in ("either", "diagnostic") else (level,)
            for target in levels:
                require((value, target) not in self.events, "ambiguous event mapping")
                self.events[value, target] = (level, event)
                if target == "suite" and event == "begin":
                    self.suite_starts.update(self.owners)
        for level in ("case", "suite"):
            require(any(k[1] == level and v[1] in END for k, v in self.events.items()))
        require(any(k[1] == "case" and v[1] == "begin" for k, v in self.events.items()))

    def _rule(self, rule):
        fields(rule, "stream check_id test_id event match token code source")
        stream, cid, test = rule["stream"], rule["check_id"], rule["test_id"]
        event, token, source = rule["event"], rule["token"], rule["source"]
        require(stream in STREAMS and text(cid) and cid in self.by_check and event in EVENTS
                and rule["match"] in ("exact", "prefix", "contains") and text(rule["code"]))
        for literal in (token, source):
            if literal is not None:
                require(text(literal) and len(literal.encode()) <= self.limits["event_bytes"])
        require(token is not None and (test is None or text(test)))
        key = None
        if test is not None:
            suites = self.by_check[cid].get(test, set())
            require(len(suites) == 1, "rule needs a unique case")
            key = (next(iter(suites)), test)
        if event in CONTROL:
            require(self.fmt == "text-lines" and stream == self.stream and rule["match"] == "exact")
            if key is None:
                suites = [s for s, owners in self.owners.items() if cid in owners]
                require(len(suites) == 1, "rule needs a unique suite")
                key = (suites[0], None)
                if event == "begin":
                    self.suite_starts.add(key[0])
            self.controls.setdefault(token, []).append((key, event))
        elif event == "detail":
            require(key is not None and stream == self.stream and source is not None
                    and (self.mapping is None or self.mapping["detail_key"] is not None))
            self.details.setdefault(key, []).append(rule)
        else:
            require(self.mapping is None or stream != self.stream or self.mapping["detail_key"] is not None)
            self.notices[stream].append((key, rule))

    def _text_controls(self):
        starts = set()
        ends = set()
        for token, choices in self.controls.items():
            for key, event in choices:
                if event == "begin":
                    require(key[1] is None or contains_id(token, key[1]))
                    starts.add(key)
                if event in END:
                    ends.add(key)
        require(self.cases.keys() <= ends and all((s, None) in ends for s in self.owners),
                "missing text terminal rule")
        for token, choices in self.controls.items():
            require(len({key for key, _ in choices}) == len(choices), "ambiguous text status")
            for key, event in choices:
                if key[1] is None or event == "begin" or key not in starts:
                    require(len(choices) == 1, "ambiguous text identity")
                if key[1] is not None and key not in starts:
                    require(event in END and contains_id(token, key[1]), "inexact text identity")
        self.starts = starts


def validate_capture(command, checks):
    _Plan(command, checks)


def _unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate event field")
    return obj


def _invalid_number(_):
    raise ValueError("invalid event number")


def _matches(rule, line):
    token = rule["token"]
    if rule["match"] == "exact":
        return line == token
    if rule["match"] == "prefix":
        return line.startswith(token)
    return token in line


class Collector:
    """Emit facts synchronously; the writer charges the final encoded byte count."""

    def __init__(self, command, checks, emit):
        self.plan = _Plan(command, checks)
        self.emit = emit
        self.buffers = {s: bytearray() for s in STREAMS}
        self.diagnostics = {s: 0 for s in STREAMS}
        self.seq = 0
        self.closed = self.failed = self.cached = self.build_error = False
        self.suites = {}
        self.rounds = {s: 0 for s in self.plan.owners}
        self.completed = {k: 0 for k in self.plan.cases}
        self.active, self.seen, self.classified = {}, set(), set()
        self.current = None

    def _write(self, event, **facts):
        self.seq += 1
        # Every encoded event costs at least one byte, even with a custom sink.
        require(self.seq <= self.plan.limits["output_bytes"], "event count exceeded")
        try:
            self.emit(dict(command_id=self.plan.command, seq=self.seq, event=event, **facts))
        except OSError:
            raise ValueError("result write failed") from None

    def feed(self, stream, data):
        require(not self.closed and stream in STREAMS and isinstance(data, bytes), "invalid capture input")
        self.closed = True
        buf = self.buffers[stream]
        start = 0
        # Only the current line and one unfinished line on the other stream can
        # occupy the parsing budget. Do not copy or split an entire read chunk.
        while start < len(data):
            stop = data.find(b"\n", start)
            end = len(data) if stop == -1 else stop
            require(len(buf) + end - start <= self.plan.limits["event_bytes"], "event too large")
            buf.extend(memoryview(data)[start:end])
            if stop == -1:
                break
            if buf.endswith(b"\r"):
                buf.pop()
            # Preserve literal cache/error markers next to non-UTF-8 diagnostics.
            # The selected event stream, in contrast, must decode strictly.
            try:
                line = buf.decode("utf-8", "strict" if stream == self.plan.stream else "surrogateescape")
            except UnicodeError:
                raise ValueError("invalid event encoding") from None
            buf.clear()
            if stream != self.plan.stream:
                self._notice(stream, line)
            elif self.plan.fmt == "json-lines":
                self._json(line)
            else:
                self._text(line)
            start = end + 1
        self.closed = False

    def _notice(self, stream, line, key=None, event=None, facts=None):
        # Diagnostic channels cannot establish case identity or lifecycle.
        matched = False
        if event in NOTICES:
            self._category(event, stream, facts or {})
        if line is not None:
            for target, rule in self.plan.notices[stream]:
                # A null test_id applies to the entire command, not just the
                # suite that owns the check used to register this rule.
                if key is not None and target is not None and target != key:
                    continue
                if _matches(rule, line):
                    matched = True
                    self._category(rule["event"], stream, dict(facts or {}, code=rule["code"]))
        if not matched and event is None:
            self.diagnostics[stream] += 1

    def _category(self, event, stream, facts):
        self.cached |= event == "cached"
        self.build_error |= event == "build_error"
        self._write(event, stream=stream, count=1, **facts)

    def _detail(self, line, key, facts, required=False):
        matches = [r for r in self.plan.details.get(key, ())
                   if _matches(r, line) and contains_id(line, r["source"])]
        if len(matches) == 1:
            self.classified.add((key, facts["attempt"]))
            self._write("detail", code=matches[0]["code"], source=matches[0]["source"], **facts)
        elif required or matches:
            self._write("detail", code="unclassified", **facts)
        return bool(matches)

    def _json(self, line):
        try:
            obj = json.loads(line, object_pairs_hook=_unique, parse_constant=_invalid_number)
        except (ValueError, RecursionError, OverflowError):
            raise ValueError("invalid structured event") from None
        m = self.plan.mapping
        require(isinstance(obj, dict) and text(obj.get(m["event_key"])), "missing event kind")
        has_case = m["case_key"] in obj
        mapped = self.plan.events.get((obj[m["event_key"]], "case" if has_case else "suite"))
        require(mapped, "unmapped event or level")
        level, event = mapped
        line = obj.get(m["detail_key"])
        require(line is None or isinstance(line, str), "invalid detail type")
        if level == "diagnostic":
            self._notice(self.plan.stream, line, event=event)
            return
        suite = obj.get(m["suite_key"]) if m["suite_key"] else next(iter(self.plan.owners))
        test = obj.get(m["case_key"])
        key = (suite, test)
        require(text(suite) and suite in self.plan.owners and (not has_case or text(test) and key in self.plan.cases),
                "unplanned event identity")
        attempt = obj.get(m["attempt_key"])
        if m["attempt_key"] and (has_case or m["attempt_key"] in obj):
            require(positive(attempt), "missing or invalid attempt")
        self._event(key, event, attempt, line)

    def _text(self, line):
        choices = self.plan.controls.get(line)
        if choices:
            if self.current is not None:
                choices = [(k, e) for k, e in choices if k == self.current]
            require(len(choices) == 1, "ambiguous or interleaved text event")
            key, event = choices[0]
            if key[1] is not None and self.current is None:
                if key not in self.plan.starts:
                    self._event(key, "begin")
                self.current = key
            self._event(key, event, line=line)
            if event in END:
                self.current = None
            return
        facts = self._facts(self.current, self.completed[self.current] + 1) if self.current else None
        if self.current and self._detail(line, self.current, facts):
            self._notice(self.plan.stream, line, self.current, "detail", facts)
        else:
            self._notice(self.plan.stream, line, self.current, facts=facts)

    def _facts(self, key, attempt):
        suite, test = key
        facts = dict(suite=suite, test=test, attempt=attempt)
        if test is not None:
            facts["check_id"] = self.plan.cases[key][0]
        return facts

    def _event(self, key, event, attempt=None, line=None):
        suite, test = key
        if test is None:
            attempt = attempt if attempt is not None else self.rounds[suite] + 1
            require(attempt == self.rounds[suite] + 1, "wrong suite attempt")
        else:
            attempt = attempt if attempt is not None else self.completed[key] + 1
            require(attempt <= self.plan.cases[key][1], "extra attempt")
        facts = self._facts(key, attempt)
        if event in NOTICES:
            self._notice(self.plan.stream, line, key, event, facts)
            return
        if event == "begin" and (test is None or suite not in self.suites):
            require(suite not in self.suites and (test is None or suite not in self.plan.suite_starts),
                    "missing or duplicate suite start")
            self.suites[suite] = dict(paused=False, failed=False, active=0, count=0)
        state = self.suites.get(suite)
        require(state is not None, "inactive suite")
        identity = (key, attempt)
        if test is not None:
            require(not state["paused"], "suite is paused")
            if event == "begin":
                require(identity not in self.active and identity not in self.seen, "duplicate case start")
                self.active[identity] = False
                state["active"] += 1
            require(identity in self.active, "inactive case")
        if line is not None:
            self._notice(self.plan.stream, line, key, event, facts)
            self._detail(line, key, facts, required=event == "detail")
        if event == "detail":
            require(line is not None, "missing detail")
            return
        paused = state["paused"] if test is None else self.active[identity]
        require(paused == (event == "resume"), "invalid pause transition")
        if event in ("pause", "resume"):
            if test is None:
                state["paused"] = event == "pause"
            else:
                self.active[identity] = event == "pause"
        if event in END:
            self.failed |= event == "fail"
            if test is None:
                require(state["count"] and not state["active"], "empty or unfinished suite")
                require(not state["failed"] or event == "fail", "contradictory suite result")
                del self.suites[suite]
                self.rounds[suite] += 1
            else:
                del self.active[identity]
                if event == "fail" and identity not in self.classified:
                    facts["code"] = "unclassified"
                self.classified.discard(identity)
                if self.plan.mapping and self.plan.mapping["attempt_key"]:
                    self.seen.add(identity)
                self.completed[key] += 1
                state["active"] -= 1
                state["count"] += 1
                state["failed"] |= event == "fail"
        self._write(event, **facts)

    def finish(self, exit_code):
        require(not self.closed, "capture already closed")
        self.closed = True
        require(type(exit_code) is int and exit_code >= 0, "abnormal exit")
        require(not any(self.buffers.values()), "partial output line")
        for stream, count in self.diagnostics.items():
            if count:
                self._write("diagnostic", stream=stream, count=count, code="unclassified")
        require(not self.cached, "cached execution")
        if self.plan.fmt == "build":
            require(exit_code or not self.build_error, "build status contradicts exit")
            self._write("fail" if exit_code else "pass", level="build")
            return
        require(not self.suites and not self.active and all(self.rounds.values()), "incomplete suite")
        require(all(self.completed[k] == spec[1] for k, spec in self.plan.cases.items()), "missing attempts")
        require(bool(exit_code) == (self.failed or self.build_error), "events contradict exit")
