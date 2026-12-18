"""A prompt-cache miss the polling runtime's bound prevented, measured from the transcript.

A model that polls a running task often asks for a long sleep first
(``sleep 400; tail -5 build.log``). The polling runtime replaces that sleep
with a wait for the task's completion receipt, bounded by ``WINDOW`` (270 s)
from the request that issued it (hooks/lib/polling_runtime.py). When the
sleep would have outlasted the prompt cache's lifetime, the request after it
would have found the conversation's cache expired and written the whole
context to the cache again. This module credits that only when it can be
measured, in two steps:

1. ``on_bounded`` (PreToolUse, the bounded poll). The counterfactual: the
   seconds from the last model call's transcript line to the poll, plus the
   sleep as the host would have run it (never past the call's Bash timeout),
   must exceed the cache lifetime the conversation was last written with
   (``measure.last_turn``: 300 s or 3600 s, and 3600 s when unknown). The
   last call's line is written after its request started, so the gap is a
   minimum. When it does, a *pending* file records the wait's end, the
   lifetime and the prefix the last call left in the cache.
2. ``settle`` (every later polling-completion event, Stop through
   hooks/cache-reads.py, and SessionEnd through hooks/session-summary.py:
   Claude Code 2.1.280 on Linux runs Stop before the turn's last reply
   reaches the transcript). Once the transcript holds the first model call made
   after the wait (``measure.call_after``), the miss was prevented when that
   call read at least the last call's cached prefix back from the cache. A
   call that read less missed the conversation's cache (a read of only the
   system prompt, which other sessions keep warm, is not a hit), and one that
   read nothing missed outright: neither is credited. The credit is that
   call's ``cache_read_input_tokens``: what it would otherwise have written
   again.

Each pending file is claimed by renaming it, so one bound settles once
whichever hook gets there first. Each model call is credited once
(``CREDITED``, by the SHA-256 of its message id), so two bounded polls in one
batch credit their one next call once. Pending files older than
``MAX_PENDING_SECONDS`` are dropped. State is numbers and hashes only, in
``DIRECTORY`` of the session store. Every function is fail-open: on any
doubt it credits nothing.
"""

import hashlib
import json
import os
import re
import time

import measure
import session

DIRECTORY = "polling-cache"
CREDITED = "credited.json"
MAX_CREDITED = 256
MAX_PENDING = 32
MAX_PENDING_SECONDS = 24 * 3600
MAX_TOKENS = 10 ** 12   # the platform's bound for an estimate
AGENT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
PENDING = re.compile(r"[0-9a-f]{64}\.json\Z")


def _sha(text):
    return hashlib.sha256(str(text).encode()).hexdigest()


def _number(value):
    return type(value) in (int, float) and value == value and abs(value) != float("inf")


def transcript(payload):
    """The transcript a call of ``payload`` is in, and whether it is a
    subagent's: ``(path, sidechain)``, or ``(None, False)``."""
    path = payload.get("transcript_path")
    if not isinstance(path, str) or not path:
        return None, False
    agent = payload.get("agent_id")
    if agent is None or agent == "":
        return path, False
    if not isinstance(agent, str) or not AGENT_ID.match(agent):
        return None, False
    # <session>.jsonl -> <session>/subagents/agent-<id>.jsonl
    return os.path.join(os.path.splitext(path)[0], "subagents", "agent-" + agent + ".jsonl"), True


def _folder(store_path, create):
    folder = os.path.join(session.fs_path(store_path), DIRECTORY)
    if create:
        session.private_dir(folder)
    return folder


def _write(path, value):
    temporary = path + ".tmp-%d" % os.getpid()
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(value, fh, sort_keys=True)
    os.replace(temporary, path)


def _read(path, limit=65536):
    try:
        if os.path.islink(path) or os.path.getsize(path) > limit:
            return None
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def on_bounded(store_path, payload, requested_sleep_seconds, waited_seconds, timeout_seconds, began, deadline=None):
    """Leave a pending file when the bounded sleep would have outlasted the
    prompt cache. True when one was left."""
    tool_use_id = payload.get("tool_use_id")
    if not isinstance(tool_use_id, str) or not tool_use_id or not all(
            _number(v) and v >= 0 for v in (requested_sleep_seconds, waited_seconds, timeout_seconds, began)):
        return False
    path, sidechain = transcript(payload)
    turn = measure.last_turn(path, deadline, sidechain=sidechain) if path else None
    if not turn or not turn.get("cached_tokens"):
        return False
    elapsed = max(0.0, began - turn["timestamp"])
    would_run = min(requested_sleep_seconds, timeout_seconds)
    if elapsed + would_run <= turn["ttl_seconds"]:
        return False   # the sleep would have ended inside the cache's lifetime: nothing to prevent
    folder = _folder(store_path, True)
    target = os.path.join(folder, _sha(tool_use_id) + ".json")
    if os.path.exists(target) or os.path.exists(target + ".settled"):
        return False   # this poll was bounded before (a replayed hook)
    _write(target, {"v": 1, "after": began + waited_seconds, "ttl_seconds": turn["ttl_seconds"],
                    "cached_tokens": turn["cached_tokens"], "sidechain": sidechain,
                    "agent_sha256": _sha(payload.get("agent_id")) if sidechain else None,
                    "requested_sleep_seconds": round(requested_sleep_seconds, 3),
                    "waited_seconds": round(waited_seconds, 3), "would_have_waited_seconds": round(elapsed + would_run, 3)})
    return True


def _credited(folder):
    value = _read(os.path.join(folder, CREDITED))
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def settle(store_path, payload, deadline=None, now=None):
    """Settle what can be settled for ``payload``'s conversation: a list of
    ``{"cache_read_tokens", "prompt_tokens", "ttl_seconds",
    "requested_sleep_seconds", "waited_seconds"}``, one per miss prevented,
    for the caller to record (``ledger.cache_miss_prevented`` with ``wait``)."""
    folder = _folder(store_path, False)
    try:
        names = sorted(n for n in os.listdir(folder) if PENDING.match(n))[:MAX_PENDING]
    except OSError:
        return []
    now = time.time() if now is None else now
    path, sidechain = transcript(payload)
    agent = _sha(payload.get("agent_id")) if sidechain else None
    out = []
    for name in names:
        if deadline is not None and time.monotonic() > deadline:
            break
        pending = os.path.join(folder, name)
        row = _read(pending, 4096)
        if (not isinstance(row, dict) or row.get("v") != 1 or not _number(row.get("after"))
                or row.get("ttl_seconds") not in (300, 3600) or type(row.get("cached_tokens")) is not int):
            _drop(pending)
            continue
        if now - row["after"] > MAX_PENDING_SECONDS:
            _drop(pending)
            continue
        if path is None or row.get("sidechain") is not sidechain or row.get("agent_sha256") != agent:
            continue   # another transcript's: its own hooks settle it
        call = measure.call_after(path, row["after"], deadline, sidechain=sidechain)
        if call is None:
            continue   # not there yet, or the tail cannot prove it is the first
        try:
            os.rename(pending, pending + ".settled")   # claim it: one settle wins
        except OSError:
            continue
        credited = _credited(folder)
        key = _sha(call["id"])
        tokens = call["cache_read_tokens"]
        if key in credited or tokens <= 0 or tokens < row["cached_tokens"] or tokens > MAX_TOKENS:
            continue   # credited already, or the conversation's cache was missed after all
        _write(os.path.join(folder, CREDITED), (credited + [key])[-MAX_CREDITED:])
        out.append({"cache_read_tokens": tokens, "prompt_tokens": call["prompt_tokens"], "ttl_seconds": row["ttl_seconds"],
                    "requested_sleep_seconds": row.get("requested_sleep_seconds"),
                    "waited_seconds": row.get("waited_seconds")})
    return out


def _drop(path):
    try:
        os.unlink(path)
    except OSError:
        pass
