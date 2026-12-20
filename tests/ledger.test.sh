#!/usr/bin/env bash
# Tests for hooks/lib/ledger.py: one constructor per kind and its exact row, the KINDS table
# (complete against the hooks, matched by docs/token-optimization.md), and the one summary that
# session-summary.py and scripts/savings.py (text and --json) all render.
set -uo pipefail
cd "$(dirname "$0")/.."
. tests/lib.sh

PYEXPR_LINES=40   # a row mismatch prints both rows in full

pyexprs \
  "constructors: the exact row of every kind (keys, order, values)" '
import json, ledger
def same(row, want):
    assert json.dumps(row) == json.dumps(want), (json.dumps(row), json.dumps(want))
common = lambda tool, kind, b, a, tb, ta: {"tool": tool, "kind": kind, "reducer_version": "2", "policy_version": "recoverable-v1", "bytes_before": b, "bytes_after": a,
                                           "est_tokens_before": tb, "est_tokens_after": ta, "est_tokens_avoided": max(0, tb - ta)}
same(ledger.trimmed("Bash", 21725, 12005), common("Bash", "trim", 21725, 12005, 5432, 3002))
same(ledger.trimmed("Read", 5, 0), common("Read", "trim", 5, 0, 2, 0))
same(ledger.test_filtered("Bash", 4000, 401), common("Bash", "test_filter", 4000, 401, 1000, 101))
same(ledger.deduped(10240, 900, "ab" * 32), dict(common("Read", "dedupe", 10240, 900, 2560, 225), path_sha256="ab" * 32))
same(ledger.read_guarded(200000, 19000, "cd" * 32), dict(common("Read", "read_guard", 200000, 19000, 50000, 4750), path_sha256="cd" * 32))
same(ledger.recovered("Bash", 600), common("Bash", "recovery", 0, 600, 0, 150))
same(ledger.loop("Bash", 3, stopped=False), dict(common("Bash", "loop_warning", 0, 0, 0, 0), failures=3))
same(ledger.loop("Grep", 5, stopped=True), dict(common("Grep", "loop_stop", 0, 0, 0, 0), failures=5))
same(ledger.agent("ork-meter:explore", None), dict(common("Agent", "haiku_agent", 0, 0, 0, 0), agent_type="ork-meter:explore", measured_status="unavailable"))
same(ledger.agent("ork-meter:logs", {"status": "unavailable", "reason": "x"}),
     dict(common("Agent", "haiku_agent", 0, 0, 0, 0), agent_type="ork-meter:logs", measured_status="unavailable"))
ok = {"status": "ok", "input_tokens": 15, "cache_read_input_tokens": 3000, "cache_creation_input_tokens": 200, "output_tokens": 75,
      "assistant_messages": 2, "prompt_tokens": 3215, "note": "n", "source": "transcript"}
same(ledger.agent("ork-meter:explore", ok), dict(common("Agent", "haiku_agent", 0, 0, 0, 0), agent_type="ork-meter:explore",
     measured_status="ok", measured_input_tokens=15, measured_cache_read_input_tokens=3000,
     measured_cache_creation_input_tokens=200, measured_output_tokens=75, measured_assistant_messages=2))
same(ledger.agent("ork-meter:test-runner", {"status": "partial", "input_tokens": 1}), dict(common("Agent", "haiku_agent", 0, 0, 0, 0),
     agent_type="ork-meter:test-runner", measured_status="partial", measured_input_tokens=1, measured_cache_read_input_tokens=0,
     measured_cache_creation_input_tokens=0, measured_output_tokens=0, measured_assistant_messages=0))
same(ledger.cache_nudge(182340, 1.1396), dict(common("SessionStart", "cache_nudge", 0, 0, 0, 0), context_tokens=182340, est_cache_write_usd=1.1396))
same(ledger.cache_nudge(40000.0, None), dict(common("SessionStart", "cache_nudge", 0, 0, 0, 0), context_tokens=40000))
# The one measured event: no bytes, and est_tokens_avoided is the difference of two measured contexts, never negative.
same(ledger.cache_miss_prevented(184000.0, 18003, "stale_guard"), dict(common("SessionStart", "cache_miss_prevented", 0, 0, 0, 0),
     est_tokens_avoided=165997, context_tokens=184000, next_context_tokens=18003, lever="stale_guard"))
same(ledger.cache_miss_prevented(18003, 184000, "cache_nudge"), dict(common("SessionStart", "cache_miss_prevented", 0, 0, 0, 0),
     context_tokens=18003, next_context_tokens=184000, lever="cache_nudge"))
# A bounded wait: the next call'"'"'s cache read, as a cache read; nothing left the context, so no est_tokens_avoided.
same(ledger.cache_miss_prevented(90500.0, 91200, "ignored", {"ttl_seconds": 300, "requested_sleep_seconds": 400, "waited_seconds": 12.54321}),
     dict(common("Bash", "cache_miss_prevented", 0, 0, 0, 0), context_tokens=90500, next_context_tokens=91200, lever="polling_wait",
          est_cache_read_tokens_avoided=90500, ttl_seconds=300, requested_sleep_seconds=400.0, waited_seconds=12.543))
same(ledger.context_nudge(130000.0), dict(common("UserPromptSubmit", "context_nudge", 0, 0, 0, 0), context_tokens=130000))
same(ledger.policy_fallback("ValueError"), dict(common("Policy", "policy_fallback", 0, 0, 0, 0), reason="ValueError"))
same(ledger.stale_guard(262000.0, 730.9), dict(common("UserPromptSubmit", "stale_guard", 0, 0, 0, 0), context_tokens=262000, idle_minutes=730))
same(ledger.stale_guard_continued(262000, 731), dict(common("UserPromptSubmit", "stale_guard_continued", 0, 0, 0, 0), context_tokens=262000, idle_minutes=731))
# The polling_launch/polling_collect/polling_sleep kinds went with hooks/poll-collect.py. The
# polling runtime (hooks/lib/polling_runtime.py) records one thing: a model call a settled wait
# spared (turn_skipped), with the context that call would have re-read. Everything else it does
# stays in hook telemetry (tests/polling_turn_skipped_regressions.py has the settled/unsettled cases).
assert not any(hasattr(ledger, n) for n in ("polling_launched", "polling_collected", "polling_shortened"))
assert not any(k.startswith("polling_") for k in ledger.KINDS)
same(ledger.turn_skipped("Read", "poll", 61.23456, 90550, 30), dict(common("Read", "turn_skipped", 0, 0, 0, 0), turns=1,
     added_tokens=0, est_output_tokens_avoided=0, source="poll",
     waited_seconds=61.235, context_tokens=90550, est_cache_read_tokens_avoided=90550, requested_sleep_seconds=30.0))
same(ledger.turn_skipped("Bash", "launch", 12, 90550.0), dict(common("Bash", "turn_skipped", 0, 0, 0, 0), turns=1,
     added_tokens=0, est_output_tokens_avoided=0, source="launch",
     waited_seconds=12.0, context_tokens=90550, est_cache_read_tokens_avoided=90550))
same(ledger.turn_skipped("Bash", "launch", 12, None), dict(common("Bash", "turn_skipped", 0, 0, 0, 0), turns=1,
     added_tokens=0, est_output_tokens_avoided=0, source="launch",
     waited_seconds=12.0, context_tokens=0, est_cache_read_tokens_avoided=0))
# Sized from earlier polls of the session (hooks/lib/turn_sizing.py): n calls, each adding A
# and generating O tokens, at context C: n*C + A*n(n-1)/2 re-reads, n*A tokens, n*O output.
same(ledger.turn_skipped("Bash", "poll", 100, 50000, 30, {"turns": 3, "added_tokens": 400, "output_tokens": 120,
                                                           "cadence_seconds": 40.0}),
     dict(common("Bash", "turn_skipped", 0, 0, 0, 0), est_tokens_avoided=1200, turns=3, added_tokens=400,
          est_output_tokens_avoided=360, source="poll", waited_seconds=100.0, context_tokens=50000,
          est_cache_read_tokens_avoided=151200, requested_sleep_seconds=30.0, cadence_seconds=40.0))
assert [k for k, v in ledger.KINDS.items() if ledger.REALISED_FIELD in v.fields] == ["cache_miss_prevented", "turn_skipped"]
same(ledger.context_nudge_accepted(130000, "s-1", "compact"), dict(common("SessionStart", "context_nudge_accepted", 0, 0, 0, 0),
     context_tokens=130000, nudged_session_id="s-1", action="compact"))
same(ledger.cache_nudge(40000, 2), dict(common("SessionStart", "cache_nudge", 0, 0, 0, 0), context_tokens=40000, est_cache_write_usd=2.0))
same(ledger.cache_nudge_accepted(182340, "s-1", 1.1396), dict(common("SessionStart", "cache_nudge_accepted", 0, 0, 0, 0),
     context_tokens=182340, nudged_session_id="s-1", est_cache_write_usd_avoided=1.1396))
same(ledger.cache_nudge_accepted(0, None, None), dict(common("SessionStart", "cache_nudge_accepted", 0, 0, 0, 0),
     context_tokens=0, nudged_session_id=None))
' \
  "stamp: ts and session_id first, then the row unchanged; append writes it sorted, 0600" '
import json, os, re, ledger, session
row = ledger.trimmed("Bash", 1000, 400)
stamped = ledger.stamp(row, "sid-1")
assert list(stamped) == list(ledger.COMMON_FIELDS), list(stamped)
assert re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$", stamped["ts"]) and stamped["session_id"] == "sid-1"
assert {k: v for k, v in stamped.items() if k not in ("ts", "session_id")} == row and "ts" not in row
store = session.Store.for_payload({"scratchpad_dir": os.path.join(os.environ["SCRATCH"], "stamp")})
ledger.append(store, stamped)
assert open(store.ledger_path).read() == json.dumps(stamped, sort_keys=True) + "\n"
assert oct(os.stat(store.ledger_path).st_mode & 0o777) == "0o600"
assert ledger.load(store) == [stamped]
' \
  "KINDS: well formed; every constructor builds exactly its declared kinds and fields" '
import ast, inspect, ledger
assert ledger.ORDER == tuple(ledger.KINDS)
samples = {"trimmed": [("Bash", 9, 1)], "test_filtered": [("Bash", 9, 1)], "deduped": [(9, 1, "h")],
           "recovered": [("Bash", 200)],
           "read_guarded": [(9, 1, "h")], "read_compacted": [(9, 1, "h", 5)], "delta_delivered": [("Bash", 9, 1, 2)], "loop": [("Bash", 3, False), ("Bash", 3, True)],
           "agent": [("ork-meter:explore", {"status": "ok"}), ("ork-meter:explore", None)],
           "cache_nudge": [(40000, 1.0), (40000, None)], "cache_nudge_accepted": [(40000, "s", 1.0), (40000, "s", None)],
           "cache_miss_prevented": [(184000, 18003, "stale_guard"), (61000, 18003, "cache_nudge"),
                                    (90500, 91200, "polling_wait",
                                     {"ttl_seconds": 300, "requested_sleep_seconds": 400, "waited_seconds": 12.5})],
           "context_nudge": [(130000,)], "context_nudge_accepted": [(130000, "s", "clear"), (190000, "s", "compact")],
           "policy_fallback": [("ValueError",)],
           "stale_guard": [(262000, 730)], "stale_guard_continued": [(262000, 731.9)],
           "turn_skipped": [("Bash", "poll", 61.2, 90550, 30), ("Bash", "launch", 12, 90550),
                            ("Bash", "poll", 100, 50000, 30, {"turns": 3, "added_tokens": 400, "output_tokens": 120, "cadence_seconds": 40.0})]}
assert set(samples) == set(k.constructor for k in ledger.KINDS.values()), "a constructor without a sample here"
built = {}
for name, calls in samples.items():
    fn = getattr(ledger, name)
    for args in calls:
        row = fn(*args)
        k = ledger.KINDS[row["kind"]]
        assert k.constructor == name, (name, row["kind"])
        common_count = len(ledger.COMMON_FIELDS) - 2
        assert list(row)[:common_count] == list(ledger.COMMON_FIELDS[2:]), list(row)
        extra = list(row)[common_count:]
        required = [f for f in k.fields if f not in k.optional]
        assert extra[:len(required)] == required and set(extra) <= set(k.fields), (name, extra, k.fields)
        built.setdefault(row["kind"], set()).update(extra)
        if k.counts == "count":   # a sized turn_skipped: the context the spared calls add, turns*added_tokens
            assert row["bytes_before"] == row["bytes_after"] == 0, row
            assert row["est_tokens_avoided"] == row.get("turns", 0) * row.get("added_tokens", 0), row
        if k.counts == "measured" and len(args) < 4:
            assert row["bytes_before"] == row["bytes_after"] == 0 and row["est_tokens_avoided"] == args[0] - args[1] > 0, row
            assert ledger.REALISED_FIELD not in row, row
        if k.counts == "measured" and len(args) == 4:   # a bounded wait: a cache read, nothing left the context
            assert row["bytes_before"] == row["bytes_after"] == row["est_tokens_avoided"] == 0, row
            assert row[ledger.REALISED_FIELD] == args[0] and row["lever"] == "polling_wait", row
for kind, k in ledger.KINDS.items():
    assert k.counts in ("bytes", "count", "measured"), kind
    assert isinstance(k.label, str) and k.label and k.writers and set(k.optional) <= set(k.fields), kind
    assert built.get(kind) == set(k.fields), (kind, built.get(kind), k.fields)
assert [kind for kind, k in ledger.KINDS.items() if k.counts == "measured"] == ["cache_miss_prevented"]
# Nothing else in ledger.py builds a row: every function that calls _row is a declared constructor,
# and every kind it names is in KINDS.
tree = ast.parse(inspect.getsource(ledger))
for fn in [n for n in tree.body if isinstance(n, ast.FunctionDef)]:
    calls = [c for c in ast.walk(fn) if isinstance(c, ast.Call) and getattr(c.func, "id", None) == "_row"]
    if not calls:
        continue
    assert fn.name in samples, "undeclared constructor %s" % fn.name
    for c in calls:
        kinds = [n.value for n in ast.walk(c.args[1]) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        assert kinds and all(k in ledger.KINDS for k in kinds), (fn.name, kinds)
assert not hasattr(ledger, "record"), "ledger.record is gone: rows come from the constructors"
' \
  "hooks: every row comes from a constructor, every kind is written, and KINDS names the right writers" '
import ast, os, re, ledger
constructors = {}
for kind, k in ledger.KINDS.items():
    constructors.setdefault(k.constructor, set()).add(kind)
written = {}
for f in sorted(os.listdir("hooks")) + ["scripts/artifact.py", "scripts/command.py", "hooks/lib/policy.py"]:
    if not f.endswith(".py"):
        continue
    src = open(f if "/" in f else os.path.join("hooks", f)).read()
    # Reading an existing row is valid; constructing or mutating its kind is not.
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Dict):
            assert not any(isinstance(k, ast.Constant) and k.value == "kind" for k in node.keys), f
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store):
            assert not (isinstance(node.slice, ast.Constant) and node.slice.value == "kind"), f
    for arg in re.findall(r"ctx\.record\(\s*([\w.]+)(\(?)", src):
        name, call = arg
        if call:   # ctx.record(ledger.<constructor>(...))
            assert name.startswith("ledger.") and name[len("ledger."):] in constructors, (f, name)
        else:      # ctx.record(row): a row a constructor built earlier in the same hook
            assert re.search(r"\bledger\.(%s)\(" % "|".join(constructors), src), (f, name)
    for name in re.findall(r"\bledger\.(\w+)\(", src):
        if name in constructors:
            for kind in constructors[name]:
                written.setdefault(kind, set()).add(f)
assert set(written) == set(ledger.KINDS), ("kinds no hook writes", set(ledger.KINDS) - set(written), "undeclared", set(written) - set(ledger.KINDS))
for kind, k in ledger.KINDS.items():
    assert written[kind] == set(k.writers), (kind, written[kind], k.writers)
offenders = []
for d in ("hooks", "hooks/lib", "scripts", "tests"):
    for f in sorted(os.listdir(d)):
        p = os.path.join(d, f)
        if os.path.isfile(p) and f != "ledger.test.sh" and ("ledger." + "record(") in open(p, errors="replace").read():
            offenders.append(p)
assert not offenders, offenders
' \
  "summarise: by_kind in ORDER then unknown kinds; totals count byte interventions only, events apart" '
import ledger
rows = [ledger.stamp(r, "s") for r in (
    ledger.loop("Bash", 3, stopped=False), ledger.trimmed("Bash", 21725, 12005), ledger.agent("ork-meter:explore", None),
    ledger.read_guarded(200000, 19000, "h"), ledger.trimmed("Grep", 9000, 8000), ledger.cache_nudge(50000, 1.0),
    ledger.deduped(10240, 900, "h"), ledger.test_filtered("Bash", 4000, 400), ledger.loop("Bash", 6, stopped=True),
    ledger.cache_nudge_accepted(50000, "s0", 1.0))]
rows += [{"kind": "zz_future", "bytes_before": 100, "bytes_after": 20, "est_tokens_avoided": 20},
         {"kind": "aa_marker", "bytes_before": 0, "bytes_after": 0},
         {"kind": 7, "bytes_before": "9", "bytes_after": True}]
s = ledger.summarise(rows)
assert list(s) == ["by_kind", "totals", "note"]
assert list(s["by_kind"]) == ["trim", "test_filter", "dedupe", "read_guard", "haiku_agent", "cache_nudge",
                              "cache_nudge_accepted", "loop_warning", "loop_stop", "aa_marker", "unknown", "zz_future"], list(s["by_kind"])
b = s["by_kind"]
assert b["trim"] == {"count": 2, "bytes_before": 30725, "bytes_after": 20005, "bytes_avoided": 10720,
                     "est_tokens_avoided": (5432 - 3002) + (2250 - 2000), "counts_as": "intervention"}, b["trim"]
assert b["haiku_agent"] == {"count": 1, "bytes_before": 0, "bytes_after": 0, "bytes_avoided": 0, "est_tokens_avoided": 0, "counts_as": "event"}
assert b["zz_future"]["counts_as"] == "intervention" and b["aa_marker"]["counts_as"] == "event" and b["unknown"]["counts_as"] == "event"
interventions = [k for k, v in b.items() if v["counts_as"] == "intervention"]
assert interventions == ["trim", "test_filter", "dedupe", "read_guard", "zz_future"], interventions
t = s["totals"]
assert t["interventions"] == 2 + 1 + 1 + 1 + 1 == 6, t
assert t["events"] == 1 + 1 + 1 + 1 + 1 + 1 + 1 == 7, t
for key in ("bytes_before", "bytes_after", "bytes_avoided", "est_tokens_avoided"):
    assert t[key] == sum(b[k][key] for k in interventions), key
assert t["interventions"] + t["events"] == len(rows) == sum(v["count"] for v in b.values())
assert "estimated" in s["note"] and "not a billing figure" in s["note"]
assert ledger.count(s, "loop_stop") == 1 and ledger.count(s, "nope") == 0
assert ledger.label("trim") == "trim" and ledger.label("zz_future") == "zz_future"
empty = ledger.summarise([])
assert empty["by_kind"] == {} and set(empty["totals"].values()) == {0} and empty["note"] == ledger.NOTE
' \
  "stamp: tool_call_sha256 is the SHA-256 of tool_use_id, only for a non-empty string id (#98)" '
import hashlib, ledger
row = ledger.trimmed("Bash", 1000, 400)
s = ledger.stamp(row, "sid", "toolu_01")
assert s["tool_call_sha256"] == hashlib.sha256(b"toolu_01").hexdigest() and "toolu_01" not in s.values()
assert list(s)[:len(ledger.COMMON_FIELDS)] == list(ledger.COMMON_FIELDS)
for missing in (None, "", 7, ["toolu_01"]):
    assert "tool_call_sha256" not in ledger.stamp(row, "sid", missing), missing
assert "tool_call_sha256" not in ledger.stamp(row, "sid")
' \
  "summarise: a byte row repeating a tool call and kind is a duplicate, left out of every total (#98)" '
import ledger
a, b = (ledger.stamp(ledger.trimmed("Bash", 29999, 23754), "s", i) for i in ("toolu_a", "toolu_b"))
plain = ledger.stamp(ledger.trimmed("Bash", 29999, 23754), "s")
filt = ledger.stamp(ledger.test_filtered("Bash", 4000, 400), "s", "toolu_a")
loops = [ledger.stamp(ledger.loop("Bash", 3, stopped=False), "s", "toolu_a")] * 2
s = ledger.summarise([a, b, dict(a), plain, dict(plain), filt, dict(filt)] + loops)
t = s["totals"]
assert s["by_kind"]["trim"]["count"] == 4, s["by_kind"]["trim"]
assert s["by_kind"]["test_filter"]["count"] == 1 and s["by_kind"]["loop_warning"]["count"] == 2
assert t["duplicate_call_rows"] == 2 and t["duplicate_call_bytes"] == (29999 - 23754) + (4000 - 400), t
assert t["bytes_avoided"] == 4 * (29999 - 23754) + 3600 and t["interventions"] == 5, t
same = ledger.summarise([a, b, plain, dict(plain), filt] + loops)
assert {k: v for k, v in same["totals"].items() if not k.startswith("duplicate")} == \
       {k: v for k, v in t.items() if not k.startswith("duplicate")}
'

# Text and --json agree on a mixed ledger (the bug this fixes: the JSON total counted events as interventions).
mixed="$tmp/mixed/scratchpad"
python3 -I - "$mixed" <<'EOF'
import os, sys
sys.path.insert(0, "hooks/lib")
import json, ledger, session
store = session.Store.for_payload({"scratchpad_dir": sys.argv[1]})
session.write_json(store.session_path, {"session_id": "sid-mixed", "transcript_path": None})
ok = {"status": "ok", "input_tokens": 15, "cache_read_input_tokens": 3000, "cache_creation_input_tokens": 200, "output_tokens": 75, "assistant_messages": 2}
for row in (ledger.trimmed("Bash", 21725, 12005), ledger.trimmed("Read", 45000, 24000), ledger.test_filtered("Bash", 30000, 900),
            ledger.deduped(10240, 1100, "h"), ledger.read_guarded(200000, 19000, "h"), ledger.agent("ork-meter:explore", ok),
            ledger.agent("ork-meter:logs", None), ledger.cache_nudge(182340, 1.1396), ledger.cache_nudge_accepted(182340, "s0", 1.1396),
            ledger.loop("Bash", 3, stopped=False), ledger.loop("Bash", 6, stopped=False), ledger.loop("Bash", 6, stopped=True)):
    ledger.append(store, ledger.stamp(row, "sid-mixed"))
with open(store.ledger_path, "a") as fh:
    fh.write(json.dumps({"kind": "zz_future", "bytes_before": 100, "bytes_after": 20, "est_tokens_avoided": 20}) + "\n")
EOF
export AGREE="$tmp/agree.py"
cat > "$AGREE" <<'EOF'
import json, os, re
def table(text):
    """{day: [tokens saved, saved %, cache re-reads]} for the plugin/day lines, and the total line."""
    lines = text.splitlines()
    start = lines.index(next(l for l in lines if l.startswith("plugin "))) + 2
    out = {}
    for line in lines[start:]:
        m = re.match(r"^(?:Claude Code\s+(\S+)|(total))\s+([\d,]+)\s+(\d+%|-)\s+([\d,]+)$", line)
        if not m:
            break
        out[m.group(1) or m.group(2)] = [int(m.group(3).replace(",", "")), m.group(4), int(m.group(5).replace(",", ""))]
    return out
def share(avoided, before):
    return "%d%%" % round(100.0 * avoided / before) if before > 0 else "-"
def agree(text, o):
    """The text's days and total equal --json's by_day and totals; no ledger kind is named."""
    rows = table(text)
    t = o["estimated"]["totals"]
    days = o["by_day"]
    cache = sum(d["est_cache_read_tokens_avoided"] for d in days)
    assert rows.pop("total") == [t["est_tokens_avoided"], share(t["bytes_avoided"], t["bytes_before"]), cache], (text, t)
    want = {d["day"]: [d["est_tokens_avoided"], share(d["bytes_avoided"], d["bytes_before"]), d["est_cache_read_tokens_avoided"]]
            for d in days}
    assert rows == want, (rows, want)
    assert sum(d["est_tokens_avoided"] for d in days) == t["est_tokens_avoided"]
    assert o["plugin"] == "Claude Code"
    shown = text.lower()
    for kind in o["estimated"]["by_kind"]:
        for name in {kind, kind.replace("_", " ")}:
            assert name.lower() not in shown, (name, text)
    return t
EOF
text=$(python3 scripts/savings.py --scratchpad "$mixed" --no-measure); json=$(python3 scripts/savings.py --scratchpad "$mixed" --no-measure --json)
out=$(TEXT="$text" JSON="$json" python3 -c '
import json, os
exec(open(os.environ["AGREE"]).read())
text, o = os.environ["TEXT"], json.loads(os.environ["JSON"])
t = agree(text, o)
assert (t["interventions"], t["events"]) == (6, 7), t
assert o["haiku_agent_runs"] == 2 and (o["cache_nudges"], o["cache_nudges_accepted"]) == (1, 1), o
assert "Estimated value: $1.14 in cache rewrites avoided" in text, text
assert text.rstrip().endswith(o["heuristic"]) and "estimated" in o["estimated"]["note"]
print("agree")'); status=$?
assert "one session: the text days and total equal --json by_day and totals, no kind named (6 interventions, 7 events)" 'out == "agree"'

allroot="$tmp/allroot"; mkdir -p "$allroot/-p/a" "$allroot/-p/b"
cp -R "$mixed" "$allroot/-p/a/scratchpad"; cp -R "$mixed" "$allroot/-p/b/scratchpad"
text=$(python3 scripts/savings.py --all --scratchpad "$allroot/-p/a/scratchpad" --no-measure)
json=$(python3 scripts/savings.py --all --scratchpad "$allroot/-p/a/scratchpad" --no-measure --json)
out=$(TEXT="$text" JSON="$json" python3 -c '
import json, os
exec(open(os.environ["AGREE"]).read())
t = agree(os.environ["TEXT"], json.loads(os.environ["JSON"]))
assert (t["interventions"], t["events"]) == (12, 14), t
print("agree")'); status=$?
assert "--all: the text days and total equal --json by_day and totals, no kind named (12 interventions, 14 events)" 'out == "agree"'

# Results only (CTO rule, 2026-12-11): a ledger with a line of every kind, rendered as text
# for one session and for --all, names no kind and no kind's label; --json keeps the kinds.
every="$tmp/every/-p/s/scratchpad"
python3 -I - "$every" <<'EOF'
import json, sys
sys.path.insert(0, "hooks/lib")
import cache_reads, ledger, session
store = session.Store.for_payload({"scratchpad_dir": sys.argv[1]})
session.write_json(store.session_path, {"session_id": "sid-every", "transcript_path": None})
with open(store.ledger_path, "a") as fh:
    for n, kind in enumerate(ledger.KINDS):
        fh.write(json.dumps({"kind": kind, "ts": "2026-12-1%dT10:00:00Z" % (n % 2), "session_id": "sid-every",
                             "bytes_before": 4000, "bytes_after": 1000, "est_tokens_avoided": 750,
                             "est_cache_write_usd_avoided": 0.5}) + "\n")
session.write_json(cache_reads.state_path(store), {"v": cache_reads.VERSION, "mark": 0,
                                                   "days": {"2026-12-10": {"trim": 1200}, "2026-12-11": {"dedupe": 300}}})
EOF
out=$(EVERY="$every" python3 -I -c '
import json, os, subprocess, sys
sys.path.insert(0, "hooks/lib")
import ledger
run = lambda *a: subprocess.run([sys.executable, "-I", "-B", "scripts/savings.py", "--no-measure", *a],
                                capture_output=True, text=True, check=True).stdout
d = os.environ["EVERY"]
names = set()
for kind, k in ledger.KINDS.items():
    names |= {kind, kind.replace("_", " "), k.label}
for text in (run("--scratchpad", d), run("--all", "--scratchpad", d)):
    shown = [n for n in sorted(names) if n.lower() in text.lower()]
    assert not shown, (shown, text)
    assert "Cache re-reads avoided: 1,500" in text and "2026-12-10" in text and "2026-12-11" in text, text
o = json.loads(run("--scratchpad", d, "--json"))
assert set(o["estimated"]["by_kind"]) == set(ledger.KINDS), o["estimated"]["by_kind"]
assert [d["day"] for d in o["by_day"]] == ["2026-12-10", "2026-12-11"], o["by_day"]
print("clean")'); status=$?
assert "savings text names no ledger kind or label, for every kind; --json keeps them" 'out == "clean"'

# session-summary.py writes the same summary savings.py renders.
sed -e "s#__SCRATCH__#$mixed#g" -e "s#__TRANSCRIPT__#$TRANSCRIPT#g" tests/fixtures/sessionend.json | bash hooks/py.sh session-summary.py >/dev/null
out=$(python3 -c '
import json, sys
summary = json.load(open(sys.argv[1]))["estimated_tokens_avoided"]
print(summary == json.loads(sys.argv[2])["estimated"])' "$mixed/ork-meter/session-summary.json" "$(python3 scripts/savings.py --scratchpad "$mixed" --no-measure --json)"); status=$?
assert "session-summary.json estimated_tokens_avoided is the same summary as savings --json estimated" 'out == "True"'

pyexpr "docs: the kind table in docs/token-optimization.md matches KINDS" '
import ledger
def table():
    lines = ["| Kind | Counts as | Label | Written by | Fields beyond the common ones |", "|---|---|---|---|---|"]
    for name, k in ledger.KINDS.items():
        required = ", ".join("`%s`" % f for f in k.fields if f not in k.optional)
        optional = ", ".join("`%s`" % f for f in k.optional)
        cell = "; ".join(p for p in (required, optional and "when known: " + optional) if p) or "none"
        lines.append("| `%s` | %s | %s | `ledger.%s` in %s | %s |" % (
            name, {"bytes": "byte intervention", "count": "count-only event", "measured": "measured event"}[k.counts], k.label,
            k.constructor, ", ".join("`%s`" % (w if "/" in w else "hooks/" + w) for w in k.writers), cell))
    return lines
doc = open("docs/token-optimization.md").read().splitlines()
start = [i for i, l in enumerate(doc) if l.startswith("| Kind | Counts as |")]
assert len(start) == 1, "the kind table header must appear once"
got = []
for line in doc[start[0]:]:
    if not line.startswith("|"):
        break
    got.append(line)
want = table()
if got != want:
    raise SystemExit("docs/token-optimization.md kind table is out of date; expected:\n" + "\n".join(want))
' "$PYEXPR_LINES"

[ "$fails" -eq 0 ]
