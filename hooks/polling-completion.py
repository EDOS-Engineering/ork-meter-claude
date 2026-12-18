"""Automatic native completion collection, under the existing trim policy.

Each model call a settled wait made unnecessary (polling_runtime.handle's
``settled``) is one ``turn_skipped`` ledger line, with the context that call
would have read again: the conversation's, or the subagent's own when the
tool call was a subagent's and its transcript is where Claude Code keeps it.
An unknown context is recorded as 0, never guessed.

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

EVENTS = ('UserPromptSubmit', 'PostToolBatch', 'PreToolUse', 'PostToolUse', 'PostToolUseFailure')
FEATURE = 'trim'
BUDGET = 271
MEASURE_SECONDS = 0.5
AGENT_ID = re.compile(r'[A-Za-z0-9_-]{1,64}\Z')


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
        ctx.record(ledger.turn_skipped(tool, source, waited_seconds, context_tokens(ctx.payload), requested_sleep_seconds))

    def bounded(requested_sleep_seconds, waited_seconds, timeout_seconds, began):
        try:
            polling_cache.on_bounded(ctx.store().path, ctx.payload, requested_sleep_seconds, waited_seconds,
                                     timeout_seconds, began, time.monotonic()+MEASURE_SECONDS)
        except Exception:
            pass   # the poll's own reply still goes out
    prevented(ctx)
    return polling_runtime.handle(ctx, settled=settled, bounded=bounded)
