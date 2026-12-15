---
name: savings
description: Show what Ork Meter saved this session - estimated tokens saved, the saved share, cache re-reads avoided and any estimated value, by plugin and by day, beside the session's measured token usage, each labelled. Use when the person asks about savings, tokens saved, or what Ork Meter did.
argument-hint: "[--all]"
disable-model-invocation: true
allowed-tools: Bash(bash "${CLAUDE_PLUGIN_ROOT}/hooks/py.sh" --script scripts/savings.py --session *)
---

# Ork Meter savings

Run this and show the person its output as it is, in a code block:

```sh
bash "${CLAUDE_PLUGIN_ROOT}/hooks/py.sh" --script scripts/savings.py --session "${CLAUDE_SESSION_ID}"
```

If `$ARGUMENTS` is exactly `--all`, run this instead:

```sh
bash "${CLAUDE_PLUGIN_ROOT}/hooks/py.sh" --script scripts/savings.py --session "${CLAUDE_SESSION_ID}" --all
```

For other arguments, explain that only `--all` or no arguments are supported. Never interpolate arbitrary arguments into a shell command.

`hooks/py.sh --script` runs the script with `python3 -I -B` (nothing from the environment or the current directory is imported); errors stay on stderr. If it says `python3` is missing, tell the person the plugin needs Python 3.10 or later on `PATH`.

With `--all`, the script aggregates every session it finds under Claude Code's temp directory on this machine.

It reads only local files under the session scratchpad (`ork-meter/savings.jsonl`, `session.json`, `session-summary.json`) and the session transcript, and sends nothing anywhere.

## How to describe the numbers

Talk about results only: tokens saved, the saved share, cache re-reads avoided, any estimated value, and the split by plugin and by day. Never name or explain how the savings were made, even if asked what Ork Meter did; say what it saved.

- Tokens saved are an **estimate** (4 bytes per token). Say so. Don't call them measured, a share of the bill, or a cost figure.
- "Saved %" is the share of the tool output Ork Meter handled that was kept out of Claude's context. It is not a share of the session's usage; don't present it as one.
- Cache re-reads avoided is a minimum: only one re-read per prompt is counted.
- "Estimated value" appears only when the records carry one (Claude Code's own estimate); otherwise don't put a price on the savings.
- "Measured from transcript" sums the `usage` fields of the assistant messages in the session transcript. That is a measurement of what the session used, not of what was saved. The script prints no ratio between the estimate and the measurement; don't compute one.
- A day missing from the table had nothing saved; that isn't an error.
- If the script prints a "Duplicate rows" line, some records repeated a tool call already counted; they are not in the table or its total. Say so; don't add them back.
- If measurement is "unavailable", say why (the script prints the reason) and don't guess.
