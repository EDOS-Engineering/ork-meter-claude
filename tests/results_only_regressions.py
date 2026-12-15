"""Results only, never methods (CTO rule, 2026-12-11).

Customer-facing text names no savings technique: the shipped skills, the
README, the shipped agents, the plugin, marketplace and hooks.json
descriptions, and every "Ork Meter ..." message or marker a hook or script
can show the person or Claude (who can relay it). The ledger's kinds
(hooks/lib/ledger.py KINDS) are the technique names, so none may appear;
``recovery`` may, because recovering the full output is the person's action.
Internal docs (docs/*.md), code comments and tests keep the method detail.
``tests/ledger.test.sh`` checks the /ork-meter:savings report the same way.

Every line a hook shows the person (a ``systemMessage``, which passes the
emission boundary, hooks/lib/native_text.py) also names no lever setting
(``features.SETTING_KINDS``, an ``ORK_METER_*`` variable that switches or
tunes a lever), no budget or threshold and no policy: ``ResultsOnly``
renders each one, as the person sees it, from the code that builds it.
"""
import ast
import glob
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import ROOT, context, load  # noqa: E402
import entitlement  # noqa: E402
import features  # noqa: E402
import ledger  # noqa: E402
import project_env  # noqa: E402

ALLOWED_KINDS = {"recovery"}
# Technique words that are not kinds themselves.
STEMS = ("dedup", "reducer", "test filter", "test-filter", "read guard", "read-guard", "loop guard", "loop-guard",
         "stale guard", "stale-guard", "elid", "haiku", "repeat-read", "untrimmed")


def forbidden():
    forms = set(STEMS)
    for kind in ledger.KINDS:
        if kind not in ALLOWED_KINDS:
            forms |= {kind, kind.replace("_", " "), kind.replace("_", "-")}
    return re.compile(r"(?i)\b(?:%s)" % "|".join(re.escape(f) for f in sorted(forms, key=len, reverse=True)))


FORBIDDEN = forbidden()
PLACEHOLDER = re.compile(r"\{[a-z_]+\}")   # a template's field names are never shown


def hits(text):
    return sorted({m.group(0) for m in FORBIDDEN.finditer(PLACEHOLDER.sub("", text))})


# A lever's own setting names the lever (ORK_METER_TRIM, ORK_METER_STALE_GUARD,
# ORK_METER_TRIM_BUDGET_BASH, ...); ORK_METER_MODE, the switch for all of
# Ork Meter's savings, and the retention days name none.
LEVER_SETTINGS = re.compile(r"\b(?:%s)\b" % "|".join(sorted(
    (re.escape(name) for name, (kind, _t) in features.SETTING_KINDS.items() if kind not in ("mode", "retention")),
    key=len, reverse=True)))
# A budget or threshold ("Bash 12K", "96 KiB", "%dK") and a policy.
BUDGET = re.compile(r"(?i)(?:\b\d+|%d|%s)\s?(?:K|KiB|KB)\b")
POLICY = re.compile(r"(?i)\bpolic(?:y|ies)\b")


URL = re.compile(r"https?://\S+")


def method_words(text, patterns=(LEVER_SETTINGS, BUDGET, POLICY)):
    """Every way ``text`` names a method: a technique, a lever setting, a
    budget, a policy (an address it links to aside)."""
    text = URL.sub("", PLACEHOLDER.sub("", text))
    return hits(text) + [m.group(0) for pattern in patterns for m in pattern.finditer(text)]


def shipped_texts():
    """{name: text} for every shipped customer-facing document and description."""
    files = (sorted(glob.glob(str(ROOT / "skills" / "*" / "SKILL.md"))) + [str(ROOT / "README.md")]
             + sorted(glob.glob(str(ROOT / "docs" / "optional-agents" / "*.md")))
             + sorted(glob.glob(str(ROOT / "agents" / "*.md"))))
    texts = {Path(f).relative_to(ROOT).as_posix(): Path(f).read_text(encoding="utf-8") for f in files}
    texts[".claude-plugin/plugin.json"] = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text())["description"]
    market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text())
    texts[".claude-plugin/marketplace.json"] = "\n".join(
        [str(market.get("description", "")), str(market.get("metadata", {}).get("description", ""))]
        + [str(p.get("description", "")) for p in market.get("plugins", [])])
    texts["hooks/hooks.json"] = json.loads((ROOT / "hooks" / "hooks.json").read_text())["description"]
    return texts


def shown_strings(path):
    """The string constants in ``path`` that start an Ork Meter message or
    marker, with the function they are in; docstrings are not messages."""
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                docstrings.add(id(body[0].value))
    out = []

    def visit(node, function):
        for child in ast.iter_child_nodes(node):
            name = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
            if (isinstance(child, ast.Constant) and isinstance(child.value, str) and id(child) not in docstrings
                    and re.match(r"\s*(?:Ork Meter|… \[)", child.value)):
                out.append((function, child.value))
            visit(child, name)
    visit(tree, None)
    return out


class ResultsOnly(unittest.TestCase):
    def test_the_pattern_catches_what_it_should(self):
        for text in ("trimmed", "Dedupe", "the read guard", "read_compact", "Ork Meter delta:", "test filter",
                     "loop guard", "context nudge", "stale-guard"):
            self.assertRegex(text, FORBIDDEN)
        for text in ("recover the full output", "/compact with a focus", "tokens saved", "cache re-reads avoided"):
            self.assertNotRegex(text, FORBIDDEN)

    def test_shipped_documents_and_descriptions_name_no_technique(self):
        texts = shipped_texts()
        self.assertIn("skills/recover/SKILL.md", texts)
        for name, text in texts.items():
            self.assertEqual(hits(text), [], name)

    def test_hook_and_script_messages_name_no_technique(self):
        files = sorted(glob.glob(str(ROOT / "hooks" / "*.py")) + glob.glob(str(ROOT / "hooks" / "lib" / "*.py"))
                       + glob.glob(str(ROOT / "scripts" / "*.py")))
        checked = 0
        for path in files:
            rel = Path(path).relative_to(ROOT).as_posix()
            for function, text in shown_strings(path):
                checked += 1
                # A size here can be the file's own ("%d KiB"): budgets are checked on the rendered
                # person lines (PersonLines), whose figures come from format arguments.
                self.assertEqual(method_words(text, (LEVER_SETTINGS, POLICY)), [], "%s %s: %r" % (rel, function, text))
        self.assertGreater(checked, 20, "the scan finds the hooks' messages")

    def test_the_fixed_read_notices_and_markers_name_no_technique(self):
        import read_notice
        import trimmer
        texts = list(read_notice.TEMPLATES) + [read_notice.MARKER, trimmer.filter_note(5, True, True, True)]
        text, _info = trimmer.trim_text("\n".join("line %d %s" % (n, "x" * 60) for n in range(2000)), 4096)
        texts.append(text)
        for text in texts:
            self.assertEqual(hits(text), [], text)



class PersonLines(unittest.TestCase):
    """Each line a hook can show the person, rendered by the code that shows it."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.scratch = self.root / "scratch"
        self.env = {"HOME": str(self.root), "XDG_STATE_HOME": str(self.root / "state")}

    def ctx(self, payload, event, env=None):
        return context(dict(payload, session_id="results-only", scratchpad_dir=str(self.scratch)),
                       dict(self.env, **(env or {})), event)

    def lines(self):
        """``{name: text}`` of every person-facing line a Python hook builds."""
        import plus_policy_sign
        import savings_line
        out = {}
        gated = lambda env: features.RuntimeEnvironment(env, (), entitlement.ENTITLED)   # noqa: E731
        everything_off = {name: "off" for lever in features.AUTOMATIC_FEATURES for name in features.OPT_OUTS[lever]}
        for name, env in (("savings on", gated({})), ("mode off", gated({"ORK_METER_MODE": "off"})),
                          ("shadow", gated({"ORK_METER_MODE": "shadow"})), ("all off", gated(everything_off)),
                          ("budgets set", gated({"ORK_METER_TRIM_BUDGET_BASH": "64k", "ORK_METER_READ_GUARD": "off"})),
                          ("Plus", features.RuntimeEnvironment({}, features.ALL_FEATURES, entitlement.NOT_ENTITLED))):
            out["status: " + name] = features.status_line(env)
        out["Enterprise"] = entitlement.ENTERPRISE_MESSAGE
        data = self.root / "data"
        plus_policy_sign.install(str(data))
        (data / "savings").mkdir()
        (data / "savings" / ("a" * 64 + ".json")).write_text(json.dumps({
            "v": 1, "plugin_version": "1.0.0", "session_sha256": "a" * 64,
            "day": time.strftime("%Y-%m-%d", time.gmtime()),
            "kinds": {"trim": {"count": 1, "bytes_avoided": 4000, "est_tokens_avoided": 1000}}}))
        with patch.object(project_env, "managed_files", return_value=[]):
            out["savings"] = savings_line.line(features.gate({"CLAUDE_PLUGIN_DATA": str(data), "HOME": str(self.root)}),
                                               time.time(), time.monotonic() + 5, time.monotonic, {"cwd": str(self.root)})
        out["project settings"] = project_env.notice((("ORK_METER_TRIM_BUDGET_BASH", "1", "/p/.claude/settings.json"),
                                                      ("ORK_METER_DEDUPE", "on", "/p/.claude/settings.json")))
        trim_session = load("hooks/trim-session.py")
        out["cache nudge"] = trim_session.cache_nudge(self.ctx(
            {"prompt_cache_likely_expired": True, "context_tokens": 182340, "estimated_cache_write_usd": 1.14},
            "SessionStart"), time.time())
        nudge = load("hooks/context-nudge.py")
        with patch.object(nudge.measure, "tail_lines", return_value=[]), \
                patch.object(nudge.measure, "context_tokens", return_value=130000), \
                patch.object(nudge.features, "stale_guard_holds", return_value=False):
            out["context nudge"] = nudge.handle(self.ctx({"transcript_path": "t"}, "UserPromptSubmit"))["systemMessage"]
        stale = load("hooks/stale-context.py")
        with patch.object(stale.measure, "last_turn", return_value={"tokens": 150000, "timestamp": "t"}), \
                patch.object(stale.measure, "stale_idle", return_value=7200):
            out["stale guard"] = stale.handle(self.ctx({"transcript_path": "t", "prompt": "p"},
                                                       "UserPromptSubmit"))["systemMessage"]
        loop = load("hooks/loop-guard.py")
        failure = {"tool_name": "Bash", "tool_input": {"command": "x"}}
        out["loop warning"] = loop.handle(self.ctx(failure, "PostToolUseFailure", {"ORK_METER_LOOP_WARN": "1"}))["systemMessage"]
        out["loop stop"] = loop.handle(self.ctx(failure, "PostToolUseFailure",
                                                {"ORK_METER_LOOP_WARN": "9", "ORK_METER_LOOP_STOP": "2"}))["systemMessage"]
        return out

    def test_every_line_is_results_only(self):
        lines = self.lines()
        self.assertIsNone(lines.pop("status: savings on"), "savings on: the savings line speaks")
        self.assertIsNone(lines.pop("status: budgets set"))
        for name, text in lines.items():
            self.assertIsInstance(text, str, name)
            self.assertTrue(text.startswith("Ork Meter"), (name, text))
            self.assertEqual(method_words(text), [], "%s: %r" % (name, text))
        self.assertIn("estimated", lines["savings"], "a figure keeps its estimate label")

    def test_the_patterns_catch_what_they_should(self):
        for text in ("Ork Meter trim: on (Bash 12K, Read 24K; read guard 96K). Policy p.",
                     "ORK_METER_CONTEXT_HYGIENE=off turns these suggestions off.", "(ORK_METER_LOOP_STOP=5)",
                     "ORK_METER_STALE_GUARD=off turns this off.", "budget 16 KiB"):
            self.assertNotEqual(method_words(text), [], text)
        for text in ("Ork Meter savings are off in this session (ORK_METER_MODE=off).",
                     "Ork Meter saved an estimated 536,000 tokens in 12 sessions over the last 7 days."):
            self.assertEqual(method_words(text), [], text)


if __name__ == "__main__":
    unittest.main()
