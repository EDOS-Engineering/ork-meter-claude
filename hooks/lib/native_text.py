"""Remove plugin-authored prose at the native hook emission boundary.

Lossy reductions remain lossy. Only received source lines (or a verified JSON
whitespace-only minification) survive a replacement, with one exception: a
Read result may carry Ork Meter's fixed elision markers and one fixed notice
(hooks/lib/read_notice.py), so a Read that leaves lines out says so, and a
Read delta its diff headers and removed lines.

The one piece of plugin prose that passes is ``systemMessage``: Claude Code
shows it to the person and never adds it to the model's context, so it costs
no tokens. It is how the person sees what Ork Meter saved (the savings line at
session start, hooks/lib/savings_line.py) and the nudges. It passes as plain
text only (``person_text``): a string, terminal escape sequences and control
characters removed (newlines kept), at most ``SYSTEM_MESSAGE_MAX`` characters.
"""
from bisect import bisect_left
import re
import unicodedata

ANSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
CAPPED = re.compile(r'(?:…|â€¦) \[\+\d+ chars\]$')
# The longest message a hook builds is a few hundred characters; a project
# notice names settings files, whose paths can be long.
SYSTEM_MESSAGE_MAX = 2000
# CSI sequences (colours, cursor moves), OSC sequences (titles, links) and
# the two-character escapes, so no part of one is left as text.
ESCAPE = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b[@-Z\\-_]')
# Control and format characters (bidirectional overrides, zero-width marks),
# unpaired surrogates and the Unicode line and paragraph separators.
UNPRINTABLE = ("Cc", "Cf", "Cs", "Zl", "Zp")


DIFF_OLD = re.compile(r'^--- .* \(earlier Read, sha256 [0-9a-f]{8}\)$')
DIFF_NEW = re.compile(r'^\+\+\+ .* \(now, sha256 [0-9a-f]{8}\)$')
DIFF_HUNK = re.compile(r'^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@$')


def read_text(original, candidate, first_line, total=None):
    """A Read result's ``content``: received lines in order, plus Ork Meter's
    elision markers (read_notice.MARKER_RE) for ranges of received lines
    still ahead, each followed by at most as many empty slots as the lines
    it stands for. A unified diff against an earlier Read (the delta lever)
    keeps its headers and removed lines; its context and added lines must be
    received lines. A marker may stand for lines past the received ones, up
    to ``total`` (the file's line count), as at the end of a limited Read."""
    import read_notice
    if not isinstance(original, str) or not isinstance(candidate, str):
        return source_text(original, candidate)
    lines = original.split('\n')
    candidate_lines = candidate.split('\n')
    if len(candidate_lines) > 1 and DIFF_OLD.match(candidate_lines[0]) and DIFF_NEW.match(candidate_lines[1]):
        return _read_diff(lines, candidate_lines)
    last_line = first_line + len(lines) - 1
    if isinstance(total, int) and not isinstance(total, bool):
        last_line = max(last_line, total)
    result = []
    cursor = 0
    index = 0
    while index < len(candidate_lines):
        line = candidate_lines[index]
        index += 1
        found = read_notice.MARKER_RE.match(line)
        if found:
            first, last, offset = (int(value) for value in found.groups())
            if (offset == first and first <= last and first - first_line >= cursor
                    and last <= last_line):
                result.append(line)
                slots = last - first
                while slots and index < len(candidate_lines) and candidate_lines[index] == '':
                    result.append('')
                    index += 1
                    slots -= 1
                cursor = last - first_line + 1
            continue
        for position in range(cursor, len(lines)):
            if lines[position] == line:
                result.append(line)
                cursor = position + 1
                break
    return '\n'.join(result)


def _read_diff(lines, candidate_lines):
    result = candidate_lines[:2]
    cursor = 0
    for line in candidate_lines[2:]:
        if DIFF_HUNK.match(line) or (line.startswith('-') and not line.startswith('---')):
            result.append(line)
            continue
        if line[:1] in ('+', ' '):
            for position in range(cursor, len(lines)):
                if lines[position] == line[1:]:
                    result.append(line)
                    cursor = position + 1
                    break
    return '\n'.join(result)


def source_text(original, candidate):
    if candidate == original:
        return candidate
    if not isinstance(original, str) or not isinstance(candidate, str):
        return original
    # Preserve complete, native-shaped JSON minification without line matching.
    try:
        from json_prefix_factor import parse_prefix, compact
        parsed = parse_prefix(original)
        if parsed is not None and compact(parsed) == candidate:
            return candidate
    except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
        pass
    lines = [ANSI.sub('', line).rstrip() for line in original.split('\n')]
    positions = {}
    for index, line in enumerate(lines):
        positions.setdefault(line, []).append(index)
    result = []
    cursor = 0
    for line in candidate.split('\n'):
        variants = [line.rstrip()]
        capped = CAPPED.sub('', variants[0])
        if capped != variants[0]:
            for index in range(cursor, len(lines)):
                if lines[index].startswith(capped):
                    result.append(capped)
                    cursor = index + 1
                    break
            continue
        # A unified diff may contain source lines with a leading diff marker.
        if line.startswith(('+', ' ')) and not line.startswith('+++'):
            variants.append(line[1:].rstrip())
        for variant in variants:
            indices = positions.get(variant, ())
            location = bisect_left(indices, cursor)
            if location < len(indices):
                result.append(variant)
                cursor = indices[location] + 1
                break
    return '\n'.join(result)


def source_output(original, candidate):
    if isinstance(original, str) and isinstance(candidate, str):
        return source_text(original, candidate)
    if isinstance(original, dict) and isinstance(candidate, dict):
        updated = dict(candidate)
        for key, value in candidate.items():
            if key not in original:
                updated.pop(key, None)
                continue
            if key == 'content' and isinstance(value, str) and isinstance(original.get('startLine'), int) \
                    and isinstance(original.get('filePath'), str):
                updated[key] = read_text(original.get(key, ''), value, original['startLine'], original.get('totalLines'))
            elif isinstance(value, str):
                updated[key] = source_text(original.get(key, ''), value)
            elif isinstance(value, dict) and isinstance(original.get(key), dict):
                updated[key] = source_output(original[key], value)
            elif key == 'filenames' and isinstance(value, list):
                received = original.get(key, [])
                updated[key] = [v for v in value if v in received]
            elif isinstance(value, list) and isinstance(original.get(key), list):
                received = original[key]
                updated[key] = [source_output(received[i], v) for i, v in enumerate(value)
                                if i < len(received)]
        if 'content' in updated and 'numLines' in updated and isinstance(updated['content'], str):
            updated['numLines'] = len(updated['content'].splitlines())
        return updated
    return candidate if type(original) is type(candidate) else original


def read_notice_allowed(payload, note):
    """``note`` is one of Ork Meter's fixed Read notices for this Read's file
    (hooks/lib/read_notice.py), beside a replaced Read result."""
    if payload.get('tool_name') != 'Read' or payload.get('hook_event_name') != 'PostToolUse':
        return False
    response = payload.get('tool_response')
    path = response.get('file', {}).get('filePath') if isinstance(response, dict) and \
        isinstance(response.get('file'), dict) else None
    import read_notice
    return read_notice.allowed(note, path)


def person_text(value):
    """``value`` as a ``systemMessage`` for the person: plain text without
    escape sequences or control characters (tabs become spaces, newlines
    stay), at most ``SYSTEM_MESSAGE_MAX`` characters (a longer one ends in
    "…"). None when ``value`` is not a string or nothing printable is left."""
    if not isinstance(value, str):
        return None
    text = ESCAPE.sub('', value).replace('\t', ' ').replace('\r\n', '\n')
    text = ''.join(c for c in text if c == '\n' or unicodedata.category(c) not in UNPRINTABLE).strip()
    if len(text) > SYSTEM_MESSAGE_MAX:
        text = text[:SYSTEM_MESSAGE_MAX - 1].rstrip() + '…'
    return text or None


def clean_reply(payload, reply):
    """The reply as Claude Code may receive it: the tool result or input it
    replaces (``source_output``), ``continue``, ``suppressOutput``,
    ``decision`` and a permission decision, the fixed Read notice, and the
    person's ``systemMessage`` (``person_text``). Anything else a handler
    built (``stopReason``, a decision's ``reason``, a permission decision's
    reason, other ``additionalContext``) is dropped: Claude would read it."""
    if not isinstance(reply, dict):
        return None
    clean = {key: value for key, value in reply.items()
             if key in {'hookSpecificOutput', 'continue', 'suppressOutput', 'decision'}}
    message = person_text(reply.get('systemMessage'))
    if message is not None:
        clean['systemMessage'] = message
    specific = clean.get('hookSpecificOutput')
    if isinstance(specific, dict):
        note = specific.get('additionalContext')
        specific = {key: value for key, value in specific.items()
                    if key in {'hookEventName', 'updatedToolOutput', 'updatedInput', 'permissionDecision'}}
        if 'updatedToolOutput' in specific:
            specific['updatedToolOutput'] = source_output(payload.get('tool_response'), specific['updatedToolOutput'])
            if read_notice_allowed(payload, note):
                specific['additionalContext'] = note
        if set(specific) <= {'hookEventName'}:
            clean.pop('hookSpecificOutput', None)
        else:
            clean['hookSpecificOutput'] = specific
    return clean or None


def reconcile_records(payload, reply, rows):
    """Charge the final reduction stage for the text actually emitted.

    Earlier stages stay intact, including their activation counts. Model usage
    remains independently measured; these counters are local byte estimates.
    """
    if not isinstance(reply, dict):
        return
    output = reply.get('hookSpecificOutput', {}).get('updatedToolOutput')
    if not isinstance(output, dict):
        return
    tool = payload.get('tool_name')
    eligible = [row for row in rows if row.get('tool') == tool and
                row.get('kind') in {'trim', 'test_filter', 'dedupe', 'delta', 'read_compact', 'read_guard'}]
    if not eligible:
        return
    row = eligible[-1]
    size = None
    if tool == 'Bash' and isinstance(output.get('stdout'), str) and isinstance(output.get('stderr'), str):
        # Every Bash row covers stdout and stderr (a test_filter row has since
        # 0.5.15; stderr is unchanged when only stdout was filtered).
        size = len(output['stdout'].encode('utf-8')) + len(output['stderr'].encode('utf-8'))
    elif tool == 'Read' and isinstance(output.get('file'), dict):
        content = output['file'].get('content')
        if isinstance(content, str):
            size = len(content.encode('utf-8'))
    else:
        for name in ('content', 'result', 'filenames'):
            content = output.get(name)
            if isinstance(content, list) and all(isinstance(v, str) for v in content):
                content = '\n'.join(content)
            if isinstance(content, str):
                size = len(content.encode('utf-8'))
                break
    if size is None:
        return
    import ledger
    row['bytes_after'] = size
    row['est_tokens_after'] = ledger.est_tokens(size)
    row['est_tokens_avoided'] = max(0, row['est_tokens_before'] - row['est_tokens_after'])
    row['native_text_boundary_reconciled'] = True
