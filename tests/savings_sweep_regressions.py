"""Every session's savings reach the runtime, whatever version recorded them.

Found on a real computer (2026-12-11): one long session, started under 0.5.10
and still open days after the 0.5.11 update, had recorded about 536,000
estimated tokens; 98,411 reached Ork Meter.

* A session opened before an update keeps running the hooks it started with,
  and 0.5.10's never publish. 0.5.11's one-time backfill published that
  session once and its ``savings-backfill`` marker stopped every later pass,
  so the rest stayed local. The sweep (hooks/lib/savings_publish.py) now runs
  at every SessionStart and, every few minutes, from ``hook.run`` in any
  session of the new version.
* The same session had two stores: its scratchpad
  (``<tmp>/claude-<uid>/s/<n>/scratchpad``, a path that does not name the
  session) and, from a payload without ``scratchpad_dir``, the tempdir
  fallback. A session's file is now the sum of its stores and never goes
  down; and a payload without ``scratchpad_dir`` finds the scratchpad store
  by its ``session.json`` instead of starting a second one.
* The person is asked once to reload (or restart) sessions still on an older version.

Each test fails on the code before this change. The sweep is bounded in time
and stores, never raises, and opens no connection.
"""
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import load, run_hook  # noqa: E402
import entitled  # noqa: E402
entitled.install()
import cache_reads  # noqa: E402
import features  # noqa: E402
import ledger  # noqa: E402
import savings_publish  # noqa: E402
import session  # noqa: E402

TRIM_SESSION = load("hooks/trim-session.py")


def lines(sid, count, first=0, ts="2026-12-07T21:18:08Z"):
    """``count`` trim lines of ``sid``, each its own tool call (a repeated
    call is counted once), 16,000 bytes and 4,000 estimated tokens each."""
    out = []
    for n in range(first, first + count):
        row = ledger.stamp(ledger.trimmed("Bash", 20000, 4000), sid, "%s-call-%d" % (sid, n))
        row["ts"] = ts
        out.append(row)
    return out


def recording(ctx):
    ctx.record(ledger.loop("Bash", 3, False))   # a count-only line is kept without a reply
    return None


def passing(ctx):
    return None


class Computer(unittest.TestCase):
    """A temporary directory as the computer's temp directory: Claude Code's
    scratchpads and the tempdir fallback live under it, and the real /tmp is
    never searched (live sessions keep real stores there)."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "tmp").mkdir()
        for target, name, value in ((session, "SYSTEM_TEMP_BASES", ()),
                                    (tempfile, "tempdir", str(self.root / "tmp"))):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.data = entitled.write(str(self.root / "plugin-data"))
        self.env = {"CLAUDE_PLUGIN_DATA": self.data, "CLAUDE_CODE_TMPDIR": str(self.root / "tmp")}
        self.process = 0

    def scratchpad_store(self, sid, by_name=False):
        """``sid``'s store in a Claude Code scratchpad: one per process at
        ``claude-<uid>/s/<n>/scratchpad`` (2.1.337), or ``<project>/<sid>/scratchpad``."""
        self.process += 1
        parent = ("project", sid) if by_name else ("s", str(800044741543 + self.process))
        scratchpad = Path(tempfile.gettempdir(), "claude-%d" % session._uid(), *parent, "scratchpad")
        store = session.Store.for_scratchpad(str(scratchpad))
        session.private_dir(str(scratchpad.parent))
        session.private_dir(str(scratchpad))
        session.private_dir(store.path)
        store.remember({"session_id": sid, "transcript_path": None})
        return store

    def fallback_store(self, sid):
        store = session.Store(os.path.join(session.Store.fallback_dir(sid), session.ORK_DIR))
        session.private_dir(os.path.dirname(os.path.dirname(store.path)))
        session.private_dir(os.path.dirname(store.path))
        session.private_dir(store.path)
        store.remember({"session_id": sid, "transcript_path": None})
        return store

    def pin(self, store, sid, version):
        session.write_json(store.policy_path, {"schema_version": 1, "session_id": sid, "plugin_version": version,
                                               "settings": {}, "policy_sha256": "0" * 64})

    def add(self, store, sid, count, first=0, ts="2026-12-07T21:18:08Z"):
        for row in lines(sid, count, first, ts):
            ledger.append(store, row)

    def published(self, sid, day=None):
        name = savings_publish.session_key(sid) + ("." + day if day else "") + ".json"
        target = Path(self.data, savings_publish.DIRECTORY, name)
        return json.loads(target.read_text(encoding="utf-8")) if target.exists() else None

    def trims(self, sid):
        doc = self.published(sid)
        return doc and doc["kinds"]["trim"]["count"]

    def start(self, sid, source="startup"):
        """A SessionStart of this version in session ``sid``, through hook.run."""
        event = {"hook_event_name": "SessionStart", "session_id": sid, "source": source,
                 "scratchpad_dir": str(self.scratchpad_store(sid).path[:-len(session.ORK_DIR) - 1]),
                 "transcript_path": None, "cwd": str(self.root)}
        return run_hook(event, TRIM_SESSION.handle, TRIM_SESSION.EVENTS, env=self.env)

    def tool(self, sid, handler=passing, **fields):
        event = {"hook_event_name": "PostToolUse", "session_id": sid, "tool_name": "Bash", "tool_use_id": "t-%f" % time.time(),
                 "tool_input": {"command": "true"}, "tool_response": {"stdout": "", "stderr": ""}, "cwd": str(self.root)}
        event.update(fields)
        return run_hook(event, handler, ("PostToolUse",), env=self.env)

    def age_sweep(self):
        """The last sweep, a little over its interval ago (none before 0.5.12)."""
        state = os.path.join(self.data, getattr(savings_publish, "SWEEP_STATE", "savings-sweep.json"))
        then = time.time() - getattr(savings_publish, "SWEEP_INTERVAL", 300) - 5
        if os.path.exists(state):
            os.utime(state, (then, then))


class OldVersionSessions(Computer):
    def test_a_session_that_grew_after_the_backfill_marker_is_published_by_a_new_session(self):
        old = "old-session-0510"
        store = self.scratchpad_store(old)
        self.pin(store, old, "0.5.10")
        self.add(store, old, 3)
        # What 0.5.11's first startup did: published the ledger once, then
        # marked the backfill done.
        savings_publish.publish(self.env, store, old, "0.5.11", force=True)
        Path(self.data, "savings-backfill").write_text('{"plugin_version": "0.5.11", "published": 1, "v": 1}\n')
        self.assertEqual(self.trims(old), 3)
        # The old session keeps recording with its 0.5.10 hooks, which never publish.
        self.add(store, old, 5, first=3, ts="2026-12-11T16:26:51Z")
        self.start("new-session-1")
        self.assertEqual(self.trims(old), 8)
        doc = self.published(old)
        self.assertEqual(doc["day"], "2026-12-07")   # the platform's row keeps its day
        self.assertEqual(doc["kinds"]["trim"]["est_tokens_avoided"], 8 * 4000)

    def test_a_hook_in_another_session_keeps_sweeping_every_few_minutes(self):
        old = "old-session-0510"
        store = self.scratchpad_store(old)
        self.pin(store, old, "0.5.10")
        self.add(store, old, 3)
        self.start("new-session-2")
        self.assertEqual(self.trims(old), 3)
        self.add(store, old, 4, first=3)
        self.tool("new-session-2")
        self.assertEqual(self.trims(old), 3, "throttled: the last sweep was just now")
        self.age_sweep()
        self.tool("new-session-2")
        self.assertEqual(self.trims(old), 7)
        # Its growth after that waits for the next interval, not for an update.
        self.add(store, old, 1, first=7)
        self.age_sweep()
        self.tool("new-session-2")
        self.assertEqual(self.trims(old), 8)

    def test_only_after_a_session_start_has_swept(self):
        """A data directory no SessionStart has swept is not swept from a tool hook."""
        old = "old-session"
        store = self.scratchpad_store(old)
        self.add(store, old, 2)
        self.tool("other")
        self.assertIsNone(self.published(old))
        self.assertFalse(os.path.exists(os.path.join(self.data, savings_publish.SWEEP_STATE)))

    def test_unchanged_stores_are_not_read_again(self):
        old = "old-session"
        store = self.scratchpad_store(old)
        self.add(store, old, 2)
        self.assertEqual(savings_publish.sweep(self.env, "0.5.12", time.monotonic() + 10)["published"], 1)
        scanned, scan = [], ledger.scan
        with patch.object(ledger, "scan", lambda store: scanned.append(store) or scan(store)):
            self.assertEqual(savings_publish.sweep(self.env, "0.5.12", time.monotonic() + 10)["published"], 0)
        self.assertEqual(scanned, [], "an unchanged store was read again")
        # A published file that went (pruned) is written again.
        Path(savings_publish.path(self.env, old)).unlink()
        self.assertEqual(savings_publish.sweep(self.env, "0.5.12", time.monotonic() + 10)["published"], 1)
        self.assertEqual(self.trims(old), 2)


class OneSessionManyStores(Computer):
    def test_a_session_with_two_stores_publishes_their_sum(self):
        sid = "split-session"
        scratch = self.scratchpad_store(sid)
        self.add(scratch, sid, 4)
        fallback = self.fallback_store(sid)
        self.add(fallback, sid, 2, first=4, ts="2026-12-11T16:26:51Z")
        # The hook path: the session's own publish from the store it now uses.
        self.assertTrue(savings_publish.publish(self.env, fallback, sid, "0.5.12", force=True))
        doc = self.published(sid)
        self.assertEqual(doc["kinds"]["trim"]["count"], 6)
        self.assertEqual(doc["kinds"]["trim"]["est_tokens_avoided"], 6 * 4000)
        self.assertEqual(doc["day"], "2026-12-07")   # the earliest line of either store
        # The sweep agrees.
        self.add(fallback, sid, 1, first=6)
        savings_publish.sweep(self.env, "0.5.12", time.monotonic() + 10)
        self.assertEqual(self.trims(sid), 7)

    def test_two_spellings_of_one_store_are_counted_once(self):
        sid = "one-store"
        store = self.scratchpad_store(sid)
        self.add(store, sid, 3)
        link = self.root / "alias"
        try:
            os.symlink(str(self.root / "tmp"), str(link))
        except (OSError, NotImplementedError):
            self.skipTest("no symbolic links here")
        alias = session.Store(str(link) + store.path[len(str(self.root / "tmp")):])
        self.assertTrue(savings_publish.publish(self.env, alias, sid, "0.5.12", force=True))
        self.assertEqual(self.trims(sid), 3)

    def test_a_published_figure_never_decreases(self):
        sid = "shrinking"
        gone = self.scratchpad_store(sid)
        self.add(gone, sid, 9)
        savings_publish.publish(self.env, gone, sid, "0.5.11", force=True)
        before = self.published(sid)
        # That store is deleted (a temp directory cleaned); a newer store has less.
        for name in os.listdir(gone.path):
            os.unlink(os.path.join(gone.path, name))
        os.rmdir(gone.path)
        newer = self.fallback_store(sid)
        self.add(newer, sid, 2, first=100, ts="2026-12-11T16:26:51Z")
        for publish in (lambda: savings_publish.publish(self.env, newer, sid, "0.5.12", force=True),
                        lambda: savings_publish.sweep(self.env, "0.5.12", time.monotonic() + 10)):
            publish()
            after = self.published(sid)
            self.assertEqual(after["day"], before["day"])
            for kind, totals in before["kinds"].items():
                for field, value in totals.items():
                    self.assertGreaterEqual(after["kinds"][kind][field], value, (kind, field))
        # Growth past what was published shows.
        self.add(newer, sid, 10, first=102)
        savings_publish.publish(self.env, newer, sid, "0.5.12", force=True)
        self.assertEqual(self.trims(sid), 12)

    def test_a_payload_without_scratchpad_dir_keeps_to_the_sessions_store(self):
        sid = "no-scratchpad-field"
        store = self.scratchpad_store(sid)
        self.add(store, sid, 1)
        self.assertEqual(session.Store.for_payload({"session_id": sid}).path, store.path)
        self.tool(sid, recording, tool_use_id="later")
        self.assertEqual(len(ledger.scan(store)["rows"]), 2)
        self.assertFalse(os.path.exists(session.Store.fallback_dir(sid)), "a second store was started")
        # The scratchpad of another session is not taken for it.
        self.assertNotEqual(session.Store.for_payload({"session_id": "someone-else"}).path, store.path)

    def test_cache_re_reads_of_every_store_are_summed(self):
        sid = "reads-in-two-stores"
        first, second = self.scratchpad_store(sid), self.fallback_store(sid)
        self.add(first, sid, 1)
        self.add(second, sid, 1, first=1)
        cache_reads._save(first, {"mark": 0, "days": {"2026-12-07": {"trim": 100}}})
        cache_reads._save(second, {"mark": 0, "days": {"2026-12-07": {"trim": 50}, "2026-12-08": {"trim": 7}}})
        with patch.object(savings_publish, "runtime_reads_cache_reads", lambda env, root=None: False):
            savings_publish.publish(self.env, second, sid, "0.5.12", force=True)
        self.assertNotIn(cache_reads.FIELD, json.dumps(self.published(sid)))   # an older runtime refuses it
        with patch.object(savings_publish, "runtime_reads_cache_reads", lambda env, root=None: True):
            savings_publish.publish(self.env, second, sid, "0.5.12", force=True)
        self.assertEqual(self.published(sid)["kinds"]["trim"][cache_reads.FIELD], 150)
        self.assertEqual(self.published(sid, "2026-12-08")["kinds"]["trim"],
                         {"count": 0, "bytes_avoided": 0, "est_tokens_avoided": 0, cache_reads.FIELD: 7})

    def test_old_version_stores_have_no_re_reads_and_are_still_published(self):
        old = "old-no-reads"
        store = self.scratchpad_store(old)
        self.pin(store, old, "0.5.10")
        self.add(store, old, 2)
        with patch.object(savings_publish, "runtime_reads_cache_reads", lambda env, root=None: True):
            savings_publish.sweep(self.env, "0.5.12", time.monotonic() + 10)
        doc = self.published(old)
        self.assertEqual(doc["kinds"], {"trim": {"count": 2, "bytes_avoided": 32000, "est_tokens_avoided": 8000}})


class Bounds(Computer):
    def stores(self, count):
        out = []
        for n in range(count):
            store = self.scratchpad_store("past-%03d" % n)
            self.add(store, "past-%03d" % n, 1)
            out.append(store)
        return out

    def test_bounded_in_time_and_stores(self):
        self.stores(5)
        result = savings_publish.sweep(self.env, "0.5.12", time.monotonic() - 1)
        self.assertEqual(result["published"], 0)
        self.assertEqual(self.files(), 0)
        with patch.object(savings_publish, "SWEEP_MAX_STORES", 2):
            self.assertEqual(savings_publish.sweep(self.env, "0.5.12", time.monotonic() + 10)["published"], 2)
        # What was not reached is done by the next sweep, and only that.
        self.assertEqual(savings_publish.sweep(self.env, "0.5.12", time.monotonic() + 10)["published"], 3)
        self.assertEqual(savings_publish.sweep(self.env, "0.5.12", time.monotonic() + 10)["published"], 0)

    def files(self):
        folder = os.path.join(self.data, savings_publish.DIRECTORY)
        return len(os.listdir(folder)) if os.path.isdir(folder) else 0

    def test_a_short_budget_is_kept(self):
        self.stores(150)
        started = time.monotonic()
        savings_publish.sweep(self.env, "0.5.12", started + 0.05)
        self.assertLess(time.monotonic() - started, 1.0)

    def test_what_a_sweep_did_not_reach_the_next_one_does(self):
        self.stores(30)
        clock = [time.monotonic()]

        def tick():   # every look at the clock costs 10 ms
            clock[0] += 0.01
            return clock[0]

        with patch.object(savings_publish.time, "monotonic", tick):
            savings_publish.sweep(self.env, "0.5.12", clock[0] + 0.15)
        self.assertGreater(self.files(), 0)
        self.assertLess(self.files(), 30)
        for _ in range(3):
            savings_publish.sweep(self.env, "0.5.12", time.monotonic() + 10)
        self.assertEqual(self.files(), 30)

    def test_never_raises(self):
        self.stores(2)
        for target, name in ((ledger, "scan"), (session.Store, "all"), (savings_publish, "_publish_session"),
                             (session, "write_json")):
            with patch.object(target, name, side_effect=RuntimeError("boom")):
                result = savings_publish.sweep(self.env, "0.5.12", time.monotonic() + 10)
                self.assertIsInstance(result, dict)
        for env in ({}, {"CLAUDE_PLUGIN_DATA": "relative"}):
            self.assertEqual(savings_publish.sweep(env, "0.5.12", time.monotonic() + 10)["published"], 0)
            self.assertIsNone(savings_publish.sweep_if_due(env, time.monotonic() + 10))
        # A damaged state file is a fresh start, not an error.
        Path(self.data, savings_publish.SWEEP_STATE).write_text("{not json", encoding="utf-8")
        self.assertIsInstance(savings_publish.sweep(self.env, "0.5.12", time.monotonic() + 10), dict)
        self.assertEqual([self.trims("past-000"), self.trims("past-001")], [1, 1])

    def test_one_sweep_at_a_time(self):
        self.stores(1)
        lock = os.path.join(self.data, savings_publish.SWEEP_LOCK)
        Path(lock).write_text("", encoding="utf-8")
        self.assertEqual(savings_publish.sweep(self.env, "0.5.12", time.monotonic() + 10)["published"], 0)
        os.unlink(lock)
        self.assertEqual(savings_publish.sweep(self.env, "0.5.12", time.monotonic() + 10)["published"], 1)

    def test_no_connection_is_opened(self):
        attempts = []

        def refuse(*args, **kwargs):
            attempts.append(args)
            raise OSError("no network in hooks")

        old = "offline"
        store = self.scratchpad_store(old)
        self.pin(store, old, "0.5.10")
        self.add(store, old, 2)
        with patch.object(socket.socket, "connect", refuse), patch.object(socket.socket, "connect_ex", refuse), \
                patch.object(socket, "create_connection", refuse), patch.object(socket, "getaddrinfo", refuse):
            self.start("new-session")
            self.add(store, old, 1, first=2)
            self.age_sweep()
            self.tool("new-session", recording)
        self.assertEqual(attempts, [])
        self.assertEqual(self.trims(old), 3)

    def test_the_state_file_names_no_path_and_no_session(self):
        sid = "private-session-name"
        self.add(self.scratchpad_store(sid), sid, 1)
        savings_publish.sweep(self.env, "0.5.12", time.monotonic() + 10)
        raw = Path(self.data, savings_publish.SWEEP_STATE).read_text(encoding="utf-8")
        for secret in (sid, str(self.root), "scratchpad"):
            self.assertNotIn(secret, raw)


class RestartNotice(Computer):
    """The sweep leaves ``pending <version>`` for hooks/session-start.sh,
    which says it once (tests/session-start.test.sh)."""

    def old_session(self, version="0.5.10"):
        old = "still-open"
        store = self.scratchpad_store(old)
        self.pin(store, old, version)
        self.add(store, old, 1)
        return store

    def notice(self):
        target = Path(self.data, savings_publish.UPDATE_NOTICE)
        return target.read_text(encoding="utf-8") if target.exists() else None

    def test_a_session_on_an_older_version_is_noted_once_per_version(self):
        self.old_session()
        version = features.plugin_version({})
        self.start("new-1")
        self.assertEqual(self.notice(), "pending %s\n" % version)
        # session-start.sh showed it; the old session goes on: not again.
        Path(self.data, savings_publish.UPDATE_NOTICE).write_text("shown %s\n" % version, encoding="utf-8")
        self.add(self.scratchpad_store("still-open"), "still-open", 1, first=5)
        self.start("new-2")
        self.assertEqual(self.notice(), "shown %s\n" % version)
        # Through hook.run's sweep as well, for a later version.
        savings_publish.sweep(self.env, "9.9.9", time.monotonic() + 10)
        self.assertEqual(self.notice(), "pending 9.9.9\n")

    def test_not_noted_when_nothing_older_is_running(self):
        self.old_session(version=features.plugin_version({}))
        self.start("new-1")
        self.assertIsNone(self.notice())

    def test_not_noted_for_a_session_that_stopped_recording(self):
        store = self.old_session()
        then = time.time() - savings_publish.OUTDATED_SECONDS - 60
        os.utime(store.ledger_path, (then, then))
        self.start("new-1")
        self.assertIsNone(self.notice())


if __name__ == "__main__":
    unittest.main()
