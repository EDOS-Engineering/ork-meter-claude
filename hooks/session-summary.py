"""SessionEnd hook: delete delta bases, apply tool-output retention
(hooks/lib/retention.py), publish levers and the session's savings totals for
the runtime to upload (hooks/lib/savings_publish.py), and write the session's
savings summary.

Writes the session store's ``session-summary.json`` (0600): the ledger summary
(``ledger.summarise``, estimates) and the session's measured token usage from
the transcript (hooks/lib/measure.py). SessionEnd hooks share a 1.5-second
budget, so the scan stops after one second and says ``partial``;
``scripts/savings.py`` can finish it later.

When the session ends because it is being cleared (reason ``clear``), it
first hands on an expired context that was never re-sent, for the session
that replaces it to measure (hooks/lib/cache_miss.py). A session that
replaced a cleared one settles its measured saving here too, when its first
model call reached the transcript after its Stop hooks had run, and so does
a sleep the polling runtime bounded (hooks/lib/polling_cache.py).
"""

import json
import time

import cache_miss
import features
import circuit
import ledger
import measure
import polling_cache
import retention
import session

EVENTS = ("SessionEnd",)


def build(payload, store, deadline, env=None):
    scan = ledger.scan(store)
    estimated = ledger.summarise(scan["rows"])
    gaps = store.accounting_gaps()
    if gaps or scan["status"] != "ok":
        estimated["totals"]["net_bytes_avoided"] = None
        estimated["totals"]["est_net_tokens_avoided"] = None
    measured = measure.measure_transcript(payload.get("transcript_path"), deadline)
    return {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "session_id": payload.get("session_id"),
        "reason": payload.get("reason"),
        "transcript_path": payload.get("transcript_path"),
        "features": features.enabled_features(env),
        "estimated_tokens_avoided": estimated,
        "measured_from_transcript": measured,
        "accounting_gaps": gaps,
        "accounting_status": "partial" if gaps else scan["status"],
        "ledger_read_issues": scan["issues"],
    }


def handle(ctx):
    deadline = time.monotonic() + min(1.0, ctx.remaining())
    if ctx.payload.get("reason") == "clear":
        try:
            # First: the session that replaces this one starts at once.
            cache_miss.on_clear(ctx.env, ctx.payload, time.time(), time.monotonic() + min(0.3, ctx.remaining() / 3))
        except Exception:
            pass
    try:
        # A session that replaced a cleared one and ends now: its first model
        # call may have reached the transcript only after its Stop hooks ran,
        # and no later prompt will ask again (hooks/lib/cache_miss.py).
        settled = cache_miss.settle(ctx.env, ctx.payload, time.monotonic() + min(0.3, ctx.remaining() / 3))
        if settled:
            ctx.record(ledger.cache_miss_prevented(settled["tokens"], settled["sent"], settled["lever"]))
            ctx.commit_records(True)   # in the ledger before the totals below are published
    except Exception:
        pass
    try:
        # Likewise a sleep the polling runtime bounded whose next call was the
        # session's last (hooks/lib/polling_cache.py).
        for found in polling_cache.settle(ctx.store().path, ctx.payload, time.monotonic() + min(0.2, ctx.remaining() / 4)):
            ctx.record(ledger.cache_miss_prevented(found["cache_read_tokens"], found["prompt_tokens"], "polling_wait",
                                                   wait=found))
        ctx.commit_records(True)
    except Exception:
        pass
    # Delta bases are full copies of tool output, useful only while the
    # conversation is live; a resumed session starts with none (reset on
    # SessionStart). Delete them first, whatever the lever setting.
    try:
        ctx.store().forget_delta_bases()
    except (OSError, ValueError):
        pass
    # Saved tool output: this session's on clear/logout, everyone's past its
    # retention (hooks/lib/retention.py). Bounded; never raises.
    retention.at_session_end(ctx)
    try:
        features.write_features_file(ctx.env, session_id=ctx.payload.get("session_id"), ended=True)
    except OSError:
        pass
    # The session's final savings totals, for the runtime to upload
    # (hooks/lib/savings_publish.py); before the transcript scan, which may
    # use up the shared SessionEnd budget.
    ctx.publish_savings(force=True)
    store = ctx.store()
    summary = build(ctx.payload, store, deadline, env=ctx.env)
    summary["session_policy_sha256"] = ctx.session_policy_sha256
    summary["policy_sha256"] = ctx.policy_sha256
    summary["reducer_health"] = circuit.state(store)
    session.write_private(store.summary_path, json.dumps(summary, indent=2, sort_keys=True) + "\n")
    return None
