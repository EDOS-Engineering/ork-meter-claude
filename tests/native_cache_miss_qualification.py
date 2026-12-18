"""Installed-CLI qualification: an expired context cleared before it was re-sent.

``cache_miss_prevented`` (hooks/lib/cache_miss.py) rests on what Claude Code
does around ``/clear``, which no fixture can vouch for: the cleared session
ends (SessionEnd, reason ``clear``) before the session that replaces it
starts (SessionStart, source ``clear``, in the same transcript folder), and a
resumed session whose last reply is older than its cache lifetime is reported
with ``prompt_cache_likely_expired`` and its ``context_tokens``. The earlier
"accepted" events keyed on the session id, which ``/clear`` replaces
(2.1.332), so they could no longer fire.

Each case drives the real ``claude`` CLI against the localhost fixture in
tests/native_host.py: one turn whose reported context is large, the
transcript aged past the cache lifetime, the session resumed (the CLI itself
reports the expired cache, and the plugin's nudge is the only lever that
speaks), then either ``/clear`` and a new prompt, or the prompt alone. The
fixture reports the tokens of each request, so the row's figures are exact.
No paid requests.
"""
import datetime
import functools
import json
import os
from pathlib import Path
import sys
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
import host_retry  # noqa: E402
from native_host import Host, assert_hooks_fail_open, hook_names  # noqa: E402
from native_lifecycle_qualification import hook_replies, stream_turns  # noqa: E402
sys.path.insert(0, str(ROOT / "hooks/lib"))
import ledger  # noqa: E402

KIND = "cache_miss_prevented"
LARGE, SMALL = 120000, 17   # input tokens the fixture reports: the first turn, every later request
OVERHEAD = 3 + 4            # cache read + cache creation the fixture adds to every request
OUTPUT = 7                  # output tokens of every fixture reply
EXPIRED = LARGE + OVERHEAD + OUTPUT   # the first turn's context, as the transcript measures it


def age(transcript, hours=2):
    """Move every line of ``transcript`` back in time, past any cache lifetime."""
    rows = [json.loads(line) for line in transcript.read_text(encoding="utf-8").splitlines()]
    for row in rows:
        if isinstance(row.get("timestamp"), str):
            when = datetime.datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
            row["timestamp"] = (when - datetime.timedelta(hours=hours)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    transcript.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    then = transcript.stat().st_mtime - hours * 3600
    os.utime(transcript, (then, then))


@unittest.skipUnless(os.environ.get("RUN_NATIVE_CLAUDE_TESTS") == "1", "installed host + localhost opt-in")
@host_retry.retry_once
class NativeCacheMiss(unittest.TestCase):
    def resumed(self, host, prompts):
        """One turn with a large context, aged past its cache, then resumed
        with ``prompts``. Returns ``(original session id, stream)``."""
        host.usage = lambda number: LARGE if number == 1 else SMALL
        original = str(uuid.uuid4())
        env = host.env()
        host.run("Turn one.", "--session-id", original, env=env, persist=True)
        transcript, = Path(host.config).rglob(original + ".jsonl")
        age(transcript)
        host.command = functools.partial(host.command, "--resume", original)
        stream = stream_turns(self, host, prompts, env, persist=True)
        host.assert_no_external_traffic()
        assert_hooks_fail_open(self, stream)
        self.assertIn("SessionStart:resume", hook_names(stream))
        nudged = [reply["systemMessage"] for reply in hook_replies(stream, "SessionStart:resume")
                  if "prompt cache has likely expired" in reply.get("systemMessage", "")]
        self.assertEqual(len(nudged), 1, "the CLI reports the expired cache on resume, and the plugin says so once")
        self.assertIn("{:,} tokens".format(EXPIRED), nudged[0])
        return original, stream

    def rows(self, host, kind=None):
        return {sid: [row for row in ledger.load(store) if kind is None or row["kind"] == kind]
                for sid, store in host.stores().items()}

    def test_resumed_expired_session_cleared_then_the_next_call_is_one_measured_row(self):
        with Host(self, "ork-native-cache-miss-", "Read") as host:
            original, stream = self.resumed(host, ["/clear", "Say hello again."])
            self.assertIn("SessionStart:clear", hook_names(stream))
            self.assertEqual(len(host.requests), 2, "the expired context was never sent again")
            rows = self.rows(host, KIND)
            found = [row for session_rows in rows.values() for row in session_rows]
            self.assertEqual(len(found), 1, rows)
            row = found[0]
            sent = SMALL + OVERHEAD
            self.assertEqual((row["context_tokens"], row["next_context_tokens"], row["est_tokens_avoided"], row["lever"]),
                             (EXPIRED, sent, EXPIRED - sent, "cache_nudge"))
            self.assertEqual((row["bytes_before"], row["bytes_after"]), (0, 0))
            # The nudge itself stays a count on the session it was shown in.
            self.assertEqual([r["est_tokens_avoided"] for r in self.rows(host, "cache_nudge")[original]], [0])
            published = [json.loads(path.read_text(encoding="utf-8"))["kinds"]
                         for path in sorted(Path(host.plugin_data, "savings").glob("*.json"))]
            self.assertIn({KIND: {"count": 1, "bytes_avoided": 0, "est_tokens_avoided": EXPIRED - sent}}, published)

    def test_resumed_expired_session_that_goes_on_records_no_saving(self):
        with Host(self, "ork-native-cache-miss-", "Read") as host:
            original, _stream = self.resumed(host, ["Go on.", "/clear", "Say hello again."])
            self.assertEqual(len(host.requests), 3)
            rows = self.rows(host)
            self.assertEqual([row for session_rows in rows.values() for row in session_rows if row["kind"] == KIND], [])
            # What spoke on the way stays a count: nothing was saved.
            self.assertEqual({row["est_tokens_avoided"] for row in rows[original]}, {0})
            self.assertEqual([row["kind"] for row in rows[original] if row["kind"] == "cache_nudge"], ["cache_nudge"])


if __name__ == "__main__":
    unittest.main()
