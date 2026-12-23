"""The optimization state file (ork-meter #1003, plugin contract revision 9).

hooks/lib/features.py ``optimizations`` decides the state from the session's
effective environment and ``write_optimizations_file`` publishes it as
``optimizations-claude-code.json`` in the directory the ork-meter helper
reads (``reader_state_dir``, a copy of ``internal/pluginstate.DefaultPath``'s
rule). Covered here: each value, the path per platform, the file's shape,
permissions, atomic replacement and size bound, parallel sessions, the
hourly refresh, and that a failed write never changes what a hook does.
"""
import calendar
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import ROOT, clean_environ  # noqa: E402
import plus_policy_sign  # noqa: E402
import entitlement  # noqa: E402
import features  # noqa: E402
import session  # noqa: E402

STAMP = re.compile(r"\A\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\Z")
NO_REDUCING_LEVER = {"haiku_agents": True, "audit": True}


def policy(levers, tunables=None):
    return dict(plus_policy_sign.DEFAULT_POLICY, levers=levers, tunables=tunables or {})


class Case(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.env = {"XDG_STATE_HOME": str(self.root / "state"), "HOME": str(self.root / "home")}

    def entitle(self, **kw):
        """``self.env`` connected and entitled (unless ``kw`` says otherwise)."""
        data = plus_policy_sign.install(str(self.root / "data"), **kw)
        return dict(self.env, CLAUDE_PLUGIN_DATA=data)

    def state(self, env):
        return features.optimizations(features.gate(env))

    def written(self, env=None):
        return json.loads(Path(features.optimizations_path(env or self.env)).read_text(encoding="utf-8"))


class Value(Case):
    def test_not_connected_is_not_entitled(self):
        self.assertEqual(self.state(self.env), "not_entitled")

    def test_no_entitlement_is_not_entitled(self):
        self.assertEqual(self.state(self.entitle(optimize=False, state="free")), "not_entitled")

    def test_expired_entitlement_is_not_entitled(self):
        self.assertEqual(self.state(self.entitle(until="2026-01-01T00:00:00Z")), "not_entitled")

    def test_an_envelope_that_does_not_verify_is_not_entitled(self):
        env = self.entitle()
        envelope = Path(env["CLAUDE_PLUGIN_DATA"], "plus-policy.json")
        raw = bytearray(envelope.read_bytes())
        raw[-10] ^= 1
        envelope.write_bytes(bytes(raw))
        self.assertEqual(entitlement.status(env), entitlement.NOT_ENTITLED)
        self.assertEqual(self.state(env), "not_entitled")

    def test_not_entitled_comes_first_whatever_the_local_settings(self):
        env = dict(self.entitle(optimize=False, state="free"), ORK_METER_MODE="off")
        self.assertEqual(self.state(env), "not_entitled")

    def test_a_policy_with_no_reducing_lever_is_off_policy(self):
        self.assertEqual(self.state(self.entitle(policy=policy(NO_REDUCING_LEVER))), "off_policy")
        self.assertEqual(self.state(self.entitle(policy=policy({}))), "off_policy")

    def test_off_policy_comes_before_local_settings(self):
        env = dict(self.entitle(policy=policy({})), ORK_METER_MODE="off")
        self.assertEqual(self.state(env), "off_policy")

    def test_mode_off_or_shadow_is_off_local(self):
        for mode in ("off", "shadow", "nonsense"):   # an unknown mode fails open to off
            with self.subTest(mode=mode):
                self.assertEqual(self.state(dict(self.entitle(), ORK_METER_MODE=mode)), "off_local")

    def test_every_enabled_lever_opted_out_is_off_local(self):
        env = self.entitle(policy=policy({"trim": True, "dedupe": True, "haiku_agents": True}))
        self.assertEqual(self.state(env), "active")
        self.assertEqual(self.state(dict(env, ORK_METER_DEDUPE="off")), "active")
        self.assertEqual(self.state(dict(env, ORK_METER_TRIM="off")), "off_local")   # also turns dedupe off

    def test_a_lever_opted_out_that_the_policy_left_off_changes_nothing(self):
        env = self.entitle(policy=policy({"loop_guard": True}))
        self.assertEqual(self.state(dict(env, ORK_METER_TRIM="off")), "active")

    def test_levers_the_circuit_quarantined_are_off_local(self):
        gated = features.gate(self.entitle(policy=policy({"trim": True})))
        quarantined = features.RuntimeEnvironment(gated, ("trim",))
        self.assertEqual(features.optimizations(gated), "active")
        self.assertEqual(features.optimizations(quarantined), "off_local")

    def test_pass_through_after_a_broken_pin_is_off_local(self):
        gated = features.gate(self.entitle())
        self.assertEqual(features.optimizations(features.carried(features.pass_through_environment(gated), gated)),
                         "off_local")

    def test_mcp_record_handles_alone_never_make_it_active(self):
        # MCP optimizations are trim's record_handles switch, not a lever: the
        # state follows the levers.
        on = {"trim.record_handles": 1}
        self.assertEqual(self.state(self.entitle(policy=policy({}, on))), "off_policy")
        env = self.entitle(policy=policy({"trim": True}, on))
        self.assertEqual(self.state(dict(env, ORK_METER_TRIM="off", ORK_METER_RECORD_HANDLES="on")), "off_local")

    def test_default_policy_is_active(self):
        self.assertEqual(self.state(self.entitle()), "active")

    def test_an_ungated_environment_is_gated(self):
        self.assertEqual(features.optimizations(self.entitle()), "active")
        self.assertEqual(features.optimizations(self.env), "not_entitled")

    def test_unavailable_is_never_written(self):
        self.assertNotIn("unavailable", features.OPTIMIZATION_STATES)
        with self.assertRaises(ValueError):
            features.optimizations_payload("unavailable", self.env)


class ReaderPath(unittest.TestCase):
    """ork-meter internal/pluginstate.DefaultPath, per platform."""

    def path(self, env, windows):
        return features.reader_state_dir(env, windows=windows)

    def test_posix_and_macos(self):
        self.assertEqual(self.path({"XDG_STATE_HOME": "/x/state", "HOME": "/h"}, False), "/x/state/ork-meter")
        self.assertEqual(self.path({"XDG_STATE_HOME": "rel", "HOME": "/h"}, False), "/h/.local/state/ork-meter")
        self.assertEqual(self.path({"XDG_STATE_HOME": "", "HOME": "/h"}, False), "/h/.local/state/ork-meter")
        self.assertEqual(self.path({"HOME": "/Users/p"}, False), "/Users/p/.local/state/ork-meter")
        # Go's os.UserHomeDir fails without HOME; so does the reader.
        self.assertIsNone(self.path({"USERPROFILE": "/h"}, False))
        self.assertIsNone(self.path({"XDG_STATE_HOME": "rel"}, False))

    def test_windows(self):
        home = {"USERPROFILE": "C:\\Users\\p", "HOME": "/c/Users/other"}
        fallback = "C:\\Users\\p\\.local\\state\\ork-meter"
        self.assertEqual(self.path(home, True), fallback)   # USERPROFILE, never HOME
        self.assertEqual(self.path(dict(home, XDG_STATE_HOME="D:\\state"), True), "D:\\state\\ork-meter")
        self.assertEqual(self.path(dict(home, XDG_STATE_HOME="D:/state"), True), "D:/state\\ork-meter")
        self.assertEqual(self.path(dict(home, XDG_STATE_HOME="\\\\host\\share\\s"), True),
                         "\\\\host\\share\\s\\ork-meter")
        # Not absolute to Go's filepath.IsAbs on Windows: rooted, drive-relative, POSIX.
        for relative in ("\\state", "D:state", "/c/state", "state"):
            with self.subTest(xdg=relative):
                self.assertEqual(self.path(dict(home, XDG_STATE_HOME=relative), True), fallback)
        self.assertIsNone(self.path({"HOME": "C:\\Users\\p"}, True))

    def test_the_file_is_named_for_the_client(self):
        path = features.optimizations_path({"XDG_STATE_HOME": os.path.abspath("s")})
        self.assertEqual(os.path.basename(path), "optimizations-claude-code.json")
        self.assertEqual(os.path.dirname(path), os.path.join(os.path.abspath("s"), "ork-meter"))


class File(Case):
    def test_exact_compact_shape(self):
        features.write_optimizations_file(self.env)
        raw = Path(features.optimizations_path(self.env)).read_text(encoding="utf-8")
        self.assertNotIn(" ", raw)
        self.assertTrue(raw.endswith("}\n"))
        doc = json.loads(raw)
        self.assertEqual(set(doc), {"client", "optimizations", "plugin_version", "updated_at"})
        self.assertEqual(doc["client"], "claude-code")
        self.assertEqual(doc["optimizations"], "not_entitled")
        self.assertEqual(doc["plugin_version"], features.plugin_version(self.env))
        self.assertRegex(doc["updated_at"], STAMP)
        self.assertLessEqual(abs(time.time() - calendar.timegm(time.strptime(doc["updated_at"], "%Y-%m-%dT%H:%M:%SZ"))), 5)

    @unittest.skipIf(os.name == "nt", "POSIX modes")
    def test_owner_only(self):
        os.makedirs(self.root / "state" / "ork-meter", mode=0o755)
        os.chmod(self.root / "state" / "ork-meter", 0o755)
        path = Path(features.write_optimizations_file(self.env))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)

    def test_atomic_replacement(self):
        path = Path(features.write_optimizations_file(self.env))
        before = path.read_bytes()
        with patch.object(session, "_replace", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                features.write_optimizations_file(self.entitle())
        self.assertEqual(path.read_bytes(), before, "a failed write leaves the previous file whole")
        self.assertEqual([p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")], [])
        features.write_optimizations_file(self.entitle())
        self.assertEqual(self.written()["optimizations"], "active")

    def test_size_bound(self):
        root = self.root / "plugin"
        (root / ".claude-plugin").mkdir(parents=True)
        (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": "1." * 3000 + "0"}))
        with self.assertRaises(ValueError):
            features.write_optimizations_file(self.env, plugin_root=str(root))
        self.assertIsNone(features.publish_optimizations(self.env, plugin_root=str(root)))
        self.assertFalse(os.path.exists(features.optimizations_path(self.env)))
        self.assertLessEqual(len(features.optimizations_payload("not_entitled", self.env).encode()), 4096)

    def test_no_reader_path_writes_nothing(self):
        env = {"XDG_STATE_HOME": "", "HOME": "", "USERPROFILE": ""}
        self.assertIsNone(features.optimizations_path(env))
        self.assertIsNone(features.write_optimizations_file(env))


class Sessions(Case):
    def test_most_active_live_session_wins_and_ended_ones_drop_out(self):
        active = features.gate(self.entitle())
        local = features.gate(dict(self.entitle(), ORK_METER_MODE="off"))
        features.write_features_file(local, session_id="b")
        self.assertEqual(self.written()["optimizations"], "off_local")
        features.write_features_file(active, session_id="a")
        self.assertEqual(self.written()["optimizations"], "active")
        features.write_features_file(local, session_id="b")   # b writes last; a is still live
        self.assertEqual(self.written()["optimizations"], "active")
        features.write_features_file(active, session_id="a", ended=True)
        self.assertEqual(self.written()["optimizations"], "off_local")
        features.write_features_file(local, session_id="b", ended=True)   # none live: the writer's own
        self.assertEqual(self.written()["optimizations"], "off_local")

    def test_a_session_idle_past_live_seconds_drops_out(self):
        active = features.gate(self.entitle())
        features.write_features_file(active, session_id="a")
        old = time.time() - features.LIVE_SECONDS - 60
        mine = features._session_optimizations_path(self.env, "a")
        os.utime(mine, (old, old))
        features.write_features_file(features.gate(self.env), session_id="b")
        self.assertEqual(self.written()["optimizations"], "not_entitled")

    def test_refresh_publishes_a_changed_state_the_lever_list_does_not_show(self):
        # Not entitled and off_policy both list no lever: only the state differs.
        features.refresh_features_file(features.gate(self.env), "s")
        self.assertEqual(self.written()["optimizations"], "not_entitled")
        features.refresh_features_file(features.gate(self.entitle(policy=policy({}))), "s")
        self.assertEqual(self.written()["optimizations"], "off_policy")

    def test_refresh_corrects_a_global_state_less_active_than_the_session(self):
        env = features.gate(self.entitle())
        features.refresh_features_file(env, "s")
        Path(features.optimizations_path(self.env)).write_text(
            features.optimizations_payload("not_entitled", self.env), encoding="utf-8")
        features.refresh_features_file(env, "s")
        self.assertEqual(self.written()["optimizations"], "active")

    def test_refresh_skips_while_fresh_and_rewrites_hourly(self):
        env = features.gate(self.entitle())
        features.refresh_features_file(env, "s")
        with patch.object(features, "write_features_file") as write:
            features.refresh_features_file(env, "s")
        write.assert_not_called()
        path = features.optimizations_path(self.env)
        old = time.time() - 3601
        os.utime(path, (old, old))
        with patch.object(features, "write_features_file") as write:
            features.refresh_features_file(env, "s")
        write.assert_called_once()


class FailOpen(Case):
    def test_a_failed_state_write_leaves_the_lever_file_and_returns(self):
        with patch.object(features, "write_optimizations_file", side_effect=RuntimeError("boom")):
            path = features.write_features_file(self.env, session_id="s")
        self.assertTrue(os.path.exists(path))
        with patch.object(features, "optimizations", side_effect=TypeError("boom")):
            features.refresh_features_file(features.gate(self.env), "s")

    def run_hook(self, script, payload, env):
        return subprocess.run([sys.executable, "-I", "-B", str(ROOT / "hooks/lib/run.py"), str(ROOT / "hooks" / script)],
                              input=json.dumps(payload), capture_output=True, text=True, timeout=20,
                              env=dict(clean_environ(), **env))

    def test_session_start_and_end_publish_and_survive_a_failed_write(self):
        scratch = self.root / "scratch"
        scratch.mkdir()
        start = {"hook_event_name": "SessionStart", "source": "startup", "session_id": "hook-session",
                 "scratchpad_dir": str(scratch), "cwd": str(scratch)}
        env = dict(self.entitle(optimize=False, state="free"), ORK_METER_SAVINGS_LINE="off")
        first = self.run_hook("trim-session.py", start, env)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("Ork Meter Plus", first.stdout)
        self.assertEqual(self.written()["optimizations"], "not_entitled")
        # The file's place taken by a directory: every write of it fails.
        path = Path(features.optimizations_path(self.env))
        path.unlink()
        path.mkdir()
        second = self.run_hook("trim-session.py", start, env)
        self.assertEqual((second.returncode, second.stdout, second.stderr), (0, first.stdout, ""))
        path.rmdir()
        end = dict(start, hook_event_name="SessionEnd", reason="other")
        entitled = dict(self.entitle(), ORK_METER_SAVINGS_LINE="off")
        result = self.run_hook("session-summary.py", end, entitled)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(self.written()["optimizations"], "active")


if __name__ == "__main__":
    unittest.main()
