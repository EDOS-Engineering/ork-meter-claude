# Ork Meter for Claude Code

Token savings are checked offline before anything is changed: only a change that saves tokens is made, and the full original is kept. See [token admission](docs/token-optimization.md#offline-token-admission) and
[the hooks' Python](docs/token-optimization.md#the-hooks-python).

Bundled skills are explicit commands only. Their names and descriptions stay
out of the normal model prompt; automatic hooks provide the default behavior.
`/ork-meter:explore` was model-invocable until #282: Claude invoked it 0 times
in 23 live sessions, so it is now a command like the others, and request 1 of
a plugin session is the same as without the plugin.
The package registers no agents, MCP servers or MCP tool schemas. Agent
definitions are parked under `docs/optional-agents/` for explicit experiments
only; `/ork-meter:lean install` copies one of them, the lean main agent, into a
project when you ask.

Connect once, then use Claude Code normally. Ork Meter captures token-counter
metadata automatically, without a separate helper install or special launch
command. Prompts, responses, tool content and account identifiers stay out of
the hosted usage store.

**Status: public source.** This repository is the public distribution of the
plugin. Until the first tagged release is published here, the marketplace
installs `main`; from then on it installs the release tag the marketplace
names ([docs/release.md](docs/release.md), "Release channel"). The automatic
setup, receiver and disconnect flow has local synthetic tests, and CI runs the
installed-host qualification on macOS, Linux, Windows and WSL2.

## Connect

Install the plugin through the EDOS marketplace. It installs the commit the
marketplace names: `main` until the first tagged release, then that release
tag; see [docs/release.md](docs/release.md), "Release channel":

```text
/plugin marketplace add EDOS-Engineering/ork-meter-claude
/plugin install ork-meter@edos
```

Requires Claude Code 2.1.280 or later (connect refuses an older one) on
macOS, Linux, Windows with Git Bash, or WSL2. The VS Code and Cursor
extensions are not tested. Which platform, surface and version is verified,
and how, is in [docs/platform-matrix.md](docs/platform-matrix.md), with the
known limitations (Windows without Git Bash, WSL credential store, macOS's
Python 3.9).

Then run `/ork-meter:connect`. For the dev platform, use
`/ork-meter:connect dev`. Nothing is built on your machine: the
plugin carries prebuilt runtime binaries for macOS (Apple silicon and Intel),
Linux (x86-64 and arm64) and Windows (x86-64). Before it runs the one for
your platform, `scripts/runtime.sh` checks it against the SHA-256 shipped
beside it, which catches a corrupted or partly replaced install but not a
swapped binary and hash. The first session after an install or update sets
the runtime up in the background and says so; capture is checked from the
next session. Provenance comes from the build attestation each
binary gets when it is built, which CI and publishing verify
([docs/release.md](docs/release.md#how-the-runtime-is-verified)).

Every tagged release also has a GitHub Release `v<version>` on this
repository with the plugin tree as a zip, each runtime binary, a `.sha256`
per asset, a `manifest.json` and build provenance attestations
(`gh attestation verify <asset> --repo EDOS-Engineering/ork-meter-claude`). It
is for inspection and verification; install through the marketplace commands
above (see [docs/release.md](docs/release.md), "Publishing the GitHub
Release").

1. The plugin checks Claude compatibility and known telemetry conflicts.
2. A setup page asks for your Anthropic plan and telemetry permission.
3. Sign in to Ork Meter and approve the matching Claude connection in your
   browser. Approval returns directly to the plugin; no claim code is copied.
4. Credentials are saved in the OS credential store. The plugin adds its
   metrics configuration to Claude's user settings, preserving unrelated keys.
5. Restart Claude once, then launch it normally. The internal receiver starts
   automatically when Claude requests its telemetry header or the plugin's
   session-start hook runs.

The session-start wrapper forwards the runtime's `usage capture needs attention`
warning on startup and resume. With a runtime that supports this check, it names
unavailable observed totals, paused or refused delivery, and an explicit session
telemetry endpoint that differs from the live receiver. A stale endpoint asks
you to restart Claude Code; missing endpoint variables alone do not prove a
problem. The check stays local and never prints endpoints or credentials. Older runtimes
that do not support these checks cannot produce the new warnings.

### Browser on another computer

When Claude Code runs where no browser can open (SSH, a devcontainer, a cloud
machine), `/ork-meter:connect` says so and names the setup page it is waiting
at on that machine's loopback, with the `ssh -L` port forward that reaches it
from the computer that has your browser. Without a forward, finish in the
terminal instead: connect shows the setup page's plans and permission
statement for you to choose and confirm, then prints the approval link and its
fingerprint. Open the link in any browser, sign in, compare the fingerprint,
tick **This browser is not on the computer running Claude Code** and approve.
The page shows an approval code (`XXXX-XXXX`); run `/ork-meter:claim <code>`
in Claude Code to finish. The code works once, only for that setup, and within
the setup's 30 minutes; approving again issues a new one. This needs a runtime
that answers `setup_pending` (ork-meter #571); with an older one, connect
without a browser fails as before.

The plugin never selects a plan or consents for you. Known file-based managed
telemetry settings and conflicting existing exporters stop setup. All managed
policy still applies, including policies the plugin cannot inspect. Team and
Enterprise capture remains unqualified; check your organization's permission.

## Status

Run `/ork-meter:status`. The connection is remembered; no reference is needed.

- **Setup pending:** finish the browser flow.
- **Connected, waiting for usage:** authorization is verified, but a recent
  export from the current receiver has not been proved.
- **Receiving usage:** a recent export was acknowledged after this receiver
  started. Check its capture and receipt times.
- **Authorization unverified:** check network/account access and retry. This
  does not by itself prove revocation or require re-pairing.
- **Authorization refused:** Ork Meter refused this computer's credential
  (usually revoked or expired; a proxy, firewall or lost account access can
  answer the same way) and delivery has stopped until you reconnect.
- **Authorization expiring / expired:** status gives the credential's expiry
  date. The runtime renews it in the background, while Claude Code is in use,
  once fewer than seven days remain, so an expiring notice usually clears on
  its own. Its next step says to disconnect and connect again to renew before
  the date; that deletes observed usage still waiting, so with days left keep
  using Claude Code and check status again first. Once expired, usage is no
  longer sent and session start says so once (at the next session when the
  first one after an install or update set the runtime up).

Status also reports the last delivery answer and any observed token events
waiting, set aside or rejected. Disconnecting deletes those waiting events;
they can never be sent afterwards.

What happens to Claude Code, the hooks and capture when Ork Meter is down,
slow or unreachable, or a credential is revoked, expiring or expired, is
tabled in [docs/failure-behaviour.md](docs/failure-behaviour.md).

Claude normally exports metrics every 60 seconds. Session-only exports are
discarded locally. A missing receipt means no retained evidence, not zero usage.
Cumulative samples overlap: they are **not additive token totals or charges**.

## Token savings (local)

With plugin optimizations active on a connected Ork Meter account (trial included), Claude Code spends fewer tokens on the same work, and you can see what was saved. Everything is on from install; nothing to configure. Nothing Claude needs is lost: whatever is kept out of its context stays on disk, and Claude or you can recover it in full (below). Without plugin optimizations, or when not connected, nothing changes and the session start says so once; usage capture is unaffected.

What you see:

- **At session start:** one line with the tokens Ork Meter saved over the last 7 days and in how many sessions, labelled an estimate, and your dashboard's address. Nothing when there is nothing to report. `ORK_METER_SAVINGS_LINE=off` hides it.
- **Tokens saved.** `/ork-meter:savings` shows this session's estimated tokens saved beside the tokens it actually used, measured from its transcript, each labelled. `--all` covers every session on this computer.
- **On your Ork Meter dashboard:** tokens saved, cache re-reads avoided and what they were worth. Each estimate is labelled as one. The cache re-read figure is a minimum: Claude re-reads its whole context on every call, and only one re-read per prompt is counted.
- **Advice when it pays:** a one-line note when a large conversation is about to re-send its whole context at full price, with the cheaper choice (`/clear` or a focused `/compact`). Shown to you, never added to Claude's context. After a long pause, that note may hold your next prompt once; send it again to continue.

Every setting can be turned off. `ORK_METER_MODE=off` turns all of it off; each part has its own `off` switch, listed with its default in [docs/token-optimization.md](docs/token-optimization.md#hooks-and-commands). A setting you turn off stays off, across updates. A project's own `.claude/settings.json` can only turn things off, never on. Commands you can run yourself: `/ork-meter:savings`, `/ork-meter:cache` (where this project's tokens went), `/ork-meter:audit` (what loads into every session here), `/ork-meter:explore` and `/ork-meter:source`.

The hooks need Python 3.10 or later on `PATH` (or a private one, see [the hooks' Python](docs/token-optimization.md#the-hooks-python)). Without it they do nothing, the session runs as before, and a one-line notice at session start says which Python was found. They never block Claude Code: on any error they step aside.

**The token-saving hooks send nothing.** They write only local files: the session's `<scratchpad>/ork-meter/` directory (the full copies kept for recovery, a savings ledger of byte counts and estimates with no content and no paths, a session summary), `~/.local/state/ork-meter/plugin-features.json`, which holds the plugin version, the sorted list of settings that are on, and a timestamp, and `~/.local/state/ork-meter/retention-state.json`, which lets saved-output retention resume between sessions (keyed by SHA-256 hashes, so no project or session name). The plugin runtime sends the plugin version and the settings list with each usage snapshot, as metadata; Ork Meter stores them only if you opt in to measurement. For the dashboard, the hooks also write one small file per session to `$CLAUDE_PLUGIN_DATA/savings/` (0600): the SHA-256 of the session id, the UTC day, the plugin version and the estimated tokens saved and cache re-reads avoided, with no content, path, prompt or tool name; the plugin runtime uploads it to the Ork Meter or Ork Meter Enterprise origin this computer is connected to. Releases 0.5.5 to 0.5.10 recorded savings on the computer but never sent them; 0.5.11 fixed it and sent the earlier sessions still on disk.

How each part works, its thresholds and its files: [docs/token-optimization.md](docs/token-optimization.md#hooks-and-commands).

## Cost status line (opt-in)

`/ork-meter:statusline` prints a `statusLine` snippet for your Claude Code settings. Once you add it to `~/.claude/settings.json` (or a project's `.claude/settings.local.json`), the bar under the prompt shows, for example:

```text
ctx 84.2k | turn ~$0.41 | session ~$12.30 | cache 1h: 37m left (est.)
```

`ctx` is the context size of the latest request, in tokens, measured from the session transcript. `turn` (since your last prompt) and `session` (subagents included) are **estimates at API list prices**, the same prices as `/ork-meter:cache`; on a subscription they are relative weights, not a bill. `cache` is the prompt-cache lifetime the transcript's usage records show (1 hour or 5 minutes, not an assumed 5) and the time left; `expired` means your next prompt will likely re-send the whole context at the cache-write price. A plugin can't set your status line (plugin settings only take `agent` and `subagentStatusLine`), so nothing changes until you add the snippet, and the skill never edits your settings unless you ask. The snippet names this plugin version's path: after a plugin update the line says `plugin updated: rerun /ork-meter:statusline`. It needs `python3` on `PATH`, like the hooks, reads only usage counters, model ids, timestamps and record types (never message content), keeps a small owner-only file per session under `~/.local/state/ork-meter/statusline/`, and sends nothing. Details: [docs/token-optimization.md](docs/token-optimization.md#cost-status-line-scriptsstatuslinepy-ork-meterstatusline-issue-60).

## Recover output and retrieve source

`/ork-meter:capture <command argv>` captures a selected noninteractive command
before native error rendering can shorten it. The command runs once, retains
its exit status, and saves exact stdout/stderr for recovery. Only commands
you route through it are captured; ordinary failing Bash calls are not (see
"A failing Bash command" above). Its cancellation, background-command and
process-group lifecycle, and its behaviour with very large streams, are not
qualified. See [command capture](docs/token-optimization.md#command-capture-before-native-rendering).

For local replay capture, set `ORK_METER_MODE=shadow` before starting Claude.
Registered tool hooks preserve inputs/results in private local traces and leave
tool behavior unchanged. `ORK_METER_MODE=off` disables automatic optimization
without capturing content. Native usage streams can be normalized with
`python3 -I -B scripts/usage.py --harness claude|codex <jsonl-file>`; duplicates,
streaming updates and missing counters are handled explicitly. See
[capture and usage details](docs/token-optimization.md#shadow-capture-and-native-usage-replay).

Shortened results include a local full-output path that Claude can follow
with ordinary Read calls. That path is in the plugin's session store, outside
the project, so where file tools are confined to the working directory
(`--restricted`, sandboxes, permission rules) Read and Grep refuse it; the note
then adds one line saying Bash `sed -n 'A,Bp'`, `head`, `tail` or `cat` reads
it, which still works there and arrives in full. `/ork-meter:recover <artifact-id>` remains an optional
diagnostic for exact searches and expansions without rerunning the command.
Use the SHA-256 filename from its full-output path.
Full recovery preserves the original tool response, including separate output
streams and status fields. Shortened Reads also keep an original copy,
so later edits do not erase it. Recovery files and explicit Read
ranges are always delivered in full. Recovery counts and returned bytes remain local and
appear in `/ork-meter:savings` as additional work.

`/ork-meter:source <file>` provides Python outlines and exact symbol bodies,
including decorators, with a SHA-256 freshness check. Other languages use exact
line ranges and normal lexical search. These commands need Python 3.10+ and
use deterministic local parsing. They make no additional model calls.

The plugin publishes a session-bound file under
`session-features/<sha256(session_id)>.json`, for the platform's newer
session-aware capture path, and the global feature file, which lists only the
levers on in every live session (what counts as live is in
docs/token-optimization.md, "Active-lever file"). The payload contains only version, feature names
and update time. Raw session identities and artifact content stay local.

## Project map (local, opt-in)

`/ork-meter:map` builds a compact map of the current project (layout with
sizes, entry points, build and test commands, manifests, conventions, README
headings and top-level Python symbols) and writes it as the project skill
`.claude/skills/ork-meter-map/SKILL.md`, with a `.gitignore` beside it so git
ignores it. Claude loads it only when it needs orientation; until then only its
one-line description is listed. The map is at most 6 KB, deterministic, honours
`.gitignore`, skips vendored, generated and secret-looking files without
opening them, follows no symlinks and reads nothing outside the project. Run it
again to refresh; `/ork-meter:map preview` prints without writing and
`/ork-meter:map remove` deletes it. It runs no model and sends nothing: the map
never leaves the machine and is never sent to Ork Meter. It is not gated on
Plus. The token effect is not measured yet. Details:
[project map](docs/token-optimization.md#project-map-scriptsproject_mappy-ork-metermap-issue-109).

## Lean main agent (opt-in)

`/ork-meter:lean install` copies an agent, `ork-meter-lean`, into this
project's `.claude/agents/` with a `.gitignore` that ignores only that file. It
asks Claude for fewer turns and smaller reads: delegate broad exploration to the
Explore subagent or use `/ork-meter:explore`'s search and batch reads, read
ranges rather than whole files, batch related edits and don't re-read unchanged
files, while still reading code before changing it and running the tests. It is
never on by default and the command edits no settings: start a session with
`claude --agent ork-meter-lean`, or add `"agent": "ork-meter-lean"` to
`.claude/settings.local.json` yourself to make it the project default.
`--agent` replaces Claude Code's default system prompt with the agent's (which
restates the essential ground rules); `claude --append-system-prompt-file
.claude/agents/ork-meter-lean.md` keeps the default prompt and adds the rules
instead. While installed, its one-line description is listed in every session in
the project. `/ork-meter:lean status` reports what is installed and
`/ork-meter:lean remove` deletes only what it wrote. It refuses to overwrite a
file it didn't write or to write through a symlinked `.claude` or `agents`
directory. The token effect is not measured yet. Details:
[lean main agent](docs/token-optimization.md#lean-main-agent-scriptslean_agentpy-ork-meterlean-issue-108).

## Disconnect

Run `/ork-meter:disconnect`. The plugin stops its receiver, removes only its
unchanged configuration entries and deletes the local connection's credential.
Unrelated configuration and later edits are preserved. It opens your connection
in Ork Meter for you to confirm hosted revocation.

Local disconnect does not prove hosted revocation and does not erase usage
already received. Finish the browser revocation review before uninstalling the
plugin with `/plugin uninstall ork-meter@edos`.

## Runtime and data

The plugin includes an internal `ork-meter-plugin-runtime` component. It
verifies its SHA-256 and installs it in persistent plugin data so plugin-cache
updates do not remove Claude's header callback. It does **not** run the legacy
`ork-meter` or `ork-meter.exe` program.

Each runtime version is installed once, into
`$CLAUDE_PLUGIN_DATA/runtime/<sha256>/`. When a session starts and that copy
is missing or damaged, the SessionStart hook does not install it while Claude
waits: it starts the install detached (its own process session where the
platform has one, an environment holding only `PATH`, the temp and Windows
system variables, a lock so that concurrent sessions install once), prints
"Ork Meter: setting up its runtime in the background; it is ready from your
next session." and returns. The install verifies the package's SHA-256,
copies it through a staging file it verifies again, and runs the new copy
once with `--version`, so a first-run antivirus scan (Windows Defender) is
not paid inside a later hook. `/ork-meter:status` and the other skills
install in the foreground if they run first.

Later sessions do not hash the 12 MB runtime again. The install writes a
stamp beside the copy (`.verified`: the verified SHA-256 and the copy's
inode, size, mtime and ctime), and the copy is hashed again only when the
stamp no longer matches; any write, `chmod` or replacement changes the ctime,
which only root can set. The stamp is trusted only when the data directory,
`runtime/`, the version's directory, the stamp and the binary are owned by
you and nobody else may write them; otherwise every session hashes the copy,
as before. The package is hashed only when it is installed: the copy that
runs is the one that matches `SHA256`.

Credentials, the callback capability and local receiver token are held in the
OS credential store: macOS Keychain, Windows Credential Manager, or Linux
Secret Service. No plaintext fallback is provided. Local settings writes use
private staging: Unix permissions or a Windows current-user-only ACL.

Only helper-generated snapshot identity/time, the four supported token-counter
categories, client `claude-code`, your self-declared plan/confirmation time,
and the plugin version and enabled-lever labels (stored only if you opt in to
measurement) are forwarded. Raw telemetry, resource attributes, model labels,
identities, prompts, completions and tool content are discarded before delivery. Claude's
export is acknowledged at once and delivered in the background, so a slow or
unreachable Ork Meter never holds Claude Code. Only the latest unacknowledged
filtered snapshot is retained in memory; a graceful stop gives it one bounded
delivery attempt, otherwise stopping the receiver loses it (the next
cumulative export carries its values). Observed token events are kept in an
owner-only file in the plugin data directory and retried with backoff,
honouring Ork Meter's `Retry-After`; a rejected event is set aside and
re-sent, never silently dropped, and a refused credential stops delivery
until you reconnect. Collector credentials last at most 30 days and are
renewed in the background once fewer than seven days remain (the platform
extends one at most once a day, never in its first day).

Saved tool output stays on your machine. When a result arrives shortened, the
full original is kept under the session scratchpad's `ork-meter/tool-output/`
(0600) so Claude can reopen it. It is deleted after 7 days
(`ORK_METER_RETENTION_DAYS`; `0` deletes a session's own copies when it ends),
oldest first once all sessions' copies pass 256 MiB (sparing anything modified
in the last 24 hours), and at once when a session ends with `/clear` or logout.
Only the session doing the pruning is fully protected. Another session that is
still running can lose copies older than 7 days, or older than 24 hours while
the 256 MiB cap is exceeded. A project's `.claude/settings.json` can lower
`ORK_METER_RETENTION_DAYS` for its own sessions only (the project is
`$CLAUDE_PROJECT_DIR`, else the starting directory's own checkout, decided once
when the session first starts and pinned in its store's `retention.json`; a
resume never changes it). It never lengthens retention or affects another
project's copies. At `0`, a session's copies go when it ends, and the same
project's other sessions' copies once older than 24 hours.

Endpoints are fixed: `https://orkmeter.com`, or
`https://dev.ork-meter.edos.io` for dev, plus an authenticated
`http://127.0.0.1:<port>` local receiver/setup page. No arbitrary destination is
accepted. Browser pairing approval remains explicit. Only the approving page
can return its short-lived claim to the initiating local callback.

## Development

Requires Claude Code 2.1.280+ ([why](docs/platform-matrix.md#minimum-claude-code-version)), Go matching the platform's `go.mod`, Python 3.10+
for the development builder, and Bash for the plugin entry points. Customers
receive the runtime inside the plugin package and do not need Go or Python.

Build a development runtime from the matching platform checkout:

```sh
python3 scripts/build_runtime.py --platform-source ../ork-meter
claude plugin validate --strict .claude-plugin/plugin.json
claude plugin validate --strict .claude-plugin/marketplace.json
bash tests/run.sh
claude --plugin-dir .
for f in hooks/*.py hooks/lib/*.py scripts/*.py; do python3 -m py_compile "$f"; done
for f in hooks/*.sh tests/*.sh; do bash -n "$f"; done
python3 tests/fixtures/make-fixtures.py                      # regenerate the synthetic payloads
```

The builder writes only `.local/runtime/<os>-<arch>` and its checksum. It can
cross-compile with `--os` and `--arch`; compilation is not native acceptance.
A release is a commit on `main` holding `runtime/<os>-<arch>/ork-meter-plugin-runtime`
(`.exe` on Windows) and the corresponding `SHA256` file. A source checkout
runs the released `runtime/` unless you set `ORK_DEV_RUNTIME=1`, which runs
the `.local/runtime` build instead and says so on stderr; an install missing
its runtime fails explicitly. Publication remains a reviewed
release operation ([docs/release.md](docs/release.md)).

The internal component's source and integration tests live in the platform's
`cmd/claude-plugin-runtime` and `internal/pluginruntime`. See
[CONTRIBUTING.md](CONTRIBUTING.md) for the local dev loop and CI.

Security: **security@edos.io**, or GitHub private vulnerability reporting on this repository (see [SECURITY.md](SECURITY.md)).
Support: **support@edos.io** or a repository issue.

Claude Code is an Anthropic product. Ork Meter is independent and is not
endorsed by Anthropic. Copyright 2026 Enterprise DevOps Solutions LLC. Licensed
for use with an Ork Meter or Ork Meter Plus account under the Ork Meter Limited
Use License; see [LICENSE](LICENSE). Third-party components are listed in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
