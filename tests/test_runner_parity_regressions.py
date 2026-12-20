"""Test-output trimming for every common runner, verbose and not, passing and failing.

``trimmer.test_runners`` names the runners a Bash command runs, also inside
compound commands (``cd pkg && go vet ./... && go test ./... 2>&1 | tail``);
``trimmer.filter_test_output(runner=...)`` then drops only those runners'
passing-test and progress lines. Failures with their messages, stack frames,
assertion diffs, compile errors and summary counts stay, and the full
original is saved as for every other reduction. All logs here are synthetic.
"""
import json
from pathlib import Path
import shutil
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import StoreCase, load, payload, run_hook  # noqa: E402
import entitled  # noqa: E402
entitled.install()
import ledger  # noqa: E402
import session  # noqa: E402
import trimmer  # noqa: E402

hook = load("hooks/trim-tool-output.py")


def lines(text):
    return text.split("\n")


def go_default(passes, failing=False):
    out = ["ok  \texample.com/app/pkg%03d\t0.%03ds" % (i, i % 900) for i in range(passes)]
    out += ["?   \texample.com/app/cmd/tool\t[no test files]"]
    if failing:
        out += ["--- FAIL: TestParse (0.00s)", "    parse_test.go:41: Parse(\"x\") = 3, want 4", "FAIL",
                "FAIL\texample.com/app/parse\t0.120s"]
    return "\n".join(out) + "\n"


def go_verbose(passes, failing=False):
    out = []
    for i in range(passes):
        out += ["=== RUN   TestCase%03d" % i, "--- PASS: TestCase%03d (0.00s)" % i]
    if failing:
        out += ["=== RUN   TestBroken", "    broken_test.go:12: got 5, want 4", "--- FAIL: TestBroken (0.00s)", "FAIL",
                "FAIL\texample.com/app\t0.310s"]
    else:
        out += ["PASS", "ok  \texample.com/app\t0.310s"]
    return "\n".join(out) + "\n"


def go_json(passes, failing=False):
    def event(action, test=None, output=None):
        value = {"Time": "2026-01-01T00:00:00Z", "Action": action, "Package": "example.com/app"}
        if test:
            value["Test"] = test
        if output is not None:
            value["Output"] = output
        return json.dumps(value)
    out = [event("start")]
    for i in range(passes):
        name = "TestCase%03d" % i
        out += [event("run", name), event("output", name, "=== RUN   %s\n" % name),
                event("output", name, "--- PASS: %s (0.00s)\n" % name), event("pass", name)]
    if failing:
        out += [event("run", "TestBroken"), event("output", "TestBroken", "=== RUN   TestBroken\n"),
                event("output", "TestBroken", "    broken_test.go:12: got 5, want 4\n"),
                event("output", "TestBroken", "--- FAIL: TestBroken (0.00s)\n"), event("fail", "TestBroken"),
                event("output", None, "FAIL\n"), event("fail")]
    else:
        out += [event("output", None, "PASS\n"), event("output", None, "ok  \texample.com/app\t0.3s\n"), event("pass")]
    return "\n".join(out) + "\n"


def pytest_verbose(passes, failing=False):
    out = ["============================= test session starts =============================="]
    out += ["tests/test_calc.py::test_case[%d] PASSED [%3d%%]" % (i, i * 100 // max(passes, 1)) for i in range(passes)]
    if failing:
        out += ["tests/test_calc.py::test_divide FAILED [100%]", "", "=================================== FAILURES ===================================",
                "_________________________________ test_divide __________________________________", "",
                "    def test_divide():", ">       assert divide(6, 3) == 3", "E       assert 2.0 == 3",
                "E        +  where 2.0 = divide(6, 3)", "", "tests/test_calc.py:12: AssertionError",
                "=========================== short test summary info ============================",
                "FAILED tests/test_calc.py::test_divide - assert 2.0 == 3",
                "======================= 1 failed, %d passed in 0.42s =======================" % passes]
    else:
        out += ["============================== %d passed in 0.42s ==============================" % passes]
    return "\n".join(out) + "\n"


def pytest_quiet(dots_lines, failing=False):
    out = ["." * 70 + " [ %2d%%]" % (i * 10) for i in range(dots_lines)]
    if failing:
        out += ["F" + "." * 10 + "                                                     [100%]",
                "=================================== FAILURES ===================================",
                "E       assert 2.0 == 3", "tests/test_calc.py:12: AssertionError",
                "FAILED tests/test_calc.py::test_divide - assert 2.0 == 3", "1 failed, %d passed in 1.0s" % (dots_lines * 70)]
    else:
        out += ["%d passed in 1.0s" % (dots_lines * 70)]
    return "\n".join(out) + "\n"


def jest(passes, failing=False):
    out = ["PASS src/math.test.js (1.2 s)"]
    out += ["  ✓ adds case %03d (3 ms)" % i for i in range(passes)]
    if failing:
        out += ["FAIL src/div.test.js", "  ✕ divides by two (5 ms)", "", "  ● div › divides by two", "",
                "    expect(received).toBe(expected) // Object.is equality", "", "    Expected: 3", "    Received: 2", "",
                "      at Object.<anonymous> (src/div.test.js:7:21)",
                "      at Promise.then.completed (node_modules/jest-circus/build/utils.js:298:28)"]
        out += ["Tests:       1 failed, %d passed, %d total" % (passes, passes + 1)]
    else:
        out += ["Tests:       %d passed, %d total" % (passes, passes)]
    return "\n".join(out) + "\n"


def vitest(passes, failing=False):
    out = [" RUN  v1.6.0 /work/app", ""]
    out += [" ✓ src/unit%03d.test.ts (4 tests) 3ms" % i for i in range(passes)]
    if failing:
        out += [" ❯ src/div.test.ts (1 test | 1 failed) 4ms", "   × divides by two", "     → expected 2 to be 3",
                "", " FAIL  src/div.test.ts > divides by two", "AssertionError: expected 2 to be 3",
                " ❯ src/div.test.ts:7:21", " Test Files  1 failed | %d passed (%d)" % (passes, passes + 1)]
    else:
        out += [" Test Files  %d passed (%d)" % (passes, passes)]
    out += ["      Tests  %d passed (%d)" % (passes * 4, passes * 4)]
    return "\n".join(out) + "\n"


def mocha(passes, failing=False):
    out = ["", "  calculator"]
    out += ["    ✔ handles case %03d" % i for i in range(passes)]
    if failing:
        out += ["    1) divides by two", "", "  %d passing (40ms)" % passes, "  1 failing", "",
                "  1) calculator", "       divides by two:", "", "      AssertionError [ERR_ASSERTION]: 2 == 3",
                "      + expected - actual", "", "      -2", "      +3", "",
                "      at Context.<anonymous> (test/calc.test.js:9:12)"]
    else:
        out += ["", "  %d passing (40ms)" % passes]
    return "\n".join(out) + "\n"


def node_spec(passes, failing=False):
    out = ["▶ calculator"]
    out += ["  ✔ handles case %03d (0.41ms)" % i for i in range(passes)]
    if failing:
        out += ["  ✖ divides by two (0.6ms)", "    AssertionError [ERR_ASSERTION]: Expected values to be strictly equal:",
                "    ", "    2 !== 3", "    ", "        at TestContext.<anonymous> (file:///work/app/test/calc.test.mjs:9:12)"]
    out += ["ℹ tests %d" % (passes + failing), "ℹ pass %d" % passes, "ℹ fail %d" % int(failing)]
    return "\n".join(out) + "\n"


def node_tap(passes, failing=False):
    out = ["TAP version 13"]
    for i in range(passes):
        out += ["# Subtest: handles case %03d" % i, "ok %d - handles case %03d" % (i + 1, i), "  ---",
                "  duration_ms: 0.4%02d" % i, "  ...",]
    if failing:
        out += ["# Subtest: divides by two", "not ok %d - divides by two" % (passes + 1), "  ---",
                "  duration_ms: 0.6", "  failureType: 'testCodeFailure'", "  error: 'Expected values to be strictly equal:\\n\\n2 !== 3\\n'",
                "  code: 'ERR_ASSERTION'", "  stack: |-", "    TestContext.<anonymous> (file:///work/app/test/calc.test.mjs:9:12)", "  ..."]
    out += ["1..%d" % (passes + failing), "# tests %d" % (passes + failing), "# pass %d" % passes,
            "# fail %d" % int(failing)]
    return "\n".join(out) + "\n"


def cargo(passes, failing=False, compile_error=False):
    out = ["   Compiling dep%02d v0.1.0" % i for i in range(12)] + ["   Compiling app v0.1.0 (/work/app)"]
    if compile_error:
        out += ["error[E0308]: mismatched types", " --> src/lib.rs:4:5", "  |", "4 |     \"x\"", "  |     ^^^ expected `i32`, found `&str`",
                "error: could not compile `app` (lib test) due to 1 previous error"]
        return "\n".join(out) + "\n"
    out += ["    Finished `test` profile [unoptimized + debuginfo] target(s) in 3.10s",
            "     Running unittests src/lib.rs (target/debug/deps/app-0123456789abcdef)", "", "running %d tests" % (passes + failing)]
    out += ["test tests::case_%03d ... ok" % i for i in range(passes)]
    if failing:
        out += ["test tests::divides ... FAILED", "", "failures:", "", "---- tests::divides stdout ----",
                "thread 'tests::divides' panicked at src/lib.rs:20:9:", "assertion `left == right` failed",
                "  left: 2", " right: 3", "", "failures:", "    tests::divides", "",
                "test result: FAILED. %d passed; 1 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.01s" % passes]
    else:
        out += ["", "test result: ok. %d passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.01s" % passes]
    return "\n".join(out) + "\n"


def dotnet(passes, failing=False):
    out = ["  Determining projects to restore...", "  All projects are up-to-date for restore.",
           "  App -> /work/app/bin/Debug/net8.0/App.dll", "  App.Tests -> /work/app/tests/bin/Debug/net8.0/App.Tests.dll",
           "Test run for /work/app/tests/bin/Debug/net8.0/App.Tests.dll (.NETCoreApp,Version=v8.0)",
           "Starting test execution, please wait...", "A total of 1 test files matched the specified pattern."]
    out += ["  Passed App.Tests.CalcTests.Case%03d [2 ms]" % i for i in range(passes)]
    if failing:
        out += ["  Failed App.Tests.CalcTests.Divides [4 ms]", "  Error Message:", "   Assert.Equal() Failure",
                "Expected: 3", "Actual:   2", "  Stack Trace:", "     at App.Tests.CalcTests.Divides() in /work/app/tests/CalcTests.cs:line 14",
                "Failed!  - Failed:     1, Passed:    %d, Skipped:     0, Total:    %d, Duration: 1 s - App.Tests.dll (net8.0)" % (passes, passes + 1)]
    else:
        out += ["Passed!  - Failed:     0, Passed:    %d, Skipped:     0, Total:    %d, Duration: 1 s - App.Tests.dll (net8.0)" % (passes, passes)]
    return "\n".join(out) + "\n"


# (runner label, command, log builder, a passing line that must go, lines that must stay when failing)
CASES = [
    ("go test", "go test ./...", go_default, "ok  \texample.com/app/pkg001\t0.001s",
     ["--- FAIL: TestParse (0.00s)", "    parse_test.go:41: Parse(\"x\") = 3, want 4", "FAIL\texample.com/app/parse\t0.120s",
      "?   \texample.com/app/cmd/tool\t[no test files]"]),
    ("go test -v", "go test -v ./...", go_verbose, "--- PASS: TestCase001 (0.00s)",
     ["=== RUN   TestBroken", "    broken_test.go:12: got 5, want 4", "--- FAIL: TestBroken (0.00s)", "FAIL\texample.com/app\t0.310s"]),
    ("pytest", "pytest -v", pytest_verbose, "tests/test_calc.py::test_case[1] PASSED [  2%]",
     [">       assert divide(6, 3) == 3", "E       assert 2.0 == 3", "E        +  where 2.0 = divide(6, 3)",
      "tests/test_calc.py:12: AssertionError", "FAILED tests/test_calc.py::test_divide - assert 2.0 == 3"]),
    ("pytest", "python3 -m pytest -q", pytest_quiet, "." * 70 + " [ 10%]",
     ["E       assert 2.0 == 3", "FAILED tests/test_calc.py::test_divide - assert 2.0 == 3", "1 failed, 2800 passed in 1.0s"]),
    ("jest", "npx jest", jest, "  ✓ adds case 001 (3 ms)",
     ["  ✕ divides by two (5 ms)", "    Expected: 3", "    Received: 2", "      at Object.<anonymous> (src/div.test.js:7:21)",
      "Tests:       1 failed, 40 passed, 41 total"]),
    ("vitest", "npx vitest run", vitest, " ✓ src/unit001.test.ts (4 tests) 3ms",
     ["   × divides by two", "AssertionError: expected 2 to be 3", " ❯ src/div.test.ts:7:21", " Test Files  1 failed | 40 passed (41)"]),
    ("mocha", "npx mocha", mocha, "    ✔ handles case 001",
     ["      AssertionError [ERR_ASSERTION]: 2 == 3", "      -2", "      +3", "      at Context.<anonymous> (test/calc.test.js:9:12)",
      "  40 passing (40ms)", "  1 failing"]),
    ("node:test", "node --test test/", node_spec, "  ✔ handles case 001 (0.41ms)",
     ["  ✖ divides by two (0.6ms)", "    2 !== 3", "        at TestContext.<anonymous> (file:///work/app/test/calc.test.mjs:9:12)",
      "ℹ pass 40", "ℹ fail 1"]),
    ("node:test", "node --test --test-reporter=tap test/", node_tap, "ok 2 - handles case 001",
     ["not ok 41 - divides by two", "  error: 'Expected values to be strictly equal:\\n\\n2 !== 3\\n'",
      "    TestContext.<anonymous> (file:///work/app/test/calc.test.mjs:9:12)", "# pass 40", "# fail 1"]),
    ("npm test", "npm test", jest, "  ✓ adds case 001 (3 ms)", ["    Expected: 3", "Tests:       1 failed, 40 passed, 41 total"]),
    ("npm test", "pnpm run test", vitest, " ✓ src/unit001.test.ts (4 tests) 3ms", ["AssertionError: expected 2 to be 3"]),
    ("npm test", "yarn test", mocha, "    ✔ handles case 001", ["      AssertionError [ERR_ASSERTION]: 2 == 3"]),
    ("cargo test", "cargo test", cargo, "test tests::case_001 ... ok",
     ["thread 'tests::divides' panicked at src/lib.rs:20:9:", "assertion `left == right` failed", "  left: 2", " right: 3",
      "test result: FAILED. 40 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.01s",
      "     Running unittests src/lib.rs (target/debug/deps/app-0123456789abcdef)"]),
    ("dotnet test", "dotnet test", dotnet, "  Passed App.Tests.CalcTests.Case001 [2 ms]",
     ["  Failed App.Tests.CalcTests.Divides [4 ms]", "   Assert.Equal() Failure", "Expected: 3", "Actual:   2",
      "     at App.Tests.CalcTests.Divides() in /work/app/tests/CalcTests.cs:line 14",
      "Failed!  - Failed:     1, Passed:    40, Skipped:     0, Total:    41, Duration: 1 s - App.Tests.dll (net8.0)"]),
]


class Runners(unittest.TestCase):
    def test_every_runner_is_recognised(self):
        for label, command, *_ in CASES:
            with self.subTest(command=command):
                self.assertEqual(trimmer.test_runner(command), label)

    def test_passing_and_failing_runs_lose_passes_and_keep_the_evidence(self):
        for label, command, build, passing_line, evidence in CASES:
            for failing in (False, True):
                with self.subTest(command=command, failing=failing):
                    text = build(40, failing)
                    self.assertIn(passing_line, lines(text))
                    filtered, omitted = trimmer.filter_test_output(text, runner=trimmer.test_runners(command))
                    self.assertGreaterEqual(omitted, 40)
                    self.assertNotIn(passing_line, lines(filtered))
                    self.assertLess(trimmer.nbytes(filtered), trimmer.nbytes(text))
                    if failing:
                        for line in evidence:
                            self.assertIn(line, lines(filtered))
                    # Every line kept is a line of the original, plus the note.
                    original = set(lines(text))
                    self.assertTrue(all(line in original for line in lines(filtered)[:-1]))

    def test_go_json_drops_passing_test_events_and_keeps_every_other_event_verbatim(self):
        command = "go test -json ./..."
        self.assertEqual(trimmer.test_runner(command), "go test -json")
        for failing in (False, True):
            text = go_json(40, failing)
            self.assertTrue(trimmer.is_go_test_json(text))
            filtered, omitted = trimmer.filter_test_output(text, runner=("go test -json",))
            kept = [line for line in lines(filtered)[:-1] if line]
            self.assertTrue(all(line in lines(text) for line in kept))
            self.assertFalse(any('"Test":"TestCase0' in line.replace(" ", "") for line in kept))
            events = [json.loads(line) for line in kept]
            package = [(e["Action"], e.get("Output")) for e in events if "Test" not in e]
            self.assertIn(("fail", None) if failing else ("pass", None), package)
            self.assertIn(("output", "FAIL\n") if failing else ("output", "ok  \texample.com/app\t0.3s\n"), package)
            if failing:
                outputs = [e.get("Output") for e in events if e.get("Test") == "TestBroken"]
                self.assertIn("    broken_test.go:12: got 5, want 4\n", outputs)
                self.assertIn("--- FAIL: TestBroken (0.00s)\n", outputs)
        # Without the runner the generic filter leaves JSON alone, as before.
        self.assertEqual(trimmer.filter_test_output(go_json(40))[1], 0)

    def test_cargo_compile_errors_stay_and_progress_goes(self):
        text = cargo(0, compile_error=True)
        filtered, omitted = trimmer.filter_test_output(text, runner=("cargo test",))
        self.assertEqual(omitted, 13)
        for line in ("error[E0308]: mismatched types", " --> src/lib.rs:4:5", "  |     ^^^ expected `i32`, found `&str`",
                     "error: could not compile `app` (lib test) due to 1 previous error"):
            self.assertIn(line, lines(filtered))
        self.assertIn("passing-test and progress lines not shown", filtered)

    def test_skip_evidence_stays(self):
        text = node_tap(10) + "ok 11 - needs a database # SKIP no database\n"
        filtered, _ = trimmer.filter_test_output(text, runner=("node:test",))
        self.assertIn("ok 11 - needs a database # SKIP no database", filtered)
        text = "\n".join(["  Passed App.Case%d [1 ms]" % i for i in range(10)] + ["  Skipped App.NeedsDb [1 ms]"])
        filtered, _ = trimmer.filter_test_output(text, runner=("dotnet test",))
        self.assertIn("  Skipped App.NeedsDb [1 ms]", filtered)

    def test_another_commands_lines_survive_unless_they_have_the_runners_shape(self):
        # cd + go vet + an echo beside go test: only go's pass shapes go.
        command = "cd app && go vet ./... && go test ./... 2>&1 | tail -60; echo \"✓ done\""
        self.assertEqual(trimmer.test_runners(command), ("go test",))
        text = go_default(20) + "✓ done\n"
        filtered, _ = trimmer.filter_test_output(text, runner=trimmer.test_runners(command))
        self.assertIn("✓ done", lines(filtered))

    def test_model_selected_lines_are_left_alone(self):
        for command in ("go test ./... 2>&1 | grep -E '^(ok|FAIL)'", "cargo test 2>&1 | grep 'history::'",
                        "node --test 2>&1 | awk '/✖/'", "pytest -v | sed -n 1,40p"):
            with self.subTest(command=command):
                self.assertEqual(trimmer.test_runners(command), ())


class Hook(StoreCase):
    def invoke(self, command, stdout, stderr=""):
        shutil.rmtree(self.scratch, ignore_errors=True)
        event = payload(self.scratch, "Bash", {"command": command},
                        {"stdout": stdout, "stderr": stderr, "interrupted": False, "isImage": False},
                        hook_event_name="PostToolUse", session_id="parity", tool_use_id="call", cwd=str(self.root))
        reply = run_hook(event, hook.handle, hook.EVENTS, feature=hook.FEATURE, reducer=hook.REDUCER)
        rows = [row for row in ledger.load(self.store) if row["kind"] in ("test_filter", "trim")]
        return reply, rows

    def saved_original(self):
        folder = self.scratch / "ork-meter" / session.TOOL_OUTPUT_DIR
        texts = sorted(folder.glob("*.txt"))
        self.assertEqual(len(texts), 1)
        return texts[0].read_text(encoding="utf-8")

    def test_a_compound_go_command_is_filtered_and_the_original_kept(self):
        text = go_default(60, failing=True)
        reply, rows = self.invoke("cd app && gofmt -l .; go vet ./... && go test ./... 2>&1 | tail -80", text)
        stdout = reply["hookSpecificOutput"]["updatedToolOutput"]["stdout"]
        self.assertNotIn("example.com/app/pkg001", stdout)
        self.assertIn("    parse_test.go:41: Parse(\"x\") = 3, want 4", stdout)
        self.assertEqual([row["kind"] for row in rows], ["test_filter"])
        self.assertEqual(rows[0]["bytes_before"], trimmer.nbytes(text))
        self.assertEqual(rows[0]["bytes_after"], trimmer.nbytes(stdout))
        self.assertEqual(self.saved_original(), text)

    def test_jest_on_stderr_is_filtered(self):
        text = jest(80, failing=True)
        reply, rows = self.invoke("npx jest", "", text)
        output = reply["hookSpecificOutput"]["updatedToolOutput"]
        self.assertNotIn("✓ adds case 001", output["stderr"])
        self.assertIn("    Received: 2", output["stderr"])
        self.assertEqual(output["stdout"], "")
        self.assertEqual(rows[0]["kind"], "test_filter")
        self.assertEqual(rows[0]["bytes_before"], trimmer.nbytes(text))
        self.assertEqual(rows[0]["bytes_after"], trimmer.nbytes(output["stderr"]))

    def test_go_json_reaches_the_filter(self):
        text = go_json(80, failing=True)
        reply, rows = self.invoke("go test -json ./... 2>&1 | tail -n 2000", text)
        stdout = reply["hookSpecificOutput"]["updatedToolOutput"]["stdout"]
        self.assertTrue(all(line in lines(text) for line in lines(stdout)))
        self.assertIn('"Test": "TestBroken"', stdout)
        self.assertNotIn('"Test": "TestCase001"', stdout)
        self.assertEqual([row["kind"] for row in rows], ["test_filter"])

    def test_with_the_lever_off_nothing_changes(self):
        reply, rows = self.invoke("go test ./...", go_default(60))
        self.assertIsNotNone(reply)
        shutil.rmtree(self.scratch, ignore_errors=True)
        import os
        from unittest.mock import patch
        with patch.dict(os.environ, {"ORK_METER_TEST_FILTER": "off"}):
            event = payload(self.scratch, "Bash", {"command": "go test ./..."},
                            {"stdout": go_default(60), "stderr": "", "interrupted": False, "isImage": False},
                            hook_event_name="PostToolUse", session_id="parity", tool_use_id="call", cwd=str(self.root))
            self.assertIsNone(run_hook(event, hook.handle, hook.EVENTS, env={"ORK_METER_TEST_FILTER": "off"},
                                       feature=hook.FEATURE, reducer=hook.REDUCER))


if __name__ == "__main__":
    unittest.main()
