"""The savings ledger reaches Ork Meter (#411).

No release up to 0.5.10 uploaded the session savings ledger: the hooks wrote
it locally and nothing sent it, so Ork Meter and Ork Meter Enterprise showed
no savings. The hooks still send nothing themselves; they publish each
session's cumulative per-kind totals to ``$CLAUDE_PLUGIN_DATA/savings/`` and
the runtime uploads them (hooks/lib/savings_publish.py). This file checks:

* the published file is exactly the contract's members, carries no content,
  path, tool name or session id, and its figures equal the local savings
  table's (``ledger.summarise``);
* its totals only grow as the ledger grows and its day is the session's first
  ledger day, so the platform's replace-as-it-grows rule holds;
* a hook that records a saving publishes at most once a minute, SessionEnd
  always does, and both through the real hook path;
* the first session of this version publishes the past sessions still on disk
  (backfill), once, within its time bound;
* old files are pruned.
"""
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import StoreCase, load, payload, run_hook  # noqa: E402
import entitled  # noqa: E402
entitled.install()
import hashlib  # noqa: E402
import ledger  # noqa: E402
import savings_publish  # noqa: E402
import session  # noqa: E402

MEMBERS = {"v", "plugin_version", "session_sha256", "day", "kinds"}
TOTALS = {"count", "bytes_avoided", "est_tokens_avoided"}
CANARY = "PRIVATE_CANARY_7f3a"


def rows_for(session_id, ts="2026-11-29T23:59:58Z"):
    rows = [ledger.stamp(ledger.trimmed("Bash", 20000, 4000), session_id, "call-1"),
            ledger.stamp(ledger.deduped(9000, 300, ledger.sha256_hex("/Users/" + CANARY + "/x.py")), session_id, "call-2"),
            ledger.stamp(ledger.loop("Bash", 3, False), session_id, "call-3")]
    rows[0]["ts"] = ts
    return rows


class Document(unittest.TestCase):
    def test_exact_members_and_figures_of_the_local_table(self):
        rows = rows_for(CANARY + "-session")
        doc = savings_publish.document(rows, CANARY + "-session", "0.5.11")
        self.assertEqual(set(doc), MEMBERS)
        self.assertEqual(doc["session_sha256"], hashlib.sha256((CANARY + "-session").encode()).hexdigest())
        self.assertEqual(doc["day"], "2026-11-29")   # the first line's UTC day
        self.assertEqual(set(doc["kinds"]), {"trim", "dedupe", "loop_warning"})
        table = ledger.summarise(rows)["by_kind"]
        for kind, totals in doc["kinds"].items():
            self.assertEqual(set(totals), TOTALS)
            self.assertEqual(totals["count"], table[kind]["count"])
            self.assertEqual(totals["bytes_avoided"], table[kind]["bytes_avoided"])
            self.assertEqual(totals["est_tokens_avoided"], table[kind]["est_tokens_avoided"])
        self.assertEqual(doc["kinds"]["trim"], {"count": 1, "bytes_avoided": 16000, "est_tokens_avoided": 4000})
        self.assertNotIn(CANARY, json.dumps(doc))
        self.assertNotIn("Bash", json.dumps(doc))

    def test_totals_only_grow_and_the_day_stays(self):
        rows = rows_for("s")
        before = savings_publish.document(rows, "s", "0.5.11")
        later = rows + [ledger.stamp(ledger.trimmed("Grep", 50000, 2000), "s", "call-9"),
                        ledger.stamp(ledger.trimmed("Bash", 20000, 4000), "s", "call-1")]   # a duplicate line
        after = savings_publish.document(later, "s", "0.5.11")
        self.assertEqual(after["day"], before["day"])
        for kind, was in before["kinds"].items():
            for key in TOTALS:
                self.assertGreaterEqual(after["kinds"][kind][key], was[key])
        self.assertEqual(after["kinds"]["trim"]["count"], 2)   # the duplicate call is counted once

    def test_nothing_to_publish(self):
        self.assertIsNone(savings_publish.document([], "s", "0.5.11"))
        self.assertIsNone(savings_publish.document(rows_for("s"), "", "0.5.11"))
        unstamped = [dict(r, ts="yesterday") for r in rows_for("s")]
        self.assertIsNone(savings_publish.document(unstamped, "s", "0.5.11"))


class Publish(StoreCase):
    def setUp(self):
        super().setUp()
        self.data = tempfile.mkdtemp(dir=self.root)
        self.env = {"CLAUDE_PLUGIN_DATA": self.data}
        session.private_dir(self.store.path)
        for row in rows_for("sess"):
            ledger.append(self.store, row)

    def published(self, sid="sess"):
        path = savings_publish.path(self.env, sid)
        return path, json.loads(Path(path).read_text(encoding="utf-8"))

    def test_throttled_unless_forced(self):
        self.assertTrue(savings_publish.publish(self.env, self.store, "sess", "0.5.11"))
        path, doc = self.published()
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        ledger.append(self.store, ledger.stamp(ledger.trimmed("Grep", 50000, 2000), "sess", "call-9"))
        self.assertFalse(savings_publish.publish(self.env, self.store, "sess", "0.5.11"))
        self.assertEqual(self.published()[1], doc)
        self.assertTrue(savings_publish.publish(self.env, self.store, "sess", "0.5.11", now=time.time() + 61))
        self.assertEqual(self.published()[1]["kinds"]["trim"]["count"], 2)
        ledger.append(self.store, ledger.stamp(ledger.trimmed("Grep", 50000, 2000), "sess", "call-10"))
        self.assertTrue(savings_publish.publish(self.env, self.store, "sess", "0.5.11", force=True))
        self.assertEqual(self.published()[1]["kinds"]["trim"]["count"], 3)
        # An unchanged ledger is not rewritten, even forced.
        self.assertFalse(savings_publish.publish(self.env, self.store, "sess", "0.5.11", force=True))

    def test_no_data_directory_no_file(self):
        self.assertFalse(savings_publish.publish({}, self.store, "sess", "0.5.11", force=True))
        self.assertFalse(savings_publish.publish({"CLAUDE_PLUGIN_DATA": "relative"}, self.store, "sess", "0.5.11", force=True))

    def test_backfill_once_and_bounded(self):
        stores = []
        for n in range(3):
            store = session.Store.for_scratchpad(str(self.root / ("past%d" % n)))
            session.private_dir(store.path)
            for row in rows_for("past-%d" % n):
                ledger.append(store, row)
            stores.append(store)
        # Out of time: nothing is marked done, so the next session continues.
        self.assertEqual(savings_publish.backfill(self.env, "0.5.11", time.monotonic() - 1, stores), 0)
        self.assertFalse(os.path.exists(os.path.join(self.data, savings_publish.BACKFILL_MARKER)))
        self.assertEqual(savings_publish.backfill(self.env, "0.5.11", time.monotonic() + 10, stores), 3)
        for n in range(3):
            self.assertEqual(self.published("past-%d" % n)[1]["day"], "2026-11-29")
        self.assertTrue(os.path.exists(os.path.join(self.data, savings_publish.BACKFILL_MARKER)))
        # Once only.
        Path(savings_publish.path(self.env, "past-0")).unlink()
        self.assertEqual(savings_publish.backfill(self.env, "0.5.11", time.monotonic() + 10, stores), 0)
        self.assertFalse(os.path.exists(savings_publish.path(self.env, "past-0")))

    def test_prune(self):
        savings_publish.publish(self.env, self.store, "sess", "0.5.11", force=True)
        path = savings_publish.path(self.env, "sess")
        stray = os.path.join(os.path.dirname(path), "notes.txt")
        Path(stray).write_text("x", encoding="utf-8")
        savings_publish.prune(self.env, time.time() + savings_publish.PRUNE_SECONDS - 60)
        self.assertTrue(os.path.exists(path))
        savings_publish.prune(self.env, time.time() + savings_publish.PRUNE_SECONDS + 60)
        self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.exists(stray))   # only names it gives


class ThroughTheHooks(unittest.TestCase):
    """The real hook path: hook.run publishes after committing a ledger line,
    at most once a minute; SessionEnd (hooks/session-summary.py) publishes the
    final totals. The recording handler stands in for any lever's hook."""

    def test_record_then_session_end(self):
        summary = load("hooks/session-summary.py")

        def handler(ctx):
            ctx.record(ledger.loop("Bash", 3, False))   # a count-only line is committed without a reply
            return None

        with tempfile.TemporaryDirectory() as directory:
            scratch = Path(directory) / "scratch"
            sid = "hook-" + CANARY
            # Its own entitled data directory: when every regressions file runs
            # in one process (the Windows unit job), another file's import has
            # pointed CLAUDE_PLUGIN_DATA elsewhere by now.
            data = entitled.write(os.path.join(directory, "plugin-data"))
            env = {"CLAUDE_PLUGIN_DATA": data}
            event = payload(scratch, "Bash", {"command": "cat big.log"}, None,
                            hook_event_name="PostToolUseFailure", session_id=sid, tool_use_id="call", cwd=directory)
            run_hook(event, handler, ("PostToolUseFailure",), env=env)
            path = savings_publish.path(env, sid)
            first = json.loads(Path(path).read_text(encoding="utf-8"))
            self.assertEqual(set(first), MEMBERS)
            self.assertEqual(first["kinds"], {"loop_warning": {"count": 1, "bytes_avoided": 0, "est_tokens_avoided": 0}})
            raw = Path(path).read_text(encoding="utf-8")
            for secret in (CANARY, "big.log", "Bash", directory):
                self.assertNotIn(secret, raw)
            # A second line within the minute is in the ledger, not yet in the file.
            event["tool_use_id"] = "call-2"
            run_hook(event, handler, ("PostToolUseFailure",), env=env)
            self.assertEqual(json.loads(Path(path).read_text(encoding="utf-8"))["kinds"]["loop_warning"]["count"], 1)
            end = {"hook_event_name": "SessionEnd", "session_id": sid, "scratchpad_dir": str(scratch), "reason": "other",
                   "transcript_path": str(Path(directory) / "missing.jsonl")}
            run_hook(end, summary.handle, summary.EVENTS, env=env)
            self.assertEqual(json.loads(Path(path).read_text(encoding="utf-8"))["kinds"]["loop_warning"]["count"], 2)


if __name__ == "__main__":
    unittest.main()
