"""An expired context cleared before it was re-sent: the one cache saving the hooks can measure.

Once a conversation's prompt cache has expired, its next request sends the
whole context again at the cache-write rate. Two levers speak up at that
point: the stale-context guard holds the prompt (hooks/stale-context.py) and
the cache-miss nudge says so when a session is resumed
(hooks/trim-session.py). Speaking saves nothing, so their own ledger kinds
are counts. Tokens are saved only when the person then clears the
conversation before any request re-sends it, and how many is known only once
the next conversation has made its first model call. This module follows
that chain and credits nothing short of it:

1. ``on_prompt`` (UserPromptSubmit, hooks/cache-reads.py). A prompt in a
   nudged session may reach the model, whether or not a reply is ever written
   to the transcript: from then on the nudge counts for nothing. So does a
   prompt the guard never holds (``features.unattended``) after it held one.
   (A prompt the guard holds does not reach the model, and one the person
   resubmits is the guard's own ``continued``.)
2. ``on_clear`` (SessionEnd with reason ``clear``, hooks/session-summary.py).
   Claude Code ends the session being cleared and starts a new one under a
   new session id (checked with 2.1.280 and 2.1.332). The expired context
   qualifies when the transcript's last main-conversation turn
   (``measure.last_turn``) is still the one a lever spoke for, with no prompt
   of step 1 since: the turn the guard held a prompt on and the person did
   not resubmit, or a turn older than the nudge. A compaction in between
   gives no turn, so nothing qualifies: its summary request re-sent the whole
   context. What qualifies is left as a
   *handoff* for the project (the transcript's folder), with the context's
   measured size, and the session remembers the turn so one context is never
   handed on twice.
3. ``on_start`` (SessionStart with source ``clear``, hooks/trim-session.py).
   The new session takes its project's handoff when it is at most
   ``HANDOFF_SECONDS`` old, and keeps it as *pending*. Two clears at once in
   one project cannot be told apart, so neither is credited, and a clear with
   nothing to hand on removes an older handoff.
4. ``settle`` (UserPromptSubmit and Stop of the new session,
   hooks/cache-reads.py, and its SessionEnd, hooks/session-summary.py). Once
   the new conversation's first model call is in its transcript
   (``measure.first_turn_since``), the saving is the expired context less
   what that call sent. The hook records it as ``cache_miss_prevented``
   (hooks/lib/ledger.py) when it is above zero, once. Claude Code 2.1.280 can
   run the Stop hooks before that call reaches the transcript; SessionEnd
   then settles a session that ends without another prompt.

The context-size nudge (hooks/context-nudge.py) is not a source: it speaks
on a prompt that goes to the model with the whole context, so a later clear
prevents no re-send of it. Compacting is not an outcome either, for the
reason in step 2.

State is numbers only, in two folders of the state directory
(``features.session_state_path``): ``STATE_DIR/<session>.json`` (when a
prompt followed a lever, the turn handed on, the pending saving) and
``HANDOFF_DIR/<project key>.json`` (size, lever, time), pruned with the other
per-session state (hooks/trim-session.py). Every function is fail-open: on
any doubt it credits nothing.
"""

import hashlib
import os

import features
import measure
import session

STATE_DIR = "cache-miss"
HANDOFF_DIR = "cache-miss-handoffs"
CACHE_NUDGE_DIR = "cache-nudges"   # hooks/trim-session.py's NUDGE_DIR
VERSION = 1
# Claude Code starts the new session right after the old one's SessionEnd
# hooks (which share 1.5 seconds); a start later than this is another clear's.
HANDOFF_SECONDS = 30
LEVERS = ("stale_guard", "cache_nudge")
MAX_TOKENS = 10 ** 12   # the platform's bound for an estimate


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _tokens(value):
    return value if type(value) is int and 0 < value <= MAX_TOKENS else None


def project_key(transcript_path):
    """What the session being cleared and the one that replaces it share: the
    folder their transcripts are in, as a hash. None without a usable path."""
    if not isinstance(transcript_path, str) or not transcript_path:
        return None
    folder = os.path.dirname(transcript_path)
    return hashlib.sha256(folder.encode("utf-8", "replace")).hexdigest()[:32] if folder else None


def handoff_path(env, transcript_path, create=True):
    key = project_key(transcript_path)
    return features.session_state_path(env, HANDOFF_DIR, key, create=create) if key else None


def _state(env, session_id):
    """The session's state, or a new one when there is none or it is damaged."""
    path = features.session_state_path(env, STATE_DIR, session_id, create=False)
    state = session.read_json(path) if path else None
    if isinstance(state, dict) and state.get("v") == VERSION and state.get("session_id") == session_id:
        return state
    return {"v": VERSION, "session_id": session_id}


def _save(env, session_id, state):
    session.write_json(features.session_state_path(env, STATE_DIR, session_id), state)


def _lever_state(env, directory, session_id):
    """A lever's own state file for the session (read only), or None."""
    path = features.session_state_path(env, directory, session_id, create=False)
    state = session.read_json(path) if path and os.path.exists(session.fs_path(path)) else None
    return state if isinstance(state, dict) and state.get("session_id") == session_id else None


def _claim(path):
    """The file at ``path``, taken atomically (renamed away, read, deleted), or
    None when there is none or another hook took it."""
    claimed = "%s.%s.claim" % (path, os.urandom(8).hex())
    try:
        os.replace(session.fs_path(path), session.fs_path(claimed))
    except OSError:
        return None
    try:
        return session.read_json(claimed)
    finally:
        try:
            os.unlink(session.fs_path(claimed))
        except OSError:
            pass


def _after(state, key, lever_state):
    """Whether the prompt ``state`` remembers under ``key`` came after the
    lever spoke (``lever_state``'s time)."""
    return _number(state.get(key)) and _number(lever_state.get("ts")) and state[key] >= lever_state["ts"]


def on_prompt(env, payload, now):
    """A prompt arrived that may reach the model in a session a lever spoke
    in (the module's step 1): remember it, once per time the lever spoke.
    ``prompted_ts`` is any prompt after a nudge; ``unattended_ts`` is a prompt
    the guard lets through unasked after it held one (the held prompt itself
    and its resubmission are the guard's to tell apart). Two stats when no
    lever spoke."""
    payload = payload if isinstance(payload, dict) else {}
    session_id = payload.get("session_id")
    if session.safe_name(session_id) is None:
        return
    nudge = _lever_state(env, CACHE_NUDGE_DIR, session_id)
    held = _lever_state(env, features.STALE_GUARD_DIR, session_id)
    if nudge is None and held is None:
        return
    state, changed = _state(env, session_id), False
    if nudge is not None and not _after(state, "prompted_ts", nudge):
        state["prompted_ts"], changed = now, True
    if (held is not None and held.get("continued") is False and features.unattended(env, payload)
            and not _after(state, "unattended_ts", held)):
        state["unattended_ts"], changed = now, True
    if changed:
        _save(env, session_id, state)


def _candidate(env, session_id, transcript_path, deadline):
    """``(tokens, lever, turn time)`` when the session's expired context is
    still unsent after a lever spoke for it, else None."""
    held = _lever_state(env, features.STALE_GUARD_DIR, session_id)
    nudge = _lever_state(env, CACHE_NUDGE_DIR, session_id)
    if held is None and nudge is None:
        return None   # no lever spoke: the transcript is not read
    turn = measure.last_turn(transcript_path, deadline)
    if turn is None or _tokens(turn.get("tokens")) is None:
        return None
    state = _state(env, session_id)
    if state.get("handed_turn") == turn["timestamp"]:
        return None   # this context was handed on before
    if (held is not None and held.get("continued") is False and held.get("episode") == turn["timestamp"]
            and not _after(state, "unattended_ts", held)):
        return turn["tokens"], "stale_guard", turn["timestamp"]
    if (nudge is not None and _number(nudge.get("ts")) and turn["timestamp"] <= nudge["ts"]
            and not _after(state, "prompted_ts", nudge)):
        shown = _tokens(nudge.get("context_tokens"))
        if shown is not None:
            return min(turn["tokens"], shown), "cache_nudge", turn["timestamp"]
    return None


def on_clear(env, payload, now, deadline):
    """The session in ``payload`` is being cleared. Leaves a handoff for the
    session that replaces it when its expired context qualifies (the module's
    step 2) and returns ``(tokens, lever)``; otherwise removes the project's
    handoff, which would be an earlier clear's, and returns None."""
    payload = payload if isinstance(payload, dict) else {}
    session_id, transcript_path = payload.get("session_id"), payload.get("transcript_path")
    if session.safe_name(session_id) is None or project_key(transcript_path) is None:
        return None
    found = _candidate(env, session_id, transcript_path, deadline)
    if found is None:
        try:
            os.unlink(session.fs_path(handoff_path(env, transcript_path, create=False)))
        except OSError:
            pass
        return None
    path = handoff_path(env, transcript_path)
    tokens, lever, turn_time = found
    state = _state(env, session_id)
    state["handed_turn"] = turn_time
    _save(env, session_id, state)
    earlier = session.read_json(path)
    if isinstance(earlier, dict) and _number(earlier.get("ts")) and 0 <= now - earlier["ts"] <= HANDOFF_SECONDS:
        # Another session of this project was cleared a moment ago and nothing
        # took its handoff yet: whose start comes next cannot be told.
        session.write_json(path, {"v": VERSION, "ts": now, "void": True})
        return None
    session.write_json(path, {"v": VERSION, "ts": now, "tokens": tokens, "lever": lever})
    return tokens, lever


def on_start(env, payload, now):
    """A session started by a clear takes its project's handoff, if one was
    left within ``HANDOFF_SECONDS``, and keeps it until its first model call
    (``settle``). Returns True when it took one."""
    payload = payload if isinstance(payload, dict) else {}
    session_id = payload.get("session_id")
    path = handoff_path(env, payload.get("transcript_path"), create=False)
    if session.safe_name(session_id) is None or path is None or not os.path.exists(session.fs_path(path)):
        return False
    handoff = _claim(path)
    if (not isinstance(handoff, dict) or handoff.get("v") != VERSION or handoff.get("void")
            or not _number(handoff.get("ts")) or not 0 <= now - handoff["ts"] <= HANDOFF_SECONDS
            or _tokens(handoff.get("tokens")) is None or handoff.get("lever") not in LEVERS):
        return False
    state = _state(env, session_id)
    state["pending"] = {"tokens": handoff["tokens"], "lever": handoff["lever"], "ts": now}
    _save(env, session_id, state)
    return True


def settle(env, payload, deadline):
    """The pending saving of the session in ``payload``, once its first model
    call since the clear is in the transcript: ``{"tokens", "sent", "lever"}``
    (the expired context, what the call sent, the lever that spoke), for the
    hook to record. None when nothing is pending, the call has not happened
    yet (asked again at the next event), another hook settled it, or the call
    sent no less than the expired context. One stat when nothing is pending."""
    payload = payload if isinstance(payload, dict) else {}
    session_id = payload.get("session_id")
    path = features.session_state_path(env, STATE_DIR, session_id, create=False)
    if path is None or not os.path.exists(session.fs_path(path)):
        return None
    pending = _state(env, session_id).get("pending")
    if pending is None:
        return None
    valid = (isinstance(pending, dict) and _tokens(pending.get("tokens")) is not None
             and pending.get("lever") in LEVERS and _number(pending.get("ts")))
    turn = measure.first_turn_since(payload.get("transcript_path"), pending["ts"], deadline) if valid else None
    if valid and turn is None:
        return None
    state = _claim(path)
    if not isinstance(state, dict) or state.get("session_id") != session_id or state.get("pending") != pending:
        return None
    rest = {key: value for key, value in state.items() if key != "pending"}
    if set(rest) - {"v", "session_id"}:
        _save(env, session_id, rest)
    if not valid or turn["prompt_tokens"] >= pending["tokens"]:
        return None
    return {"tokens": pending["tokens"], "sent": turn["prompt_tokens"], "lever": pending["lever"]}
