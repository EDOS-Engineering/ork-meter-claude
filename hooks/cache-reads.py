"""UserPromptSubmit and Stop hook: count the cache re-reads trimmed output avoided.

Every user prompt makes at least one model call that re-reads the whole
context, so the trims still in it are each spared one more read
(hooks/lib/cache_reads.py). The prompt is only marked pending here; what was
held when it arrived is added to its day's ``est_cache_read_tokens_avoided``
once a model call is proven: by a tool hook (``hook.PROOF_EVENTS``), by Stop,
or by the next prompt, all here or in ``hook.run``. A compaction or clear
first (hooks/trim-session.py) drops it. The session's savings file is then
republished at most once a minute (hooks/lib/savings_publish.py, which holds
the figure back until the runtime reads it).

A prompt is not marked when nothing is held, when the stale-context guard
holds it (no model call follows), or when it opens with ``/``, ``!`` or
``#``: a built-in command, a shell command or a memory note may not reach the
model, and the figure stays a minimum. Only that opening character is looked
at, never the prompt. No lever: this is accounting, and it changes nothing
the model sees. Files only, no reply.

The same two events settle the one cache saving that is measured
(hooks/lib/cache_miss.py): a conversation whose prompt cache had expired was
cleared before any request re-sent it, and the conversation that replaced it
has now made its first model call. The difference between the two contexts
is recorded as ``cache_miss_prevented``, once. A prompt that follows the
cache-miss nudge is noted too, since from then on the nudge counts for
nothing.

Stop also settles a sleep the polling runtime bounded
(hooks/lib/polling_cache.py) when the call after it was the turn's last, so
no polling-completion event follows to settle it: a next call that read the
conversation back from the prompt cache is ``cache_miss_prevented`` too.
"""

import time

import cache_miss
import cache_reads
import features
import ledger
import polling_cache
import savings_publish
import session

EVENTS = ("UserPromptSubmit", "Stop")
LOCAL_PREFIXES = ("/", "!", "#")


def expired_context(ctx):
    """Record an expired context that was cleared and never re-sent, once the
    next conversation's first model call says how much smaller it was."""
    if ctx.event == "UserPromptSubmit":
        cache_miss.on_prompt(ctx.env, ctx.payload, time.time())
    settled = cache_miss.settle(ctx.env, ctx.payload, time.monotonic() + ctx.remaining() * 0.3)
    if settled:
        ctx.record(ledger.cache_miss_prevented(settled["tokens"], settled["sent"], settled["lever"]))


def bounded_wait(ctx, store):
    """On Stop, record a bounded sleep the turn's last call settled."""
    for found in polling_cache.settle(store.path, ctx.payload, time.monotonic() + ctx.remaining() * 0.3):
        ctx.record(ledger.cache_miss_prevented(found["cache_read_tokens"], found["prompt_tokens"], "polling_wait",
                                               wait=found))


def handle(ctx):
    payload, env = ctx.payload, ctx.env
    try:
        expired_context(ctx)
    except Exception:
        pass   # the re-read count below still runs
    store = session.Store.existing_for_payload(payload, env)
    if store is not None and ctx.event == "Stop":
        try:
            bounded_wait(ctx, store)
        except Exception:
            pass   # the re-read count below still runs
    if store is None or not store.has_ledger():
        return None
    # Stop, or a new prompt: the pending prompt's turn reached the model.
    changed = bool(cache_reads.credit(env, payload, store))
    if ctx.event == "UserPromptSubmit":
        prompt = payload.get("prompt")
        if (isinstance(prompt, str) and not prompt.lstrip().startswith(LOCAL_PREFIXES)
                and not features.stale_guard_holds(env, payload, time.monotonic() + ctx.remaining() * 0.5)):
            cache_reads.on_prompt(env, store, payload.get("session_id"))
    if changed:
        savings_publish.publish(env, store, payload.get("session_id"), features.plugin_version(env))
    return None
