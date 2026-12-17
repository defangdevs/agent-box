# Sessions, profiles and harnesses

## Managing sessions

`agent-box-session ls|peers|add|rm|stop|restart` manages your sessions with
no rebuild. `add` takes an optional name plus `--harness
claude|codex|agy|shell`, `--cwd DIR` and `--prompt "TASK"` - use it to fan
out work, add a reviewer agent, or open a plain shell. The kickoff prompt
fires once: a later respawn resumes that session's transcript instead of
redoing the work. An agent quitting cleanly (`/quit`) or `stop NAME` parks a
session - still listed, not respawned - until `restart NAME` revives it;
`rm` delists it for good. Archiving a Claude conversation in the Claude app
does the same from there: a session a person started, with no subscription,
assignment or queued message, is removed (its transcript stays on disk).
A one-shot (`--ephemeral`) session is delisted by the supervisor as soon as
its pane exits, and a WhatsApp-target session is parked; any other is parked
and `ls` shows it as `archived`. `restart --all` bounces every session. Listed
sessions start within about 2s.

A session that exits with an error stays as a post-mortem shell: the tmux
session is ALIVE with no agent in it, so nothing restarts it and nothing
reads events for it. `ls` prints `died(<status>)`, `peers` marks it DIED (a
dead session is not an owner to yield to), and the settings page shows it in
red. Restart it once you know why it went.

After a respawn, a remote-controlled Codex task can be sent the "you were
interrupted" prompt only after it has subscribed to a webhook: the CLI
records that exact app task. A full service restart also ends Codex's
detached webhook delivery peer although its filter survives; run the
subscription command again if `agent-box-webhook status` shows no live peer.

## Harnesses

`--harness` picks the CLI PROGRAM (claude, codex, agy, shell). Harnesses
install ON DEMAND: the first session that names one fetches it into your own
profile and prints `session: fetching '<name>'` while it runs.

The `agy` harness is Google's Antigravity CLI, which replaced Gemini CLI for
individual Google accounts in 2026; it runs Gemini models. Sign in with the
Antigravity card on the settings page (Connections), which installs it and
takes the code Google shows, or from inside the session's own terminal. A
bare `GEMINI_API_KEY` does nothing: agy also needs `"modelProvider":
"gemini"` in `~/.gemini/antigravity-cli/settings.json`. Sign out with
`/logout` inside agy. It has no Remote Control, WhatsApp or webhook channel,
and a respawn resumes the session's tracked conversation via `--conversation`.
[WhatsApp routing](whatsapp.md) can run managed Antigravity workers that
resume their saved conversation. A profile's MODEL maps to `--model`
and EFFORT to `--effort`; SYSTEM_PROMPT is ignored. agy reads
`AGENTS.md`/`GEMINI.md` from the working directory up to the repository
root, plus `~/.gemini/GEMINI.md`, which is seeded as a link to the box guide.
It loads at most 24 KB of each file, which is why the box guide keeps its
detail in these topic files.

## Profiles

An agent PROFILE is the worker: a harness plus a model, an effort level, an
appended system prompt and environment. (`claude --agent` and `opencode
--agent` name a worker too, which here is `--profile`; our own old `--agent`
flag meant `--harness` and still works with a deprecation line.)

    agent-box-profile set NAME HARNESS=claude MODEL=sonnet EFFORT=low KEY=value
    agent-box-profile show NAME
    agent-box-session add [NAME] --profile PROFILE

A `-- EXTRA_ARGS` tail still wins over the profile. Signing in to Claude or
Codex creates that harness's starter profile if needed and, when no valid
default exists, makes it the default.

A profile's plain `KEY=VALUE` keys are HARNESS environment (API keys,
endpoint URLs such as `ANTHROPIC_BASE_URL`). The assistant and every tool it
runs can read them, and every session of this user can read them from /proc:
convenience, not isolation. A value the assistant must NOT see goes in the
secret broker (`agent-box-secret --profile NAME set KEY --stdin`, or
"Secrets for tools" on the profile's row in settings); only the
`exec_with_secrets` tool injects it, into one command. A name is one or the
other in a profile, never both.

One profile can be the DEFAULT: `agent-box-profile default NAME` (or the star
in settings). It is preselected in every "new session" picker and used by
`agent-box-session add` with neither `--profile` nor `--harness`;
`agent-box-profile default --clear` unsets it. A standing watch never uses
it: a watch's worker is the profile the watch names, or the box-wide
`AGENT_BOX_HOOK_PROFILE` (`agent-box-session env set AGENT_BOX_HOOK_PROFILE
NAME`).

## Remote Control and daemon mode

Claude's default `--remote-control true` keeps one ordinary TUI and mirrors
it to the Claude apps, like `/rc` inside a running session.
`agent-box-session add NAME --harness claude --daemon` runs the persistent
`claude remote-control` host instead: one agent-box row and one slot serve
several app-created conversations, which are not separate rows. It has no
kickoff prompt, transcript download, WhatsApp target or conversation pane.
Limit its conversations with Claude's own flags after `--`, such as
`-- --capacity 4`. `--harness codex --daemon` starts the equivalent Codex
app-server pairing daemon.

## Hook session limit and hibernation

Sessions started by webhooks (`hook-*`) share one limit, about one per GiB of
RAM by default (`sessionLimit` in the box configuration overrides it).
Running and pending hooks reserve slots. Sessions a person starts, sign-in and
pairing sessions, and shell panes bypass it. Restarting a stopped hook needs a
free slot, and `restart --all` refuses without changing anything if its hook
starts would exceed the limit.

When a new hook is refused at the limit, agent-box may hibernate the oldest
conservatively idle Claude or Codex hook: its process exits, its name and
native conversation ID stay recorded, and a later routed message resumes that
exact conversation. An open turn, unresolved assignment, webhook
subscription, pending delivery, unknown transcript state or Remote Control
server keeps a hook resident. `sessionHibernationGraceSeconds` (default 30)
sets the minimum age of its completed turn. This is overload control, not a
memory guarantee.

## Environment and nix details

Secrets in `~/.config/agent-box/env` are KEY=value lines; blank lines and `#`
comments are ignored. A multi-line value (set with `--stdin`) is stored
double-quoted, which is the one thing to keep if you edit the file by hand.

When the registry maps `nixpkgs` to the box's nixpkgs, `nixpkgs#` is the same
revision the harnesses come from: fixed after the box's first update, the
nixos-unstable channel before it. `nix registry list` shows what it resolves
to. For a newer package, install it from another revision for that one
install (`nix profile add github:NixOS/nixpkgs/nixpkgs-unstable#pulumi`) or
from the project's own flake. `nix registry add nixpkgs
github:NixOS/nixpkgs/nixpkgs-unstable` changes the mapping for your user, and
`nix registry remove nixpkgs` goes back to the box's.
