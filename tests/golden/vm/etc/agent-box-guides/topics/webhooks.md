# Webhooks in detail

The box guide has the everyday commands. This file covers claims in depth,
standing watches, hook sessions, missing events and sender setup.

## Claims and event policies

`--claim` names the object: `42` for an issue or PR by number, `branch:NAME`
for everything CI reports against a branch, `sha:<40 characters>` for
everything it reports against ONE commit. Repeat it; the clauses OR together.

A session claim REQUIRES a policy:

- `--events actionable`: terminal CI failure, a review verdict, a comment, an
  assignment, the object closing, or a PR entering merge conflict state.
- `--events ci-summary`: one event per FINISHED workflow, green included,
  plus any failing job.
- `--events terminal-ci`: every finished job, run and check, whatever the
  outcome. This is many deliveries: twenty jobs send twenty events.
- `--include RULE`: your own predicate, ANDed with the claim.
- `--all-events`: the whole lifecycle.

Whatever policy you pick, an event a watch could start a session for (a
review, a comment, an assignment, a red run) still reaches you, so a narrow
policy never gives your work to a second agent.

- **Use the BARE number for a PR.** GitHub reports a PR comment as an
  `issue_comment` with `issue.number`, so `--claim pr:42` misses discussion
  comments; `42` covers both. `pr:42` and `issue:42` exist for when you want
  only one of the two.
- **Linked objects need their own claims.** `--claim 42` does not cover
  linked issue #41 or PR #43, and nothing is inferred from a branch name.
- **The default branch cannot be claimed**: it would match every later
  commit. To WATCH it, subscribe with `--events ci-summary` and no claim.
- **A numbered claim stops at the merge.** Follow the work with the commit:

      agent-box-webhook subscribe OWNER/REPO \
        --note "PR 42 merged: watching post-merge CI" \
        --claim "sha:$(gh pr view 42 --json mergeCommit --jq .mergeCommit.oid)" \
        --events ci-summary

- **Branch claims miss bare commit statuses.** Terminal CI failure arrives as
  six event shapes. `branch:` covers `workflow_run`, `workflow_job`,
  `check_run`, `check_suite` and `deployment_status`, plus the push `ref` and
  `pull_request.head.ref`, but a commit `status` has no scalar branch field.
  `sha:` covers all six and cannot widen to later pushes. Pass all 40
  characters: the match is exact.
- Prefer `--claim` to a hand-written `--include`: a rule that names one event
  shape leaves the other five unclaimed, and a sibling session turns up.

The CLI prints coverage hints after a session claim; read them.

Claude Code also has MCP tools (`webhook_subscribe`, `webhook_unsubscribe`,
`webhook_subscriptions`) on the same list, but they take raw `include` rules
and have no `--claim`. Use the CLI to claim.

## Delivery details

- A Codex session receives events through a small delivery peer that
  `agent-box-webhook subscribe` starts when run INSIDE the session. An idle
  session wakes at once; a busy one gets the event when its turn ends. A
  subscription made from outside (a shell, a script) is written and its claim
  counts, but nothing is delivered, so a Codex session with a seeded
  subscription must subscribe again itself. `agent-box-webhook status` names
  the thread and the peer.
- Subscriptions are PER SESSION and expire after an hour (`--ttl HOURS`).
- A new GitHub session subscription drops what this box did DIRECTLY (its own
  pushes, comments, reviews and edits) but still delivers its CI results. A
  subscription that passes its own `--exclude` does not get that default.
  Re-subscribing updates a subscription in place and does not add it again.
- `--ignore-sender LOGIN` is a pure sender mute: it also drops that sender's
  CI results. To keep those, put the sender check in `--when`/`--drop`.

## Standing watches

For events NO session owns - new issues, new PRs, CI on a repo nobody works
on - add a standing watch instead of a long session subscription:

    agent-box-webhook subscribe OWNER/REPO --deliver-to subagent \
      --profile responder --note "standing watch: answer new issues"

Matching events start a FRESH `hook-*` session primed with the event text;
bursts coalesce into one. Watches are shared, never expire by default, and
`agent-box-webhook ls` lists them under `dispatch`.

- Give the worker its instructions in a PROFILE, not the note. A watch's note
  is at most 1000 characters (a session's, 300) and a longer one is refused.
  `SYSTEM_PROMPT` works for Claude profiles; a Codex worker's instructions go
  in the working directory's `AGENTS.md`. With no `--profile` and no
  `AGENT_BOX_HOOK_PROFILE`, the box's default harness starts with only the
  note, the event and the box's spawn preamble.
- `--name NAME` gives different rules on one topic their own profiles, for
  example an `issues` rule with `--profile triage` and a `ci` rule with
  `--profile debugger`. Re-subscribing updates only that (topic, name) pair;
  pass the same `--name` to `unsubscribe --deliver-to subagent` to remove it.
  The settings page's Automations panel edits named rules too.
- The earliest-subscribed matching watch takes an event, so keep rules
  disjoint, including any older wildcard or unnamed watch.
- A watch must carry `--when`/`--drop` rules (JSON predicates over payload
  paths; see `agent-box-webhook --help`). For a GitHub topic with no rules,
  `subscribe` fills in a default: opened/reopened issues and PRs, an
  assignment, `@mention` or review request of this box, a review verdict on a PR this box
  opened, and terminal CI failure. A non-GitHub source gets no default.
- Watches on this box's own repos may be governed by the box configuration
  (`services.agent-box.webhook.watchPolicy`) and re-applied when the receiver
  starts. Do not hand-edit a governed entry (its note says so), and do not
  mute a person's login to hide close/merge echoes; the rules already do that.
- A review verdict starts a session only on a PR this box opened. On a PR a
  person opened, the session working on it hears reviews only through its own
  claim.

### Routing to an existing session

Before a watch starts a session, `agent-box-watch-route` looks for the PR,
issue, branch or commit in the transcripts of your Claude and Codex sessions
and asks a small model to pick the destination. Auto mode reuses WhatsApp's
cached backend when available, then tries the installed harnesses in order
(Claude, Codex, Antigravity). If a session you can message holds the
object, the batch goes to it as a `routed:<name>` event (marked untrusted
like any GitHub event) and nothing starts; a stopped or hibernated owner is
woken. A live Claude Remote Control daemon conversation is eligible when its
exact webhook peer and inbox can be verified; the relay asks a model to copy
the untrusted event, so exact wording is not guaranteed. No claim is needed
for this. When the owner cannot be messaged, or only an earlier session touched the object, the new worker's prompt lists
those transcripts under `EARLIER WORK ON THESE EVENTS' OBJECT`: read the end
of each file (`tail -c 20000 FILE`) before acting, and do not edit that
session's worktree. If routing fails, the watch starts a session. The router
uses `AGENT_BOX_ROUTER_BACKEND` and `AGENT_BOX_ROUTER_MODEL`.

## Working as a hook-* session

- A `hook-*` session YIELDS to any INTERACTIVE session (one a person or the
  box's configuration started). Two `hook-*` sessions are equals; whichever
  already holds the object keeps it. A missing claim is not proof that the
  work is free.
- Your prompt lists what `agent-box-session peers` reported at spawn. Run it
  again. If a live session has the object, hand it what the event said and
  run `agent-box-session rm NAME` on yourself: that is the whole job.
- If nobody has it, the work is yours: investigate, report, push to a branch
  you created. Leave anything irreversible on work you did not start
  (merging, closing an issue, deleting a branch, deploying) to whoever
  started it. Green checks are not authority to decide that.
- You were subscribed to the event's repo at spawn. A session started by a CI
  outcome owns that COMMIT's CI, every event shape included; a later failure
  on the same ref is a new commit and gets its own session.
- When done, run `agent-box-session rm NAME`. Run on yourself, it waits until
  your last turn closes with nothing queued; new input cancels it, so read it
  and run `rm` again. Codex cannot show queued input, so for Codex it only
  waits out an open turn. `rm --now NAME` removes at once. Hook sessions are
  ephemeral: a stopped one delists itself, but a CRASHED one stays listed for
  inspection until you `rm` it.

## When nothing arrives: a quiet repo, or a deaf box?

GitHub does not retry a webhook, so anything sent while the box could not
answer is lost, and a healthy subscription looks the same either way.

    agent-box-webhook status                   # ingress: last ACCEPTED delivery
    agent-box-webhook backfill --dry-run       # what was missed, change nothing
    agent-box-webhook backfill                 # ask GitHub to send it again
    agent-box-webhook backfill OWNER/REPO      # a repo no topic names

`backfill` reads GitHub's own delivery log and re-requests every failed
delivery over the real signed path; nothing is forged locally. It is safe to
run twice, and it also runs by itself at session start. The default window
is 6 hours (`--hours` widens it to about three days). A wildcard topic names
no repo, so name it as an argument. The token needs webhook access ("Webhooks:
read and write", or `admin:repo_hook`); without it GitHub answers 404, not
403.

A delivery that GitHub logged with a timeout (500, "awaiting headers") means
this box answered too slowly, usually because it was out of memory. Free
memory first, then backfill.

Also check capacity: in `agent-box-webhook status`, `dispatch` shows the live
hook count against the limit and the last batch the limit turned away
(`lastRefusal`; `deferred: true` there is history, not a queue). A refused
batch waits and is offered again as slots free, for up to an hour.
`dispatch.recentHookSessions` lists the last ten hook spawns and endings: an
`end` with a small `lifeSeconds` and `how: rm` is a session that yielded,
so "nothing is listed" does not mean "nothing started".

## Registering a sender

    agent-box-webhook setup github   # endpoint URL and HMAC secret (minted once)
    agent-box-webhook url            # endpoints and sources, not the secret

Register the URL and secret in the repo (Settings -> Webhooks, content type
`application/json`); `setup` also prints a ready-made `gh api` command. Until
a secret exists the endpoint rejects everything. The user has no shell, so
send them to the settings page's Webhook panel at ${AGENT_BOX_URL}settings/,
which shows each source's URL and secret with copy buttons.

`agent-box-webhook rotate [SOURCE]` (or Rotate in that panel) replaces a
leaked secret. The cutover is immediate: deliveries signed with the old
secret get 401 and GitHub does not retry them, so rotate only when the sender
can be updated at once, and say so.
