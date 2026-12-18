"""SessionStart hook: reset state, publish levers, nudge, status.

On every SessionStart it resets the repeat-read index, the loop-guard counters
and delta bases, and writes the active-lever file
(hooks/lib/features.py). On SessionStart it also prunes saved tool output
(hooks/lib/retention.py) and, on startup, per-session state files untouched
for ``features.STATE_PRUNE_SECONDS`` (30 days). It shows the person one
``systemMessage``, results only (never a method, lever or budget), with up
to three lines:

* on startup and resume only: what Ork Meter saved over the last 7 days and
  the dashboard (hooks/lib/savings_line.py), or why savings are off in this
  session (``features.status_line``: the Plus or Enterprise notice, or off by
  the person's settings or the plan's policy); nothing when not connected,
  since the runtime's own line asks the person to connect;
* on startup and resume only: how many project settings it ignored, and in
  which file (hooks/lib/project_env.py);
* the cache-miss nudge when Claude Code reports
  ``prompt_cache_likely_expired`` on a large context (``cache_nudge`` lever;
  Claude Code sends it on ``resume`` and ``fork``).

It logs nudges, and a ``clear`` or ``compact`` start soon after a nudge as
accepted. A ``clear`` start also takes over what the session it replaces
handed on: an expired context that was never re-sent, measured at this
session's first model call (hooks/lib/cache_miss.py). Design: docs/token-optimization.md, "Cache-miss nudge" and
"Savings line". The metering and connect lines stay in hooks/session-start.sh.

At every SessionStart it publishes, within its time budget, every session on
disk whose savings grew since the last sweep, whatever plugin version
recorded them (``savings_publish.sweep``); when one of them still runs an
older version, hooks/session-start.sh asks the person once to run
/reload-plugins in their open sessions, or restart them.

On ``clear`` and ``compact`` it first drops a pending prompt and empties what
trimmed output the context still holds, for the cache re-read count
(hooks/lib/cache_reads.py).

Compaction is covered by SessionStart alone: Claude Code 2.1.302 fires
``SessionStart`` with source ``compact`` after both a manual ``/compact`` and
an automatic compaction, so the state resets once per compaction. The hook is
not on ``PostCompact`` (#268): it reset the store a second time, and the CLI
appends every PostCompact hook's command text to the ``/compact`` result
("Compacted PostCompact [...] completed successfully").
"""

import os
import time

import cache_miss
import cache_reads
import features
import hook
import ledger
import project_env
import retention
import savings_line
import savings_publish
import session

EVENTS = ("SessionStart",)
NUDGE_DIR = "cache-nudges"


def nudge_path(env, session_id):
    """Pending nudges are independent for every originating session."""
    return features.session_state_path(env, NUDGE_DIR, session_id)


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def cache_nudge(ctx, now):
    """The nudge text, or None. Logs the nudge and remembers it for 'accepted'."""
    payload, env = ctx.payload, ctx.env
    if not features.enabled(env, "cache_nudge"):
        return None
    expired = payload.get("prompt_cache_likely_expired")
    tokens = payload.get("context_tokens")
    if expired is not True or not _number(tokens):
        return None
    threshold = features.value(env, "cache_nudge", "tokens")
    if tokens < threshold:
        return None
    usd = payload.get("estimated_cache_write_usd")
    cost = (" Claude Code estimates the cache rewrite at $%.2f." % usd) if _number(usd) else ""
    text = (
        "Ork Meter: this conversation's prompt cache has likely expired, so your next prompt re-sends about %s "
        "tokens at the cache-write rate.%s Cheapest: /clear and restate the task, if you don't need the earlier "
        "context. Or continue and pay it once."
        % ("{:,}".format(int(tokens)), cost)
    )
    ctx.record(ledger.cache_nudge(tokens, usd if _number(usd) else None))
    state = {"ts": now, "session_id": payload.get("session_id"), "context_tokens": int(tokens)}
    if _number(usd):
        state["est_cache_write_usd"] = float(usd)
    path = nudge_path(env, payload.get("session_id"))
    if path:
        session.write_json(path, state)
    return text


def nudge_accepted(ctx, now):
    """A /clear soon after a nudge counts as accepting it (an estimate)."""
    env = ctx.env
    path = nudge_path(env, ctx.payload.get("session_id"))
    if path is None:
        return
    state = session.read_json(path)
    if not isinstance(state, dict):
        return
    sid = ctx.payload.get("session_id")
    if not isinstance(sid, str) or not sid or state.get("session_id") != sid:
        return
    try:
        os.unlink(path)
    except OSError:
        pass
    window = features.value(env, "cache_nudge", "accept_seconds")
    ts = state.get("ts")
    if not _number(ts) or now - ts > window or now < ts:
        return
    usd = state.get("est_cache_write_usd")
    ctx.record(ledger.cache_nudge_accepted(state.get("context_tokens") or 0, state.get("session_id"),
                                           usd if _number(usd) else None))


CONTEXT_NUDGE_DIR = "context-nudges"
# Every hook's per-session state (features.session_state_path), pruned at
# startup once untouched for features.STATE_PRUNE_SECONDS.
STATE_DIRS = (NUDGE_DIR, CONTEXT_NUDGE_DIR, features.STALE_GUARD_DIR, cache_reads.PENDING_DIR,
              cache_miss.STATE_DIR, cache_miss.HANDOFF_DIR)


def context_nudge_accepted(ctx, now, source):
    """A /clear or /compact soon after a context nudge (hooks/context-nudge.py) counts as accepting it, an inference from timing."""
    env = ctx.env
    sid = ctx.payload.get("session_id")
    if session.safe_name(sid) is None or not features.enabled(env, "context_hygiene"):
        return
    path = features.session_state_path(env, CONTEXT_NUDGE_DIR, sid, create=False)
    state = session.read_json(path)
    if not isinstance(state, dict) or state.get("session_id") != sid or state.get("accepted_ts"):
        return
    ts = state.get("ts")
    if not _number(ts) or now < ts or now - ts > features.value(env, "context_hygiene", "accept_seconds"):
        return
    state["accepted_ts"] = now   # one acceptance per nudge
    session.write_json(path, state)
    ctx.record(ledger.context_nudge_accepted(state.get("nudged_at_tokens") or 0, sid, source))


def handle(ctx):
    payload, env = ctx.payload, ctx.env
    ctx.store().reset()
    if ctx.event == "SessionStart" and payload.get("source") in ("clear", "compact"):
        # Nothing trimmed so far is in the context any more: no later prompt
        # re-reads it (hooks/lib/cache_reads.py). First, so it is never lost
        # to the time the rest of this hook takes.
        try:
            cache_reads.on_reset(env, ctx.store(), payload.get("session_id"))
        except Exception:
            pass   # the rest of this hook still runs
    try:
        features.write_features_file(env, session_id=payload.get("session_id"))
    except OSError:
        pass
    if ctx.event != "SessionStart":
        return None
    # Saved tool output of other sessions past its age or over the size cap
    # (hooks/lib/retention.py); time-bounded and never raises.
    retention.at_session_start(ctx)
    now = time.time()
    source = payload.get("source")
    version = features.plugin_version(env)
    if source == "startup":
        features.prune_session_state(env, STATE_DIRS, now)
        # Savings files the runtime uploads: old ones go.
        savings_publish.prune(env, now)
    # Every session on disk whose savings grew since the last sweep, whatever
    # version recorded them: a session opened before an update still runs
    # the old hooks, and those up to 0.5.10 never publish.
    savings_publish.sweep(env, version, time.monotonic() + min(0.75, ctx.remaining() / 2), now=now)
    if source == "startup":
        # Cache re-reads held back for an older runtime, once one reads them.
        savings_publish.backfill_cache_reads(env, version, time.monotonic() + min(0.5, ctx.remaining() / 3))
    messages = []
    if source in ("startup", "resume"):
        # What Ork Meter saved, after the publishing above so it counts the
        # sessions just published; or why savings are off in this session.
        line = features.status_line(env) or savings_line.line(
            env, now, time.monotonic() + min(0.4, ctx.remaining() / 2), time.monotonic, payload)
        if line:
            messages.append(line)
        ignored = project_env.notice(getattr(ctx, "ignored_project_settings", ()))
        if ignored:
            messages.append(ignored)
    if source == "clear":
        nudge_accepted(ctx, now)
        try:
            # An expired context the session before this clear never re-sent
            # is measured at this one's first model call (hooks/lib/cache_miss.py).
            cache_miss.on_start(env, payload, now)
        except Exception:
            pass
    if source in ("clear", "compact"):
        context_nudge_accepted(ctx, now, source)
    nudge = cache_nudge(ctx, now)
    if nudge:
        messages.append(nudge)
    if messages:
        return hook.system_message("\n".join(messages))
    return None
