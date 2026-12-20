"""Automatic native completion collection, under the existing trim policy.

Each settled wait (polling_runtime.handle's ``settled``) is one
``turn_skipped`` ledger line for the model calls it made unnecessary, sized
from the session's own earlier polls (hooks/lib/turn_sizing.py), with the
context those calls would have read again: the conversation's, or the
subagent's own when the tool call was a subagent's and its transcript is
where Claude Code keeps it. An unknown context is recorded as 0, never
guessed.

A poll whose requested sleep the runtime bounded (``bounded``) may have kept
the next model call inside the prompt cache's lifetime. That is left pending
and settled on this hook's later events (and on Stop, hooks/cache-reads.py)
once the transcript shows the next call: a call that read the conversation
back from the cache is one ``cache_miss_prevented`` line
(hooks/lib/polling_cache.py).
"""
import os
import re
import time

import ledger
import measure
import polling_cache
import polling_runtime
import turn_sizing

EVENTS = ('UserPromptSubmit', 'PostToolBatch', 'PreToolUse', 'PostToolUse', 'PostToolUseFailure')
FEATURE = 'trim'
BUDGET = 271
MEASURE_SECONDS = 0.5
SIZE_SECONDS = 1.5
AGENT_ID = re.compile(r'[A-Za-z0-9_-]{1,64}\Z')


def transcript(payload):
    """(the transcript the tool call's model calls are in, whether they are a
    subagent's), or (None, False)."""
    path = payload.get('transcript_path')
    if not isinstance(path, str) or not path:
        return None, False
    agent = payload.get('agent_id')
    if isinstance(agent, str) and agent:
        if not AGENT_ID.match(agent):
            return None, False
        return os.path.join(os.path.splitext(path)[0], 'subagents', 'agent-'+agent+'.jsonl'), True
    return path, False


def size(ctx, source, waited_seconds, requested_sleep_seconds):
    """turn_sizing.size from the session's own earlier polls: those the
    runtime did not hold (no wait receipt). Unsized on any doubt."""
    try:
        path, sidechain = transcript(ctx.payload)
        root = os.path.join(ctx.store().path, 'polling', polling_runtime.identity(
            ctx.payload.get('transcript_path', ctx.payload.get('session_id'))))

        def absorbed(tool_use_id):
            return isinstance(tool_use_id, str) and os.path.exists(
                os.path.join(root, 'wait-'+polling_runtime.identity(tool_use_id)+'.json'))
        seconds = min(SIZE_SECONDS, max(0.0, ctx.remaining()-1.0))
        past = turn_sizing.history(path, sidechain, absorbed, time.monotonic()+seconds) if path and seconds > 0 else None
        return turn_sizing.size(source, waited_seconds, requested_sleep_seconds, past)
    except Exception:
        return dict(turn_sizing.UNSIZED)


def context_tokens(payload):
    """The context a spared model call would have re-read, or 0 when unknown."""
    path = payload.get('transcript_path')
    if not isinstance(path, str) or not path:
        return 0
    deadline = time.monotonic()+MEASURE_SECONDS
    agent = payload.get('agent_id')
    if isinstance(agent, str) and agent:
        if not AGENT_ID.match(agent):
            return 0
        # <session>.jsonl -> <session>/subagents/agent-<id>.jsonl
        path = os.path.join(os.path.splitext(path)[0], 'subagents', 'agent-'+agent+'.jsonl')
        return measure.context_tokens(path, deadline) or 0
    turn = measure.last_turn(path, deadline)
    return turn['tokens'] if turn else 0


def prevented(ctx):
    """Record each bounded sleep that, as measured, kept the next model call
    inside the prompt cache's lifetime. Never raises."""
    try:
        for found in polling_cache.settle(ctx.store().path, ctx.payload, time.monotonic()+MEASURE_SECONDS):
            ctx.record(ledger.cache_miss_prevented(found['cache_read_tokens'], found['prompt_tokens'], 'polling_wait',
                                                   wait=found))
    except Exception:
        pass


def handle(ctx):
    def settled(source, waited_seconds, requested_sleep_seconds):
        tool = ctx.payload.get('tool_name') if ctx.payload.get('tool_name') in ('Bash', 'Read') else 'Bash'
        sizing = size(ctx, source, waited_seconds, requested_sleep_seconds)
        ctx.record(ledger.turn_skipped(tool, source, waited_seconds, context_tokens(ctx.payload), requested_sleep_seconds,
                                       sizing))
        path, sidechain = transcript(ctx.payload)
        turn_sizing.remember(ctx.store(), ledger.sha256_hex(str(ctx.payload.get('tool_use_id', ''))), path, sidechain,
                             sizing['turns'], sizing['added_tokens'])

    def bounded(requested_sleep_seconds, waited_seconds, timeout_seconds, began):
        try:
            polling_cache.on_bounded(ctx.store().path, ctx.payload, requested_sleep_seconds, waited_seconds,
                                     timeout_seconds, began, time.monotonic()+MEASURE_SECONDS)
        except Exception:
            pass   # the poll's own reply still goes out
    prevented(ctx)
    return polling_runtime.handle(ctx, settled=settled, bounded=bounded)
