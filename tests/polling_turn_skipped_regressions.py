"""What the polling runtime admits, and the model calls it records as spared.

Two defects, 2026-12-18. The lever almost never engaged: a background launch
was owned only for five launchers, and a poll only through ``cat`` or
``tail``. And when it did engage nothing reached the savings ledger, so
nobody saw what it did. This file checks:

* the build and test runs a background launch is now collected from
  (hooks/lib/polling_build.py), and the look-alikes that stay native: servers,
  watchers, publishes, pushes, deploys, and every foreground run;
* the other read-only looks at an owned log that count as a poll, and the
  ones that don't; a status command about something the runtime doesn't own
  (``gh``, ``git``, ``curl``) is never one: there is no receipt to wait for;
* a settled wait writes one ``turn_skipped`` line with the context the spared
  call would have re-read; an unsettled, cancelled, already-finished or
  merely shortened wait writes none;
* that figure is published once, in ``est_cache_read_tokens_avoided``, in a
  file the runtime's reader accepts (``runtime_accepts`` holds its rules), is
  not credited again per prompt and is not reset by a compaction;
* the lever runs in unattended sessions (an SDK entry point, a prompt Claude
  Code wrote itself).
"""
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import StoreCase, context, load, payload, run_hook  # noqa: E402
import entitled  # noqa: E402
import cache_reads  # noqa: E402
import ledger  # noqa: E402
import polling_build  # noqa: E402
import polling_receipt  # noqa: E402
import polling_runtime as runtime  # noqa: E402
import polling_shell  # noqa: E402
import polling_shell_scan  # noqa: E402
import savings_publish  # noqa: E402
import session  # noqa: E402

HOOK = load("hooks/polling-completion.py")
BASH = polling_shell_scan.bash_binary()
FIELD = "est_cache_read_tokens_avoided"
SID = "turn-skipped-session"
DAY1, DAY2 = "2026-12-17", "2026-12-18"
CONTEXT = 10 + 90000 + 500 + 40   # the usage of ``transcript`` below


def transcript(path, tokens=(10, 90000, 500, 40)):
    usage = dict(zip(("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens"), tokens))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"type": "assistant", "timestamp": "2026-12-18T10:00:00Z",
                                "message": {"model": "a-model", "usage": usage}}) + "\n", encoding="utf-8")
    return str(path)


# --- the runtime's reader, as ork-meter holds it ------------------------------

TOTALS = ("count", "bytes_avoided", "est_tokens_avoided")
MAX_TOKENS = 10 ** 12


def runtime_accepts(text, name):
    """Whether the runtime uploads the file ``name`` holding ``text``: the
    rules of ork-meter's internal/savingsledger/file.go (``readFile``) and
    internal/plussavings/savings.go (``Decode``, ``Validate``) at a3b69a83.
    Strict members, no kind counted 0 times unless it carries only cache
    re-reads, every figure a bounded non-negative integer."""
    if not re.fullmatch(r"[0-9a-f]{64}(\.\d{4}-\d\d-\d\d)?\.json", name) or len(text.encode()) > 8192:
        return False
    try:
        doc = json.loads(text)
    except ValueError:
        return False
    row = name[:-len(".json")]
    if not isinstance(doc, dict) or set(doc) != {"v", "plugin_version", "session_sha256", "day", "kinds"}:
        return False
    if doc["v"] != 1 or doc["session_sha256"] != row[:64] or not re.fullmatch(r"\d{4}-\d\d-\d\d", str(doc["day"])):
        return False
    if len(row) > 64 and doc["day"] != row[65:]:
        return False
    kinds = doc["kinds"]
    if not isinstance(kinds, dict) or not 0 < len(kinds) <= 32:
        return False
    for kind, totals in kinds.items():
        if not re.fullmatch(r"[a-z_]{1,32}", kind) or not isinstance(totals, dict):
            return False
        if not set(TOTALS) <= set(totals) or not set(totals) <= set(TOTALS) | {FIELD}:
            return False   # a missing figure, or a member the strict decode refuses
        if any(type(n) is not int or n < 0 for n in totals.values()):
            return False
        if totals["est_tokens_avoided"] > MAX_TOKENS or totals.get(FIELD, 0) > MAX_TOKENS:
            return False
        if totals["count"] == 0 and (totals["bytes_avoided"] or totals["est_tokens_avoided"] or not totals.get(FIELD)):
            return False
    return True


# --- what is admitted ---------------------------------------------------------

@unittest.skipUnless(BASH, "admission validates the command with bash -n")
class Admission(unittest.TestCase):
    def setUp(self):
        import tempfile
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.cwd = Path(temporary.name).resolve()

    def test_background_build_and_test_runs_are_owned(self):
        for command in ("npm test", "npm run build", "npm run test:unit -- --ci", "npm ci", "pnpm build", "pnpm -r test",
                        "yarn test:unit", "yarn install", "cargo build --release", "cargo test -p core", "cargo clippy",
                        "go test ./...", "go build ./cmd/x", "go vet ./...", "make", "make -j8", "make test",
                        "make build CC=clang", "pytest -x tests", "docker build -t image .",
                        "docker buildx build -t image .", "./gradlew build", "gradle :app:compileKotlin test",
                        "mvn clean install", "mvn -q verify", "dotnet test", "dotnet build -c Release",
                        "swift build", "swift test", "xcodebuild -scheme App test",
                        "cd web && npm test > test.log 2>&1", "go test ./... | tee go.log"):
            self.assertIsNotNone(polling_shell.admission(command, self.cwd, background=True), command)
        self.assertEqual(polling_shell.admission("npm test > test.log 2>&1", self.cwd, background=True),
                         [str(self.cwd / "test.log")])

    def test_a_foreground_run_of_them_stays_native(self):
        # Owning a foreground run would only add a line to it: nothing is spared.
        for command in ("npm test", "go test ./...", "make", "cargo build", "pytest", "docker build ."):
            self.assertIsNone(polling_shell.admission(command, self.cwd), command)
            self.assertIsNone(polling_shell.admission(command, self.cwd, background=False), command)
        # The five launchers the runtime had keep their foreground admission.
        self.assertIsNotNone(polling_shell.admission("python3 job.py", self.cwd))

    def test_servers_watchers_and_anything_that_leaves_the_machine_stay_native(self):
        for command in ("npm start", "npm run dev", "npm run serve", "npm run build:watch", "npm run deploy",
                        "npm publish", "npm test -- --watch", "npm run test -- --watchAll", "npm exec vite", "npx vitest",
                        "pnpm dev", "pnpm publish", "yarn start", "yarn", "yarn release",
                        "cargo run", "cargo watch -x test", "cargo publish", "cargo install ripgrep",
                        "go run ./cmd/server", "go install ./...", "go mod tidy",
                        "make serve", "make deploy", "make run", "make release", "make clean", "make push-image",
                        "make build-and-deploy", "make -C sub test",
                        "pytest -f", "pytest --looponfail",
                        "docker run image", "docker compose up", "docker push image", "docker build --push -t image .",
                        "docker buildx build --output type=registry .", "docker build -o out .",
                        "gradle bootRun", "./gradlew run", "./gradlew test -t", "./gradlew build --continuous",
                        "./gradlew publish", "gradle",
                        "mvn deploy", "mvn spring-boot:run", "mvn exec:java", "mvn",
                        "dotnet run", "dotnet watch test", "dotnet publish", "swift run", "swift package update",
                        "xcodebuild -exportArchive -archivePath a",
                        "git push", "gh pr merge 5", "kubectl apply -f x.yaml", "terraform apply", "aws s3 sync . s3://b",
                        "npm test | grep fail", "npm test &", "npm test $(cat args)", "npm $CMD", "$TOOL test",
                        "PATH=/tmp npm test", "eval npm test", "npm test; rm -rf build"):
            self.assertIsNone(polling_shell.admission(command, self.cwd, background=True), command)

    def test_finite_reads_literal_words_only(self):
        self.assertTrue(polling_build.finite("go", [("go", True), ("test", True), ("./...", True)]))
        self.assertFalse(polling_build.finite("go", [("go", True), ("test", False)]), "an expanded word")
        self.assertFalse(polling_build.finite("go", [("go", True)]))
        self.assertFalse(polling_build.finite("bash", [("bash", True), ("test", True)]))
        self.assertFalse(polling_build.finite("go", []))

    def test_a_background_build_runs_in_the_foreground_with_its_receipt(self):
        root = self.cwd / "state"
        root.mkdir()
        polling_receipt.write(root / "deadline.json", dict(origin_monotonic=time.monotonic()))
        item = payload(self.cwd, "Bash", dict(command="go test ./...", run_in_background=True), cwd=str(self.cwd),
                       tool_use_id="bg")
        updated = runtime.launch(item, root)
        self.assertIs(updated["run_in_background"], False)
        self.assertTrue(updated["command"].startswith("go test ./...\n"), updated["command"])
        self.assertIn("polling_receipt.py", updated["command"])
        self.assertTrue(200000 < updated["timeout"] <= runtime.WINDOW * 1000)
        self.assertIsNone(runtime.launch(dict(item, tool_use_id="fg", tool_input=dict(command="go test ./...")), root),
                          "the same run in the foreground is left alone")

    def test_other_read_only_looks_at_one_file_are_polls(self):
        def parsed(command):
            return runtime.poll_input(payload(self.cwd, "Bash", dict(command=command), cwd=str(self.cwd)))
        for command, read in (("sleep 60; head -20 run.log", "head -20 run.log"),
                              ("sleep 60 && head -n 5 run.log", "head -n 5 run.log"),
                              ("sleep 30; wc -l run.log", "wc -l run.log"),
                              ("sleep 30; ls -la run.log", "ls -la run.log"),
                              ("sleep 30; grep -c PASS run.log", "grep -c PASS run.log"),
                              ("sleep 30; grep -iE 'error' run.log; echo checked", "grep -iE 'error' run.log; echo checked")):
            self.assertEqual(parsed(command), ("run.log", read, float(command.split()[1].rstrip(";"))), command)
        self.assertEqual(parsed("wc -l run.log"), ("run.log", None, None))
        for command in ("sleep 5; head -n 5 a run.log", "sleep 5; wc a run.log", "sleep 5; ls -R run.log",
                        "sleep 5; grep -r PASS run.log", "sleep 5; grep -f patterns run.log", "sleep 5; grep run.log",
                        "sleep 5; grep -e PASS run.log", "sleep 5; grep PASS a run.log", "sleep 5; head -f run.log",
                        # Never a poll: it writes, or it asks about something no receipt covers.
                        "sleep 5; rm run.log", "sleep 5; tee run.log", "sleep 5; cp run.log x", "sleep 5; touch run.log",
                        "sleep 60; gh pr checks 12", "sleep 60 && gh run view 5", "sleep 30; git status",
                        "sleep 30; git push", "sleep 30; kubectl get pods", "sleep 30; aws ecs describe-services",
                        "sleep 30; docker ps", "sleep 30; curl https://example.com/status",
                        "sleep 30; gh pr merge 12", "sleep 30; wc -l run.log > count", "sleep 30; ls run.log | wc -l"):
            self.assertIsNone(parsed(command), command)


# --- what is recorded ---------------------------------------------------------

class Recording(StoreCase):
    def setUp(self):
        super().setUp()
        self.cwd = (self.root / "work").resolve()
        self.cwd.mkdir()
        self.transcript = transcript(self.root / "projects" / "session.jsonl")
        self.handle("UserPromptSubmit", "prompt", None)
        found = next(self.root.rglob("deadline.json")).parent
        self.state = Path(session.fs_path(str(found)))

    def item(self, tool_use_id, tool_input, response=None, tool="Bash", **fields):
        return payload(self.scratch, tool, tool_input, response, session_id=SID, tool_use_id=tool_use_id,
                       cwd=str(self.cwd), transcript_path=self.transcript, **fields)

    def handle(self, event, tool_use_id, tool_input, response=None, **fields):
        return HOOK.handle(context(self.item(tool_use_id, tool_input, response, **fields), event=event))

    def rows(self):
        return [row for row in ledger.load(self.store) if row["kind"] == "turn_skipped"]

    def owned(self, done=None, cancelled=False, name="x"):
        record = dict(receipt=str(self.state / (name + ".done")), nonce="b" * 32, tool_use_id="launch-" + name,
                      paths=[str(self.cwd / "run.log")], background_id="bg1", cancelled=cancelled)
        polling_receipt.write(self.state / ("task-" + name + ".json"), record)
        if done is not None:
            self.finish(record, done)
        return record

    def finish(self, record, code=0):
        polling_receipt.write(record["receipt"], dict(nonce=record["nonce"], exit_code=code,
                                                      completed_monotonic=time.monotonic()))

    def poll(self, command, record=None, after=None, tool_use_id="poll"):
        timer = threading.Timer(after, self.finish, (record,)) if after is not None else None
        if timer:
            timer.start()
        try:
            return self.handle("PreToolUse", tool_use_id, dict(command=command))
        finally:
            if timer:
                timer.join()

    def launch(self, command="python3 job.py > job.log", tool_use_id="bg", background=True, **tool_input):
        value = dict(command=command, **tool_input)
        if background:
            value["run_in_background"] = True
        reply = self.handle("PreToolUse", tool_use_id, value)
        task = next(row for _path, row in runtime.tasks(self.state) if row["tool_use_id"] == tool_use_id)
        return reply["hookSpecificOutput"]["updatedInput"], task

    # polls

    def test_a_poll_held_past_its_sleep_until_the_task_ends_is_one_line(self):
        record = self.owned()
        reply = self.poll("sleep 0.2; tail -3 run.log", record, after=1.0)
        self.assertEqual(reply["hookSpecificOutput"]["updatedInput"]["command"], "tail -3 run.log")
        rows = self.rows()
        self.assertEqual(len(rows), 1, rows)
        row = rows[0]
        self.assertEqual((row["tool"], row["source"], row["context_tokens"], row[FIELD]), ("Bash", "poll", CONTEXT, CONTEXT))
        self.assertEqual((row["bytes_before"], row["bytes_after"], row["est_tokens_avoided"]), (0, 0, 0))
        self.assertEqual(row["requested_sleep_seconds"], 0.2)
        self.assertTrue(0.2 <= row["waited_seconds"] < 30, row)
        self.assertEqual(row["tool_call_sha256"], hashlib.sha256(b"poll").hexdigest())
        self.assertEqual(row["session_id"], SID)
        self.assertNotIn("run.log", json.dumps(row))

    def test_a_read_with_no_sleep_held_until_the_task_ends_is_one_line(self):
        record = self.owned()
        self.assertIsNone(self.poll("wc -l run.log", record, after=1.0), "nothing to rewrite")
        rows = self.rows()
        self.assertEqual(len(rows), 1, rows)
        self.assertNotIn("requested_sleep_seconds", rows[0])
        self.assertEqual(rows[0][FIELD], CONTEXT)

    def test_a_read_of_the_owned_log_held_until_the_task_ends_is_a_line_for_read(self):
        record = self.owned()
        timer = threading.Timer(1.0, self.finish, (record,))
        timer.start()
        try:
            item = self.item("read", dict(file_path=str(self.cwd / "run.log")), tool="Read")
            self.assertIsNone(HOOK.handle(context(item, event="PreToolUse")))
        finally:
            timer.join()
        self.assertEqual([(row["tool"], row["source"], row[FIELD]) for row in self.rows()], [("Read", "poll", CONTEXT)])

    def test_a_wait_shorter_than_the_requested_sleep_saves_time_not_a_call(self):
        record = self.owned()
        self.poll("sleep 540; cat run.log", record, after=0.3)
        self.assertEqual(self.rows(), [], "the model's own poll would have seen the finished task too")
        self.assertTrue(runtime.read(self.state / ("wait-" + runtime.identity("poll") + ".json"))["completion_known"])

    def test_an_unsettled_wait_records_nothing(self):
        self.owned()
        polling_receipt.write(self.state / "deadline.json",
                              dict(origin_monotonic=time.monotonic() - (runtime.WINDOW - 1 - 0.6)))
        self.poll("sleep 0.1; cat run.log")
        self.assertFalse(runtime.read(self.state / ("wait-" + runtime.identity("poll") + ".json"))["completion_known"])
        self.assertEqual(self.rows(), [])

    def test_a_cancelled_or_already_finished_task_records_nothing(self):
        self.owned(cancelled=True)
        self.poll("sleep 0.1; cat run.log")
        self.assertEqual(self.rows(), [])
        (self.state / "task-x.json").unlink()
        self.owned(done=0)
        self.poll("sleep 0.1; cat run.log", tool_use_id="poll-2")
        self.poll("cat run.log", tool_use_id="poll-3")
        self.assertEqual(self.rows(), [], "nothing was waited for")

    def test_a_poll_of_a_file_nothing_owns_records_nothing(self):
        self.owned()
        self.assertIsNone(self.poll("sleep 0.1; cat other.log"))
        self.assertIsNone(self.poll("sleep 0.1; gh pr checks 7"))
        self.assertEqual(self.rows(), [])

    # launches

    @unittest.skipUnless(BASH, "admission validates the command with bash -n")
    def test_a_background_launch_collected_in_its_own_result_is_one_line(self):
        updated, task = self.launch()
        self.assertIs(updated["run_in_background"], False)
        self.assertEqual(self.rows(), [], "nothing is settled at the launch")
        self.finish(task, 3)
        self.handle("PostToolUse", "bg", dict(command="x"), {"stdout": "done", "stderr": ""})
        rows = self.rows()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual((rows[0]["source"], rows[0][FIELD], rows[0]["context_tokens"]), ("launch", CONTEXT, CONTEXT))
        self.assertNotIn("requested_sleep_seconds", rows[0])
        self.assertTrue(0 <= rows[0]["waited_seconds"] < 30)
        # The same result seen again (a retried hook) is not a second call spared.
        self.handle("PostToolUse", "bg", dict(command="x"), {"stdout": "done", "stderr": ""})
        self.assertEqual(len(self.rows()), 1)

    @unittest.skipUnless(BASH, "admission validates the command with bash -n")
    def test_a_failed_launch_collected_in_its_own_result_counts_too(self):
        _updated, task = self.launch()
        self.finish(task, 2)
        self.handle("PostToolUseFailure", "bg", dict(command="x"))
        self.assertEqual([row["source"] for row in self.rows()], ["launch"])

    @unittest.skipUnless(BASH, "admission validates the command with bash -n")
    def test_a_launch_that_is_not_provably_inline_records_nothing(self):
        # No receipt: still running, or the reply never reached the host.
        self.launch(tool_use_id="running")
        self.handle("PostToolUse", "running", dict(command="x"), {"stdout": ""})
        # The host reports a background task for it: a notification follows.
        _updated, task = self.launch(tool_use_id="moved")
        self.finish(task)
        self.handle("PostToolUse", "moved", dict(command="x"), {"stdout": "", "backgroundTaskId": "bg9"})
        # Finished only after the foreground timeout: the host had moved it by then.
        _updated, task = self.launch(tool_use_id="late", timeout=1000)
        task["launched_monotonic"] -= 30
        polling_receipt.write(self.state / ("task-" + runtime.identity("late") + ".json"), task)
        self.finish(task)
        self.handle("PostToolUse", "late", dict(command="x"), {"stdout": ""})
        # A foreground launch was never going to cost a second call.
        _updated, task = self.launch(tool_use_id="fg", background=False)
        self.finish(task)
        self.handle("PostToolUse", "fg", dict(command="x"), {"stdout": "done"})
        # Outside the window the launch stays in the background.
        polling_receipt.write(self.state / "deadline.json", dict(origin_monotonic=time.monotonic() - 400))
        updated, task = self.launch(tool_use_id="stale")
        self.assertIs(updated["run_in_background"], True)
        self.finish(task)
        self.handle("PostToolUse", "stale", dict(command="x"), {"stdout": ""})
        self.assertEqual(self.rows(), [])

    # the context

    def test_context_is_the_conversations_or_the_subagents_own_or_zero(self):
        base = dict(transcript_path=self.transcript)
        self.assertEqual(HOOK.context_tokens(base), CONTEXT)
        self.assertEqual(HOOK.context_tokens({}), 0)
        self.assertEqual(HOOK.context_tokens(dict(transcript_path=str(self.root / "missing.jsonl"))), 0)
        # A subagent's call would have re-read the subagent's context, not the conversation's.
        self.assertEqual(HOOK.context_tokens(dict(base, agent_id="a1b2c3")), 0, "its transcript is not there: unknown")
        transcript(self.root / "projects" / "session" / "subagents" / "agent-a1b2c3.jsonl", (5, 7000, 0, 20))
        self.assertEqual(HOOK.context_tokens(dict(base, agent_id="a1b2c3")), 7025)
        self.assertEqual(HOOK.context_tokens(dict(base, agent_id="../../session")), 0, "an id is never a path")
        # A compaction after the last turn: what it described is gone.
        with open(self.transcript, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "system", "subtype": "compact_boundary"}) + "\n")
        self.assertEqual(HOOK.context_tokens(base), 0)

    def test_a_subagents_line_is_marked_and_an_unknown_context_is_zero(self):
        record = self.owned()
        timer = threading.Timer(1.0, self.finish, (record,))
        timer.start()
        try:
            self.handle("PreToolUse", "poll", dict(command="cat run.log"), agent_id="zz9")
        finally:
            timer.join()
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertIs(rows[0]["subagent"], True)
        self.assertEqual((rows[0]["context_tokens"], rows[0][FIELD]), (0, 0))

    # through the hook process's own path

    def test_the_line_is_committed_by_hook_run_with_and_without_a_reply(self):
        data = entitled.write(str(self.root / "plugin-data"))
        env = {"CLAUDE_PLUGIN_DATA": data, "XDG_STATE_HOME": str(self.root / "xdg")}

        def run(command, tool_use_id, record, after):
            timer = threading.Timer(after, self.finish, (record,))
            timer.start()
            try:
                return run_hook(dict(self.item(tool_use_id, dict(command=command)), hook_event_name="PreToolUse"),
                                HOOK.handle, HOOK.EVENTS, env=env, feature=HOOK.FEATURE, budget=HOOK.BUDGET)
            finally:
                timer.join()
        reply = run("sleep 0.1; tail -1 run.log", "with-reply", self.owned(name="a"), 2.0)
        self.assertEqual(reply["hookSpecificOutput"]["updatedInput"]["command"], "tail -1 run.log")
        (self.state / "task-a.json").unlink()
        self.assertIsNone(run("tail -1 run.log", "no-reply", self.owned(name="b"), 2.0))
        self.assertEqual([row["source"] for row in self.rows()], ["poll", "poll"])
        self.assertTrue(all(row[FIELD] == CONTEXT for row in self.rows()))
        # Off with the lever: nothing waits and nothing is recorded.
        (self.state / "task-b.json").unlink()
        self.owned(name="c")
        off = run_hook(dict(self.item("off", dict(command="sleep 0.1; tail -1 run.log")), hook_event_name="PreToolUse"),
                       HOOK.handle, HOOK.EVENTS, env=dict(env, ORK_METER_TRIM="off"), feature=HOOK.FEATURE, budget=HOOK.BUDGET)
        self.assertIsNone(off)
        self.assertEqual(len(self.rows()), 2)


@unittest.skipUnless(BASH, "admission validates the command with bash -n")
class Unattended(StoreCase):
    """Headless agents poll the most. Nothing in the lever asks whether a
    person is there (features.unattended is the stale-context guard's)."""

    def test_an_sdk_session_and_a_harness_prompt_open_the_window_and_own_a_launch(self):
        data = entitled.write(str(self.root / "plugin-data"))
        cwd = (self.root / "work").resolve()
        cwd.mkdir()
        for entry, prompt in (("sdk-cli", "run the tests"), ("sdk-py", "<task-notification>\n<task-id>b1</task-id>"),
                              ("cli", "<task-notification>\n<task-id>b2</task-id>")):
            scratch = self.root / ("scratch-" + entry)
            env = {"CLAUDE_PLUGIN_DATA": data, "XDG_STATE_HOME": str(self.root / "xdg"), "CLAUDE_CODE_ENTRYPOINT": entry}
            common = dict(session_id="s-" + entry, cwd=str(cwd), transcript_path=str(self.root / (entry + ".jsonl")))
            started = payload(scratch, None, None, hook_event_name="UserPromptSubmit", prompt=prompt, **common)
            self.assertIsNone(run_hook(started, HOOK.handle, HOOK.EVENTS, env=env, feature=HOOK.FEATURE, budget=HOOK.BUDGET))
            self.assertEqual(len(list(scratch.rglob("deadline.json"))), 1, entry)
            launch = payload(scratch, "Bash", dict(command="go test ./...", run_in_background=True),
                             hook_event_name="PreToolUse", tool_use_id="bg", **common)
            reply = run_hook(launch, HOOK.handle, HOOK.EVENTS, env=env, feature=HOOK.FEATURE, budget=HOOK.BUDGET)
            self.assertIs(reply["hookSpecificOutput"]["updatedInput"]["run_in_background"], False, entry)


# --- what is published ---------------------------------------------------------

def skipped(day, tokens, call, source="poll", **stamp):
    row = ledger.stamp(ledger.turn_skipped("Bash", source, 42.5, tokens, 30 if source == "poll" else None), SID, call,
                       stamp.get("agent_id"))
    row["ts"] = day + "T10:00:00Z"
    return row


class Ledger(unittest.TestCase):
    def test_the_row_and_its_realised_figure(self):
        row = ledger.turn_skipped("Read", "poll", 61.23456, 90550, 30)
        self.assertEqual(row["tool"], "Read")
        self.assertEqual(list(row)[-5:], ["source", "waited_seconds", "context_tokens", FIELD, "requested_sleep_seconds"])
        self.assertEqual((row["turns"], row["added_tokens"], row["est_output_tokens_avoided"]), (1, 0, 0))
        self.assertEqual((row["waited_seconds"], row["requested_sleep_seconds"]), (61.235, 30.0))
        self.assertTrue(ledger.valid_row(ledger.stamp(row, SID)))
        self.assertEqual(ledger.turn_skipped("Bash", "launch", 1, None)[FIELD], 0)
        self.assertEqual(ledger.turn_skipped("Bash", "launch", 1, -5)[FIELD], 0)
        rows = [skipped(DAY1, 1000, "a"), skipped(DAY1, 2500, "b", "launch"), skipped(DAY2, 400, "c"),
                skipped(DAY2, 0, "d"), dict(skipped(DAY2, 7, "e"), ts="yesterday"),
                dict(skipped(DAY2, 7, "f"), **{FIELD: "7"}), dict(skipped(DAY2, 7, "g"), **{FIELD: True}),
                # Only a count-only kind that declares the field has a realised figure.
                dict(ledger.stamp(ledger.trimmed("Bash", 9000, 1000), SID, "h"), ts=DAY2 + "T10:00:00Z", **{FIELD: 99}),
                dict(ledger.stamp(ledger.loop("Bash", 3, False), SID, "i"), ts=DAY2 + "T10:00:00Z", **{FIELD: 99})]
        self.assertEqual(ledger.realised_cache_reads(rows), {DAY1: {"turn_skipped": 3500}, DAY2: {"turn_skipped": 400}})
        summary = ledger.summarise(rows[:4])
        self.assertEqual(summary["by_kind"]["turn_skipped"], {"count": 4, "bytes_before": 0, "bytes_after": 0,
                                                              "bytes_avoided": 0, "est_tokens_avoided": 0,
                                                              "counts_as": "event"})
        self.assertEqual((summary["totals"]["events"], summary["totals"]["est_tokens_avoided"]), (4, 0))


class Published(StoreCase):
    reads = True

    def setUp(self):
        super().setUp()
        savings_publish._probed.clear()
        self.data = entitled.write(str(self.root / "plugin-data"))
        self.env = {"CLAUDE_PLUGIN_DATA": self.data, "XDG_STATE_HOME": str(self.root / "state")}
        package = self.root / "runtime"
        package.mkdir()
        tag = b'json:"est_cache_read_tokens_avoided,omitempty"' if self.reads else b'json:"est_tokens_avoided"'
        body = os.urandom(64) + tag + os.urandom(64)
        (package / "runtime").write_bytes(body)
        (package / "SHA256").write_text(hashlib.sha256(body).hexdigest() + "\n", encoding="ascii")
        patcher = patch.object(savings_publish, "runtime_package",
                               lambda env, plugin_root=None: (str(package / "runtime"), str(package / "SHA256")))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.key = hashlib.sha256(SID.encode()).hexdigest()

    def add(self, *rows):
        session.private_dir(self.store.path)
        for row in rows:
            ledger.append(self.store, row)

    def trim(self, day=DAY1, call="t1"):
        row = ledger.stamp(ledger.trimmed("Bash", 20000, 4000), SID, call)
        row["ts"] = day + "T09:00:00Z"
        return row

    def publish(self):
        savings_publish.publish(self.env, self.store, SID, "0.5.13", force=True)
        out = {}
        for path in sorted(Path(self.data, "savings").glob("*.json")):
            text = path.read_text(encoding="utf-8")
            self.assertTrue(runtime_accepts(text, path.name), (path.name, text))
            if os.name != "nt":   # no POSIX mode bits on Windows
                self.assertEqual(os.stat(path).st_mode & 0o077, 0)
            out[path.name[65:-5] or "main"] = json.loads(text)["kinds"]
        return out

    def test_the_figure_goes_out_once_on_the_day_it_was_realised(self):
        self.add(self.trim(), skipped(DAY1, 90000, "p1"), skipped(DAY1, 60000, "p2", "launch"))
        self.assertEqual(self.publish(), {"main": {
            "trim": {"count": 1, "bytes_avoided": 16000, "est_tokens_avoided": 4000},
            "turn_skipped": {"count": 2, "bytes_avoided": 0, "est_tokens_avoided": 0, FIELD: 150000}}})
        # A later day's goes on that day's row; the count stays on the first day's, as a trim's does.
        self.add(skipped(DAY2, 70000, "p3"))
        self.assertEqual(self.publish(), {
            "main": {"trim": {"count": 1, "bytes_avoided": 16000, "est_tokens_avoided": 4000},
                     "turn_skipped": {"count": 3, "bytes_avoided": 0, "est_tokens_avoided": 0, FIELD: 150000}},
            DAY2: {"turn_skipped": {"count": 0, "bytes_avoided": 0, "est_tokens_avoided": 0, FIELD: 70000}}})
        text = Path(self.data, "savings", self.key + ".json").read_text(encoding="utf-8")
        for private in (SID, "poll", "launch", "waited_seconds", "requested_sleep_seconds", "context_tokens", "42.5"):
            self.assertNotIn(private, text, "local only")

    def test_a_session_with_nothing_but_skipped_turns_is_published(self):
        self.add(skipped(DAY1, 0, "p1"))   # context unknown: the count alone
        self.assertEqual(self.publish(), {"main": {"turn_skipped": {"count": 1, "bytes_avoided": 0, "est_tokens_avoided": 0}}})
        self.add(skipped(DAY1, 500, "p2"))
        self.assertEqual(self.publish()["main"]["turn_skipped"],
                         {"count": 2, "bytes_avoided": 0, "est_tokens_avoided": 0, FIELD: 500})

    def test_later_prompts_do_not_credit_it_again_and_a_compaction_does_not_reset_it(self):
        self.add(self.trim(), skipped(DAY1, 90000, "p1"))
        self.assertEqual(cache_reads.held(self.store), {"trim": 4000}, "a skipped turn holds nothing in the context")
        for _ in range(3):   # three later prompts, each proven by a tool call
            with patch.object(cache_reads, "today", lambda: DAY1):
                self.assertTrue(cache_reads.on_prompt(self.env, self.store, SID))
            self.assertEqual(cache_reads.credit(self.env, {"session_id": SID}, self.store), {"trim": 4000})
        self.assertEqual(cache_reads.days(self.store), {DAY1: {"trim": 12000}})
        self.assertEqual(self.publish()["main"]["turn_skipped"][FIELD], 90000)
        cache_reads.on_reset(self.env, self.store, SID)
        self.assertEqual(cache_reads.held(self.store), {})
        kinds = self.publish()["main"]
        self.assertEqual((kinds["turn_skipped"][FIELD], kinds["trim"][FIELD]), (90000, 12000), "both stay")
        self.add(skipped(DAY1, 10000, "p2"))
        self.assertEqual(self.publish()["main"]["turn_skipped"], {"count": 2, "bytes_avoided": 0, "est_tokens_avoided": 0,
                                                                  FIELD: 100000})

    def test_no_figure_ever_goes_down(self):
        self.add(self.trim(), skipped(DAY1, 90000, "p1"), skipped(DAY1, 5000, "p2"))
        before = self.publish()["main"]["turn_skipped"]
        os.unlink(session.fs_path(self.store.ledger_path))   # the store is gone; the platform holds the row
        self.add(self.trim(call="t2"))
        self.assertEqual(self.publish()["main"]["turn_skipped"], before)

    def test_the_local_report_adds_it_to_the_cache_re_reads_avoided(self):
        savings = load("scripts/savings.py")
        self.add(self.trim(), skipped(DAY1, 90000, "p1"), skipped(DAY2, 70000, "p2"))
        with patch.object(cache_reads, "today", lambda: DAY1):
            cache_reads.on_prompt(self.env, self.store, SID)
        cache_reads.credit(self.env, {"session_id": SID}, self.store)
        loaded = savings.load_session(self.store, measure_live=False)
        self.assertEqual(loaded["cache_read_days"], {DAY1: 4000 + 90000, DAY2: 70000})
        days = savings.by_day(loaded["rows"], loaded["cache_read_days"])
        self.assertEqual([(d["day"], d["est_tokens_avoided"], d[FIELD]) for d in days],
                         [(DAY1, 4000, 94000), (DAY2, 0, 70000)])


class PublishedForAnOlderRuntime(Published):
    """A runtime that does not know the field refuses a file that carries it:
    the count goes out, the figure waits in the ledger."""
    reads = False

    def test_the_figure_goes_out_once_on_the_day_it_was_realised(self):
        self.add(self.trim(), skipped(DAY1, 90000, "p1"), skipped(DAY2, 70000, "p2"))
        self.assertEqual(self.publish(), {"main": {
            "trim": {"count": 1, "bytes_avoided": 16000, "est_tokens_avoided": 4000},
            "turn_skipped": {"count": 2, "bytes_avoided": 0, "est_tokens_avoided": 0}}})

    def test_a_session_with_nothing_but_skipped_turns_is_published(self):
        self.add(skipped(DAY1, 500, "p1"))
        self.assertEqual(self.publish(), {"main": {"turn_skipped": {"count": 1, "bytes_avoided": 0, "est_tokens_avoided": 0}}})

    def test_later_prompts_do_not_credit_it_again_and_a_compaction_does_not_reset_it(self):
        self.add(skipped(DAY1, 500, "p1"))
        self.assertNotIn(FIELD, json.dumps(self.publish()))

    def test_no_figure_ever_goes_down(self):
        self.add(skipped(DAY1, 500, "p1"))
        self.assertNotIn(FIELD, json.dumps(self.publish()))


class RuntimeRules(unittest.TestCase):
    def test_the_mirror_refuses_what_the_runtime_refuses(self):
        key = "a" * 64
        good = {"v": 1, "plugin_version": "0.5.13", "session_sha256": key, "day": DAY1,
                "kinds": {"turn_skipped": {"count": 1, "bytes_avoided": 0, "est_tokens_avoided": 0, FIELD: 5}}}

        def accepts(change, name=key + ".json"):
            doc = json.loads(json.dumps(good))
            change(doc)
            return runtime_accepts(json.dumps(doc, sort_keys=True) + "\n", name)
        self.assertTrue(accepts(lambda doc: None))
        self.assertTrue(accepts(lambda doc: doc["kinds"]["turn_skipped"].pop(FIELD)), "a count alone")
        self.assertTrue(accepts(lambda doc: doc["kinds"]["turn_skipped"].update(count=0), key + "." + DAY1 + ".json"))
        self.assertFalse(accepts(lambda doc: doc["kinds"]["turn_skipped"].update(waited_seconds=3)), "an unknown member")
        self.assertFalse(accepts(lambda doc: doc["kinds"]["turn_skipped"].update(count=0, **{FIELD: 0})))
        self.assertFalse(accepts(lambda doc: doc["kinds"].update({"turn-skipped": doc["kinds"].pop("turn_skipped")})))
        self.assertFalse(accepts(lambda doc: doc.update(context_tokens=5)))
        self.assertFalse(accepts(lambda doc: None, key + "." + DAY2 + ".json"), "a day file holds its own day")


if __name__ == "__main__":
    unittest.main()
