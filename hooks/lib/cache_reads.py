"""Cache re-reads that trimmed output avoided: a deliberate minimum, kept local.

A trim's ``est_tokens_avoided`` counts the one model call that would have read
the trimmed output. Had it stayed, every later call of the conversation would
have read it again, mostly as cache-read tokens. This module counts a minimum
of those re-reads, per kind (ork-meter's shared cache-savings spec, with its
Amendment 1):

* ``held[kind]`` is the ``est_tokens_avoided`` of the session's trims still in
  the model's context: the counted ledger lines (``ledger.split_duplicates``)
  of byte kinds since the last compaction or clear, less what ``recovery``
  lines returned (taken from the kinds in ``ledger.ORDER``), so it never
  exceeds what the context is spared. Lines a subagent's tool call wrote
  (``subagent``, ``ledger.stamp``) are not held: the conversation never saw
  them.
* ``on_prompt``: a new user prompt (UserPromptSubmit, hooks/cache-reads.py)
  is marked *pending*, with the ledger's size and the UTC day it arrived.
  Nothing is added yet: Claude Code can compact at the start of a turn,
  before the model reads anything.
* ``credit``: the next event that proves a model call in that turn (a tool
  hook, ``hook.run``'s ``PROOF_EVENTS``; Stop or the next prompt,
  hooks/cache-reads.py) adds what was held when the prompt arrived to the
  prompt day's ``est_cache_read_tokens_avoided``, once: the claim of the
  pending file is atomic, so parallel hooks credit it once. The other calls
  of the turn are not counted: that is why the figure is a minimum.
* ``on_reset``: compaction or clear (SessionStart source ``compact`` or
  ``clear``, hooks/trim-session.py) drops a pending prompt and empties
  ``held``.

``held`` is never stored or sent: it is computed from the ledger between the
``mark`` (the ledger's size at the last reset) and the pending prompt's size.
What is stored, in the session store's ``cache-reads.json`` (0600), is the
mark and the per-day, per-kind totals; hooks/lib/savings_publish.py publishes
them for the runtime only once the runtime can read them, and until then they
stay here. The pending prompt is a small per-session state file
(``features.session_state_path``, ``PENDING_DIR``).
"""

import json
import os
import re
import time

import features
import ledger
import session

STATE_NAME = "cache-reads.json"
PENDING_DIR = "cache-read-pending"
VERSION = 1
FIELD = "est_cache_read_tokens_avoided"
# The platform's bound for an estimate, est_tokens_avoided's too.
MAX_TOKENS = 10 ** 12
DAY = re.compile(r"\d{4}-\d\d-\d\d\Z")
MAX_DAYS = 400
# A ledger larger than this is not read for a prompt (it would not finish in
# a hook's budget); nothing is counted then, which keeps the figure a minimum.
MAX_LEDGER_BYTES = 64 << 20


def state_path(store):
    return os.path.join(store.path, STATE_NAME)


def _tokens(value):
    return value if type(value) is int and 0 <= value <= MAX_TOKENS else None


def _load(store):
    """The stored state, checked: ``{"mark": int, "days": {day: {kind: int}}}``.
    No file means no reset yet (mark 0). A damaged file, or a damaged mark,
    counts as a compaction now: the mark is the ledger's end, so nothing
    before it is held, and the figure stays a minimum."""
    path = state_path(store)
    data = session.read_json(path)
    state = {"mark": 0, "days": {}}
    if data is None and not os.path.exists(session.fs_path(path)):
        return state
    valid = isinstance(data, dict) and data.get("v") == VERSION
    days = data.get("days") if valid else None
    if isinstance(days, dict):
        for day, kinds in list(days.items())[:MAX_DAYS]:
            if not isinstance(day, str) or not DAY.match(day) or not isinstance(kinds, dict):
                continue
            clean = {kind: _tokens(n) for kind, n in kinds.items() if kind in ledger.KINDS}
            clean = {kind: n for kind, n in clean.items() if n}
            if clean:
                state["days"][day] = clean
    mark = data.get("mark") if valid else None
    if type(mark) is int and mark >= 0:
        state["mark"] = mark
    else:
        state["mark"] = _ledger_size(store)
        try:
            _save(store, state)   # repaired, so later trims count again
        except OSError:
            pass
    return state


def _save(store, state):
    session.write_json(state_path(store), {"v": VERSION, "mark": state["mark"], "days": state["days"]})


def _ledger_size(store):
    try:
        return os.stat(session.fs_path(store.ledger_path)).st_size
    except OSError:
        return 0


def _lines(store):
    """``(offset, row)`` for every valid ledger line, in order."""
    if _ledger_size(store) > MAX_LEDGER_BYTES:
        return []
    try:
        with open(session.fs_path(store.ledger_path), "rb") as fh:
            raw = fh.read(MAX_LEDGER_BYTES + 1)
    except OSError:
        return []
    out, offset = [], 0
    for line in raw.split(b"\n"):
        start, offset = offset, offset + len(line) + 1
        if not line.strip():
            continue
        try:
            row = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeError):
            continue
        if ledger.valid_row(row):
            out.append((start, row))
    return out


def held(store, mark=None, upto=None):
    """``{kind: tokens}``: what the session's trims recorded from ledger
    offset ``mark`` (default: the stored one) up to ``upto`` (default: the
    end) keep out of the model's context. Kinds with nothing held are left
    out."""
    mark = _load(store)["mark"] if mark is None else mark
    lines = [(offset, row) for offset, row in _lines(store) if upto is None or offset < upto]
    counted, _ = ledger.split_duplicates([row for _, row in lines])
    counted = {id(row) for row in counted}
    totals, returned = {}, 0
    for offset, row in lines:
        if offset < mark or id(row) not in counted or row.get("subagent") is True:
            continue
        kind = row["kind"]
        if kind == "recovery":
            returned += ledger.est_tokens(row["bytes_after"])
        elif kind in ledger.KINDS and ledger.KINDS[kind].counts == "bytes" and row["est_tokens_avoided"] > 0:
            totals[kind] = totals.get(kind, 0) + row["est_tokens_avoided"]
    for kind in ledger.ORDER:
        if returned <= 0:
            break
        taken = min(returned, totals.get(kind, 0))
        if taken:
            totals[kind] -= taken
            returned -= taken
    return {kind: n for kind, n in totals.items() if n > 0}


def today():
    return time.strftime("%Y-%m-%d", time.gmtime())


def pending_path(env, session_id, create=True):
    return features.session_state_path(env, PENDING_DIR, session_id, create=create)


def on_prompt(env, store, session_id, day=None):
    """A new user prompt: mark it pending with the ledger's size and ``day``
    (default: today, UTC). Returns True when marked; nothing is marked when
    nothing is held, since there would be nothing to credit."""
    size = _ledger_size(store)
    path = pending_path(env, session_id)
    if size <= 0 or path is None or not held(store, _load(store)["mark"], size):
        return False
    session.write_json(path, {"v": VERSION, "session_id": session_id, "day": today() if day is None else day,
                              "upto": size})
    return True


def _claim(path):
    """The pending prompt at ``path``, taken atomically (renamed away, then
    read and deleted), or None when there is none or another hook took it."""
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


def credit(env, payload, store=None):
    """A model call is proven in the turn of the session's pending prompt:
    add what was held when it arrived to its day's totals, once. Returns what
    was added (``{}`` when there was no pending prompt)."""
    session_id = (payload or {}).get("session_id")
    path = pending_path(env, session_id, create=False)
    if path is None or not os.path.exists(session.fs_path(path)):
        return {}
    pending = _claim(path)
    if (not isinstance(pending, dict) or pending.get("v") != VERSION or pending.get("session_id") != session_id
            or not isinstance(pending.get("day"), str) or not DAY.match(pending["day"])
            or type(pending.get("upto")) is not int or pending["upto"] < 0):
        return {}
    store = store or session.Store.existing_for_payload(payload, env)
    if store is None:
        return {}
    state = _load(store)
    added = held(store, state["mark"], pending["upto"])
    if not added:
        return {}
    row = state["days"].setdefault(pending["day"], {})
    for kind, n in added.items():
        row[kind] = min(MAX_TOKENS, row.get(kind, 0) + n)
    if len(state["days"]) > MAX_DAYS:
        return {}
    _save(store, state)
    return added


def on_reset(env, store, session_id):
    """Compaction or clear: nothing trimmed so far is in the context any
    more. Drops a pending prompt and moves the mark to the ledger's end;
    totals already counted stay."""
    path = pending_path(env, session_id, create=False)
    if path is not None:
        try:
            os.unlink(session.fs_path(path))
        except OSError:
            pass
    size = _ledger_size(store)
    if size <= 0 and not os.path.exists(session.fs_path(state_path(store))):
        return
    state = _load(store)
    state["mark"] = size
    _save(store, state)


def days(store):
    """``{day: {kind: tokens}}``: the counted totals, for publishing."""
    return _load(store)["days"]
