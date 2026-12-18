"""A prompt-cache miss the polling runtime's bound prevented (hooks/lib/polling_cache.py).

The polling runtime replaces a poll's requested sleep with a wait for the
task's receipt, bounded by 270 seconds. When that sleep would have outlasted
the prompt cache, and the next model call then read the conversation back
from the cache, one ``cache_miss_prevented`` line (``lever: polling_wait``)
carries that call's cache read as ``est_cache_read_tokens_avoided``. This file
drives the real hooks (hooks/polling-completion.py, hooks/cache-reads.py)
with synthetic transcripts and checks:

* the credit: a bounded sleep past the cache lifetime, then a next call that
  read at least the prefix the last call cached, is one line, published in
  the cache-read member and never as a trimmed token;
* no credit when the sleep would have ended inside the lifetime (a short
  sleep, a Bash timeout that would have cut it short, the 1-hour cache, a
  transcript that does not say which), when the next call missed the
  conversation's cache, when the wait was not shorter than the sleep (that
  is ``turn_skipped``'s), or for a call already credited;
* replays credit nothing more: the same poll again, the same settle again,
  a Stop after a tool hook settled it;
* a subagent's poll is settled from the subagent's own transcript.
"""
import datetime
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import StoreCase, context, load, payload, run_hook  # noqa: E402
import entitled  # noqa: E402
import ledger  # noqa: E402
import measure  # noqa: E402
import polling_cache  # noqa: E402
import polling_receipt  # noqa: E402
import savings_publish  # noqa: E402
import session  # noqa: E402
from polling_turn_skipped_regressions import runtime_accepts  # noqa: E402

HOOK = load("hooks/polling-completion.py")
READS = load("hooks/cache-reads.py")
SUMMARY = load("hooks/session-summary.py")
FIELD = "est_cache_read_tokens_avoided"
SID = "polling-cache-session"
PREFIX = 90000 + 500   # cache read + cache creation of the poll's own call below
HIT = 91000            # the next call's cache read when the cache held


def stamp(when):
    return datetime.datetime.fromtimestamp(when, datetime.timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z")


def call(mid, when, read, created, ttl="5m", sidechain=False, model="a-model", lines=1):
    split = {"ephemeral_5m_input_tokens": created if ttl == "5m" else 0,
             "ephemeral_1h_input_tokens": created if ttl == "1h" else 0}
    usage = {"input_tokens": 10, "cache_read_input_tokens": read, "cache_creation_input_tokens": created,
             "output_tokens": 40}
    if ttl is not None:
        usage["cache_creation"] = split
    row = {"type": "assistant", "timestamp": stamp(when), "requestId": "req_" + mid,
           "message": {"id": mid, "model": model, "role": "assistant", "usage": usage}}
    if sidechain:
        row["isSidechain"] = True
    return "".join(json.dumps(row) + "\n" for _ in range(lines))


class Case(StoreCase):
    ttl = "5m"

    def setUp(self):
        super().setUp()
        self.env = {"XDG_STATE_HOME": str(self.root / "state")}
        self.cwd = (self.root / "work").resolve()
        self.cwd.mkdir()
        self.transcript = self.root / "projects" / "session.jsonl"
        self.transcript.parent.mkdir(parents=True)
        # Earlier turns, then the call that issued the poll, ten seconds ago.
        self.write(call("msg_0", time.time() - 60, 80000, 10000, self.ttl) +
                   call("msg_1", time.time() - 10, 90000, 500, self.ttl, lines=2))
        self.handle("UserPromptSubmit", "prompt", None)
        found = next(self.root.rglob("deadline.json")).parent
        self.state = Path(session.fs_path(str(found)))

    def write(self, text, path=None):
        with open(path or self.transcript, "a", encoding="utf-8") as fh:
            fh.write(text)

    def item(self, tool_use_id, tool_input, tool="Bash", **fields):
        return payload(self.scratch, tool, tool_input, None, session_id=SID, tool_use_id=tool_use_id,
                       cwd=str(self.cwd), transcript_path=str(self.transcript), **fields)

    def handle(self, event, tool_use_id, tool_input, **fields):
        return HOOK.handle(context(self.item(tool_use_id, tool_input, **fields), env=self.env, event=event))

    def stop(self, **fields):
        stop = payload(self.scratch, None, None, None, session_id=SID, transcript_path=str(self.transcript), **fields)
        return READS.handle(context(stop, env=self.env, event="Stop"))

    def rows(self):
        return [row for row in ledger.load(self.store) if row["kind"] == "cache_miss_prevented"]

    def owned(self, name="x"):
        record = dict(receipt=str(self.state / (name + ".done")), nonce="b" * 32, tool_use_id="launch-" + name,
                      paths=[str(self.cwd / "run.log")], background_id="bg1", cancelled=False)
        polling_receipt.write(self.state / ("task-" + name + ".json"), record)
        polling_receipt.write(record["receipt"], dict(nonce=record["nonce"], exit_code=0,
                                                      completed_monotonic=time.monotonic()))
        return record

    def poll(self, command="sleep 400; tail -3 run.log", tool_use_id="poll", timeout=600000, **fields):
        value = dict(command=command)
        if timeout is not None:
            value["timeout"] = timeout
        return self.handle("PreToolUse", tool_use_id, value, **fields)

    def pending(self):
        folder = Path(session.fs_path(self.store.path)) / polling_cache.DIRECTORY
        return sorted(p.name for p in folder.glob("*.json") if polling_cache.PENDING.match(p.name)) if folder.is_dir() else []

    def next_call(self, read=HIT, created=300, mid="msg_2", path=None, sidechain=False):
        self.write(call(mid, time.time() + 1, read, created, self.ttl, sidechain=sidechain, lines=3), path)


class Credit(Case):
    def test_a_bounded_sleep_past_the_cache_then_a_cache_hit_is_one_line(self):
        self.owned()
        reply = self.poll()
        self.assertEqual(reply["hookSpecificOutput"]["updatedInput"]["command"], "tail -3 run.log")
        self.assertEqual(len(self.pending()), 1)
        self.assertEqual(self.rows(), [], "nothing is credited before the next call is seen")
        self.handle("PostToolUse", "poll", dict(command="tail -3 run.log"))
        self.assertEqual(self.rows(), [], "the next call is not in the transcript yet")
        self.next_call()
        self.handle("PreToolUse", "after", dict(command="true"))
        rows = self.rows()
        self.assertEqual(len(rows), 1, rows)
        row = rows[0]
        self.assertEqual((row["lever"], row["context_tokens"], row[FIELD], row["next_context_tokens"]),
                         ("polling_wait", HIT, HIT, 10 + HIT + 300))
        self.assertEqual((row["bytes_before"], row["bytes_after"], row["est_tokens_avoided"]), (0, 0, 0),
                         "nothing left the context: never a trimmed token")
        self.assertEqual((row["ttl_seconds"], row["requested_sleep_seconds"]), (300, 400.0))
        self.assertTrue(0 <= row["waited_seconds"] < 30, row)
        self.assertNotIn("run.log", json.dumps(row))
        self.assertEqual(self.pending(), [])

    def test_replays_credit_nothing_more(self):
        self.owned()
        self.poll()
        self.poll()   # the same PreToolUse delivered again
        self.assertEqual(len(self.pending()), 1)
        self.next_call()
        for event, tool_use_id in (("PreToolUse", "after"), ("PreToolUse", "after"), ("PostToolBatch", "batch")):
            self.handle(event, tool_use_id, dict(command="true"))
        self.stop()
        self.assertEqual(len(self.rows()), 1)
        self.poll()   # and once more after it settled
        self.assertEqual(self.pending(), [])
        self.next_call(mid="msg_3")
        self.handle("PreToolUse", "later", dict(command="true"))
        self.assertEqual(len(self.rows()), 1)

    def test_two_bounded_polls_in_one_batch_credit_their_one_next_call_once(self):
        self.owned()
        self.poll(tool_use_id="poll-a")
        self.poll("sleep 500 && cat run.log", tool_use_id="poll-b")
        self.assertEqual(len(self.pending()), 2)
        self.next_call()
        self.handle("PreToolUse", "after", dict(command="true"))
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.pending(), [], "both are settled")

    def test_stop_settles_a_turn_whose_last_call_followed_the_wait(self):
        self.owned()
        self.poll()
        self.next_call()
        self.stop()
        self.assertEqual([row[FIELD] for row in self.rows()], [HIT])

    def test_session_end_settles_a_reply_that_reached_the_transcript_after_stop(self):
        # Claude Code 2.1.280 on Linux runs Stop before the turn's last reply is written.
        self.owned()
        self.poll()
        self.stop()
        self.assertEqual(self.rows(), [])
        self.next_call()
        end = payload(self.scratch, None, None, None, session_id=SID, transcript_path=str(self.transcript),
                      reason="other")
        SUMMARY.handle(context(end, env=self.env, event="SessionEnd"))
        self.assertEqual([row[FIELD] for row in self.rows()], [HIT])

    def test_a_subagents_poll_is_settled_from_its_own_transcript(self):
        agent = self.root / "projects" / "session" / "subagents" / "agent-a1b2c3.jsonl"
        agent.parent.mkdir(parents=True)
        self.write(call("sub_1", time.time() - 10, 40000, 2000, sidechain=True), agent)
        self.owned()
        self.poll(agent_id="a1b2c3")
        self.assertEqual(len(self.pending()), 1)
        self.next_call(path=agent, sidechain=True, mid="sub_2", read=42500)
        self.next_call()   # the conversation's own call is not the subagent's
        self.handle("PreToolUse", "main", dict(command="true"))
        self.stop()
        self.assertEqual(self.rows(), [], "only the subagent's hooks settle it")
        self.handle("PreToolUse", "sub", dict(command="true"), agent_id="a1b2c3")
        rows = self.rows()
        self.assertEqual([(row[FIELD], row.get("subagent")) for row in rows], [(42500, True)])
        self.assertEqual(self.pending(), [])


class NoCredit(Case):
    def settle(self):
        self.next_call()
        self.handle("PreToolUse", "after", dict(command="true"))
        self.stop()
        return self.rows()

    def test_a_sleep_that_would_have_ended_inside_the_lifetime(self):
        self.owned()
        self.poll("sleep 200; tail -3 run.log")
        self.assertEqual(self.pending(), [], "10 s since the last call + 200 s is inside 300 s")
        self.assertEqual(self.settle(), [])

    def test_a_bash_timeout_that_would_have_cut_the_sleep_short(self):
        self.owned()
        self.poll(timeout=None)   # Claude Code's 120-second default ends it first
        self.poll(tool_use_id="poll-2", timeout=200000)
        self.poll(tool_use_id="poll-3", timeout="600000")   # not a number: the default
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.settle(), [])

    def test_a_next_call_that_missed_the_conversations_cache(self):
        self.owned()
        self.poll()
        self.next_call(read=15000, created=76000)   # only the shared system prompt was still warm
        self.handle("PreToolUse", "after", dict(command="true"))
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.pending(), [], "settled: it will not be credited later either")
        self.poll(tool_use_id="poll-2")
        self.next_call(read=0, created=91000, mid="msg_3")
        self.handle("PreToolUse", "after-2", dict(command="true"))
        self.assertEqual(self.rows(), [])

    def test_a_wait_not_shorter_than_the_sleep_is_turn_skipped_not_this(self):
        self.owned()
        self.poll("sleep 0; tail -3 run.log")
        self.assertEqual(self.pending(), [])

    def test_no_sleep_asked_for(self):
        self.owned()
        self.assertIsNone(self.poll("tail -3 run.log"))
        self.assertEqual(self.pending(), [])

    def test_a_transcript_that_cannot_prove_the_next_call(self):
        self.owned()
        self.poll()
        self.transcript.write_text("", encoding="utf-8")   # the earlier calls are gone from the tail
        self.next_call()
        self.handle("PreToolUse", "after", dict(command="true"))
        self.assertEqual(self.rows(), [])
        self.assertEqual(len(self.pending()), 1, "left pending, never guessed")

    def test_a_stale_pending_file_is_dropped(self):
        self.owned()
        self.poll()
        later = time.time() + polling_cache.MAX_PENDING_SECONDS + 60
        self.assertEqual(polling_cache.settle(self.store.path, self.item("x", {}), now=later), [])
        self.assertEqual(self.pending(), [])


class OneHourCache(Case):
    ttl = "1h"

    def test_a_sleep_inside_the_hour_prevents_nothing(self):
        self.owned()
        self.poll()
        self.assertEqual(self.pending(), [])


class UnknownLifetime(Case):
    ttl = None   # no cache_creation split: the 1-hour lifetime is assumed, which credits less

    def test_nothing_is_credited_on_an_assumed_lifetime(self):
        self.owned()
        self.poll()
        self.assertEqual(self.pending(), [])


class ThroughTheHookProcess(Case):
    def test_the_line_is_committed_by_hook_run_with_no_reply(self):
        data = entitled.write(str(self.root / "plugin-data"))
        env = dict(self.env, CLAUDE_PLUGIN_DATA=data)
        self.owned()

        def run(event, tool_use_id, tool_input):
            return run_hook(dict(self.item(tool_use_id, tool_input), hook_event_name=event),
                            HOOK.handle, HOOK.EVENTS, env=env, feature=HOOK.FEATURE, budget=HOOK.BUDGET)
        reply = run("PreToolUse", "poll", dict(command="sleep 400; tail -3 run.log", timeout=600000))
        self.assertEqual(reply["hookSpecificOutput"]["updatedInput"]["command"], "tail -3 run.log")
        self.next_call()
        self.assertIsNone(run("PreToolUse", "after", dict(command="true")))
        self.assertEqual([row[FIELD] for row in self.rows()], [HIT])
        # Off with the lever: nothing is bounded, so nothing is pending.
        off = run_hook(dict(self.item("off", dict(command="sleep 400; tail -3 run.log", timeout=600000)),
                            hook_event_name="PreToolUse"),
                       HOOK.handle, HOOK.EVENTS, env=dict(env, ORK_METER_TRIM="off"), feature=HOOK.FEATURE,
                       budget=HOOK.BUDGET)
        self.assertIsNone(off)
        self.assertEqual(self.pending(), [])


class CallAfter(unittest.TestCase):
    def setUp(self):
        import tempfile
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = os.path.join(temporary.name, "t.jsonl")

    def write(self, text):
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(text)

    def test_the_first_call_since_with_its_largest_snapshot(self):
        now = time.time()
        self.write(call("m1", now - 30, 100, 10))
        self.assertIsNone(measure.call_after(self.path, now), "not there yet")
        self.write(call("m2", now + 1, 500, 20) + call("m2", now + 1, 700, 20) + call("m3", now + 2, 9000, 9))
        self.assertEqual(measure.call_after(self.path, now),
                         {"id": "m2", "timestamp": measure.call_after(self.path, now)["timestamp"],
                          "cache_read_tokens": 700, "prompt_tokens": 10 + 700 + 20})

    def test_a_tail_without_an_earlier_call_proves_nothing(self):
        now = time.time()
        self.write(call("m2", now + 1, 500, 20))
        self.assertIsNone(measure.call_after(self.path, now))

    def test_sidechain_and_synthetic_rows(self):
        now = time.time()
        self.write(call("m1", now - 30, 100, 10) + call("s1", now + 1, 1, 1, sidechain=True) +
                   call("x1", now + 1, 0, 0, model="<synthetic>") + call("m2", now + 2, 600, 0))
        self.assertEqual(measure.call_after(self.path, now)["id"], "m2")
        self.assertEqual(measure.call_after(self.path, now, sidechain=True)["id"], "s1", "a subagent's own transcript")
        self.assertIsNone(measure.call_after(self.path, "x"))
        self.assertIsNone(measure.call_after(os.path.join(os.path.dirname(self.path), "missing.jsonl"), now))


class Published(StoreCase):
    def setUp(self):
        super().setUp()
        savings_publish._probed.clear()
        self.data = entitled.write(str(self.root / "plugin-data"))
        self.env = {"CLAUDE_PLUGIN_DATA": self.data, "XDG_STATE_HOME": str(self.root / "state")}
        package = self.root / "runtime"
        package.mkdir()
        body = os.urandom(64) + b'json:"est_cache_read_tokens_avoided,omitempty"' + os.urandom(64)
        (package / "runtime").write_bytes(body)
        (package / "SHA256").write_text(hashlib.sha256(body).hexdigest() + "\n", encoding="ascii")
        patcher = patch.object(savings_publish, "runtime_package",
                               lambda env, plugin_root=None: (str(package / "runtime"), str(package / "SHA256")))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_it_goes_out_in_the_cache_read_member_beside_a_cleared_context(self):
        wait = {"ttl_seconds": 300, "requested_sleep_seconds": 400, "waited_seconds": 3.2}
        rows = [ledger.stamp(ledger.cache_miss_prevented(HIT, 91310, "polling_wait", wait), SID, "after"),
                ledger.stamp(ledger.cache_miss_prevented(184000, 18003, "stale_guard"), SID)]
        session.private_dir(self.store.path)
        for row in rows:
            row["ts"] = "2026-12-18T10:00:00Z"
            ledger.append(self.store, row)
        savings_publish.publish(self.env, self.store, SID, "0.5.14", force=True)
        files = sorted(Path(self.data, "savings").glob("*.json"))
        self.assertEqual(len(files), 1)
        text = files[0].read_text(encoding="utf-8")
        self.assertTrue(runtime_accepts(text, files[0].name), text)
        self.assertEqual(json.loads(text)["kinds"], {"cache_miss_prevented": {
            "count": 2, "bytes_avoided": 0, "est_tokens_avoided": 184000 - 18003, FIELD: HIT}})
        for private in ("polling_wait", "ttl_seconds", "waited_seconds", "requested_sleep_seconds", "91310"):
            self.assertNotIn(private, text, "local only")
        savings = load("scripts/savings.py")
        loaded = savings.load_session(self.store, measure_live=False)
        self.assertEqual(loaded["cache_read_days"], {"2026-12-18": HIT})
        from io import StringIO
        from contextlib import redirect_stdout
        out = StringIO()
        with redirect_stdout(out):
            savings.print_not_resent(loaded["rows"])
        self.assertIn("Expired conversations cleared before being sent again: 1, 165,997 tokens never re-sent", out.getvalue())
        self.assertIn("Long sleeps cut short inside the prompt cache's lifetime: 1; the next call read 91,000 tokens",
                      out.getvalue())


if __name__ == "__main__":
    unittest.main()
