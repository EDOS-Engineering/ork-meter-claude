---
name: disconnect
description: Disconnect this computer from one Ork Meter server, remove its local credentials, and open its remote revocation review. After the last one, automatic capture stops and the owned Claude settings are removed.
argument-hint: "[https://server]"
disable-model-invocation: true
allowed-tools: Bash(bash "${CLAUDE_PLUGIN_ROOT}/scripts/runtime.sh" --plugin-data "${CLAUDE_PLUGIN_DATA}" disconnect), Bash(bash "${CLAUDE_PLUGIN_ROOT}/scripts/runtime.sh" --plugin-data "${CLAUDE_PLUGIN_DATA}" disconnect --origin *)
---

# Disconnect Ork Meter

The person explicitly invoked disconnect. With no arguments, run:

```sh
bash "${CLAUDE_PLUGIN_ROOT}/scripts/runtime.sh" --plugin-data "${CLAUDE_PLUGIN_DATA}" disconnect
```

Only if `$ARGUMENTS`, with surrounding spaces removed, is exactly `https://`
followed by a lower-case DNS name (letters, digits, hyphens and dots, at least
one dot) and nothing else, run, with that address in place of `ORIGIN`:

```sh
bash "${CLAUDE_PLUGIN_ROOT}/scripts/runtime.sh" --plugin-data "${CLAUDE_PLUGIN_DATA}" disconnect --origin "ORIGIN"
```

For anything else run nothing: say that the argument is the exact address of
one connected server, as `/ork-meter:status` shows it. Never put anything else
from the arguments into a shell command.

With several connections and no address the runtime disconnects none and names
them. Show the person that list and ask which one to leave; then run the
command with the address they choose. Never choose for them, and disconnect
only what they asked for.

This deletes the credentials of that one connection on this computer. It also
deletes any observed usage still waiting on this computer for that server
(what `/ork-meter:status` reports for it as `observed_pending`,
`observed_set_aside` or `observed_rejected`); that usage can never be sent
there afterwards. Say so in the report. The other connections, named in
`still_connected`, go on as before, and running sessions go on being counted.
Only when the last one is disconnected does the internal receiver stop, and
are the settings the plugin installed removed, if they are unchanged.
Unrelated settings and later edits are always preserved. No reference is
required. The person confirms remote revocation in the browser page it opens.

When `/ork-meter:status` says `connection_damaged`, disconnecting the address
it names removes the damaged connection and leaves the others connected.

Report `local_disconnected`, `destination` and `still_connected` accurately. `remote_revocation: "not_checked"`
means remote revocation has not been verified; tell the person to complete
the browser review. Local removal does not prove remote revocation or erase
received usage. Report fixed failures honestly. Never wipe configuration,
accept secrets or run legacy `ork-meter`.
