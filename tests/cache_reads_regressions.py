"""Cache re-reads trimmed output avoided (hooks/lib/cache_reads.py).

A trim's ``est_tokens_avoided`` counts one read of the trimmed output. Every
later user prompt re-reads the context, so the hooks also count, per kind and
UTC day, ``est_cache_read_tokens_avoided``: the trims still in the context
(``held``) once per prompt, until a compaction or clear empties it. This file
checks:

* the counting rule through the real hooks: trim, prompt, prompt, compact,
  prompt; several kinds; a day rollover; a prompt with nothing held; and what
  is never held (a subagent's trims, a duplicate line, recovered output);
* a prompt is credited only once a model call is proven (a tool hook, Stop,
  the next prompt), once however many hooks prove it, and never when a
  compaction comes first (Claude Code can compact at the start of a turn);
* what is never counted: a prompt the stale-context guard holds, one that
  opens with a local command;
* the gate: no field and no day file reach the published files unless the
  runtime this plugin runs declares the field, the totals stay in the session
  store meanwhile, and the first startup with a runtime that reads them
  republishes the sessions still on disk;
* the hooks fail open: exit 0, nothing printed, whatever the state.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import ROOT, StoreCase, git_bash, load, run_hook  # noqa: E402
import entitled  # noqa: E402
entitled.install()
import cache_reads  # noqa: E402
import features  # noqa: E402
import ledger  # noqa: E402
import savings_publish  # noqa: E402
import session  # noqa: E402

FIELD = "est_cache_read_tokens_avoided"
SID = "cache-read-session"
DAY1, DAY2 = "2026-12-10", "2026-12-11"
PROMPT_HOOK = load("hooks/cache-reads.py")
START_HOOK = load("hooks/trim-session.py")


def fake_runtime(directory, reads):
    """A runtime package whose binary declares the field or not, as a Go
    binary keeps a struct tag. Returns ``(binary, manifest)``."""
    os.makedirs(directory, exist_ok=True)
    binary, manifest = os.path.join(directory, "runtime"), os.path.join(directory, "SHA256")
    tag = b'json:"est_cache_read_tokens_avoided,omitempty"' if reads else b'json:"est_tokens_avoided"'
    body = os.urandom(64) + b"\x00" * (1 << 20) + tag + os.urandom(64)
    Path(binary).write_bytes(body)
    Path(manifest).write_text(hashlib.sha256(body).hexdigest() + "\n", encoding="ascii")
    return binary, manifest


class Case(StoreCase):
    reads = True

    def setUp(self):
        super().setUp()
        savings_publish._probed.clear()
        self.data = entitled.write(str(self.root / "plugin-data"))
        # Its own state directory: pending prompts are per session id there.
        self.env = {"CLAUDE_PLUGIN_DATA": self.data, "XDG_STATE_HOME": str(self.root / "state")}
        self.runtime = fake_runtime(str(self.root / "runtime"), self.reads)
        patcher = patch.object(savings_publish, "runtime_package", lambda env, plugin_root=None: self.runtime)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.calls = 0

    def trim(self, kind="trim", before=20000, after=4000, day=DAY1, **stamp):
        self.calls += 1
        build = {"trim": lambda: ledger.trimmed("Bash", before, after),
                 "test_filter": lambda: ledger.test_filtered("Bash", before, after),
                 "dedupe": lambda: ledger.deduped(before, after, ledger.sha256_hex("p")),
                 "recovery": lambda: ledger.recovered("Bash", after),
                 "loop": lambda: ledger.loop("Bash", 3, False)}[kind]
        row = ledger.stamp(build(), SID, stamp.get("call", "call-%d" % self.calls), stamp.get("agent_id"))
        row["ts"] = day + "T10:00:00Z"
        session.private_dir(self.store.path)
        ledger.append(self.store, row)
        return row["est_tokens_avoided"]

    def event(self, name, **fields):
        body = {"hook_event_name": name, "session_id": SID, "scratchpad_dir": str(self.scratch),
                "transcript_path": str(self.root / "missing.jsonl")}
        body.update(fields)
        return body

    def prompt(self, day=DAY1, text="please go on"):
        with patch.object(cache_reads, "today", lambda: day):
            return run_hook(self.event("UserPromptSubmit", prompt=text), PROMPT_HOOK.handle, PROMPT_HOOK.EVENTS,
                            env=self.env, raw=True)

    def stop(self):
        return run_hook(self.event("Stop", stop_hook_active=False), PROMPT_HOOK.handle, PROMPT_HOOK.EVENTS,
                        env=self.env, raw=True)

    def tool(self, event="PostToolUse"):
        """Any Python tool hook: hook.run credits before its own gates."""
        self.calls += 1
        body = self.event(event, tool_name="Edit", tool_use_id="edit-%d" % self.calls)
        return run_hook(body, lambda ctx: None, (event,), env=self.env, raw=True)

    def turn(self, day=DAY1, text="please go on"):
        """A prompt whose turn reached the model (Stop)."""
        self.prompt(day, text)
        self.stop()

    def start(self, source):
        return run_hook(self.event("SessionStart", source=source), START_HOOK.handle, START_HOOK.EVENTS, env=self.env)

    def published(self, day=None):
        key = hashlib.sha256(SID.encode()).hexdigest()
        name = key + (".%s" % day if day else "") + ".json"
        target = Path(self.data, "savings", name)
        return json.loads(target.read_text(encoding="utf-8")) if target.exists() else None

    def publish(self):
        return savings_publish.publish(self.env, self.store, SID, "0.5.12", force=True)


class Counting(Case):
    def test_trim_prompt_prompt_compact_prompt(self):
        held = self.trim()                     # 20000 -> 4000 bytes: 4000 tokens kept out
        self.assertEqual(held, 4000)
        self.assertEqual(self.prompt(), "")    # no reply, ever
        self.assertEqual(cache_reads.days(self.store), {})   # pending: no model call proven yet
        self.prompt()                          # the next prompt proves the first one's turn
        self.assertEqual(cache_reads.days(self.store), {DAY1: {"trim": 4000}})
        self.start("compact")                  # before the second one's: it is dropped
        self.prompt()                          # nothing held after the compaction
        self.stop()
        self.assertEqual(cache_reads.days(self.store), {DAY1: {"trim": 4000}})
        self.trim(before=8000, after=4000)     # a new trim after the compaction: 1000 held
        self.turn()
        self.assertEqual(cache_reads.days(self.store), {DAY1: {"trim": 5000}})
        self.start("clear")
        self.turn()
        self.assertEqual(cache_reads.days(self.store), {DAY1: {"trim": 5000}})
        # A resume keeps the conversation, so what it holds is still held.
        self.trim(before=8000, after=4000)
        self.start("resume")
        self.turn()
        self.assertEqual(cache_reads.days(self.store), {DAY1: {"trim": 6000}})
        # The published row: the trim figures as before, the re-reads beside them.
        self.publish()
        row = self.published()
        self.assertEqual(row["day"], DAY1)
        self.assertEqual(row["kinds"]["trim"], {"count": 3, "bytes_avoided": 24000, "est_tokens_avoided": 6000,
                                                FIELD: 6000})

    def test_prompt_compact_stop_credits_nothing(self):
        """Claude Code can compact at the start of a turn, before the model
        reads anything: the prompt is never credited."""
        self.trim()
        self.prompt()
        self.start("compact")
        self.stop()
        self.tool()
        self.prompt()
        self.assertEqual(cache_reads.days(self.store), {})
        self.assertFalse(os.path.exists(cache_reads.pending_path(self.env, SID, create=False)))

    def test_prompt_tool_use_credits_once(self):
        self.trim()
        self.prompt()
        for event in ("PreToolUse", "PostToolUse", "PostToolUseFailure", "PostToolBatch"):
            self.tool(event)
        self.stop()
        self.prompt()   # nothing was pending: nothing added
        self.assertEqual(cache_reads.days(self.store), {DAY1: {"trim": 4000}})

    def test_held_is_what_the_context_held_when_the_prompt_arrived(self):
        """A trim within the turn is read for the first time after the prompt:
        its est_tokens_avoided counts that read, so the prompt does not."""
        self.trim()
        self.prompt()
        self.trim(before=8000, after=4000)
        self.tool()
        self.assertEqual(cache_reads.days(self.store), {DAY1: {"trim": 4000}})
        self.turn()
        self.assertEqual(cache_reads.days(self.store), {DAY1: {"trim": 9000}})

    def test_parallel_proofs_credit_once(self):
        self.trim()
        self.prompt()
        path = cache_reads.pending_path(self.env, SID, create=False)
        claimed = []
        real = cache_reads._claim

        def racing(target):
            got = real(target)
            claimed.append(got is not None)
            if got is not None:
                claimed.append(real(target) is not None)   # a second hook, after the first won
            return got
        with patch.object(cache_reads, "_claim", racing):
            self.tool()
        self.assertEqual(claimed, [True, False])
        self.assertFalse(os.path.exists(path))
        self.assertEqual(cache_reads.days(self.store), {DAY1: {"trim": 4000}})

    def test_several_kinds(self):
        self.trim("trim", 20000, 4000)          # 4000
        self.trim("test_filter", 12000, 4000)   # 2000
        self.trim("dedupe", 4400, 400)          # 1000
        self.trim("loop")                       # a count-only event holds nothing
        self.turn()
        self.turn()
        self.assertEqual(cache_reads.days(self.store), {DAY1: {"trim": 8000, "test_filter": 4000, "dedupe": 2000}})
        self.publish()
        kinds = self.published()["kinds"]
        self.assertEqual({k: v.get(FIELD) for k, v in kinds.items()},
                         {"trim": 8000, "test_filter": 4000, "dedupe": 2000, "loop_warning": None})
        self.assertEqual(kinds["loop_warning"], {"count": 1, "bytes_avoided": 0, "est_tokens_avoided": 0})

    def test_never_held_subagent_duplicate_and_recovered(self):
        self.trim(call="main")                              # 4000
        self.trim(call="main")                              # the same call's line again: counted once
        self.trim(call="sub", agent_id="agent-7")           # in a subagent's context, not the conversation's
        self.trim("dedupe", 4400, 400, call="read")         # 1000
        self.trim("recovery", 0, 6000, call="recover")      # 1500 tokens back in the context
        self.assertEqual(cache_reads.held(self.store), {"trim": 2500, "dedupe": 1000})
        self.turn()
        self.assertEqual(cache_reads.days(self.store), {DAY1: {"trim": 2500, "dedupe": 1000}})

    def test_a_day_rollover(self):
        self.trim()
        self.turn(DAY1)
        self.prompt(DAY1)   # arrives before midnight, proven after: the prompt's day
        with patch.object(cache_reads, "today", lambda: DAY2):
            self.stop()
        self.turn(DAY2)
        self.turn(DAY2)
        self.assertEqual(cache_reads.days(self.store), {DAY1: {"trim": 8000}, DAY2: {"trim": 8000}})
        self.publish()
        first = self.published()
        self.assertEqual(first["day"], DAY1)
        self.assertEqual(first["kinds"]["trim"], {"count": 1, "bytes_avoided": 16000, "est_tokens_avoided": 4000,
                                                  FIELD: 8000})
        later = self.published(DAY2)
        self.assertEqual(set(later), {"v", "plugin_version", "session_sha256", "day", "kinds"})
        self.assertEqual((later["day"], later["session_sha256"]), (DAY2, first["session_sha256"]))
        # Only re-reads on this row: the trims stay on the first day's.
        self.assertEqual(later["kinds"], {"trim": {"count": 0, "bytes_avoided": 0, "est_tokens_avoided": 0,
                                                   FIELD: 8000}})

    def test_a_prompt_with_nothing_held(self):
        pending = cache_reads.pending_path(self.env, SID, create=False)
        # No ledger at all: no store is made, nothing written.
        self.turn()
        self.assertFalse(self.store.has_ledger())
        self.assertFalse(os.path.exists(cache_reads.state_path(self.store)))
        # Only count-only events: nothing held, nothing pending, written or published.
        self.trim("loop")
        self.prompt()
        self.assertFalse(os.path.exists(pending))
        self.stop()
        self.assertFalse(os.path.exists(cache_reads.state_path(self.store)))
        self.assertIsNone(self.published())
        # Everything held was compacted away.
        self.trim()
        self.start("compact")
        self.turn()
        self.assertFalse(os.path.exists(pending))
        self.assertEqual(cache_reads.days(self.store), {})
        self.publish()
        self.assertNotIn(FIELD, self.published()["kinds"]["trim"])

    def test_prompts_that_may_not_reach_the_model_are_not_counted(self):
        self.trim()
        for text in ("/cost", "  /compact keep the plan", "! ls", "# remember this"):
            self.turn(text=text)
        with patch.object(features, "stale_guard_holds", lambda *a, **k: True):
            self.prompt()
        self.prompt(text="/cost")
        self.assertEqual(cache_reads.days(self.store), {})
        self.turn(text="what does /cost show?")
        self.assertEqual(cache_reads.days(self.store), {DAY1: {"trim": 4000}})

    def test_a_prompt_republishes_at_most_once_a_minute(self):
        self.trim()
        self.turn()
        self.assertEqual(self.published()["kinds"]["trim"][FIELD], 4000)
        self.turn()   # counted, published within the minute's next write
        self.assertEqual(self.published()["kinds"]["trim"][FIELD], 4000)
        self.assertEqual(cache_reads.days(self.store), {DAY1: {"trim": 8000}})
        self.publish()
        self.assertEqual(self.published()["kinds"]["trim"][FIELD], 8000)

    def test_subagent_lines_are_marked_through_the_hook_path(self):
        def handler(ctx):
            ctx.record(ledger.loop("Bash", 3, False))   # committed without a reply, as a trim is with one
            return None
        for agent in (None, "agent-1"):
            body = self.event("PostToolUseFailure", tool_name="Bash", tool_use_id="call-%s" % agent)
            if agent:
                body["agent_id"] = agent
            run_hook(body, handler, ("PostToolUseFailure",), env=self.env)
        rows = ledger.load(self.store)
        self.assertEqual([row.get("subagent") for row in rows], [None, True])
        self.assertNotIn("agent-1", json.dumps(rows))


class OldRuntime(Case):
    reads = False

    def test_no_field_for_an_old_runtime_and_nothing_lost(self):
        self.trim()
        self.turn(DAY1)
        self.turn(DAY2)
        self.publish()
        row = self.published()
        self.assertEqual(row["kinds"], {"trim": {"count": 1, "bytes_avoided": 16000, "est_tokens_avoided": 4000}})
        self.assertNotIn(FIELD, Path(self.data, "savings").joinpath(row["session_sha256"] + ".json").read_text())
        self.assertEqual(os.listdir(os.path.join(self.data, "savings")), [row["session_sha256"] + ".json"])
        # Kept locally meanwhile, and the backfill waits for a runtime that reads them.
        self.assertEqual(cache_reads.days(self.store), {DAY1: {"trim": 4000}, DAY2: {"trim": 4000}})
        self.assertEqual(savings_publish.backfill_cache_reads(self.env, "0.5.12", time.monotonic() + 10, [self.store]), 0)
        self.assertFalse(os.path.exists(os.path.join(self.data, savings_publish.CACHE_READ_BACKFILL_MARKER)))
        # A plugin update brings a runtime that reads them: the session's
        # re-reads go out, once, though it has ended.
        self.runtime = fake_runtime(str(self.root / "runtime-new"), True)
        self.assertEqual(savings_publish.backfill_cache_reads(self.env, "0.5.12", time.monotonic() + 10, [self.store]), 1)
        self.assertEqual(self.published()["kinds"]["trim"][FIELD], 4000)
        self.assertEqual(self.published(DAY2)["kinds"]["trim"][FIELD], 4000)
        self.assertTrue(os.path.exists(os.path.join(self.data, savings_publish.CACHE_READ_BACKFILL_MARKER)))
        self.assertEqual(savings_publish.backfill_cache_reads(self.env, "0.5.12", time.monotonic() + 10, [self.store]), 0)


class RuntimeProbe(unittest.TestCase):
    def setUp(self):
        savings_publish._probed.clear()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = str(self.root / "data")
        session.private_dir(self.data)
        self.env = {"CLAUDE_PLUGIN_DATA": self.data}
        self.plugin = self.root / "plugin"
        package = savings_publish.runtime_package(self.env, str(self.plugin))
        self.assertIsNotNone(package, "every CI platform is a release target")
        self.binary, self.manifest = package

    def install(self, reads):
        made = fake_runtime(str(self.root / "made"), reads)
        os.makedirs(os.path.dirname(self.binary), exist_ok=True)
        os.replace(made[0], self.binary)
        os.replace(made[1], self.manifest)

    def reads(self):
        return savings_publish.runtime_reads_cache_reads(self.env, str(self.plugin))

    def test_the_runtime_decides(self):
        self.install(False)
        self.assertFalse(self.reads())
        savings_publish._probed.clear()
        self.install(True)
        self.assertTrue(self.reads())
        known = json.loads(Path(self.data, savings_publish.RUNTIME_PROBE).read_text())
        self.assertEqual(known["runtime_sha256"], Path(self.manifest).read_text().strip())
        self.assertIs(known["reads_cache_reads"], True)
        # Kept per digest: the binary is not read again.
        savings_publish._probed.clear()
        with patch.object(savings_publish, "_scan", side_effect=AssertionError("read again")):
            self.assertTrue(self.reads())

    def test_any_doubt_means_no(self):
        self.assertFalse(self.reads())   # no package
        self.install(True)
        Path(self.binary).write_bytes(Path(self.binary).read_bytes() + b"changed")
        self.assertFalse(self.reads())   # not the verified runtime: runtime.sh would not run it
        self.assertFalse(os.path.exists(os.path.join(self.data, savings_publish.RUNTIME_PROBE)))
        Path(self.manifest).write_text("not a digest", encoding="ascii")
        self.assertFalse(self.reads())
        self.assertFalse(savings_publish.runtime_reads_cache_reads({}, str(self.plugin)))   # no data directory

    def test_a_source_checkout_uses_the_development_runtime_only_when_asked(self):
        (self.plugin / ".git").mkdir(parents=True)
        dev = savings_publish.runtime_package(dict(self.env, ORK_DEV_RUNTIME="1"), str(self.plugin))[0]
        self.assertEqual(Path(dev).parent.parent, self.plugin / ".local" / "runtime")
        self.assertEqual(savings_publish.runtime_package(self.env, str(self.plugin))[0], self.binary)


class Documents(unittest.TestCase):
    def rows(self):
        row = ledger.stamp(ledger.trimmed("Bash", 20000, 4000), "s", "c")
        row["ts"] = DAY1 + "T00:00:01Z"
        return [row]

    def test_without_reads_the_file_is_what_it_was(self):
        self.assertEqual(savings_publish.documents(self.rows(), "s", "0.5.12"),
                         {hashlib.sha256(b"s").hexdigest() + ".json": savings_publish.document(self.rows(), "s", "0.5.12")})

    def test_unusable_reads_are_left_out(self):
        reads = {"yesterday": {"trim": 5}, DAY2: {"trim": 0, "Bad": 3, "trim_": -1}}
        docs = savings_publish.documents(self.rows(), "s", "0.5.12", reads)
        self.assertEqual(len(docs), 1)
        self.assertNotIn(FIELD, json.dumps(docs))

    def test_prune_takes_day_files_too(self):
        data = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(data, True))
        directory = os.path.join(data, "savings")
        os.makedirs(directory)
        key = "a" * 64
        for name in (key + ".json", key + "." + DAY2 + ".json", key + ".x.json"):
            Path(directory, name).write_text("{}")
        savings_publish.prune({"CLAUDE_PLUGIN_DATA": data}, time.time() + savings_publish.PRUNE_SECONDS + 60)
        self.assertEqual(os.listdir(directory), [key + ".x.json"])


class FailOpen(Case):
    def test_damaged_state_and_ledger(self):
        self.trim()
        Path(cache_reads.state_path(self.store)).write_text("{not json")
        with open(self.store.ledger_path, "a", encoding="utf-8") as fh:
            fh.write("garbage\n{\"kind\": 7}\n")
        self.assertEqual(self.prompt(), "")
        self.assertEqual(self.stop(), "")
        # A damaged state counts as a compaction: nothing before it is held.
        self.assertEqual(cache_reads.days(self.store), {})
        self.trim()
        self.turn()
        self.assertEqual(cache_reads.days(self.store), {DAY1: {"trim": 4000}})
        Path(cache_reads.pending_path(self.env, SID)).write_text("[1, 2]")
        self.assertEqual(self.tool(), "")
        self.assertEqual(self.stop(), "")
        self.assertEqual(cache_reads.days(self.store), {DAY1: {"trim": 4000}})
        Path(cache_reads.state_path(self.store)).write_text(json.dumps(
            {"v": 1, "mark": -5, "days": {DAY1: {"trim": "many", "unknown_kind": 3, "dedupe": 10 ** 12 + 1}}}))
        self.assertEqual(cache_reads.days(self.store), {})

    def test_an_exception_prints_nothing(self):
        self.trim()
        with patch.object(cache_reads, "on_prompt", side_effect=RuntimeError("boom")):
            self.assertEqual(self.prompt(), "")
        self.prompt()
        with patch.object(cache_reads, "credit", side_effect=RuntimeError("boom")):
            self.assertEqual(self.stop(), "")
            self.assertEqual(self.tool(), "")   # the tool hook itself still runs: no reply here either way
        self.stop()
        self.assertEqual(cache_reads.days(self.store), {DAY1: {"trim": 4000}})
        with patch.object(cache_reads, "on_reset", side_effect=RuntimeError("boom")):
            self.start("compact")   # the rest of trim-session still runs
        with patch.object(savings_publish, "runtime_reads_cache_reads", side_effect=RuntimeError("boom")):
            self.assertFalse(self.publish())   # nothing written rather than a guess

    @unittest.skipIf(git_bash() is None, "no Git Bash")
    def test_through_py_sh(self):
        self.trim()
        Path(cache_reads.state_path(self.store)).write_text("\x00\xff")
        env = dict(os.environ, CLAUDE_PLUGIN_DATA=self.data)
        for stdin in ("", "not json", "[]", json.dumps(self.event("UserPromptSubmit", prompt=7)),
                      json.dumps(self.event("UserPromptSubmit", prompt="go on")), json.dumps(self.event("Stop"))):
            done = subprocess.run([git_bash(), (ROOT / "hooks/py.sh").as_posix(), "cache-reads.py"], input=stdin,
                                  env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual((done.returncode, done.stdout), (0, ""), stdin)


class Wiring(unittest.TestCase):
    def test_hooks_json(self):
        hooks = json.loads((ROOT / "hooks/hooks.json").read_text())["hooks"]
        runs = [(event, group.get("matcher"), hook["timeout"]) for event, groups in hooks.items() for group in groups
                for hook in group["hooks"] if hook["command"].endswith('py.sh" cache-reads.py')]
        self.assertEqual(sorted(runs), [("Stop", None, 5), ("UserPromptSubmit", None, 5)])
        self.assertNotIn("PreCompact", hooks)   # SessionStart(compact) resets: trim-session.py
        self.assertEqual(PROMPT_HOOK.EVENTS, ("UserPromptSubmit", "Stop"))
        self.assertFalse(hasattr(PROMPT_HOOK, "FEATURE"), "accounting, not a lever")


if __name__ == "__main__":
    unittest.main()
