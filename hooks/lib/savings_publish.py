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

**Cache re-reads** (hooks/lib/cache_reads.py). A kind may also carry
``est_cache_read_tokens_avoided``: the minimum re-reads its trims spared the
model on that UTC day. The re-reads of the session's first day go on the file
above; those of a later day go on ``<session_sha256>.<day>.json``, a row of
its own whose kinds carry ``count: 0``, ``bytes_avoided: 0`` and
``est_tokens_avoided: 0`` (that day's trims stay on the first day's row, as
before). The count-only kind ``turn_skipped`` carries the field too: the
context a model call the polling runtime spared would have re-read
(``ledger.realised_cache_reads``), summed from its ledger lines by the day
each was written, so it only grows. The runtime of a release up to 0.5.11 decodes these files with
unknown members refused, and refuses a kind counted 0 times, so a file with
the field would stop that session's upload altogether. The field and the day
files are therefore written only when ``runtime_reads_cache_reads``: the
runtime this plugin runs declares the field. Until then the totals stay in
the session store, and ``backfill_cache_reads`` publishes them for every
session still on disk once a runtime that reads them is installed.

``publish`` writes it at SessionEnd (``force``) and, from ``hook.run``, at most
once every ``INTERVAL`` seconds while a session records rows. ``prune``
removes files untouched for ``PRUNE_SECONDS``.

**Every store of a session, never less than before.** One session can have
several stores (``session.Store.of_session``: a resumed session runs in a new
Claude Code process with a new scratchpad, and a payload without
``scratchpad_dir`` once started a fallback store beside it). Its file holds
the sum over all of them, and no figure in it ever goes down: the platform
replaces a session's row only as it grows, and answers a smaller body 409.
A figure already published that the stores no longer reach (a store deleted
from the temp directory) stays; so does the file's ``day``, the platform's
key for the row.

**The sweep.** A session opened before a plugin update keeps running the
hooks of the version it started with (Claude Code loads a plugin once per
process), and releases up to 0.5.10 never published. 0.5.11 published the
ledgers on disk once (a ``savings-backfill`` marker), so whatever such a
session recorded later stayed local. ``sweep`` publishes every session on
disk, whatever version wrote it, whose stores changed since the last sweep
(``savings-sweep.json`` in the data directory keeps each store's ledger and
re-read signatures, never a path), within a time budget and at most
``SWEEP_MAX_STORES`` stores. hooks/trim-session.py sweeps at every
SessionStart, and ``hook.run`` at most every ``SWEEP_INTERVAL`` seconds once
a SessionStart has swept (``sweep_if_due``). A store pinned to an older
plugin version whose ledger grew in the last ``OUTDATED_SECONDS`` means a
session still runs that version: the sweep leaves ``pending <version>`` in
``UPDATE_NOTICE``, and hooks/session-start.sh asks the person, once per
installed version, to run /reload-plugins in their open sessions or restart
them.
"""

import hashlib
import json
import os
import re
import time

import cache_reads
import ledger
import session
import turn_sizing

DIRECTORY = "savings"
VERSION = 1
INTERVAL = 60
# A file just written can carry a time slightly ahead of time.time(): the
# clocks differ in granularity (about 16 ms on Windows) and some file systems
# round up to 2 s. That is still "just written". A file dated further ahead
# (the clock was set back) does not hold publication off.
CLOCK_SLACK = 2
PRUNE_SECONDS = 30 * 24 * 3600
# The sweep's record of the stores it published (``sweep``), in the data
# directory; its age is the sweep's throttle.
SWEEP_STATE = "savings-sweep.json"
SWEEP_LOCK = "savings-sweep.lock"
SWEEP_INTERVAL = 300
SWEEP_MAX_STORES = 2000
# Held while a session's files are read and rewritten, so two writers (a
# hook and a sweep) never put back a smaller figure the other replaced.
PUBLISH_LOCK = "savings-publish.lock"
PUBLISH_LOCK_WAIT = 0.2
# A store pinned to an older plugin version whose ledger changed this
# recently belongs to a session still running that version.
OUTDATED_SECONDS = 30 * 60
# "pending <version>" here asks hooks/session-start.sh to tell the person,
# once per installed version, to run /reload-plugins in their open sessions
# or restart them; it then writes "shown <version>".
UPDATE_NOTICE = "savings-update-notice"
# The marker saying past sessions' cache re-reads were published, once a
# runtime that reads them is installed.
CACHE_READ_BACKFILL_MARKER = "savings-cache-read-backfill"
BACKFILL_MAX_STORES = SWEEP_MAX_STORES
MAX_KINDS = 32
MAX_FILE_BYTES = 8192   # what the runtime accepts
LATER_READS_SECONDS = 0.3
FIGURES = ("count", "bytes_avoided", "est_tokens_avoided")
KIND_NAME = re.compile(r"[a-z_]{1,32}\Z")
TS = re.compile(r"(\d{4}-\d\d-\d\d)T\d\d:\d\d:\d\dZ\Z")
NAME = re.compile(r"[0-9a-f]{64}(\.\d{4}-\d\d-\d\d)?\.json\Z")
VERSION_NUMBERS = re.compile(r"(\d+)\.(\d+)\.(\d+)")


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
    """The UTC day of the earliest line (of every store of the session)."""
    days = [match.group(1) for match in (TS.match(row["ts"]) for row in rows if isinstance(row.get("ts"), str))
            if match]
    return min(days) if days else None


def document(rows, session_id, plugin_version, day=None):
    """The file's content for ``rows`` (``ledger.scan``'s valid lines), or
    None when there is nothing to publish. ``day`` keeps a day already
    published; by default it is the day of the earliest line."""
    return _document(rows, session_key(session_id), plugin_version, day)


def _document(rows, key, plugin_version, day=None):
    first = _first_day(rows)
    if key is None or first is None:
        return None
    day = day if isinstance(day, str) and cache_reads.DAY.match(day) else first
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


def output_tokens(rows):
    """``{kind: tokens}``: the ``est_output_tokens_avoided`` of the ledger's
    lines that carry it (``turn_skipped``: output the spared model calls
    would have generated), counted once per tool call like every figure."""
    out = {}
    for row in ledger.split_duplicates(rows)[0]:
        n = row.get(OUTPUT_FIELD)
        if isinstance(row.get("kind"), str) and type(n) is int and n > 0:
            out[row["kind"]] = min(cache_reads.MAX_TOKENS, out.get(row["kind"], 0) + n)
    return out


def documents(rows, session_id, plugin_version, reads=None, day=None):
    """``{file name: content}`` for ``rows``: ``document``'s file and, with
    ``reads`` (``cache_reads.days``), the cache re-reads on it for its day and
    one ``<session_sha256>.<day>.json`` per later day. Empty when there is
    nothing to publish."""
    return _documents(rows, session_key(session_id), plugin_version, reads, day)


def _documents(rows, key, plugin_version, reads=None, day=None, outputs=None):
    main = _document(rows, key, plugin_version, day)
    if main is None:
        return {}
    for kind, n in (outputs or {}).items():
        if kind in main["kinds"] and type(n) is int and 0 < n <= cache_reads.MAX_TOKENS:
            main["kinds"][kind][OUTPUT_FIELD] = n
    key = main["session_sha256"]
    out = {key + ".json": main}
    for day, kinds in sorted((reads or {}).items()):
        kinds = {kind: n for kind, n in kinds.items()
                 if KIND_NAME.match(kind) and type(n) is int and 0 < n <= cache_reads.MAX_TOKENS}
        if not kinds or not cache_reads.DAY.match(day):
            continue
        doc = main if day == main["day"] else {"v": VERSION, "plugin_version": plugin_version,
                                                 "session_sha256": key, "day": day, "kinds": {}}
        # Only ledger.ORDER's kinds, so a row never passes MAX_KINDS.
        for kind in [k for k in ledger.ORDER if k in kinds]:
            doc["kinds"].setdefault(kind, {"count": 0, "bytes_avoided": 0, "est_tokens_avoided": 0})
            doc["kinds"][kind][cache_reads.FIELD] = kinds[kind]
        if doc is not main and doc["kinds"]:
            out[key + "." + day + ".json"] = doc
    return out


# --- does the runtime read cache re-reads? ---------------------------------

# What the runtime's Go JSON decoder needs to accept the field: a struct tag
# naming it. Go keeps struct tags in the binary for reflection, which
# encoding/json uses, so a runtime that decodes the field holds these bytes
# and one that would refuse it (DisallowUnknownFields) does not.
FIELD_TAG = b'json:"' + cache_reads.FIELD.encode("ascii") + b'"'
FIELD_TAG_PREFIX = FIELD_TAG[:-1]   # also matches a tag with options (",omitempty")
OUTPUT_FIELD = "est_output_tokens_avoided"
OUTPUT_FIELD_TAG_PREFIX = b'json:"' + OUTPUT_FIELD.encode("ascii")
RUNTIME_PROBE = "savings-runtime.json"
OUTPUT_PROBE = "savings-runtime-output.json"
RUNTIME_NAME = "ork-meter-plugin-runtime"
SHA256_HEX = re.compile(r"[0-9a-f]{64}\Z")
_probed = {}


def runtime_package(env, plugin_root=None):
    """``(binary, SHA256 file)`` of the runtime scripts/runtime.sh runs for
    this plugin on this computer: ``runtime/<os>-<arch>/`` of the plugin, or
    ``.local/runtime/<os>-<arch>/`` in a source checkout with
    ``ORK_DEV_RUNTIME=1``. None on a platform no release carries."""
    import platform
    system = platform.system()
    if system.startswith(("MINGW", "MSYS", "CYGWIN")) or system == "Windows":
        os_name = "windows"
    else:
        os_name = {"Darwin": "darwin", "Linux": "linux"}.get(system)
    arch = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}.get(platform.machine().lower())
    target = "%s-%s" % (os_name, arch)
    if target not in ("darwin-amd64", "darwin-arm64", "linux-amd64", "linux-arm64", "windows-amd64"):
        return None
    root = (plugin_root or env.get("CLAUDE_PLUGIN_ROOT")
            or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    package = os.path.join(root, "runtime", target)
    if os.path.exists(os.path.join(root, ".git")) and env.get("ORK_DEV_RUNTIME") == "1":
        package = os.path.join(root, ".local", "runtime", target)
    name = RUNTIME_NAME + (".exe" if os_name == "windows" else "")
    return os.path.join(package, name), os.path.join(package, "SHA256")


def _scan(binary, expected):
    """True when ``binary``'s SHA-256 is ``expected`` and it holds
    ``FIELD_TAG_PREFIX``; False when it lacks it; None when it isn't the
    verified runtime (scripts/runtime.sh would not run it either)."""
    return _scan_for(binary, expected, FIELD_TAG_PREFIX)


def _scan_for(binary, expected, FIELD_TAG_PREFIX):
    import hashlib
    digest, found, tail = hashlib.sha256(), False, b""
    with open(session.fs_path(binary), "rb") as fh:
        while True:
            chunk = fh.read(1 << 20)
            if not chunk:
                break
            digest.update(chunk)
            found = found or FIELD_TAG_PREFIX in tail + chunk
            tail = chunk[-len(FIELD_TAG_PREFIX):]
    return found if digest.hexdigest() == expected else None


def runtime_reads_cache_reads(env, plugin_root=None):
    """True only when the runtime this plugin runs can read a ledger file
    with ``est_cache_read_tokens_avoided``: its verified binary declares the
    field (``FIELD_TAG``). The answer is kept per runtime digest in the data
    directory's ``savings-runtime.json``, so the binary (about 11 MB, a few
    milliseconds) is read once per runtime. False on any doubt. Never raises."""
    try:
        directory = data_dir(env)
        package = runtime_package(env, plugin_root)
        if directory is None or package is None:
            return False
        binary, manifest = package
        with open(session.fs_path(manifest), "r", encoding="ascii") as fh:
            expected = fh.read(100).strip()
        if not SHA256_HEX.match(expected):
            return False
        if expected in _probed:
            return _probed[expected]
        probe = os.path.join(directory, RUNTIME_PROBE)
        known = session.read_json(probe)
        if (isinstance(known, dict) and known.get("runtime_sha256") == expected
                and isinstance(known.get("reads_cache_reads"), bool)):
            _probed[expected] = known["reads_cache_reads"]
            return _probed[expected]
        found = _scan(binary, expected)
        if found is None:
            return False
        _probed[expected] = found
        try:
            session.write_json(probe, {"v": VERSION, "runtime_sha256": expected, "reads_cache_reads": found})
        except OSError:
            pass
        return found
    except Exception:
        return False


def runtime_reads_output_tokens(env, plugin_root=None):
    """True only when the runtime this plugin runs can read and upload
    ``est_output_tokens_avoided`` (contract revision 8): its verified binary
    declares the field (``OUTPUT_FIELD_TAG``), as for the cache re-reads. A
    runtime that declares it sends it only where the server accepts it. Until
    then the figure stays in the ledger and goes out once such a runtime is
    installed. False on any doubt. Never raises."""
    try:
        package = runtime_package(env, plugin_root)
        if package is None:
            return False
        binary, manifest = package
        with open(session.fs_path(manifest), "r", encoding="ascii") as fh:
            expected = fh.read(100).strip()
        if not SHA256_HEX.match(expected):
            return False
        if ("output", expected) in _probed:
            return _probed[("output", expected)]
        directory = data_dir(env)
        probe = os.path.join(directory, OUTPUT_PROBE) if directory else None
        known = session.read_json(probe) if probe else None
        if (isinstance(known, dict) and known.get("runtime_sha256") == expected
                and isinstance(known.get("reads_output_tokens"), bool)):
            _probed[("output", expected)] = known["reads_output_tokens"]
            return known["reads_output_tokens"]
        found = _scan_for(binary, expected, OUTPUT_FIELD_TAG_PREFIX)
        if found is None:
            return False
        _probed[("output", expected)] = found
        if probe:
            try:
                session.write_json(probe, {"v": VERSION, "runtime_sha256": expected, "reads_output_tokens": found})
            except OSError:
                pass
        return found
    except Exception:
        return False


def _session_id(store, rows=None):
    """The session a store belongs to: what ``Store.remember`` recorded, else
    its ledger lines' (all lines of a store carry the same one)."""
    sid = store.session_info().get("session_id")
    if isinstance(sid, str) and sid:
        return sid
    for row in ledger.scan(store)["rows"] if rows is None else rows:
        if isinstance(row.get("session_id"), str) and row["session_id"]:
            return row["session_id"]
    return None


def _write(target, doc):
    """Write ``doc`` to ``target`` unless it already holds exactly that."""
    text = json.dumps(doc, sort_keys=True) + "\n"
    try:
        if session.read_bounded(session.fs_path(target), MAX_FILE_BYTES, follow=False).decode("utf-8") == text:
            return False
    except (OSError, ValueError, UnicodeError):
        pass
    session.private_dir(os.path.dirname(target))
    session.write_private(target, text)
    return True


def _figure(value):
    return value if type(value) is int and 0 <= value <= cache_reads.MAX_TOKENS else None


def _published(target, key):
    """The file at ``target`` when it is one this module wrote for ``key``
    (its day and its figures are what the platform holds), else None."""
    try:
        doc = json.loads(session.read_bounded(session.fs_path(target), MAX_FILE_BYTES, follow=False).decode("utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    if (not isinstance(doc, dict) or doc.get("v") != VERSION or doc.get("session_sha256") != key
            or not isinstance(doc.get("day"), str) or not cache_reads.DAY.match(doc["day"])
            or not isinstance(doc.get("kinds"), dict)):
        return None
    return doc


def _carries_reads(doc):
    """Whether a published file holds a cache re-read figure."""
    return doc is not None and any(isinstance(totals, dict) and _figure(totals.get(cache_reads.FIELD))
                                   for totals in doc["kinds"].values())


def _never_less(doc, before, reads, outputs=False):
    """``doc`` with no figure below what ``before`` (the file it replaces)
    published, and ``before``'s kinds kept. The re-reads field is kept only
    when ``reads``, the output-token field only when ``outputs``: a runtime
    that does not read one refuses the file."""
    if before is None:
        return doc
    kinds = {kind: dict(totals) for kind, totals in doc["kinds"].items()}
    fields = FIGURES + ((cache_reads.FIELD,) if reads else ()) + ((OUTPUT_FIELD,) if outputs else ())
    for kind, was in before["kinds"].items():
        if not isinstance(kind, str) or not KIND_NAME.match(kind) or not isinstance(was, dict):
            continue
        totals = kinds.get(kind, {field: 0 for field in FIGURES})
        for field in fields:
            value = _figure(was.get(field))
            if value is not None and value > totals.get(field, 0):
                totals[field] = value
        if any(totals.get(field) for field in fields) and (kind in kinds or len(kinds) < MAX_KINDS):
            kinds[kind] = totals
    return dict(doc, kinds=kinds)


def _distinct(stores):
    """``stores`` without a second spelling of one directory (``/tmp`` is
    ``/private/tmp`` on macOS): a store counted twice would double a
    session's savings."""
    out, seen = [], set()
    for store in stores:
        try:
            real = session.comparable_path(store.path)
        except (OSError, ValueError):
            continue
        if real not in seen:
            seen.add(real)
            out.append(store)
    return out


def _stores_of(env, store, session_id):
    """``store`` and every other store of ``session_id`` on disk."""
    try:
        others = session.Store.of_session(session_id, env)
    except Exception:
        others = []
    return _distinct([store] + others)


def _publish_session(env, key, stores, plugin_version):
    """Write the files of the session ``key`` (its SHA-256) for the sum of
    its ``stores``, never below what they already hold; the cache re-reads
    only when the runtime reads them. True when any file was written."""
    directory = data_dir(env)
    if directory is None or not isinstance(key, str) or not SHA256_HEX.match(key):
        return False
    rows, reads = [], {}
    for store in stores:
        rows.extend(ledger.scan(store)["rows"])
        for day, kinds in cache_reads.days(store).items():
            total = reads.setdefault(day, {})
            for kind, n in kinds.items():
                if _figure(n):
                    total[kind] = min(cache_reads.MAX_TOKENS, total.get(kind, 0) + n)
    # A skipped model call's re-read is whole when its line is written
    # (ledger.realised_cache_reads): it goes out in the same field, from the
    # ledger itself, so no later prompt adds to it and no compaction resets it.
    for day, kinds in ledger.realised_cache_reads(rows).items():
        total = reads.setdefault(day, {})
        for kind, n in kinds.items():
            total[kind] = min(cache_reads.MAX_TOKENS, total.get(kind, 0) + n)
    # The spared calls' additions, re-read by every later call until the next
    # compaction (hooks/lib/turn_sizing.py): counted again at each publish, so
    # they grow with the session.
    for day, kinds in turn_sizing.later_reads(stores, time.monotonic() + LATER_READS_SECONDS).items():
        total = reads.setdefault(day, {})
        for kind, n in kinds.items():
            if _figure(n):
                total[kind] = min(cache_reads.MAX_TOKENS, total.get(kind, 0) + n)
    outputs = output_tokens(rows) if runtime_reads_output_tokens(env) else None
    if reads and not runtime_reads_cache_reads(env):
        reads = None   # kept in the session stores until the runtime reads them
    folder = os.path.join(directory, DIRECTORY)
    main = os.path.join(folder, key + ".json")
    wrote = False
    with session._lock(os.path.join(directory, PUBLISH_LOCK), wait=PUBLISH_LOCK_WAIT):
        before = _published(main, key)
        for name, doc in _documents(rows, key, plugin_version, reads, before and before["day"], outputs).items():
            target = os.path.join(folder, name)
            was = before if target == main else _published(target, key)
            # Re-reads already published stay when the stores no longer reach
            # them (a store deleted from the temp directory), like every
            # other figure, as long as the runtime still reads the field.
            keep = bool(reads) or (_carries_reads(was) and runtime_reads_cache_reads(env))
            doc = _never_less(doc, was, keep, outputs is not None)
            if len(json.dumps(doc, sort_keys=True)) < MAX_FILE_BYTES:
                wrote = _write(target, doc) or wrote
    return wrote


def publish(env, store, session_id, plugin_version, force=False, now=None):
    """Publish the totals of ``session_id``: ``store``'s and those of its
    other stores (``session.Store.of_session``). Without ``force`` it does
    nothing when the file was written less than ``INTERVAL`` seconds ago.
    Returns True when it wrote. Never raises."""
    try:
        target = path(env, session_id)
        if target is None or not store.has_ledger():
            return False
        now = time.time() if now is None else now
        if not force:
            try:
                if -CLOCK_SLACK <= now - os.stat(session.fs_path(target)).st_mtime < INTERVAL:
                    return False
            except OSError:
                pass
        return _publish_session(env, session_key(session_id), _stores_of(env, store, session_id), plugin_version)
    except Exception:
        return False


# --- the sweep -------------------------------------------------------------

def _store_key(store):
    """The sweep's name for a store: the SHA-256 of its path, so the state
    file holds no path and no session id. ``session.Store.all`` spells each
    store one way (its temp directories are distinct by real path)."""
    spelled = os.path.normcase(os.path.abspath(store.path))
    return hashlib.sha256(spelled.encode("utf-8", "surrogatepass")).hexdigest()


def _signature(store):
    """What changes when the store's savings do: the ledger's and the
    re-read totals' size and time. None without a ledger."""
    out = []
    for name in (store.ledger_path, cache_reads.state_path(store)):
        try:
            info = os.stat(session.fs_path(name))
            out += [info.st_size, info.st_mtime_ns]
        except OSError:
            if name == store.ledger_path:
                return None
            out += [0, 0]
    return out


def _load_state(target):
    """``(records, cursor)`` from the sweep's state file; empty when it is
    missing or damaged. A record is ``{"sig": _signature or None (due),
    "session": session_sha256, "published": a file was written}``."""
    data = session.read_json(target)
    if not isinstance(data, dict) or data.get("v") != VERSION:
        return {}, None
    records = {}
    for name, entry in (data.get("stores") if isinstance(data.get("stores"), dict) else {}).items():
        if (isinstance(name, str) and SHA256_HEX.match(name) and isinstance(entry, dict)
                and (entry.get("sig") is None or isinstance(entry.get("sig"), list))
                and isinstance(entry.get("session"), str) and SHA256_HEX.match(entry["session"])
                and isinstance(entry.get("published"), bool)):
            records[name] = entry
    cursor = data.get("cursor")
    return records, cursor if isinstance(cursor, str) and SHA256_HEX.match(cursor) else None


def _numbers(version):
    match = VERSION_NUMBERS.match(version) if isinstance(version, str) else None
    return tuple(int(n) for n in match.groups()) if match else None


def _outdated(store, plugin_version, now):
    """The store's ledger changed in the last ``OUTDATED_SECONDS`` and its
    session is pinned to a plugin version older than ``plugin_version``."""
    try:
        if now - os.stat(session.fs_path(store.ledger_path)).st_mtime > OUTDATED_SECONDS:
            return False
        pin = json.loads(session.read_bounded(session.fs_path(store.policy_path), 16 * 1024, follow=False))
        pinned, current = _numbers(pin.get("plugin_version")), _numbers(plugin_version)
        return pinned is not None and current is not None and pinned < current
    except Exception:
        return False


def sweep(env, plugin_version, deadline, stores=None, now=None):
    """Publish every session on disk (``session.Store.all``, at most
    ``SWEEP_MAX_STORES`` stores) whose stores changed since they were last
    published, or whose published file is gone, whatever plugin version
    wrote them, with all of the session's stores the sweep knows.

    Bounded by ``deadline`` (``time.monotonic()``): the first half looks at
    the stores (a cut look continues from that store at the next sweep), the
    rest publishes. Nothing is marked done before it is published, so what a
    sweep does not reach the next one does. One sweep at a time per data
    directory; a sweep that finds another running returns at once.

    Returns ``{"published": sessions written, "outdated": a store pinned to an
    older version is still growing}``. Never raises."""
    result = {"published": 0, "outdated": False}
    try:
        directory = data_dir(env)
        if directory is None:
            return result
        now = time.time() if now is None else now
        look_until = time.monotonic() + max(0.0, deadline - time.monotonic()) / 2
        session.private_dir(directory)
        with session._lock(os.path.join(directory, SWEEP_LOCK), wait=0, stale=SWEEP_INTERVAL) as held:
            if not held:
                return result
            state_path = os.path.join(directory, SWEEP_STATE)
            known, cursor = _load_state(state_path)
            listed = list(session.Store.all(env) if stores is None else stores)[:SWEEP_MAX_STORES]
            names = [_store_key(store) for store in listed]
            # Stores no longer on disk are forgotten.
            records = {name: known[name] for name in names if name in known}
            order = list(range(len(listed)))
            if cursor in names:
                start = names.index(cursor)
                order = order[start:] + order[:start]
            cursor = None
            for index in order:
                if time.monotonic() >= look_until:
                    cursor = names[index]   # the next sweep looks from here
                    break
                store, name = listed[index], names[index]
                signature = _signature(store)
                entry = records.get(name)
                if signature is None:
                    records.pop(name, None)
                    continue
                if entry is not None and entry["sig"] == signature:
                    main = os.path.join(directory, DIRECTORY, entry["session"] + ".json")
                    if entry["published"] and not os.path.exists(session.fs_path(main)):
                        records[name] = dict(entry, sig=None)   # pruned: due again
                elif entry is None or entry["sig"] is not None:
                    key = session_key(_session_id(store))
                    if key is None:
                        records.pop(name, None)
                        continue
                    records[name] = {"sig": None, "session": key, "published": bool(entry and entry["published"])}
                if not result["outdated"]:
                    result["outdated"] = _outdated(store, plugin_version, now)
            groups = {}
            for store, name in zip(listed, names):
                if name in records:
                    groups.setdefault(records[name]["session"], []).append((store, name))
            due = sorted(key for key, members in groups.items() if any(records[name]["sig"] is None
                                                                        for _store, name in members))
            for key in due:
                if time.monotonic() >= deadline:
                    break   # still due: the next sweep publishes it
                members = groups[key]
                signatures = [_signature(store) for store, _name in members]
                if _publish_session(env, key, [store for store, _name in members], plugin_version):
                    result["published"] += 1
                done = os.path.exists(session.fs_path(os.path.join(directory, DIRECTORY, key + ".json")))
                for (_store, name), signature in zip(members, signatures):
                    if signature is None:
                        records.pop(name, None)
                    else:
                        records[name] = {"sig": signature, "session": key, "published": done}
            session.write_json(state_path, {"v": VERSION, "cursor": cursor, "stores": records})
            if result["outdated"]:
                _note_outdated(directory, plugin_version)
    except Exception:
        pass
    return result


def sweep_if_due(env, deadline, now=None):
    """``sweep`` from ``hook.run``: only once a SessionStart has swept (the
    state file exists) and at most every ``SWEEP_INTERVAL`` seconds. Returns
    ``sweep``'s result, or None when it did not run. Never raises."""
    try:
        directory = data_dir(env)
        if directory is None:
            return None
        now = time.time() if now is None else now
        age = now - os.stat(session.fs_path(os.path.join(directory, SWEEP_STATE))).st_mtime
        if -CLOCK_SLACK <= age < SWEEP_INTERVAL:
            return None
        import features
        return sweep(env, features.plugin_version(env), deadline, now=now)
    except Exception:
        return None


def _note_outdated(directory, plugin_version):
    """Leave ``pending <version>`` in ``UPDATE_NOTICE`` unless this version's
    notice is already pending or shown. Never raises."""
    try:
        if not isinstance(plugin_version, str) or not re.match(r"[0-9][0-9A-Za-z.+-]{0,39}\Z", plugin_version):
            return
        target = os.path.join(directory, UPDATE_NOTICE)
        try:
            words = session.read_bounded(session.fs_path(target), 128, follow=False).decode("utf-8").split()
        except (OSError, ValueError, UnicodeError):
            words = []
        if len(words) == 2 and words[1] == plugin_version and words[0] in ("pending", "shown"):
            return
        session.write_private(target, "pending %s\n" % plugin_version)
    except Exception:
        pass


def backfill_cache_reads(env, plugin_version, deadline, stores=None):
    """Once a runtime that reads cache re-reads is installed
    (``runtime_reads_cache_reads``), republish every session still on disk
    whose re-reads were held back for an older one: those with counted
    re-reads (``cache_reads.days``) and a published file that has not been
    pruned, with all of the session's stores. Until ``deadline``
    (``time.monotonic()``); once all were handled, writes
    ``CACHE_READ_BACKFILL_MARKER``. Returns the number republished. Never
    raises."""
    published = 0
    try:
        directory = data_dir(env)
        if directory is None:
            return 0
        marker = os.path.join(directory, CACHE_READ_BACKFILL_MARKER)
        if os.path.exists(session.fs_path(marker)) or not runtime_reads_cache_reads(env):
            return 0
        stores = session.Store.all(env) if stores is None else stores
        for store in stores[:BACKFILL_MAX_STORES]:
            if time.monotonic() >= deadline:
                return published   # not finished: the next session continues
            if not cache_reads.days(store):
                continue
            sid = _session_id(store)
            target = path(env, sid)
            if target is None or not os.path.exists(session.fs_path(target)):
                continue
            if _publish_session(env, session_key(sid), _stores_of(env, store, sid), plugin_version):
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
