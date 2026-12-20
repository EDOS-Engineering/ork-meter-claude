"""How many model calls a settled completion wait spared, and what each cost.

hooks/polling-completion.py records a settled wait (hooks/lib/polling_runtime.py)
as one ``turn_skipped`` ledger line. Without the wait, the model's own poll
would have come back unfinished after the sleep it asked for, and it would
have polled again at its own pace until the task finished. This module sizes
that from the session's own earlier polls, the ones the runtime did not hold
(``history``), read from the transcript:

* **Count** (``turns``): ``n = max(1, ceil((waited - wait) / cadence))``,
  where ``wait`` is the sleep the model asked for and ``cadence`` the median
  gap between the session's earlier polls of one task, or ``wait`` plus
  ``TURN_SECONDS`` without one. A poll with neither a sleep nor an earlier
  gap is one call: replayed over recorded sessions, a ten-second cadence for
  such polls credited several times the polls the model really made, since
  it polled minutes apart between other work. ``n`` never exceeds the polls
  possible with no time between them (``wait`` each, at least
  ``MIN_POLL_SECONDS``). A background launch that came back inside its own
  result is one call: Claude Code announces its completion once.
* **Size**, from the medians over those earlier poll calls: ``O`` their
  output tokens and ``A`` the tokens each added to the context (the next
  call's prompt minus the poll call's own). With ``C`` the context at the
  time, the line carries ``n*C + A*n(n-1)/2`` cache reads (each spared call
  would have re-read the context, grown by the calls before it),
  ``n*A`` as ``est_tokens_avoided`` and ``n*O`` as
  ``est_output_tokens_avoided``. Without an earlier poll, ``A`` and ``O`` are
  0: the line carries ``n*C`` only, never a multiplier.
* **Later calls** (``later_reads``): every later model call of the session,
  until the next compaction, would also have re-read the ``n*A`` tokens the
  spared calls added. That grows as the session goes on, so it is counted
  when the savings are published, from the transcript offset where the wait
  settled (kept in the store's ``SIDECAR``, never in the ledger), on the UTC
  day of each later call. Its counts only grow.

Reads token counts, timestamps and tool inputs only, never message text.
Never raises; any doubt gives the figures of an unsized line.
"""
import datetime
import json
import math
import os
import statistics
import time

import session

TURN_SECONDS = 10.0       # a model turn between two polls, when the session has none to measure
MIN_POLL_SECONDS = 5.0    # the shortest poll interval credited
MAX_GAP_SECONDS = 900.0   # a longer gap between polls of one task is not a polling cadence
HISTORY_BYTES = 4 * 1024 * 1024
SIDECAR = "turn-sizing.json"
SIDECAR_LOCK = "turn-sizing.lock"
MAX_ENTRIES = 512
SCAN_BYTES = 16 * 1024 * 1024   # the most one publish reads of one transcript
PROMPT_KEYS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
UNSIZED = {"turns": 1, "added_tokens": 0, "output_tokens": 0, "cadence_seconds": None}


def _when(stamp):
    try:
        return datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (AttributeError, TypeError, ValueError):
        return None


def _lines(path, limit):
    """The last ``limit`` bytes of ``path`` as raw lines (the first, possibly
    cut, dropped when the file is longer), or None."""
    try:
        with open(session.fs_path(path), "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - limit))
            data = fh.read(limit)
    except (OSError, TypeError, ValueError):
        return None
    lines = data.split(b"\n")
    if size > limit:
        lines = lines[1:]
    return lines


def calls(lines, sidechain, deadline):
    """Model calls in ``lines`` in order, one per message id:
    ``{"id", "at", "prompt", "output", "segment", "tools": [(id, name, input, cwd)]}``.
    ``segment`` counts compactions, so a context delta never spans one."""
    out, index, segment = [], {}, 0
    for raw in lines:
        if deadline is not None and time.monotonic() > deadline:
            return None
        if b"compact_boundary" in raw or b"isCompactSummary" in raw:
            try:
                row = json.loads(raw)
            except ValueError:
                row = None
            if isinstance(row, dict) and (row.get("subtype") == "compact_boundary" or row.get("isCompactSummary") is True):
                segment += 1
                continue
        if b'"assistant"' not in raw or b'"usage"' not in raw:
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("type") != "assistant" or bool(row.get("isSidechain")) != sidechain:
            continue
        message = row.get("message")
        usage = message.get("usage") if isinstance(message, dict) else None
        if not isinstance(usage, dict) or message.get("model") == "<synthetic>":
            continue
        if any(type(usage.get(k)) is not int or usage[k] < 0 for k in PROMPT_KEYS):
            continue
        mid = message.get("id") or row.get("requestId")
        if not isinstance(mid, str) or not mid:
            continue
        call = index.get(mid)
        if call is None:
            at = _when(row.get("timestamp"))
            if at is None:
                continue
            call = index[mid] = {"id": mid, "at": at, "prompt": 0, "output": 0, "segment": segment, "tools": []}
            out.append(call)
        call["prompt"] = max(call["prompt"], sum(usage[k] for k in PROMPT_KEYS))
        output = usage.get("output_tokens")
        if type(output) is int and output >= 0:
            call["output"] = max(call["output"], output)
        for block in message.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use" and isinstance(block.get("input"), dict):
                call["tools"].append((block.get("id"), block.get("name"), block["input"], row.get("cwd")))
    return out


def poll_target(name, tool_input, cwd):
    """The task output a tool call polls, or None: a Bash or Read the
    polling runtime recognises as a poll (``polling_runtime.poll_input``) of a
    background task's output, or one that sleeps first."""
    import polling_runtime
    if name not in ("Bash", "Read") or not isinstance(cwd, str):
        return None
    try:
        parsed = polling_runtime.poll_input({"tool_name": name, "tool_input": tool_input, "cwd": cwd})
    except Exception:
        return None
    if parsed is None:
        return None
    target, _, seconds = parsed
    target = str(target)
    if ("/tasks/" in target and target.endswith(".output")) or seconds is not None:
        return target
    return None


def history(path, sidechain=False, absorbed=lambda tool_use_id: False, deadline=None):
    """``{"gaps", "outputs", "added"}`` over the real polls in the transcript
    tail at ``path``: calls holding a poll the runtime did not hold
    (``absorbed(tool_use_id)`` false). None when it cannot be read."""
    lines = _lines(path, HISTORY_BYTES) if isinstance(path, str) and path else None
    found = calls(lines, sidechain, deadline) if lines is not None else None
    if found is None:
        return None
    gaps, outputs, added = [], [], []
    last = {}
    for i, call in enumerate(found):
        targets = []
        for tool_id, name, tool_input, cwd in call["tools"]:
            target = poll_target(name, tool_input, cwd)
            if target is not None and not absorbed(tool_id):
                targets.append(target)
        if not targets:
            continue
        outputs.append(call["output"])
        following = found[i + 1] if i + 1 < len(found) else None
        if following is not None and following["segment"] == call["segment"] and following["prompt"] > call["prompt"]:
            added.append(following["prompt"] - call["prompt"])
        for target in set(targets):
            previous = last.get(target)
            if previous is not None and 0 < call["at"] - previous <= MAX_GAP_SECONDS:
                gaps.append(call["at"] - previous)
            last[target] = call["at"]
    return {"gaps": gaps, "outputs": outputs, "added": added}


def size(source, waited_seconds, requested_sleep_seconds, past):
    """``{"turns", "added_tokens", "output_tokens", "cadence_seconds"}`` for
    one settled wait, given ``history``'s ``past`` (None when unknown)."""
    try:
        waited = max(0.0, float(waited_seconds))
        wait = max(0.0, float(requested_sleep_seconds or 0))
    except (TypeError, ValueError):
        return dict(UNSIZED)
    past = past or {"gaps": [], "outputs": [], "added": []}
    added = int(statistics.median(past["added"])) if past["added"] else 0
    output = int(statistics.median(past["outputs"])) if past["outputs"] else 0
    if source == "launch":
        return {"turns": 1, "added_tokens": added, "output_tokens": output, "cadence_seconds": None}
    if past["gaps"]:
        cadence = statistics.median(past["gaps"])
    elif wait > 0:
        cadence = wait + TURN_SECONDS
    else:
        # A poll with no sleep and no cadence to measure: the model was not
        # polling at a known pace (in recorded sessions such polls came
        # minutes apart, between other work), so it is one call.
        return {"turns": 1, "added_tokens": added, "output_tokens": output, "cadence_seconds": None}
    cadence = max(cadence, MIN_POLL_SECONDS)
    excess = waited - wait
    turns = max(1, math.ceil(excess / cadence)) if excess > 0 else 1
    possible = max(1, math.ceil(excess / max(wait, MIN_POLL_SECONDS))) if excess > 0 else 1
    return {"turns": min(turns, possible), "added_tokens": added, "output_tokens": output,
            "cadence_seconds": round(cadence, 3)}


def cache_reads(turns, context_tokens, added_tokens):
    """The re-reads the spared calls themselves would have made:
    ``n*C + A*n(n-1)/2``."""
    n, c, a = max(1, int(turns)), max(0, int(context_tokens or 0)), max(0, int(added_tokens or 0))
    return n * c + a * n * (n - 1) // 2


# --- later calls -------------------------------------------------------------

def _sidecar(store):
    return os.path.join(store.path, SIDECAR)


def remember(store, call_sha256, transcript, sidechain, turns, added_tokens):
    """Keep what ``later_reads`` needs for one sized line: where its
    transcript stood when the wait settled. Only a line that added tokens is
    kept. Never raises."""
    try:
        if added_tokens <= 0 or turns <= 0 or not isinstance(transcript, str) or not transcript:
            return
        offset = os.path.getsize(session.fs_path(transcript))
        session.private_dir(store.path)
        with session._lock(os.path.join(store.path, SIDECAR_LOCK), wait=0.2) as held:
            if not held:
                return
            data = session.read_json(_sidecar(store))
            entries = data.get("entries") if isinstance(data, dict) and isinstance(data.get("entries"), dict) else {}
            if call_sha256 in entries or len(entries) >= MAX_ENTRIES:
                return
            entries[call_sha256] = {"transcript": transcript, "sidechain": bool(sidechain), "offset": offset,
                                    "scanned": offset, "tokens": int(turns) * int(added_tokens), "days": {},
                                    "done": False, "seen": []}
            session.write_json(_sidecar(store), {"v": 1, "entries": entries})
    except Exception:
        pass


def _advance(entry, deadline):
    """Count the model calls written after ``entry``'s offset, up to the next
    compaction, into ``entry["days"]``. Resumes where the last pass stopped;
    counts never go down."""
    path = session.fs_path(entry["transcript"])
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        end = fh.tell()
        start = entry["scanned"]
        if end <= start:
            return
        fh.seek(start)
        data = fh.read(min(end - start, SCAN_BYTES))
    cut = data.rfind(b"\n")
    if cut < 0:
        return
    seen = set(entry["seen"])
    found = calls(data[:cut].split(b"\n"), entry["sidechain"], deadline)
    if found is None:
        return
    for call in found:
        if call["segment"] > 0:
            entry["done"] = True
            break
        if call["id"] in seen:
            continue
        seen.add(call["id"])
        day = time.strftime("%Y-%m-%d", time.gmtime(call["at"]))
        entry["days"][day] = entry["days"].get(day, 0) + 1
    if not entry["done"] and (b"compact_boundary" in data[:cut] or b"isCompactSummary" in data[:cut]):
        # A compaction with no call after it yet in what was read still ends the count.
        entry["done"] = _compacted(data[:cut])
    entry["scanned"] = start + cut + 1
    # The last call's id is enough to skip its later content blocks.
    entry["seen"] = [found[-1]["id"]] if found else entry["seen"]


def _compacted(data):
    for raw in data.split(b"\n"):
        if b"compact_boundary" in raw or b"isCompactSummary" in raw:
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            if isinstance(row, dict) and (row.get("subtype") == "compact_boundary" or row.get("isCompactSummary") is True):
                return True
    return False


def later_reads(stores, deadline):
    """``{day: {"turn_skipped": tokens}}``: for every sized line of
    ``stores``, the tokens its spared calls added (``n*A``), once per later
    model call of the session before the next compaction, by that call's UTC
    day. Each store's ``SIDECAR`` keeps the count so far. Never raises."""
    out = {}
    for store in stores:
        try:
            with session._lock(os.path.join(store.path, SIDECAR_LOCK), wait=0.2) as held:
                data = session.read_json(_sidecar(store))
                entries = data.get("entries") if isinstance(data, dict) and isinstance(data.get("entries"), dict) else {}
                changed = False
                for entry in entries.values():
                    if not isinstance(entry, dict) or type(entry.get("tokens")) is not int:
                        continue
                    if held and not entry.get("done") and time.monotonic() < deadline:
                        before = (entry.get("scanned"), dict(entry.get("days") or {}))
                        try:
                            _advance(entry, deadline)
                        except (OSError, ValueError, KeyError, TypeError):
                            pass
                        changed = changed or before != (entry.get("scanned"), entry.get("days"))
                    for day, count in (entry.get("days") or {}).items():
                        if type(count) is int and count > 0:
                            bucket = out.setdefault(day, {})
                            bucket["turn_skipped"] = bucket.get("turn_skipped", 0) + count * entry["tokens"]
                if held and changed:
                    session.write_json(_sidecar(store), {"v": 1, "entries": entries})
        except Exception:
            continue
    return out
