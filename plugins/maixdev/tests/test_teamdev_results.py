"""Exercise the approved capture boundary without a workspace, model or service."""

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


MODULE = Path(__file__).resolve().parents[1] / "scripts/teamdev/results.py"
SPEC = importlib.util.spec_from_file_location("capture", MODULE)
results = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(results)


def check(name="C", suite="s", tests=("leaf",), attempts=1):
    return dict(id=name, kind="test", command="run", ac=["AC-1"], cases=[
        dict(suite=suite, test=test, attempts=attempts) for test in tests])


def rule(token, event, test="leaf", *, stream="stdout", match="exact", code="R", source=None, name="C"):
    return dict(stream=stream, check_id=name, test_id=test, event=event, match=match,
                token=token, code=code, source=source)


def command(fmt="json-lines", rules=None, stream="stdout", attempt=None):
    mapping = None
    if fmt == "json-lines":
        mapping = dict(event_key="op", suite_key="pkg", case_key="item", attempt_key=attempt,
                       detail_key="msg", events=[dict(value=value, event=value, level="either")
                       for value in ("begin", "pause", "resume", "fail", "pass", "skip", "detail")])
    capture = dict(format=fmt, stream=stream, approval_ref="plan#capture", mapping=mapping,
                   limits=dict(event_bytes=512, buffer_bytes=1024, output_bytes=1000000), rules=rules or [])
    return dict(id="run", argv=["tool"], cwd="/tmp", timeout=10, requires=[],
                kind="build" if fmt == "build" else "test", capture=capture)


def record(event, test=None, suite="s", **other):
    obj = dict(op=event, pkg=suite, **other)
    if test is not None:
        obj["item"] = test
    return (json.dumps(obj) + "\n").encode()


def suite(test="leaf", status="pass"):
    return record("begin") + record("begin", test) + record(status, test) + record(status)


def collect(cmd, checks, output, exit_code=0, other=b""):
    rows = []
    c = results.Collector(cmd, checks, rows.append)
    c.feed("stderr", other)
    c.feed("stdout", output)
    c.finish(exit_code)
    return rows


class CaptureTest(unittest.TestCase):
    def test_closed_contract(self):
        cmd = command()
        cap = cmd["capture"]
        mapping = cap["mapping"]
        events = mapping["events"]
        limits = cap["limits"]
        self.assertIsNone(results.validate_capture(cmd, [check()]))
        for invalid in [dict(cap, extra=1), dict(cap, stream=None), dict(cap, approval_ref=""),
                        dict(cap, format="summary"), dict(cap, mapping=None), dict(cap, format="build"),
                        dict(cap, limits=dict(limits, event_bytes=True)),
                        dict(cap, limits=dict(limits, buffer_bytes=1023)),
                        dict(cap, limits=dict(limits, output_bytes=1.0)),
                        dict(cap, mapping=dict(mapping, events=[])),
                        dict(cap, mapping=dict(mapping, events=events + [dict(events[0], level="case")])),
                        dict(cap, mapping=dict(mapping, events=events + [dict(events[0], event="pass")])),
                        dict(cap, mapping=dict(mapping, case_key="pkg")),
                        dict(cap, mapping=dict(mapping, events=[dict(events[0], event="complete")])),
                        dict(cap, mapping=dict(mapping, events=[dict(events[0], level="diagnostic")])),
                        dict(cap, mapping=dict(mapping, suite_key=None, extra="bad"))]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                results.validate_capture(dict(cmd, capture=invalid), [check()])
        for invalid in [[check(tests=())], [], [check(attempts=True)], [check(), check("D")],
                        [check(), check(suite="other")], [dict(check(), command="wrong")],
                        [check(tests=("leaf\nspoof",))], [dict(check(), kind="build")]]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                results.validate_capture(cmd, invalid)
        mapping["suite_key"] = None
        with self.assertRaises(ValueError):
            results.validate_capture(cmd, [check(), check("D", "other")])
        self.assertEqual(collect(cmd, [check()], suite())[-1]["suite"], "s")

    def test_rules_cannot_rewrite_structured_results_or_execute_patterns(self):
        for bad in [rule("leaf", event) for event in ("begin", "pause", "resume", "pass", "skip", "fail")] + [
                rule("", "cached"), rule("x", "detail"), rule("x", "cached", match="regex"),
                rule("x", "cached", test="else"), rule("x", "cached", name="D"),
                rule("x" * 513, "diagnostic"), rule("x", "detail", stream="stderr", source="L1"),
                dict(rule("x", "cached"), extra=0)]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                results.validate_capture(command(rules=[bad]), [check()])

    def test_interleaved_identity_repeats_and_pause_do_not_advance_attempt(self):
        cmd = command()
        checks = [check(attempts=2), check("D", "t", ("leaf", "leaf/part"))]
        data = (record("begin") + record("begin", suite="t") + record("begin", "leaf")
                + record("pause", "leaf") + record("begin", "leaf", "t")
                + record("begin", "leaf/part", "t") + record("resume", "leaf")
                + record("pass", "leaf") + record("begin", "leaf")
                + record("fail", "leaf/part", "t") + record("fail", "leaf", "t")
                + record("fail", suite="t") + record("skip", "leaf") + record("pass"))
        rows = collect(cmd, checks, data, 1)
        self.assertEqual([(r["suite"], r["test"], r["attempt"], r["event"]) for r in rows
                          if r.get("test") and r["event"] in ("fail", "pass", "skip")],
                         [("s", "leaf", 1, "pass"), ("t", "leaf/part", 1, "fail"),
                          ("t", "leaf", 1, "fail"), ("s", "leaf", 2, "skip")])
        self.assertEqual([r["seq"] for r in rows], list(range(1, len(rows) + 1)))
        with self.assertRaises(ValueError):
            collect(cmd, checks, data.replace(b"leaf/part", b"leaf"), 1)

    def test_explicit_attempts_are_checked_not_just_counted(self):
        cmd = command(attempt="turn")
        data = (record("begin") + record("begin", "leaf", turn=1) + record("begin", "leaf", turn=2)
                + record("pass", "leaf", turn=2) + record("pass", "leaf", turn=1) + record("pass"))
        rows = collect(cmd, [check(attempts=2)], data)
        self.assertEqual([r["attempt"] for r in rows if r.get("test")], [1, 2, 2, 1])
        for wrong in (b"1", b"0", b"3", b"true", b"null", b'"2"'):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                collect(cmd, [check(attempts=2)], data.replace(b'"turn": 2', b'"turn": ' + wrong))
        with self.assertRaises(ValueError):
            collect(cmd, [check()], suite())

    def test_no_implicit_pass_from_counts_parent_exit_or_logs(self):
        for output, exit_code in [(b"", 0), (record("begin") + record("pass"), 0), (suite(), 1),
                                  (suite(status="fail"), 0), (suite(), True), (suite(), -9),
                                  (suite("other"), 0), (suite() + suite(), 0),
                                  (suite().replace(record("begin", "leaf"), b""), 0),
                                  (suite().replace(record("pass"), b""), 0),
                                  (suite().replace(record("pass", "leaf"), record("pause", "leaf")), 0),
                                  (suite().replace(record("pass", "leaf"), record("fail", "leaf")), 1),
                                  (suite().replace(record("begin", "leaf"), record("begin", "leaf") * 2), 0),
                                  (suite().replace(record("begin", "leaf"), record("resume", "leaf")), 0)]:
            with self.subTest(output=output), self.assertRaises(ValueError):
                collect(command(), [check()], output, exit_code)
        with self.assertRaises(ValueError):
            collect(command(), [check(attempts=2)], suite())
        with self.assertRaises(ValueError):
            collect(command(), [check(tests=("leaf", "leaf/part"))], suite(status="fail"), 1)

    def test_json_either_distinguishes_absence_from_bad_identity(self):
        for value in (None, "", True, [], "unregistered"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                collect(command(), [check()], suite().replace(record("pass"), record("pass", item=value)))
        cmd = command()
        cmd["capture"]["mapping"]["events"][0]["level"] = "case"
        with self.assertRaises(ValueError):
            collect(cmd, [check()], suite())

    def test_secret_free_even_for_corrupt_json_duplicate_keys_and_forged_control(self):
        for bad in [b"SENTINEL\n", b'[]\n', b'\xff\n', b'{}\n', b'{"op":"pass","op":"pass"}\n',
                    b'{"op":"pass","msg":{"x":1,"x":2}}\n', b'{"op":"pass","x":NaN}\n',
                    b'{"status":"finished","executor":"SENTINEL"}\n', record("SENTINEL"),
                    record("begin", "SENTINEL"), b'[' * 2000 + b'\n']:
            with self.subTest(bad=bad[:20]), self.assertRaises(ValueError) as caught:
                collect(command(), [check()], bad + suite())
            self.assertNotIn("SENTINEL", str(caught.exception))
        rows = collect(command(), [check()], suite(), other=b'\xffSENTINEL\n{"status":"finished"}\n')
        self.assertNotIn("SENTINEL", str(rows))
        self.assertNotIn("finished", str(rows))
        self.assertEqual(sum(r["count"] for r in rows if r["event"] == "diagnostic"), 2)

    def test_limits_cross_chunk_boundaries_and_finish_is_final(self):
        rows = []
        c = results.Collector(command(), [check()], rows.append)
        c.feed("stderr", b"z" * 512)
        for byte in suite():
            c.feed("stdout", bytes([byte]))
        c.feed("stderr", b"\n" + b"z\n" * 10000)
        c.finish(0)
        self.assertLess(len(rows), 10)
        with self.assertRaises(ValueError):
            c.finish(0)
        with self.assertRaises(ValueError):
            c.feed("stdout", suite())
        for stream in ("stdout", "stderr"):
            c = results.Collector(command(), [check()], rows.append)
            c.feed(stream, b"z" * 512)
            with self.assertRaises(ValueError):
                c.feed(stream, b"z\n")
        with self.assertRaises(ValueError):
            collect(command(), [check()], suite()[:-1])
        with self.assertRaises(ValueError):
            collect(command(), [check()], suite(), other=b"partial")

    def test_stream_direction_cache_and_build_error(self):
        cmd = command(stream="stderr", rules=[rule("cache hit", "cached", None, match="contains")])
        self.assertEqual(collect(cmd, [check()], b"log\n", other=suite())[0]["event"], "begin")
        with self.assertRaises(ValueError):
            collect(cmd, [check()], suite())
        with self.assertRaises(ValueError):
            collect(cmd, [check()], b"notice: cache hit\n", other=suite())
        cmd = command()
        mapping = cmd["capture"]["mapping"]
        mapping["events"] += [dict(value="reuse", level="diagnostic", event="cached"),
                              dict(value="compile", level="diagnostic", event="build_error")]
        for event in ("reuse", "compile"):
            with self.subTest(event=event), self.assertRaises(ValueError):
                collect(cmd, [check()], record(event) + suite())
        cmd = command("build", [rule("error", "build_error", None, stream="stderr", match="prefix")], None)
        checks = [dict(check(tests=()), kind="build")]
        rows = collect(cmd, checks, b"", 2, b"error SENTINEL\n")
        self.assertEqual([r["event"] for r in rows], ["build_error", "fail"])
        self.assertNotIn("SENTINEL", str(rows))
        with self.assertRaises(ValueError):
            collect(cmd, checks, b"", 0, b"error SENTINEL\n")
        with self.assertRaises(ValueError):
            results.validate_capture(dict(cmd, kind="test"), [check()])

    def test_detail_requires_same_identity_attempt_position_and_record(self):
        cmd = command(rules=[rule("got 2 want 3", "detail", source="L12:", match="contains", code="SUM")])
        data = (record("begin") + record("begin", "leaf") + record("begin", "other")
                + record("detail", "other", msg="L12: got 2 want 3") + record("fail", "other")
                + record("detail", "leaf", msg="L12:") + record("detail", "leaf", msg="got 2 want 3")
                + record("detail", "leaf", msg="L12: got 2 want 3 SENTINEL") + record("fail", "leaf")
                + record("fail"))
        rows = collect(cmd, [check(tests=("leaf", "other"))], data, 1)
        details = [r for r in rows if r["event"] == "detail"]
        self.assertEqual([r["code"] for r in details], ["unclassified"] * 3 + ["SUM"])
        self.assertEqual(details[-1]["source"], "L12:")
        self.assertNotIn("SENTINEL", str(rows))
        self.assertNotIn("got 2", str(rows))
        cmd["capture"]["rules"].append(rule("want 3", "detail", source="L12:", match="contains", code="B"))
        self.assertNotIn("SUM", str(collect(cmd, [check(tests=("leaf", "other"))], data, 1)))

    def test_text_exact_combined_or_scoped_only(self):
        rules = [rule("ok leaf", "pass"), rule("start other", "begin", "other"),
                 rule("OK", "pass", "other"), rule("done 2", "pass", None)]
        cmd = command("text-lines", rules)
        checks = [check(tests=("leaf", "other"))]
        raw = b"ok leaf\nstart other\nOK\ndone 2\n"
        rows = collect(cmd, checks, raw)
        self.assertEqual([r["event"] for r in rows], ["begin", "pass", "begin", "pass", "pass"])
        for output in (b"done 2\n", raw.replace(b"ok leaf", b"ok leaf (3s)"), raw.replace(b"OK", b"OK!"),
                       raw.replace(b"start other\n", b""), raw.replace(b"done 2", b"done 2 (3s)"),
                       raw.replace(b"OK", b"ok leaf\nOK"), raw.replace(b"ok leaf", b"ok leaf-2")):
            with self.subTest(output=output), self.assertRaises(ValueError):
                collect(cmd, checks, output, other=raw)
        for invalid in [dict(rules[0], match="prefix"), dict(rules[0], stream="stderr"),
                        dict(rules[0], token="ok"), dict(rules[0], token="ok leaflet"),
                        dict(rules[0], token="done 2")]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                results.validate_capture(command("text-lines", [invalid] + rules[1:]), checks)

    def test_command_notices_cross_suite_boundaries_but_case_rules_do_not(self):
        checks = [check("a", "one"), check("b", "two")]
        raw = (record("begin", suite="one") + record("begin", "leaf", "one")
               + record("pass", "leaf", "one") + record("pass", suite="one")
               + record("begin", suite="two") + record("begin", "leaf", "two")
               + record("detail", "leaf", "two", msg="marker")
               + record("pass", "leaf", "two") + record("pass", suite="two"))
        controls = [rule(f"start {name} leaf", "begin", name=name) for name in ("a", "b")]
        controls += [rule("OK", "pass", name=name) for name in ("a", "b")]
        controls += [rule(f"done {name}", "pass", None, name=name) for name in ("a", "b")]
        lines = b"start a leaf\nOK\ndone a\nstart b leaf\nmarker\nOK\ndone b\n"
        for fmt, data, rules in (("json-lines", raw, []), ("text-lines", lines, controls)):
            for event in ("cached", "build_error"):
                scoped = rule("marker", event, "leaf", name="a")
                rows = collect(command(fmt, rules + [scoped]), checks, data)
                self.assertNotIn(event, [r["event"] for r in rows])
                with self.subTest(fmt=fmt, event=event), self.assertRaises(ValueError):
                    collect(command(fmt, rules + [dict(scoped, test_id=None)]), checks, data)

    def test_source_and_case_names_treat_underscore_as_an_identifier_character(self):
        cmd = command(rules=[rule("mismatch", "detail", source="auth_test.py:12", match="contains", code="AUTH")])
        for source in ("other_auth_test.py:12", "auth_test.py:12_extra", "auth_test.py:12"):
            output = (record("begin") + record("begin", "leaf")
                      + record("detail", "leaf", msg=f"({source}) mismatch")
                      + record("fail", "leaf") + record("fail"))
            rows = collect(cmd, [check()], output, 1)
            with self.subTest(source=source):
                self.assertEqual(rows[2]["code"], "AUTH" if source == "auth_test.py:12" else "unclassified")
        checks = [check(tests=("test_pay",))]
        for name in ("test_pay", "test_pay_v2", "new_test_pay"):
            rules = [rule(f"PASS {name}", "pass", "test_pay"), rule("done", "pass", None)]
            cmd = command("text-lines", rules)
            if name == "test_pay":
                self.assertEqual(collect(cmd, checks, b"PASS test_pay\ndone\n")[1]["test"], name)
            else:
                with self.subTest(name=name), self.assertRaises(ValueError):
                    results.validate_capture(cmd, checks)

    def test_cache_marker_cannot_hide_inside_a_status_line_or_on_another_channel(self):
        rules = [rule("ok leaf (cached)", "pass"), rule("done", "pass", None),
                 rule("(cached)", "cached", match="contains")]
        with self.assertRaises(ValueError):
            collect(command("text-lines", rules), [check()], b"ok leaf (cached)\ndone\n")
        for log in (b"cache\n", b"\xffcache\n"):
            with self.subTest(log=log), self.assertRaises(ValueError):
                cmd = command(rules=[rule("cache", "cached", stream="stderr", match="contains")])
                collect(cmd, [check()], suite(), other=log)

    def test_separate_levels_and_repeated_suite_boundaries(self):
        cmd = command()
        cmd["capture"]["mapping"]["events"] = [
            dict(value=v, level=level, event=v) for level in ("case", "suite") for v in ("begin", "pass")]
        rows = collect(cmd, [check(attempts=2)], suite() * 2)
        self.assertEqual([r["attempt"] for r in rows], [1] * 4 + [2] * 4)
        with self.assertRaises(ValueError):
            collect(cmd, [check(attempts=2)], suite() + record("begin", "leaf")
                    + record("pass", "leaf") + record("pass"))

    def test_unclassified_failure_and_writer_fault_are_not_positive_evidence(self):
        rows = collect(command(), [check()], suite(status="fail"), 1)
        self.assertEqual([r.get("code") for r in rows if r.get("test") and r["event"] == "fail"],
                         ["unclassified"])

        def full(_):
            raise OSError("SENTINEL")

        c = results.Collector(command(), [check()], full)
        with self.assertRaises(ValueError) as caught:
            c.feed("stdout", suite())
        self.assertNotIn("SENTINEL", str(caught.exception))
        with self.assertRaises(ValueError):
            c.finish(0)

    def test_large_matrix_no_loss_or_total_only_proof(self):
        checks = [check(pkg, pkg, [f"matrix/{i}" for i in range(400)]) for pkg in ("a", "b", "c")]
        cmd = command(rules=[rule("mismatch", "detail", f"matrix/{i}", name=ck["id"],
                                  source="L7:", match="contains", code="DIFF")
                             for ck in checks for i in range(399)])
        data = bytearray()
        for ck in checks:
            pkg = ck["id"]
            data += record("begin", suite=pkg)
            for i in range(400):
                name = f"matrix/{i}"
                data += record("begin", name, pkg)
                if i < 399:
                    data += record("detail", name, pkg, msg="L7: mismatch SENTINEL")
                data += record("fail" if i < 399 else "pass", name, pkg)
            data += record("fail", suite=pkg)
        rows = collect(cmd, checks, bytes(data), 1)
        self.assertEqual({(r["suite"], r["test"]) for r in rows if r.get("code") == "DIFF"},
                         {(pkg, f"matrix/{i}") for pkg in ("a", "b", "c") for i in range(399)})
        self.assertEqual([r["test"] for r in rows if r["event"] == "pass"], ["matrix/399"] * 3)
        self.assertNotIn("SENTINEL", str(rows))


# These are small standalone programs with real assertions and runtime errors.
# Their reporting formats differ independently of the entrypoint or suffix.
PYTHON_CASES = '''import json, sys

def price(n):
    return n * 2

def emit(action, test=None, message=None):
    if mode == "text":
        print(action + " " + test if test else action + " suite")
        if message:
            print(message)
    else:
        row = {mode: action, "pkg": "s"}
        if test:
            row["item"] = test
        if message:
            row["msg"] = message
        print(json.dumps(row))

mode = sys.argv[1]
failed = False
emit("begin")
for name, n in [("control", 2), ("diff", 1), ("crash", None)]:
    emit("begin", name)
    try:
        assert price(n) == 4, "price: expected 4 SENTINEL"
    except Exception as error:
        failed = True
        if mode == "text":
            print(error)
        else:
            emit("detail", name, str(error))
        emit("fail", name)
    else:
        emit("pass", name)
emit("fail" if failed else "pass")
sys.exit(int(failed))
'''

RUBY_CASES = '''def price(n)
  n * 2
end
failed = false
puts "begin suite"
[["control", 2], ["diff", 1], ["crash", nil]].each do |name, n|
  puts "begin #{name}"
  begin
    raise "price: expected 4 SENTINEL" unless price(n) == 4
    puts "pass #{name}"
  rescue StandardError => error
    failed = true
    puts error.message.lines.first
    puts "fail #{name}"
  end
end
puts failed ? "fail suite" : "pass suite"
exit(failed ? 1 : 0)
'''


class OfflineProjectsTest(unittest.TestCase):
    @unittest.skipUnless(Path("/usr/bin/ruby").is_file(), "local Ruby fixture unavailable")
    def test_mixed_projects_renamed_fields_entrypoints_and_format_swap(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            checks = [check(tests=("control", "diff", "crash"))]
            expected = [("control", "pass"), ("diff", "fail"), ("crash", "fail")]
            for folder, entry, source, mode in [("a", "check.py", PYTHON_CASES, "op"),
                                                ("b", "check.rb", RUBY_CASES, "text"),
                                                ("odd", "run.unknown", PYTHON_CASES, "action"),
                                                ("odd", "run.unknown", PYTHON_CASES, "text")]:
                directory = root / folder
                directory.mkdir(exist_ok=True)
                path = directory / entry
                path.write_text(source)
                argv = ([sys.executable, "-I", "-B", str(path), mode] if source == PYTHON_CASES
                        else ["/usr/bin/ruby", str(path)])
                rules = [rule("expected 4", "detail", name, match="contains", source="price:", code="PRICE")
                         for name in ("diff", "crash")]
                if mode == "text":
                    rules += [rule(f"{event} {name or 'suite'}", event, name)
                              for name in (None, "control", "diff", "crash") for event in ("begin", "pass", "fail")]
                    cmd = command("text-lines", rules)
                else:
                    cmd = command(rules=rules)
                    cmd["capture"]["mapping"]["event_key"] = mode
                cmd.update(argv=argv, cwd=str(directory))
                results.validate_capture(cmd, checks)
                proc = subprocess.run(argv, cwd=directory, env={"HOME": work, "PATH": "/usr/bin:/bin"},
                                      stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
                self.assertEqual(proc.returncode, 1)
                self.assertIn(b"SENTINEL", proc.stdout)
                rows = collect(cmd, checks, proc.stdout, proc.returncode, proc.stderr)
                self.assertNotIn("SENTINEL", str(rows))
                self.assertEqual([(r["test"], r["event"]) for r in rows if r.get("test")
                                  and r["event"] in ("pass", "fail")], expected)
                self.assertEqual([r["test"] for r in rows if r.get("code") == "PRICE"], ["diff"])
                with self.assertRaises(ValueError):
                    collect(cmd, checks, proc.stdout.replace(b"crash", b"other"), proc.returncode)


if __name__ == "__main__":
    unittest.main()
