"""An upgrade from the published 0.5.12, with real runtimes and real hooks.

A computer is set up with the plugin as it was released (commit
``PUBLISHED``, its own runtime/ binary): paired through the real setup page,
with settings the person changed. This checkout then takes its place, on the
same plugin data, as a plugin update does. Two servers answer on
orkmeter.com and ork-meter.edos.io (tests/fake_platform.py, behind its
TLS-terminating proxy), each with its own records, and either can fail alone.

What must hold (ork-meter#945): the update keeps the connection, the port and
every setting without a new approval; a session that was running is counted
on, once; a second server is added without disturbing the first, and gets
only what comes after its pairing; one that fails holds up only itself; going
back to 0.5.12 finds the original connection, and the added one is still
there after the next update; and disconnecting leaves the person's own
settings as they were.

Linux only, where Go reads the throwaway CA from SSL_CERT_FILE. Credentials
go to a file vault of the test's own (ORK_METER_VAULT_DIR), so no keyring and
no real setting is touched. The exports are posted as Claude Code posts them,
with the endpoint and the header command from the settings the runtime wrote;
``claude`` itself is a shim that answers ``--version``. The ``connected-failure``
CI job runs it; while runtime/ is still the 0.5.12 one it skips.

    RUN_UPGRADE_TESTS=1 python3 tests/upgrade_connected_qualification.py -v

``ORK_PUBLISHED_PLUGIN`` names an extracted 0.5.12 where its commit is not in
the clone, and ``ORK_NEXT_RUNTIME`` a runtime/ directory to use in place of
this checkout's, which has to know several connections.
"""
import hashlib
import html
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
import fake_platform  # noqa: E402

ENABLED = os.environ.get("RUN_UPGRADE_TESTS") == "1" and sys.platform.startswith("linux")
PUBLISHED = "30d75594da8cca63fa21446582b260ba4f7ca353"   # release: plugin 0.5.12
TARGET = "linux-" + {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine(), platform.machine())
NAME = "ork-meter-plugin-runtime"
PUBLISHED_RUNTIME = {"linux-amd64": "2f1b7c9bfd1c540a91314b15b6cd7f6cafb2901b58a6b6bd6525b5693d72fb7a",
                     "linux-arm64": "aeeb3a619b860dc475e3e223e4ef620792af905d1f3d5bf831061595a3181e61"}
A, B = "https://orkmeter.com", "https://ork-meter.edos.io"
DAY = time.strftime("%Y-%m-%d", time.gmtime())
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Servers:
    """One FakePlatform per host behind one proxy; ``failing`` holds the
    hosts that answer 503."""
    mode = "up"

    def __init__(self):
        self.lock = threading.Lock()
        self.requests, self.refused, self.failing = [], [], set()
        self.at = {origin: fake_platform.FakePlatform() for origin in (A, B)}

    def handle(self, host, method, path, headers, body):
        if host in self.failing:
            return 503, {"error": "unavailable"}, {}
        return self.at["https://" + host].handle(host, method, path, headers, body)

    def tokens(self, origin):
        """The input tokens the server counted, from its additive events."""
        return sum(json.loads(body)["usage"]["input"] for body in list(self.at[origin].events.values()))

    def saved(self, origin):
        return sum(kind["est_tokens_avoided"] for row in list(self.at[origin].savings.values()) for kind in row["kinds"].values())


@unittest.skipUnless(ENABLED, "Linux, with RUN_UPGRADE_TESTS=1")
class Upgrade(unittest.TestCase):
    OWN = {"model": "opus", "permissions": {"allow": ["Bash(ls:*)"]}, "statusLine": {"type": "command", "command": "date"},
           "env": {"MY_OWN": "1", "ORK_METER_TRIM_BUDGET_BASH": "20000", "ORK_METER_LOOP_GUARD": "off"}}

    @classmethod
    def setUpClass(cls):
        cls.shared = Path(tempfile.mkdtemp(prefix="ork-upgrade-"))
        cls.addClassCleanup(shutil.rmtree, cls.shared, True)
        cls.published = cls.shared / "0.5.12"
        given = os.environ.get("ORK_PUBLISHED_PLUGIN")
        if given:
            shutil.copytree(given, cls.published, ignore=shutil.ignore_patterns(".git"))
        else:
            cls.published.mkdir()
            archive = subprocess.run(["git", "-C", str(ROOT), "archive", PUBLISHED], check=True, capture_output=True).stdout
            subprocess.run(["tar", "-x", "-C", str(cls.published)], input=archive, check=True)
        assert json.loads((cls.published / ".claude-plugin/plugin.json").read_text())["version"] == "0.5.12"
        assert digest(cls.published / "runtime" / TARGET / NAME) == PUBLISHED_RUNTIME[TARGET], "the released 0.5.12 runtime"
        cls.next = cls.shared / "next"
        for part in (".claude-plugin", "hooks", "scripts", "skills", "runtime"):
            shutil.copytree(ROOT / part, cls.next / part, ignore=shutil.ignore_patterns("__pycache__"))
        if os.environ.get("ORK_NEXT_RUNTIME"):
            shutil.rmtree(cls.next / "runtime")
            shutil.copytree(os.environ["ORK_NEXT_RUNTIME"], cls.next / "runtime")
        if digest(cls.next / "runtime" / TARGET / NAME) == PUBLISHED_RUNTIME[TARGET]:
            raise unittest.SkipTest("this checkout still ships the 0.5.12 runtime; name a newer one with ORK_NEXT_RUNTIME")
        cls.ca = fake_platform.make_ca(cls.shared / "ca")
        cls.tls = fake_platform.leaf_context(cls.shared / "ca", cls.shared / "leaf")

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="case-", dir=self.shared))
        self.home, self.data, self.bin, self.work = (self.base / name for name in ("home", "data", "bin", "work"))
        self.config = self.home / ".claude"
        for directory in (self.config, self.data, self.bin, self.work, self.base / "vault"):
            directory.mkdir(parents=True, mode=0o700)
        self.settings_file = self.config / "settings.json"
        self.settings_file.write_text(json.dumps(self.OWN, indent=2))
        self.opened = self.base / "opened"
        for name, script in (("claude", "echo '2.1.332 (Claude Code)'"),
                             ("xdg-open", "printf '%%s\\n' \"$1\" >> %s" % shlex.quote(str(self.opened)))):
            (self.bin / name).write_text("#!/bin/sh\n%s\n" % script)
            (self.bin / name).chmod(0o700)
        self.servers = Servers()
        self.proxy = fake_platform.MitmProxy(self.servers, self.tls)
        self.env = {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.config), "CLAUDE_PLUGIN_DATA": str(self.data),
                    "PATH": str(self.bin) + os.pathsep + os.environ["PATH"], "TMPDIR": str(self.base), "LANG": "C.UTF-8",
                    "ORK_METER_VAULT_DIR": str(self.base / "vault"), "SSL_CERT_FILE": str(self.ca),
                    "CLAUDE_PROJECT_DIR": str(self.work)}
        self.env.update({name: self.proxy.url for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")})
        self.plugin = self.published
        self.addCleanup(self.proxy.close)
        self.addCleanup(self.stop_receivers)
        self.connect("--environment", "production")
        self.series = str(time.time_ns())   # the session starts after the pairing, so all of it counts

    def receivers(self):
        """The processes of this test alone: they name its data directory."""
        found = []
        for entry in Path("/proc").iterdir():
            try:
                if entry.name.isdigit() and str(self.data).encode() in (entry / "cmdline").read_bytes():
                    found.append(int(entry.name))
            except OSError:
                pass
        return found

    def stop_receivers(self):
        for process in self.receivers():
            try:
                os.kill(process, signal.SIGKILL)
            except ProcessLookupError:
                pass

    # --- what Claude Code and the person do ---------------------------------

    def run_plugin(self, *argv, payload=None, code=0):
        command = ["bash", str(self.plugin / argv[0])] + [str(arg) for arg in argv[1:]]
        done = subprocess.run(command, cwd=self.work, env=dict(self.env, CLAUDE_PLUGIN_ROOT=str(self.plugin)),
                              input=json.dumps(payload or {}), capture_output=True, text=True, timeout=90)
        self.assertEqual(done.returncode, code, done.stdout[-800:] + done.stderr[-800:])
        return done

    def runtime(self, *argv, code=0):
        done = self.run_plugin("scripts/runtime.sh", "--plugin-data", self.data, *argv, code=code)
        return json.loads(done.stdout) if code == 0 else done.stderr

    def start_session(self):
        """The SessionStart hook, which sets a new runtime up in the
        background the first time."""
        expected = (self.plugin / "runtime" / TARGET / "SHA256").read_text().strip()
        said = [self.hook()]
        self.eventually(lambda: (self.data / "runtime" / expected / ".verified").exists(), "the runtime is set up")
        said.append(self.hook())
        self.eventually(lambda: expected in json.loads(self.settings_file.read_text())["otelHeadersHelper"], "the header command names it")
        return said

    def hook(self):
        return self.run_plugin("hooks/session-start.sh", payload={"hook_event_name": "SessionStart", "source": "startup",
                                                                  "session_id": "upgrade", "cwd": str(self.work)}).stdout.strip()

    def update(self):
        self.plugin = self.next
        return self.start_session()

    def connect(self, *argv):
        if self.opened.exists():
            self.opened.unlink()
        answer = json.loads(self.run_plugin("hooks/py.sh", "--script", "scripts/pairing.py", "--plugin-data", self.data,
                                            "connect", *argv).stdout)
        self.assertEqual(answer["state"], "setup_opened", answer)
        self.eventually(lambda: self.opened.exists() and self.opened.read_text().strip(), "the setup page opens")
        local, nonce = re.match(r"^(http://127\.0\.0\.1:\d+)/setup/([a-f0-9]{64})$", self.opened.read_text().split()[0]).groups()
        form = {"Origin": local, "Content-Type": "application/x-www-form-urlencoded"}

        def post(url, body):
            request = urllib.request.Request(url, data=body, headers=form, method="POST")
            return OPENER.open(request, timeout=60).read().decode()
        page = post(local + "/prepare/" + nonce, b"plan=pro-max&permitted=yes")
        approval = urllib.parse.urlsplit(html.unescape(re.search(r'href="(https://[^"]+/pair#[^"]+)"', page).group(1)))
        origin = "%s://%s" % (approval.scheme, approval.netloc)
        fragment = urllib.parse.parse_qs(approval.fragment)
        proposal, back = fragment["proposal"][0], fragment["return_url"][0]
        code = self.servers.at[origin].approve(origin, proposal, back)
        done = post(back, urllib.parse.urlencode({"reference": json.loads(proposal)["id"], "claim_code": code}).encode())
        self.assertIn("Connected", done)
        return origin

    def export(self, total, series=None):
        """One export of a session's running total, sent as Claude Code does."""
        settings = json.loads(self.settings_file.read_text())
        series = series or self.series
        headers = None
        for _ in range(60):   # the receiver may be changing hands
            helper = subprocess.run(["sh", "-c", settings["otelHeadersHelper"]], env=self.env, capture_output=True, text=True, timeout=30)
            if helper.returncode == 0:
                headers = json.loads(helper.stdout)
                break
            time.sleep(.25)
        self.assertTrue(headers, "the header command answers")
        body = {"resourceMetrics": [{"resource": {"attributes": []}, "scopeMetrics": [{
            "scope": {"name": "com.anthropic.claude_code"}, "metrics": [{
                "name": "claude_code.token.usage", "unit": "tokens", "sum": {
                    "aggregationTemporality": 2, "isMonotonic": True, "dataPoints": [{
                        "attributes": [{"key": "type", "value": {"stringValue": "input"}}],
                        "startTimeUnixNano": series, "timeUnixNano": str(time.time_ns()), "asInt": str(total)}]}}]}]}]}
        request = urllib.request.Request(settings["env"]["OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"], data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", **headers}, method="POST")
        self.assertEqual(OPENER.open(request, timeout=40).status, 200)

    def save(self, tokens):
        """The session's savings so far, as hooks/lib/savings_publish.py writes them."""
        key = hashlib.sha256(b"upgrade").hexdigest()
        directory = self.data / "savings"
        directory.mkdir(mode=0o700, exist_ok=True)
        staged = directory / ".staged"
        staged.write_text(json.dumps({"v": 1, "plugin_version": "0.5.12", "session_sha256": key, "day": DAY, "kinds": {
            "trim": {"count": 1, "bytes_avoided": 4 * tokens, "est_tokens_avoided": tokens}}}))
        staged.chmod(0o600)
        os.replace(staged, directory / (key + ".json"))

    # --- what is checked ----------------------------------------------------

    def eventually(self, condition, what, timeout=100):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(.2)
        self.fail("not in %d s: %s; tokens %s, saved %s; requests %s" % (
            timeout, what, [self.servers.tokens(o) for o in (A, B)], [self.servers.saved(o) for o in (A, B)],
            [(r["host"], r["path"], r["outcome"]) for r in self.servers.requests][-12:]))

    def counted(self, a, b=0):
        self.eventually(lambda: (self.servers.tokens(A), self.servers.tokens(B)) == (a, b), "tokens %d and %d" % (a, b))

    def settings(self):
        """Claude's settings without the one thing an update replaces: which
        copy of the runtime the header command names."""
        value = json.loads(self.settings_file.read_text())
        value["otelHeadersHelper"] = re.sub("[0-9a-f]{64}", "<runtime>", value["otelHeadersHelper"])
        return value

    def test_the_update_keeps_the_connection_and_every_setting(self):
        installed = json.loads(self.settings_file.read_text())
        for key in ("model", "permissions", "statusLine"):
            self.assertEqual(installed[key], self.OWN[key])
        # The person goes on changing things after connecting.
        installed["env"].update(ORK_METER_SAVINGS_LINE="off", ORK_METER_LOOP_GUARD="on", MORE="2")
        installed["theme"] = "dark"
        self.settings_file.write_text(json.dumps(installed, indent=4))
        self.start_session()
        self.export(1000)
        self.save(500)
        self.counted(1000)
        self.eventually(lambda: self.servers.saved(A) == 500, "0.5.12 uploads the savings")
        before, connection = self.settings(), (self.data / "connection.json").read_bytes()
        grants = dict(self.servers.at[A].grants)

        said = self.update()
        self.assertEqual([line for line in said if "connect" in line.lower()], [], "nobody is asked to connect")
        self.assertEqual(self.settings(), before)
        self.assertEqual((self.data / "connection.json").read_bytes(), connection)
        self.assertEqual(self.servers.at[A].grants, grants, "no new approval")
        # The same session goes on: only what is new is counted, and once.
        self.export(1030)
        self.save(520)
        self.counted(1030)
        self.eventually(lambda: self.servers.saved(A) == 520, "the savings go on")
        status = self.runtime("status")
        self.assertEqual((status["state"], status["destination"], len(status["connections"])), ("receiving_usage", A, 1), status)
        self.assertEqual(status["observed_totals"], "counting")
        self.assertEqual(status["connections"][0]["savings_upload"]["state"], "uploading")

        self.runtime("disconnect")
        left = json.loads(self.settings_file.read_text())
        self.assertEqual(left, {**self.OWN, "theme": "dark", "env": {**self.OWN["env"], "ORK_METER_SAVINGS_LINE": "off",
                                                                     "ORK_METER_LOOP_GUARD": "on", "MORE": "2"}})

    def test_a_second_server_gets_what_comes_next_and_one_that_fails_holds_up_only_itself(self):
        self.start_session()
        self.export(1000)
        self.save(500)
        self.counted(1000)
        self.eventually(lambda: self.servers.saved(A) == 500, "the first server has the savings")
        self.update()
        before, running = self.settings(), self.receivers()
        self.assertEqual(self.connect("--environment", "dev"), B)
        self.assertEqual(self.settings(), before, "running sessions keep their port")
        self.assertEqual(self.receivers(), running, "and their receiver")
        self.export(1000)   # a running session's first export after the pairing is where the new server starts
        self.export(1010)
        self.save(507)
        self.counted(1010, 10)
        self.eventually(lambda: (self.servers.saved(A), self.servers.saved(B)) == (507, 7), "both have the savings")

        self.servers.failing = {"orkmeter.com"}
        self.export(1040)
        self.save(510)
        self.counted(1010, 40)
        self.eventually(lambda: (self.servers.saved(A), self.servers.saved(B)) == (507, 10), "the other one goes on")
        one, two = self.runtime("status")["connections"]
        self.assertEqual((one["destination"], one["authorization"], two["destination"], two["state"]),
                         (A, "unverified", B, "receiving_usage"), (one, two))
        self.servers.failing = set()
        self.eventually(lambda: self.servers.tokens(A) == 1040 and self.servers.saved(A) == 510, "it gets what it missed", 200)
        self.assertEqual(self.servers.tokens(B), 40, "nothing twice")

        named = self.runtime("disconnect", code=1)
        self.assertIn(A, named)
        self.assertIn(B, named)
        self.assertEqual(self.runtime("disconnect", "--origin", A)["still_connected"], [B])
        self.assertEqual(self.settings(), before, "the one that stays keeps the port")
        self.export(1050)
        self.counted(1040, 50)
        self.runtime("disconnect", "--origin", B)
        self.assertEqual(json.loads(self.settings_file.read_text()), self.OWN)

    def test_going_back_finds_the_original_connection(self):
        self.start_session()
        self.export(100)
        self.counted(100)
        self.update()
        self.connect("--environment", "dev")
        self.export(100)
        self.export(110)
        self.counted(110, 10)
        before = self.settings()

        self.plugin = self.published
        self.start_session()
        self.assertEqual(self.settings(), before)
        status = self.runtime("status")
        self.assertEqual((status["destination"], "connections" in status), (A, False), status)
        self.export(130)
        self.eventually(lambda: self.servers.tokens(A) == 130, "0.5.12 counts on for its one connection")
        self.assertEqual(self.servers.tokens(B), 10)

        self.update()
        self.assertEqual([one["destination"] for one in self.runtime("status")["connections"]], [A, B])
        self.export(135)
        self.eventually(lambda: self.servers.tokens(A) == 135, "the first one counts on")
        self.eventually(lambda: self.servers.tokens(B) == 35, "the added one was waiting, and gets the whole difference")


if __name__ == "__main__":
    unittest.main()
