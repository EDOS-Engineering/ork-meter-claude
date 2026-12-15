"""Every plugin we ship uploads the savings it records.

Releases 0.5.5 to 0.5.10 recorded each session's savings locally and never
sent them, so no dashboard could show a customer what the plugin saved
(#411). Two parts must both ship for savings to arrive: the hooks publish
each session's totals for the runtime (hooks/lib/savings_publish.py), and the
bundled runtime uploads them to POST /v1/plus/savings. This holds the
shipped tree to both, on every commit, so a release cannot go out without
them again.
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import ROOT  # noqa: E402

ROUTE = b"/v1/plus/savings"
TARGETS = ("darwin-arm64", "darwin-amd64", "linux-amd64", "linux-arm64", "windows-amd64")


class ReleaseUploadsSavings(unittest.TestCase):
    def test_every_bundled_runtime_uploads_the_savings_ledger(self):
        found = sorted(p.name for p in (ROOT / "runtime").iterdir() if p.is_dir())
        self.assertEqual(found, sorted(TARGETS), "runtime/ must hold exactly the released targets")
        for target in TARGETS:
            name = "ork-meter-plugin-runtime" + (".exe" if target.startswith("windows") else "")
            body = (ROOT / "runtime" / target / name).read_bytes()
            # assertTrue, not assertIn: a failure must not print the binary.
            self.assertTrue(ROUTE in body, "runtime/%s cannot upload savings: it has no %s route. Build the release "
                            "from an ork-meter commit that has internal/pluginruntime/savings.go" % (target, ROUTE.decode()))

    def test_the_hooks_publish_savings_for_the_runtime(self):
        publisher = ROOT / "hooks/lib/savings_publish.py"
        self.assertTrue(publisher.is_file(), "the hooks no longer publish session savings for the runtime")
        callers = [p.relative_to(ROOT).as_posix() for p in sorted((ROOT / "hooks").rglob("*.py"))
                   if p != publisher and "savings_publish" in p.read_text(encoding="utf-8")]
        self.assertTrue(callers, "nothing in hooks/ calls savings_publish: recorded savings would never leave the machine")

    def test_the_release_archive_ships_the_publisher(self):
        # .gitattributes export-ignore decides what the release zip carries.
        ignored = [line.split()[0] for line in (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines()
                   if "export-ignore" in line.split()[1:]]
        for pattern in ignored:
            self.assertFalse(pattern.strip("/").startswith(("hooks", "runtime")),
                             "%s is left out of the release zip, so a release would not upload savings" % pattern)
        self.assertIn("version", json.loads((ROOT / ".claude-plugin/plugin.json").read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
