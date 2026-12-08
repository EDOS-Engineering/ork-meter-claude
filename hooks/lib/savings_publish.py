"""Publish a session's cumulative savings totals for the runtime to upload.

The hooks never touch the network (tests/no_egress_regressions.py). Ork Meter
and Ork Meter Enterprise show the plugin's savings from per-session uploads
to ``POST /v1/plus/savings`` (ork-meter docs/api.md "Plus savings ledger
upload"); the plugin runtime makes them, under the collector credential it
already holds, on whichever origin this computer is paired with
(ork-meter docs/claude-plugin-runtime.md "Savings ledger upload", #411).

What the hooks hand it is one file per session,
``$CLAUDE_PLUGIN_DATA/savings/<session_sha256>.json`` (0600, written
atomically), with exactly these members::

    {"v": 1, "plugin_version": "0.5.11", "session_sha256": "<64 hex>",
     "day": "2026-11-30",
     "kinds": {"trim": {"count": 3, "bytes_avoided": 12000, "est_tokens_avoided": 3000}}}

* ``session_sha256`` is the SHA-256 of the session id (never the id), and the
  file's name;
* ``day`` is the UTC day of the session's first ledger line, so it stays the
  same however long the session runs or however often it is resumed (the
  platform keys a session's row by its day);
* ``kinds`` is ``ledger.summarise``'s per-kind count, bytes kept out of the
  model's context and 4-bytes-per-token estimate, for the kinds in
  ``ledger.KINDS`` that occurred. Every figure only grows as the ledger
  grows, which is what the platform's replace-as-it-grows rule needs.

Nothing else: no content, path, prompt, tool name or identifier.

``publish`` writes it at SessionEnd (``force``) and, from ``hook.run``, at most
once every ``INTERVAL`` seconds while a session records rows. ``backfill``
publishes the sessions whose ledgers are still on disk from before this
plugin version, once, bounded in time. ``prune`` removes files untouched for
``PRUNE_SECONDS``.
"""

import hashlib
import json
import os
import re
import time

import ledger
import session

DIRECTORY = "savings"
VERSION = 1
INTERVAL = 60
PRUNE_SECONDS = 30 * 24 * 3600
# The marker in the data directory saying past sessions were published.
BACKFILL_MARKER = "savings-backfill"
BACKFILL_MAX_STORES = 2000
MAX_KINDS = 32
KIND_NAME = re.compile(r"[a-z_]{1,32}\Z")
TS = re.compile(r"(\d{4}-\d\d-\d\d)T\d\d:\d\d:\d\dZ\Z")
NAME = re.compile(r"[0-9a-f]{64}\.json\Z")


def data_dir(env):
    data = env.get("CLAUDE_PLUGIN_DATA")
    if not isinstance(data, str) or not data or not os.path.isabs(data):
        return None
    return data


def session_key(session_id):
    if not isinstance(session_id, str) or not session_id or len(session_id) > 256:
        return None
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def path(env, session_id):
    """Where ``session_id``'s file goes, or None without a data directory or
    a usable session id."""
    directory, key = data_dir(env), session_key(session_id)
    if directory is None or key is None:
        return None
    return os.path.join(directory, DIRECTORY, key + ".json")


def _first_day(rows):
    for row in rows:
        match = TS.match(row.get("ts", "")) if isinstance(row.get("ts"), str) else None
        if match:
            return match.group(1)
    return None


def document(rows, session_id, plugin_version):
    """The file's content for ``rows`` (``ledger.scan``'s valid lines), or
    None when there is nothing to publish."""
    key = session_key(session_id)
    day = _first_day(rows)
    if key is None or day is None:
        return None
    by_kind = ledger.summarise(rows)["by_kind"]
    kinds = {}
    for kind in ledger.ORDER:
        bucket = by_kind.get(kind)
        if not bucket or bucket["count"] <= 0 or not KIND_NAME.match(kind):
            continue
        kinds[kind] = {"count": int(bucket["count"]),
                       "bytes_avoided": max(0, int(bucket["bytes_avoided"])),
                       "est_tokens_avoided": max(0, int(bucket["est_tokens_avoided"]))}
    if not kinds or len(kinds) > MAX_KINDS:
        return None
    return {"v": VERSION, "plugin_version": plugin_version, "session_sha256": key, "day": day, "kinds": kinds}


def _session_id(store, rows):
    """The session a store belongs to: what ``Store.remember`` recorded, else
    its ledger lines' (all lines of a store carry the same one)."""
    sid = store.session_info().get("session_id")
    if isinstance(sid, str) and sid:
        return sid
    for row in rows:
        if isinstance(row.get("session_id"), str) and row["session_id"]:
            return row["session_id"]
    return None


def _write(target, doc):
    """Write ``doc`` to ``target`` unless it already holds exactly that."""
    text = json.dumps(doc, sort_keys=True) + "\n"
    try:
        if session.read_bounded(session.fs_path(target), 8192, follow=False).decode("utf-8") == text:
            return False
    except (OSError, ValueError, UnicodeError):
        pass
    session.private_dir(os.path.dirname(target))
    session.write_private(target, text)
    return True


def publish(env, store, session_id, plugin_version, force=False, now=None):
    """Publish ``store``'s totals for ``session_id``. Without ``force`` it
    does nothing when the file was written less than ``INTERVAL`` seconds
    ago. Returns True when it wrote. Never raises."""
    try:
        target = path(env, session_id)
        if target is None or not store.has_ledger():
            return False
        now = time.time() if now is None else now
        if not force:
            try:
                if 0 <= now - os.stat(session.fs_path(target)).st_mtime < INTERVAL:
                    return False
            except OSError:
                pass
        doc = document(ledger.scan(store)["rows"], session_id, plugin_version)
        return doc is not None and _write(target, doc)
    except Exception:
        return False


def backfill(env, plugin_version, deadline, stores=None):
    """Publish every session ledger still on disk (``session.Store.all``)
    that has no file yet, until ``deadline`` (``time.monotonic()``). Once all
    were handled, writes ``BACKFILL_MARKER`` so later sessions skip this.
    Returns the number published. Never raises."""
    published = 0
    try:
        directory = data_dir(env)
        if directory is None:
            return 0
        marker = os.path.join(directory, BACKFILL_MARKER)
        if os.path.exists(session.fs_path(marker)):
            return 0
        stores = session.Store.all(env) if stores is None else stores
        for store in stores[:BACKFILL_MAX_STORES]:
            if time.monotonic() >= deadline:
                return published   # not finished: the next session continues
            rows = ledger.scan(store)["rows"]
            sid = _session_id(store, rows)
            target = path(env, sid)
            if target is None or os.path.exists(session.fs_path(target)):
                continue
            doc = document(rows, sid, plugin_version)
            if doc is not None and _write(target, doc):
                published += 1
        session.write_private(marker, json.dumps({"v": VERSION, "plugin_version": plugin_version,
                                                  "published": published}, sort_keys=True) + "\n")
    except Exception:
        pass
    return published


def prune(env, now=None):
    """Delete published files untouched for ``PRUNE_SECONDS``; only names
    this module gives, only regular files. Never raises."""
    now = time.time() if now is None else now
    directory = data_dir(env)
    if directory is None:
        return
    try:
        with os.scandir(session.fs_path(os.path.join(directory, DIRECTORY))) as entries:
            for entry in entries:
                try:
                    if (NAME.match(entry.name) and entry.is_file(follow_symlinks=False)
                            and now - entry.stat(follow_symlinks=False).st_mtime > PRUNE_SECONDS):
                        os.unlink(entry.path)
                except OSError:
                    continue
    except OSError:
        return
