"""How many model calls a settled wait spared, and their size (hooks/lib/turn_sizing.py).

A settled wait used to be one ``turn_skipped`` call at the context of the
moment. It is now ``n`` calls at the session's own polling cadence, each
adding the median ``A`` tokens and generating the median ``O`` tokens of the
session's earlier real polls, and every later model call until the next
compaction re-reads the ``n*A`` tokens they would have added. All
transcripts here are synthetic.
"""
import json
import os
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import StoreCase, load  # noqa: E402
import entitled  # noqa: E402
entitled.install()
import ledger  # noqa: E402
import savings_publish  # noqa: E402
import turn_sizing  # noqa: E402

HOOK = load("hooks/polling-completion.py")
FIELD = "est_cache_read_tokens_avoided"
TASK = "/work/app/.claude/tasks/b1.output"


def stamp(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(seconds))


def call(mid, at, prompt, output, tools=(), sidechain=False, cwd="/work/app"):
    """One assistant transcript line: ``prompt`` split over the three prompt keys."""
    content = [{"type": "tool_use", "id": tid, "name": name, "input": tool_input} for tid, name, tool_input in tools]
    usage = {"input_tokens": 5, "cache_read_input_tokens": prompt - 105, "cache_creation_input_tokens": 100,
             "output_tokens": output}
    return json.dumps({"type": "assistant", "timestamp": stamp(at), "isSidechain": sidechain, "cwd": cwd,
                       "message": {"id": mid, "model": "a-model", "usage": usage, "content": content}})


def poll(tid, seconds=None):
    command = ("sleep %d; " % seconds if seconds else "") + "tail -5 " + TASK
    return (tid, "Bash", {"command": command})


T0 = 1797600000.0   # 2026-12-18 (UTC)


def session_lines():
    """Three real polls of one task 40 s apart (each adding 1,000 tokens, 200
    output), an unrelated call, then a poll the runtime held."""
    return [call("m1", T0, 50000, 300, [("t1", "Bash", {"command": "go build ./...", "run_in_background": True})]),
            call("m2", T0 + 10, 51000, 200, [poll("p1", 30)]),
            call("m3", T0 + 50, 52000, 200, [poll("p2", 30)]),
            call("m4", T0 + 90, 53000, 200, [poll("p3", 30)]),
            call("m5", T0 + 95, 54000, 900, [("e1", "Edit", {"file_path": "/work/app/x.go"})]),
            call("m6", T0 + 100, 55500, 150, [poll("held", 30)])]


class Count(unittest.TestCase):
    def test_turns_follow_the_sessions_cadence(self):
        past = {"gaps": [40.0, 40.0], "outputs": [200, 200, 200], "added": [1000, 1000, 1000]}
        # 200 s held past a 30 s sleep, polled every 40 s: ceil(170 / 40) = 5.
        self.assertEqual(turn_sizing.size("poll", 200, 30, past),
                         {"turns": 5, "added_tokens": 1000, "output_tokens": 200, "cadence_seconds": 40.0})

    def test_without_earlier_polls_the_sleep_plus_a_turn_is_the_cadence_and_nothing_is_sized(self):
        # ceil((200 - 30) / (30 + 10)) = 5, at A = O = 0: the line carries n*C only.
        self.assertEqual(turn_sizing.size("poll", 200, 30, None),
                         {"turns": 5, "added_tokens": 0, "output_tokens": 0, "cadence_seconds": 40.0})
        self.assertEqual(turn_sizing.size("poll", 200, 30, {"gaps": [], "outputs": [], "added": []})["turns"], 5)

    def test_never_more_than_the_polls_possible_and_never_fewer_than_one(self):
        fast = {"gaps": [1.0], "outputs": [], "added": []}
        # A 1 s cadence is raised to MIN_POLL_SECONDS, and with a 60 s sleep
        # at most ceil(240 / 60) = 4 polls fit in 300 s.
        self.assertEqual(turn_sizing.size("poll", 300, 60, fast)["turns"], 4)
        self.assertEqual(turn_sizing.size("poll", 31, 30, fast)["turns"], 1)
        self.assertEqual(turn_sizing.size("poll", 30, 30, fast)["turns"], 1)
        self.assertEqual(turn_sizing.size("poll", "x", 30, fast), turn_sizing.UNSIZED)

    def test_a_poll_with_no_sleep_and_no_measured_cadence_is_one_call(self):
        self.assertEqual(turn_sizing.size("poll", 200, None, None),
                         {"turns": 1, "added_tokens": 0, "output_tokens": 0, "cadence_seconds": None})
        self.assertEqual(turn_sizing.size("poll", 200, None, {"gaps": [40.0], "outputs": [], "added": []})["turns"], 5)

    def test_a_launch_collected_inline_is_one_call(self):
        past = {"gaps": [40.0], "outputs": [200], "added": [1000]}
        self.assertEqual(turn_sizing.size("launch", 250, None, past)["turns"], 1)

    def test_the_cache_reads_of_the_spared_calls(self):
        self.assertEqual(turn_sizing.cache_reads(5, 50000, 1000), 5 * 50000 + 1000 * 5 * 4 // 2)
        self.assertEqual(turn_sizing.cache_reads(1, 50000, 1000), 50000)
        self.assertEqual(turn_sizing.cache_reads(3, None, None), 0)


class History(StoreCase):
    def write(self, lines, name="session.jsonl"):
        path = self.root / name
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return str(path)

    def test_real_polls_give_cadence_output_and_added_tokens(self):
        path = self.write(session_lines())
        past = turn_sizing.history(path, absorbed=lambda tid: tid == "held")
        self.assertEqual(past["gaps"], [40.0, 40.0])
        self.assertEqual(past["outputs"], [200, 200, 200])
        self.assertEqual(past["added"], [1000, 1000, 1000])
        # The held poll is no cadence of the model's; with it counted the median moves.
        self.assertEqual(turn_sizing.history(path)["outputs"], [200, 200, 200, 150])

    def test_a_compaction_is_never_inside_a_delta(self):
        lines = session_lines()[:3] + [json.dumps({"type": "system", "subtype": "compact_boundary"})] + \
            [call("m4", T0 + 90, 9000, 200, [poll("p3", 30)])]
        past = turn_sizing.history(self.write(lines))
        self.assertEqual(past["added"], [1000])

    def test_subagent_calls_are_read_only_for_a_subagent(self):
        lines = [call("s%d" % i, T0 + 40 * i, 20000 + 500 * i, 80, [poll("sp%d" % i)], sidechain=True) for i in range(3)]
        path = self.write(lines)
        self.assertEqual(turn_sizing.history(path)["outputs"], [])
        self.assertEqual(turn_sizing.history(path, sidechain=True)["added"], [500, 500])

    def test_message_text_and_other_tools_are_not_polls(self):
        lines = [call("a%d" % i, T0 + 40 * i, 1000 * (i + 1), 10,
                      [("x%d" % i, "Bash", {"command": "git status"}), ("y%d" % i, "Read", {"file_path": "/work/app/README.md"})])
                 for i in range(4)]
        self.assertEqual(turn_sizing.history(self.write(lines)), {"gaps": [], "outputs": [], "added": []})
        self.assertIsNone(turn_sizing.history(str(self.root / "missing.jsonl")))


class Hook(StoreCase):
    class Ctx:
        def __init__(self, store, transcript):
            self._store = store
            self.payload = {"transcript_path": transcript, "session_id": "s", "tool_use_id": "held"}

        def store(self):
            return self._store

        def remaining(self):
            return 2.0

    def test_the_hook_sizes_from_this_sessions_polls_and_skips_its_held_ones(self):
        path = self.root / "session.jsonl"
        path.write_text("\n".join(session_lines()) + "\n", encoding="utf-8")
        ctx = self.Ctx(self.store, str(path))
        root = Path(self.store.path) / "polling" / HOOK.polling_runtime.identity(str(path))
        root.mkdir(parents=True)
        (root / ("wait-" + HOOK.polling_runtime.identity("held") + ".json")).write_text("{}")
        sizing = HOOK.size(ctx, "poll", 200, 30)
        self.assertEqual(sizing, {"turns": 5, "added_tokens": 1000, "output_tokens": 200, "cadence_seconds": 40.0})
        row = ledger.turn_skipped("Bash", "poll", 200, 55500, 30, sizing)
        self.assertEqual((row["turns"], row["est_tokens_avoided"], row["est_output_tokens_avoided"], row[FIELD]),
                         (5, 5000, 1000, 5 * 55500 + 1000 * 10))
        self.assertEqual(ledger.summarise([ledger.stamp(row, "s", "c")])["by_kind"]["turn_skipped"]["count"], 5)

    def test_out_of_time_it_still_counts_at_the_default_cadence(self):
        ctx = self.Ctx(self.store, str(self.root / "session.jsonl"))
        ctx.remaining = lambda: 0.5
        self.assertEqual(HOOK.size(ctx, "poll", 200, 30)["turns"], 5)


class LaterCalls(StoreCase):
    def test_later_calls_until_compaction_reread_what_the_spared_calls_added(self):
        path = self.root / "session.jsonl"
        path.write_text("\n".join(session_lines()) + "\n", encoding="utf-8")
        turn_sizing.remember(self.store, "call-sha", str(path), False, 5, 1000)
        self.assertEqual(turn_sizing.later_reads([self.store], time.monotonic() + 5), {})
        day = time.strftime("%Y-%m-%d", time.gmtime(T0 + 200))
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(call("n1", T0 + 200, 60000, 100) + "\n" + call("n1", T0 + 200, 60000, 120) + "\n")
            fh.write(call("n2", T0 + 230, 61000, 100) + "\n")
        self.assertEqual(turn_sizing.later_reads([self.store], time.monotonic() + 5), {day: {"turn_skipped": 2 * 5000}})
        # It only grows, and a compaction ends it.
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(call("n3", T0 + 260, 62000, 100) + "\n")
            fh.write(json.dumps({"type": "system", "subtype": "compact_boundary"}) + "\n")
            fh.write(call("n4", T0 + 300, 9000, 100) + "\n")
        self.assertEqual(turn_sizing.later_reads([self.store], time.monotonic() + 5), {day: {"turn_skipped": 3 * 5000}})
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(call("n5", T0 + 330, 9500, 100) + "\n")
        self.assertEqual(turn_sizing.later_reads([self.store], time.monotonic() + 5), {day: {"turn_skipped": 3 * 5000}})

    def test_nothing_is_kept_for_an_unsized_line(self):
        path = self.root / "session.jsonl"
        path.write_text(call("m1", T0, 1000, 10) + "\n", encoding="utf-8")
        turn_sizing.remember(self.store, "c", str(path), False, 3, 0)
        self.assertFalse((Path(self.store.path) / turn_sizing.SIDECAR).exists())

    def test_publish_carries_the_later_calls_and_holds_back_output_tokens_until_the_runtime_reads_them(self):
        path = self.root / "session.jsonl"
        path.write_text("\n".join(session_lines()) + "\n", encoding="utf-8")
        env = {"CLAUDE_PLUGIN_DATA": str(self.root / "data")}
        row = ledger.stamp(ledger.turn_skipped("Bash", "poll", 200, 55500, 30,
                                               {"turns": 5, "added_tokens": 1000, "output_tokens": 200,
                                                "cadence_seconds": 40.0}), "s", "held")
        row["ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(T0 + 100))
        import session
        session.private_dir(self.store.path)
        ledger.append(self.store, row)
        turn_sizing.remember(self.store, ledger.sha256_hex("held"), str(path), False, 5, 1000)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(call("n1", T0 + 200, 60000, 100) + "\n")
        key = savings_publish.session_key("s")
        target = Path(env["CLAUDE_PLUGIN_DATA"]) / "savings" / (key + ".json")
        with patch.object(savings_publish, "runtime_reads_cache_reads", return_value=True), \
                patch.object(savings_publish, "runtime_reads_output_tokens", return_value=False):
            self.assertTrue(savings_publish._publish_session(env, key, [self.store], "0.5.15"))
        kinds = json.loads(target.read_text())["kinds"]
        self.assertEqual(kinds["turn_skipped"], {"count": 5, "bytes_avoided": 0, "est_tokens_avoided": 5000,
                                                 FIELD: 5 * 55500 + 1000 * 10 + 5000})
        with patch.object(savings_publish, "runtime_reads_cache_reads", return_value=True), \
                patch.object(savings_publish, "runtime_reads_output_tokens", return_value=True):
            savings_publish._publish_session(env, key, [self.store], "0.5.15")
        self.assertEqual(json.loads(target.read_text())["kinds"]["turn_skipped"]["est_output_tokens_avoided"], 1000)

    def test_the_bundled_runtime_reads_output_tokens_when_it_declares_them(self):
        # main ships the last release's runtime and a release PR its own, so
        # the answer follows the bundled binary: true exactly when it carries
        # the field's JSON tag (0.5.15's does, 0.5.14's does not).
        env = {"CLAUDE_PLUGIN_DATA": str(self.root / "data")}
        os.makedirs(env["CLAUDE_PLUGIN_DATA"])
        package = savings_publish.runtime_package(env)
        declared = False
        if package is not None:
            with open(package[0], "rb") as fh:
                declared = savings_publish.OUTPUT_FIELD_TAG_PREFIX in fh.read()
        self.assertEqual(savings_publish.runtime_reads_output_tokens(env), declared)


if __name__ == "__main__":
    unittest.main()
