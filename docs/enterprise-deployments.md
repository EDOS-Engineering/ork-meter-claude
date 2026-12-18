# Ork Meter Enterprise deployments: administrator guide

An organization that runs on an Ork Meter Enterprise deployment points its
computers at that deployment with one setting, which is also the limit on
where the plugin may send anything. This page is for the
administrator who sets it. The contract behind it is EDOS-Engineering/ork-meter
`docs/deployment-attestation.md`.

## The setting

Set `ORK_METER_PLUGIN_ORIGIN` to the deployment's exact origin in the `env`
block of Claude Code's managed settings:

```json
{
  "env": {
    "ORK_METER_PLUGIN_ORIGIN": "https://ork.example-customer.com"
  }
}
```

| System | Managed settings file |
| --- | --- |
| macOS | `/Library/Application Support/ClaudeCode/managed-settings.json` |
| Linux | `/etc/claude-code/managed-settings.json` |
| Windows | `C:\Program Files\ClaudeCode\managed-settings.json` |

Drop-in files in `managed-settings.d/` beside it are read too, in name order;
the last one that names the setting wins.

Each origin must be exactly `https://` followed by a lower-case DNS name: no
IP address, port, path or trailing slash.

### More than one server

A computer can be connected to several servers at once. To allow more than
one, separate them with commas (at most 16):

```json
{
  "env": {
    "ORK_METER_PLUGIN_ORIGIN": "https://ork.example-customer.com, https://orkmeter.com"
  }
}
```

The plugin then connects to these and to no other. A new pairing starts at the
first one that the computer is not connected to yet. Plugin versions up to
0.5.12 read one origin only and stop all sending when they find a list, so
update the plugin everywhere before you set one.

### In a person's own settings

The same line in a person's user settings (`~/.claude/settings.json`) is not a
limit. It only chooses where their next pairing starts, within what you allow,
and it stops no connection.

### Which files are read

The plugin reads your setting from the managed settings files above only. A
policy delivered another way, such as a macOS configuration profile, the
Windows registry or the Claude console, is not seen and not applied. Nor does
the plugin read it from the process environment or from a project's
`.claude/settings.json`, so a repository can neither choose where usage is sent
nor undo your choice.

## What people see

- `/ork-meter:connect` (or the first session after install) connects to your
  deployment. The command's answer and `/ork-meter:status` name the origin and
  the organization EDOS attested for it, for example
  `https://ork.example-customer.com (Example Customer, attested by EDOS)`. The
  local setup page names the origin only.
- People sign in to your deployment and approve the pairing there.
- If savings are not turned on for their account, the session-start line says
  to ask their administrator. It never mentions Ork Meter Plus or billing.

## What makes a deployment acceptable

The plugin connects to an origin outside EDOS's public cells only while that
origin serves, at `/.well-known/ork-meter-deployment`, an attestation that
EDOS signed for exactly that origin and that is valid now. The runtime
fetches it without any credential before pairing and again once a day. The
runtime and the hooks each verify it for themselves, against root keys
compiled into the plugin. The deployment's lever policy is accepted only when
signed by the policy keys that attestation names.

An attestation is valid for at most 90 days and EDOS renews it. If none is
current, nothing is sent to the deployment and the session-start line says
so. Sending resumes by itself once the deployment serves a current one;
nobody has to pair again.

## Changing or removing the setting

The setting is read at the start of each session. It decides where a new
connection may go and what existing ones are sent. It never disconnects one:

- A connection to a server you do not allow is sent nothing from then on. The
  session-start line names it and the servers you allow.
  `/ork-meter:connect` adds a connection to an allowed one; the other
  connections stay saved.
- What is recorded while a server is not allowed is never sent to it, also
  after you allow it again. It then gets what is recorded from that moment on,
  and what was still waiting from before your rule.
- Removing the setting does not disconnect anyone. Every connection works
  until the person disconnects it.
- A value that is not an exact `https://` origin, or a managed settings file
  that cannot be read, stops all sending until it is corrected. A rule that
  cannot be read is not treated as a rule that was lifted.

## What goes where

Token counters, usage events and savings go to each connected server you
allow, and nowhere else: with only your deployment in the setting, nothing is
sent to `https://orkmeter.com`. Each server gets them from its own pairing on.
When several are connected, the savings settings of an Enterprise deployment
decide over those of Ork Meter.
What is captured is the same as for Ork Meter; the README's "Runtime and
data" section lists it and what stays on the computer.

## Checking a computer

- `/ork-meter:status` shows every connection with its destination.
  `origin_conflict` means your setting does not allow that destination or
  cannot be used, or the deployment has no current attestation; its next step
  says which.
- The first saved connection is `connection.json` in the plugin's data
  directory, and each further one is `connections/<key>/connection.json`; the
  attestations on file are `attestations/<host>.json`. None of them is a
  secret.
