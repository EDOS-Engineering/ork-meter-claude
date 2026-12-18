"""Print what Ork Meter saved for a session: estimated tokens saved, the
share of the handled tool output that was saved, cache re-reads avoided and
any estimated value, split by plugin and by day, next to the session's
measured usage, each labelled.

The text report shows results only (CTO rule, 2026-12-11): never a ledger
kind or a technique's name. ``--json`` keeps the ledger's kinds as data.

Usage:
  savings.py --session <session-id>      find the session's store (scratchpad or tempdir fallback)
  savings.py --scratchpad <dir>          use this scratchpad directory
  savings.py --all [--scratchpad <dir>]  aggregate every session found (both layouts)
  savings.py ... --json                  machine-readable output

Reads only local files from the session store (hooks/lib/session.py):
``savings.jsonl`` (estimates), ``cache-reads.json`` (cache re-reads avoided),
``session.json`` (the transcript path) and ``session-summary.json``. Sends
nothing.
"""

import argparse
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hooks/lib"))

import cache_reads  # noqa: E402
import ledger    # noqa: E402
import measure   # noqa: E402
import policy    # noqa: E402
import session   # noqa: E402

HEURISTIC = ("Estimated with a 4-bytes-per-token heuristic from avoided tool-output bytes. "
             "Not measured by the model's tokenizer and not a billing figure.")
COLUMNS = "%-12s %-10s %14s %8s %23s"
PLUGIN = "Claude Code"
DAY = re.compile(r"\d{4}-\d\d-\d\d\Z")
UNDATED = "undated"
SHARE_NOTE = "Saved % is the share of the tool output Ork Meter handled that was kept out of Claude's context."


def load_session(store, measure_live=True):
    scan = ledger.scan(store)
    rows = scan["rows"]
    stored = session.read_json(store.summary_path)
    measured = None
    if isinstance(stored, dict) and isinstance(stored.get("measured_from_transcript"), dict):
        measured = stored["measured_from_transcript"]
    info = store.session_info()
    transcript = info.get("transcript_path")
    if measure_live:
        # Resumed sessions can grow after a successful summary was written.
        measured = (measure.measure_transcript(transcript) if transcript else
                    measure.unavailable("no transcript path recorded for this session yet"))
    if measured is None:
        measured = measure.unavailable("no transcript path recorded for this session yet")
    return {"session_id": info.get("session_id"), "rows": rows, "measured": measured,
            "cache_read_days": add_days(cache_read_days(store), realised_days(rows)),
            "accounting_gaps": store.accounting_gaps(), "ledger_coverage": scan["status"],
            "ledger_read_issues": scan["issues"], "policy": policy.report(store, os.environ, rows)}


def cache_read_days(store):
    """``{day: tokens}``: the cache re-reads avoided this session's store has
    counted (hooks/lib/cache_reads.py), read without changing the file."""
    data = session.read_json(cache_reads.state_path(store))
    days = data.get("days") if isinstance(data, dict) and data.get("v") == cache_reads.VERSION else None
    out = {}
    for day, kinds in (days.items() if isinstance(days, dict) else ()):
        if isinstance(day, str) and DAY.match(day) and isinstance(kinds, dict):
            tokens = sum(n for n in kinds.values() if type(n) is int and 0 <= n <= cache_reads.MAX_TOKENS)
            if tokens:
                out[day] = tokens
    return out


def realised_days(rows):
    """``{day: tokens}``: the re-reads of the model calls the session was
    spared outright (``ledger.realised_cache_reads``), which its ledger lines
    carry themselves."""
    return {day: sum(kinds.values()) for day, kinds in ledger.realised_cache_reads(rows).items()}


def add_days(*days):
    total = {}
    for one in days:
        for day, tokens in one.items():
            total[day] = total.get(day, 0) + tokens
    return total


def day_of(row):
    ts = row.get("ts")
    return ts[:10] if isinstance(ts, str) and DAY.match(ts[:10]) else UNDATED


def by_day(rows, cache_days):
    """One entry per UTC day: the estimated tokens saved, the bytes handled
    and saved, and the cache re-reads avoided. Duplicates are left out first,
    as in ``ledger.summarise``, so the days add up to its totals."""
    counted, _ = ledger.split_duplicates(rows)
    groups = {}
    for row in counted:
        groups.setdefault(day_of(row), []).append(row)
    days = sorted(set(groups) | set(cache_days), key=lambda d: (d == UNDATED, d))
    out = []
    for day in days:
        totals = ledger.summarise(groups.get(day, []))["totals"]
        out.append({"day": day, "est_tokens_avoided": totals["est_tokens_avoided"],
                    "bytes_before": totals["bytes_before"], "bytes_avoided": totals["bytes_avoided"],
                    "est_cache_read_tokens_avoided": cache_days.get(day, 0)})
    return out


def share(avoided, before):
    return "%d%%" % round(100.0 * avoided / before) if before > 0 else "-"


def measured_total(sessions):
    """The sessions' measurements added up; unavailable when none had one."""
    total = {"status": "ok", "assistant_messages": 0, "prompt_tokens": 0, "sessions_measured": 0,
             "sessions_total": len(sessions), "sessions_partial": 0, "sessions_unavailable": 0}
    for k in measure.USAGE_KEYS:
        total[k] = 0
    for s in sessions:
        m = s["measured"]
        if m.get("status") == "partial":
            total["sessions_partial"] += 1
        elif m.get("status") != "ok":
            total["sessions_unavailable"] += 1
        if m.get("status") in ("ok", "partial"):
            total["sessions_measured"] += 1
            total["assistant_messages"] += int(m.get("assistant_messages", 0))
            total["prompt_tokens"] += int(m.get("prompt_tokens", 0))
            for k in measure.USAGE_KEYS:
                total[k] += int(m.get(k, 0))
    if total["sessions_measured"] == 0:
        return measure.unavailable("no session had a readable transcript")
    if total["sessions_partial"] or total["sessions_unavailable"]:
        total["status"] = "partial"
    return total


def fmt(n):
    return "{:,}".format(int(n))


def print_table(summary, days):
    """The headline, then one line per plugin and day, then the total. Results
    only: no ledger kind is ever a label here."""
    t = summary["totals"]
    cache = sum(d["est_cache_read_tokens_avoided"] for d in days)
    print("Estimated tokens saved (gross, before recovered output): %s (%s of the tool output handled). "
          "Cache re-reads avoided: %s (a minimum)."
          % (fmt(t["est_tokens_avoided"]), share(t["bytes_avoided"], t["bytes_before"]), fmt(cache)))
    header = COLUMNS % ("plugin", "day", "tokens saved", "saved %", "cache re-reads avoided")
    print(header)
    print("-" * len(header))
    for d in days:
        print(COLUMNS % (PLUGIN, d["day"], fmt(d["est_tokens_avoided"]), share(d["bytes_avoided"], d["bytes_before"]),
                         fmt(d["est_cache_read_tokens_avoided"])))
    print(COLUMNS % ("total", "", fmt(t["est_tokens_avoided"]), share(t["bytes_avoided"], t["bytes_before"]), fmt(cache)))
    print(SHARE_NOTE)


def print_measured(measured):
    status = measured.get("status")
    if status in ("ok", "partial"):
        print("Measured from transcript%s: %s assistant messages; input %s, cache read %s, cache creation %s, "
              "output %s tokens (prompt tokens = %s)."
              % (" (partial measurement)" if status == "partial" else "", fmt(measured.get("assistant_messages", 0)),
                 fmt(measured.get("input_tokens", 0)), fmt(measured.get("cache_read_input_tokens", 0)),
                 fmt(measured.get("cache_creation_input_tokens", 0)), fmt(measured.get("output_tokens", 0)),
                 fmt(measured.get("prompt_tokens", 0))))
    else:
        print("Measured from transcript: unavailable (%s)." % measured.get("reason", "unknown"))


def print_value(rows):
    """Estimated value where the records carry one: cache rewrites avoided when
    a large conversation was cleared after the advice (Claude Code's own
    estimate)."""
    usd = sum(float(r.get("est_cache_write_usd_avoided", 0) or 0) for r in rows
              if r.get("kind") == "cache_nudge_accepted")
    if usd > 0:
        print("Estimated value: $%.2f in cache rewrites avoided (Claude Code's own estimate)." % usd)


def print_not_resent(rows):
    """Prompt-cache misses prevented, from token counts the API reported. A
    conversation cleared after its prompt cache expired, and the tokens that
    were therefore never sent again, beside the estimate and never added into
    it. A sleep the polling runtime cut short, after which the next model call
    read the conversation back from the cache instead of writing it again:
    those cache reads are already among the cache re-reads above."""
    cleared, kept = [0, 0], [0, 0]
    for row in rows:
        if row.get("kind") != "cache_miss_prevented":
            continue
        if row.get("lever") == "polling_wait":
            tokens = row.get(ledger.REALISED_FIELD)
            if type(tokens) is int and tokens > 0:
                kept[0], kept[1] = kept[0] + 1, kept[1] + tokens
        elif type(row.get("est_tokens_avoided")) is int and row["est_tokens_avoided"] > 0:
            cleared[0], cleared[1] = cleared[0] + 1, cleared[1] + row["est_tokens_avoided"]
    if cleared[0]:
        print("Expired conversations cleared before being sent again: %d, %s tokens never re-sent "
              "(measured from token usage, not estimated)." % (cleared[0], fmt(cleared[1])))
    if kept[0]:
        print("Long sleeps cut short inside the prompt cache's lifetime: %d; the next call read %s tokens from the "
              "cache instead of writing them again (measured from token usage; among the cache re-reads above)."
              % (kept[0], fmt(kept[1])))


def print_recovered(summary):
    recovered = ledger.count(summary, "recovery")
    if recovered:
        print("Recovered output: %d requests returned %s bytes, already taken off the net figure." %
              (recovered, fmt(summary["by_kind"]["recovery"]["bytes_after"])))


def render(as_json, title, summary, measured, fields, rows, cache_days, events=False):
    """Print one report from the one ledger summary: as JSON (``fields``, the
    summary as ``estimated``, the split by day, the measurement), or as text:
    the results by plugin and day, the measurement and, with ``events``, any
    estimated value. The estimate's label, ``HEURISTIC``, is added here and
    nowhere else."""
    days = by_day(rows, cache_days)
    incomplete = fields.get("accounting_status") not in (None, "ok")
    if incomplete:
        summary = dict(summary, totals=dict(summary["totals"], net_bytes_avoided=None, est_net_tokens_avoided=None))
    if as_json:
        print(json.dumps(dict(fields, estimated=summary, measured=measured, heuristic=HEURISTIC,
                              plugin=PLUGIN, by_day=days),
                         indent=2, sort_keys=True))
        return
    print(title)
    pin = fields.get("policy")
    if isinstance(pin, dict):
        if pin["status"] == "pinned":
            print("Session optimization policy: %s; %d effective configurations observed in recorded rows." %
                  (pin["session_policy_sha256"][:12], len(pin["observed_policy_sha256"])))
        else:
            print("Session optimization policy: unavailable (%s)." % pin["reason"])
        health = pin.get("reducer_health", {})
        disabled = [entry["scope"] for entry in health.get("entries", []) if entry.get("disabled")]
        if disabled:
            print("Savings paused after repeated errors in %d place%s this session: output there arrives in full, "
                  "and the full output can still be recovered." % (len(disabled), "" if len(disabled) == 1 else "s"))
        if health.get("status") == "partial":
            print("Diagnostics are incomplete; where unsure, output arrives in full.")
    print_table(summary, days)
    duplicates = summary["totals"].get("duplicate_call_rows", 0)
    if duplicates:
        print("Duplicate rows: %d records repeat a tool call already counted "
              "(%s bytes); left out of the table and totals." %
              (duplicates, fmt(summary["totals"].get("duplicate_call_bytes", 0))))
    if incomplete:
        if fields.get("accounting_gap_count"):
            print("Accounting incomplete: %d invocations could not persist every stage; estimates cover recorded stages only." %
                  fields["accounting_gap_count"])
        else:
            print("Accounting incomplete: ledger read coverage is %s; estimates cover valid rows only." %
                  fields.get("ledger_coverage", "partial"))
        print("Net estimate after recovered output: unavailable (partial accounting).")
    else:
        totals = summary["totals"]
        print("Net estimate after recovered output: %s bytes, %g estimated tokens (bytes/4)." %
              (fmt(totals["net_bytes_avoided"]), totals["est_net_tokens_avoided"]))
    print_recovered(summary)
    print_not_resent(rows)
    if events:
        print_value(rows)
    print_measured(measured)
    print(HEURISTIC)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--session", help="session id (found in the scratchpad layout or the tempdir fallback)")
    parser.add_argument("--scratchpad", help="scratchpad directory of the session")
    parser.add_argument("--all", action="store_true", help="aggregate every session found")
    parser.add_argument("--json", action="store_true", help="print JSON instead of a table")
    parser.add_argument("--no-measure", action="store_true", help="don't scan transcripts; use stored summaries only")
    args = parser.parse_args(argv)
    env = os.environ

    store = session.Store.for_scratchpad(args.scratchpad) if args.scratchpad else None
    if store is None and args.session:
        store = session.Store.find(args.session, env)
        if store is None:
            print("No scratchpad found for session %s under %s." % (
                args.session, ", ".join(session.scratchpad_roots(env) + session.fallback_roots(env))))
            return 1
    if store is None and not args.all:
        parser.error("give --session <id>, --scratchpad <dir> or --all")

    if args.all:
        # <root>/<project>/<session>/scratchpad: --scratchpad limits --all to its root
        roots = None
        if args.scratchpad:
            roots = [os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(args.scratchpad))))]
        sessions = [load_session(s, measure_live=not args.no_measure) for s in session.Store.all(env, roots)]
        rows = [row for s in sessions for row in s["rows"]]
        gaps = [gap for s in sessions for gap in s["accounting_gaps"]]
        read_issues = sum(len(s["ledger_read_issues"]) for s in sessions)
        render(args.json, "Ork Meter savings, all sessions found (%d with local records)" % len(sessions),
               ledger.summarise(rows), measured_total(sessions), {"sessions": len(sessions),
               "accounting_gap_count": len(gaps), "ledger_read_issue_count": read_issues,
               "accounting_status": "partial" if gaps or read_issues else "ok",
               "session_policies": [{"session_id": s["session_id"], **s["policy"]} for s in sessions]},
               rows, add_days(*(s["cache_read_days"] for s in sessions)))
        return 0

    one = load_session(store, measure_live=not args.no_measure)
    summary = ledger.summarise(one["rows"])
    render(args.json,
           "Ork Meter savings, this session%s" % ((" (%s)" % one["session_id"]) if one["session_id"] else ""),
           summary, one["measured"],
           {"session_id": one["session_id"],
            "policy": one["policy"],
            "accounting_gap_count": len(one["accounting_gaps"]),
            "ledger_coverage": one["ledger_coverage"],
            "ledger_read_issues": one["ledger_read_issues"],
            "accounting_status": "partial" if one["accounting_gaps"] else one["ledger_coverage"],
            "haiku_agent_runs": ledger.count(summary, "haiku_agent"),
            "recovery_requests": ledger.count(summary, "recovery"),
            "cache_nudges": ledger.count(summary, "cache_nudge"),
            "cache_nudges_accepted": ledger.count(summary, "cache_nudge_accepted")},
           one["rows"], one["cache_read_days"], events=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
