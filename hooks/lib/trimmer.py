"""Tool-output trimming: pure functions over text, no I/O, no environment.

The hook scripts call ``trim_text`` (head/tail elision for Bash, Grep, Glob
and WebFetch text), ``trim_list`` (Glob and Grep file lists), ``trim_head``
(Read: head only, so the line numbers Claude Code prints stay right) and
``filter_test_output`` (test-runner noise). Every function is deterministic
and keeps error-looking lines, so a trimmed result still shows what failed.
Budgets are arguments; hooks/lib/features.py declares them.
"""

import re
import shlex
from evidence_formats import ANSI as ANSI_RE, unsupported_line_format as _unsupported_line_format


LINE_CAP = 2000            # chars kept of any single line
REPEAT_MIN = 3             # identical consecutive lines collapsed at this run length
HEAD_SHARE = 0.6           # head gets 60% of the budget, tail 40%
FIRST_LINES = 15           # lines shown for a repeated identical Read

ERROR_RE = re.compile(
    r"error|fail|panic|traceback|exception|fatal|denied|timeout|exit code", re.IGNORECASE
)

# Lines that only say a test passed. Only these are removed by the filter;
# anything the filter can't classify stays, so failures keep their context.
PASS_LINE_RE = re.compile(
    r"^\s*(?:"
    r"=== (?:RUN|PAUSE|CONT)\s+\S+"                      # go test -v
    r"|--- PASS: .*"                                      # go test -v
    r"|ok\s+\S+\s+(?:\(cached\)|[\d.]+s)(?:\s+coverage:.*)?"  # go package summary
    r"|\S+\.py(?:::\S+)?\s+PASSED(?:\s+\[\s*\d+%\])?"    # pytest -v
    r"|\S+\.py\s+[.]+(?:\s+\[\s*\d+%\])?"                 # pytest passing progress only
    r"|PASSED \S+\.py::\S+"                                 # pytest -rA short test summary
    r"|test \S+ \.\.\. ok"                                # cargo passing assertions only
    r"|(?:✓|✔|√)\s.*"                                    # jest, vitest, mocha
    r"|PASS\s+\S+(?:\s+\([\d.]+\s*m?s\))?"               # jest suite line
    r"|\S+(?: > \S+)* PASSED"                            # gradle
    r"|\[INFO\] Tests run: \d+, Failures: 0, Errors: 0, Skipped: 0(?:\D.*)?"  # maven, no skipped coverage
    r")\s*$"
)
PYTEST_PLAIN_PASS_RE = re.compile(
    r"^\s*\S+\.py(?:::[^\s\[\]]+)+\s+PASSED(?:\s+\[\s*\d+%\])?\s*$"
)
PYTEST_NAMED_PASS_RE = re.compile(r"^\s*\S+\.py::\S+\s+PASSED(?:\s+\[\s*\d+%\])?\s*$")
PYTEST_SUMMARY_PASS_RE = re.compile(r"^PASSED \S+\.py::\S+\s*$")
MAX_PLAIN_PYTEST_PASSES = 8
GO_PASS_RE = re.compile(r"^\s*--- PASS:\s+(.+?)\s+\([^)]*\)\s*$")
GO_ACTIVITY_RE = re.compile(r"^\s*=== (?:RUN|PAUSE|CONT)\s+(.+?)\s*$")
MIN_FILTER_LINES = 3       # don't bother noting fewer omitted lines than this
SKIP_LINE_RE = re.compile(r"\b(?:skip(?:ped|s|ping)?|ignored|xfail(?:ed)?|xpass(?:ed)?|pending|todo)\b", re.IGNORECASE)
NO_SKIPS_RE = re.compile(r"\bSkipped:\s*0\b")   # maven's summary: not skip evidence


def nbytes(text):
    return len(text.encode("utf-8", "replace"))


def strip_ansi(text):
    return ANSI_RE.sub("", text)


def mandatory_line(text):
    """Keep failure diagnostics and evidence of skipped/unexecuted coverage."""
    return ERROR_RE.search(text) is not None or SKIP_LINE_RE.search(text) is not None


# Every line ``mandatory_line`` accepts contains one of these words once
# lower-cased. Scanning the joined, lower-cased text for them with str.find
# is far cheaper than two case-insensitive regex searches per line, which
# cost about 1.5 s on a 6 MB log (#130). Only lines holding a word are then
# checked with ``mandatory_line`` itself, so the result is the same.
_MANDATORY_WORDS = ("error", "fail", "panic", "traceback", "exception", "fatal", "denied", "timeout",
                    "exit code", "skip", "ignored", "xpass", "pending", "todo")
# The only characters re.IGNORECASE equates with an ASCII letter of those
# words that str.lower() does not map to that letter (tests check this
# against every code point). Folding them first keeps the prefilter a
# superset of what the regexes match.
_FOLD = {0x130: "i", 0x131: "i", 0x17F: "s"}


def _mandatory_indices(lines):
    """Indices of ``lines`` that ``mandatory_line`` accepts, in order."""
    text = "\n".join(lines)
    if not text.isascii() and any(chr(code) in text for code in _FOLD):
        text = text.translate(_FOLD)
    text = text.lower()
    find = text.find
    starts = set()
    for word in _MANDATORY_WORDS:
        pos = find(word)
        while pos != -1:
            line_start = text.rfind("\n", 0, pos) + 1
            starts.add(line_start)
            end = find("\n", pos)
            if end == -1:
                break
            pos = find(word, end)
    if not starts:
        return []
    found = []
    idx = 0
    previous = 0
    for start in sorted(starts):
        # Count newlines in the folded text itself: lower() may change a
        # line's length but never its number of newlines.
        idx += text.count("\n", previous, start)
        previous = start
        if mandatory_line(lines[idx]):
            found.append(idx)
    return found


def unsupported_line_format(text):
    """Conservative guard; generic line elision cannot preserve these formats.

    Inspect syntax without parsing/re-serializing structured values. Broken or
    partial JSON-like payloads also pass through. Bracketed log tags such as
    [build] remain eligible; scalar numbers, JSON/JSONL, markup and binary-like
    received text need their own schema-aware reducer.
    """
    return _unsupported_line_format(text, allow_log_tags=True)


def _normalise(text):
    """ANSI stripped, trailing whitespace removed, repeats collapsed, long
    lines capped: ``(lines, mandatory, protected)``, with the sorted indices
    of the mandatory lines and, when no line was capped, the lines'
    ``_diagnostic_indices`` (else None: capping can change them).

    The input is scanned for mandatory lines once (#130); collapsed and
    capped lines are the only ones whose status can change, and those are
    checked one by one.
    """
    lines = strip_ansi(text).split("\n")
    lines = [line.rstrip() for line in lines]
    mandatory = set(_mandatory_indices(lines))
    protected = _diagnostic_indices(lines, mandatory)
    out = []
    out_mandatory = []
    i = 0
    n = len(lines)
    while i < n:
        j = i + 1
        while j < n and lines[j] == lines[i] and i not in protected and j not in protected:
            j += 1
        run = j - i
        if i in mandatory:
            out_mandatory.append(len(out))
        out.append(lines[i])
        if run >= REPEAT_MIN and i not in mandatory:
            marker = "… (repeated %d×)" % run
            if mandatory_line(marker):
                out_mandatory.append(len(out))
            out.append(marker)
        else:
            # The copies equal lines[i], so they share its status.
            if i in mandatory:
                out_mandatory.extend(range(len(out), len(out) + j - i - 1))
            out.extend(lines[i + 1:j])
        i = j
    capped = []
    protected = _diagnostic_indices(out, out_mandatory)
    out_mandatory = set(out_mandatory)
    any_capped = False
    for idx, line in enumerate(out):
        if len(line) > LINE_CAP and idx not in protected:
            any_capped = True
            line = line[:LINE_CAP] + "… [+%d chars]" % (len(line) - LINE_CAP)
            # A cut can create a match (a word now followed by "…") or, in
            # principle, remove one; recheck the new line.
            if mandatory_line(line):
                out_mandatory.add(idx)
            else:
                out_mandatory.discard(idx)
        capped.append(line)
    return capped, sorted(out_mandatory), None if any_capped else protected


def _sizes(lines):
    return [nbytes(line) + 1 for line in lines]


def _split(sizes, budget):
    """Indices (i, j): keep lines[:i] and lines[j:], elide lines[i:j]."""
    n = len(sizes)
    head_budget = int(budget * HEAD_SHARE)
    tail_budget = budget - head_budget
    i = 0
    used = 0
    while i < n and used + sizes[i] <= head_budget:
        used += sizes[i]
        i += 1
    j = n
    used = 0
    while j > i and used + sizes[j - 1] <= tail_budget:
        used += sizes[j - 1]
        j -= 1
    return i, j


def _small_pytest_indices(lines):
    """The named pytest passes when there are at most MAX_PLAIN_PYTEST_PASSES,
    else the plain ones among them when there are at most that many, else none."""
    # Every pattern needs the literal "PASSED"; testing for it first skips
    # the regex calls on every other line. Plain passes are named passes, so
    # once more than the maximum are plain the answer is none, and a long
    # pytest -v log stops scanning after a few lines (#190).
    named, plain = set(), set()
    for i, line in enumerate(lines):
        if "PASSED" in line and (PYTEST_NAMED_PASS_RE.fullmatch(line) or PYTEST_SUMMARY_PASS_RE.fullmatch(line)):
            named.add(i)
            if PYTEST_PLAIN_PASS_RE.fullmatch(line):
                plain.add(i)
                if len(plain) > MAX_PLAIN_PYTEST_PASSES:
                    return set()
    return named if len(named) <= MAX_PLAIN_PYTEST_PASSES else plain


def _diagnostic_indices(lines, mandatory=None):
    """Keep bounded neighboring evidence, including locations and expected values.

    ``mandatory`` is ``_mandatory_indices(lines)`` when the caller has it."""
    kept = _small_pytest_indices(lines)
    for idx in _mandatory_indices(lines) if mandatory is None else mandatory:
        kept.update(range(max(0, idx - 3), min(len(lines), idx + 9)))
    return kept


def trim_text(text, budget, checked=False):
    """Head/tail elision of ``text`` to about ``budget`` bytes.

    Returns ``(new_text, info)``; ``info`` is None when nothing changed.
    The marker between head and tail states what was elided, and
    error-looking lines from the elided range are kept under it.
    ``checked``: the caller already found ``unsupported_line_format`` false
    for this exact text, so it is not scanned again (#190).
    """
    if not checked and unsupported_line_format(text):
        return text, None
    before = nbytes(text)
    if before <= budget:
        return text, None
    lines, mandatory, protected = _normalise(text)
    normalised = "\n".join(lines)
    info = {"bytes_before": before, "lines_elided": 0, "bytes_elided": 0, "error_lines_kept": 0}
    if nbytes(normalised) <= budget:
        info["bytes_after"] = nbytes(normalised)
        return normalised, info
    sizes = _sizes(lines)
    marker_reserve = 320
    i, j = _split(sizes, max(512, budget - marker_reserve))
    if protected is None:
        protected = _diagnostic_indices(lines, mandatory)
    errors = [lines[idx] for idx in range(i, j) if idx in protected]
    reserve = marker_reserve + sum(nbytes(e) + 1 for e in errors)
    i, j = _split(sizes, max(budget // 2, budget - reserve))
    errors = [lines[idx] for idx in range(i, j) if idx in protected]
    diagnostic_count = sum(mandatory_line(line) for line in errors)
    omitted = [lines[idx] for idx in range(i, j) if idx not in protected]
    elided_bytes = sum(nbytes(line) + 1 for line in omitted)
    marker = ["… [Ork Meter: %d lines (%d bytes) not shown here]" % (len(omitted), elided_bytes)]
    if errors:
        marker[0] = "… [Ork Meter: %d lines (%d bytes) not shown here; %d diagnostic/context lines from that range follow]" % (
            len(omitted), elided_bytes, len(errors))
        marker.extend(errors)
        marker.append("… [end of that range]")
    out = lines[:i] + marker + lines[j:]
    new_text = "\n".join(out)
    if nbytes(new_text) >= before:
        return text, None
    info.update({"lines_elided": len(omitted), "bytes_elided": elided_bytes,
                 "error_lines_kept": diagnostic_count,
                 "context_lines_kept": len(errors) - diagnostic_count, "bytes_after": nbytes(new_text)})
    return new_text, info


def trim_list(items, budget):
    """Head/tail elision of a list of strings (file paths)."""
    if not all(isinstance(item, str) for item in items):
        return items, None
    before = sum(nbytes(item) + 1 for item in items)
    if before <= budget:
        return items, None
    sizes = _sizes(items)
    i, j = _split(sizes, max(512, budget - 160))
    elided = items[i:j]
    marker = "… [Ork Meter: %d entries (%d bytes) not shown here]" % (len(elided), sum(sizes[i:j]))
    out = items[:i] + [marker] + items[j:]
    info = {"bytes_before": before, "lines_elided": len(elided), "bytes_elided": sum(sizes[i:j]),
            "error_lines_kept": 0, "bytes_after": sum(nbytes(item) + 1 for item in out)}
    return out, info


def trim_head(text, budget, start_line=1):
    """Keep whole Read lines within ``budget``, or a prefix of an oversized first line.

    Returns ``(head_text, info)``. ``info`` is None when nothing changed;
    otherwise it names the first and last elided line (numbered as the
    file is numbered, from ``start_line``) and the error-looking lines in
    the elided range with their real line numbers.
    """
    before = nbytes(text)
    if before <= budget:
        return text, None
    lines = text.split("\n")
    sizes = _sizes(lines)
    i = 0
    used = 0
    while i < len(lines) and used + sizes[i] <= budget:
        used += sizes[i]
        i += 1
    if i >= len(lines):
        return text, None
    kept = lines[:i]
    partial_line = i == 0
    if partial_line:
        # A prefix of one oversized line is preferable to an unbounded result.
        kept = [lines[0].encode("utf-8", "replace")[:budget].decode("utf-8", "ignore")]
    # Complete diagnostics: mandatory evidence may exceed the budget.
    errors = ["line %d: %s" % (start_line + i + idx, lines[i + idx]) for idx in _mandatory_indices(lines[i:])]
    head = "\n".join(kept)
    info = {
        "bytes_before": before,
        "bytes_after": nbytes(head),
        "lines_kept": len(kept),
        "partial_line": partial_line,
        "lines_elided": len(lines) - i,
        "bytes_elided": before - nbytes(head),
        "first_elided_line": start_line + i,
        "last_elided_line": start_line + len(lines) - 1,
        "error_lines": errors,
        "error_lines_kept": len(errors),
    }
    return head, info


def is_test_command(command):
    """Whether ``command``'s output holds a test run's (``test_runners``)."""
    return bool(test_runners(command))


# Pipeline stages after a test runner that pass its lines through unchanged
# or keep a window of them. A stage that selects or rewrites lines (grep, sed,
# awk, cut) means the model chose what to see, so nothing is filtered.
WINDOW_STAGES = frozenset(("tail", "head", "tee", "cat"))
SHELL_WORDS = frozenset(("{", "}", "then", "do", "else", "fi", "done", "!", "if", "elif", "while", "until"))
SUBST = "\x00ork-subst\x00"
SUBST_RE = re.compile(r"\$\(|<\(|>\(|`")
HEREDOC_RE = re.compile(r"<<(-?)[ \t]*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")


def _strip_heredocs(command):
    """``command`` without here-document bodies (text, never commands)."""
    out = []
    pending = []
    for line in command.split("\n"):
        if pending:
            strip, word = pending[0]
            if (line.lstrip("\t") if strip else line) == word:
                pending.pop(0)
            continue
        out.append(line)
        pending = [(m.group(1) == "-", m.group(3)) for m in HEREDOC_RE.finditer(line) if not line.lstrip().startswith("#")]
    return "\n".join(out)


def _replace_substitutions(command):
    """``command`` with each ``$( )``, ``<( )``, ``>( )`` and backtick span
    replaced by one placeholder word, or None when one is unbalanced. Their
    output is captured, never shown, unless the runner's own argv holds one."""
    out = []
    i = 0
    n = len(command)
    quote = None
    while i < n:
        ch = command[i]
        if quote == "'":
            out.append(ch)
            if ch == "'":
                quote = None
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(command[i:i + 2])
            i += 2
            continue
        if ch == "'" and quote is None:
            quote = "'"
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            quote = None if quote == '"' else '"'
            out.append(ch)
            i += 1
            continue
        match = SUBST_RE.match(command, i)
        if match:
            if match.group() == "`":
                end = command.find("`", i + 1)
                if end == -1:
                    return None
                i = end + 1
            else:
                depth = 1
                j = match.end()
                while j < n and depth:
                    depth += {"(": 1, ")": -1}.get(command[j], 0)
                    j += 1
                if depth:
                    return None
                i = j
            out.append(SUBST)
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _words(command):
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>()`\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    return list(lexer)


def _pipelines(words):
    """Statements of ``words`` as lists of pipeline stages (argv lists).
    Grouping and condition keywords are dropped, so ``if go test ./...; then``
    is the statement ``go test ./...``."""
    statements = [[[]]]
    skip = False
    for word in words:
        if skip:
            skip = False
            continue
        if word and all(c in ";&|<>()`\n" for c in word):
            if word[0] in "<>" or word in ("&>", "&>>"):
                skip = True          # a redirection and its target
            elif word == "||" or "|" not in word:
                statements.append([[]])
            else:
                statements[-1].append([])
            continue
        if not statements[-1][-1] and word in SHELL_WORDS:
            continue
        statements[-1][-1].append(word)
    result = []
    for statement in statements:
        stages = [stage for stage in statement if stage]
        if stages:
            result.append(stages)
    return result


ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
DURATION_RE = re.compile(r"\d+(?:\.\d+)?[smhd]?")


def _unwrap(argv):
    """``argv`` without leading assignments and wrappers that run their
    arguments as a command (env, time, timeout, nice, uv run, npx...)."""
    while argv:
        head = argv[0].rsplit("/", 1)[-1].lower()
        if ASSIGNMENT_RE.match(argv[0]):
            argv = argv[1:]
        elif head in ("time", "command", "exec", "nohup"):
            argv = argv[1:]
        elif head == "env":
            argv = argv[1:]
            while argv and (ASSIGNMENT_RE.match(argv[0]) or argv[0] in ("-i", "-")):
                argv = argv[1:]
        elif head == "nice":
            argv = argv[1:]
            if argv[:1] == ["-n"]:
                argv = argv[2:]
            elif argv and re.fullmatch(r"-n?\d+", argv[0]):
                argv = argv[1:]
        elif head in ("timeout", "gtimeout"):
            argv = argv[1:]
            while argv and argv[0].startswith("-"):
                argv = argv[2:] if argv[0] in ("-s", "-k", "--signal", "--kill-after") else argv[1:]
            if not argv or not DURATION_RE.fullmatch(argv[0]):
                return []
            argv = argv[1:]
        elif head in ("uv", "poetry", "pipenv", "pdm", "hatch") and argv[1:2] == ["run"]:
            argv = argv[2:]
        elif head in ("npx", "bunx"):
            argv = [w for w in argv[1:] if w not in ("-y", "--yes", "--no-install")]
        elif head in ("pnpm", "yarn") and argv[1:2] in (["exec"], ["dlx"]):
            argv = argv[2:]
        elif re.fullmatch(r"python(?:3(?:\.\d+)?)?(?:\.exe)?", head):
            position = 1
            while position < len(argv) and argv[position] in {"-B", "-I", "-S", "-E", "-s", "-u", "-q"}:
                position += 1
            if argv[position:position + 1] != ["-m"] or position + 1 >= len(argv):
                return argv
            return argv[position + 1:]
        else:
            return argv
    return argv


def _runner(argv):
    """The test runner ``argv`` (unwrapped) starts, or None."""
    if not argv:
        return None
    executable = argv[0].rsplit("/", 1)[-1].lower()
    tail = argv[1:]
    if executable in ("pytest", "pytest.exe", "py.test"):
        return "pytest"
    if executable in ("jest", "vitest", "mocha", "unittest"):
        return executable
    if executable == "node":
        return "node:test" if any(w == "--test" or w.startswith("--test=") for w in tail) else None
    if executable == "go":
        if tail[:1] != ["test"]:
            return None
        if any(w in ("-json", "--json", "-json=true") for w in tail):
            return "go test -json"
        return "go test -v" if any(w in ("-v", "--v", "-v=true", "-test.v") for w in tail) else "go test"
    if executable == "cargo":
        return "cargo test" if tail[:1] == ["test"] or tail[:2] == ["nextest", "run"] else None
    if executable == "dotnet":
        return "dotnet test" if tail[:1] == ["test"] else None
    if executable in ("npm", "yarn", "pnpm", "bun"):
        while tail and tail[0] in ("-s", "--silent", "-r", "--recursive"):
            tail = tail[1:]
        script = tail[1:2] if tail[:1] == ["run"] else tail[:1]
        if script and (script[0] in ("test", "t") or script[0].startswith("test:")):
            return "npm test"
        return None
    if executable in ("mvn", "mvnw", "gradle", "gradlew"):
        return executable.rstrip("w") if "test" in tail else None
    return None


def _window(argv):
    executable = argv[0].rsplit("/", 1)[-1].lower()
    if executable not in WINDOW_STAGES:
        return False
    # ``cat file`` adds that file's text; only a bare cat passes its input on.
    return executable != "cat" or all(w.startswith("-") for w in argv[1:])


def test_runners(command, depth=0):
    """The test runners whose output a Bash ``command`` returns, in order:
    a tuple of labels (``"go test -v"``, ``"pytest"``, ``"node:test"``...),
    empty when it runs none.

    A statement runs a runner when its executable, after assignments and
    wrappers (``env``, ``timeout``, ``uv run``, ``npx``, ``python -m``...),
    is one. Other statements may sit beside it (``cd``, ``go vet``, a
    here-document): ``filter_test_output`` then applies only these runners'
    pass patterns, so their lines survive unless they have a runner's exact
    shape. The command is not classified (empty) when a runner's output is
    piped into anything but ``tail``, ``head``, ``tee`` or a bare ``cat``
    (the model chose which lines to see), when a runner's own arguments hold a
    command substitution, or when the shell text cannot be parsed."""
    if not isinstance(command, str) or depth > 2:
        return ()
    text = _replace_substitutions(_strip_heredocs(command))
    if text is None:
        return ()
    text = "\n".join(line for line in text.split("\n") if not line.lstrip().startswith("#"))
    try:
        words = _words(text)
    except ValueError:
        return ()
    found = []
    for stages in _pipelines(words):
        argv = _unwrap(stages[0])
        if argv and argv[0].rsplit("/", 1)[-1].lower() in ("bash", "sh", "zsh") and len(argv) == 3 \
                and argv[1] in ("-c", "-lc", "-ec"):
            labels = test_runners(argv[2], depth + 1)
        else:
            label = _runner(argv)
            if label is not None and any(SUBST in w for w in argv):
                return ()
            labels = (label,) if label is not None else ()
        if labels:
            if not all(_window(stage) for stage in stages[1:]):
                return ()
            found.extend(label for label in labels if label not in found)
    return tuple(found)


def test_runner(command):
    """The first of ``test_runners(command)``, or None."""
    runners = test_runners(command)
    return runners[0] if runners else None


# Per-runner pass and progress lines. ``filter_test_output(runner=...)`` uses
# only the patterns of the runners the command ran, so a line another command
# in the same Bash call printed is dropped only if it has that runner's exact
# shape. Progress lines (build steps, restore notices) say nothing a passing
# or failing run needs. Failure blocks, diagnostics, skip evidence and
# summaries never match these.
_GO_PASS = (r"=== (?:RUN|PAUSE|CONT)\s+\S+", r"--- PASS: .*", r"PASS",
            r"ok\s+\S+\s+(?:\(cached\)|[\d.]+s)(?:\s+coverage:.*)?")
_PYTEST_PASS = (r"\S+\.py(?:::\S+)?\s+PASSED(?:\s+\[\s*\d+%\])?", r"\S+\.py\s+[.]+(?:\s+\[\s*\d+%\])?",
                r"PASSED \S+\.py::\S+", r"[.]+(?:\s+\[\s*\d+%\])?")
_UNITTEST_PASS = (r"\S+ \([\w.]+\)(?: \S.*)? \.\.\. ok", r"[.]+")
_JS_PASS = (r"(?:✓|✔|√)\s.*", r"PASS\s+\S+(?:\s+\([\d.]+\s*m?s\))?", r"ok \d+ - .*")
_CARGO_PASS = (r"test \S+ \.\.\. ok", r"PASS \[\s*[\d.]+s\]\s+\S.*")
_CARGO_PROGRESS = (r"(?:Compiling|Downloaded|Downloading|Fresh|Checking|Locking|Updating|Blocking|Adding)\s+\S.*",)
_DOTNET_PASS = (r"Passed\s+\S.*\[[^\]\n]*\]",)
_DOTNET_PROGRESS = (r"Determining projects to restore\.\.\.", r"All projects are up-to-date for restore\.",
                    r"Restored \S+ \(in [^)]*\)\.", r"\S+ -> \S+\.dll",
                    r"Starting test execution, please wait\.\.\.",
                    r"A total of \d+ test files? matched the specified pattern\.")
_MAVEN_PASS = (r"\[INFO\] Tests run: \d+, Failures: 0, Errors: 0, Skipped: 0(?:\D.*)?",)
_GRADLE_PASS = (r"\S+(?: > \S+)* PASSED",)
RUNNER_PATTERNS = {
    "go test": (_GO_PASS, ()), "go test -v": (_GO_PASS, ()), "go test -json": (_GO_PASS, ()),
    "pytest": (_PYTEST_PASS, ()), "unittest": (_UNITTEST_PASS, ()),
    "jest": (_JS_PASS, ()), "vitest": (_JS_PASS, ()), "mocha": (_JS_PASS, ()), "node:test": (_JS_PASS, ()),
    # A package script runs whichever runner the project chose.
    "npm test": (_JS_PASS + _PYTEST_PASS[:3] + _GO_PASS[:2] + _CARGO_PASS[:1], ()),
    "cargo test": (_CARGO_PASS, _CARGO_PROGRESS), "dotnet test": (_DOTNET_PASS, _DOTNET_PROGRESS),
    "mvn": (_MAVEN_PASS, ()), "gradle": (_GRADLE_PASS, ()),
}
_PATTERN_CACHE = {}


def _runner_patterns(runner):
    """(pass regex, progress regex or None) for a runner label or a tuple of them."""
    labels = (runner,) if isinstance(runner, str) else tuple(runner)
    if labels not in _PATTERN_CACHE:
        passes, progress = [], []
        for label in labels:
            p, q = RUNNER_PATTERNS.get(label, ((), ()))
            passes.extend(x for x in p if x not in passes)
            progress.extend(x for x in q if x not in progress)
        _PATTERN_CACHE[labels] = (
            re.compile(r"^\s*(?:%s)\s*$" % "|".join(passes)) if passes else None,
            re.compile(r"^\s*(?:%s)\s*$" % "|".join(progress)) if progress else None)
    return _PATTERN_CACHE[labels]


TAP_SUBTEST_RE = re.compile(r"^(\s*)# Subtest: (.+?)\s*$")
TAP_OK_RE = re.compile(r"^(\s*)ok \d+ - (.+?)\s*$")
TAP_YAML_KEYS_RE = re.compile(r"^\s*(?:duration_ms|type):\s*\S+\s*$")
GO_JSON_PREFIX_RE = re.compile(r'^\{"(?:Time|Action|ImportPath)":')


def is_go_test_json(text):
    """``text`` is ``go test -json`` output: every non-blank line an event."""
    lines = [line for line in text.split("\n") if line.strip()]
    return bool(lines) and all(GO_JSON_PREFIX_RE.match(line) for line in lines[:50])


def _go_json_drops(lines):
    """Indices of ``go test -json`` events about tests that passed, and of
    run/pause/cont/start events. Package results, failures, skips, build
    output and anything unparsable stay."""
    import json
    events = []
    passed = set()
    for i, line in enumerate(lines):
        try:
            event = json.loads(line) if line.startswith("{") else None
        except ValueError:
            event = None
        if not isinstance(event, dict):
            events.append(None)
            continue
        events.append(event)
        if event.get("Action") == "pass" and event.get("Test"):
            passed.add((event.get("Package"), event.get("Test")))
    drops = set()
    for i, event in enumerate(events):
        if event is None:
            continue
        action, test = event.get("Action"), event.get("Test")
        if action in ("run", "pause", "cont", "start"):
            drops.add(i)
        elif test and (event.get("Package"), test) in passed:
            output = event.get("Output")
            if action == "pass" or (action == "output" and isinstance(output, str) and not mandatory_line(output)):
                drops.add(i)
    return drops


def _tap_drops(lines, skip_evidence):
    """Indices of node:test TAP lines about tests that passed: ``# Subtest``
    headers and the duration-only YAML block after each ``ok``."""
    drops = set()
    open_subtests = {}
    for i, line in enumerate(lines):
        sub = TAP_SUBTEST_RE.match(line)
        if sub:
            open_subtests.setdefault((sub.group(1), sub.group(2)), []).append(i)
            continue
        ok = TAP_OK_RE.match(line)
        if not ok or i in skip_evidence:
            continue
        header = open_subtests.get((ok.group(1), ok.group(2)))
        if header:
            drops.add(header.pop())
        j = i + 1
        if j < len(lines) and lines[j].strip() == "---":
            k = j + 1
            while k < len(lines) and TAP_YAML_KEYS_RE.match(lines[k]):
                k += 1
            if k < len(lines) and lines[k].strip() == "..." and k > j + 1:
                drops.update(range(j, k + 1))
    return drops


def filter_test_output(text, checked=False, runner=None):
    """Drop lines that only report a passing test. Returns ``(text, omitted)``.

    Nothing else is removed: failure blocks, errors, summaries and anything
    unrecognised stay. ``checked`` is as for ``trim_text``.

    ``runner`` is ``test_runners``' result for the command, when known. Then
    only those runners' pass patterns apply, their progress lines go too,
    ``go test -json`` events of passing tests are dropped (every other event
    line stays verbatim), and node:test's TAP subtest headers and timing
    blocks of passing tests go with their ``ok`` lines. Without it, the
    generic patterns apply and JSON output is left alone.
    """
    labels = () if not runner else (runner,) if isinstance(runner, str) else tuple(runner)
    go_json = any(label.startswith("go test") for label in labels) and is_go_test_json(text)
    if not go_json and not checked and unsupported_line_format(text):
        return text, 0
    lines = strip_ansi(text).split("\n")
    first = next((line for line in lines if line.strip()), "")
    if first.lstrip().startswith("{") and not go_json:
        return text, 0
    if runner:
        pass_re, progress_re = _runner_patterns(runner)
    else:
        pass_re, progress_re = PASS_LINE_RE, None
    extra_drops = _go_json_drops(lines) if go_json else set()
    # A small set can confirm a fix, including parameterized cases. Preserve
    # those names through both filtering and subsequent budget trimming.
    kept_pytest = _small_pytest_indices(lines)
    # An active test is diagnostic evidence if the process fails or crashes
    # before reporting its outcome. Only passed tests have routine activity.
    # The literal tests are necessary for each pattern and skip two regex
    # calls on almost every line.
    pending_go_activity = {}
    passed_go_activity = set()
    go_activity = set()
    for i, line in enumerate(lines):
        activity = "=== " in line and GO_ACTIVITY_RE.fullmatch(line)
        if activity:
            go_activity.add(i)
            pending_go_activity.setdefault(activity.group(1), []).append(i)
        elif "--- PASS:" in line:
            passed = GO_PASS_RE.fullmatch(line)
            if passed:
                passed_go_activity.update(pending_go_activity.pop(passed.group(1), ()))
    # Skip evidence is mandatory: removing "Skipped: 0", which has a non-word
    # character or an end on each side, joins no new word, so a line with
    # skip evidence matches SKIP_LINE_RE as it is. Only those lines are
    # checked with the regexes.
    maybe_skip = set(_mandatory_indices(lines))
    if "node:test" in labels or "npm test" in labels:
        skip_evidence = {i for i in maybe_skip if SKIP_LINE_RE.search(lines[i])}
        extra_drops |= _tap_drops(lines, skip_evidence)
    out = []
    omitted = 0
    progress = 0
    collapsed = False
    for i, line in enumerate(lines):
        skip = i in maybe_skip and SKIP_LINE_RE.search(NO_SKIPS_RE.sub("", line))
        # The pass pattern first: only a passing line needs the other tests (#190).
        if (pass_re is not None and pass_re.match(line) and i not in kept_pytest
                and not (i in go_activity and i not in passed_go_activity) and not skip):
            omitted += 1
            continue
        if i in extra_drops:
            omitted += 1
            continue
        if progress_re is not None and progress_re.match(line) and i not in maybe_skip:
            omitted += 1
            progress += 1
            continue
        if not line.strip() and out and not out[-1].strip():
            collapsed = True
            continue
        out.append(line)
    if omitted < MIN_FILTER_LINES:
        return text, 0
    out.append(filter_note(omitted, strip_ansi(text) != text, collapsed,
                           any(SUMMARY_LINE_RE.search(line) for line in out), progress=bool(progress)))
    return "\n".join(out), omitted


# The filter's note is complete in itself: it names what went and does not
# send Claude to the saved original (B1, #212: the old "recover the saved
# original" wording cost a confirming read of output already shown). It claims
# only what holds: every other line shown, with ANSI colour codes removed or
# repeated blank lines collapsed when that happened, "including the summary"
# only when a summary line is present. The full output stays saved and named
# by the caller's "Full output" line.
FILTER_NOTE_RE = re.compile(r"… \[Ork Meter: (\d+) passing-test (and progress )?lines not shown; [^\]\n]*\]")
SUMMARY_LINE_RE = re.compile(
    r"\b\d+ (?:passed|failed|errors?|skipped)\b"                   # pytest, mocha
    r"|^(?:Tests|Test Suites):\s"                                 # jest, vitest
    r"|^test result: "                                            # cargo
    r"|^\[INFO\] Tests run: \d+"                                  # maven
    r"|^(?:ok|FAIL|PASS)(?:\s|$)"                                  # go
    r"|^(?:Passed|Failed)!\s"                                      # dotnet test
    r"|^(?:ℹ|#) (?:tests|pass|fail) \d+"                            # node:test
)


def filter_note(omitted, ansi=False, collapsed=False, summary=False, progress=False):
    changes = [change for change, done in (("colour codes removed", ansi), ("repeated blank lines collapsed", collapsed))
               if done]
    return ("… [Ork Meter: %d passing-test %slines not shown; every other line is shown%s%s]"
            % (omitted, "and progress " if progress else "", " (%s)" % ", ".join(changes) if changes else "",
               ", including the summary" if summary else ""))


def after_trim(text):
    """``text`` (filtered, then trimmed further, stdout or stderr) with the
    filter's note no longer claiming that every other line is shown."""
    return FILTER_NOTE_RE.sub(
        lambda match: "… [Ork Meter: %s passing-test %slines not shown; other lines not shown where marked]"
        % (match.group(1), match.group(2) or ""), text)
