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
"""

import time

import cache_reads
import features
import savings_publish
import session

EVENTS = ("UserPromptSubmit", "Stop")
LOCAL_PREFIXES = ("/", "!", "#")


def handle(ctx):
    payload, env = ctx.payload, ctx.env
    store = session.Store.existing_for_payload(payload, env)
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
