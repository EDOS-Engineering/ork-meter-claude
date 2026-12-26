#!/usr/bin/env python3
"""The public release is driven by events, and nothing polls for it.

deliver-release.py in the private repository starts public-sync; the sync
merge starts package-runtime; the signed tag's push starts publish-release,
which starts ork-meter's plugin-releases. Every pull request in that chain is
opened with a GitHub App token, because GitHub starts no workflow for events
made with GITHUB_TOKEN. The new step scripts run here by bash against a fake
`gh`, not against GitHub."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import ROOT, load  # noqa: E402  (scrubs ORK_METER_*)

WORKFLOWS = ROOT / ".github/workflows"
APP_TOKEN = "actions/create-github-app-token@acaece7d8da19e4b5d04e168913c70a76932682e # v3.5.0"


def read(name):
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def on_block(text):
    return text[text.index("\non:\n"):text.index("\njobs:\n")]


def job(text, name):
    match = re.search(r"^  %s:\n(.*?)(?=^  [a-z][a-z0-9-]*:\n|\Z)" % re.escape(name), text, re.M | re.S)
    assert match, name
    return match.group(1)


def step(text, name):
    """The text of step ``name``, up to the next step or job."""
    start = text.index(f"- name: {name}\n")
    following = re.search(r"^ {6}- (name|uses):|^  [a-z][a-z0-9-]*:\n", text[start + 1:], re.M)
    return text[start:start + 1 + following.start()] if following else text[start:]


def script(text, name):
    """The dedented `run: |` script of step ``name``."""
    body = step(text, name)
    lines = body[body.index("run: |\n") + len("run: |\n"):].splitlines()
    run = textwrap.dedent("\n".join(lines)) + "\n"
    assert "${{" not in run, name  # values reach scripts only through env
    return run


# A fake gh: each call is logged; the reply is the first rule whose words all
# appear in the call, as (exit status, stdout).
FAKE_GH = r'''import json, os, sys
call = " ".join(sys.argv[1:])
with open(os.environ["FAKE_GH_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\n")
for words, status, out in json.load(open(os.environ["FAKE_GH_RULES"])):
    if all(word in call for word in words):
        sys.stdout.write(out)
        sys.exit(status)
sys.stderr.write("fake gh: no rule for " + call + "\n")
sys.exit(1)
'''


@unittest.skipUnless(shutil.which("bash"), "needs bash")
@unittest.skipIf(os.name == "nt", "the workflow steps run under Linux bash on ubuntu runners")
class StepScripts(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.bin = base / "bin"
        self.bin.mkdir()
        (base / "fake_gh.py").write_text(FAKE_GH)
        gh = self.bin / "gh"
        gh.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I -B "{base / "fake_gh.py"}" "$@"\n')
        gh.chmod(0o755)
        self.log = base / "gh.log"
        self.rules = base / "rules.json"
        self.output = base / "output"

    def tearDown(self):
        self.temp.cleanup()

    def run_script(self, text, rules, **env):
        self.log.write_text("")
        self.output.write_text("")
        self.rules.write_text(json.dumps(rules))
        full = dict(os.environ, PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}", FAKE_GH_LOG=str(self.log),
                    FAKE_GH_RULES=str(self.rules), GITHUB_OUTPUT=str(self.output), GITHUB_REPOSITORY="o/r",
                    GH_TOKEN="unused", **env)
        done = subprocess.run(["bash", "-c", text], env=full, capture_output=True, text=True, cwd=self.temp.name)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        outputs = dict(line.split("=", 1) for line in self.output.read_text().splitlines() if line)
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        return outputs, calls, done.stdout

    # publish-release's start job, run on a tag push.
    def start(self, tag, published=False):
        rules = [[["releases/tags/"], 0 if published else 1, ""], [["workflow", "run"], 0, ""]]
        return self.run_script(script(read("publish-release.yml"), "Dispatch publish-release on main unless the Release is published"),
                               rules, TAG=tag, PUSHER="releaser")

    def test_a_release_tag_dispatches_the_publication_on_main(self):
        _, calls, _ = self.start("v1.2.3")
        self.assertEqual(calls[-1], ["workflow", "run", "publish-release.yml", "-R", "o/r", "--ref", "main",
                                     "-f", "plugin_version=1.2.3", "-f", "requested_by=releaser"])

    def test_a_published_release_or_another_tag_dispatches_nothing(self):
        for tag, published in (("v1.2.3", True), ("v1.2.3-rc.1", False), ("v01.2.3", False), ("nightly", False)):
            with self.subTest(tag=tag):
                _, calls, _ = self.start(tag, published)
                self.assertFalse([c for c in calls if c[:2] == ["workflow", "run"]])

    # package-runtime's resolve job.
    def resolve(self, event, before, after, tagged=False, proposed=False, ref="abc1234"):
        def manifest(version):
            return json.dumps({"name": "ork-meter", "version": version})
        rules = [
            [["contents/.claude-plugin/plugin.json?ref=BEFORE"], 0 if before else 1, manifest(before) if before else ""],
            [["contents/.claude-plugin/plugin.json?ref=AFTER"], 0, manifest(after)],
            [["matching-refs/tags/"], 0, "1" if tagged else "0"],
            [["matching-refs/heads/package-runtime/"], 0, "1" if proposed else "0"],
            [["release", "download", "-R", "EDOS-Engineering/claude-plugin"], 0, json.dumps({"ork_meter_ref": ref})],
        ]
        return self.run_script(script(read("package-runtime.yml"), "Resolve the version and the ork-meter ref"), rules,
                               EVENT=event, INPUT_VERSION="9.9.9" if event == "workflow_dispatch" else "",
                               INPUT_REF="v9" if event == "workflow_dispatch" else "",
                               BEFORE="BEFORE", AFTER="AFTER", PRIVATE_TOKEN="read-only")

    def test_the_sync_merge_packages_the_private_releases_runtime(self):
        outputs, calls, _ = self.resolve("push", "1.0.0", "1.1.0-dev")
        self.assertEqual(outputs, {"run": "true", "plugin_version": "1.1.0", "ork_meter_ref": "abc1234"})
        self.assertIn(["release", "download", "v1.1.0", "-R", "EDOS-Engineering/claude-plugin", "-p", "manifest.json", "-O", "-"], calls)

    def test_any_other_push_packages_nothing(self):
        for before, after, tagged, proposed in (("1.1.0-dev", "1.1.0-dev", False, False),   # an ordinary merge
                                                ("1.1.0-dev", "1.1.0", False, False),       # the release merge
                                                ("1.1.0", "1.1.0", False, False),           # the marketplace merge
                                                ("1.0.0", "1.1.0-dev", True, False),        # already tagged
                                                ("1.0.0", "1.1.0-dev", False, True)):       # already proposed
            with self.subTest(before=before, after=after, tagged=tagged, proposed=proposed):
                outputs, calls, _ = self.resolve("push", before, after, tagged, proposed)
                self.assertEqual(outputs, {"run": "false"})
                self.assertFalse([c for c in calls if c[:2] == ["release", "download"]])

    def test_a_dispatch_takes_its_inputs(self):
        outputs, calls, _ = self.resolve("workflow_dispatch", None, "unused")
        self.assertEqual(outputs, {"run": "true", "plugin_version": "9.9.9", "ork_meter_ref": "v9"})
        self.assertEqual(calls, [])

    # public-sync's guard.
    def sync(self, main, proposed=False):
        rules = [[["contents/.claude-plugin/plugin.json?ref=main"], 0, json.dumps({"version": main})],
                 [["matching-refs/heads/sync/"], 0, "1" if proposed else "0"]]
        outputs, _, _ = self.run_script(script(read("public-sync.yml"), "Stop if main has this version or a later one, or it is proposed"),
                                        rules, VERSION="1.1.0")
        return outputs["run"]

    def test_public_sync_proposes_only_a_newer_version_once(self):
        self.assertEqual(self.sync("1.0.0"), "true")
        self.assertEqual(self.sync("1.0.0", proposed=True), "false")
        # Merged already, released already, or a rollback delivery of an older release.
        for main in ("1.1.0-dev", "1.1.0", "1.2.0"):
            with self.subTest(main=main):
                self.assertEqual(self.sync(main), "false")


def app_jobs(folder):
    """{(workflow, job): (repositories, permissions)} for every job in the environment the release App trusts.

    Every step of such a job can sign in as the App, so it may use only GitHub's
    own actions listed here, and must check main itself."""
    found = {}
    allowed = {"actions/checkout", "actions/create-github-app-token", "actions/download-artifact"}
    for path in sorted(folder.glob("*.y*ml")):
        text = path.read_text(encoding="utf-8")
        jobs = text[text.index("\njobs:\n") + 7:]
        for name, body in re.findall(r"(?ms)^  ([\w-]+):[^\n]*\n(.*?)(?=^  [\w-]+:|\Z)", jobs):
            trusted = re.search(r"(?m)^    environment: release-app\b", body)
            assert trusted or "create-github-app-token" not in body, (path.name, name, "signs in outside release-app")
            if not trusted:
                continue
            condition = re.search(r"(?m)^    if: (.*)$", body)[1]
            assert "||" not in condition and "github.ref == 'refs/heads/main'" in condition.split(" && "), (path.name, name)
            assert re.search(r"(?m)^      id-token: write\b", body), (path.name, name)
            assert set(re.findall(r"uses: ([\w./-]+)@[0-9a-f]{40}\b", body)) <= allowed, (path.name, name)
            assert body.count("uses:") == len(re.findall(r"uses: [\w./-]+@[0-9a-f]{40}\b", body)), (path.name, name)
            assert body.count("create-github-app-token") == body.count(APP_TOKEN), (path.name, name)
            found[path.name, name] = (
                re.findall(r"(?m)^          repositories: (.*)$", body),
                sorted(re.findall(r"(?m)^          permission-([\w-]+: \w+)", body)),
            )
    return found


def triggers(text):
    block = text[text.index("\non:"):text.index("\npermissions:")]
    return set(re.findall(r"(?m)^(?:on: |  )([a-z_]+):?\b", block)) - {"on"}


class Wiring(unittest.TestCase):
    def test_only_ci_runs_on_a_schedule(self):
        for path in sorted(WORKFLOWS.glob("*.yml")):
            if path.name != "ci.yml":
                with self.subTest(workflow=path.name):
                    self.assertNotIn("schedule:", on_block(path.read_text(encoding="utf-8")))

    def test_the_follower_runs_only_by_hand(self):
        self.assertEqual(on_block(read("follow-private-release.yml")).split("\n")[2].split("#")[0].strip(), "workflow_dispatch:")

    def test_every_pull_request_is_opened_with_a_token_limited_to_this_repository(self):
        for workflow, opening in (("public-sync.yml", "Open the sync pull request"),
                                  ("package-runtime.yml", "Open the release pull request"),
                                  ("publish-release.yml", "Open the pull request")):
            text = read(workflow)
            with self.subTest(workflow=workflow):
                self.assertIn("GH_TOKEN: ${{ steps.app.outputs.token }}", step(text, opening))
                self.assertNotIn("github.token", step(text, opening))
                self.assertIn("gh pr create", step(text, opening))
                mint = text[text.index("id: app\n") - 200:text.index("id: app\n") + 600]
                self.assertIn(APP_TOKEN, mint)
                self.assertIn("repositories: ${{ github.event.repository.name }}", mint)
                self.assertIn("owner: ${{ github.repository_owner }}", mint)

    def test_only_these_jobs_sign_in_as_the_app_each_with_the_smallest_token(self):
        own = "${{ github.event.repository.name }}"
        self.assertEqual(app_jobs(WORKFLOWS), {
            ("public-sync.yml", "propose"): ([own], ["contents: write", "pull-requests: write", "workflows: write"]),
            ("publish-release.yml", "point-marketplace"): ([own], ["contents: write", "pull-requests: write"]),
            ("publish-release.yml", "release-pages"): (["ork-meter"], ["actions: write"]),
            ("package-runtime.yml", "propose"): ([own], ["contents: write", "pull-requests: write"]),
            ("app-sign-in-check.yml", "refused"): ([], []),
        })

    def test_the_app_has_no_stored_key(self):
        for path in sorted(WORKFLOWS.glob("*.y*ml")):
            text = path.read_text(encoding="utf-8")
            with self.subTest(workflow=path.name):
                for word in ("private-key:", "EDOS_RELEASE_APP_PRIVATE_KEY", "ORK_GITHUB_APP", "secrets: inherit", "toJSON(secrets)"):
                    self.assertNotIn(word, text)
                if re.search(r"(?m)^    environment:", text):
                    self.assertNotRegex(text, r"\b(pull_request_target|workflow_run|issue_comment)\b")

    def test_trusted_workflows_start_only_by_the_events_their_policy_names(self):
        for name, events in {
            "public-sync.yml": {"workflow_dispatch"},
            "publish-release.yml": {"push", "workflow_dispatch"},
            "package-runtime.yml": {"push", "workflow_dispatch"},
            "app-sign-in-check.yml": {"workflow_dispatch"},
        }.items():
            with self.subTest(workflow=name):
                self.assertEqual(triggers((WORKFLOWS / name).read_text(encoding="utf-8")), events)

    def test_public_sync_checks_out_with_the_app_token_and_may_push_workflows(self):
        text = read("public-sync.yml")
        self.assertIn("token: ${{ steps.app.outputs.token }}", step(job(text, "propose"), "Check out main"))
        self.assertIn("permission-workflows: write", text)
        self.assertNotIn("steps.app", job(text, "sync"))

    def test_package_runtime_pushes_the_release_branch_with_the_app_token_after_the_build(self):
        text = read("package-runtime.yml")
        self.assertIn("push:\n    branches: [main]\n  workflow_dispatch:", on_block(text))
        opening = step(text, "Open the release pull request")
        self.assertIn('git -c http.https://github.com/.extraheader= push "https://x-access-token:${GH_TOKEN}@github.com/', opening)
        self.assertLess(text.index("Smoke-test the linux-amd64 runtime"), text.index("id: app"))
        self.assertNotIn("permission-workflows", text)
        # The release commit's author is the one publish-release requires.
        commit = load(".github/scripts/check-release-commit.py")
        making = step(text, "Make the release commit")
        self.assertIn(f'git config user.name "{commit.BOT_NAME}"', making)
        self.assertIn(f'git config user.email "{commit.BOT_EMAIL}"', making)
        for later in ("verify", "package"):
            self.assertIn("needs.resolve.outputs.run == 'true'", job(text, later))
        self.assertIn("concurrency:", job(text, "package"))
        self.assertNotIn("\nconcurrency:", text)

    def test_the_tag_push_dispatches_the_gated_publication(self):
        text = read("publish-release.yml")
        self.assertIn('push:\n    tags: ["v*"]', on_block(text))
        self.assertIn("if: github.event_name == 'push'", job(text, "start"))
        self.assertNotIn("environment:", job(text, "start"))
        self.assertIn("actions: write", job(text, "start"))
        for gated in ("verify", "publish", "point-marketplace", "release-pages"):
            with self.subTest(job=gated):
                self.assertIn("if: github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'", job(text, gated))
        self.assertIn("environment: production", job(text, "publish"))

    def test_publish_release_starts_the_site_release_sync_with_an_actions_only_token(self):
        pages = job(read("publish-release.yml"), "release-pages")
        self.assertIn("needs: publish", pages)
        self.assertIn("repositories: ork-meter\n", pages)
        self.assertEqual(re.findall(r"permission-[a-z-]+: \w+", pages), ["permission-actions: write"])
        self.assertIn('gh workflow run plugin-releases.yml -R "$GITHUB_REPOSITORY_OWNER/ork-meter" --ref main', pages)


step_script = script


@unittest.skipUnless(shutil.which("bash"), "needs bash")
@unittest.skipIf(os.name == "nt", "the workflow steps run under Linux bash on ubuntu runners")
class HandOver(unittest.TestCase):
    """The build job hands a commit to the propose job, which trusts none of it.

    Both real step scripts run here against a local repository and a fake gh."""
    FILES = {"runtime/linux-amd64/ork-meter-plugin-runtime": "binary", "runtime/linux-amd64/SHA256": "00", ".claude-plugin/plugin.json": "{}", "runtime/THIRD_PARTY_NOTICES.txt": "notices"}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        (self.base / "gh").write_text('#!/bin/sh\necho "$@" >> "$GH_LOG"\necho 7\n')
        (self.base / "gh").chmod(0o755)
        # Background maintenance would still write to .git while the cleanup deletes it.
        (self.base / "gitconfig").write_text("[maintenance]\n\tauto = false\n[gc]\n\tauto = 0\n")
        self.git("init", "-q", "--bare", "-b", "main", "origin.git", cwd=self.base)
        self.build = self.clone("build")
        for name, text in dict.fromkeys(list(self.FILES) + ["README.md"], "old").items():
            self.write(self.build, name, text)
        self.commit(self.build, "main")
        self.git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=self.build)
        self.sha = self.git("rev-parse", "HEAD", cwd=self.build)

    def git(self, *args, cwd):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@localhost", *args], cwd=cwd, check=True, capture_output=True, text=True,
                              env=dict(os.environ, GIT_CONFIG_GLOBAL=str(self.base / "gitconfig"))).stdout.strip()

    def clone(self, name, *args):
        self.git("clone", "-q", *args, (self.base / "origin.git").as_uri(), name, cwd=self.base)
        return self.base / name

    def write(self, tree, name, text):
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text(text)

    def commit(self, tree, message):
        self.git("add", "-A", cwd=tree)
        self.git("commit", "-q", "-m", message, cwd=tree)

    def run_step(self, workflow, name, tree, **env):
        temp = self.base / "temp"
        temp.mkdir(exist_ok=True)
        env = dict(os.environ, PATH=f"{self.base}{os.pathsep}{os.environ['PATH']}", GH_LOG=str(self.base / "gh.log"), GH_TOKEN="app-token",
                   RUNNER_TEMP=str(temp), GITHUB_SHA=self.sha, GITHUB_REF_NAME="main", GITHUB_RUN_ID="1", GITHUB_SERVER_URL="https://github.com",
                   GITHUB_REPOSITORY="o/r", GITHUB_STEP_SUMMARY=str(self.base / "summary"), GITHUB_OUTPUT=str(self.base / "output"), DISPATCHER="someone",
                   APP_SLUG="release-app", GIT_CONFIG_GLOBAL=str(self.base / "gitconfig"), GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"url.{(self.base / 'origin.git').as_uri()}.insteadOf",
                   GIT_CONFIG_VALUE_0="https://x-access-token:app-token@github.com/o/r.git", **env)
        return subprocess.run(["bash", "-c", step_script(read(workflow), name)], cwd=tree, env=env, capture_output=True, text=True)

    def branches(self):
        return self.git("for-each-ref", "--format=%(refname:short)", "refs/heads", cwd=self.base / "origin.git").split()

    def package(self, between=lambda: None):
        platform = self.build / "ork-meter"
        platform.mkdir()
        self.git("init", "-q", cwd=platform)
        self.git("commit", "-q", "--allow-empty", "-m", "platform", cwd=platform)
        for name, text in self.FILES.items():
            self.write(self.build, name, text + " new")
        env = {"PLUGIN_VERSION": "1.2.3", "ORK_METER_REF": "v9"}
        made = self.run_step("package-runtime.yml", "Make the release commit", self.build, **env)
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertEqual(self.branches(), ["main"])
        between()
        return self.run_step("package-runtime.yml", "Open the release pull request", self.clone("propose", "--depth", "1"), **env)

    def rebundle(self):
        self.git("bundle", "create", str(self.base / "temp/release/commit.bundle"), f"{self.sha}..refs/heads/package-runtime/v1.2.3", cwd=self.build)

    def test_the_release_commit_arrives_unchanged(self):
        done = self.package()
        self.assertEqual(done.returncode, 0, done.stderr)
        branch = "package-runtime/v1.2.3"
        self.assertEqual(self.branches(), ["main", branch])
        origin = self.base / "origin.git"
        self.assertEqual(self.git("rev-parse", branch, cwd=origin), self.git("rev-parse", "HEAD", cwd=self.build))
        self.assertEqual(sorted(self.git("diff", "--name-only", "main", branch, cwd=origin).split()), sorted(self.FILES))
        self.assertIn(f"pr create --base main --head {branch}", (self.base / "gh.log").read_text())

    def test_a_commit_with_another_file_is_refused(self):
        def tamper():
            self.write(self.build, ".github/workflows/evil.yml", "on: push")
            self.git("add", "-A", cwd=self.build)
            self.git("commit", "-q", "--amend", "--no-edit", cwd=self.build)
            self.rebundle()
        done = self.package(tamper)
        self.assertIn("may hold only the release payload; found: .github/workflows/evil.yml", done.stdout)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.branches(), ["main"])

    def test_a_second_commit_is_refused(self):
        def tamper():
            self.git("commit", "-q", "--allow-empty", "-m", "second", cwd=self.build)
            self.rebundle()
        done = self.package(tamper)
        self.assertIn("is not one commit on", done.stdout)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.branches(), ["main"])

    def test_the_synced_tree_is_committed_by_the_app_on_main(self):
        self.write(self.build, "README.md", "synced")
        (self.build / "runtime/linux-amd64/SHA256").unlink()
        (self.base / "temp").mkdir()
        (self.base / "temp/sync.json").write_text(json.dumps({"changed": [{"kind": "changed", "path": "README.md"}]}))
        made = self.run_step("public-sync.yml", "Make the sync commit", self.build, VERSION="1.2.3", PRIVATE_SHA="a" * 40)
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertIn("proposed=true", (self.base / "output").read_text())
        propose = self.clone("propose", "--depth", "1")
        done = self.run_step("public-sync.yml", "Open the sync pull request", propose, VERSION="1.2.3", PRIVATE_SHA="a" * 40)
        self.assertEqual(done.returncode, 0, done.stderr)
        origin = self.base / "origin.git"
        self.assertEqual(self.git("rev-parse", "sync/1.2.3^", cwd=origin), self.sha)
        self.assertEqual(self.git("rev-parse", "sync/1.2.3^{tree}", cwd=origin), self.git("rev-parse", "HEAD^{tree}", cwd=self.build))
        self.assertEqual(self.git("show", "-s", "--format=%an|%cn|%s", "sync/1.2.3", cwd=origin), "release-app[bot]|release-app[bot]|sync: 1.2.3 from aaaaaaaaaaaa")
        self.assertIn("Agent: public-sync", self.git("show", "-s", "--format=%b", "sync/1.2.3", cwd=origin))


if __name__ == "__main__":
    unittest.main()
