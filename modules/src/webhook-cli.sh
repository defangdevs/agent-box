set -eu
# jq/python3/coreutils resolve from PATH (system packages); the pinned
# webhook.py store path comes from the env the generated wrapper exports
# (issue #154, Phase 2).
JQ=jq
PY=python3
SCRIPT="${AGENT_BOX_WEBHOOK_SCRIPT:?}"
# The supervisor puts these in every session's tmux environment; the
# fallbacks keep the CLI usable from a stray login shell or a cron job.
STATE_DIR="${LOCAL_WEBHOOK_STATE_DIR:-$HOME/.local/state/local-webhook}"
SOURCES="$STATE_DIR/sources.json"
export LOCAL_WEBHOOK_STATE_DIR="$STATE_DIR"
# Never let a CLI invocation bind the ingress the daemon owns.
export LOCAL_WEBHOOK_PORT=0
# A daemon child has TWO Claude IDs on current Claude Code: Bash sees the
# native transcript ID, but its MCP server sees a different ID. The peer keys
# its filter with the latter. Resolve the live peer by process ancestry, never
# by recency or the daemon pane, and give webhook.py the peer's actual ID.
_claude_scope_verified=""
if [ "${LOCAL_WEBHOOK_CLAUDE_DELIVERY:-}" = send ] && [ -n "${LOCAL_WEBHOOK_SESSION:-}" ]; then
  case "$LOCAL_WEBHOOK_SESSION" in
    (*.c????????) ;;
    (*)
      _peer_id="$("$PY" - "$STATE_DIR" "$LOCAL_WEBHOOK_SESSION" <<'PYCODE'
import glob
import json
import os
import re
import socket
import stat
import sys

state, key = sys.argv[1:]
config = os.environ.get('CLAUDE_CONFIG_DIR') or os.path.expanduser('~/.claude')
native = os.environ.get('CLAUDE_CODE_SESSION_ID', '')
if not re.fullmatch(r'[A-Za-z0-9_-]+', key) or not re.fullmatch(r'[0-9a-fA-F-]{36}', native):
    sys.exit(1)
pid = os.getppid()
owners = []
for _ in range(16):
    if pid <= 1:
        break
    try:
        fields = open('/proc/%d/stat' % pid).read().rpartition(')')[2].split()
        try:
            with open(os.path.join(config, 'sessions', '%d.json' % pid)) as fh:
                record = json.load(fh)
            if (record.get('pid') == pid and record.get('sessionId') == native
                    and str(record.get('procStart')) == fields[19]
                    and record.get('entrypoint') == 'sdk-cli'
                    and stat.S_ISSOCK(os.stat(record['messagingSocketPath']).st_mode)):
                owners.append((pid, record['messagingSocketPath']))
        except (OSError, ValueError, KeyError, TypeError):
            pass
        pid = int(fields[1])
    except (OSError, ValueError, IndexError):
        break
if len(owners) != 1:
    sys.exit(1)


def connects(path):
    # A bound socket file is not a listener. Connect through a directory fd so
    # a long path stays within the AF_UNIX limit.
    fd = os.open(os.path.dirname(path), os.O_RDONLY)
    try:
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(1)
            conn.connect('/proc/self/fd/%d/%s' % (fd, os.path.basename(path)))
    finally:
        os.close(fd)


# The Claude inbox must accept connections too, not only the webhook peer.
try:
    connects(owners[0][1])
except (OSError, ValueError):
    sys.exit(1)
# The state directory is a literal path, even if it holds glob characters.
instances = os.path.join(glob.escape(state), 'instances')
peers = []
for path in glob.glob(os.path.join(instances, key + '.c*.sock')):
    name = os.path.basename(path)
    match = re.fullmatch(re.escape(key) + r'\.c([0-9a-f]{8})\.([0-9]+)\.sock', name)
    if not match:
        continue
    try:
        peer = int(match.group(2))
        fields = open('/proc/%d/stat' % peer).read().rpartition(')')[2].split()
        if int(fields[1]) != owners[0][0] or not stat.S_ISSOCK(os.stat(path).st_mode):
            continue
        connects(path)
        with open('/proc/%d/environ' % peer, 'rb') as fh:
            env = dict(x.split(b'=', 1) for x in fh.read().split(b'\0') if b'=' in x)
        ident = env.get(b'CLAUDE_CODE_SESSION_ID', b'').decode()
        override = env.get(b'LOCAL_WEBHOOK_CLAUDE_TARGET', b'').decode().strip()
        if (env.get(b'LOCAL_WEBHOOK_SESSION', b'').decode() == key
                and env.get(b'LOCAL_WEBHOOK_CLAUDE_DELIVERY') == b'send'
                and (not override or override == owners[0][1])
                and re.fullmatch(r'[0-9a-fA-F-]{36}', ident)
                and re.sub(r'[^0-9a-f]', '', ident.lower())[:8] == match.group(1)):
            peers.append((ident, match.group(1), path))
    except (OSError, ValueError, UnicodeError, IndexError):
        continue
if len(peers) != 1:
    sys.exit(1)
ident, suffix, peer_path = peers[0]
# local-webhook's receiver shares the inbox among all live peers of a key,
# including a peer whose owner cannot be discovered here.
live = []
for path in glob.glob(os.path.join(instances, key + '.c' + suffix + '.*.sock')):
    match = re.fullmatch(re.escape(key) + r'\.c' + suffix + r'\.([0-9]+)\.sock', os.path.basename(path))
    if not match:
        continue
    try:
        os.kill(int(match.group(1)), 0)
        if stat.S_ISSOCK(os.stat(path).st_mode):
            live.append(path)
    except OSError:
        continue
# The one live socket must be the peer validated above, not a replacement.
if live != [peer_path]:
    sys.exit(1)
print(ident)
PYCODE
)" || _peer_id=""
      if [ -n "$_peer_id" ]; then
        CLAUDE_CODE_SESSION_ID="$_peer_id"
        export CLAUDE_CODE_SESSION_ID
        _claude_scope_verified=1
      fi
      ;;
  esac
  _conv="$(printf '%s' "${CLAUDE_CODE_SESSION_ID:-}" | tr 'A-Z' 'a-z' | tr -cd '0-9a-f' | cut -c1-8)"
  if [ "${#_conv}" -eq 8 ]; then
    case "$LOCAL_WEBHOOK_SESSION" in
      (*".c$_conv") ;;
      (*) LOCAL_WEBHOOK_SESSION="$LOCAL_WEBHOOK_SESSION.c$_conv" ;;
    esac
    export LOCAL_WEBHOOK_SESSION
  fi
fi
# The box's own per-user state, not local-webhook's: the session registry the
# hook-* ceiling is counted from, and where the spawn wrapper writes down a
# batch it refused (issue #170). Both are read-only here.
SESSIONS="$HOME/.config/agent-box/sessions.json"
HOOK_REFUSED="$HOME/.local/state/agent-box/webhook-spawn-refused.json"
HOOK_LOG="$HOME/.local/state/agent-box/hook-sessions.jsonl"
# ...and what the last ingress sweep found (issue #605): whether the SENDER
# has managed to reach this box lately, which is the one question a session
# waiting on events cannot answer from anything local. Written by
# agent-box-webhook-backfill, read-only here.
BACKFILL="$HOME/.local/state/agent-box/webhook-backfill.json"

# A remote-controlled Codex task has no MCP channel of its own. local-webhook
# therefore delivers through `codex queue`, using a detached peer keyed to the
# Codex thread that ran this CLI. That peer dies with the agent unit, while the
# subscription filter deliberately survives, so remember the last subscribed
# thread separately for the supervisor to wake after a unit restart.
CODEX_WAKE_DIR="$HOME/.local/state/agent-box/codex-wake"

codex_wake_file() {
  _key="${LOCAL_WEBHOOK_SESSION:-}"
  case "$_key" in (*[!A-Za-z0-9_-]*|"") return 1 ;; esac
  printf '%s/%s\n' "$CODEX_WAKE_DIR" "$_key"
}

remember_codex_wake() {
  _thread="${CODEX_THREAD_ID:-${CODEX_SESSION_ID:-}}"
  case "$_thread" in
    (*[!0-9a-fA-F-]*) return 0 ;;
    (????????-????-????-????-????????????) ;;
    (*) return 0 ;;
  esac
  _wake="$(codex_wake_file)" || return 0
  mkdir -p "$CODEX_WAKE_DIR" || return 0
  chmod 700 "$CODEX_WAKE_DIR" 2>/dev/null || true
  _tmp="$(mktemp "$CODEX_WAKE_DIR/.wake.XXXXXX")" || return 0
  if printf '%s\n' "$_thread" > "$_tmp"; then
    chmod 600 "$_tmp" 2>/dev/null || true
    mv -f "$_tmp" "$_wake" 2>/dev/null || rm -f "$_tmp"
  else
    rm -f "$_tmp"
  fi
}

# True when this process runs inside a conversation of a Claude Remote Control
# daemon session (`agent-box-session add NAME --harness claude --daemon`).
# LOCAL_WEBHOOK_SESSION is "<user>-<session>" (webhookSessionEnvArgs), and the
# registry marks the daemon. A Codex caller is never one: Codex delivers through
# its own peer, not a Claude channel.
claude_rc_daemon_conversation() {
  [ -z "${CODEX_THREAD_ID:-}${CODEX_SESSION_ID:-}" ] || return 1
  _cs="${LOCAL_WEBHOOK_SESSION:-}"
  _cs="${_cs#"$(id -un)"-}"
  [ -n "$_cs" ] && [ -r "$SESSIONS" ] || return 1
  "$JQ" -e --arg s "$_cs" \
    '.sessions[$s] | (.agent // "claude") == "claude" and (.remoteControlDaemon == true or .remoteControlServer == true)' \
    "$SESSIONS" >/dev/null 2>&1
}

forget_codex_wake_if_idle() {
  _wake="$(codex_wake_file)" || return 0
  _filter="$STATE_DIR/filter.${LOCAL_WEBHOOK_SESSION}.json"
  _topics=0
  if [ -s "$_filter" ]; then
    _topics="$($JQ -r 'if .enabled == false then 0 else (.topics // []) | length end' \
      "$_filter" 2>/dev/null)" || return 0
  fi
  case "$_topics" in (''|*[!0-9]*) return 0 ;; esac
  [ "$_topics" -gt 0 ] || rm -f "$_wake"
}

existing_note_for() {
  # existing_note_for TOPIC — the note this session already stores for that
  # topic, or nothing. Read-only, and silent about every way it can fail: a
  # missing or unreadable filter simply means "no note stored", which is the
  # answer that makes the caller write one.
  _en_topic=${1:-}
  [ -n "$_en_topic" ] || return 0
  if [ -n "${LOCAL_WEBHOOK_SESSION:-}" ]; then
    _en_file="$STATE_DIR/filter.${LOCAL_WEBHOOK_SESSION}.json"
  else
    _en_file="$STATE_DIR/filter.json"
  fi
  [ -s "$_en_file" ] || return 0
  # A bare "owner/repo" is the github shorthand and is stored normalized, so
  # ask about both spellings rather than missing the entry on a renew.
  "$JQ" -r --arg t "$_en_topic" \
    '[(.topics // [])[] | select(.topic == $t or .topic == "github:" + $t)
      | .note // ""] | map(select(. != "")) | first // ""' \
    "$_en_file" 2>/dev/null || true
}

usage() {
  cat <<'USAGE'
usage: agent-box-webhook subscribe TOPIC [--note TEXT] [--ttl HOURS]
                                         [--deliver-to session|subagent]
                                         [--renew-on-event] [--ignore-sender LOGIN]...
                                         [--when JSON] [--drop JSON]
                                         [--claim SPEC]... [--profile NAME] [--name NAME]
                                         [--events POLICY | --all-events]
       agent-box-webhook unsubscribe TOPIC [--deliver-to session|subagent] [--name NAME]
       agent-box-webhook ls
       agent-box-webhook status
       agent-box-webhook emit SOURCE [JSON] [--event NAME] [--delivery-id ID]
       agent-box-webhook read-content ID
       agent-box-webhook backfill [OWNER/REPO]... [--dry-run] [--hours N]
       agent-box-webhook url
       agent-box-webhook setup [SOURCE]
       agent-box-webhook rotate [SOURCE]

Route webhook events to an agent instead of polling for them. TOPIC is
"source:key" — a bare "owner/repo" means github:owner/repo, and "owner/*"
also works. There is no wildcard for a whole source or for everything
(local-webhook 0.13.0), so name a repo or a prefix. A session receives only
what it subscribed to: no filter file now means no deliveries, where before
0.13.0 it meant all of them. --note says why you subscribed and is echoed
under every delivery, so a later session still has the context.

Two delivery shapes:
  --deliver-to session   (default) events arrive as messages in THIS
                         session. Per session, expires after 1h — --ttl
                         HOURS for a longer wait, --renew-on-event to reset
                         the clock on every delivery. Avoid --ttl 0 here: a
                         pinned topic interrupts whatever session is active,
                         indefinitely.
  --deliver-to subagent  standing watch, for events no session owns (new
                         issues/PRs, CI on a repo nobody is working on).
                         Each matching event batch spawns a FRESH hook-*
                         session primed with the event text; bursts coalesce
                         into one. SHARED across sessions and pinned (--ttl
                         0) by default; `ls` shows these under "dispatch".
                         Keep --note to a short purpose (over 1000 characters
                         is refused, never cut); put the worker's instructions, safety
                         rules and model in a profile (`agent-box-profile
                         set NAME HARNESS=... SYSTEM_PROMPT=...`) and pass
                         --profile NAME (SYSTEM_PROMPT is Claude-only; a
                         Codex worker's instructions go in the working
                         directory's AGENTS.md). Without --profile and
                         AGENT_BOX_HOOK_PROFILE the box's default harness
                         starts with no profile model or prompt: just the
                         note, the event and the box's spawn preamble.
                         local-webhook >= 0.23.0 has no built-in policy: a
                         subagent watch MUST carry --when/--drop rules or it
                         is refused outright — there is no failures-only CI
                         brake standing in for a rule-less one any more. A
                         GitHub topic (github:owner/repo, or the bare
                         owner/repo shorthand) with neither flag gets a
                         DEFAULT --when filled in here — opened/reopened
                         issues and PRs, an assignment, @mention or review request naming
                         this box, a review verdict on a PR it wrote, and
                         terminal CI failure — the same vocabulary
                         services.agent-box.webhook.watchPolicy's own default
                         uses, scoped to this box's GitHub login when known.
                         Pass --when/--drop yourself to replace it, or to
                         subscribe a non-GitHub source (which gets no
                         default). A watch's own rules are the only thing
                         deciding whether it spawns; a live session
                         subscribed to the same topic still holds first
                         claim over any watch, GitHub or not.
                         A spawned session is subscribed to the event's own
                         repo for it, so its own CI spawns no sibling.
                         THERE IS A CEILING: hook sessions running or queued
                         share a RAM-sized limit (about one/GiB by default),
                         which sessionLimit can override. Manual sessions bypass
                         it and are never hibernated. Hook sessions are
                         removed by the agent they start, so enough of them
                         still running stall every watch on the box. A batch
                         that arrives then is QUEUED, not dropped: the spawn
                         wrapper declines it (exit 75) and the receiver
                         re-offers it as slots free, giving up only after
                         LOCAL_WEBHOOK_SPAWN_DEFER_MAX_S (an hour here).
                         `status` reports which answer the LAST refused batch
                         got, never whether it is still waiting.
                         Stopping a session frees its slot;
                         `agent-box-session rm NAME` also delists it.
                         `status` reports the count, the ceiling and the last
                         refusal, and `ls` says so too once the box is at the
                         ceiling.

--ignore-sender LOGIN mutes echoes of that sender's own comments and pushes
("@self" is $LOCAL_WEBHOOK_SELF — the login this box acts as, resolved from
this environment's GitHub token by `agent-box-webhook-self`; with no token and
no cached answer it matches nobody). Since local-webhook 0.23.0 this is a PURE
sender mute — it also drops that sender's CI-outcome events, where earlier
versions delivered those anyway. Put the sender check INSIDE --when/--drop
instead ({"path": "sender.login", "notIn": [...]}) when a CI result from that
sender should still get through.

--claim says "I have picked this up", and is the reason a standing watch
does not start a second session on top of you. SPEC is one of:

  42              the issue OR pull request numbered 42
  pr:42           ONLY the pull request (see below)
  issue:42        only the issue
  branch:NAME     everything CI reports against that branch
  sha:COMMIT      everything CI reports against that ONE commit (full 40
                  characters; the only claim that covers all six shapes,
                  and the only one that cannot widen under you)

Repeatable; the clauses OR together. Picking up a PR is normally both, plus
a policy saying which of its events you actually need:

  agent-box-webhook subscribe OWNER/REPO --note "PR 42: CI + review" \
    --claim 42 --claim branch:fix/42-thing --events actionable

The repository's DEFAULT branch is refused as a claim: it moves, everyone
merges onto it, and a claim on it matches every later commit and every
workflow/check lifecycle event on them for the whole TTL. To watch it
without owning it, subscribe with --events and no claim.

A numbered claim stops at the merge, and this prints so when you make one:
the work moves onto the default branch, which you cannot claim, so after a
merge re-subscribe with --claim sha:<merge commit>.

--events POLICY is the OTHER half, and a session --claim requires one:
scope says which object is yours, not which of its events you need, and a
scope-only claim used to subscribe you to the whole lifecycle (37
submissions in two minutes, issue #706). POLICY is one of:

  actionable      something is asking you to do something — terminal CI
                  FAILURE, a review verdict, a comment, an assignment, the
                  object closing or reopening, or a PR entering conflict
  ci-summary      one event per FINISHED workflow, whatever the outcome
                  (green too), plus any failing job; no per-job success
                  events. The one for "did my merge pass?"
  terminal-ci     every job, run and check that has FINISHED, whatever the
                  outcome; excludes queued, in_progress and check-created

--include JSON does the same job with your own predicate, and is ANDed with
the claim rather than refused alongside it. --all-events is the explicit
opt-in to every lifecycle event of the claimed object.

Whichever you pick, an event a standing watch could spawn on stays claimed
and is delivered: webhook.py reads this one rule both to deliver and to
decide ownership, so a policy that dropped a review would also stop claiming
it and a reviewer would start a second session on your PR.

Use the BARE number for a PR. GitHub reports a PR comment as an
issue_comment carrying issue.number, not pull_request.number, so pr:42
claims the PR and its reviews but leaves those discussion comments
unclaimed. pr:/issue: are for when you deliberately want only one path.

Successful session claims print coverage hints. A branch claim needs the
PR's number to cover its discussion comments; a numbered claim needs a
branch or commit claim for CI. Linked issues and PRs with DIFFERENT numbers
each need their own claim: a claim does not follow those associations.
Branch claims miss commit-status events; add the full current commit SHA
for coverage across all CI event shapes for that commit.

Prefer this to hand-writing --include. A claim only covers the payload
paths it names, and CI reports terminal failure under six event shapes —
so a hand-written claim that names one is silently unclaimed for the rest.
That is not hypothetical: it is how PR #417 got a second session editing
the same git worktree as the first.

--claim branch: writes five of the six (workflow_run.head_branch,
workflow_job.head_branch, check_run.check_suite.head_branch,
check_suite.head_branch, deployment.ref), plus the push ref and
pull_request.head.ref, which are not CI. The sixth, a bare commit status,
CANNOT be claimed by branch: it carries no scalar branch, only a `branches`
array, and the payload language indexes lists by number only. If your repo's
CI reports through commit statuses, you stay exposed on that one shape —
unless you claim the COMMIT, which every one of the six carries as a
scalar: --claim sha:<40 characters> reaches all of them.

--name NAME gives a watch an independent identity on the same topic. Use
separate names and non-overlapping --when rules for different event profiles.
Re-subscribing updates only (topic, name); unsubscribe TOPIC --name NAME
--deliver-to subagent removes only that watch. Without --name, both commands
target only the unnamed watch. Names are 1-64 letters, digits, dots, _ or -.
If several rules accept an event, the earliest-subscribed matching watch wins.
Named watches are not rewritten by the topic-based declared watch policy.

--profile NAME (subagent watches only) names the agent profile the sessions
THIS watch spawns start on — a harness, a model, an effort level, an appended
system prompt (agent-box-profile ls). It beats the box-wide
AGENT_BOX_HOOK_PROFILE, so one repo can triage new issues cheaply and put
something stronger on a red build:

    agent-box-webhook subscribe OWNER/REPO --deliver-to subagent \
      --when '{"any":[{"path":"action","in":["opened"]}]}' \
      --profile cheap-triage --note "standing watch: new issues"

It is stored on the subscription as spawnConfig.profile (webhook.py's
--spawn-config), so `agent-box-webhook ls` shows it. --profile '' clears it.
A profile that does not exist when an event arrives is reported and ignored,
and the session starts on the box default — a delivery is never dropped for
a renamed profile.

--when / --drop attach payload rules to the subscription: deliver (or
spawn) ONLY events matching --when, never those matching --drop. Rules are
JSON — {"any"/"all": [...]} over {"path": "a.b.c", "in"/"notIn": [values]}
leaves. A subagent subscription's rules are its ENTIRE policy (0.23.0 removed
the built-in failures-only CI fallback), and sender muting belongs INSIDE the
rules ({"path": "sender.login", "notIn": [...]}) rather than --ignore-sender.
NOTE: rules on the box's own standing watches may be managed declaratively
(services.agent-box.webhook.watchPolicy) and re-applied whenever the
receiver daemon starts — such entries say so in their note; change the
NixOS config, not the entry.

`status` prints JSON, and warns on stderr when the local-webhook a SESSION
loads is OLDER than the version this box pins, or when a live session
predates scoped instance sockets. Either one blinds the standing-watch
ownership brake, and neither is visible anywhere else (issue #193). A cache
NEWER than the pin is normal — claude tracks the marketplace's default
branch — and is reported in the JSON (`plugin.skew`) without a warning.

Its `dispatch` object is where to look when standing watches seem dead:
`hookSessions` is the legacy field name for ALL running/queued sessions
against the shared ceiling, `lastRefusal`
is the batch the ceiling most recently turned away (with a running total), and
`warning` — the same field `ls` sets when the receiver has no spawn command —
is present exactly when a match right now would spawn nothing.
`lastRefusal.deferred` records the ANSWER the wrapper gave that batch — 75,
declined for retry, rather than a failure that drops it. It is history, not a
queue: nothing rewrites it once the batch starts, or once the receiver gives
up on it at LOCAL_WEBHOOK_SPAWN_DEFER_MAX_S. Whether a batch is waiting RIGHT
NOW is the receiver's own state and is not reported here.

One-time per SENDER, to make its deliveries possible at all:
  agent-box-webhook setup github   # prints that source's URL and its HMAC
                                   # secret, minting the secret on first run
                                   # and reusing it on later ones
then register that URL + secret in the sender (GitHub: repo Settings ->
Webhooks -> Add webhook, content type application/json, pick the events).
SOURCE is any sender that signs its body the same way (`setup stripe`, and
so on); it defaults to github, and each source gets its own path and secret.

When the wait is long and NOTHING has arrived, `backfill` is the command that
tells a quiet repo from a deaf box: it reads GitHub's own delivery log, prints
when a delivery was last accepted, and asks GitHub to send again everything it
could not hand over (nothing is retried by a sender, so an outage is otherwise
permanent loss). `status` reports what the last sweep found, with no network
call of its own. `backfill --help` for the window and the caps.
USAGE
}

ensure_state() { mkdir -p "$STATE_DIR"; chmod 700 "$STATE_DIR"; }

# Read-only diagnosis: `status` must leave state untouched, so it never
# repairs the mode. It only creates a MISSING directory (first run), and a
# failure to do so is reported and not fatal (issue #1048).
ensure_state_for_read() {
  [ -d "$STATE_DIR" ] && return 0
  mkdir -p "$STATE_DIR" 2>/dev/null && return 0
  echo "webhook: state directory $STATE_DIR is unavailable (read-only filesystem?); continuing" >&2
}

valid_source() {
  case "$1" in (*[!A-Za-z0-9_-]*|"") return 1 ;; esac
}

endpoint() {
  # Exported by the agent unit (alongside AGENT_BOX_URL) only when this user
  # actually has a browser terminal — which is exactly when Caddy serves the
  # endpoint, so an unset value means there is nothing to register.
  if [ -n "${AGENT_BOX_WEBHOOK_URL:-}" ]; then
    printf '%s' "$AGENT_BOX_WEBHOOK_URL"
  else
    echo "agent-box-webhook: no endpoint — this user has no browser terminal (web.passwordHashFile unset)" >&2
    return 1
  fi
}

# source_template SOURCE — the wire config that sender needs, as a jq object.
#
# local-webhook is source-generic: signatureHeader / keyPath / senderPath /
# eventHeader are per-source keys in sources.json, and every one of them
# DEFAULTS TO GITHUB'S. So a sender that signs in its own header was set up
# here into a configuration that answers its every delivery 401, and the
# instructions printed below said `x-hub-signature-256` while the sender used
# something else. An agent that trusts its own tooling registered the webhook
# and then watched a silent endpoint. Sources we know the shape of are written
# correctly the first time; anything else still gets GitHub's defaults, which
# is what `setup stripe` has always meant.
source_template() {
  case "$1" in
    linear)
      # Linear signs the raw body with HMAC-SHA256, hex, no "sha256=" prefix,
      # in Linear-Signature. Its payload names the entity in `type` (Issue,
      # Comment, Project) and the verb in `action` (create/update/remove), so
      # no event header exists to read. Keyed on the team so a topic is
      # linear:<TEAM ID> — the closest thing Linear has to owner/repo
      # granularity. Linear's webhook payloads carry related objects as bare
      # IDs, never nested — data.teamId, not data.team.key — so that is the
      # path to read; a nested team object never arrives and a keyPath
      # expecting one would silently match nothing. A Comment event has no
      # team field at all (only data.issueId), joining Project, Document and
      # Initiative events in reaching nobody: keyless payloads are
      # deliberately undeliverable upstream. Teams are what issues live in.
      printf '%s' '{"format":"generic","signatureHeader":"linear-signature","keyPath":"data.teamId","senderPath":"actor.name"}'
      ;;
    email)
      printf '%s' '{"format":"generic","keyPath":"recipient","senderPath":"envelopeSender","retainPayload":true}'
      ;;
    inbox)
      # Owner messages a router hands to the session it chose (agent-box-whatsapp
      # route): keyed on the session name, so inbox:<name> reaches exactly one
      # session, and rendered by local-webhook >= 0.39.0 as the owner's request
      # rather than untrusted data. Only box-local producers that prove the
      # owner wrote the text may emit here.
      printf '%s' '{"format":"generic","keyPath":"session","trust":"owner"}'
      ;;
    routed)
      # GitHub (or other) events the standing watch routes to a session that
      # already works on their object (agent-box-watch-route, issue #1056):
      # keyed on the session name, so routed:<name> reaches exactly one
      # session. NO trust field: unlike `inbox` this text was written by a
      # stranger, so the receiving session sees it as untrusted data. The full
      # text is retained and read with `read-content`, like email.
      printf '%s' '{"format":"generic","keyPath":"session","retainPayload":true}'
      ;;
    slack)
      # local-slack emits through `webhook.py emit`, which signs with this
      # source's own secret. It routes on `route` (<team>/<channel>), so a topic
      # is slack:T0123/C0456; without keyPath every event reaches nobody.
      printf '%s' '{"format":"generic","keyPath":"route"}'
      ;;
    *) printf '%s' '{}' ;;
  esac
}

# source_sig_header SOURCE — the header that source's signature arrives in,
# read back from what is actually configured so the printed instructions can
# never drift from the file.
source_sig_header() {
  h=""
  [ -f "$SOURCES" ] && h="$("$JQ" -r --arg s "$1" '.sources[$s].signatureHeader // empty' "$SOURCES" 2>/dev/null || true)"
  [ -n "$h" ] || h="x-hub-signature-256"
  printf '%s' "$h"
}

secret_of() {
  # secret_of SOURCE — echo the configured secret, or nothing.
  [ -f "$SOURCES" ] || return 0
  f="$("$JQ" -r --arg s "$1" '.sources[$s].secretFile // empty' "$SOURCES" 2>/dev/null || true)"
  if [ -n "$f" ]; then
    case "$f" in (/*) ;; (*) f="$STATE_DIR/$f" ;; esac
    [ -f "$f" ] && cat "$f"
    return 0
  fi
  "$JQ" -r --arg s "$1" '.sources[$s].secret // empty' "$SOURCES" 2>/dev/null || true
}

# Which webhook.py the SESSIONS run, versus the one the box pins (issue #193).
# Two copies exist by design: the receiver daemon and this CLI run the pinned
# store path, while a claude session loads the plugin from claude's own cache,
# which claude clones and updates on its own schedule. Skew there is not
# cosmetic — a pre-0.10.0 peer names its IPC socket "<pid>.sock" instead of
# "<key>.<pid>.sock", which parses to no filter key, so the dispatch ownership
# brake sees no live session at all and one failing run spawns a session per CI
# event again (#192). The plugin fails that way deliberately (a mixed-version
# state dir loses the suppression rather than misapplying it), which is right,
# and which is exactly why the box has to say so: a brake that quietly does
# nothing reads like a brake that works (#170).
PLUGINS="$HOME/.claude/plugins/installed_plugins.json"

plugin_versions() {
  # Versions of the local-webhook plugin claude has installed, newest-listed
  # first, one per line. All scopes: a project-scope install shadows the user
  # one, so reporting only "user" could name a copy no session loads.
  [ -f "$PLUGINS" ] || return 0
  "$JQ" -r '[.plugins["local-webhook@local-channels"] // [] | .[] | .version // empty]
            | unique | .[]' "$PLUGINS" 2>/dev/null || true
}

peer_kinds() {
  # One word per LIVE session peer, from its instance socket name — which is
  # the only thing the dispatch brake has to go on:
  #   keyed   "<key>.<pid>.sock"  claims filter.<key>.json — its own subscriptions
  #   shared  ".<pid>.sock"       empty key, so it claims the shared filter.json
  #   legacy  "<pid>.sock"        pre-0.10.0: parses to no key, claims NOTHING
  # Liveness is checked per pid, like peer_scopes_live(): broadcast() only
  # unlinks a socket after a failed connect, so a crashed peer's socket
  # outlives it and would otherwise count as a live session. /proc rather than
  # `kill -0`, which cannot tell "no such process" from "not yours to signal"
  # — the plugin counts the second as alive, and so must this.
  for sock in "$STATE_DIR"/instances/*.sock "$STATE_DIR"/instances/.*.sock; do
    [ -S "$sock" ] || continue
    base="${sock##*/}"; base="${base%.sock}"
    pid="${base##*.}"
    case "$pid" in (""|*[!0-9]*) continue ;; esac
    [ -d "/proc/$pid" ] || continue
    if [ "$base" = "$pid" ]; then printf 'legacy\n'
    elif [ "${base%.*}" = "" ]; then printf 'shared\n'
    else printf 'keyed\n'; fi
  done
}

# ----------------------------------------------------- standing-watch cap ---
# Standing watches are the one delivery shape with no session behind it, so
# when the spawn wrapper refuses a batch (too many sessions running)
# nothing else is holding those events. That refusal used to reach only the
# receiver daemon journal while every listing here still said "subscribed" —
# four hook sessions whose agents forgot `agent-box-session rm` made the whole
# box inert and it read like a quiet week (issue #170). These three read the
# state the wrapper decides on, so `status` and `ls` can say it.
#
# Since #301 the refusal is a DEFERRAL (the wrapper exits 75), so the batch
# waits for a slot instead of dying at the cap — but the cap is still what an
# operator has to clear, and the wait is bounded, so the reporting below stays
# exactly as loud as it was.

hook_capacity_snapshot() {
  # A refusal (missing binary, refused lock, ...) must not be fatal here:
  # this script runs under `set -e`, and a bare `x=$(cmd)` assignment DOES
  # propagate a failing command's status, unlike a pipeline ending in `||`.
  # Callers treat an empty snapshot as "unknown" (null), same as before.
  agent-box-session capacity 2>/dev/null || true
}

hook_sessions() {
  # $1 = a snapshot from hook_capacity_snapshot, so a caller reading both
  # .used and .max reads them from the SAME check — two separate
  # `agent-box-session capacity` calls could straddle a session starting or
  # stopping between them and report numbers that never coexisted.
  [ -n "$1" ] && "$JQ" -er '.used' <<<"$1" 2>/dev/null || printf 'null\n'
}

hook_max() {
  [ -n "$1" ] && "$JQ" -er '.max' <<<"$1" 2>/dev/null || printf 'null\n'
}

dispatch_topics() {
  # How many standing watches exist. The shared dispatch filter is webhook.py's
  # file and its format; this only counts entries, so that nothing warns about
  # a ceiling on a box that dispatches nothing.
  f="$STATE_DIR/filter.dispatch.json"
  if [ -s "$f" ]; then
    "$JQ" -r '(.topics // []) | length' "$f" 2>/dev/null || printf '0'
  else
    printf '0'
  fi
}

hook_capacity_warning() {
  # hook_capacity_warning LIVE MAX — the one sentence `status` and `ls` both
  # print when the ceiling has stalled the watches, and nothing when it has
  # not. One wording in one place: two copies would drift, and this is the
  # sentence the reader acts on.
  if [ "$1" = null ] || [ "$2" = null ]; then
    printf '%s' "Cannot determine shared session capacity; inspect agent-box-session capacity."
    return 0
  fi
  [ "$1" -ge "$2" ] || return 0
  printf '%s' "$1 of at most $2 hook sessions are running or queued, so every \
standing watch is stalled: a matching event batch starts nothing now. The \
spawn wrapper DECLINES it (exit 75) and the receiver holds it, re-offering it \
as slots free and dropping it only once the wait outlasts \
LOCAL_WEBHOOK_SPAWN_DEFER_MAX_S — so clearing the cap is still the fix. Free \
a hook slot (agent-box-session ls, then agent-box-session stop NAME, or \
agent-box-session rm NAME to delist it for good), or raise \
sessionLimit in the box configuration."
}

# local-webhook >= 0.23.0 refuses to create a --deliver-to subagent entry
# that carries neither --when nor --drop (issue #380: the built-in
# failures-only CI brake that used to stand in for a rule-less one is gone).
# That is exactly the shape of the one-liner this box's own guide documents
# (`agent-box-webhook subscribe OWNER/REPO --deliver-to subagent --note ...`),
# so fill in a default --when here for a GitHub topic left rule-less — the
# same vocabulary services.agent-box.webhook.watchPolicy's own default uses
# (opened/reopened, assignment, @mention, review request, a review verdict on our own PR,
# terminal CI failure), scoped to this box's login when it is known. A
# non-GitHub topic (a source this vocabulary cannot describe) gets nothing
# here and falls through to webhook.py's own refusal and its own message.
ci_failure_json='["failure","timed_out","action_required","startup_failure","stale","error"]'
default_subagent_when() {
  self="${LOCAL_WEBHOOK_SELF:-}"
  if [ -n "$self" ]; then
    "$JQ" -nc --arg self "$self" --argjson ci "$ci_failure_json" '
      {any: [
        {all: [{path:"action", "in":["opened","reopened"]}, {path:"sender.login", notIn:[$self]}]},
        {all: [{path:"action", "in":["assigned"]}, {path:"assignee.login", "in":[$self]},
               {path:"sender.login", notIn:[$self]}]},
        {all: [{path:"action", "in":["created","edited"]}, {path:"sender.login", notIn:[$self]},
               {path:"comment.body", contains:["@" + $self]}]},
        {all: [{path:"action", "in":["review_requested"]}, {path:"requested_reviewer.login", "in":[$self]},
               {path:"sender.login", notIn:[$self]}]},
        {all: [{path:"action", "in":["submitted"]},
               {path:"review.state", "in":["approved","changes_requested","commented"]},
               {path:"pull_request.user.login", "in":[$self]}, {path:"sender.login", notIn:[$self]}]},
        {path:"workflow_run.conclusion", "in":$ci}, {path:"workflow_job.conclusion", "in":$ci},
        {path:"check_run.conclusion", "in":$ci}, {path:"check_suite.conclusion", "in":$ci},
        {path:"deployment_status.state", "in":["error","failure"]}, {path:"state", "in":["error","failure"]}
      ]}'
  else
    # No known login: the sender-scoped clauses (assignment, mention, our own
    # review) cannot be written, so only the sender-agnostic ones apply —
    # narrower coverage than the box's own watchPolicy default, said out loud
    # below rather than silently.
    "$JQ" -nc --argjson ci "$ci_failure_json" '
      {any: [
        {path:"action", "in":["opened","reopened"]},
        {path:"workflow_run.conclusion", "in":$ci}, {path:"workflow_job.conclusion", "in":$ci},
        {path:"check_run.conclusion", "in":$ci}, {path:"check_suite.conclusion", "in":$ci},
        {path:"deployment_status.state", "in":["error","failure"]}, {path:"state", "in":["error","failure"]}
      ]}'
  fi
}

# Issue #1169: a standing watch created while the box's GitHub login was still
# unknown stores default_subagent_when's NARROW (no-login) rules, and nothing
# revisited them once the login resolved, so @mentions, assignments and review
# verdicts never spawned a session. Rewrites every dispatch entry whose rules
# are EXACTLY that no-login default to the full default for $LOCAL_WEBHOOK_SELF.
# An entry the caller wrote rules for never equals the default, so it is left
# alone. Called by agent-box-webhook-self whenever it knows the login.
upgrade_default_watches() {
  [ -n "${LOCAL_WEBHOOK_SELF:-}" ] || return 0
  f="$STATE_DIR/filter.dispatch.json"
  [ -s "$f" ] || return 0
  old="$(LOCAL_WEBHOOK_SELF='' default_subagent_when)" || return 0
  new="$(default_subagent_when)" || return 0
  # webhook.py serializes every dispatch writer with an flock on the sibling
  # ".lock"; hold the same lock from the read through the replacement, or a
  # subscribe landing in between is silently overwritten. Without flock, skip:
  # the next call retries, and a lost subscription cannot be restored.
  command -v flock >/dev/null 2>&1 || return 0
  (
    exec 9>"$f.lock" || exit 0
    flock -x 9 || exit 0
    tmp="$f.upgrade.$$"
    if "$JQ" --argjson old "$old" --argjson new "$new" '
          def canon: walk(if type == "object" then to_entries | sort_by(.key) | from_entries else . end);
          . as $doc | ($old | canon) as $o
          | [($doc.topics // [])[] | select(type == "object" and (.name // "") == ""
              and ((.include // .when) | . != null and canon == $o))] | length as $n
          | if $n == 0 then empty else
              $doc | .topics |= map(if type == "object" and (.name // "") == ""
                  and ((.include // .when) | . != null and canon == $o)
                then del(.when) | .include = $new else . end) end
        ' "$f" > "$tmp" 2>/dev/null && [ -s "$tmp" ]; then
      mv -f "$tmp" "$f" && echo "agent-box-webhook: upgraded standing watch(es) from the no-login default to the full default for $LOCAL_WEBHOOK_SELF (issue #1169)" >&2
    fi
    rm -f "$tmp" 2>/dev/null || true
  )
}

# The other half of a claim (issue #706): WHICH of the claimed object's events
# this session actually needs. A claim answers "which object is mine"; on its
# own it says nothing about relevance, and webhook.py hands a session every
# event its `include` matches — so a scope-only claim subscribes you to the
# whole lifecycle. `--claim branch:master --ttl 4` queued 37 submissions into
# one Codex session in under two minutes (21 check_run, 15 workflow, 1 push),
# and an earlier one reached that harness's 100-submission ceiling outright.
#
# So `--events` names the second dimension and the two are ANDed. The values
# are deliberately few: a policy nobody can predict the meaning of is worse
# than writing the predicate out.
#
#   ci-summary    one event per workflow that has FINISHED, whatever the
#                 outcome, so green is NOT silent — plus every failing job,
#                 so a red job does not wait for its workflow. Per-job and
#                 per-check SUCCESS is left out: a repo with twenty jobs sends
#                 twenty "passed" events per commit, none of which asks for
#                 anything (53 of 98 events in one session's transcript).
#   terminal-ci   every run, job and check that has FINISHED, whatever the
#                 outcome — the six shapes CI reports through. Excludes
#                 queued, in_progress and check-created. Use it only when the
#                 per-job outcome is itself the point.
#   actionable    something is asking you to do something: terminal CI
#                 FAILURE (a green run asks for nothing), a review verdict, a
#                 comment, an assignment, the object closing or reopening,
#                 or a PR entering merge conflict.
#
# Every conclusion GitHub can report on a finished run. Wider than
# ci_failure_json on purpose: "did my build pass" is the other half of what a
# session waits for, and `notIn: [null]` cannot express "has finished" — an
# ABSENT path passes notIn, so it would match every event in the repo.
ci_terminal_json='["success","failure","cancelled","timed_out","action_required","neutral","skipped","stale","startup_failure"]'
events_predicate() {
  # events_predicate POLICY — the event-relevance predicate, as JSON.
  case "$1" in
    (ci-summary)
      # A workflow_run is the one shape that means "everything in this
      # workflow is done", so it carries the green result. Job-level shapes
      # contribute failures only. Commit statuses and deployments have no
      # workflow to summarise them, so their finished states stay as they are.
      "$JQ" -nc --argjson t "$ci_terminal_json" --argjson ci "$ci_failure_json" '
        {any: [
          {path:"workflow_run.conclusion", "in":$t},
          {path:"workflow_job.conclusion", "in":$ci},
          {path:"check_run.conclusion", "in":$ci}, {path:"check_suite.conclusion", "in":$ci},
          {path:"deployment_status.state", "in":["success","error","failure","inactive"]},
          {path:"state", "in":["success","error","failure"]}
        ]}' ;;
    (terminal-ci)
      "$JQ" -nc --argjson t "$ci_terminal_json" '
        {any: [
          {path:"workflow_run.conclusion", "in":$t}, {path:"workflow_job.conclusion", "in":$t},
          {path:"check_run.conclusion", "in":$t}, {path:"check_suite.conclusion", "in":$t},
          {path:"deployment_status.state", "in":["success","error","failure","inactive"]},
          {path:"state", "in":["success","error","failure"]}
        ]}' ;;
    (actionable)
      # `action` alone cannot carry these clauses: a check_run reports
      # action "created" too, and that is precisely the noise being
      # excluded. So the comment and review clauses name a path only that
      # event shape has. `contains` is the presence test the language
      # offers — an absent path fails it, where an absent path PASSES
      # notIn — and every comment URL holds "http".
      "$JQ" -nc --argjson ci "$ci_failure_json" '
        {any: [
          {path:"workflow_run.conclusion", "in":$ci}, {path:"workflow_job.conclusion", "in":$ci},
          {path:"check_run.conclusion", "in":$ci}, {path:"check_suite.conclusion", "in":$ci},
          {path:"deployment_status.state", "in":["error","failure"]},
          {path:"state", "in":["error","failure"]},
          {path:"pull_request.mergeable_state", "in":["dirty"]},
          {path:"action", "in":["closed","assigned","review_requested"]},
          {all: [{path:"action", "in":["submitted","dismissed"]},
                 {path:"review.state", "in":["approved","changes_requested","commented","dismissed"]}]},
          {all: [{path:"action", "in":["created"]},
                 {path:"comment.html_url", contains:["http"]}]}
        ]}' ;;
    (*)
      echo "agent-box-webhook: --events '$1' is not a policy — use" \
           "ci-summary, terminal-ci or actionable, write --include yourself, or say" \
           "--all-events to keep the whole lifecycle" >&2
      return 1 ;;
  esac
}

# The floor under every relevance policy (issue #706).
#
# webhook.py reads one `include` to answer two questions: what to deliver to
# this session, and — through filter_claims() — whether a standing watch
# should spawn a SECOND session onto this work. Narrowing delivery therefore
# narrows ownership, so a policy that dropped a review would also stop
# claiming it, and a reviewer's comment would start a sibling on the PR you
# are holding. That is #417's collision reached from the other side.
#
# So whatever policy is asked for, an event a watch could spawn on stays
# claimed and is delivered. That is `actionable` plus the two verbs it
# leaves out, each because a watch spawns on it where a session that already
# owns the object needs no prompting:
#
#   opened/reopened   spawn-worthy for a watch; you opened it yourself.
#   an EDITED comment the governed watchPolicy spawns on `created` OR
#                     `edited` with a mention (see agent-box.nix.in), and
#                     `actionable` deliberately keeps only `created` — so
#                     without this clause an edited @mention on your own PR
#                     would be unclaimed and start a sibling. That is the
#                     exact shape of the #417 collision, and a scope-only
#                     claim used to cover it.
#
# Deliberately NOT default_subagent_when(): that one narrows its assignment,
# mention and review clauses to LOCAL_WEBHOOK_SELF, and on a box whose login
# is unknown they vanish entirely — which would silently drop the floor to
# CI outcomes and re-open the collision on exactly the boxes least able to
# notice. A floor has to be at least as wide as any watch policy it stands
# under, so it is written sender-agnostically.
watch_spawn_floor() {
  "$JQ" -nc --argjson a "$(events_predicate actionable)" \
    '{any: ($a.any + [{path:"action", "in":["opened","reopened"]},
                      {all: [{path:"action", "in":["edited"]},
                             {path:"comment.html_url", contains:["http"]}]}])}'
}

# The repository DEFAULT branch is not a claimable object (issue #706).
#
# A claim is a statement about a BOUNDED unit of work, and a shared default
# branch is the opposite of one: it moves, everybody merges onto it, and a
# claim on it matches every future commit and every workflow/check lifecycle
# event reported against them for the whole TTL. Object scope is not an event
# policy, but a moving shared ref is not even object scope.
#
# Dispatched sessions already work this way — webhook-spawn.sh keys a spawned
# session's CI claim to the triggering COMMIT and never to a shared ref
# (issues #510, #511). `--claim sha:` is that same primitive, made available
# to a session that asks for it rather than only to one that was spawned.
#
# Resolved from the repository rather than guessed at, because a repository's
# default branch is whatever it says it is: refusing only "main" and "master"
# would wave `--claim branch:trunk` through on a repo whose default is trunk.
# Those two names stay a BACKSTOP for the box that cannot ask — offline, no
# gh, no token — where guessing permissively is the expensive direction.
DEFAULT_BRANCH_CACHE="$STATE_DIR/default-branch.json"
DEFAULT_BRANCH_TTL_S=86400
DEFAULT_BRANCH_FALLBACK='main master'
# Set by the subscribe scan loop before the claims are turned into rules: the
# topic is what says WHICH repository a branch claim is a claim against.
claim_topic=""

repo_default_branch() {
  # repo_default_branch OWNER/REPO — print its default branch, or nothing.
  _db_key=$1
  case "$_db_key" in
    (*[!A-Za-z0-9._/-]*) return 1 ;;          # a wildcard names no repository
  esac
  case "$_db_key" in
    (*/*/*|/*|*/) return 1 ;;
    (*/*) ;;
    (*) return 1 ;;
  esac
  _db_now=$(date +%s 2>/dev/null) || _db_now=0
  case "$_db_now" in (''|*[!0-9]*) _db_now=0 ;; esac
  if [ -s "$DEFAULT_BRANCH_CACHE" ]; then
    _db_hit=$("$JQ" -r --arg k "$_db_key" --argjson now "$_db_now" \
      --argjson ttl "$DEFAULT_BRANCH_TTL_S" \
      '(.[$k] // empty) | select((.at // 0) + $ttl > $now) | .branch // empty' \
      "$DEFAULT_BRANCH_CACHE" 2>/dev/null) || _db_hit=""
    if [ -n "$_db_hit" ]; then printf '%s\n' "$_db_hit"; return 0; fi
  fi
  command -v gh >/dev/null 2>&1 || return 1
  # gh, not curl: it resolves the token the same way every other tool on this
  # box does, so the answer describes the repository this agent actually sees.
  _db_branch=$(timeout 8 gh api "repos/$_db_key" --jq .default_branch 2>/dev/null \
    | tr -d '\r' | head -1) || _db_branch=""
  case "$_db_branch" in ('' | *[!A-Za-z0-9._/-]*) return 1 ;; esac
  # Cached because the answer is stable for months and this runs on an
  # interactive path; a stale entry can only be wrong in the direction of
  # refusing a branch that USED to be the default, which is recoverable.
  mkdir -p "$STATE_DIR" 2>/dev/null || true
  _db_old=$("$JQ" -c 'if type == "object" then . else {} end' \
    "$DEFAULT_BRANCH_CACHE" 2>/dev/null) || _db_old='{}'
  case "$_db_old" in ('') _db_old='{}' ;; esac
  _db_tmp="$DEFAULT_BRANCH_CACHE.$$"
  if "$JQ" -nc --argjson old "$_db_old" --arg k "$_db_key" --arg b "$_db_branch" \
       --argjson now "$_db_now" '$old + {($k): {branch: $b, at: $now}}' \
       > "$_db_tmp" 2>/dev/null; then
    mv -f "$_db_tmp" "$DEFAULT_BRANCH_CACHE" 2>/dev/null || rm -f "$_db_tmp"
  else
    rm -f "$_db_tmp" 2>/dev/null || true
  fi
  printf '%s\n' "$_db_branch"
}

reject_default_branch() {
  # reject_default_branch NAME — 1, with a diagnosis, when NAME is the topic
  # repository's default branch. 0 for a topic branch, and for a topic that
  # names no repository to ask about.
  _rd_branch=$1
  case "$claim_topic" in
    (github:*) _rd_repo=${claim_topic#github:} ;;
    (*:*)      return 0 ;;    # another source: no GitHub default branch here
    (*/*)      _rd_repo=$claim_topic ;;
    (*)        return 0 ;;
  esac
  _rd_default=$(repo_default_branch "$_rd_repo") || _rd_default=""
  if [ -n "$_rd_default" ]; then
    [ "$_rd_branch" = "$_rd_default" ] || return 0
    _rd_why="the default branch of $_rd_repo"
  else
    _rd_hit=0
    for _rd_n in $DEFAULT_BRANCH_FALLBACK; do
      if [ "$_rd_branch" = "$_rd_n" ]; then _rd_hit=1; fi
    done
    [ "$_rd_hit" = 1 ] || return 0
    _rd_why="a default branch name (could not ask $_rd_repo which branch is its own)"
  fi
  echo "agent-box-webhook: --claim branch:$_rd_branch is $_rd_why, which is not" \
       "a bounded unit of work — it moves, everyone merges onto it, and the" \
       "claim would match every later commit and every workflow/check" \
       "lifecycle event on it for the whole TTL (issue #706). Claim what is" \
       "actually yours: --claim <PR number>, --claim branch:<topic branch>," \
       "or --claim sha:<40-character commit> for one run's CI. To WATCH the" \
       "default branch without owning it, subscribe with --events ci-summary" \
       "(or terminal-ci) and no claim." >&2
  return 1
}

# --claim SPEC (issue #420): the ergonomic way to say "I have picked this up".
#
# A claim is what stops a standing watch spawning a second session on top of
# you, and it only works for the paths it actually names. Hand-written, that
# is six clauses of JSON per claim — and an incomplete one fails SILENTLY:
# nothing warns you, a sibling just turns up. On PR #417 exactly that
# happened, because the documented example scoped workflow_run and a
# check_run failure went unclaimed.
#
# So the vocabulary lives here instead of in every agent's head:
#
#   --claim 42                 the issue OR pull request numbered 42
#   --claim pr:42              just the pull request
#   --claim issue:42           just the issue
#   --claim branch:fix/42      everything CI reports against that branch
#   --claim sha:<40 hex>       everything CI reports against that ONE commit
#
# Repeatable, and the clauses OR together - `--claim 42 --claim
# branch:fix/42-thing` is the normal shape for picking up a PR.
claim_clauses() {
  # claim_clauses SPEC — the JSON clauses for one spec, as a JSON array.
  _cl_spec=$1
  case "$_cl_spec" in
    (pr:*)     _cl_kind=pr;     _cl_val=${_cl_spec#pr:} ;;
    (issue:*)  _cl_kind=issue;  _cl_val=${_cl_spec#issue:} ;;
    (branch:*) _cl_kind=branch; _cl_val=${_cl_spec#branch:} ;;
    # Two spellings of one thing. `sha:` is what webhook-spawn.sh's seeded
    # claim and local-webhook's spawn meta both call it; `commit:` is what a
    # person reaches for. Neither is worth making somebody look up.
    (sha:*)    _cl_kind=sha;    _cl_val=${_cl_spec#sha:} ;;
    (commit:*) _cl_kind=sha;    _cl_val=${_cl_spec#commit:} ;;
    (*)        _cl_kind=number; _cl_val=$_cl_spec ;;
  esac
  if [ -z "$_cl_val" ]; then
    echo "agent-box-webhook: --claim $_cl_spec has an empty value" >&2
    return 1
  fi
  case "$_cl_kind" in
    (pr|issue|number)
      case "$_cl_val" in
        (*[!0-9]*)
          echo "agent-box-webhook: --claim $_cl_spec is not a number;" \
               "use branch:NAME to claim a branch" >&2
          return 1 ;;
      esac ;;
    (sha)
      case "$_cl_val" in
        (*[!0-9a-fA-F]*)
          echo "agent-box-webhook: --claim $_cl_spec is not a commit sha" >&2
          return 1 ;;
      esac
      # Full sha only. A claim compares the payload's value EXACTLY (the
      # predicate language has `in`, not a prefix test), and GitHub always
      # sends 40 characters — so an abbreviated sha would look claimed and
      # match nothing, which is the one failure mode this vocabulary exists
      # to prevent.
      if [ "${#_cl_val}" -ne 40 ]; then
        echo "agent-box-webhook: --claim $_cl_spec is ${#_cl_val} characters;" \
             "a claim matches the payload's sha exactly, so an abbreviated one" \
             "would match nothing — pass the full 40 (git rev-parse REF)" >&2
        return 1
      fi
      # GitHub sends lowercase hex; an uppercase claim would never match.
      _cl_val=$(printf '%s' "$_cl_val" | tr 'A-F' 'a-f') ;;
  esac
  case "$_cl_kind" in
    (pr)     "$JQ" -nc --argjson n "$_cl_val" \
               '[{path:"pull_request.number", "in":[$n]}]' ;;
    (issue)  "$JQ" -nc --argjson n "$_cl_val" \
               '[{path:"issue.number", "in":[$n]}]' ;;
    # A bare number claims both, because an agent picking up "42" does not
    # always know whether the events it will see call it an issue or a PR —
    # GitHub itself uses both for the same object (a PR comment arrives as
    # issue_comment with issue.number). This is why the documented example
    # uses a bare number for a PR: `pr:42` alone leaves its discussion
    # comments unclaimed, which is the #417 collision exactly.
    (number) "$JQ" -nc --argjson n "$_cl_val" \
               '[{path:"pull_request.number", "in":[$n]},
                 {path:"issue.number", "in":[$n]}]' ;;
    # A watch treats terminal failure as spawn-worthy under SIX event
    # shapes; this claims five of them by branch. workflow_run alone is
    # what the old documented example covered, so a red check_run,
    # check_suite or workflow_job on your own branch each spawned a
    # sibling. deployment_status carries its branch as deployment.ref.
    # `ref` catches the push itself, and pull_request.head.ref a PR event
    # whose number you did not claim.
    #
    # The sixth, a bare commit status, is NOT claimable and cannot be made
    # so here: it carries no scalar branch, only a `branches` ARRAY, and
    # the predicate language indexes a list by number only (webhook.py
    # get_path — an all-digits segment, no wildcard). `branches.0.name`
    # would be a guess at an order the payload does not promise, which is
    # worse than an honest gap: it would look claimed and match nothing.
    #
    # A commit, unlike a branch, is claimable on ALL SIX shapes: every one of
    # them carries the sha as a scalar, including the bare commit status,
    # whose only branch field is the unindexable `branches` array. It is also
    # the only claim that cannot widen under you — a sha is immutable, where
    # a branch claim covers whatever is pushed to it next. Same six paths
    # webhook-spawn.sh seeds into a dispatched session (issues #510, #511),
    # so both halves of the mechanism spell a commit the same way.
    (sha)    "$JQ" -nc --arg s "$_cl_val" \
               '[{path:"workflow_run.head_sha", "in":[$s]},
                 {path:"workflow_job.head_sha", "in":[$s]},
                 {path:"check_run.head_sha", "in":[$s]},
                 {path:"check_suite.head_sha", "in":[$s]},
                 {path:"deployment.sha", "in":[$s]},
                 {path:"sha", "in":[$s]}]' ;;
    (branch) reject_default_branch "$_cl_val" || return 1
             "$JQ" -nc --arg b "$_cl_val" \
               '[{path:"workflow_run.head_branch", "in":[$b]},
                 {path:"workflow_job.head_branch", "in":[$b]},
                 {path:"check_run.check_suite.head_branch", "in":[$b]},
                 {path:"check_suite.head_branch", "in":[$b]},
                 {path:"deployment.ref", "in":[$b]},
                 {path:"pull_request.head.ref", "in":[$b]},
                 {path:"ref", "in":["refs/heads/" + $b]}]' ;;
  esac
}

# A caller's own --ignore-sender or --exclude REPLACES the rule that drops
# this box's own echoes: the spawn-seeded ["@self"] mute, or the default
# self-echo exclude of a new GitHub session subscription. That is often what
# the caller wants, so this is a hint, not a refusal: it says whether "@self"
# is still muted, and the caller re-runs or keeps it. Shared GitHub accounts
# are why the ack adapter cannot decide this by itself: another box's comment
# under the same login can be real work.
self_echo_hint() {
  [ "${ignore_given:-0}" = 1 ] || [ "${exclude_given:-0}" = 1 ] || return 0
  self="${LOCAL_WEBHOOK_SELF:-}"
  if [ -z "$self" ]; then
    echo "agent-box-webhook: this box's GitHub login is unknown" \
         "(LOCAL_WEBHOOK_SELF is unset), so \"@self\" mutes nobody and" \
         "this box's own comments and pushes arrive as events" >&2
    return 0
  fi
  self_lc="$(printf '%s' "$self" | tr '[:upper:]' '[:lower:]')"
  muted=0
  if [ "$ignore_given" = 1 ]; then
    # No pathname expansion: `bot*` is a literal sender to webhook.py, and
    # must not turn into a matching file name here.
    old_ifs=$IFS; IFS=,; case $- in (*f*) old_f=1 ;; (*) old_f=0; set -f ;; esac
    for ign in $ignore_list; do
      ign="$(printf '%s' "$ign" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')"
      case "$ign" in ("@self"|"$self_lc") muted=1 ;; esac
    done
    IFS=$old_ifs; [ "$old_f" = 1 ] || set +f
    if [ "$muted" = 1 ]; then
      echo "agent-box-webhook: --ignore-sender includes @self ($self): this" \
           "box's own events on $topic are muted, its CI results too" >&2
    else
      echo "agent-box-webhook: --ignore-sender replaces the sender mute, and" \
           "@self ($self) is not in it. Add --ignore-sender @self to mute" \
           "this box's own events, or keep it as-is to receive them" >&2
    fi
  fi
  # Only a session subscription gets the default self-echo exclude; a
  # standing watch has none to replace. The predicate is not judged here: an
  # exclude can drop self-sent events without naming the login (for example
  # every "created" action), and naming the login does not make a sender
  # clause. So say what was removed, and promise nothing about delivery.
  if [ "$exclude_given" = 1 ] && [ "$muted" = 0 ] && [ "$deliver_to" = session ]; then
    echo "agent-box-webhook: --exclude replaces the default exclude, which" \
         "dropped this box's own comments, pushes and reviews ($self)." \
         "That default no longer drops them; your own rules decide. To keep" \
         "them out, add --ignore-sender @self (it mutes this box's CI results" \
         "too) or a sender clause in --exclude" >&2
  fi
}

claim_coverage_hints() {
  # Inspect the generated scope, so paired narrow claims count just like a
  # bare number. Hints neither resolve associations nor change ownership.
  case "$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')" in
    (github:*) ;;
    (*:*) return 0 ;;
    (*/*) ;;
    (*) return 0 ;;
  esac
  printf '%s' "$2" | "$JQ" -r '
    .any as $scope
    | [$scope[] | select(.path == "pull_request.number") | .in[]] | unique as $prs
    | [$scope[] | select(.path == "issue.number") | .in[]] | unique as $issues
    | ($prs + $issues | length > 0) as $numbered
    | ($scope | any(.path == "workflow_run.head_branch")) as $branch
    | ($scope | any(.path == "workflow_run.head_sha")) as $commit
    | (($prs - $issues)[] as $n
       | "agent-box-webhook: claim hint: --claim pr:\($n) misses PR discussion comments sent as issue.number; use --claim \($n) to cover those too."),
      (if $branch and ($numbered | not) then
         "agent-box-webhook: claim hint: a branch claim does not cover PR discussion comments or linked issue comments; add --claim <PR number> and --claim <issue number> for the items you own."
       elif $numbered and (($branch or $commit) | not) then
         "agent-box-webhook: claim hint: numbered claims do not cover branch CI; if this is PR work, add --claim branch:<topic branch> or --claim sha:<full commit> for one commit."
       else empty end),
      (if $branch and ($commit | not) then
         "agent-box-webhook: claim hint: branch claims miss commit-status events; add --claim sha:<full current commit> to cover all CI event shapes for that commit."
       else empty end),
      (if $numbered then
         "agent-box-webhook: claim hint: linked issues or PRs with different numbers need their own --claim; associations are not followed automatically."
       else empty end)
  ' >&2
}

# The delegate lowercases and strips --deliver-to; every check here has to see
# the same value, or "SESSION" would skip the peer checks "session" gets.
normalize_delivery() {
  printf '%s' "$1" | tr '[:upper:]' '[:lower:]' | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//'
}

cmd="${1:-}"; shift || true
case "$cmd" in
  subscribe)
    deliver_to=session
    codex_thread_arg=""; no_codex_peer=0
    ensure_state
    if [ "${1:-}" != "-h" ] && [ "${1:-}" != "--help" ]; then
      have_when=0; have_drop=0; topic=""; want=""
      have_include=0; have_exclude=0; claims=""; profile=""; have_profile=0
      # Issue #706: the event-relevance dimension, and the two arguments that
      # have to be CAPTURED rather than forwarded because this script now
      # rewrites them — the caller's own predicate (ANDed with the claim
      # instead of refused alongside it) and the note (which carries the
      # merge boundary to a session that has forgotten how it subscribed).
      events_policy=""; have_events=0; all_events=0
      # Set by every path below that appends an --include of its own. A
      # generated include is a rule like any other, and webhook.py prefers
      # `include` over `when` — so appending the subagent default --when on
      # top of one produced a watch whose printed policy ("defaulting to the
      # box's own GitHub triage rules") was silently dead.
      emitted_include=0
      user_include=""; user_include_flag=""
      note=""; have_note=0
      # Captured AND forwarded, so the end of this command can say whether the
      # caller's own mute or exclude still drops this box's echoes ("@self").
      ignore_given=0; ignore_list=""; exclude_given=0
      # Filter --claim out of the argument list as we scan it: webhook.py has
      # never heard of that flag, so it is translated to --include below and
      # must not survive into the exec. Rotate idiom — take from the front,
      # append the keepers to the back, exactly $# times — so this stays
      # POSIX and never mangles an argument containing whitespace.
      argc=$#
      while [ "$argc" -gt 0 ]; do
        a=$1; shift; argc=$((argc - 1))
        if [ -n "$want" ]; then
          case "$want" in
            (deliver-to) deliver_to="$(normalize_delivery "$a")" ;;
            (cthread) codex_thread_arg="$(printf '%s' "$a" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')" ;;
            (claim)
              # Reject the empty value HERE. claim_clauses has its own
              # guard, but it is unreachable for this: an empty spec
              # vanishes in the unquoted word-split below, so the loop
              # never calls it and the CLI would emit {"any":[]} — a rule
              # matching NOTHING — and exit 0. That is the worst failure
              # this flag can have: you believe you are claimed and
              # subscribed, and no event ever arrives.
              if [ -z "$a" ]; then
                echo "agent-box-webhook: --claim needs a value" >&2
                exit 2
              fi
              claims="$claims $a"; want=""; continue ;;
            (profile) profile="$a"; have_profile=1; want=""; continue ;;
            (events) events_policy="$a"; have_events=1; want=""; continue ;;
            (uinclude) user_include="$a"; want=""; continue ;;
            (note) note="$a"; have_note=1; want=""; continue ;;
            (ignore) ignore_list="$ignore_list,$a" ;;
          esac
          want=""
          set -- "$@" "$a"; continue
        fi
        case "$a" in
          --deliver-to) want=deliver-to ;;
          --codex-thread) want=cthread ;;
          # webhook.py reads only the two-word form and refuses this one after
          # the peer would already have been retargeted: say so up front.
          --codex-thread=*)
            echo "agent-box-webhook: use --codex-thread VALUE (separate words)" >&2
            exit 2 ;;
          --no-codex-peer) no_codex_peer=1 ;;
          --name) want=name ;;
          --deliver-to=*) deliver_to="$(normalize_delivery "${a#--deliver-to=}")" ;;
          # --drop is the old name of --exclude. Its value is consumed here
          # (so it is never read as the topic) and forwarded unchanged.
          --drop|--exclude)
            case "$a" in (--drop) have_drop=1 ;; (*) have_exclude=1 ;; esac
            exclude_given=1; want=exclude ;;
          --drop=*|--exclude=*)
            case "$a" in (--drop=*) have_drop=1 ;; (*) have_exclude=1 ;; esac
            exclude_given=1 ;;
          --ignore-sender|--ignore-senders)
            ignore_given=1; want=ignore ;;
          --ignore-sender=*|--ignore-senders=*)
            ignore_given=1; ignore_list="$ignore_list,${a#*=}" ;;
          # --include and its old name --when are captured, not forwarded:
          # with a claim they are ANDed into one rule below, and without one
          # they are re-emitted unchanged under the spelling the caller used.
          --include|--when)
            case "$a" in (--when) have_when=1 ;; (*) have_include=1 ;; esac
            user_include_flag="$a"; want=uinclude; continue ;;
          --include=*|--when=*)
            case "$a" in
              (--when=*) have_when=1; user_include_flag=--when
                         user_include="${a#--when=}" ;;
              (*)        have_include=1; user_include_flag=--include
                         user_include="${a#--include=}" ;;
            esac
            continue ;;
          # The relevance dimension. Both are consumed here: webhook.py has
          # never heard of either, and --all-events is a statement to THIS
          # script that the whole lifecycle really is wanted.
          --events) want=events; continue ;;
          --events=*) events_policy="${a#--events=}"; have_events=1; continue ;;
          --all-events) all_events=1; continue ;;
          --note) want=note; continue ;;
          --note=*) note="${a#--note=}"; have_note=1; continue ;;
          --claim) want=claim; continue ;;
          --claim=*)
            if [ -z "${a#--claim=}" ]; then
              echo "agent-box-webhook: --claim= needs a value" >&2
              exit 2
            fi
            claims="$claims ${a#--claim=}"; continue ;;
          # Filtered out like --claim, and for the same reason: webhook.py
          # spells this --spawn-config profile=NAME, and the agent-box word for
          # the thing is "profile" (issue #321). Empty is legal — it clears the
          # profile on a re-subscribe — so, unlike --claim, only the missing
          # VALUE is an error.
          --profile) want=profile; continue ;;
          --profile=*) profile="${a#--profile=}"; have_profile=1; continue ;;
          --*) ;;
          *) [ -n "$topic" ] || topic="$a" ;;
        esac
        set -- "$@" "$a"
      done
      if [ -n "$want" ]; then
        # `uinclude` is this script's internal name for the captured
        # --include/--when slot; the caller typed one of those and must be
        # told about the flag that exists.
        case "$want" in
          (uinclude) echo "agent-box-webhook: $user_include_flag needs a value" >&2 ;;
          (*)        echo "agent-box-webhook: --$want needs a value" >&2 ;;
        esac
        exit 2
      fi
      if [ "$have_profile" = 1 ]; then
        # A session subscription spawns nothing, so a profile on one would be a
        # setting no code path reads. webhook.py refuses it too; saying it here
        # names the flag the caller actually typed.
        if [ "$deliver_to" != subagent ]; then
          echo "agent-box-webhook: --profile only applies to a standing watch —" \
               "it names the worker a spawned session starts on, and a session" \
               "subscription spawns nothing; add --deliver-to subagent" >&2
          exit 2
        fi
        case "$profile" in
          ("") set -- "$@" --no-spawn-config ;;
          (*[!A-Za-z0-9_-]*)
            echo "agent-box-webhook: --profile '$profile' is not a valid profile" \
                 "name (A-Za-z0-9_-)" >&2
            exit 2 ;;
          (*)
            # A warning, never a refusal: profiles are runtime data, and
            # subscribing a watch before creating its profile is a legitimate
            # order to do things in. The spawn falls back to the box default
            # and says so if the profile is still missing when an event lands.
            if [ ! -r "$HOME/.config/agent-box/profiles/$profile.env" ]; then
              echo "agent-box-webhook: no profile '$profile' on this box yet" \
                   "(agent-box-profile ls) — subscribing anyway; a match starts" \
                   "the box default until you create it" >&2
            fi
            set -- "$@" --spawn-config "profile=$profile" ;;
        esac
      fi
      # A Claude Remote Control DAEMON runs each app conversation as a
      # `claude --print --sdk-url` child with no --channels, so its plugin peer
      # starts and owns the socket but every delivery goes nowhere. Worse, a
      # claim from it still brakes the standing watch, so a review on the PR
      # spawns nobody and reaches nobody (PR #1051's CodeRabbit review). The
      # guide already says a daemon is no webhook target; refuse here rather
      # than write a subscription that silently swallows its events.
      # A daemon started by a supervisor that knows the inbox path carries
      # LOCAL_WEBHOOK_CLAUDE_DELIVERY=send, and then the plugin delivers
      # through Claude's cross-session inbox (local-channels#149). Only a
      # daemon without it (started before that release) is refused.
      if [ "$deliver_to" = session ] && [ "${LOCAL_WEBHOOK_CLAUDE_DELIVERY:-}" != send ] \
          && claude_rc_daemon_conversation; then
        echo "agent-box-webhook: this is a conversation of the Claude Remote" \
             "Control daemon '${LOCAL_WEBHOOK_SESSION#"$(id -un)"-}', which has no" \
             "channel to deliver session events into: they would be dropped," \
             "and a --claim would also stop the standing watch from spawning" \
             "anyone for them. Restart the daemon after a box update (agent-box-session" \
             "restart NAME) so it delivers through the Claude inbox, use a standing" \
             "watch (--deliver-to subagent), or work in an interactive session" >&2
        exit 2
      fi
      # A scope derived only from the caller's ID can name a different filter
      # than its live MCP peer. Refuse before writing an ownership rule.
      # An explicitly scoped key is reserved for router delivery, not claims.
      if [ "$deliver_to" = session ] && [ -n "${claims:-}" ] \
          && [ "${LOCAL_WEBHOOK_CLAUDE_DELIVERY:-}" = send ] \
          && [ -z "$_claude_scope_verified" ]; then
        echo "agent-box-webhook: cannot verify this Claude conversation's live" \
             "webhook peer and inbox; refusing the claim before writing a filter." >&2
        exit 1
      fi
      # The relevance dimension, resolved once: a named policy or the
      # caller's own predicate, never both — they are two spellings of the
      # same thing and a precedence rule between them would be a coin toss.
      event_pred=""
      if [ "$have_events" = 1 ]; then
        if [ -n "$user_include_flag" ]; then
          echo "agent-box-webhook: --events and $user_include_flag both name" \
               "WHICH events you want; pass one. --events is the shorthand," \
               "$user_include_flag is for rules it cannot express" >&2
          exit 2
        fi
        if [ "$all_events" = 1 ]; then
          echo "agent-box-webhook: --events and --all-events contradict each" \
               "other; pass one" >&2
          exit 2
        fi
        event_pred="$(events_predicate "$events_policy")" || exit 2
      elif [ -n "$user_include_flag" ]; then
        if [ -z "$user_include" ]; then
          echo "agent-box-webhook: $user_include_flag needs a value" >&2
          exit 2
        fi
        if [ "$all_events" = 1 ]; then
          echo "agent-box-webhook: --all-events and $user_include_flag" \
               "contradict each other; pass one" >&2
          exit 2
        fi
        # Parsed HERE, not left to the jq that composes the AND below.
        # That jq's exit status cannot be seen through the `set -- "$@"` it
        # feeds, so a malformed body used to compose to an EMPTY --include
        # and exit 0 — the worst answer this whole file can give, since a
        # filter matching nothing reads as a successful subscription and
        # then delivers silence forever. webhook.py validates predicates
        # too; this is about never handing it an empty one in the first
        # place.
        # `type == "object"` and not a bare parse check: `null` and `false`
        # parse fine and are not predicates, and webhook.py's own way to
        # clear one is `{}` — which IS an object, so it still passes here
        # and reaches webhook.py to mean what it means there.
        if ! printf '%s' "$user_include" \
             | "$JQ" -e 'type == "object"' >/dev/null 2>&1; then
          echo "agent-box-webhook: $user_include_flag needs a JSON predicate" \
               "object ({\"any\": [...]} / {\"all\": [...]} over" \
               "{\"path\": ..., \"in\": [...]} leaves)" >&2
          exit 2
        fi
        event_pred="$user_include"
      fi
      claim_topic="$topic"
      if [ -n "$claims" ]; then
        all="[]"
        # Unquoted on purpose: claims is a space-separated list this script
        # built, and a spec cannot contain whitespace (a branch name cannot).
        for c in $claims; do
          one="$(claim_clauses "$c")" || exit 2
          all="$("$JQ" -nc --argjson a "$all" --argjson b "$one" '$a + $b')"
        done
        # Backstop, independent of how the list was built: an empty `any`
        # matches nothing at all, so emitting one would silently subscribe
        # this session to silence. If a future edit ever produces one,
        # fail loudly here instead.
        if [ "$("$JQ" -nc --argjson a "$all" '$a | length')" = 0 ]; then
          echo "agent-box-webhook: --claim produced no rules; refusing to" \
               "subscribe to a filter that matches nothing" >&2
          exit 2
        fi
        claim_any="$("$JQ" -nc --argjson any "$all" '{any:$any}')"
        if [ -n "$event_pred" ]; then
          # Scope AND relevance (issue #706) — but never below the floor.
          #
          # webhook.py reads this same `include` twice: once to decide what
          # reaches this session, and once, through filter_claims(), to
          # decide whether a standing watch should spawn a second session
          # onto this work. Narrowing delivery therefore narrows OWNERSHIP,
          # and a review on a PR claimed with --events terminal-ci would
          # stop being recognised as taken — the #417 collision, reached
          # from the other side.
          #
          # So the relevance predicate is ORed with watch_spawn_floor()
          # before it is ANDed with the claim. Queued, in_progress and
          # check-created noise is still excluded; anything that would
          # otherwise start a sibling on your own object still arrives,
          # which is the one delivery nobody would want dropped.
          #
          # Composed into a variable first: a command substitution inside
          # `set -- "$@" ...` hides its own exit status, so a jq that failed
          # would append an empty argument rather than stop.
          # The clause lists are flattened and de-duplicated rather than
          # nested: `--events actionable` is the recommended policy and the
          # floor is a strict superset of it, so a plain {any:[$e,$f]} would
          # store all nine clauses twice in a rule that `ls` prints and a
          # person reads. Order is preserved (no `unique`, which sorts) so
          # the policy's own clauses still come first.
          composed="$("$JQ" -nc \
            --argjson c "$claim_any" --argjson e "$event_pred" \
            --argjson f "$(watch_spawn_floor)" \
            '($e | if has("any") then .any else [.] end) + $f.any
             | reduce .[] as $x ([]; if index([$x]) then . else . + [$x] end)
             | {all: [$c, {any: .}]}')" || exit 2
          if [ -z "$composed" ]; then
            echo "agent-box-webhook: could not combine the claim with the" \
                 "delivery policy; refusing to subscribe to an empty filter" >&2
            exit 2
          fi
          set -- "$@" --include "$composed"
          emitted_include=1
        elif [ "$all_events" = 1 ] || [ "$deliver_to" != session ]; then
          # --all-events is the explicit opt-in to what a scope-only claim
          # used to mean. A standing watch keeps it without asking: its own
          # --when is already its entire spawn policy, and a claim there is
          # extra scoping on top rather than a delivery filter.
          set -- "$@" --include "$claim_any"
          emitted_include=1
        else
          echo "agent-box-webhook: --claim says WHICH object is yours, not" \
               "WHICH of its events you need, and a scope-only claim" \
               "subscribes this session to the object's whole lifecycle —" \
               "37 submissions in under two minutes, on the incident that" \
               "opened issue #706. Add one of:" \
               "--events actionable (comments, reviews, assignments," \
               "closes, terminal CI failure);" \
               "--events ci-summary (one event per finished workflow, green" \
               "included, plus failing jobs);" \
               "--events terminal-ci (every finished job, whatever the" \
               "outcome);" \
               "--include JSON (your own predicate, ANDed with the claim);" \
               "--all-events (say you really do want every lifecycle" \
               "event). Whichever you pick, events that could spawn a" \
               "standing watch onto your own object are still delivered." >&2
          exit 2
        fi
      elif [ "$have_events" = 1 ]; then
        # No claim: --events is still the sanctioned way to OBSERVE a repo
        # or a shared branch — a filtered observation subscription, which is
        # what watching the default branch has to be instead of claiming it.
        # (A caller's own --include needs no rewriting here and is re-emitted
        # under its own spelling below.)
        set -- "$@" --include "$event_pred"
        emitted_include=1
      elif [ "$all_events" = 1 ]; then
        echo "agent-box-webhook: --all-events only means something next to" \
             "--claim, where it opts back in to the whole lifecycle of the" \
             "claimed object; a subscription with neither is already" \
             "unfiltered" >&2
        exit 2
      fi
      # The merge boundary (issue #706), said where a resumed session will
      # still see it. A numbered claim covers the PR, its comments and its
      # reviews — and stops dead at the merge, because the work moves onto
      # the default branch and the default branch is not claimable. There is
      # no static predicate for the merge commit: its sha does not exist yet
      # when the subscription is written. So this is a handoff, not a
      # transition — local-channels#62 is the ask for the stateful version.
      merge_note=""
      for c in $claims; do
        case "$c" in
          (pr:*|[0-9]*) merge_note=1 ;;
        esac
      done
      if [ -n "$merge_note" ] && [ "$deliver_to" = session ]; then
        hint="post-merge CI is NOT covered: when it merges, re-subscribe with \
--claim sha:<merge commit>, never branch:<default>"
        if [ "$have_note" = 1 ]; then
          # An explicit --note "" is a request to CLEAR the note, and
          # writing one back would be disobeying it; the stderr line above
          # still says the same thing to whoever typed it.
          case "$note" in
            (""|*"post-merge CI is NOT covered"*) ;;
            (*) note="$note [$hint]" ;;
          esac
        elif [ -z "$(existing_note_for "$topic")" ]; then
          # No --note at all, and nothing stored for this topic either: the
          # boundary would survive only as a stderr line this session will
          # not have after its context is cleared, which is the reader the
          # note exists for. So write one.
          #
          # Guarded on the STORED note rather than written unconditionally:
          # omitting --note is how webhook.py is told to KEEP the existing
          # note on a renew, so always sending one would replace a note the
          # caller wrote with this bare sentence every time they re-subscribe.
          note="claim: $hint"; have_note=1
        fi
      fi
      if [ "$have_note" = 1 ]; then set -- "$@" --note "$note"; fi
      if [ -n "$user_include_flag" ] && [ -z "$claims" ]; then
        set -- "$@" "$user_include_flag" "$user_include"
      fi
      if [ "$deliver_to" = subagent ] && [ "$have_when" = 0 ] && [ "$have_drop" = 0 ] \
         && [ "$have_include" = 0 ] && [ "$have_exclude" = 0 ] \
         && [ "$emitted_include" = 0 ]; then
        # A bare "owner/repo" (no "source:" prefix at all) is the github
        # shorthand; anything with its OWN "source:" prefix — including a
        # non-github one whose key happens to contain a "/", e.g.
        # "gitlab:group/project" — must fall through to webhook.py's refusal
        # instead of getting GitHub-only vocabulary tacked onto it.
        is_github=0
        case "$topic" in
          (github:*) is_github=1 ;;
          (*:*) is_github=0 ;;
          (*/*) is_github=1 ;;
          (*) is_github=0 ;;
        esac
        if [ "$is_github" = 1 ]; then
          w="$(default_subagent_when)"
          set -- "$@" --when "$w"
          if [ -n "${LOCAL_WEBHOOK_SELF:-}" ]; then
            echo "agent-box-webhook: no --when/--drop given for a subagent watch on" \
                 "$topic — defaulting to the box's own GitHub triage rules, scoped to" \
                 "$LOCAL_WEBHOOK_SELF; pass --when/--drop yourself to replace them" >&2
          else
            echo "agent-box-webhook: no --when/--drop given for a subagent watch on" \
                 "$topic, and this box's GitHub login is unknown — defaulting to" \
                 "opened/reopened plus CI failures only (no assignment/mention/review" \
                 "clauses); pass --when/--drop yourself for the full default" >&2
          fi
        fi
      fi
    fi
    # The thread the delegate will deliver to: --codex-thread, then the same
    # environment order as webhook.py. --no-codex-peer starts no Codex peer.
    _codex_thread="${codex_thread_arg:-${LOCAL_WEBHOOK_CODEX_THREAD:-${CODEX_THREAD_ID:-${CODEX_SESSION_ID:-}}}}"
    _codex_thread="$(printf '%s' "$_codex_thread" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
    _codex_claim=0
    if [ "$cmd" = subscribe ] && [ "$deliver_to" = session ] && [ -n "${claims:-}" ] \
        && [ -n "$_codex_thread" ] && [ "$no_codex_peer" = 0 ]; then
      _codex_claim=1
    fi
    # A claim suppresses another worker only while a peer owns its key.
    # Codex normally starts its peer after writing the filter; its CLI warns
    # but exits zero if that startup fails. Check it first so a claim cannot
    # report success with no route at all.
    if [ "$_codex_claim" = 1 ]; then
      if ! WEBHOOK_CLAIM_THREAD="$_codex_thread" WEBHOOK_CLAIM_TOPIC="$topic" "$PY" - "$SCRIPT" <<'PYCODE'
import importlib.util
import os
import socket
import stat
import sys
import time

spec = importlib.util.spec_from_file_location('webhook_claim_preflight', sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
if not os.environ.get('LOCAL_WEBHOOK_SESSION'):
    print('agent-box-webhook: refusing claim: no session delivery key', file=sys.stderr)
    sys.exit(1)
thread = os.environ['WEBHOOK_CLAIM_THREAD']
topic = os.environ.get('WEBHOOK_CLAIM_TOPIC', '')
# Starting this peer retargets the shared one. A claim the delegate is going to
# refuse must not get that far, so reject the obviously malformed topic here.
# The delegate's own grammar: "source:key", "source:prefix/*" or the bare
# "owner/name" shorthand; a whole source ("github:*") is refused there.
if not (module.GH_SHORTHAND.match(topic) or (topic and not module.topic_invalid_reason(topic))):
    print('agent-box-webhook: refusing claim: invalid topic %r' % topic, file=sys.stderr)
    sys.exit(1)
previous = module.read_codex_peer(module.FILTER_KEY) or {}


def restore_previous():
    # Do not leave another task's delivery dead because this one could not
    # start. Skip it if somebody else retargeted the peer since.
    old = str(previous.get('thread') or '')
    current = module.read_codex_peer(module.FILTER_KEY) or {}
    if old and old.lower() != thread.lower() and str(current.get('thread') or '').lower() in ('', thread.lower()):
        try:
            module.ensure_codex_peer(old)
        except Exception:
            pass


result = module.ensure_codex_peer(thread)
if result.get('state') == 'failed':
    restore_previous()
    print('agent-box-webhook: refusing claim: codex peer unavailable: %s' % result.get('error'), file=sys.stderr)
    sys.exit(1)
path = os.path.join(module.INSTANCE_DIR, '%s.%s.sock' % (module.FILTER_KEY, result['pid']))
for _ in range(20):
    try:
        if stat.S_ISSOCK(os.stat(path).st_mode):
            fd = os.open(os.path.dirname(path), os.O_RDONLY)
            try:
                with socket.socket(socket.AF_UNIX) as conn:
                    conn.settimeout(1)
                    conn.connect('/proc/self/fd/%d/%s' % (fd, os.path.basename(path)))
            finally:
                os.close(fd)
            break
    except OSError:
        pass
    time.sleep(0.1)
else:
    restore_previous()
    print('agent-box-webhook: refusing claim: codex peer has no live socket', file=sys.stderr)
    sys.exit(1)
PYCODE
      then exit 1; fi
    fi
    if [ "$cmd" = subscribe ] && [ "$deliver_to" = session ] && [ -n "${claims:-}" ] \
        && [ "$_codex_claim" = 0 ] \
        && [ "${LOCAL_WEBHOOK_CLAUDE_DELIVERY:-}" != send ]; then
      if ! "$PY" - <<'PYCODE'
import glob
import os
import re
import socket
import stat
import sys
key = os.environ.get('LOCAL_WEBHOOK_SESSION', '')
state = os.environ['LOCAL_WEBHOOK_STATE_DIR']
if not re.fullmatch(r'[A-Za-z0-9._-]+', key):
    print('agent-box-webhook: refusing claim: no session delivery key', file=sys.stderr)
    sys.exit(1)
live = []
for path in glob.glob(os.path.join(glob.escape(state), 'instances', glob.escape(key) + '.*.sock')):
    match = re.fullmatch(re.escape(key) + r'\.([0-9]+)\.sock', os.path.basename(path))
    if not match:
        continue
    try:
        os.kill(int(match.group(1)), 0)
        if stat.S_ISSOCK(os.stat(path).st_mode):
            fd = os.open(os.path.dirname(path), os.O_RDONLY)
            try:
                with socket.socket(socket.AF_UNIX) as conn:
                    conn.settimeout(1)
                    conn.connect('/proc/self/fd/%d/%s' % (fd, os.path.basename(path)))
            finally:
                os.close(fd)
            live.append(path)
    except OSError:
        continue
if len(live) != 1:
    print('agent-box-webhook: refusing claim: expected one live session peer, found %d' % len(live),
          file=sys.stderr)
    sys.exit(1)
PYCODE
      then exit 1; fi
    fi
    if [ "$_codex_claim" = 1 ]; then
      _claim_out="$(mktemp "$STATE_DIR/.claim-out.XXXXXX")" || exit 1
      _claim_err="$(mktemp "$STATE_DIR/.claim-err.XXXXXX")" || { rm -f "$_claim_out"; exit 1; }
      _claim_status=0
      "$PY" "$SCRIPT" "$cmd" "$@" >"$_claim_out" 2>"$_claim_err" || _claim_status=$?
      if grep -Fq 'codex delivery is NOT wired' "$_claim_err"; then
        cat "$_claim_err" >&2
        echo "agent-box-webhook: claim was stored but its Codex peer failed;" \
             "delivery is unavailable. Retry or unsubscribe." >&2
        rm -f "$_claim_out" "$_claim_err"
        exit 1
      fi
      # The peer can exit between the preflight and the filter write, and
      # webhook.py then reports success. Look at the peer again before saying so.
      if [ "$_claim_status" -eq 0 ] && ! WEBHOOK_CLAIM_THREAD="$_codex_thread" "$PY" - "$SCRIPT" <<'PYCODE'
import importlib.util
import os
import socket
import stat
import sys
import time

spec = importlib.util.spec_from_file_location('webhook_claim_postcheck', sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
thread = os.environ['WEBHOOK_CLAIM_THREAD']
for _ in range(20):
    peer = module.codex_peer_status() or {}
    if peer.get('alive') is True and str(peer.get('thread') or '').lower() == thread.lower():
        path = os.path.join(module.INSTANCE_DIR, '%s.%s.sock' % (module.FILTER_KEY, peer.get('pid')))
        try:
            if stat.S_ISSOCK(os.stat(path).st_mode):
                fd = os.open(os.path.dirname(path), os.O_RDONLY)
                try:
                    with socket.socket(socket.AF_UNIX) as conn:
                        conn.settimeout(1)
                        conn.connect('/proc/self/fd/%d/%s' % (fd, os.path.basename(path)))
                finally:
                    os.close(fd)
                sys.exit(0)
        except OSError:
            pass
    time.sleep(0.1)
sys.exit(1)
PYCODE
      then
        cat "$_claim_err" >&2
        echo "agent-box-webhook: claim was stored but its Codex peer is not reachable;" \
             "delivery is unavailable. Retry or unsubscribe." >&2
        rm -f "$_claim_out" "$_claim_err"
        exit 1
      fi
      cat "$_claim_out"
      cat "$_claim_err" >&2
      rm -f "$_claim_out" "$_claim_err"
      [ "$_claim_status" -eq 0 ] || exit "$_claim_status"
    else
      "$PY" "$SCRIPT" "$cmd" "$@" || exit $?
    fi
    if [ "$deliver_to" = session ] && [ -n "${claims:-}" ]; then
      claim_coverage_hints "$topic" "$claim_any"
    fi
    # Said after the subscription exists, so it never describes one that was
    # refused. The boundary is real and invisible: a numbered claim ends at
    # the merge, and the obvious next move — claiming the branch the work
    # merged onto — is the one this CLI now refuses (issue #706).
    if [ -n "${merge_note:-}" ] && [ "$deliver_to" = session ]; then
      echo "agent-box-webhook: if this claim is for a PR, POST-MERGE CI IS NOT COVERED." \
           "The work moves onto the default branch, and a default" \
           "branch cannot be claimed. When it merges, re-subscribe with" \
           "--claim sha:<merge commit> (gh pr view N --json mergeCommit --jq" \
           ".mergeCommit.oid), never --claim branch:<default>." >&2
    fi
    self_echo_hint
    if [ "$deliver_to" = session ] && [ -n "${topic:-}" ]; then
      remember_codex_wake
    fi
    if [ "$cmd" = subscribe ] && [ "$deliver_to" = session ] && [ -n "${claims:-}" ]; then
      echo "agent-box-webhook: a claim records a subscription; delivery depends on" \
           "the peer, receiver and target remaining healthy and is not guaranteed." >&2
    fi
    ;;
  upgrade-default-watches)
    ensure_state_for_read
    upgrade_default_watches
    ;;
  unsubscribe)
    # webhook.py owns topic parsing, TTL/renew semantics and the filter
    # file — including the per-session LOCAL_WEBHOOK_SESSION scope, which
    # the supervisor already put in this session's environment.
    ensure_state
    "$PY" "$SCRIPT" "$cmd" "$@" || exit $?
    forget_codex_wake_if_idle
    ;;
  ls|subscriptions)
    # Same delegation, deliberately not exec'd: a listing of standing watches
    # is exactly where a wedged box has to say it is wedged (issue #170).
    # stdout stays byte-for-byte webhook.py's, so a caller parsing the listing
    # is unaffected; the line goes to stderr like every other warning here.
    ensure_state
    "$PY" "$SCRIPT" "$cmd" "$@"
    if [ "$(dispatch_topics)" -gt 0 ]; then
      cap="$(hook_capacity_snapshot)"
      w="$(hook_capacity_warning "$(hook_sessions "$cap")" "$(hook_max "$cap")")"
      [ -z "$w" ] || echo "agent-box-webhook: $w Run" \
        "'agent-box-webhook status' for the last refused batch." >&2
    fi
    ;;
  status)
    # Same status webhook.py prints (its own version is the pin, since this
    # wrapper runs the pinned script), plus the two facts only the box can
    # see: what a NEW session would load, and what the live ones DID load.
    ensure_state_for_read
    out="$("$PY" "$SCRIPT" status "$@")" || exit $?
    pinned="$(printf '%s' "$out" | "$JQ" -r '.version // ""')"
    installed="$(plugin_versions | tr '\n' ' ')"; installed="${installed% }"
    keyed=0; shared=0; legacy=0
    # Word-splitting is the point here — peer_kinds emits one bare word per
    # live peer and nothing else.
    for kind in $(peer_kinds); do
      case "$kind" in
        (keyed) keyed=$((keyed + 1)) ;;
        (shared) shared=$((shared + 1)) ;;
        (legacy) legacy=$((legacy + 1)) ;;
      esac
    done
    # Which side of the pin the cache sits on. Only "older" is a fault: claude
    # tracks the marketplace's default branch, so a cache AHEAD of the pin is
    # the normal state between pin bumps, and calling that an error every time
    # would train everyone to ignore the line that matters.
    # The OLDEST installed copy decides: a project-scope install shadows the
    # user one, and the stalest is the one that can break the brake.
    skew=none
    plugin_state=""
    if [ -z "$installed" ]; then
      skew=unknown
      # plugin_versions() swallows every failure to keep status() usable when
      # nothing is installed yet, which used to leave this reported as "is
      # missing" even when the file exists but jq choked on it, or parsed
      # cleanly to no versions for this plugin (issue #568) — three different
      # states that need three different fixes, not one guess.
      if [ ! -f "$PLUGINS" ]; then
        plugin_state="$PLUGINS is missing"
      elif ! "$JQ" . "$PLUGINS" >/dev/null 2>&1; then
        # Syntax-only: -e also treats a top-level null/false as a failure,
        # which is a parse SUCCESS by any JSON reader's definition.
        plugin_state="$PLUGINS did not parse as JSON"
      else
        # Non-numeric (top-level null/false/an array — nowhere a version
        # could live) counts the same as zero: no entry to report on.
        entries="$("$JQ" -r '.plugins["local-webhook@local-channels"] // [] | length' \
                     "$PLUGINS" 2>/dev/null)"
        case "$entries" in (''|*[!0-9]*) entries=0 ;; esac
        if [ "$entries" = 0 ]; then
          plugin_state="$PLUGINS has no local-webhook@local-channels entry"
        else
          # A record exists but plugin_versions() found no .version on any
          # of them — a different fault than no record at all.
          plugin_state="$PLUGINS has a local-webhook@local-channels entry with no version"
        fi
      fi
    elif [ -n "$pinned" ]; then
      oldest="$(printf '%s\n' $installed | sort -V | head -1)"
      if [ "$oldest" = "$pinned" ]; then
        skew=none
      elif [ "$(printf '%s\n%s\n' "$oldest" "$pinned" | sort -V | head -1)" = "$oldest" ]; then
        skew=older
      else
        skew=newer
      fi
    fi
    # ...and the third: whether a standing watch could spawn anything at all
    # (issue #170). dispatchTopicCount says how many are subscribed; it does
    # not say that the box is at its hook-* ceiling, which drops every match.
    cap="$(hook_capacity_snapshot)"
    hlive="$(hook_sessions "$cap")"
    hmax="$(hook_max "$cap")"
    dtopics="$(printf '%s' "$out" | "$JQ" -r '.dispatchTopicCount // 0')"
    refusal=null
    if [ -s "$HOOK_REFUSED" ]; then
      refusal="$("$JQ" -c . "$HOOK_REFUSED" 2>/dev/null)" || refusal=null
      [ -n "$refusal" ] || refusal=null
    fi
    # The newest hook-* spawns and endings (lib/lease.sh hooklog_*). A session
    # that yields delists itself within seconds, so without this a spawn that
    # happened reads the same as one that never did.
    hlog=null
    if [ -s "$HOOK_LOG" ]; then
      hlog="$(tail -n 10 "$HOOK_LOG" 2>/dev/null | "$JQ" -cs '.' 2>/dev/null)" || hlog=null
      [ -n "$hlog" ] || hlog=null
    fi
    # ONE field answers one question — "would a match spawn a session right
    # now?" — so there is a single place to look. webhook.py already sets
    # dispatch.warning in the `ls` listing for the no-spawn-command case, so
    # this reuses that name and that meaning instead of opening a second
    # channel; the two causes are mutually exclusive (no spawner at all beats
    # a full one). Nothing is said when a match would spawn.
    dwarn=""
    if [ "$dtopics" -gt 0 ]; then
      # "unknown" is a receiver that has advertised nothing (no receiver.json,
      # so probably not running). Never claim its spawn command is missing on
      # that evidence — webhook.py does not either — but the ceiling below is
      # true whether or not the daemon is up, so it is still reported.
      spawn="$(printf '%s' "$out" \
        | "$JQ" -r 'if .receiver == null then "unknown"
                    elif .receiver.spawn then "yes" else "no" end')"
      if [ "$spawn" = no ]; then
        dwarn="receiver daemon has no LOCAL_WEBHOOK_SPAWN_CMD configured; dispatch topics are inert"
      else
        dwarn="$(hook_capacity_warning "$hlive" "$hmax")"
      fi
    fi
    # ...and the fourth, which is not about this box at all: whether the
    # SENDER has been able to reach it (issue #605). Every other field here
    # describes machinery on this side of the wire, and all of it can be
    # perfectly healthy while GitHub answers 502 to every delivery - which is
    # the state a session waiting on events reads as "the repo is quiet".
    # Reported from the last sweep's record rather than by calling GitHub:
    # status must stay offline and instant for the callers that parse it.
    ingress=null
    if [ -s "$BACKFILL" ]; then
      ingress="$("$JQ" -c 'del(.["//"])' "$BACKFILL" 2>/dev/null)" || ingress=null
      [ -n "$ingress" ] || ingress=null
    fi
    iwarn=""
    if [ "$ingress" = null ]; then
      iwarn="no ingress sweep has run, so a silent wait cannot be told from a\
 dead front door; ask GitHub with: agent-box-webhook backfill --dry-run"
    else
      # == false, not `not`: a hook with no delivery in the window has
      # lastDelivery null, and "unknown" must not read as "refused".
      refused="$(printf '%s' "$ingress" | "$JQ" -r \
        '[.repos[]?.hooks[]? | select(.lastDelivery.accepted == false)] | length' \
        2>/dev/null)" || refused=0
      owed="$(printf '%s' "$ingress" | "$JQ" -r \
        '[.repos[]?.hooks[]? | (.outstanding - .requested)] | add // 0' \
        2>/dev/null)" || owed=0
      case "$refused$owed" in (*[!0-9]*) refused=0; owed=0 ;; esac
      swept="$(printf '%s' "$ingress" | "$JQ" -r '.at // "?"' 2>/dev/null)" || swept="?"
      if [ "$refused" -gt 0 ]; then
        iwarn="GitHub's last recorded delivery to this box was REFUSED (sweep\
 at $swept) — ingress is probably down, and nothing a session subscribes to\
 can arrive until it is back"
      elif [ "$owed" -gt 0 ]; then
        iwarn="$owed delivery(s) GitHub could not hand over are still\
 outstanding (sweep at $swept) — recover them with: agent-box-webhook backfill"
      fi
    fi
    printf '%s' "$out" | "$JQ" \
      --arg installed "$installed" --arg pf "$PLUGINS" --arg skew "$skew" \
      --argjson keyed "$keyed" --argjson shared "$shared" --argjson legacy "$legacy" \
      --argjson hlive "$hlive" --argjson hmax "$hmax" --argjson refusal "$refusal" --argjson hlog "$hlog" \
      --argjson ingress "$ingress" \
      --arg dwarn "$dwarn" '
        .plugin = {sessionVersions: ($installed | if . == "" then [] else split(" ") end),
                   pinnedVersion: .version, skew: $skew, installedFrom: $pf}
        | .peers = {live: ($keyed + $shared + $legacy),
                    keyed: $keyed, shared: $shared, legacy: $legacy}
        | .dispatch = ({topicCount: .dispatchTopicCount,
                        spawnCommand: (if .receiver == null then null
                                       else .receiver.spawn == true end),
                        hookSessions: {live: $hlive, max: $hmax,
                                       atCapacity: ($hlive >= $hmax)},
                        lastRefusal: $refusal, recentHookSessions: $hlog}
                       + (if $dwarn == "" then {} else {warning: $dwarn} end))
        | .ingress = $ingress'
    # Warnings on stderr only, and only when something is wrong: status stays
    # valid JSON on stdout for a caller that parses it, and a healthy box says
    # nothing at all.
    if [ "$skew" = unknown ]; then
      echo "agent-box-webhook: cannot tell which local-webhook a session loads" \
           "($plugin_state) — if sessions run one, its version is unverified (issue #193)" >&2
    elif [ "$skew" = older ]; then
      echo "agent-box-webhook: version skew — sessions load local-webhook $installed," \
           "OLDER than the pinned $pinned. webhook.syncSessionPlugin normally cures this at the" \
           "next session start; by hand: claude plugin marketplace update local-channels &&" \
           "claude plugin update local-webhook@local-channels (issue #193)" >&2
    fi
    if [ -n "$dwarn" ]; then
      echo "agent-box-webhook: $dwarn" >&2
    fi
    if [ -n "$iwarn" ]; then
      echo "agent-box-webhook: $iwarn" >&2
    fi
    if [ "$legacy" -gt 0 ]; then
      echo "agent-box-webhook: $legacy live session peer(s) name their socket the pre-0.10.0" \
           "way, so they claim no subscriptions at all. The dispatch ownership brake cannot see" \
           "those sessions, and a failing run can spawn one hook session per CI event (issue" \
           "#192). Updating the plugin does not reach them — a session loads its interpreter" \
           "once — so restart them: agent-box-session restart NAME" >&2
    fi
    ;;
  backfill)
    # Delegated rather than written here, for a reason the payload's own
    # header records: GitHub's delivery ids are 19 digits, and jq rounds one
    # into a 404 the moment it builds an object around it. Resolved from PATH
    # the way env-exec resolves agent-box-webhook-self - both backends ship
    # it beside this CLI, so an absence is a broken install and says so.
    bf="$(command -v agent-box-webhook-backfill 2>/dev/null || true)"
    if [ -z "$bf" ]; then
      echo "agent-box-webhook: agent-box-webhook-backfill is not on PATH — this" \
           "box cannot ask GitHub what it failed to deliver (issue #605)" >&2
      exit 1
    fi
    exec "$bf" "$@"
    ;;
  url)
    url="$(endpoint)"
    printf 'endpoint: %s\n' "$url"
    if [ -f "$SOURCES" ]; then
      "$JQ" -r '"sources:  " + ((.sources | keys | join(", ")) // "(none)")' "$SOURCES"
      printf 'per-source path: %s/<source>  (bare %s -> %s)\n' \
        "$url" "$url" "$("$JQ" -r '.defaultSource // "github"' "$SOURCES")"
    else
      echo 'sources:  (none yet — run: agent-box-webhook setup SOURCE, e.g. github)'
    fi
    ;;
  setup)
    src="${1:-github}"
    valid_source "$src" || { echo "invalid source name '$src' (letters, digits, _ and - only)" >&2; exit 2; }
    url="$(endpoint)"
    ensure_state
    existing="$(secret_of "$src")"
    if [ -n "$existing" ]; then
      secret="$existing"
      note="already configured — reusing the existing secret"
      # secret_of also returns a value found only through the inline
      # `.secret` fallback (no secretFile field on this entry at all). The
      # merge below unconditionally forces secretFile onto the entry, so
      # without writing the secret out first that path would point at a file
      # that never existed — losing the only place the secret was readable
      # from.
      if [ ! -f "$STATE_DIR/$src.secret" ]; then
        umask 077
        printf '%s' "$secret" > "$STATE_DIR/$src.secret"
      fi
    else
      # 32 hex chars from the kernel CSPRNG; GitHub accepts any string.
      secret="$(od -An -tx1 -N16 /dev/urandom | tr -d ' \n')"
      umask 077
      printf '%s' "$secret" > "$STATE_DIR/$src.secret"
      note="secret written to $STATE_DIR/$src.secret (0600)"
    fi
    # Write the source entry on EVERY run, not only the one that minted the
    # secret. `setup` is the idempotent "make this work" command, and a box
    # that ran it before this template existed has a linear source configured
    # to read GitHub's signature header — i.e. a source that 401s forever with
    # no way to repair it short of hand-editing JSON. Re-running setup now
    # fixes such an entry.
    #
    # Precedence, innermost first: the template supplies what the sender needs,
    # anything already in the file WINS over it (a hand-tuned keyPath survives
    # a re-run), and secretFile is authoritative. Merge, never clobber: another
    # source may already be configured, and defaultSource must keep pointing at
    # whatever was set up first.
    # Boot-time email initialization must not take over the bare GitHub
    # endpoint before an operator has run setup github. emit names email
    # explicitly, so it does not need to become the default HTTP source.
    [ -f "$SOURCES" ] || printf '{"sources":{}}\n' > "$SOURCES"
    tmp="$(mktemp "$SOURCES.XXXXXX")"
    if "$JQ" --arg s "$src" --argjson tmpl "$(source_template "$src")" \
         '.sources = ((.sources // {}) + {($s): ($tmpl + ((((.sources // {})[$s]) // {})) | .secretFile = ($s + ".secret"))})
          | .defaultSource = (.defaultSource // (if $s == "email" then "github" else $s end))' "$SOURCES" > "$tmp"; then
      chmod 600 "$tmp"; mv "$tmp" "$SOURCES"
    else
      rm -f "$tmp"; exit 1
    fi
    sig_header="$(source_sig_header "$src")"
    if [ "$src" = slack ]; then
      # Slack never calls this endpoint: local-slack holds the Socket Mode
      # connection and posts signed events to the local socket itself.
      cat <<EOF
$note

Nothing to register in Slack. local-slack connects out to Slack and delivers
into this box's webhook socket itself, so do NOT paste a URL into Slack's
Event Subscriptions.

Put SLACK_APP_TOKEN and SLACK_BOT_TOKEN in the settings page's secrets panel;
the daemon starts by itself once both are set. Its log is
~/.local/state/local-slack/daemon.log. Topics are slack:<TEAM_ID>/<CHANNEL_ID>:
  agent-box-webhook subscribe slack:T.../C... --note "why you care"
EOF
      exit 0
    fi
    cat <<EOF
$note

Register this in the sender ($src):
  Payload URL   $url/$src
  Secret        $secret
  Content type  application/json
  Signature     HMAC-SHA256 of the raw body, hex, in $sig_header
EOF
    # The one-liner is only correct for GitHub; another sender has its own
    # registration flow (and possibly its own signature header, which
    # sources.json's signatureHeader covers).
    if [ "$src" = linear ]; then
      cat <<EOF

In Linear: Settings -> API -> Webhooks -> New webhook. Or, with a personal
API key in \$LINEAR_API_KEY, register it from here — no browser needed:
  curl -sS https://api.linear.app/graphql \\
    -H "Authorization: \$LINEAR_API_KEY" -H 'Content-Type: application/json' \\
    -d '{"query":"mutation(\$i:WebhookCreateInput!){webhookCreate(input:\$i){success}}",
         "variables":{"i":{"url":"$url/$src","secret":"$secret",
                           "allPublicTeams":true,
                           "resourceTypes":["Issue","Comment","IssueLabel"]}}}'

Topics are keyed on the team's ID, not its short key — Linear's webhook
payloads carry data.teamId, never a nested team object, so linear:ENG would
never match. Look yours up with the same key:
  curl -sS https://api.linear.app/graphql \\
    -H "Authorization: \$LINEAR_API_KEY" -H 'Content-Type: application/json' \\
    -d '{"query":"{teams{nodes{id key name}}}"}'
A Linear payload names the entity in \`type\` and the verb in \`action\`, so its
rules read on those, not on GitHub's event names. A Comment event carries no
team field at all, so it reaches no team-keyed subscription:
  agent-box-webhook subscribe linear:<TEAM ID> --note "issues for that team" \\
    --when '{"path":"action","in":["create"]}'
EOF
    fi
    if [ "$src" = github ]; then
      cat <<EOF

In the repo: Settings -> Webhooks -> Add webhook. With admin rights:
  gh api -X POST repos/OWNER/REPO/hooks -f name=web -F active=true \\
    -f 'config[url]=$url/$src' -f 'config[secret]=$secret' \\
    -f 'config[content_type]=json' \\
    -f 'events[]=push' -f 'events[]=pull_request' \\
    -f 'events[]=pull_request_review' \\
    -f 'events[]=pull_request_review_comment' -f 'events[]=issue_comment' \\
    -f 'events[]=workflow_run' -f 'events[]=check_run'
EOF
    fi
    cat <<EOF

Then route the events you care about into this session:
  agent-box-webhook subscribe OWNER/REPO --note "why you care"

Or, for events no session owns, a standing watch that spawns a fresh
session per event batch instead of interrupting this one:
  agent-box-webhook subscribe OWNER/REPO --deliver-to subagent --note "triage"
EOF
    ;;
  rotate)
    # Mint a NEW secret for a source that already exists, so a leaked one can
    # be replaced. `setup` deliberately reuses an existing secret (it is the
    # idempotent "make this work" command), which left no way to change one.
    #
    # Deliberately a HARD cutover: the receiver verifies against exactly one
    # secret per source (webhook.py's source_secret), so from the moment this
    # returns, a delivery still signed with the old secret is answered 401 —
    # and GitHub does not retry, so events in the window between here and
    # updating the sender are lost, not delayed. Say so, loudly, rather than
    # implying an overlap that does not exist (an overlap needs the receiver
    # to accept a previous secret: defangdevs/local-channels#49).
    src="${1:-}"
    if [ -z "$src" ]; then
      src="$("$JQ" -r '.defaultSource // "github"' "$SOURCES" 2>/dev/null || echo github)"
    fi
    valid_source "$src" || { echo "invalid source name '$src' (letters, digits, _ and - only)" >&2; exit 2; }
    url="$(endpoint)"
    ensure_state
    entry="$("$JQ" -c --arg s "$src" '.sources[$s] // empty' "$SOURCES" 2>/dev/null || true)"
    if [ -z "$entry" ]; then
      echo "agent-box-webhook: no source '$src' to rotate — run: agent-box-webhook setup $src" >&2
      exit 1
    fi
    # An inline `secret` in sources.json WINS over secretFile in the receiver,
    # so rotating the file while an inline value sits there would change
    # nothing and say it had. Move the source onto its file and drop the
    # inline key in the same edit.
    inline="$("$JQ" -r --arg s "$src" '.sources[$s].secret // ""' "$SOURCES" 2>/dev/null || true)"
    file="$("$JQ" -r --arg s "$src" '.sources[$s].secretFile // ""' "$SOURCES" 2>/dev/null || true)"
    # No secretFile yet (a hand-written inline-only source): give it the same
    # name setup would have, and record it below.
    declared="$file"
    [ -n "$file" ] || file="$src.secret"
    case "$file" in (/*) path="$file" ;; (*) path="$STATE_DIR/$file" ;; esac
    secret="$(od -An -tx1 -N16 /dev/urandom | tr -d ' \n')"
    umask 077
    tmp="$(mktemp "$path.XXXXXX")"
    printf '%s' "$secret" > "$tmp"
    chmod 600 "$tmp"
    mv "$tmp" "$path"
    if [ -n "$inline" ] || [ "$declared" != "$file" ]; then
      tmp="$(mktemp "$SOURCES.XXXXXX")"
      if "$JQ" --arg s "$src" --arg f "$file" \
           '.sources[$s] = ((.sources[$s] // {}) | del(.secret) | .secretFile = $f)' \
           "$SOURCES" > "$tmp"; then
        chmod 600 "$tmp"; mv "$tmp" "$SOURCES"
      else
        rm -f "$tmp"; exit 1
      fi
    fi
    cat <<EOF
rotated $src — new secret written to $path (0600)

UPDATE THE SENDER NOW. Deliveries signed with the old secret are rejected
(401) from this moment, and GitHub does not retry them.

  Payload URL   $url/$src
  Secret        $secret
EOF
    if [ "$src" = github ]; then
      cat <<EOF

In the repo: Settings -> Webhooks -> the hook -> Secret. With admin rights,
find the hook id and patch it in place:
  gh api repos/OWNER/REPO/hooks --jq '.[] | "\(.id) \(.config.url)"'
  gh api -X PATCH repos/OWNER/REPO/hooks/HOOK_ID -f 'config[secret]=$secret'
EOF
    fi
    ;;
  ""|-h|--help|help) usage ;;
  emit|read-content)
    exec "$PY" "$SCRIPT" "$cmd" "$@"
    ;;
  *) usage >&2; exit 2 ;;
esac
