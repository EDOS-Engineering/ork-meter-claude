"""The person's savings line at session start (hooks/trim-session.py).

Showing the person what Ork Meter saved is the most important thing the
plugin does. On ``startup`` and ``resume`` (never ``clear``, ``compact`` or
``fork``) with savings on, the session-start hook shows one line::

    Ork Meter saved an estimated 536,412 tokens in 12 sessions over the last 7 days. Dashboard: https://orkmeter.com/

Results only, never a method (CTO rule, 2026-12-11), and labelled an
estimate. Built from local files alone, never the network:

* the figures from the files the runtime uploads,
  ``$CLAUDE_PLUGIN_DATA/savings/<session_sha256>.json``
  (hooks/lib/savings_publish.py): the sum of every kind's
  ``est_tokens_avoided`` over the files whose ``day`` (the UTC day the
  session started) is one of the last ``DAYS`` UTC days, today included, and
  the number of those sessions that saved anything. The per-day files
  (``<sha>.<day>.json``) carry cache re-reads only and are not read. A file
  that is not one of ours (wrong shape, too large, a link) is skipped, as
  the runtime refuses it too, so the line counts what the dashboard counts;
* the dashboard address: the https origin this computer is connected to, as
  the runtime keeps it (``entitlement.read_connection``), the origin the
  runtime's own session-start lines name.

Nothing is shown when the estimate is 0, when the account is not entitled
or not connected (``features.status_line`` speaks then, or the runtime asks
the person to connect), when the files can't be read in time, when
``ORK_METER_SAVINGS_LINE`` is off (``features.savings_line_on``), or when this computer is configured for
another origin than the one it is connected to, or its configured origin
can't be read (``project_env.configured_origin``): the runtime's own line then
says nothing is being sent, and a dashboard address would contradict it.
Bounded by a deadline; never raises.
"""

import datetime
import json
import os

import entitlement
import features
import project_env
import savings_publish

DAYS = 7
MAX_FILES = 4000   # 30 days of files (savings_publish.PRUNE_SECONDS) at well over a hundred sessions a day
MAX_FILE_BYTES = 8192
DAY_SECONDS = 24 * 3600


def _day(text):
    try:
        return datetime.date.fromisoformat(text) if isinstance(text, str) and len(text) == 10 else None
    except ValueError:
        return None


def _tokens(document):
    """The estimate in one published file, or None when it is not one of ours."""
    if not isinstance(document, dict) or document.get("v") != savings_publish.VERSION:
        return None
    kinds = document.get("kinds")
    if not isinstance(kinds, dict) or not kinds:
        return None
    total = 0
    for figures in kinds.values():
        value = figures.get("est_tokens_avoided") if isinstance(figures, dict) else None
        if type(value) is not int or value < 0:
            return None
        total += value
    return total


def totals(env, now, deadline, monotonic):
    """``(estimated tokens, sessions)`` over the last ``DAYS`` UTC days, or
    None when the files can't be read before ``deadline`` (``monotonic()``)."""
    data = savings_publish.data_dir(env)
    if data is None:
        return None
    today = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).date()
    first = today - datetime.timedelta(days=DAYS - 1)
    # A file last written before the window opened holds a session that
    # started before it: skipped unread (a day of slack for clock rounding).
    oldest = datetime.datetime(first.year, first.month, first.day, tzinfo=datetime.timezone.utc).timestamp() - DAY_SECONDS
    tokens = sessions = seen = 0
    try:
        entries = os.scandir(os.path.join(data, savings_publish.DIRECTORY))
    except FileNotFoundError:
        return 0, 0
    except OSError:
        return None
    with entries:
        for entry in entries:
            if monotonic() > deadline:
                return None
            seen += 1
            if seen > MAX_FILES:
                return None
            name = entry.name
            if not savings_publish.NAME.match(name) or name.count(".") != 1:
                continue   # another program's file, or a later day's cache re-reads
            try:
                info = entry.stat(follow_symlinks=False)
                if not entry.is_file(follow_symlinks=False) or info.st_size > MAX_FILE_BYTES or info.st_mtime < oldest:
                    continue
                with open(entry.path, "rb") as stream:
                    document = json.loads(stream.read(MAX_FILE_BYTES + 1).decode("utf-8"))
            except (OSError, ValueError):
                continue
            day = _day(document.get("day")) if isinstance(document, dict) else None
            saved = _tokens(document)
            if day is None or saved is None or not first <= day <= today or saved <= 0:
                continue
            tokens += saved
            sessions += 1
    return tokens, sessions


def dashboard(env, payload=None):
    """The dashboard address (``<origin>/``) of the origin this computer is
    connected to, or None when there is none, it can't be read, or this
    computer is configured for another origin (or one that can't be read)."""
    data = entitlement.data_dir(env)
    if data is None:
        return None
    try:
        _reference, origin = entitlement.read_connection(os.path.join(data, entitlement.CONNECTION_FILE))
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None
    configured = project_env.configured_origin(env, payload)
    if configured is not None and configured != origin:
        return None
    return origin + "/"


def line(env, now, deadline, monotonic, payload=None):
    """The savings line, or None (see the module docstring). Never raises."""
    try:
        if not features.savings_line_on(env) or getattr(env, "entitlement", None) != entitlement.ENTITLED:
            return None
        if features.status_line(env) is not None:
            return None   # savings are off in this session: that line says so
        address = dashboard(env, payload)
        if address is None:
            return None
        figures = totals(env, now, deadline, monotonic)
        if figures is None or figures[0] <= 0:
            return None
        tokens, sessions = figures
        return "Ork Meter saved an estimated %s tokens in %d session%s over the last %d days. Dashboard: %s" % (
            "{:,}".format(tokens), sessions, "" if sessions == 1 else "s", DAYS, address)
    except Exception:
        return None
