"""What the person sees: the systemMessage passes the emission boundary, and
the savings line at session start (hooks/lib/savings_line.py).

* ``native_text.clean_reply`` keeps a hook's ``systemMessage`` (Claude Code
  shows it to the person, never to the model) as plain, bounded text, and
  still drops everything Claude would read;
* on startup and resume, with savings on, trim-session shows what Ork Meter
  saved over the last 7 days from the files in ``$CLAUDE_PLUGIN_DATA/savings``
  and the dashboard of the first connected origin the administrator allows;
  nothing at 0, unentitled, not connected, unreadable, on clear or compact,
  with ``ORK_METER_SAVINGS_LINE=off``, or when none is allowed; and never a
  network call.

The system temp directories (``session._temp_bases``) and managed settings
are replaced, so no real session or setting is read.
"""
import datetime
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
import entitlement  # noqa: E402
import features  # noqa: E402
import hook  # noqa: E402
import native_text  # noqa: E402
import plus_policy_sign  # noqa: E402
import project_env  # noqa: E402
import savings_line  # noqa: E402
import session  # noqa: E402

trim_session = load("hooks/trim-session.py")
NOW = time.time()
TODAY = datetime.datetime.fromtimestamp(NOW, datetime.timezone.utc).date()
LINE = ("Ork Meter saved an estimated 536,000 tokens in 2 sessions over the last 7 days. "
        "Dashboard: https://plus-policy-test.invalid/")


def day(offset):
    return (TODAY - datetime.timedelta(days=offset)).isoformat()


class EmissionBoundary(unittest.TestCase):
    def test_a_python_hooks_system_message_reaches_stdout(self):
        # A scratchpad of its own: without one the store is the tempdir fallback, which outlives the test.
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        reply = run_hook({"hook_event_name": "SessionStart", "session_id": "boundary", "scratchpad_dir": scratch.name},
                         lambda ctx: hook.system_message("Ork Meter saved an estimated 12 tokens."),
                         events=("SessionStart",), started=time.monotonic())
        self.assertEqual(reply, {"systemMessage": "Ork Meter saved an estimated 12 tokens."})

    def test_the_message_is_plain_bounded_text(self):
        clean = native_text.person_text
        self.assertEqual(clean("\x1b[31mred\x1b[0m and \x1b]0;title\x07plain"), "red and plain")
        self.assertEqual(clean("a\tb\r\nc\x00d\x07e‮f​g\x85h"), "a b\ncdefgh")
        self.assertEqual(clean("  two\nlines  "), "two\nlines")
        long = clean("x" * 5000)
        self.assertEqual(len(long), native_text.SYSTEM_MESSAGE_MAX)
        self.assertTrue(long.endswith("…"))
        for value in (None, 7, ["a"], {"a": 1}, "", " \x1b[0m\x00 "):
            self.assertIsNone(clean(value), value)

    def test_nothing_else_new_passes(self):
        reply = {"systemMessage": "\x1b[1mhi\x1b[0m", "stopReason": "for Claude", "continue": False,
                 "reason": "a block's reason", "decision": "block", "other": "x",
                 "hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                        "permissionDecisionReason": "for Claude", "additionalContext": "for Claude"}}
        self.assertEqual(native_text.clean_reply({}, reply), {
            "systemMessage": "hi", "continue": False, "decision": "block",
            "hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny"}})
        self.assertIsNone(native_text.clean_reply({}, {"systemMessage": 5}))
        self.assertIsNone(native_text.clean_reply({}, {"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                                                              "additionalContext": "x"}}))


class SavingsLine(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = self.root / "data"
        plus_policy_sign.install(str(self.data))
        self.savings = self.data / "savings"
        self.savings.mkdir(mode=0o700)
        self.home = self.root / "home"
        (self.home / ".claude").mkdir(parents=True)
        self.project = self.root / "project"
        self.project.mkdir()
        self.env = {"CLAUDE_PLUGIN_DATA": str(self.data), "HOME": str(self.home),
                    "CLAUDE_CONFIG_DIR": str(self.home / ".claude"), "XDG_STATE_HOME": str(self.root / "state")}
        for patcher in (patch.object(session, "_temp_bases", return_value=[str(self.root / "tmp")]),
                        patch.object(project_env, "managed_files", return_value=[])):
            patcher.start()
            self.addCleanup(patcher.stop)
        project_env._cache.clear()
        # Two sessions this week, 536,000 tokens in all.
        self.publish("a" * 64, day(0), {"trim": 400000, "dedupe": 100000})
        self.publish("b" * 64, day(6), {"read_compact": 36000})

    def publish(self, key, when, tokens, name=None, mtime=None):
        kinds = {kind: {"count": 1, "bytes_avoided": 4 * value, "est_tokens_avoided": value}
                 for kind, value in tokens.items()}
        path = self.savings / (name or key + ".json")
        path.write_text(json.dumps({"v": 1, "plugin_version": "0.5.12", "session_sha256": key, "day": when,
                                    "kinds": kinds}))
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def line(self, env=None, now=NOW, deadline=None):
        live = features.gate(dict(self.env, **(env or {})))
        return savings_line.line(live, now, time.monotonic() + 5 if deadline is None else deadline, time.monotonic,
                                 {"cwd": str(self.project)})

    def start(self, source="startup", env=None):
        payload = {"hook_event_name": "SessionStart", "source": source, "session_id": "line-session",
                   "scratchpad_dir": str(self.root / "scratch"), "cwd": str(self.project)}
        return run_hook(payload, trim_session.handle, trim_session.EVENTS, env=dict(self.env, **(env or {})),
                        started=time.monotonic())

    def test_the_figure_and_dashboard_from_the_published_files(self):
        self.publish("c" * 64, day(7), {"trim": 999999}, mtime=NOW - 8 * 86400)   # before the window
        self.publish("d" * 64, day(8), {"trim": 999999})   # rewritten lately, but started before the window
        self.publish("e" * 64, day(1), {"trim": 0})   # saved nothing: not a session that saved
        self.publish("a" * 64, day(2), {"trim": 999999}, name="a" * 64 + "." + day(2) + ".json")   # cache re-reads
        (self.savings / ("f" * 64 + ".json")).write_text("{not json")
        self.publish("9" * 64, day(1), {"trim": -5})   # not one of ours
        (self.savings / "notes.txt").write_text("x")
        self.assertEqual(self.line(), LINE)
        self.assertEqual(savings_line.totals(self.env, NOW, time.monotonic() + 5, time.monotonic), (536000, 2))

    def test_startup_and_resume_show_it_clear_and_compact_do_not(self):
        self.assertEqual(self.start("startup"), {"systemMessage": LINE})
        self.assertEqual(self.start("resume"), {"systemMessage": LINE})
        for source in ("clear", "compact", "fork"):
            self.assertIsNone(self.start(source), source)

    def test_one_session(self):
        os.unlink(self.savings / ("b" * 64 + ".json"))
        self.assertEqual(self.line(), "Ork Meter saved an estimated 500,000 tokens in 1 session over the last 7 days. "
                                      "Dashboard: https://plus-policy-test.invalid/")

    def test_nothing_at_zero(self):
        for path in self.savings.iterdir():
            path.unlink()
        self.assertIsNone(self.line())
        self.publish("a" * 64, day(0), {"trim": 0})
        self.assertIsNone(self.line())
        self.assertIsNone(self.start())

    def test_nothing_without_a_savings_directory_or_data_directory(self):
        for path in self.savings.iterdir():
            path.unlink()
        self.savings.rmdir()
        self.assertIsNone(self.line())
        self.assertIsNone(savings_line.line(features.RuntimeEnvironment({}, (), entitlement.ENTITLED), NOW,
                                            time.monotonic() + 5, time.monotonic))

    def test_nothing_when_not_entitled_or_not_connected(self):
        plus_policy_sign.install(str(self.data), optimize=False, state="free", until=None)
        self.assertIsNone(self.line())
        self.assertEqual(self.start(), {"systemMessage": entitlement.MESSAGE}, "the Plus notice instead")
        for name in ("plus-policy.json", "connection.json", "entitlement.json"):
            os.unlink(self.data / name)
        self.assertIsNone(self.line())
        self.assertIsNone(self.start(), "not connected: the runtime's own line asks to connect")

    def test_nothing_when_unreadable(self):
        for path in self.savings.iterdir():
            path.unlink()
        self.savings.rmdir()
        self.savings.write_text("not a directory")
        self.assertIsNone(self.line())
        self.assertIsNone(self.start())

    def test_nothing_past_the_deadline(self):
        self.assertIsNone(self.line(deadline=time.monotonic() - 1))

    def test_the_switch_turns_it_off(self):
        for value in features.OFF_VALUES + ("OFF",):
            self.assertIsNone(self.line({features.SAVINGS_LINE_ENV: value}), value)
        self.assertIsNone(self.start(env={features.SAVINGS_LINE_ENV: "off"}))
        self.assertEqual(self.line({features.SAVINGS_LINE_ENV: "on"}), LINE)

    def test_savings_off_says_so_instead(self):
        self.assertEqual(self.start(env={"ORK_METER_MODE": "off"}),
                         {"systemMessage": "Ork Meter savings are off in this session (ORK_METER_MODE=off)."})
        self.assertIsNone(self.line({"ORK_METER_MODE": "off"}))

    def test_the_dashboard_is_the_first_connection_the_administrator_allows(self):
        second, third = "https://ome.example-customer.com", "https://orkmeter.com"
        line = LINE.replace(plus_policy_sign.ORIGIN, "%s")
        own = self.home / ".claude" / "settings.json"
        own.write_text(json.dumps({"env": {project_env.ORIGIN: second}}))
        self.assertEqual(self.line(), LINE, "the person's own setting stops no connection")
        rule = self.root / "managed-settings.json"
        with patch.object(project_env, "managed_files", lambda: [str(rule)]):
            def allow(value):
                rule.write_text(json.dumps({"env": {} if value is None else {project_env.ORIGIN: value}}))
                project_env._cache.clear()
                return self.line()
            self.assertEqual(allow(plus_policy_sign.ORIGIN), LINE)
            self.assertIsNone(allow(second), "nothing is sent: no dashboard")
            self.assertIsNone(allow(["not text"]), "a rule that can't be read: nothing is sent")
            keys = [entitlement.connection_key(origin) for origin in (second, third)]
            for key, origin in zip(keys, (second, third)):
                directory = self.data / "connections" / key
                directory.mkdir(parents=True, mode=0o700)
                (directory / "connection.json").write_text(json.dumps({"reference": key, "origin": origin}))
                (directory / "connection.json").chmod(0o600)
            (self.data / "connections" / "index.json").write_text(json.dumps({"v": 1, "keys": keys}))
            (self.data / "connections" / "index.json").chmod(0o600)
            self.assertEqual(allow(None), LINE)
            self.assertEqual(allow(third + "," + second), line % second)
            self.assertEqual(allow(third), line % third)
            self.assertIsNone(allow("https://another.example.com"))

    def test_no_network(self):
        def refuse(*_args, **_kwargs):
            raise AssertionError("the savings line made a network call")
        with patch.object(socket.socket, "connect", refuse), patch.object(socket, "create_connection", refuse), \
                patch.object(socket, "getaddrinfo", refuse):
            self.assertEqual(self.start(), {"systemMessage": LINE})

    def test_never_raises(self):
        with patch.object(savings_line, "totals", side_effect=RuntimeError("boom")):
            self.assertIsNone(self.line())


if __name__ == "__main__":
    unittest.main()
