"""An expired context cleared before it was re-sent (hooks/lib/cache_miss.py).

The cache levers used to record a bare count: a prompt held, a nudge shown.
A count is not a saving. ``cache_miss_prevented`` is recorded only for a
measured outcome, and this file drives the real hooks through it:

* a prompt held on an expired context, the conversation cleared, the next
  conversation's first model call: one row, worth the held context less what
  that call actually sent;
* the same after the nudge a resumed session gets;
* nothing when the person went on with the full context, when a compaction
  re-sent it for the summary, when a prompt may already have reached the
  model, when the next call was no smaller, and nothing for the context-size
  nudge, which fires on a prompt that goes to the model anyway;
* one context is credited once, however often the levers fire on it;
* a clear nothing preceded, another project's clear, a late clear and two
  clears at once hand nothing on;
* the published file with the new kind is what the platform accepts
  (tests/fake_platform.py holds its upload rules);
* the hooks fail open on damaged state.

All transcripts are synthetic: usage numbers and timestamps, no content.
"""
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import ROOT, StoreCase, load, run_hook  # noqa: E402
import entitled  # noqa: E402
entitled.install()
import cache_miss  # noqa: E402
import fake_platform  # noqa: E402
import features  # noqa: E402
import ledger  # noqa: E402
import measure  # noqa: E402
import savings_publish  # noqa: E402
import session  # noqa: E402

KIND = "cache_miss_prevented"
STALE_HOOK = load("hooks/stale-context.py")
NUDGE_HOOK = load("hooks/context-nudge.py")
PROMPT_HOOK = load("hooks/cache-reads.py")
START_HOOK = load("hooks/trim-session.py")
END_HOOK = load("hooks/session-summary.py")
OLD, NEW = "expired-session", "cleared-session"
HELD = 184000    # the expired conversation's context
FIRST = 18003    # what the next conversation's first request sent


def stamp(seconds_ago=0.0):
    when = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds_ago)
    return when.isoformat().replace("+00:00", "Z")


def turn(tokens, seconds_ago=0.0, mid="msg_1", output=500, **extra):
    """One assistant line whose context (prompt + output) is ``tokens``."""
    usage = {"input_tokens": 3, "cache_read_input_tokens": 11000, "cache_creation_input_tokens": tokens - 11003 - output,
             "output_tokens": output, "cache_creation": {"ephemeral_1h_input_tokens": 900, "ephemeral_5m_input_tokens": 0}}
    return dict({"type": "assistant", "timestamp": stamp(seconds_ago),
                 "message": {"id": mid, "role": "assistant", "content": [], "usage": usage}}, **extra)


def write(path, *rows):
    with open(path, "a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


class Case(StoreCase):
    def setUp(self):
        super().setUp()
        self.data = entitled.write(str(self.root / "plugin-data"))
        self.env = {"CLAUDE_PLUGIN_DATA": self.data, "XDG_STATE_HOME": str(self.root / "state"),
                    "HOME": str(self.root / "home"), "CLAUDE_CODE_ENTRYPOINT": "cli", "ORK_METER_SAVINGS_LINE": "off"}
        self.project = self.root / "projects" / "one"
        self.project.mkdir(parents=True)

    # --- the conversation ---------------------------------------------------

    def transcript(self, sid, project=None):
        return str((project or self.project) / (sid + ".jsonl"))

    def scratch_of(self, sid):
        return str(self.root / "scratch" / sid)

    def event(self, name, sid, **fields):
        body = {"hook_event_name": name, "session_id": sid, "scratchpad_dir": self.scratch_of(sid),
                "transcript_path": self.transcript(sid, fields.pop("project", None))}
        body.update(fields)
        return body

    def expired(self, sid=OLD, tokens=HELD, idle=90 * 60, project=None):
        """A conversation whose last reply is ``idle`` seconds old: past its hour of cache."""
        write(self.transcript(sid, project), {"type": "user", "message": {"role": "user", "content": "x"}},
              turn(tokens, idle))

    def submit(self, sid, text="go on", **fields):
        """One prompt, through the prompt hooks (hooks.json runs them side by
        side). Returns the stale-context guard's reply: a hold, or None."""
        body = self.event("UserPromptSubmit", sid, prompt=text, **fields)
        reply = run_hook(body, STALE_HOOK.handle, STALE_HOOK.EVENTS, env=self.env, feature=STALE_HOOK.FEATURE)
        self.assertEqual(run_hook(body, PROMPT_HOOK.handle, PROMPT_HOOK.EVENTS, env=self.env, raw=True), "")
        return reply

    def stop(self, sid, **fields):
        return run_hook(self.event("Stop", sid, stop_hook_active=False, **fields), PROMPT_HOOK.handle,
                        PROMPT_HOOK.EVENTS, env=self.env, raw=True)

    def start(self, sid, source, **fields):
        return run_hook(self.event("SessionStart", sid, source=source, **fields), START_HOOK.handle,
                        START_HOOK.EVENTS, env=self.env)

    def end(self, sid, reason="clear", **fields):
        return run_hook(self.event("SessionEnd", sid, reason=reason, **fields), END_HOOK.handle, END_HOOK.EVENTS,
                        env=self.env, raw=True)

    def clear(self, old=OLD, new=NEW, **fields):
        """/clear as Claude Code 2.1.332 sends it: the old session ends with
        reason ``clear``, a new session id starts with source ``clear``."""
        self.end(old, **fields)
        self.start(new, "clear", **fields)

    def first_call(self, sid=NEW, sent=FIRST, **fields):
        """The new conversation's first prompt and its model call."""
        self.submit(sid, **fields)
        project = fields.get("project")
        write(self.transcript(sid, project), {"type": "user", "message": {"role": "user", "content": "x"}},
              turn(sent + 40, mid="msg_new", output=40), turn(sent + 90, mid="msg_new", output=90),
              turn(sent + 4000, mid="msg_next", output=200))
        self.stop(sid, **fields)

    # --- what was recorded ----------------------------------------------------

    def rows(self, sid, kind=KIND):
        store = session.Store.for_scratchpad(self.scratch_of(sid))
        return [row for row in ledger.load(store) if row["kind"] == kind]

    def published(self, sid):
        target = Path(self.data, "savings", hashlib.sha256(sid.encode()).hexdigest() + ".json")
        return json.loads(target.read_text(encoding="utf-8")) if target.exists() else None


class Measured(Case):
    def test_held_prompt_then_clear_then_the_next_call_is_one_row_with_the_measured_difference(self):
        self.expired()
        held = self.submit(OLD)
        self.assertEqual(held["decision"], "block")
        self.assertEqual(len(self.rows(OLD, "stale_guard")), 1)
        self.clear()
        self.assertEqual(self.rows(NEW), [], "nothing is known before the next conversation's first call")
        self.submit(NEW)
        self.assertEqual(self.rows(NEW), [], "a prompt is not a model call")
        self.first_call()
        rows = self.rows(NEW)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["context_tokens"], row["next_context_tokens"], row["est_tokens_avoided"], row["lever"]),
                         (HELD, FIRST, HELD - FIRST, "stale_guard"))
        self.assertEqual((row["bytes_before"], row["bytes_after"], row["session_id"]), (0, 0, NEW))
        # Later turns of the new conversation add nothing.
        self.submit(NEW)
        self.stop(NEW)
        self.assertEqual(len(self.rows(NEW)), 1)
        self.assertEqual(self.rows(OLD), [])

    def test_resumed_session_nudged_then_cleared(self):
        self.expired(tokens=61000, idle=3 * 3600)   # under what the guard holds, over what the nudge speaks for
        reply = self.start(OLD, "resume", prompt_cache_likely_expired=True, context_tokens=61000,
                           estimated_cache_write_usd=0.49)
        self.assertIn("prompt cache has likely expired", reply["systemMessage"])
        self.assertEqual(len(self.rows(OLD, "cache_nudge")), 1)
        self.clear()
        self.first_call()
        row, = self.rows(NEW)
        self.assertEqual((row["context_tokens"], row["next_context_tokens"], row["est_tokens_avoided"], row["lever"]),
                         (61000, FIRST, 61000 - FIRST, "cache_nudge"))

    def test_first_call_written_after_the_stop_hooks_is_settled_when_the_session_ends(self):
        # Claude Code 2.1.280 can run the Stop hooks before the reply reaches
        # the transcript; a session that then ends asks no later prompt.
        self.expired()
        self.submit(OLD)
        self.clear()
        self.submit(NEW)
        self.stop(NEW)
        self.assertEqual(self.rows(NEW), [], "the call is not in the transcript yet")
        write(self.transcript(NEW), {"type": "user", "message": {"role": "user", "content": "x"}},
              turn(FIRST + 40, mid="msg_new", output=40), turn(FIRST + 90, mid="msg_new", output=90))
        self.end(NEW, reason="other")
        row, = self.rows(NEW)
        self.assertEqual((row["context_tokens"], row["next_context_tokens"], row["est_tokens_avoided"]),
                         (HELD, FIRST, HELD - FIRST))
        self.assertEqual(self.published(NEW)["kinds"][KIND],
                         {"count": 1, "bytes_avoided": 0, "est_tokens_avoided": HELD - FIRST},
                         "in the totals SessionEnd publishes")

    def test_the_smaller_of_the_two_measurements_of_the_expired_context_is_used(self):
        self.expired(tokens=61000, idle=3 * 3600)
        self.start(OLD, "resume", prompt_cache_likely_expired=True, context_tokens=75000)
        self.clear()
        self.first_call()
        self.assertEqual(self.rows(NEW)[0]["context_tokens"], 61000)


class NotCredited(Case):
    def test_held_prompt_resubmitted_with_the_full_context(self):
        self.expired()
        self.assertEqual(self.submit(OLD)["decision"], "block")
        self.assertIsNone(self.submit(OLD), "the resubmission goes through")
        write(self.transcript(OLD), turn(HELD + 900, mid="msg_2"))   # the whole context, re-sent
        self.stop(OLD)
        self.assertEqual(self.rows(OLD), [])
        self.assertEqual(len(self.rows(OLD, "stale_guard_continued")), 1)
        # Clearing afterwards saves nothing of that re-send.
        self.clear()
        self.first_call()
        self.assertEqual(self.rows(NEW), [])

    def test_held_prompt_then_compaction_re_sends_the_context_for_its_summary(self):
        self.expired()
        self.assertEqual(self.submit(OLD)["decision"], "block")
        write(self.transcript(OLD), {"type": "system", "subtype": "compact_boundary", "timestamp": stamp(),
                                     "compactMetadata": {"trigger": "manual", "preTokens": HELD, "postTokens": 17000}})
        self.start(OLD, "compact")
        self.stop(OLD)
        self.clear()
        self.first_call()
        self.assertEqual(self.rows(OLD) + self.rows(NEW), [])

    def test_nudged_session_whose_next_prompt_reached_the_model(self):
        self.expired(tokens=61000, idle=3 * 3600)
        self.start(OLD, "resume", prompt_cache_likely_expired=True, context_tokens=61000)
        self.assertIsNone(self.submit(OLD))
        write(self.transcript(OLD), turn(61900, mid="msg_2"))
        self.stop(OLD)
        self.clear()
        self.first_call()
        self.assertEqual(self.rows(NEW), [])

    def test_nudged_session_prompted_and_interrupted_before_any_reply_was_written(self):
        """The request left; nothing in the transcript says so. Not credited."""
        self.expired(tokens=61000, idle=3 * 3600)
        self.start(OLD, "resume", prompt_cache_likely_expired=True, context_tokens=61000)
        self.assertIsNone(self.submit(OLD))
        self.clear()
        self.first_call()
        self.assertEqual(self.rows(NEW), [])

    def test_held_session_whose_unattended_prompt_went_through(self):
        """A background task's notification is never held (nobody would
        resubmit it), so it may re-send the context the guard held."""
        self.expired()
        self.assertEqual(self.submit(OLD)["decision"], "block")
        self.assertIsNone(self.submit(OLD, text="<task-notification>done</task-notification>"))
        self.assertEqual(self.rows(OLD, "stale_guard_continued"), [], "the guard does not count it as a resubmission")
        self.clear()
        self.first_call()
        self.assertEqual(self.rows(NEW), [])

    def test_next_call_no_smaller_than_the_expired_context(self):
        self.expired()
        self.submit(OLD)
        self.clear()
        self.first_call(sent=HELD + 5000)
        self.assertEqual(self.rows(NEW), [])
        self.first_call(sent=FIRST)   # and it is not asked again
        self.assertEqual(self.rows(NEW), [])

    def test_context_size_nudge_is_never_credited(self):
        """It speaks on a prompt that goes to the model with the whole
        context, expired or not: a later clear prevents no re-send of it."""
        write(self.transcript(OLD), turn(130000, 30))
        body = self.event("UserPromptSubmit", OLD, prompt="go on")
        reply = run_hook(body, NUDGE_HOOK.handle, NUDGE_HOOK.EVENTS, env=self.env, feature=NUDGE_HOOK.FEATURE)
        self.assertIn("re-sends about 130,000 tokens", reply["systemMessage"])
        self.assertIsNone(self.submit(OLD))
        self.assertEqual(len(self.rows(OLD, "context_nudge")), 1)
        self.clear()
        self.first_call()
        self.assertEqual(self.rows(NEW), [])

    def test_clear_that_no_lever_preceded(self):
        write(self.transcript(OLD), turn(HELD, 30))
        self.assertIsNone(self.submit(OLD))
        self.clear()
        self.first_call()
        self.assertEqual(self.rows(NEW), [])

    def test_session_that_ends_without_a_clear(self):
        self.expired()
        self.submit(OLD)
        self.end(OLD, reason="prompt_input_exit")
        self.start(NEW, "clear")
        self.first_call()
        self.assertEqual(self.rows(NEW), [])


class Once(Case):
    def test_one_context_is_credited_once_however_often_the_levers_fire(self):
        self.expired()
        self.submit(OLD)
        self.clear()
        self.first_call()
        self.assertEqual(len(self.rows(NEW)), 1)
        # The cleared conversation is resumed (still expired: nudged again) and cleared again.
        self.start(OLD, "resume", prompt_cache_likely_expired=True, context_tokens=HELD)
        self.assertEqual(len(self.rows(OLD, "cache_nudge")), 1)
        self.clear(new="third-session")
        self.first_call("third-session")
        self.assertEqual(self.rows("third-session"), [])
        self.assertEqual(len(self.rows(NEW)), 1)

    def test_nudge_and_hold_on_the_same_context_are_one_row(self):
        self.expired()
        self.start(OLD, "resume", prompt_cache_likely_expired=True, context_tokens=HELD)
        self.assertEqual(self.submit(OLD)["decision"], "block")
        self.clear()
        self.first_call()
        row, = self.rows(NEW)
        self.assertEqual((row["lever"], row["est_tokens_avoided"]), ("stale_guard", HELD - FIRST))

    def test_parallel_hooks_settle_once(self):
        self.expired()
        self.submit(OLD)
        self.clear()
        write(self.transcript(NEW), turn(FIRST + 40, mid="msg_new", output=40))
        first = cache_miss.settle(self.env, self.event("Stop", NEW), time.monotonic() + 5)
        again = cache_miss.settle(self.env, self.event("Stop", NEW), time.monotonic() + 5)
        self.assertEqual(first, {"tokens": HELD, "sent": FIRST, "lever": "stale_guard"})
        self.assertIsNone(again)


class Handoff(Case):
    def test_another_projects_clear_takes_nothing(self):
        other = self.root / "projects" / "two"
        other.mkdir()
        self.expired()
        self.submit(OLD)
        self.end(OLD)
        self.start("elsewhere", "clear", project=other)
        self.first_call("elsewhere", project=other)
        self.assertEqual(self.rows("elsewhere"), [])
        self.start(NEW, "clear")   # its own project's clear still finds it
        self.first_call()
        self.assertEqual(len(self.rows(NEW)), 1)

    def test_start_long_after_the_clear_takes_nothing(self):
        self.expired()
        self.submit(OLD)
        self.end(OLD)
        path = cache_miss.handoff_path(self.env, self.transcript(OLD))
        doc = session.read_json(path)
        session.write_json(path, dict(doc, ts=doc["ts"] - cache_miss.HANDOFF_SECONDS - 1))
        self.start(NEW, "clear")
        self.first_call()
        self.assertEqual(self.rows(NEW), [])

    def test_two_clears_at_once_in_one_project_credit_neither(self):
        self.expired()
        self.expired("expired-two", tokens=150000)
        self.submit(OLD)
        self.submit("expired-two")
        self.end(OLD)
        self.end("expired-two")
        self.start(NEW, "clear")
        self.start("cleared-two", "clear")
        self.first_call()
        self.first_call("cleared-two")
        self.assertEqual(self.rows(NEW) + self.rows("cleared-two"), [])

    def test_clear_without_a_lever_drops_an_earlier_handoff(self):
        self.expired()
        self.submit(OLD)
        self.end(OLD)
        write(self.transcript("plain"), turn(30000, 5))
        self.end("plain")   # its clear is the one the next start belongs to
        self.start(NEW, "clear")
        self.first_call()
        self.assertEqual(self.rows(NEW), [])

    def test_state_holds_numbers_only_and_is_pruned_with_the_rest(self):
        self.expired()
        self.submit(OLD)
        self.end(OLD)
        handoff = session.read_json(cache_miss.handoff_path(self.env, self.transcript(OLD)))
        self.assertEqual(sorted(handoff), ["lever", "tokens", "ts", "v"])
        self.assertEqual((handoff["tokens"], handoff["lever"]), (HELD, "stale_guard"))
        self.start(NEW, "clear")
        state = session.read_json(features.session_state_path(self.env, cache_miss.STATE_DIR, NEW, create=False))
        self.assertEqual(sorted(state), ["pending", "session_id", "v"])
        self.assertEqual(sorted(state["pending"]), ["lever", "tokens", "ts"])
        self.assertLessEqual({cache_miss.STATE_DIR, cache_miss.HANDOFF_DIR}, set(START_HOOK.STATE_DIRS))
        self.assertEqual(cache_miss.CACHE_NUDGE_DIR, START_HOOK.NUDGE_DIR)


class Published(Case):
    def test_the_upload_with_the_new_kind_is_what_the_platform_accepts(self):
        self.expired()
        self.submit(OLD)
        self.clear()
        self.first_call()
        savings_publish.publish(self.env, session.Store.for_scratchpad(self.scratch_of(NEW)), NEW, "0.5.13", force=True)
        doc = self.published(NEW)
        self.assertEqual(set(doc), {"v", "plugin_version", "session_sha256", "day", "kinds"})
        self.assertEqual(doc["kinds"], {KIND: {"count": 1, "bytes_avoided": 0, "est_tokens_avoided": HELD - FIRST}})
        # The name and the members are the contract's: [a-z_]{1,32}, three totals.
        self.assertTrue(re.fullmatch(r"[a-z_]{1,32}", KIND) and savings_publish.KIND_NAME.match(KIND))
        # The runtime adds the plugin's name and the basis and posts the rest as it is.
        upload = {"plugin": "claude", "plugin_version": doc["plugin_version"], "session_sha256": doc["session_sha256"],
                  "day": doc["day"], "kinds": doc["kinds"], "estimate_basis": "4 bytes per token"}
        platform = fake_platform.FakePlatform()
        self.assertEqual(platform.record_savings("credential", json.dumps(upload))[:2], (200, {"recorded": True}))
        self.assertEqual(platform.record_savings("credential", json.dumps(upload))[:2], (200, {"recorded": False}))
        # The count-only kinds beside it stay as they were: honest counts, no tokens.
        old = savings_publish.document(ledger.load(session.Store.for_scratchpad(self.scratch_of(OLD))), OLD, "0.5.13")
        self.assertEqual(old["kinds"], {"stale_guard": {"count": 1, "bytes_avoided": 0, "est_tokens_avoided": 0}})

    def test_the_row_and_its_place_in_the_summary(self):
        row = ledger.cache_miss_prevented(HELD, FIRST, "stale_guard")
        self.assertEqual(row, {"tool": "SessionStart", "kind": KIND, "reducer_version": "2",
                               "policy_version": "recoverable-v1", "bytes_before": 0, "bytes_after": 0,
                               "est_tokens_before": 0, "est_tokens_after": 0, "est_tokens_avoided": HELD - FIRST,
                               "context_tokens": HELD, "next_context_tokens": FIRST, "lever": "stale_guard"})
        self.assertEqual(ledger.cache_miss_prevented(100, 400, "cache_nudge")["est_tokens_avoided"], 0)
        self.assertEqual(ledger.KINDS[KIND].counts, "measured")
        trim = ledger.trimmed("Bash", 20000, 4000)
        summary = ledger.summarise([ledger.stamp(r, "s") for r in (row, trim, ledger.stale_guard(HELD, 90))])
        self.assertEqual(summary["by_kind"][KIND], {"count": 1, "bytes_before": 0, "bytes_after": 0, "bytes_avoided": 0,
                                                    "est_tokens_avoided": HELD - FIRST, "counts_as": "event"})
        # The table's totals stay what was kept out of tool output; the measured event is beside them.
        self.assertEqual((summary["totals"]["interventions"], summary["totals"]["events"]), (1, 2))
        self.assertEqual(summary["totals"]["est_tokens_avoided"], trim["est_tokens_avoided"])


    def test_the_savings_report_shows_the_result_and_names_no_method(self):
        self.expired()
        self.submit(OLD)
        self.clear()
        self.first_call()
        argv = [sys.executable, "-I", "-B", str(ROOT / "scripts/savings.py"), "--scratchpad", self.scratch_of(NEW),
                "--no-measure"]
        text = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", check=True).stdout
        self.assertIn("Expired conversations cleared before being sent again: 1, %s tokens never re-sent "
                      "(measured from token usage, not estimated)." % "{:,}".format(HELD - FIRST), text)
        for kind in ledger.KINDS:   # the kinds are the method names (tests/results_only_regressions.py)
            if kind != "recovery":
                self.assertNotRegex(text, r"(?i)\b%s" % re.escape(kind).replace("_", "[ _-]"))
        report = json.loads(subprocess.run(argv + ["--json"], capture_output=True, text=True, encoding="utf-8",
                                           check=True).stdout)
        self.assertEqual(report["estimated"]["by_kind"][KIND]["est_tokens_avoided"], HELD - FIRST)
        self.assertEqual(report["estimated"]["totals"]["est_tokens_avoided"], 0)   # the estimate's total is tool output only
        # A session without one prints no such line.
        other = subprocess.run(argv[:5] + [self.scratch_of(OLD), "--no-measure"], capture_output=True, text=True,
                               encoding="utf-8", check=True).stdout
        self.assertNotIn("Expired conversations", other)


class FirstCall(Case):
    def test_first_turn_since_reads_what_the_first_request_sent(self):
        path = self.transcript("m")
        self.assertIsNone(measure.first_turn_since(path, 0))
        since = time.time() - 60
        write(path, turn(90000, 600, mid="msg_old"),                       # before: the earlier conversation
              turn(500, 30, mid="msg_side", isSidechain=True),              # a subagent's call
              {"type": "assistant", "timestamp": stamp(20), "message": {"id": "e", "model": "<synthetic>", "usage": {
                  "input_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0, "output_tokens": 0}}},
              turn(20040, 10, mid="msg_a", output=40), turn(20090, 9, mid="msg_a", output=90),
              turn(26000, 5, mid="msg_b"))
        found = measure.first_turn_since(path, since)
        self.assertEqual(found["prompt_tokens"], 20000)
        self.assertEqual(measure.first_turn_since(path, 0)["prompt_tokens"], 89500)
        self.assertIsNone(measure.first_turn_since(path, time.time() + 60))
        self.assertIsNone(measure.first_turn_since(path, since, deadline=time.monotonic() - 1))
        write(path + ".bad", dict(turn(20040, 1), message={"id": "x", "usage": {"input_tokens": "many"}}))
        self.assertIsNone(measure.first_turn_since(path + ".bad", 0))


class FailOpen(Case):
    def test_damaged_state_is_ignored_and_nothing_is_printed(self):
        self.expired()
        self.submit(OLD)
        for directory, name in ((cache_miss.STATE_DIR, OLD), (cache_miss.STATE_DIR, NEW),
                                (cache_miss.HANDOFF_DIR, cache_miss.project_key(self.transcript(OLD)))):
            Path(features.session_state_path(self.env, directory, name)).write_text("{not json", encoding="utf-8")
        self.assertEqual(self.end(OLD), "")
        self.start(NEW, "clear")
        Path(features.session_state_path(self.env, cache_miss.STATE_DIR, NEW)).write_text(
            json.dumps({"v": 1, "session_id": NEW, "pending": {"tokens": "lots", "lever": "x", "ts": None}}),
            encoding="utf-8")
        self.first_call()
        self.assertEqual(self.rows(NEW), [])
        for payload in ({}, {"session_id": 7}, {"session_id": NEW, "transcript_path": 9}):
            self.assertIsNone(cache_miss.on_clear(self.env, payload, time.time(), time.monotonic() + 1))
            self.assertFalse(cache_miss.on_start(self.env, payload, time.time()))
            self.assertIsNone(cache_miss.settle(self.env, payload, time.monotonic() + 1))
            cache_miss.on_prompt(self.env, payload, time.time())


if __name__ == "__main__":
    unittest.main()
