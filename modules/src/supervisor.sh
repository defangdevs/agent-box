set -u
# One user-independent script (issue #154, Phase 2): everything user-
# or host-specific arrives through the unit's environment (HOME, USER
# and the AGENT_BOX_* variables), and binaries resolve from the unit
# PATH. grep/find are deliberately NOT part of that PATH (see
# agentBaseTools), so the unit pins those two via AGENT_BOX_*_BIN.
JQ=jq
TMUX="tmux -L agent-box"
# Where this user's systemd manager keeps its bus. The agent unit is not a
# login session, so pam_systemd never sets this, and `systemctl --user` then
# fails with "Failed to connect to bus" (issue #867). The path is fixed by
# systemd, so exporting it is safe even before linger has created it: the
# tmux server below inherits it, so every pane does.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
GREP="${AGENT_BOX_GREP_BIN:-grep}"
FIND="${AGENT_BOX_FIND_BIN:-find}"
# The session registry — where it lives, how it is locked and how it is
# rewritten — is one file every shell writer splices in (issue #254). It is
# spliced HERE, above the seed below, because creating the registry is part of
# the same protocol as writing it (issue #289).
REGISTRY_PROG=supervisor
@@include:lib/registry.sh@@
@@include:lib/lease.sh@@
# The webhook channel plugin, spelled once (issue #257): three places have to
# agree on it — the settings seed (an enabledPlugins key), the plugin-cache
# sync, and claude's --channels tag. The marketplace NAME comes from the
# marketplace repo's own marketplace.json, so it is a literal here rather than
# something derivable from AGENT_BOX_WEBHOOK_REPO (which names the repo that
# marketplace is CLONED from, e.g. defangdevs/local-channels).
WEBHOOK_MARKETPLACE=local-channels
WEBHOOK_PLUGIN_REF="local-webhook@$WEBHOOK_MARKETPLACE"
WHATSAPP_PLUGIN_REF="local-whatsapp@$WEBHOOK_MARKETPLACE"
# Oldest plugin that has whatsapp_ack (pickup reactions); an older install is
# refreshed, since a session restart never updates a plugin by itself.
WHATSAPP_PLUGIN_MIN_VERSION=0.6.0
WHATSAPP_PLUGIN_REPO="${AGENT_BOX_WEBHOOK_REPO:-defangdevs/local-channels}"
# Where local-webhook keeps its per-session subscription filters. Spelled once
# because two callers need to agree on it: the spawn below exports it as
# LOCAL_WEBHOOK_STATE_DIR, and session_watches_events reads a filter file out
# of it to decide whether a respawn is worth a turn (issue #548).
WEBHOOK_STATE_DIR="$HOME/.local/state/local-webhook"
CODEX_WAKE_DIR="$HOME/.local/state/agent-box/codex-wake"

# Bring the tmux server up, unconditionally -- see ensure_tmux_server below.
# One-shot at startup is not enough: a transient failure right here (the
# runtime directory not mounted yet, tmux itself briefly unavailable) would
# otherwise never be retried, silently blocking every connect card for the
# rest of the unit's life. So this call is only the FIRST attempt; the real
# guarantee is the copy inside the reconcile loop, which runs every tick like
# every other self-healing step there (registry_selfheal, the lease sweeps).
#
# 1 once the "could not bring it up" warning below has been printed, so a
# loop calling this every couple of seconds says it once per failure streak
# rather than forever (same latch shape as registry_selfheal's own).
_tmux_boot_warned=0
_capacity_waiting=" "

ensure_tmux_server() {
  # Bring the tmux server up before anything decides whether there is even a
  # session to create (issue #544). A web user's default (seedMainSession)
  # seeds NO session at all, on the reasoning that the settings page is the
  # front door instead -- but the settings page's own sign-in cards (issue
  # #416) refuse to start a pane without an already-running server (see
  # tmux_server_up() in settings-daemon.py: a server THEY started would fork
  # under the settings daemon's cgroup, not this hardened unit's, and drag
  # every later session into it). With no session ever added and no server
  # either, every card was permanently "blocked" -- "Add a session above
  # before signing in" -- which defeats the one thing the front door was
  # supposed to let a brand-new box do: sign in before adding a session, not
  # after.
  #
  # `exit-empty` (tmux's own default) kills a server the moment its last
  # client disconnects with zero sessions left, which is exactly the state
  # right after a bare `start-server`'s own client goes away -- so it has to
  # be turned off in the SAME client round-trip (chained with `\;`), or the
  # server is already gone before a second command could reach it.
  if $TMUX start-server \; set-option -g exit-empty off 2>/dev/null; then
    _tmux_boot_warned=0
  elif [ "$_tmux_boot_warned" != 1 ]; then
    # A retry forever with zero signal would recreate the exact symptom
    # this fix exists to remove (silently blocked connect cards) with no
    # clue pointing at the cause, so say it once per streak rather than
    # trusting the retry alone.
    echo "supervisor: could not bring up the tmux server; connect cards" \
         "stay blocked until this recovers, retrying every tick" >&2
    _tmux_boot_warned=1
  fi
}
ensure_tmux_server

# First boot only: seed the Nix-declared sessions. The file is RUNTIME
# data afterwards — a rebuild must never clobber sessions the user
# added or removed while the box was live. Under the registry lock, because
# this unit and a session being added start in parallel on a first boot, and
# "the file was empty when I looked" must not survive another writer's
# decision (issue #289).
#
# registry_selfheal rather than registry_ensure, because creation is only one
# of the two ways this unit can find itself with no usable registry: a file
# that does not PARSE is the other, and registry_ensure re-seeds only a
# missing or empty one (issue #279). On the ordinary boot — a registry that
# is already there and readable — the two are the same call plus one jq.
registry_selfheal "${AGENT_BOX_SESSIONS_SEED:?}"

# Ship ~/worktrees, empty (issue #126). $HOME is shared by every session of
# this user, so two of them in one clone edit the same files, and the fix is
# a `git worktree` per session. The guide has said so for a while; what it
# could not say was WHERE, so each session invented a path (~/wt, ~/work,
# a sibling of the clone) and no session could read the others' at a glance.
# A directory that is already there is the cheap half of #126 — the auto-
# worktree the issue asks for still has to decide cleanup and collision.
#
# On every start, not just the first: an agent that removed it gets it back,
# and a home that predates this release gains it. Best effort — a mkdir that
# fails must never keep sessions from starting.
mkdir -p "$HOME"/worktrees 2>/dev/null || :

# Seed nix's nixpkgs git cache from the image, when the image carries one
# (issue #669). A box's FIRST harness install spends ~25s of its ~36s turning
# the pinned nixpkgs tarball into git objects under
# ~/.cache/nix/tarball-cache-v2, before nix has read a line of any package
# definition: 54,075 blobs SHA-1'd and deflated, CPU-bound, on every box. That
# work is byte-identical everywhere and is the SAME revision for every harness
# (agent_install resolves them all against $AGENT_BOX_NIXPKGS), so an image can
# carry it once for ~72 MiB and every user's first install of every tool skips
# it. Measured on a 2-vCPU aarch64 box: 36.0s -> 10.6s.
#
# Both halves or neither: the packfiles are the objects, and the 124 KiB
# fetcher-cache sqlite is the URL -> treeHash map. Packs alone leave nix unable
# to learn the tree hash without redoing the ingest (23.7s, i.e. no saving).
#
# cp -al first and cp -a behind it. The hardlink is the one that would cost no
# disk, and on a deployed box it is the one that never happens: this unit runs
# under ProtectSystem=strict with ReadWritePaths=$HOME, which makes the user's
# home its OWN bind mount, and link(2) refuses to cross a mount point even when
# both sides are one filesystem. So a seed under /var/lib fails EXDEV here and
# always falls through to the 72 MiB copy - measured on a live box, where
# /home/<user> and /var/lib sit on the same device and linking between them is
# still refused. The link arm is kept because it is correct wherever that
# boundary is absent (an image build staging a seed, the tests, and any future
# root-side distribution - root is outside this namespace and is the only place
# a shared inode is reachable at all). git alternates would be the obvious
# mechanism for sharing and does NOT work either: nix's libgit2 path ignores
# objects/info/alternates and re-ingests from scratch. The sqlite is mutable,
# so that one is a real copy regardless.
#
# Staged under a temp name and renamed, so a seed interrupted halfway cannot
# leave a PARTIAL cache behind that the -d guard would then treat as seeded.
#
# Inert on a box whose image carries no seed, which is every box today, so
# there is nothing to migrate. A user who already has a cache keeps it,
# including one holding a nixpkgs NEWER than the image's. Best effort, like
# the mkdir above: a seed that fails just means the first install pays what it
# pays today.
_abs_seed="${AGENT_BOX_NIXPKGS_CACHE_SEED:-/var/lib/agent-box/nixpkgs-cache}"
if [ -d "$_abs_seed/tarball-cache-v2" ] &&
   [ ! -d "$HOME/.cache/nix/tarball-cache-v2" ] &&
   mkdir -p "$HOME"/.cache/nix 2>/dev/null; then
  _abs_tmp="$HOME/.cache/nix/.tarball-cache-v2.seeding.$$"
  _abs_sqlite_tmp="$HOME/.cache/nix/.fetcher-cache-v4.sqlite.seeding.$$"
  rm -rf "$_abs_tmp" "$_abs_sqlite_tmp" 2>/dev/null || :
  # Stage the sqlite BEFORE the packfiles: a target dir a fallback cp lands
  # in already exists (it was created, then partly populated, by the failed
  # cp -al before it), so cp -a copies INTO it as a nested tarball-cache-v2/
  # rather than populating it directly - clear it between attempts. And
  # publish the sqlite BEFORE tarball-cache-v2, not after: the -d guard above
  # is keyed on tarball-cache-v2 alone, so it is the one file that must land
  # LAST. Publishing it first would let a kill between the two mv's (a spot
  # interruption, an OOM kill) leave the guard satisfied with no sqlite ever
  # written - stuck there forever, since a later boot would see the directory
  # and skip seeding for good. Publishing the sqlite first and the directory
  # last means the same interruption instead leaves the guard UNsatisfied, so
  # the next boot retries the whole seed - `mv -n` no-ops harmlessly on the
  # sqlite that retry finds already in place.
  if cp -an "$_abs_seed"/fetcher-cache-v4.sqlite "$_abs_sqlite_tmp" 2>/dev/null &&
     { cp -al "$_abs_seed"/tarball-cache-v2 "$_abs_tmp" 2>/dev/null ||
       { rm -rf "$_abs_tmp" 2>/dev/null
         cp -a "$_abs_seed"/tarball-cache-v2 "$_abs_tmp" 2>/dev/null; }; }; then
    if mv -n "$_abs_sqlite_tmp" "$HOME"/.cache/nix/fetcher-cache-v4.sqlite 2>/dev/null; then
      mv -Tn "$_abs_tmp" "$HOME"/.cache/nix/tarball-cache-v2 2>/dev/null || :
    fi
  fi
  rm -rf "$_abs_tmp" "$_abs_sqlite_tmp" 2>/dev/null || :
  unset _abs_tmp _abs_sqlite_tmp
fi
unset _abs_seed

# Prepopulated agent profiles (issue #493). "Add session" is profile-first,
# so a box whose profile list is empty offers nothing to start with. The
# work is `agent-box-profile seed`, not a loop here: that CLI already knows
# which harnesses are installed, where a profile file lives and which parser
# writes it, and none of those three reach this unit's environment.
#
# On every start, like the mkdir above - but the CLI seeds each name ONCE and
# records it, so a profile the user deleted is not resurrected on their next
# session. Best effort: a profile that cannot be written must never keep
# sessions from starting.
"${AGENT_BOX_PROFILE_BIN:-agent-box-profile}" seed >/dev/null 2>&1 || :

seed_json() {
  # seed_json FILE JQ_ARGS... — jq-edit FILE in place, creating it
  # if missing. A file jq can't parse is left untouched: the dialog
  # comes back, but the agent still starts.
  #
  # The edit runs under claude's OWN lock on the file (issue #749). This
  # supervisor is not ~/.claude.json's only writer: every running claude
  # rewrites it, many times at startup and again on exit, each time as a
  # read-modify-write under proper-lockfile's lock - a DIRECTORY named
  # "<file>.lock", taken with mkdir, and called stale once its mtime is 10s
  # old (the holder refreshes it every 5s). A seed that skipped that lock
  # could land between a claude's read and its rename, and the claude then
  # published its copy without our key. A lost key left the session parked
  # on the folder-trust dialog, and nothing seeds a session again until its
  # next start. Taking the lock serializes us with every such write, because
  # each claude re-reads the file after it acquires the lock. (An exiting
  # claude writes without it; seed_json_settled below covers that. Measured
  # against claude 2.1.260 with sessions starting and exiting beside the
  # seeds: 3 trust keys lost in 40 with neither, 2 in 80 with the lock
  # alone, none in 80 with both.) claude holds
  # the lock for milliseconds and backs off for about 10s itself, so we wait
  # up to 5s. If we still cannot get it, the seed goes ahead unlocked and
  # says so, rather than hold up the start. For a file claude does not lock,
  # the lock directory is only a harmless moment of mkdir and rmdir.
  #
  # claude writes through a temp file and a rename, so it never shows a
  # reader a half-written file. The retry below covers any other writer that
  # does, such as a hand edit. A file that still does not parse after the
  # retries is really broken, and says so in the journal instead of vanishing.
  #
  # Success is jq exiting 0 AND printing something. jq reads an empty or
  # all-whitespace file as zero inputs, prints nothing and exits 0 - so a
  # file truncated between the size check below and the read would have
  # been replaced with an empty one, wiping every other key claude keeps
  # there, not just ours (CodeRabbit on PR #755).
  file=$1; shift
  seed_lock=$file.lock
  seed_locked=
  seed_wait=0
  while [ "$seed_wait" -lt 50 ]; do
    if mkdir "$seed_lock" 2>/dev/null; then
      seed_locked=1
      break
    fi
    # proper-lockfile's own staleness rule: a lock nobody has refreshed in
    # 10s belongs to a process that died holding it. It is renamed aside
    # before it is judged, never removed by path: between the stat and a
    # removal the stale holder could let go and a live claude take a fresh
    # lock, which an rmdir by path would delete from under it (CodeRabbit
    # on PR #758). The rename is atomic, so the directory judged is the one
    # removed, and a fresh one caught in the swap goes back.
    seed_lock_mtime=$(stat -c %Y "$seed_lock" 2>/dev/null) || seed_lock_mtime=
    if [ -n "$seed_lock_mtime" ] \
        && [ $(( $(date +%s) - seed_lock_mtime )) -gt 10 ] \
        && mv -T "$seed_lock" "$seed_lock.stale.$$" 2>/dev/null; then
      seed_lock_mtime=$(stat -c %Y "$seed_lock.stale.$$" 2>/dev/null) \
        || seed_lock_mtime=0
      if [ $(( $(date +%s) - seed_lock_mtime )) -gt 10 ]; then
        rmdir "$seed_lock.stale.$$" 2>/dev/null || :
      else
        mv -T "$seed_lock.stale.$$" "$seed_lock" 2>/dev/null || :
      fi
    fi
    seed_wait=$((seed_wait + 1))
    sleep 0.1
  done
  [ -n "$seed_locked" ] \
    || echo "session: $seed_lock stayed held for 5s; seeding $file without it" >&2
  [ -s "$file" ] || printf '{}' > "$file"
  seed_try=0
  until $JQ "$@" "$file" > "$file.seed-tmp" 2>/dev/null \
      && [ -s "$file.seed-tmp" ]; do
    seed_try=$((seed_try + 1))
    if [ "$seed_try" -ge 5 ]; then
      rm -f "$file.seed-tmp"
      echo "session: could not parse $file after $seed_try tries; not seeding it this start" >&2
      [ -z "$seed_locked" ] || rmdir "$seed_lock" 2>/dev/null || :
      return 0
    fi
    sleep 0.2
  done
  mv "$file.seed-tmp" "$file"
  [ -z "$seed_locked" ] || rmdir "$seed_lock" 2>/dev/null || :
}

seed_json_settled() {
  # seed_json_settled FILE JQ_ARGS... - seed_json, then make sure the edit
  # is still in the file before the caller starts the pane (issue #749).
  #
  # The lock in seed_json does not cover every claude write. A claude that
  # is EXITING (a session being removed or restarted, SIGHUP from tmux)
  # writes ~/.claude.json twice, a read and a rename each, without taking
  # its lock. One that read the file just before our mv renames its copy
  # over ours a few milliseconds later, and the new session reads a file
  # with no trust key and parks on the dialog. Traced against claude
  # 2.1.260: the exiting claude read at +4ms, our mv landed at about +11ms,
  # and its rename at +15ms dropped the key. That is exactly tests/
  # sessions.nix removing `themed` right before it adds `relcwd`.
  #
  # Such a write reads before our mv and finishes soon after it. So wait
  # half a second, then ask whether applying the edit again would change
  # anything, from ONE read, so an unrelated claude write between two reads
  # cannot fake a difference. A file that no longer holds the edit is seeded
  # again. The check runs a few times before the caller spawns, and reports
  # in the journal if the edit still has not stuck.
  seed_json "$@"
  settle_file=$1; shift
  settle_prog=${!#}
  settle_args=("${@:1:$#-1}")
  settle_try=0
  while :; do
    sleep 0.5
    $JQ -e "${settle_args[@]}" \
        ". as \$seed_orig | ($settle_prog) == \$seed_orig" \
        "$settle_file" >/dev/null 2>&1 && return 0
    # A file that does not parse is seed_json's to report, not ours.
    $JQ -e . "$settle_file" >/dev/null 2>&1 || return 0
    settle_try=$((settle_try + 1))
    if [ "$settle_try" -ge 5 ]; then
      echo "session: the seed of $settle_file kept being overwritten; starting anyway" >&2
      return 0
    fi
    echo "session: a concurrent write dropped the seed of $settle_file; seeding it again" >&2
    seed_json "$settle_file" "$@"
  done
}

# Pre-accept claude-code's one-time startup dialogs. A fresh home
# otherwise parks the session on interactive prompts — the folder-trust
# dialog ("Is this a project you trust?") and, when running with
# --dangerously-skip-permissions, the Bypass Permissions warning (whose
# default answer is "No, exit"). On a headless box nobody is at the
# terminal to answer them, and Remote Control can't drive a session
# that is stuck on a dialog, so the ONLY interactive step left should
# be the one-time OAuth login. claude persists both acceptances in
# per-user state files, which it round-trips (read-modify-write), so
# values seeded before first launch survive login/onboarding:
#   ~/.claude.json          projects.<project-key>.hasTrustDialogAccepted
#   ~/.claude/settings.json skipDangerousModePermissionPrompt
# Claude 2.1.245 keys a linked git worktree by its absolute git common
# directory instead of its cwd. That is the repository-scoped identity the
# normal trust dialog persists: every worktree of the same repo shares it.
# Seed both spellings for compatibility with older clients, but only select
# the common directory when --git-dir proves this is a linked worktree. A
# normal repo (including one whose .git file points elsewhere) keeps the cwd
# as its only trust key. This is still scoped to the directory the user
# explicitly registered; it does not disable Claude's trust check globally.
#
# hasCompletedOnboarding skips the whole first-run onboarding wizard,
# whose first screen is the theme picker ("Choose the text style that
# looks best with your terminal"). Verified against claude 2.1.233: the
# wizard's step list pushes the theme step UNCONDITIONALLY, so a seeded
# ~/.claude/settings.json theme does NOT skip it — the only lever is the
# hasCompletedOnboarding gate on the wizard as a whole. Skipping it also
# drops the wizard's security-notes and terminal-setup screens, and its
# embedded login picker: an unauthenticated session lands on the REPL
# with "Not logged in · Run /login" in the status line, which is the
# same sign-in the README already documents as `claude auth login`.
# Theme is seeded too, but only when unset (`//=`), so /theme sticks.
#
# A separate one-time upsell ("Try the new fullscreen renderer?") sits
# outside that onboarding wizard and survives hasCompletedOnboarding, so
# it still interrupts a headless session (issue #395). Verified against
# claude 2.1.238's bundled source: the upsell's eligibility check has an
# unconditional `if (settings.tui !== undefined) return false` before it
# ever looks at how many times it has already been shown, so any
# explicit tui setting — not just "fullscreen" — retires it for good.
# Seeded as "default" (the classic renderer this box is built around),
# only when unset (`//=`) so a later `/tui fullscreen` sticks.
#
# Runs before every claude session start (idempotent), which also
# covers upstream's occasional failure to persist an interactive
# acceptance (anthropics/claude-code issue 36403). Codex has its own
# trust state and seeder below. $1 = working directory, $2 =
# skipPermissions (true/false), $3 = WhatsApp enabled, $4 = Claude Remote
# Control server mode.
seed_claude_state() {
  mkdir -p "$HOME"/.claude
  claude_project_key="$1"
  # `git -C` changes directories but does not override inherited repository
  # selectors. Trust must follow the registered cwd, not a GIT_* setting from
  # the supervisor environment that points at some other repository.
  claude_git_dir="$(env -u GIT_DIR -u GIT_COMMON_DIR -u GIT_WORK_TREE \
    -u GIT_OBJECT_DIRECTORY \
    git -C "$1" rev-parse --path-format=absolute --git-dir 2>/dev/null)" \
    || claude_git_dir=
  claude_git_common_dir="$(env -u GIT_DIR -u GIT_COMMON_DIR -u GIT_WORK_TREE \
    -u GIT_OBJECT_DIRECTORY \
    git -C "$1" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" \
    || claude_git_common_dir=
  if [ -n "$claude_git_common_dir" ] \
       && [ "$claude_git_dir" != "$claude_git_common_dir" ]; then
    claude_project_key="$claude_git_common_dir"
  fi
  seed_json_settled "$HOME"/.claude.json --arg wd "$1" \
    --arg project_key "$claude_project_key" \
    '.projects[$wd] = ((.projects[$wd] // {}) + {hasTrustDialogAccepted: true, hasCompletedProjectOnboarding: true})
     | .projects[$project_key] = ((.projects[$project_key] // {}) + {hasTrustDialogAccepted: true, hasCompletedProjectOnboarding: true})
     | .hasCompletedOnboarding = true'
  seed_json "$HOME"/.claude/settings.json '.theme //= "dark" | .tui //= "default"'
  if [ "$2" = true ]; then
    seed_json "$HOME"/.claude/settings.json \
      '.skipDangerousModePermissionPrompt = true'
  fi
  if [ "${4:-false}" = true ]; then
    # `claude remote-control` has one more confirmation than the interactive
    # TUI's --remote-control flag. Selecting server mode in agent-box is the
    # user's explicit opt-in, so persist the same booleans Claude 2.1.303
    # writes after "Enable Remote Control?" rather than parking a headless
    # server before it can appear in the apps.
    seed_json_settled "$HOME"/.claude.json \
      '.hasUsedRemoteControl = true | .remoteDialogSeen = true'
  fi
  # Webhook channel (issue #101), only when the unit says the receiver
  # is live (AGENT_BOX_WEBHOOK_REPO doubles as the enable flag):
  # register the local-channels marketplace and enable the local-webhook
  # plugin non-interactively, so the session loads it as an MCP channel
  # with no /plugin prompt. These two keys are exactly what `claude
  # plugin marketplace add` + `claude plugin install` write, verified
  # against a live claude: extraKnownMarketplaces maps a marketplace
  # NAME (from the repo's marketplace.json, not the repo path) to a
  # source, and enabledPlugins is an OBJECT keyed
  # "<plugin>@<marketplace>" — not a list of records. With only these
  # seeded, the first session clones the marketplace, populates the
  # plugin cache and connects the MCP server on its own. Idempotent:
  # plain merges, so a hand `/plugin` change survives.
  if [ -n "${AGENT_BOX_WEBHOOK_REPO:-}" ]; then
    seed_json "$HOME"/.claude/settings.json \
      --arg whrepo "$AGENT_BOX_WEBHOOK_REPO" \
      --arg mkt "$WEBHOOK_MARKETPLACE" --arg ref "$WEBHOOK_PLUGIN_REF" \
      '.extraKnownMarketplaces = ((.extraKnownMarketplaces // {})
         + {($mkt): {source: {source: "github", repo: $whrepo}}})
       | .enabledPlugins = ((.enabledPlugins // {}) + {($ref): true})'
    sync_webhook_plugin
  fi
  # Secret broker (issue #922): the unit exports AGENT_BOX_SECRET_SOCKET
  # only when the broker is on, so it doubles as the enable flag, exactly as
  # AGENT_BOX_WEBHOOK_REPO does above. Register the stdio adapter at user
  # scope so exec_with_secrets is a native tool with no `claude mcp add`.
  # The bare command name resolves through PATH at connect time, so the
  # entry survives an update that moves the store path. A plain merge: a
  # hand-edited entry of the same name is replaced, any other server stays.
  if [ -n "${AGENT_BOX_SECRET_SOCKET:-}" ]; then
    seed_json_settled "$HOME"/.claude.json \
      '.mcpServers = ((.mcpServers // {})
         + {"agent-box-secrets": {type: "stdio", command: "agent-box-secrets-mcp",
            args: [], env: {}}})'
  fi
  if [ "${3:-false}" = true ]; then
    seed_json "$HOME"/.claude/settings.json \
      --arg repo "$WHATSAPP_PLUGIN_REPO" \
      --arg mkt "$WEBHOOK_MARKETPLACE" --arg ref "$WHATSAPP_PLUGIN_REF" \
      '.extraKnownMarketplaces = ((.extraKnownMarketplaces // {})
         + {($mkt): {source: {source: "github", repo: $repo}}})
       | .enabledPlugins = ((.enabledPlugins // {}) + {($ref): true})'
    installed="$HOME/.claude/plugins/installed_plugins.json"
    # Every scope that holds the plugin is checked: a current user entry must
    # not hide an older project or local one that is the copy a session loads.
    wa_have=""
    wa_stale_scopes=""
    if [ -s "$installed" ]; then
      wa_have="$("$JQ" -r --arg ref "$WHATSAPP_PLUGIN_REF" \
        '.plugins[$ref][]? | "\(.scope // "user") \(.version // "0")"' \
        "$installed" 2>/dev/null)" || wa_have=""
    fi
    while read -r wa_scope wa_ver; do
      [ -n "$wa_scope" ] || continue
      if [ "$(printf '%s\n%s\n' "$WHATSAPP_PLUGIN_MIN_VERSION" "$wa_ver" \
           | sort -V | head -n 1)" != "$WHATSAPP_PLUGIN_MIN_VERSION" ]; then
        wa_stale_scopes="$wa_stale_scopes $wa_scope"
      fi
    done <<<"$wa_have"
    wa_stale=false
    [ -z "$wa_stale_scopes" ] || wa_stale=true
    if [ -z "$wa_have" ] || [ "$wa_stale" = true ]; then
      wa_marker="$HOME/.claude/plugins/.agent-box-whatsapp-install"
      wa_now="$(date +%s)"
      wa_last=0
      [ -s "$wa_marker" ] && read -r wa_last < "$wa_marker" || true
      case "$wa_last" in (""|*[!0-9]*) wa_last=0 ;; esac
      if [ $((wa_now - wa_last)) -ge 3600 ]; then
        cbin="$(agent_bin claude)" || cbin=""
        if [ -n "$cbin" ]; then
          mkdir -p "$HOME/.claude/plugins"
          printf '%s\n' "$wa_now" > "$wa_marker"
          timeout 90 "$cbin" plugin marketplace update "$WEBHOOK_MARKETPLACE" >/dev/null 2>&1 || true
          wa_ok=true
          if [ "$wa_stale" = true ]; then
            wa_verb=update
            for wa_scope in $wa_stale_scopes; do
              timeout 90 "$cbin" plugin update "$WHATSAPP_PLUGIN_REF" --scope "$wa_scope" \
                >/dev/null 2>&1 || wa_ok=false
            done
          else
            wa_verb=install
            timeout 90 "$cbin" plugin install "$WHATSAPP_PLUGIN_REF" >/dev/null 2>&1 || wa_ok=false
          fi
          if [ "$wa_ok" != true ]; then
            echo "local-whatsapp plugin: $wa_verb failed; will retry after the cooldown" >&2
          fi
        fi
      fi
    fi
  fi
}

# Pre-accept Codex's project-trust dialog for the exact working directory the
# user registered with agent-box. `--dangerously-bypass-approvals-and-sandbox`
# does NOT bypass this separate gate (verified against Codex 0.154.0), and a
# session with a kickoff prompt otherwise parks before the prompt runs.
#
# Do not edit config.toml with sed: it is user-owned TOML, Codex may be writing
# it at the same time, and a path is not safe to interpolate into a TOML table
# header. Use Codex's own config/value/write API instead. Its `projects` upsert
# accepts the path as a JSON object key, preserves every sibling project and
# publishes the file through Codex's normal config writer. A short-lived
# app-server is needed because the CLI exposes no config-write subcommand.
# Keep its stdin open until request 2 answers; closing the pipe immediately can
# make app-server exit after initialize without processing the queued write.
#
# The same short-lived app-server also registers the secret broker's MCP
# adapter (issue #922) when AGENT_BOX_SECRET_SOCKET is set - the unit exports
# it only when the broker is on, so it doubles as the enable flag exactly as
# it does for claude's ~/.claude.json entry. Unlike claude, Codex does NOT
# hand a stdio MCP server the session environment: it passes a short
# allowlist (HOME, PATH, ...) and nothing else (verified against Codex
# 0.165.0). Without `env_vars` the adapter would never see AGENT_BOX_PROFILE
# and would silently fall back to the box's default profile - the wrong
# secret scope. `env_vars` names variables to forward from the parent, so no
# value is written into config.toml.
#
# Best effort, like seed_claude_state: an old/broken Codex must still start and
# show its ordinary dialog rather than make the whole agent-box session fail.
# $1 = working directory, $2 = agent profile name (or empty), $3 = Codex bin.
seed_codex_state() {
  local wd=$1 profile=$2 bin=$3 cxhome init write mcpwrite pid out_fd in_fd line ok
  local deadline remaining want=1 got=0
  cxhome="$(resolve_codex_home "$profile" && printf x)"
  cxhome="${cxhome%x}"
  mkdir -p "$cxhome"
  init="$($JQ -cn \
    '{jsonrpc:"2.0", id:1, method:"initialize", params:{clientInfo:{name:"agent-box", version:"0"}}}')" \
    || return 0
  write="$($JQ -cn --arg wd "$wd" \
    '{jsonrpc:"2.0", id:2, method:"config/value/write", params:{keyPath:"projects", value:{($wd):{trust_level:"trusted"}}, mergeStrategy:"upsert"}}')" \
    || return 0
  mcpwrite=""
  if [ -n "${AGENT_BOX_SECRET_SOCKET:-}" ]; then
    mcpwrite="$($JQ -cn \
      '{jsonrpc:"2.0", id:3, method:"config/value/write", params:{keyPath:"mcp_servers", value:{"agent-box-secrets":{command:"agent-box-secrets-mcp", args:[], env_vars:["AGENT_BOX_PROFILE","AGENT_BOX_SECRET_SOCKET"]}}, mergeStrategy:"upsert"}}')" \
      || mcpwrite=""
    [ -z "$mcpwrite" ] || want=2
  fi

  coproc CODEX_CONFIG_WRITER {
    # The outer lifetime bound also bounds cleanup if app-server ignores the
    # SIGTERM below; timeout escalates to SIGKILL one second later.
    exec env CODEX_HOME="$cxhome" timeout --signal=TERM --kill-after=1s 7s \
      "$bin" app-server --listen stdio:// 2>/dev/null
  }
  pid="${CODEX_CONFIG_WRITER_PID:-}"
  out_fd="${CODEX_CONFIG_WRITER[0]:-}"
  in_fd="${CODEX_CONFIG_WRITER[1]:-}"
  ok=false
  if [ -n "$pid" ] && [ -n "$out_fd" ] && [ -n "$in_fd" ] \
       && printf '%s\n' "$init" "$write" ${mcpwrite:+"$mcpwrite"} >&"$in_fd"; then
    deadline=$((SECONDS + 5))
    while [ "$SECONDS" -lt "$deadline" ]; do
      remaining=$((deadline - SECONDS))
      IFS= read -r -t "$remaining" -u "$out_fd" line || break
      if $JQ -e '(.id == 2 or .id == 3) and .result.status == "ok"' \
           >/dev/null 2>&1 <<<"$line"; then
        got=$((got + 1))
        if [ "$got" -ge "$want" ]; then
          ok=true
          break
        fi
        continue
      fi
      $JQ -e '(.id == 2 or .id == 3) and .error != null' \
        >/dev/null 2>&1 <<<"$line" && break
    done
  fi
  [ -z "$pid" ] || kill "$pid" 2>/dev/null || :
  [ -z "$pid" ] || wait "$pid" 2>/dev/null || :
  [ "$ok" = true ] || echo \
    "session: could not seed Codex config for $wd (project trust, secrets MCP); Codex may ask interactively" >&2
}

# Keep the local-webhook a SESSION loads in step with the one the box PINS
# (issue #193). Two copies run here: the receiver daemon and the
# agent-box-webhook CLI run webhook.rev's store path, while a claude session
# loads claude's own plugin cache — and claude only refreshes that on an
# explicit `plugin update`. Drift there is invisible and expensive: a
# pre-0.10.0 peer names its IPC socket "<pid>.sock" instead of
# "<key>.<pid>.sock", which parses to no filter key, so the dispatch ownership
# brake sees no live session and one failing run spawns a hook session per CI
# event (#192). This box ran daemon 0.11.1 against a cache of 0.3.0 for nine
# days with no symptom.
#
# Session start is the only moment that can fix it: a session loads its
# interpreter once, so updating the cache under a RUNNING session does nothing
# (that case is what `agent-box-webhook status` reports). Deliberately narrow:
#
#   - Only when the cache is OLDER than the pin. A newer cache is normal —
#     claude tracks the marketplace's default branch, which moves ahead of
#     webhook.rev between pin bumps — and `claude plugin update` could not
#     install an older version anyway.
#   - Nothing installed yet: leave it. The seeded settings above make claude
#     clone the marketplace and install on first launch, and that lands on the
#     default branch, which is never older than the pin.
#   - Best effort. An offline box, a rate-limited marketplace or a claude that
#     changed its CLI must never keep a session from starting; the session
#     just starts with what it has, and says so.
sync_webhook_plugin() {
  script="${AGENT_BOX_WEBHOOK_PINNED_SCRIPT:-}"
  { [ -n "$script" ] && [ -r "$script" ]; } || return 0
  # Read the pinned VERSION with the shell alone: grep and sed are NOT on this
  # unit's PATH (see agentBaseTools), and pinning two more binaries through the
  # environment for one line would be worse than this loop.
  pinned=""
  while IFS= read -r line; do
    case "$line" in
      ("VERSION = '"*)
        pinned="${line#VERSION = \'}"; pinned="${pinned%%\'*}"; break ;;
    esac
  done < "$script"
  [ -n "$pinned" ] || return 0

  installed="$HOME/.claude/plugins/installed_plugins.json"
  [ -s "$installed" ] || return 0
  # The OLDEST installed copy across scopes: a project-scope install shadows
  # the user one, and the stalest is the one that can break the brake.
  have="$("$JQ" -r --arg ref "$WEBHOOK_PLUGIN_REF" \
            '[.plugins[$ref] // [] | .[] | .version // empty] | .[]' \
            "$installed" 2>/dev/null | sort -V | head -1)"
  [ -n "$have" ] || return 0
  [ "$have" = "$pinned" ] && return 0
  # sort -V puts the lower version first; if that is not $have, the cache is
  # already at or ahead of the pin and there is nothing to do.
  [ "$(printf '%s\n%s\n' "$have" "$pinned" | sort -V | head -1)" = "$have" ] || return 0

  # One attempt per pin per retry window. Without this, a box that cannot
  # reach GitHub would pay the timeout on every session start — and the
  # supervisor restarts a crashed session, so "every start" can mean a loop.
  marker="$HOME/.claude/plugins/.agent-box-plugin-sync"
  now="$(date +%s)"
  retry="${AGENT_BOX_WEBHOOK_SYNC_RETRY_S:-3600}"
  if [ -s "$marker" ]; then
    read -r mver mts _rest < "$marker" || true
    case "${mts:-x}" in (""|*[!0-9]*) mts=0 ;; esac
    if [ "${mver:-}" = "$pinned" ] && [ $((now - mts)) -lt "$retry" ]; then
      echo "local-webhook plugin: cache $have is older than the pinned $pinned;" \
           "last refresh attempt $((now - mts))s ago, not retrying yet (issue 193)" >&2
      return 0
    fi
  fi
  printf '%s %s\n' "$pinned" "$now" > "$marker"

  cbin="$(agent_bin claude)" || return 0
  echo "local-webhook plugin: cache $have is older than the pinned $pinned — refreshing" \
       "before this session starts, so its peer is visible to the dispatch brake (issue 193)" >&2
  if "$cbin" plugin marketplace update "$WEBHOOK_MARKETPLACE" >/dev/null 2>&1 \
       && "$cbin" plugin update "$WEBHOOK_PLUGIN_REF" >/dev/null 2>&1; then
    now_have="$("$JQ" -r --arg ref "$WEBHOOK_PLUGIN_REF" \
                  '[.plugins[$ref] // [] | .[] | .version // empty] | .[]' \
                  "$installed" 2>/dev/null | sort -V | head -1)"
    echo "local-webhook plugin: cache is now ${now_have:-unknown} (pinned $pinned)" >&2
  else
    echo "local-webhook plugin: could not refresh the cache (offline, or claude's plugin CLI" \
         "changed); this session starts on $have — 'agent-box-webhook status' will keep saying so" >&2
  fi
}

@@include:lib/agents.sh@@

# The box's own sources, on the box (issue #242). Backgrounded on purpose:
# the first run clones a repository over the network and no session may wait
# on that — a box whose egress is broken must still start its agents. Run
# through the env-exec wrapper so the fork step sees the user's GH_TOKEN,
# which lives in the env store and never in this unit's environment.
#
# Every start, not just the first: the script is idempotent (a `git
# rev-parse` when there is nothing to do) and this is also what re-parks the
# tree after an update moved the box past it. A crash-restart loop therefore
# costs one local git command per respawn, not a clone.
if [ -n "${AGENT_BOX_CHECKOUT_DIR:-}" ]; then
  "${AGENT_BOX_ENV_EXEC:?}" agent-box-checkout &
fi

# Deliver-once + resume bookkeeping. A session's kickoff prompt
# (initialPrompt) must fire on the FIRST spawn only; every later respawn
# (crash, clean exit, reboot, Spot stop→restart — all of which keep the
# on-disk transcript because /home is the persistent root EBS volume)
# must RESUME the prior transcript instead of redoing the task.
#
# That bookkeeping is the SUPERVISOR's own observation, and observations now
# live in a supervisor-owned side file rather than in sessions.json (issue
# #282). The registry is INTENT — what the operator asked for: name, agent,
# working directory, prompts, stopped — and five writers in three languages
# edit it, so a lost update there (issue #254) used to revert a long-running
# session to "never spawned": new id, kickoff prompt fired a second time,
# previous transcript orphaned. Intent cannot revert an observation it no
# longer carries.
#
# MIGRATION — this release writes BOTH. The side file is read first and the
# registry copy is the fallback, so a session that last spawned before this
# release keeps its id, as does the id `agent-box-session add` mints up
# front. The next release stops writing hasRun / boxSessionId / the cleared
# initialPrompt into the registry and drops the fallback read; that is what
# makes the supervisor a read-only consumer of sessions.json.
SESSION_STATE_DIR="$HOME/.local/state/agent-box/session"
# Per-session scratch dir, exported as TMPDIR into the session environment.
# The agent unit leaves TMPDIR unset, so `$TMPDIR/x` expanded to /x on a
# read-only root, and two sessions writing the same /tmp name overwrote each
# other. One dir per session name fixes both. It lives under the unit's
# PrivateTmp /tmp, so it is invisible outside the unit and goes with it on a
# restart. It is collision avoidance, not isolation: every session is the same
# Linux user. sweep_session_tmp removes the dir of a delisted session, which
# also covers a crashed hook session.
SESSION_TMP_DIR="/tmp/agent-box-session-tmp"
session_state_file() {
  # session_state_file NAME — the one place this script spells the path
  # (issue #284). The key is the session NAME for now, and a name is a
  # label rather than an identity: it is minted from a file that can be
  # stale, and it is meant to become editable. The key this should grow
  # into is one a harness mints — tmux #{session_id} plus the
  # AGENT_BOX_SESSION_ID this spawn puts in the pane environment for the
  # claim, and claude's transcript uuid / codex's rollout id for the
  # conversation — so every reader and writer goes through here and the
  # re-key is this function. `agent-box-session rm` carries the same
  # accessor under the same name, and the settings daemon has
  # session_state_path; the three must agree.
  printf '%s/%s.json\n' "$SESSION_STATE_DIR" "$1"
}

session_launch_id() {
  # session_launch_id SESSION — the id this session was last LAUNCHED with,
  # or empty when the supervisor has never recorded one.
  #
  # EAFP: attempt the read and handle the miss. Testing for the file first
  # would ask the kernel a question the read answers anyway, and the answer
  # would already be stale by the time we acted on it.
  _v="$($JQ -r '.launchSessionId // empty' "$(session_state_file "$1")" 2>/dev/null)" \
    || _v=""
  # Shape check on the way OUT, because this value reaches --resume, a
  # find -name pattern and this file's own writer.
  case "$_v" in
    (*[!0-9a-fA-F-]*) _v="" ;;
    (????????-????-????-????-????????????) ;;
    (*) _v="" ;;
  esac
  printf '%s' "$_v"
}

session_native_id() {
  # Exact native transcript behind a stable Agentbox name. Hibernation
  # refreshes this pointer immediately before stopping the runtime; ordinary
  # launches refresh it after a successful spawn.
  _v="$($JQ -r '.nativeSessionId // empty' "$(session_state_file "$1")" 2>/dev/null)" \
    || _v=""
  case "$_v" in
    (*[!0-9a-fA-F-]*) _v="" ;;
    (????????-????-????-????-????????????) ;;
    (*) _v="" ;;
  esac
  printf '%s' "$_v"
}

record_launch() {
  # record_launch SESSION BOXID - remember the id this spawn launched with,
  # so the next one resumes the same conversation. Preserve nativeSessionId:
  # it is the other half of the Agentbox-name -> harness-thread mapping used
  # to reactivate a hibernated runtime (issue #858).
  #
  # mktemp + rename, not a create-if-absent: a rotation legitimately CHANGES
  # the value, so the last writer must win. mktemp is the exclusive-creation
  # primitive (O_EXCL on a name nobody can guess) and the rename is what
  # keeps a reader from ever seeing half a document. Best effort throughout
  # — a failed write costs a re-derived id on the next spawn, never a crash.
  case "$2" in (*[!0-9a-fA-F-]*|"") return 0 ;; esac
  mkdir -p "$SESSION_STATE_DIR" 2>/dev/null || return 0
  _f="$(session_state_file "$1")"
  _t="$(mktemp "$_f.XXXXXX" 2>/dev/null)" || return 0
  if [ -r "$_f" ]; then
    $JQ --arg b "$2" \
      '(if type == "object" then . else {} end) | .launchSessionId = $b' \
      "$_f" > "$_t" 2>/dev/null || { rm -f "$_t"; return 0; }
  else
    $JQ -n --arg b "$2" '{launchSessionId: $b}' \
      > "$_t" 2>/dev/null || { rm -f "$_t"; return 0; }
  fi
  if [ -s "$_t" ]; then
    mv -f "$_t" "$_f" 2>/dev/null || rm -f "$_t"
  else
    rm -f "$_t"
  fi
}

record_native_session() {
  # record_native_session SESSION NATIVEID - publish the exact Claude UUID or
  # Codex rollout UUID behind the stable Agentbox name. The harness remains
  # the transcript authority; this sidecar is only the pointer needed to
  # resume it after the disposable runtime is hibernated.
  case "$2" in
    (*[!0-9a-fA-F-]*|"") return 0 ;;
    (????????-????-????-????-????????????) ;;
    (*) return 0 ;;
  esac
  mkdir -p "$SESSION_STATE_DIR" 2>/dev/null || return 0
  _f="$(session_state_file "$1")"
  _current="$($JQ -r '.nativeSessionId // empty' "$_f" 2>/dev/null)" || _current=""
  [ "$_current" != "$2" ] || return 0
  _t="$(mktemp "$_f.XXXXXX" 2>/dev/null)" || return 0
  if [ -r "$_f" ]; then
    $JQ --arg n "$2" \
      '(if type == "object" then . else {} end) | .nativeSessionId = $n' \
      "$_f" > "$_t" 2>/dev/null || { rm -f "$_t"; return 0; }
  else
    $JQ -n --arg n "$2" '{nativeSessionId: $n}' \
      > "$_t" 2>/dev/null || { rm -f "$_t"; return 0; }
  fi
  if [ -s "$_t" ]; then
    mv -f "$_t" "$_f" 2>/dev/null || rm -f "$_t"
  else
    rm -f "$_t"
  fi
}

session_gemini_id() {
  # Effective Gemini conversation id recorded for SESSION (from a consumed
  # --session-id / --session-file first launch or a startup-only rotation).
  _v="$($JQ -r '.geminiSessionId // empty' "$(session_state_file "$1")" 2>/dev/null)" \
    || _v=""
  case "$_v" in (*[!A-Za-z0-9_.:-]*|"") _v="" ;; esac
  printf '%s' "$_v"
}

record_gemini_session() {
  case "$2" in (*[!A-Za-z0-9_.:-]*|"") return 0 ;; esac
  mkdir -p "$SESSION_STATE_DIR" 2>/dev/null || return 0
  _f="$(session_state_file "$1")"
  _current="$($JQ -r '.geminiSessionId // empty' "$_f" 2>/dev/null)" || _current=""
  [ "$_current" != "$2" ] || return 0
  _t="$(mktemp "$_f.XXXXXX" 2>/dev/null)" || return 0
  if [ -r "$_f" ]; then
    $JQ --arg g "$2" \
      '(if type == "object" then . else {} end) | .geminiSessionId = $g' \
      "$_f" > "$_t" 2>/dev/null || { rm -f "$_t"; return 0; }
  else
    $JQ -n --arg g "$2" '{geminiSessionId: $g}' \
      > "$_t" 2>/dev/null || { rm -f "$_t"; return 0; }
  fi
  if [ -s "$_t" ]; then
    mv -f "$_t" "$_f" 2>/dev/null || rm -f "$_t"
  else
    rm -f "$_t"
  fi
}

session_gemini_import_alias() {
  _v="$($JQ -r '.geminiImportAlias // empty' "$(session_state_file "$1")" 2>/dev/null)" \
    || _v=""
  printf '%s' "$_v"
}

record_gemini_import_alias() {
  [ -n "${2:-}" ] || return 0
  mkdir -p "$SESSION_STATE_DIR" 2>/dev/null || return 0
  _f="$(session_state_file "$1")"
  _current="$($JQ -r '.geminiImportAlias // empty' "$_f" 2>/dev/null)" || _current=""
  [ "$_current" != "$2" ] || return 0
  _t="$(mktemp "$_f.XXXXXX" 2>/dev/null)" || return 0
  if [ -r "$_f" ]; then
    $JQ --arg a "$2" \
      '(if type == "object" then . else {} end) | .geminiImportAlias = $a' \
      "$_f" > "$_t" 2>/dev/null || { rm -f "$_t"; return 0; }
  else
    $JQ -n --arg a "$2" '{geminiImportAlias: $a}' \
      > "$_t" 2>/dev/null || { rm -f "$_t"; return 0; }
  fi
  if [ -s "$_t" ]; then
    mv -f "$_t" "$_f" 2>/dev/null || rm -f "$_t"
  else
    rm -f "$_t"
  fi
}

session_gemini_import_export_count() {
  _v="$($JQ -r 'if has("geminiImportExportCount") and (.geminiImportExportCount | type) == "number" then (.geminiImportExportCount | tostring) else empty end' "$(session_state_file "$1")" 2>/dev/null)" \
    || _v=""
  printf '%s' "$_v"
}

record_gemini_import_export_count() {
  case "${2:-}" in
    (*[!0-9]*|"") return 0 ;;
  esac
  mkdir -p "$SESSION_STATE_DIR" 2>/dev/null || return 0
  _f="$(session_state_file "$1")"
  _current="$($JQ -r 'if has("geminiImportExportCount") and (.geminiImportExportCount | type) == "number" then (.geminiImportExportCount | tostring) else empty end' "$_f" 2>/dev/null)" || _current=""
  [ "$_current" != "$2" ] || return 0
  _t="$(mktemp "$_f.XXXXXX" 2>/dev/null)" || return 0
  if [ -r "$_f" ]; then
    $JQ --argjson c "$2" \
      '(if type == "object" then . else {} end) | .geminiImportExportCount = $c' \
      "$_f" > "$_t" 2>/dev/null || { rm -f "$_t"; return 0; }
  else
    $JQ -n --argjson c "$2" '{geminiImportExportCount: $c}' \
      > "$_t" 2>/dev/null || { rm -f "$_t"; return 0; }
  fi
  if [ -s "$_t" ]; then
    mv -f "$_t" "$_f" 2>/dev/null || rm -f "$_t"
  else
    rm -f "$_t"
  fi
}

session_gemini_kickoff_id() {
  _v="$($JQ -r '.geminiKickoffId // empty' "$(session_state_file "$1")" 2>/dev/null)" \
    || _v=""
  printf '%s' "$_v"
}

record_gemini_kickoff_id() {
  # Atomically persist both geminiSessionId and geminiKickoffId in one sidecar
  # write so a replacement conversation and its pending kickoff pointer never
  # diverge across crashes or partial writes. Returns non-zero on failure.
  [ -n "${2:-}" ] || return 1
  mkdir -p "$SESSION_STATE_DIR" 2>/dev/null || return 1
  _f="$(session_state_file "$1")"
  _current_id="$($JQ -r '.geminiSessionId // empty' "$_f" 2>/dev/null)" || _current_id=""
  _current_k="$($JQ -r '.geminiKickoffId // empty' "$_f" 2>/dev/null)" || _current_k=""
  if [ "$_current_id" = "$2" ] && [ "$_current_k" = "$2" ]; then
    return 0
  fi
  _t="$(mktemp "$_f.XXXXXX" 2>/dev/null)" || return 1
  if [ -r "$_f" ]; then
    if $JQ --arg k "$2" \
         '(if type == "object" then . else {} end) | .geminiSessionId = $k | .geminiKickoffId = $k' \
         "$_f" > "$_t" 2>/dev/null; then
      if [ ! -s "$_t" ]; then
        [ -f "$_f" ] && [ ! -L "$_f" ] || { rm -f "$_t"; return 1; }
        $JQ -n --arg k "$2" '{geminiSessionId: $k, geminiKickoffId: $k}' \
          > "$_t" 2>/dev/null || { rm -f "$_t"; return 1; }
      fi
    else
      _jq_rc=0
      $JQ empty "$_f" >/dev/null 2>&1 || _jq_rc=$?
      if [ "$_jq_rc" -eq 4 ] || [ "$_jq_rc" -eq 5 ]; then
        [ -f "$_f" ] && [ ! -L "$_f" ] || { rm -f "$_t"; return 1; }
        mv -f "$_f" "${_f}.corrupt.$$" 2>/dev/null || { rm -f "$_t"; return 1; }
        $JQ -n --arg k "$2" '{geminiSessionId: $k, geminiKickoffId: $k}' \
          > "$_t" 2>/dev/null || { rm -f "$_t"; return 1; }
      else
        rm -f "$_t"
        return 1
      fi
    fi
  else
    $JQ -n --arg k "$2" '{geminiSessionId: $k, geminiKickoffId: $k}' \
      > "$_t" 2>/dev/null || { rm -f "$_t"; return 1; }
  fi
  if [ -s "$_t" ] && mv -f "$_t" "$_f" 2>/dev/null; then
    return 0
  fi
  rm -f "$_t"
  return 1
}

clear_gemini_kickoff_id() {
  _f="$(session_state_file "$1")"
  [ -r "$_f" ] || return 0
  _current="$($JQ -r '.geminiKickoffId // empty' "$_f" 2>/dev/null)" || _current=""
  [ -n "$_current" ] || return 0
  _t="$(mktemp "$_f.XXXXXX" 2>/dev/null)" || return 0
  $JQ '(if type == "object" then . else {} end) | del(.geminiKickoffId)' \
    "$_f" > "$_t" 2>/dev/null || { rm -f "$_t"; return 0; }
  if [ -s "$_t" ]; then
    mv -f "$_t" "$_f" 2>/dev/null || rm -f "$_t"
  else
    rm -f "$_t"
  fi
}

session_gemini_worktree_path() {
  _v="$($JQ -r '.geminiWorktreePath // empty' "$(session_state_file "$1")" 2>/dev/null)" \
    || _v=""
  printf '%s' "$_v"
}

record_gemini_worktree_path() {
  [ -n "${2:-}" ] || return 0
  mkdir -p "$SESSION_STATE_DIR" 2>/dev/null || return 0
  _f="$(session_state_file "$1")"
  _current="$($JQ -r '.geminiWorktreePath // empty' "$_f" 2>/dev/null)" || _current=""
  [ "$_current" != "$2" ] || return 0
  _t="$(mktemp "$_f.XXXXXX" 2>/dev/null)" || return 0
  if [ -r "$_f" ]; then
    $JQ --arg w "$2" \
      '(if type == "object" then . else {} end) | .geminiWorktreePath = $w' \
      "$_f" > "$_t" 2>/dev/null || { rm -f "$_t"; return 0; }
  else
    $JQ -n --arg w "$2" '{geminiWorktreePath: $w}' \
      > "$_t" 2>/dev/null || { rm -f "$_t"; return 0; }
  fi
  if [ -s "$_t" ]; then
    mv -f "$_t" "$_f" 2>/dev/null || rm -f "$_t"
  else
    rm -f "$_t"
  fi
}

mark_started() {
  # mark_started SESSION BOXID [keep_prompt] — the MIGRATION copy of what
  # record_launch just wrote (issue #282): hasRun and boxSessionId in the
  # registry, plus clearing the consumed kickoff prompt unless `keep_prompt`
  # is passed (used while a Gemini --session-file import has not yet created
  # its transcript on disk so a failed import keeps initialPrompt retryable).
  #
  # Best-effort; a failed rewrite just means the prompt re-fires next spawn,
  # never a crash. Read and rename happen under the registry lock (issue
  # #254); the caller normally holds it already, and registry_lock nests.
  #
  # `has` first, because this must only ever UPDATE: jq's `|=` on a missing
  # key CREATES it (verified), so a session deleted while this spawn was
  # preparing came back as a stub {hasRun, boxSessionId, initialPrompt} that
  # the reconcile loop then started forever — a session nothing kills,
  # because no delete path knows it exists. That is the resurrect half of
  # #254; the lock is the lost-update half.
  #
  # jq's stderr is dropped rather than journalled: this runs on every spawn of
  # every session, so a registry the box cannot parse would repeat the same
  # line every two seconds, and the reconcile loop already carries on without
  # it.
  if [ "${3:-}" = keep_prompt ]; then
    registry_edit --arg s "$1" --arg b "$2" \
      'if .sessions | has($s)
       then (.sessions[$s]) |= (.hasRun = true | .boxSessionId = $b)
       else . end' 2>/dev/null
  else
    registry_edit --arg s "$1" --arg b "$2" \
      'if .sessions | has($s)
       then (.sessions[$s]) |= (.hasRun = true | .boxSessionId = $b | .initialPrompt = null)
       else . end' 2>/dev/null
  fi
}

claude_has_transcript() {
  # True when Claude has a saved conversation for this session id, so we
  # can safely --resume it; else the caller starts fresh with --session-id
  # (same id) instead of erroring on an unknown --resume target.
  [ -n "$1" ] || return 1
  $FIND "$HOME"/.claude/projects -maxdepth 3 -name "$1.jsonl" 2>/dev/null \
    | $GREP -q .
}

gemini_project_chats_dir() {
  # Resolve the chats directory Gemini CLI 0.47.0 uses for working directory $1
  # under effective Gemini home ${2:-$HOME}:
  #   1. $gemhome/.gemini/projects.json -> .projects[$wd] (slug shortId),
  #      verifying tmp/<slug>/.project_root ownership when the marker exists
  #      (matching Gemini CLI's ProjectRegistry.verifySlugOwnership)
  #   2. $gemhome/.gemini/tmp/*/.project_root matching $wd
  #   3. legacy sha256($wd) directory under $gemhome/.gemini/tmp/<hash>/chats
  # Prints nothing when no project directory exists for $1 yet, so a session in
  # project A never reads or resumes a transcript from project B.
  _gpcd_wd="${1:-}"
  _gpcd_home="${2:-$HOME}"
  _gpcd_gdir="$_gpcd_home/.gemini"
  [ -n "$_gpcd_wd" ] && [ -d "$_gpcd_gdir/tmp" ] || return 0
  _gpcd_norm="${_gpcd_wd%/}"
  [ -n "$_gpcd_norm" ] || _gpcd_norm="/"
  _gpcd_real="$(readlink -f "$_gpcd_norm" 2>/dev/null)" || _gpcd_real="$_gpcd_norm"

  _gpcd_matches() {
    _gm_val="${1:-}"
    _gm_val="${_gm_val#"${_gm_val%%[![:space:]]*}"}"
    _gm_val="${_gm_val%"${_gm_val##*[![:space:]]}"}"
    _gm_val="${_gm_val%/}"
    [ -n "$_gm_val" ] || _gm_val="/"
    if [ "$_gm_val" = "$_gpcd_norm" ] || [ "$_gm_val" = "$_gpcd_real" ]; then
      return 0
    fi
    _gm_real="$(readlink -f "$_gm_val" 2>/dev/null)" || _gm_real=""
    [ -n "$_gm_real" ] && { [ "$_gm_real" = "$_gpcd_norm" ] || [ "$_gm_real" = "$_gpcd_real" ]; }
  }

  _gpcd_slug_owned() {
    _gso_slug="${1:-}"
    [ -n "$_gso_slug" ] || return 1
    for _gso_base in tmp history; do
      _gso_marker="$_gpcd_gdir/$_gso_base/$_gso_slug/.project_root"
      if [ -e "$_gso_marker" ] || [ -L "$_gso_marker" ]; then
        if [ -r "$_gso_marker" ]; then
          _gso_mval="$(cat "$_gso_marker" 2>/dev/null && printf x)" || _gso_mval=""
          _gso_mval="${_gso_mval%x}"
          if [ -z "$_gso_mval" ] || ! _gpcd_matches "$_gso_mval"; then
            return 1
          fi
        else
          return 1
        fi
      fi
    done
    return 0
  }

  if [ -r "$_gpcd_gdir/projects.json" ]; then
    _gpcd_id="$($JQ -r --arg a "$_gpcd_norm" --arg b "$_gpcd_real" '
      (.projects // {}) | if type == "object" then (.[$a] // .[$b] // empty) else empty end
    ' "$_gpcd_gdir/projects.json" 2>/dev/null)" || _gpcd_id=""
    case "$_gpcd_id" in
      (*[!a-z0-9-]*|"") _gpcd_id="" ;;
    esac
    if [ -n "$_gpcd_id" ] && _gpcd_slug_owned "$_gpcd_id" && [ -d "$_gpcd_gdir/tmp/$_gpcd_id/chats" ]; then
      printf '%s' "$_gpcd_gdir/tmp/$_gpcd_id/chats"
      return 0
    fi
  fi

  for _gpcd_base in tmp history; do
    for _gpcd_pr in "$_gpcd_gdir/$_gpcd_base"/*/.project_root; do
      [ -r "$_gpcd_pr" ] || continue
      _gpcd_val="$(cat "$_gpcd_pr" 2>/dev/null && printf x)" || continue
      _gpcd_val="${_gpcd_val%x}"
      [ -n "$_gpcd_val" ] || continue
      if _gpcd_matches "$_gpcd_val"; then
        _gpcd_slug="${_gpcd_pr%/.project_root}"
        _gpcd_slug="${_gpcd_slug##*/}"
        if _gpcd_slug_owned "$_gpcd_slug"; then
          _gpcd_cand="$_gpcd_gdir/tmp/$_gpcd_slug/chats"
          if [ -d "$_gpcd_cand" ]; then
            printf '%s' "$_gpcd_cand"
            return 0
          fi
        fi
      fi
    done
  done

  if command -v sha256sum >/dev/null 2>&1; then
    for _gpcd_p in "$_gpcd_norm" "$_gpcd_real"; do
      _gpcd_hash="$(printf '%s' "$_gpcd_p" | sha256sum | cut -d' ' -f1)"
      if [ -n "$_gpcd_hash" ] && _gpcd_slug_owned "$_gpcd_hash" && [ -d "$_gpcd_gdir/tmp/$_gpcd_hash/chats" ]; then
        printf '%s' "$_gpcd_gdir/tmp/$_gpcd_hash/chats"
        return 0
      fi
    done
  fi
}

gemini_worktree_project_root() {
  # Resolve the git repository root Gemini CLI 0.47.0 uses for --worktree
  # (dirname of `git rev-parse --git-common-dir`, falling back to $1).
  _gwpr_wd="${1:-}"
  [ -n "$_gwpr_wd" ] || return 0
  if command -v git >/dev/null 2>&1; then
    _gwpr_common="$(git -C "$_gwpr_wd" rev-parse --git-common-dir 2>/dev/null)" || _gwpr_common=""
    if [ -n "$_gwpr_common" ]; then
      case "$_gwpr_common" in
        (/*) _gwpr_abs="$_gwpr_common" ;;
        (*) _gwpr_abs="${_gwpr_wd%/}/$_gwpr_common" ;;
      esac
      _gwpr_abs="$(readlink -f "$_gwpr_abs" 2>/dev/null || printf '%s' "$_gwpr_abs")"
      dirname "$_gwpr_abs"
      return 0
    fi
  fi
  printf '%s' "${_gwpr_wd%/}"
}

gemini_find_worktree_wd() {
  # Recovery helper for an unrecorded legacy unnamed --worktree session:
  # locate a Gemini worktree directory under <projectRoot>/.gemini/worktrees/*
  # whose Gemini project chats directory holds session ID or import alias $4
  # (mode $3: "id" or "import"). Resolves relative GEMINI_CLI_HOME against each
  # candidate worktree directory when $1 is empty (using profile $5 and pane
  # TMPDIR $6). Prints the worktree path ONLY when uniquely matched (count == 1)
  # so ambiguous sessions with duplicate explicit IDs never steal a sibling's
  # worktree or conversation.
  _gfww_fixed_home="${1:-}"
  _gfww_root="${2:-}"
  _gfww_mode="${3:-id}"
  _gfww_needle="${4:-}"
  _gfww_profile="${5:-}"
  _gfww_tmp="${6:-}"
  [ -n "$_gfww_root" ] && [ -n "$_gfww_needle" ] || return 0
  _gfww_base="${_gfww_root%/}/.gemini/worktrees"
  _gfww_base_real="$(readlink -f "$_gfww_base" 2>/dev/null || printf '%s' "$_gfww_base")"

  _gfww_nl=$'\n'
  _gfww_cands=""
  _gfww_seen_reals=""
  _gfww_add_cand() {
    _gac="${1:-}"
    _gac="${_gac#"${_gac%%[![:space:]]*}"}"
    _gac="${_gac%"${_gac##*[![:space:]]}"}"
    _gac="${_gac%/}"
    [ -n "$_gac" ] || return 0
    _gac_real="$(readlink -f "$_gac" 2>/dev/null || printf '%s' "$_gac")"
    _gac_real="${_gac_real%/}"
    [ -n "$_gac_real" ] || _gac_real="/"
    case "$_gac" in
      ("$_gfww_base"/*|"$_gfww_base_real"/*) ;;
      (*)
        case "$_gac_real" in
          ("$_gfww_base"/*|"$_gfww_base_real"/*) ;;
          (*) return 0 ;;
        esac
        ;;
    esac
    case "${_gfww_nl}${_gfww_seen_reals}" in
      (*"${_gfww_nl}${_gac_real}${_gfww_nl}"*) return 0 ;;
    esac
    _gfww_seen_reals="${_gfww_seen_reals}${_gac_real}${_gfww_nl}"
    _gfww_cands="${_gfww_cands}${_gac}${_gfww_nl}"
  }

  if [ -n "$_gfww_fixed_home" ]; then
    _gfww_scan_home="$_gfww_fixed_home"
  else
    _gfww_scan_home="$(resolve_gemini_home "$_gfww_profile" "$_gfww_root" "$_gfww_tmp" && printf x)"
    _gfww_scan_home="${_gfww_scan_home%x}"
  fi
  _gfww_gdir="$_gfww_scan_home/.gemini"
  if [ -d "$_gfww_gdir" ]; then
    for _gfww_sub in tmp history; do
      for _gfww_pr in "$_gfww_gdir/$_gfww_sub"/*/.project_root; do
        [ -r "$_gfww_pr" ] || continue
        _gfww_v=""
        IFS= read -r _gfww_v < "$_gfww_pr" 2>/dev/null || [ -n "$_gfww_v" ] || continue
        _gfww_add_cand "$_gfww_v"
      done
    done
    if [ -r "$_gfww_gdir/projects.json" ]; then
      while IFS= read -r _gfww_k; do
        [ -n "$_gfww_k" ] || continue
        _gfww_add_cand "$_gfww_k"
      done < <($JQ -r '(.projects // {}) | if type == "object" then keys[] else empty end' \
        "$_gfww_gdir/projects.json" 2>/dev/null)
    fi
  fi
  if [ -d "$_gfww_base" ]; then
    for _gfww_d in "$_gfww_base"/*; do
      [ -d "$_gfww_d" ] || continue
      _gfww_add_cand "$_gfww_d"
    done
  fi

  [ -n "$_gfww_cands" ] || return 0
  _gfww_match=""
  _gfww_hits=0
  while IFS= read -r _gfww_cand; do
    [ -n "$_gfww_cand" ] || continue
    if [ -n "$_gfww_fixed_home" ]; then
      _gfww_chome="$_gfww_fixed_home"
    else
      _gfww_chome="$(resolve_gemini_home "$_gfww_profile" "$_gfww_cand" "$_gfww_tmp" && printf x)"
      _gfww_chome="${_gfww_chome%x}"
    fi
    if [ "$_gfww_mode" = import ]; then
      _gfww_hit="$(gemini_find_imported_id "$_gfww_needle" "$_gfww_chome" "$_gfww_cand")"
      if [ -n "$_gfww_hit" ]; then
        _gfww_match="$_gfww_cand"
        _gfww_hits=$((_gfww_hits + 1))
      fi
    else
      _gfww_st="$(gemini_transcript_state "$_gfww_needle" "$_gfww_chome" "$_gfww_cand")"
      if [ "$_gfww_st" != missing ]; then
        _gfww_match="$_gfww_cand"
        _gfww_hits=$((_gfww_hits + 1))
      fi
    fi
  done < <(printf '%s' "$_gfww_cands")
  if [ "$_gfww_hits" -eq 1 ]; then
    printf '%s' "$_gfww_match"
  fi
}

gemini_transcript_state() {
  # Classify Gemini CLI's on-disk transcript state for session id $1 under
  # effective Gemini home ${2:-$HOME} and optional working directory ${3:-}:
  #   resumable - a non-subagent transcript carries real conversational content
  #               after replaying JSONL updates ($rewindTo, $set, message
  #               upserts) matching Gemini CLI 0.47.0's loadConversationRecord,
  #               partToString({verbose:true}), and isResumableMessageRecord +
  #               isIgnoredUserContent.
  #   empty     - a file with `sessionId == $1` exists on disk in this project
  #               (startup-only, rewound-to-empty, command-only, internal-
  #               context-only, or subagent), so Gemini rejects BOTH `--resume`
  #               AND `--session-id` for `$1`.
  #   missing   - no file with `sessionId == $1` exists in this project.
  [ -n "${1:-}" ] || { printf 'missing'; return 0; }
  _gts_home="${2:-$HOME}"
  _gts_wd="${3:-}"
  if [ -n "$_gts_wd" ]; then
    _gts_chats="$(gemini_project_chats_dir "$_gts_wd" "$_gts_home")"
    [ -n "$_gts_chats" ] && [ -d "$_gts_chats" ] || { printf 'missing'; return 0; }
  else
    _gts_chats="$_gts_home/.gemini/tmp"
    [ -d "$_gts_chats" ] || { printf 'missing'; return 0; }
  fi
  _gts_short="${1:0:8}"
  case "$_gts_short" in
    (*[\*\?\[\\]*|"") _gts_pat="session-*" ;;
    (*) _gts_pat="session-*-${_gts_short}" ;;
  esac
  _gts_jq='
    def part_item_text:
      if type == "string" then .
      elif type == "object" then
        if has("videoMetadata") and .videoMetadata != null then "[Video Metadata]"
        elif has("thought") and .thought != null then ("[Thought: " + (.thought | tostring) + "]")
        elif has("codeExecutionResult") and .codeExecutionResult != null then "[Code Execution Result]"
        elif has("executableCode") and .executableCode != null then "[Executable Code]"
        elif has("fileData") and .fileData != null then "[File Data]"
        elif has("functionCall") and .functionCall != null then "[Function Call]"
        elif has("functionResponse") and .functionResponse != null then "[Function Response]"
        elif has("inlineData") and .inlineData != null then "[Inline Data]"
        elif (.text | type) == "string" then .text
        else ""
        end
      else ""
      end;
    def part_text:
      if type == "array" then (map(part_item_text) | join(""))
      else part_item_text
      end;
    def trim: gsub("^\\s+|\\s+$"; "");
    def ignored_user:
      (length == 0)
      or startswith("/")
      or startswith("?")
      or startswith("<session_context>")
      or startswith("<hook_context>");
    def resumable_msg:
      if .type == "user" then
        ((.content // "" | part_text | trim) | ignored_user | not)
      elif .type == "gemini" then
        (((.content // "" | part_text | trim) | length) > 0)
        or ((.toolCalls // [] | length) > 0)
        or ((.thoughts // [] | length) > 0)
      else false
      end;
    def rebuild_idx:
      .msgs as $m
      | .idx = (reduce range(0; ($m | length)) as $i ({}; .[$m[$i].id] = $i));
    if $is_jsonl == "1" then
      (reduce .[] as $rec (
        {meta: {}, msgs: [], idx: {}};
        if ($rec | has("$rewindTo") and (."$rewindTo" | type) == "string") then
          ($rec."$rewindTo") as $rid
          | (.idx[$rid] // null) as $pos
          | if $pos != null then (.msgs = .msgs[:$pos] | rebuild_idx)
            else (.msgs = [] | .idx = {})
            end
        elif ($rec | has("id") and (.id | type) == "string") then
          (.idx[$rec.id] // null) as $pos
          | if $pos != null then .msgs[$pos] = $rec
            else (.idx[$rec.id] = (.msgs | length) | .msgs += [$rec])
            end
        elif ($rec | has("$set") and (."$set" | type) == "object") then
          .meta = (.meta + $rec."$set")
          | if ($rec."$set" | has("messages") and (.messages | type) == "array") then
              (.msgs = [ $rec."$set".messages[] | select(type == "object" and has("id") and (.id | type) == "string") ] | rebuild_idx)
            else .
            end
        elif ($rec | has("sessionId") and (.sessionId | type) == "string") then
          .meta = (.meta + $rec)
          | if ($rec | has("messages") and (.messages | type) == "array") then
              (.msgs = [ $rec.messages[] | select(type == "object" and has("id") and (.id | type) == "string") ] | rebuild_idx)
            else .
            end
        else .
        end
      )) as $state
      | if ($state.meta.sessionId // "") != $id then "none"
        elif ($state.meta.kind // "") == "subagent" then "empty"
        elif ($state.msgs | any(resumable_msg)) then "resumable"
        else "empty"
        end
    else
      if length == 0 or (.[0] | type != "object") or (.[0].sessionId // "") != $id then
        "none"
      elif (.[0].kind // "") == "subagent" then
        "empty"
      else
        (.[0].messages // [] | if type == "array" then . else [] end) as $msgs
        | if ($msgs | any(resumable_msg)) then "resumable" else "empty" end
      end
    end
  '
  _gts_found_empty=false
  if [ -n "$_gts_wd" ]; then
    _gts_find_args=("$_gts_chats" -maxdepth 1 \( -name "${_gts_pat}.json" -o -name "${_gts_pat}.jsonl" \))
  else
    _gts_find_args=("$_gts_chats" -maxdepth 3 -path '*/chats/session-*' \( -name "${_gts_pat}.json" -o -name "${_gts_pat}.jsonl" \))
  fi
  while IFS= read -r _gts_file; do
    [ -n "$_gts_file" ] || continue
    case "$_gts_file" in
      (*.jsonl)
        _gts_res="$($JQ -Rrs --arg id "$1" --arg is_jsonl 1 \
          "[ split(\"\\n\")[] | select(length > 0) | fromjson? | select(type == \"object\") ] | $_gts_jq" \
          "$_gts_file" 2>/dev/null)" || _gts_res="none"
        ;;
      (*)
        _gts_res="$($JQ -sr --arg id "$1" --arg is_jsonl 0 "$_gts_jq" \
          "$_gts_file" 2>/dev/null)" || _gts_res="none"
        ;;
    esac
    if [ "$_gts_res" = resumable ]; then
      printf 'resumable'
      return 0
    elif [ "$_gts_res" = empty ]; then
      _gts_found_empty=true
    fi
  done < <($FIND -H "${_gts_find_args[@]}" 2>/dev/null)
  if [ "$_gts_found_empty" = true ]; then
    printf 'empty'
  else
    printf 'missing'
  fi
}

gemini_find_imported_id() {
  # Find the Gemini sessionId created by importing the per-session alias path
  # $1 under effective Gemini home ${2:-$HOME} and optional working directory
  # ${3:-}. Each session passes a unique symlink alias to `--session-file`, so
  # Gemini's "Imported session from <alias>" info message binds the created
  # transcript strictly to the owning session even across overlapping launches.
  _gfi_alias="${1:-}"
  _gfi_home="${2:-$HOME}"
  _gfi_wd="${3:-}"
  [ -n "$_gfi_alias" ] || return 0
  if [ -n "$_gfi_wd" ]; then
    _gfi_chats="$(gemini_project_chats_dir "$_gfi_wd" "$_gfi_home")"
    [ -n "$_gfi_chats" ] && [ -d "$_gfi_chats" ] || return 0
    _gfi_find_args=("$_gfi_chats" -maxdepth 1 -name 'session-*.jsonl')
  else
    _gfi_chats="$_gfi_home/.gemini/tmp"
    [ -d "$_gfi_chats" ] || return 0
    _gfi_find_args=("$_gfi_chats" -maxdepth 3 -path '*/chats/session-*.jsonl')
  fi
  _gfi_rows=""
  while IFS= read -r _gfi_file; do
    [ -n "$_gfi_file" ] || continue
    _gfi_pair="$($JQ -Rrs --arg sf "$_gfi_alias" '
      [ split("\n")[] | select(length > 0) | fromjson? | select(type == "object") ]
      | if length > 1
           and (.[0].sessionId | type) == "string"
           and (.[0].sessionId | length) > 0
           and (.[1:] | any(.type == "info" and .content == ("Imported session from " + $sf)))
        then ((.[0].startTime // "~") + "\t" + .[0].sessionId)
        else empty
        end
    ' "$_gfi_file" 2>/dev/null)" || _gfi_pair=""
    if [ -n "$_gfi_pair" ]; then
      _gfi_bn="${_gfi_file##*/}"
      _gfi_st="${_gfi_pair%%$'\t'*}"
      _gfi_id="${_gfi_pair#*$'\t'}"
      _gfi_rows="${_gfi_rows}${_gfi_st}"$'\t'"${_gfi_bn}"$'\t'"${_gfi_id}"$'\n'
    fi
  done < <($FIND -H "${_gfi_find_args[@]}" 2>/dev/null)
  [ -n "$_gfi_rows" ] || return 0
  printf '%s' "$_gfi_rows" | LC_ALL=C sort -t $'\t' -k1,1 -k2,2 | head -n1 | cut -f3
}

gemini_export_message_count() {
  # Count the exported user/gemini messages (matching Gemini CLI 0.47.0's
  # gemini.tsx import filter and loadConversationRecord ID deduplication) that
  # Gemini writes immediately after its "Imported session from <alias>" marker.
  # Detects legacy JSON vs JSONL from record content rather than filename suffix
  # and emits nothing when the format is unrecognized.
  _gemc_file="${1:-}"
  [ -n "$_gemc_file" ] && [ -r "$_gemc_file" ] || return 0
  $JQ -Rrs '
    def rebuild_idx:
      .msgs as $m
      | .idx = (reduce range(0; ($m | length)) as $i ({}; .[$m[$i].id] = $i));
    def count_legacy:
      if (type == "object") and (.messages | type) == "array" then
        (reduce (.messages[]
          | select(type == "object"
            and (.type == "user" or .type == "gemini")
            and has("content")
            and has("id") and (.id | type) == "string")) as $rec (
          {msgs: [], idx: {}};
          (.idx[$rec.id] // null) as $pos
          | if $pos != null then .msgs[$pos] = $rec
            else (.idx[$rec.id] = (.msgs | length) | .msgs += [$rec])
            end
        ) | .msgs | length)
      else empty
      end;
    (try fromjson catch null) as $whole
    | if ($whole | type) == "object" and ($whole.messages | type) == "array" then
        ($whole | count_legacy)
      else
        [ split("\n")[] | select(length > 0) | fromjson? | select(type == "object") ] as $recs
        | if ($recs | length) == 0 then empty
          elif ($recs | any(has("sessionId") or has("id") or has("$set") or has("$rewindTo"))) then
            (reduce $recs[] as $rec (
              {msgs: [], idx: {}};
              if ($rec | has("$rewindTo") and (."$rewindTo" | type) == "string") then
                ($rec."$rewindTo") as $rid
                | (.idx[$rid] // null) as $pos
                | if $pos != null then (.msgs = .msgs[:$pos] | rebuild_idx)
                  else (.msgs = [] | .idx = {})
                  end
              elif ($rec | has("id") and (.id | type) == "string") then
                (.idx[$rec.id] // null) as $pos
                | if $pos != null then .msgs[$pos] = $rec
                  else (.idx[$rec.id] = (.msgs | length) | .msgs += [$rec])
                  end
              elif ($rec | has("$set") and (."$set" | type) == "object") then
                if ($rec."$set" | has("messages") and (.messages | type) == "array") then
                  (.msgs = [ $rec."$set".messages[] | select(type == "object" and has("id") and (.id | type) == "string") ] | rebuild_idx)
                else .
                end
              elif ($rec | has("sessionId") and (.sessionId | type) == "string") then
                if ($rec | has("messages") and (.messages | type) == "array") then
                  (.msgs = [ $rec.messages[] | select(type == "object" and has("id") and (.id | type) == "string") ] | rebuild_idx)
                else .
                end
              else .
              end
            ))
            | [ .msgs[] | select((.type == "user" or .type == "gemini") and has("content")) ] | length
          else empty
          end
      end
  ' "$_gemc_file" 2>/dev/null || :
}

gemini_import_kickoff_accepted() {
  # True (exit 0) when kickoff prompt $3 was accepted on conversation $1 under
  # effective Gemini home $4 and project working directory $5.
  # When import alias $2 is nonempty, Gemini writes the import marker BEFORE
  # the $6 exported turns, so only new turns after ($imp_idx + 1 + $exp_count)
  # can count as kickoff acceptance. When $2 is empty (e.g. a replacement
  # conversation created after rotating an empty import), any user turn in $1
  # matching $3 counts. Compares displayContent when present (for expanded
  # @file references) and falls back to content otherwise.
  _gika_id="${1:-}"
  _gika_alias="${2:-}"
  _gika_ip="${3:-}"
  _gika_home="${4:-$HOME}"
  _gika_wd="${5:-}"
  _gika_exp="${6:-0}"
  case "$_gika_exp" in
    (*[!0-9]*|"") _gika_exp=0 ;;
  esac
  [ -n "$_gika_ip" ] || return 0
  [ -n "$_gika_id" ] && [ -n "$_gika_wd" ] || return 1
  _gika_chats="$(gemini_project_chats_dir "$_gika_wd" "$_gika_home")"
  [ -n "$_gika_chats" ] && [ -d "$_gika_chats" ] || return 1
  _gika_short="${_gika_id:0:8}"
  case "$_gika_short" in
    (*[\*\?\[\\]*|"") _gika_pat="session-*" ;;
    (*) _gika_pat="session-*-${_gika_short}" ;;
  esac
  while IFS= read -r _gika_file; do
    [ -n "$_gika_file" ] || continue
    if $JQ -Rrs -e --arg id "$_gika_id" --arg sf "$_gika_alias" --arg ip "$_gika_ip" --argjson exp "$_gika_exp" '
      def part_item_text:
        if type == "string" then .
        elif type == "object" and (.text | type) == "string" then .text
        else ""
        end;
      def part_text:
        if type == "array" then (map(part_item_text) | join(""))
        else part_item_text
        end;
      def trim: gsub("^\\s+|\\s+$"; "");
      def matches_kickoff:
        .type == "user"
        and (((.displayContent // .content // "") | part_text | trim) == ($ip | trim));
      def rebuild_idx:
        .msgs as $m
        | .idx = (reduce range(0; ($m | length)) as $i ({}; .[$m[$i].id] = $i));
      [ split("\n")[] | select(length > 0) | fromjson? | select(type == "object") ]
      | (reduce .[] as $rec (
          {meta: {}, msgs: [], idx: {}};
          if ($rec | has("$rewindTo") and (."$rewindTo" | type) == "string") then
            ($rec."$rewindTo") as $rid
            | (.idx[$rid] // null) as $pos
            | if $pos != null then (.msgs = .msgs[:$pos] | rebuild_idx)
              else (.msgs = [] | .idx = {})
              end
          elif ($rec | has("id") and (.id | type) == "string") then
            (.idx[$rec.id] // null) as $pos
            | if $pos != null then .msgs[$pos] = $rec
              else (.idx[$rec.id] = (.msgs | length) | .msgs += [$rec])
              end
          elif ($rec | has("$set") and (."$set" | type) == "object") then
            .meta = (.meta + $rec."$set")
            | if ($rec."$set" | has("messages") and (.messages | type) == "array") then
                (.msgs = [ $rec."$set".messages[] | select(type == "object" and has("id") and (.id | type) == "string") ] | rebuild_idx)
              else .
              end
          elif ($rec | has("sessionId") and (.sessionId | type) == "string") then
            .meta = (.meta + $rec)
            | if ($rec | has("messages") and (.messages | type) == "array") then
                (.msgs = [ $rec.messages[] | select(type == "object" and has("id") and (.id | type) == "string") ] | rebuild_idx)
              else .
              end
          else .
          end
        )) as $state
      | ($state.meta.sessionId // "") == $id
      and (
        if ($sf | length) > 0 then
          ($state.msgs | to_entries | map(select(.value.type == "info" and .value.content == ("Imported session from " + $sf))) | last | .key // null) as $imp_idx
          | $imp_idx != null
          and ($state.msgs[($imp_idx + 1 + $exp):] | any(matches_kickoff))
        else
          ($state.msgs | any(matches_kickoff))
        end
      )
    ' "$_gika_file" >/dev/null 2>&1; then
      return 0
    fi
  done < <($FIND -H "$_gika_chats" -maxdepth 1 -name "${_gika_pat}.jsonl" 2>/dev/null)
  return 1
}

gemini_mint_uuid() {
  _gmu=""
  if [ -r /proc/sys/kernel/random/uuid ]; then
    read -r _gmu < /proc/sys/kernel/random/uuid || _gmu=""
  fi
  printf '%s' "$_gmu"
}

gemini_prepare_cmd() {
  # Build the Gemini CLI launch command into `cmd` (mutating `bid`, `rotated`,
  # `gemhome`, `gemini_record_id`, `gemini_record_import_alias`,
  # `gemini_record_import_export_count`, `gemini_record_kickoff_id`,
  # `gemini_clear_kickoff_id`, `gemini_record_worktree_path`, `gemini_pane_wd`,
  # `gemini_defer_global_guide`, `gemini_import_pending`,
  # `gemini_kickoff_pending`, `gemini_import_confirmed` when needed). Separated
  # into a function so selector parsing, approval-mode deduplication,
  # per-session --session-file aliasing, retryable imports, kickoff acceptance,
  # startup-only recovery, worktree/project scoping, and `-i` placement before
  # `--` are directly unit-testable.
  gemini_record_id=""
  gemini_record_import_alias=""
  gemini_record_import_export_count=""
  gemini_record_kickoff_id=""
  gemini_clear_kickoff_id=false
  gemini_record_worktree_path=""
  gemini_pane_wd=""
  gemini_defer_global_guide=false
  gemini_defer_worktree_path=""
  gemini_import_pending=false
  gemini_kickoff_pending=false
  gemini_import_confirmed=false
  _gp_wd="${wd:-$HOME}"
  _gp_fixed_home="${gemhome:-}"
  _gp_tmp="${gemini_pane_tmp:-}"

  _gp_sel="$($JQ -c '
    (.extraArgs // [])
    | reduce .[] as $a (
        {seen_dd: false, expect: null, has_approval: false, has_resume: false, has_sid: false, sid: "", has_sfile: false, sfile: "", has_worktree: false, worktree: ""};
        if .seen_dd then .
        elif .expect == "sid" then
          if $a == "--" then .expect = null | .seen_dd = true
          else .sid = $a | .expect = null
          end
        elif .expect == "sfile" then
          if $a == "--" then .expect = null | .seen_dd = true
          else .sfile = $a | .expect = null
          end
        elif .expect == "worktree" then
          if $a == "--" then .expect = null | .seen_dd = true
          elif ($a | startswith("-")) then
            .expect = null
            | if ($a == "--yolo" or $a == "-y" or $a == "--no-yolo"
                  or ($a | startswith("--yolo="))
                  or ($a | startswith("-y="))
                  or $a == "--approval-mode"
                  or ($a | startswith("--approval-mode="))) then
                .has_approval = true
              elif ($a == "--resume" or $a == "-r"
                    or ($a | startswith("--resume="))
                    or ($a | startswith("-r="))) then
                .has_resume = true
              elif $a == "--session-id" then
                .has_sid = true | .expect = "sid"
              elif ($a | startswith("--session-id=")) then
                .has_sid = true | .sid = ($a | sub("^--session-id="; ""))
              elif $a == "--session-file" then
                .has_sfile = true | .expect = "sfile"
              elif ($a | startswith("--session-file=")) then
                .has_sfile = true | .sfile = ($a | sub("^--session-file="; ""))
              elif $a == "--no-worktree" then
                .has_worktree = false | .worktree = ""
              elif ($a == "--worktree" or $a == "-w") then
                .has_worktree = true | .worktree = "" | .expect = "worktree"
              elif ($a | startswith("--worktree=")) then
                .has_worktree = true | .worktree = ($a | sub("^--worktree="; ""))
              elif ($a | startswith("-w=")) then
                .has_worktree = true | .worktree = ($a | sub("^-w="; ""))
              else .
              end
          else .worktree = $a | .expect = null
          end
        elif $a == "--" then .seen_dd = true
        elif ($a == "--yolo" or $a == "-y" or $a == "--no-yolo"
              or ($a | startswith("--yolo="))
              or ($a | startswith("-y="))
              or $a == "--approval-mode"
              or ($a | startswith("--approval-mode="))) then
          .has_approval = true
        elif ($a == "--resume" or $a == "-r"
              or ($a | startswith("--resume="))
              or ($a | startswith("-r="))) then
          .has_resume = true
        elif $a == "--session-id" then
          .has_sid = true | .expect = "sid"
        elif ($a | startswith("--session-id=")) then
          .has_sid = true | .sid = ($a | sub("^--session-id="; ""))
        elif $a == "--session-file" then
          .has_sfile = true | .expect = "sfile"
        elif ($a | startswith("--session-file=")) then
          .has_sfile = true | .sfile = ($a | sub("^--session-file="; ""))
        elif $a == "--no-worktree" then
          .has_worktree = false | .worktree = ""
        elif ($a == "--worktree" or $a == "-w") then
          .has_worktree = true | .worktree = "" | .expect = "worktree"
        elif ($a | startswith("--worktree=")) then
          .has_worktree = true | .worktree = ($a | sub("^--worktree="; ""))
        elif ($a | startswith("-w=")) then
          .has_worktree = true | .worktree = ($a | sub("^-w="; ""))
        else .
        end
      )
    | .sid = (.sid | gsub("^\\s+|\\s+$"; ""))
    | .worktree = (.worktree | gsub("^\\s+|\\s+$"; ""))
  ' <<<"$sjson")"
  _gp_has_approval="$($JQ -r '.has_approval' <<<"$_gp_sel")"
  _gp_has_resume="$($JQ -r '.has_resume' <<<"$_gp_sel")"
  _gp_has_sid="$($JQ -r '.has_sid' <<<"$_gp_sel")"
  _gp_sid="$($JQ -r '.sid' <<<"$_gp_sel")"
  _gp_has_sfile="$($JQ -r '.has_sfile' <<<"$_gp_sel")"
  _gp_sfile="$($JQ -r '.sfile' <<<"$_gp_sel")"
  _gp_has_worktree="$($JQ -r '.has_worktree' <<<"$_gp_sel")"
  _gp_worktree="$($JQ -r '.worktree' <<<"$_gp_sel")"

  _gp_lookup_wd="$_gp_wd"
  _gp_wt_root=""
  _gp_rewrite_worktree=""
  if [ "$_gp_has_worktree" = true ]; then
    _gp_wt_root="$(gemini_worktree_project_root "$_gp_wd")"
    if [ -n "$_gp_worktree" ]; then
      _gp_lookup_wd="${_gp_wt_root%/}/.gemini/worktrees/${_gp_worktree}"
      gemini_record_worktree_path="$_gp_lookup_wd"
    else
      _gp_lookup_wd="$(session_gemini_worktree_path "$sname")"
      if [ -z "$_gp_lookup_wd" ] && [ "$launched" != true ]; then
        _gp_wt_gen="agent-box-${sname}-${bid:0:8}"
        _gp_rewrite_worktree="$_gp_wt_gen"
        _gp_lookup_wd="${_gp_wt_root%/}/.gemini/worktrees/${_gp_wt_gen}"
        gemini_record_worktree_path="$_gp_lookup_wd"
      elif [ -n "$_gp_lookup_wd" ] && [ ! -d "$_gp_lookup_wd" ]; then
        _gp_wt_root_real="$(readlink -f "$_gp_wt_root" 2>/dev/null || printf '%s' "$_gp_wt_root")"
        _gp_wt_p1="${_gp_wt_root%/}/.gemini/worktrees/"
        _gp_wt_p2="${_gp_wt_root_real%/}/.gemini/worktrees/"
        _gp_wt_gen=""
        case "$_gp_lookup_wd" in
          ("$_gp_wt_p1"*) _gp_wt_gen="${_gp_lookup_wd#"$_gp_wt_p1"}" ;;
          ("$_gp_wt_p2"*) _gp_wt_gen="${_gp_lookup_wd#"$_gp_wt_p2"}" ;;
        esac
        case "$_gp_wt_gen" in
          (*/*|"") ;;
          (*) _gp_rewrite_worktree="$_gp_wt_gen" ;;
        esac
      fi
    fi
  fi

  _gp_resolve_home() {
    if [ -n "$_gp_fixed_home" ]; then
      _gp_home="$_gp_fixed_home"
    else
      _gp_home="$(resolve_gemini_home "${sprofile:-}" "${1:-$_gp_wd}" "$_gp_tmp" && printf x)"
      _gp_home="${_gp_home%x}"
    fi
    gemhome="$_gp_home"
  }
  _gp_resolve_home "${_gp_lookup_wd:-$_gp_wd}"

  if [ "$skip" = true ] && [ "$_gp_has_approval" != true ]; then
    cmd="$cmd --approval-mode yolo"
  fi
  cmd="$cmd --skip-trust"

  _gp_strip_creation=false
  _gp_strip_worktree=false
  _gp_rewrite_sfile=""
  _gp_state="missing"
  _gp_confirmed=""
  _gp_kickoff_id=""
  if [ "$_gp_has_resume" = true ]; then
    # Explicit --resume / -r target: preserve verbatim on every launch
    # (including explicit `--resume latest`).
    :
  elif [ "$_gp_has_sfile" = true ] && [ -n "$_gp_sfile" ]; then
    # Per-session symlink alias so concurrent sessions importing the same file
    # get distinct "Imported session from <alias>" markers, and a failed import
    # (e.g. missing file) stays retryable until Gemini creates its transcript.
    _gp_alias="$(session_gemini_import_alias "$sname")"
    if [ -z "$_gp_alias" ]; then
      case "$_gp_sfile" in
        (*.jsonl) _gp_ext=".jsonl" ;;
        (*) _gp_ext=".json" ;;
      esac
      _gp_alias="$SESSION_STATE_DIR/imports/${sname}-${bid:-import}${_gp_ext}"
      gemini_record_import_alias="$_gp_alias"
    fi
    _gp_kickoff_id="$(session_gemini_kickoff_id "$sname")"
    if [ -n "$_gp_kickoff_id" ] && [ "$_gp_kickoff_id" != latest ]; then
      # A previous empty import already rotated to this replacement conversation
      # ID to deliver the pending kickoff prompt directly (without an import
      # marker in the replacement transcript).
      _gp_strip_creation=true
      if [ "$_gp_has_worktree" = true ] && [ -z "$_gp_lookup_wd" ]; then
        _gp_lookup_wd="$(gemini_find_worktree_wd "$_gp_fixed_home" "$_gp_wt_root" id "$_gp_kickoff_id" "${sprofile:-}" "$_gp_tmp")"
        if [ -n "$_gp_lookup_wd" ]; then
          gemini_record_worktree_path="$_gp_lookup_wd"
          _gp_resolve_home "$_gp_lookup_wd"
        fi
      fi
      if [ -n "$_gp_lookup_wd" ]; then
        _gp_state="$(gemini_transcript_state "$_gp_kickoff_id" "$_gp_home" "$_gp_lookup_wd")"
      else
        _gp_state="missing"
      fi
      if [ -n "${ip:-}" ] && { [ "$_gp_state" = missing ] || ! gemini_import_kickoff_accepted "$_gp_kickoff_id" "" "$ip" "$_gp_home" "$_gp_lookup_wd" 0; }; then
        gemini_kickoff_pending=true
        prompt="$ip"
      else
        gemini_import_confirmed=true
        gemini_clear_kickoff_id=true
        rm -f "$_gp_alias" 2>/dev/null || :
      fi
      bid="$_gp_kickoff_id"
      gemini_record_id="$_gp_kickoff_id"
      if [ "$_gp_state" = resumable ]; then
        cmd="$cmd --resume $(printf '%q' "$_gp_kickoff_id")"
      elif [ "$_gp_state" = empty ]; then
        _gp_new="$(gemini_mint_uuid)"
        if [ -n "$_gp_new" ] && [ "$_gp_new" != "$_gp_kickoff_id" ]; then
          bid="$_gp_new"
          gemini_record_id="$_gp_new"
          if [ "$gemini_kickoff_pending" = true ]; then
            gemini_record_kickoff_id="$_gp_new"
          fi
          rotated=true
          cmd="$cmd --session-id $(printf '%q' "$_gp_new")"
        fi
      else
        cmd="$cmd --session-id $(printf '%q' "$_gp_kickoff_id")"
      fi
    else
      _gp_rec="$(session_gemini_id "$sname")"
      if [ -n "$_gp_rec" ] && [ "$_gp_rec" != latest ]; then
        if [ "$_gp_has_worktree" = true ] && [ -z "$_gp_lookup_wd" ]; then
          _gp_lookup_wd="$(gemini_find_worktree_wd "$_gp_fixed_home" "$_gp_wt_root" id "$_gp_rec" "${sprofile:-}" "$_gp_tmp")"
          if [ -n "$_gp_lookup_wd" ]; then
            gemini_record_worktree_path="$_gp_lookup_wd"
            _gp_resolve_home "$_gp_lookup_wd"
          fi
        fi
        if [ -n "$_gp_lookup_wd" ]; then
          _gp_rec_state="$(gemini_transcript_state "$_gp_rec" "$_gp_home" "$_gp_lookup_wd")"
          if [ "$_gp_rec_state" != missing ]; then
            _gp_confirmed="$_gp_rec"
          fi
        fi
      fi
      if [ -z "$_gp_confirmed" ]; then
        if [ "$_gp_has_worktree" = true ] && [ -z "$_gp_lookup_wd" ]; then
          _gp_lookup_wd="$(gemini_find_worktree_wd "$_gp_fixed_home" "$_gp_wt_root" import "$_gp_alias" "${sprofile:-}" "$_gp_tmp")"
          if [ -n "$_gp_lookup_wd" ]; then
            gemini_record_worktree_path="$_gp_lookup_wd"
            _gp_resolve_home "$_gp_lookup_wd"
          fi
        fi
        if [ -n "$_gp_lookup_wd" ]; then
          _gp_found="$(gemini_find_imported_id "$_gp_alias" "$_gp_home" "$_gp_lookup_wd")"
          if [ -n "$_gp_found" ] && [ "$_gp_found" != latest ]; then
            _gp_confirmed="$_gp_found"
            gemini_record_id="$_gp_found"
          fi
        fi
      fi
      if [ -n "$_gp_confirmed" ]; then
        _gp_strip_creation=true
        _gp_state="$(gemini_transcript_state "$_gp_confirmed" "$_gp_home" "$_gp_lookup_wd")"
        _gp_exp_count="$(session_gemini_import_export_count "$sname")"
        if [ -z "$_gp_exp_count" ] && [ -r "$_gp_alias" ]; then
          _gp_exp_count="$(gemini_export_message_count "$_gp_alias")"
        fi
        [ -n "$_gp_exp_count" ] || _gp_exp_count=0
        if [ -n "${ip:-}" ] && ! gemini_import_kickoff_accepted "$_gp_confirmed" "$_gp_alias" "$ip" "$_gp_home" "$_gp_lookup_wd" "$_gp_exp_count"; then
          # Import completed on disk, but the kickoff prompt (-i) was not yet
          # recorded after the imported turns: keep initialPrompt pending and
          # submit it on the resumed (or rotated) conversation without re-importing.
          gemini_kickoff_pending=true
          prompt="$ip"
        else
          gemini_import_confirmed=true
          rm -f "$_gp_alias" 2>/dev/null || :
        fi
        if [ "$_gp_state" = resumable ]; then
          cmd="$cmd --resume $(printf '%q' "$_gp_confirmed")"
        else
          _gp_new="$(gemini_mint_uuid)"
          if [ -n "$_gp_new" ] && [ "$_gp_new" != "$_gp_confirmed" ]; then
            bid="$_gp_new"
            gemini_record_id="$_gp_new"
            if [ "$gemini_kickoff_pending" = true ]; then
              gemini_record_kickoff_id="$_gp_new"
            fi
            rotated=true
            cmd="$cmd --session-id $(printf '%q' "$_gp_new")"
          fi
        fi
      else
        case "$_gp_sfile" in
          (/*) _gp_src="$_gp_sfile" ;;
          (*) _gp_src="${_gp_lookup_wd:-$_gp_wd}"; _gp_src="${_gp_src%/}/$_gp_sfile" ;;
        esac
        if ! mkdir -p "$SESSION_STATE_DIR/imports" 2>/dev/null \
             || ! ln -sfn "$_gp_src" "$_gp_alias" 2>/dev/null \
             || [ ! -L "$_gp_alias" ]; then
          echo "supervisor: $sname: failed to create Gemini import alias '$_gp_alias'" >&2
          return 1
        fi
        _gp_exp_count="$(gemini_export_message_count "$_gp_src")"
        [ -z "$_gp_exp_count" ] || gemini_record_import_export_count="$_gp_exp_count"
        _gp_rewrite_sfile="$_gp_alias"
        gemini_import_pending=true
        if [ -n "${ip:-}" ] && { [ -z "$prompt" ] || [ "${resuming:-false}" = true ]; }; then
          prompt="$ip"
        fi
      fi
    fi
  elif [ "$launched" != true ] && [ "$_gp_has_sid" = true ] && [ "$_gp_sid" != latest ]; then
    # First launch with an explicit non-reserved --session-id: preserve the
    # caller's original argument verbatim while recording the normalized
    # (trimmed) ID Gemini persists on disk.
    [ -z "$_gp_sid" ] || gemini_record_id="$_gp_sid"
  else
    # Default selector path, respawn after consuming --session-id, or replacing
    # a reserved `--session-id latest` creation ID so it can never become an
    # implicit `--resume latest` targeting a sibling conversation.
    if [ "$_gp_has_sid" = true ] || [ "$_gp_has_sfile" = true ]; then
      _gp_strip_creation=true
    fi
    _gp_target="$(session_gemini_id "$sname")"
    if [ -z "$_gp_target" ] && [ "$_gp_has_sid" = true ] && [ -n "$_gp_sid" ] \
         && [ "$_gp_sid" != latest ]; then
      _gp_target="$_gp_sid"
      gemini_record_id="$_gp_target"
    fi
    [ -n "$_gp_target" ] || _gp_target="$bid"
    if [ "$_gp_target" = latest ]; then
      _gp_new="$(gemini_mint_uuid)"
      if [ -n "$_gp_new" ]; then
        bid="$_gp_new"
        gemini_record_id="$_gp_new"
        rotated=true
        _gp_target="$_gp_new"
      else
        _gp_target=""
      fi
    fi

    if [ -n "$_gp_target" ]; then
      if [ "$_gp_has_worktree" = true ] && [ -z "$_gp_lookup_wd" ]; then
        _gp_lookup_wd="$(gemini_find_worktree_wd "$_gp_fixed_home" "$_gp_wt_root" id "$_gp_target" "${sprofile:-}" "$_gp_tmp")"
        if [ -n "$_gp_lookup_wd" ]; then
          gemini_record_worktree_path="$_gp_lookup_wd"
          _gp_resolve_home "$_gp_lookup_wd"
        fi
      fi
      if [ -n "$_gp_lookup_wd" ]; then
        _gp_state="$(gemini_transcript_state "$_gp_target" "$_gp_home" "$_gp_lookup_wd")"
      else
        _gp_state="missing"
      fi
      if [ "$_gp_state" = resumable ]; then
        cmd="$cmd --resume $(printf '%q' "$_gp_target")"
      elif [ "$_gp_state" = empty ]; then
        # Startup-only / rewound-to-empty / subagent file exists for
        # $_gp_target in this project: Gemini rejects BOTH --resume and
        # --session-id. Rotate to a fresh UUID so recovery succeeds cleanly.
        _gp_new="$(gemini_mint_uuid)"
        if [ -n "$_gp_new" ] && [ "$_gp_new" != "$_gp_target" ]; then
          bid="$_gp_new"
          gemini_record_id="$_gp_new"
          rotated=true
          cmd="$cmd --session-id $(printf '%q' "$_gp_new")"
        fi
      else
        cmd="$cmd --session-id $(printf '%q' "$_gp_target")"
      fi
    fi
  fi

  if [ "$_gp_has_worktree" = true ] && [ -n "$_gp_lookup_wd" ] && [ -d "$_gp_lookup_wd" ] \
       && { [ "$launched" = true ] || [ "$_gp_state" != missing ] || [ -n "$_gp_confirmed" ] || [ -n "$_gp_kickoff_id" ]; }; then
    gemini_pane_wd="$_gp_lookup_wd"
    _gp_strip_worktree=true
    _gp_rewrite_worktree=""
  fi
  if [ "$_gp_has_worktree" = true ] && [ -n "$_gp_lookup_wd" ] && [ ! -d "$_gp_lookup_wd" ]; then
    _gp_wt_norm="${_gp_lookup_wd%/}"
    _gp_gh_norm="${gemhome%/}"
    _gp_wt_real="$(readlink -m -- "$_gp_wt_norm" 2>/dev/null || printf '%s' "$_gp_wt_norm")"
    _gp_gh_real="$(readlink -m -- "$_gp_gh_norm" 2>/dev/null && printf x)" || _gp_gh_real=""
    if [ -n "$_gp_gh_real" ]; then
      _gp_gh_real="${_gp_gh_real%x}"
      _gp_gh_real="${_gp_gh_real%$'\n'}"
    else
      _gp_gh_real="$_gp_gh_norm"
    fi
    case "$_gp_gh_norm" in
      ("$_gp_wt_norm"|"$_gp_wt_norm"/*) gemini_defer_global_guide=true ;;
    esac
    case "$_gp_gh_real" in
      ("$_gp_wt_real"|"$_gp_wt_real"/*) gemini_defer_global_guide=true ;;
    esac
    if [ "$gemini_defer_global_guide" = true ]; then
      gemini_defer_worktree_path="$_gp_lookup_wd"
    fi
  fi

  # Assemble extraArgs (stripping consumed creation selectors / reused
  # --worktree flags, rewriting bare --worktree to a per-session name on first
  # launch, or rewriting --session-file to the per-session alias before `--`)
  # and insert `-i "$prompt"` BEFORE the first `--` delimiter so Yargs parses
  # `-i` as an option rather than positional text.
  _gp_args_json="$($JQ -c --arg strip "$_gp_strip_creation" --arg strip_wt "$_gp_strip_worktree" --arg rw_wt "$_gp_rewrite_worktree" --arg rw "$_gp_rewrite_sfile" '
    (.extraArgs // [])
    | if $strip == "true" then
        reduce .[] as $a (
          {seen_dd: false, skip_next: false, out: []};
          if .seen_dd then .out += [$a]
          elif .skip_next then
            if $a == "--" then .skip_next = false | .seen_dd = true | .out += [$a]
            else .skip_next = false
            end
          elif $a == "--" then .seen_dd = true | .out += [$a]
          elif ($a == "--session-id" or $a == "--session-file") then .skip_next = true
          elif (($a | startswith("--session-id=")) or ($a | startswith("--session-file="))) then .
          else .out += [$a]
          end
        ) | .out
      elif ($rw | length) > 0 then
        reduce .[] as $a (
          {seen_dd: false, replace_next: false, out: []};
          if .seen_dd then .out += [$a]
          elif .replace_next then
            if $a == "--" then .replace_next = false | .seen_dd = true | .out += [$a]
            else .replace_next = false | .out += [$rw]
            end
          elif $a == "--" then .seen_dd = true | .out += [$a]
          elif $a == "--session-file" then .replace_next = true | .out += [$a]
          elif ($a | startswith("--session-file=")) then .out += ["--session-file=" + $rw]
          else .out += [$a]
          end
        ) | .out
      else .
      end
    | if $strip_wt == "true" then
        reduce .[] as $a (
          {seen_dd: false, skip_opt: false, out: []};
          if .seen_dd then .out += [$a]
          elif .skip_opt then
            if $a == "--" then .skip_opt = false | .seen_dd = true | .out += [$a]
            elif ($a | startswith("-")) then
              .skip_opt = false
              | if ($a == "--worktree" or $a == "-w") then .skip_opt = true
                elif (($a | startswith("--worktree=")) or ($a | startswith("-w="))) then .
                else .out += [$a]
                end
            else .skip_opt = false
            end
          elif $a == "--" then .seen_dd = true | .out += [$a]
          elif ($a == "--worktree" or $a == "-w") then .skip_opt = true
          elif (($a | startswith("--worktree=")) or ($a | startswith("-w="))) then .
          else .out += [$a]
          end
        ) | .out
      elif ($rw_wt | length) > 0 then
        reduce .[] as $a (
          {seen_dd: false, out: []};
          if .seen_dd then .out += [$a]
          elif $a == "--" then .seen_dd = true | .out += [$a]
          elif ($a == "--worktree" or $a == "-w" or $a == "--worktree=" or $a == "-w=") then
            .out += ["--worktree=" + $rw_wt]
          else .out += [$a]
          end
        ) | .out
      else .
      end
    | (index("--")) as $dd
    | if $dd == null then {pre: ., post: []}
      else {pre: .[:$dd], post: .[$dd:]}
      end
  ' <<<"$sjson")"
  while IFS= read -r -d '' _gp_xarg; do
    cmd="$cmd $(printf '%q' "$_gp_xarg")"
  done < <($JQ -j '.pre[] + "\u0000"' <<<"$_gp_args_json")
  [ -n "$prompt" ] && cmd="$cmd -i $(printf '%q' "$prompt")"
  while IFS= read -r -d '' _gp_xarg; do
    cmd="$cmd $(printf '%q' "$_gp_xarg")"
  done < <($JQ -j '.post[] + "\u0000"' <<<"$_gp_args_json")
}

claude_transcript_has_work() {
  # True when $1's transcript contains at least one REAL assistant turn.
  # model:"<synthetic>" is claude's own marker for a turn it manufactured
  # without calling the model at all — a bare "No response requested." to
  # a local-command-caveat batch, a login/limit notice — never anything a
  # model actually said. A transcript can exist with none: /clear rotates
  # to a brand-new session id (see the segment-rotation block below) whose
  # only content, until a real prompt lands, is the /clear command's own
  # echo and that synthetic non-reply. Resuming such a transcript is
  # harmless; telling the model it "was interrupted" and to "review what
  # you had already done" is not — there is nothing to review, and it
  # derails a session that should just run its normal kickoff.
  [ -n "$1" ] || return 1
  f=$($FIND "$HOME"/.claude/projects -maxdepth 3 -name "$1.jsonl" 2>/dev/null | head -n1)
  [ -n "$f" ] || return 1
  $GREP '"type":"assistant"' "$f" 2>/dev/null | $GREP -qv '"model":"<synthetic>"'
}

claude_turn_open() {
  # True when $1's transcript was cut in the MIDDLE of a turn, so the agent
  # was working when the pane died. False when the newest message record is
  # an assistant record that closed its turn (stop_reason "end_turn"), which
  # is a session that had finished and was waiting for someone to type.
  #
  # This is one of the three signals restart_notice_wanted weighs, and on its
  # own it is not enough: issue #548's own incident was a session that closed
  # its turn at 16:17 and then waited on CI and a review, so this test would
  # have called it idle and left it silent for the 2.5 hours it actually sat
  # there. The webhook and lease signals are what cover that shape.
  #
  # Only the tail is read. A transcript on a working box reaches tens of MB,
  # and the trailing non-message records (system notices, the remote-control
  # banner, a pr-link) are a handful of lines. Parsed line by line with
  # fromjson? rather than a slurp, because a pane killed mid-write leaves a
  # truncated final line that would otherwise fail the whole read -- and a
  # truncated write is itself proof the turn was open.
  [ -n "$1" ] || return 0
  f=$($FIND "$HOME"/.claude/projects -maxdepth 3 -name "$1.jsonl" 2>/dev/null | head -n1)
  [ -n "$f" ] || return 0
  st=$(tail -n 200 "$f" 2>/dev/null | $JQ -Rrs '
        [ split("\n")[] | select(length > 0) ] as $lines
        | if ($lines | length) == 0 then "unknown"
          elif (($lines | last | fromjson?) == null) then "open"
          else [ $lines[] | fromjson? ]
               | map(select(.message and (.type == "assistant" or .type == "user")))
               | last
               | if . == null then "unknown"
                 elif .type == "assistant" and .message.stop_reason == "end_turn"
                 then "closed"
                 else "open"
                 end
          end' 2>/dev/null) || st=unknown
  [ "$st" != closed ]
}

session_watches_events() {
  # True when $1 held at least one webhook subscription when it died. The
  # filter file outlives the process that wrote it (local-webhook keys it on
  # LOCAL_WEBHOOK_SESSION, which the spawn below sets to <user>-<session>),
  # so it is readable at respawn time and says what the session was waiting
  # for. A session waiting on an event is the one shape that looks idle in
  # its transcript and is not: GitHub replays nothing that fired while the
  # box was down, so nobody will ever wake it (issue #548).
  #
  # Expiry is deliberately not applied. local-webhook prunes an expired topic
  # lazily, so a listed topic may already be stale -- but a TTL that lapsed
  # while the box was off is not evidence the work finished, and the cost of
  # being wrong here is one turn.
  #
  # `enabled` IS applied: webhook.py's route_event refuses a disabled filter
  # before it looks at a single topic, so a session that muted itself is
  # receiving nothing and is not waiting on anything, whatever its topic list
  # still says. Spelled `.enabled == false` rather than `(.enabled // true)`,
  # because jq's // falls through on false as well as null -- the alternative
  # spelling can never be false and would silently do nothing. `is not False`
  # is read_filter's own test, so a missing or null flag means enabled.
  wf="$WEBHOOK_STATE_DIR/filter.$USER-$1.json"
  [ -s "$wf" ] || return 1
  n=$($JQ -r 'if .enabled == false then 0 else (.topics // []) | length end' \
        "$wf" 2>/dev/null) || return 1
  case "$n" in (''|*[!0-9]*) return 1 ;; esac
  [ "$n" -gt 0 ]
}

restart_notice_wanted() {
  # restart_notice_wanted NAME LAUNCHID HARNESS -- should this respawn get the
  # built-in notice? Reviving a session costs a full resumed transcript as
  # input, so "auto" (the default) sends one only to a session that has
  # something outstanding, and leaves a finished one silent.
  #
  #   never   -- issue #507's behaviour: resume with no injected prompt.
  #   always  -- every respawn whose transcript holds real work.
  #   auto    -- any one of: an unresolved lease (accepted hook work this
  #              box has not seen finish), a subscription filter (it was
  #              waiting for an event nobody will replay), or a transcript
  #              cut mid-turn.
  case "${AGENT_BOX_RESTART_NOTICE:-auto}" in
    (0|never|false) return 1 ;;
    (1|always|true) return 0 ;;
  esac
  # A lease is deleted on a clean exit (lease_clear), so one that is still
  # here names work this box accepted and cannot say finished.
  [ -s "$(lease_file "$1")" ] && return 0
  session_watches_events "$1" && return 0
  [ "$3" = claude ] || return 1
  claude_turn_open "$2"
}

codex_rollout_uuid() {
  # Echo the Codex session UUID whose rollout transcript carries our
  # "[agent-box session <boxid>]" marker (newest wins if a prior resume
  # forked the rollout). Empty when none match — the caller then starts a
  # FRESH codex session rather than risk `resume --last` grabbing a
  # sibling session's transcript in a shared working directory.
  # $2 is the session's resolved CODEX_HOME (resolve_codex_home): a profile
  # that sets one makes its codex write rollouts there, not in ~/.codex.
  [ -n "$1" ] || return 0
  d="${2:-$HOME/.codex}"/sessions
  [ -d "$d" ] || return 0
  f="$($GREP -rlF "agent-box session $1" "$d" 2>/dev/null \
        | while IFS= read -r p; do printf '%s\t%s\n' "$(stat -c %Y "$p" 2>/dev/null)" "$p"; done \
        | sort -rn | head -n1 | cut -f2-)"
  [ -n "$f" ] || return 0
  b="${f##*/}"; b="${b%.jsonl}"
  # rollout-<date>T<time>-<uuid>.jsonl: the UUID is the fixed trailing 36
  # chars (8-4-4-4-12), robust against the dashes inside the timestamp.
  printf '%s' "${b: -36}"
}

codex_live_thread() {
  # SessionStart records the native conversation even without a kickoff
  # prompt. Follow /new and /resume before considering an older marker.
  local thread=""
  case "$1" in
    (*[!0-9a-fA-F-]*|"") return 0 ;;
    (????????-????-????-????-????????????) ;;
    (*) return 0 ;;
  esac
  read -r thread 2>/dev/null < "$HOME/.local/state/agent-box/live-session-id/$1" \
    || thread=""
  case "$thread" in
    (*[!0-9a-fA-F-]*|"") return 0 ;;
    (????????-????-????-????-????????????) ;;
    (*) return 0 ;;
  esac
  [ -n "$($FIND "${2:-$HOME/.codex}"/sessions \
      -name "rollout-*-$thread.jsonl" 2>/dev/null | head -n1)" ] || return 0
  printf '%s' "$thread"
}

codex_native_thread() {
  # Accept a persisted native pointer only while that exact rollout remains
  # on disk. Empty is the safe answer: the caller can still derive a target
  # from the launch marker or WhatsApp registration, but never resume a
  # sibling with `--last`.
  _thread="$(session_native_id "$1")"
  [ -n "$_thread" ] || return 0
  [ -n "$($FIND "${2:-$HOME/.codex}"/sessions \
      -name "rollout-*-$_thread.jsonl" 2>/dev/null | head -n1)" ] || return 0
  printf '%s' "$_thread"
}

codex_registered_thread() {
  # The Codex thread a WhatsApp registration binds to session $1
  # (local-whatsapp's codex-threads.json, keyed by session name), if its
  # rollout is still on disk. A session started without a kickoff prompt has
  # no "[agent-box session <id>]" marker for codex_rollout_uuid to find, so
  # without this a respawn or box update starts it on a FRESH thread and
  # leaves the registration pointing at one nothing hosts (issue #825).
  # $2 is the session's resolved CODEX_HOME (resolve_codex_home), where its
  # codex writes rollouts. The registration file stays at the default state
  # dir: that is the only one the box's own bridge daemon reads.
  [ -n "$1" ] || return 0
  _f="$HOME/.local/state/local-whatsapp/codex-threads.json"
  [ -r "$_f" ] || return 0
  _thread="$($JQ -r --arg s "$1" '.[$s].thread // empty' "$_f" 2>/dev/null)" || return 0
  case "$_thread" in
    (*[!0-9a-fA-F-]*) return 0 ;;
    (????????-????-????-????-????????????) ;;
    (*) return 0 ;;
  esac
  [ -n "$($FIND "${2:-$HOME/.codex}"/sessions -name "rollout-*-$_thread.jsonl" 2>/dev/null | head -n1)" ] \
    || return 0
  printf '%s' "$_thread"
}

codex_wake_thread() {
  # A remote-controlled Codex task has no rollout owned by this pane. Its
  # durable wake target is the last task in this agent-box session that
  # successfully created a session subscription with agent-box-webhook.
  _f="$CODEX_WAKE_DIR/$USER-$1"
  _thread=""
  read -r _thread < "$_f" 2>/dev/null || _thread=""
  case "$_thread" in
    (*[!0-9a-fA-F-]*) return 0 ;;
    (????????-????-????-????-????????????) ;;
    (*) return 0 ;;
  esac
  printf '%s' "$_thread"
}

codex_publish_thread() {
  # codex_publish_thread SESSION THREAD -- publish the real Codex queue target
  # for local-whatsapp. The bridge addresses an agent-box session by NAME,
  # but `codex queue` accepts a Codex UUID or exact conversation title; those
  # are unrelated values. Publishing the rollout UUID makes the bridge's
  # existing name -> thread resolution authoritative (issue #819).
  _session=$1
  _thread=$2
  case "$_session" in (*[!A-Za-z0-9_-]*|"") return 0 ;; esac
  case "$_thread" in
    (*[!0-9a-fA-F-]*) return 0 ;;
    (????????-????-????-????-????????????) ;;
    (*) return 0 ;;
  esac
  _dir="$HOME/.local/state/local-whatsapp"
  if [ ! -d "$_dir" ]; then
    mkdir -m 700 -p "$_dir" 2>/dev/null || return 0
  fi
  [ ! -L "$_dir" ] || return 0
  chmod 700 "$_dir" 2>/dev/null || return 0
  _registry="$_dir/codex-threads.json"
  [ ! -L "$_registry" ] || return 0
  _current="$($JQ -r --arg s "$_session" '.[$s].thread // empty' \
    "$_registry" 2>/dev/null)" || _current=""
  _source="$($JQ -r --arg s "$_session" '.[$s].source // empty' \
    "$_registry" 2>/dev/null)" || _source=""
  [ "$_current" != "$_thread" ] || [ "$_source" != agent-box ] || return 0
  _pending="$(mktemp "$_registry.XXXXXX" 2>/dev/null)" || return 0
  _at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  if [ -r "$_registry" ]; then
    $JQ --arg s "$_session" --arg t "$_thread" --arg at "$_at" \
      '.[$s] = {thread: $t, registeredAt: $at, source: "agent-box"}' \
      "$_registry" > "$_pending" 2>/dev/null || { rm -f "$_pending"; return 0; }
  else
    $JQ -n --arg s "$_session" --arg t "$_thread" --arg at "$_at" \
      '{($s): {thread: $t, registeredAt: $at, source: "agent-box"}}' \
      > "$_pending" 2>/dev/null || { rm -f "$_pending"; return 0; }
  fi
  chmod 600 "$_pending" 2>/dev/null || { rm -f "$_pending"; return 0; }
  mv -f "$_pending" "$_registry" 2>/dev/null || rm -f "$_pending"
}

codex_sync_last=0
sync_codex_threads() {
  # Publish newly-started Codex sessions after their rollout appears. The
  # SessionStart record supplies the native id even without a kickoff
  # prompt; the launch marker remains the fallback for older sessions.
  # Ten seconds bounds the scan cost for the selected prompt-less session
  # while staying below local-whatsapp's normal retry interval.
  # Without the stock bridge's ready marker (an externally supervised bridge
  # deliberately avoids it, #1101) only routed sessions are published: the
  # router owns their delivery whichever bridge carries the message.
  _stock=true
  [ -f "$HOME/.local/state/local-whatsapp/ready" ] || _stock=false
  _now="$(date +%s)"
  [ "$((_now - codex_sync_last))" -ge 10 ] || return 0
  codex_sync_last=$_now
  _target="$($JQ -r '.session // empty' \
    "$HOME/.local/state/local-whatsapp/target.json" 2>/dev/null)" || _target=""
  # Sessions the message router started are never the selected target, but
  # it delivers to them too and needs their thread (agent-box-whatsapp route).
  _routed="$($JQ -c '[.sessions // {} | keys[]]' \
    "$HOME/.local/state/agent-box/router/state.json" 2>/dev/null)" || _routed='[]'
  [ -n "$_routed" ] || _routed='[]'
  [ "$_stock" = true ] || [ "$_routed" != '[]' ] || return 0
  while IFS=$'\t' read -r _name _rc _profile; do
    case "$_name" in (*[!A-Za-z0-9_-]*|"") continue ;; esac
    [ "$_profile" != "." ] || _profile=""
    _cxhome="$(resolve_codex_home "$_profile" && printf x)"
    _cxhome="${_cxhome%x}"
    _thread=""
    if [ "$_rc" = true ]; then
      _source="$($JQ -r --arg s "$_name" \
        'if has($s) then (.[$s].source // "manual") else empty end' \
        "$HOME/.local/state/local-whatsapp/codex-threads.json" 2>/dev/null)" || _source=""
      if [ -n "$_source" ] && [ "$_source" != agent-box ] \
        && [ -n "$(codex_registered_thread "$_name" "$_cxhome")" ]; then
        continue
      fi
      session_watches_events "$_name" && _thread="$(codex_wake_thread "$_name")"
    else
      _launch="$(session_launch_id "$_name")"
      _thread="$(codex_live_thread "$_launch" "$_cxhome")"
      [ -n "$_thread" ] || _thread="$(codex_rollout_uuid "$_launch" "$_cxhome")"
    fi
    if [ -n "$_thread" ]; then
      codex_publish_thread "$_name" "$_thread"
      record_native_session "$_name" "$_thread"
    fi
  done < <($JQ -r --arg target "$_target" --argjson routed "$_routed" \
    --argjson stock "$_stock" '
    .sessions | to_entries[]
    | select((.value.agent // "") == "codex"
        and .value.stopped != true
        and (($stock and (.value.whatsapp == true or .key == $target))
             or (.key as $k | $routed | index($k)) != null))
    | [.key,
       (if (.value.remoteControlDaemon == true
             or .value.remoteControl == true)
        then "true" else "false" end),
       (.value.profile // ".")]
    | @tsv' "$REGISTRY_FILE" 2>/dev/null)
}

start_session() {
  sname=$1
  sjson="$($JQ -c --arg s "$sname" '.sessions[$s] // empty' "$REGISTRY_FILE")" || return 0
  [ -n "$sjson" ] || return 0
  agent="$($JQ -r '.agent // empty' <<<"$sjson")"
  if ! bin="$(agent_bin "$agent")"; then
    # Not in the closure and not in the profile yet: fetch it now (issue
    # #416). This is the JIT half of the lazy-harness model — the box
    # ships without any agent CLI, and the first session that names one
    # pays for it. agent_install rate-limits its own failures, so an
    # offline box does not turn the respawn loop into a network loop.
    if ! agent_install "$agent" || ! bin="$(agent_bin "$agent")"; then
      echo "session '$sname': agent '$agent' is not installed and could not be" \
           "fetched — skipping" >&2
      return 0
    fi
  fi
  wd="$($JQ -r '.workingDirectory // empty' <<<"$sjson")"
  [ -n "$wd" ] || wd="$HOME"
  skip="$($JQ -r 'if .skipPermissions == false then "false" else "true" end' <<<"$sjson")"
  rc="$($JQ -r 'if .remoteControl == false then "false" else "true" end' <<<"$sjson")"
  rcdaemon="$($JQ -r 'if (.remoteControlDaemon == true
      or (.agent == "claude" and .remoteControlServer == true)
      or (.agent == "codex" and .remoteControl == true))
    then "true" else "false" end' <<<"$sjson")"
  rcname="$($JQ -r '.remoteControlName // empty' <<<"$sjson")"
  # The agent profile this session was created with (issue #321), or empty.
  # Its harness and arguments were already resolved into `agent`/`extraArgs`
  # by agent-box-session, so nothing here re-reads them: what the name is for
  # is the profile's ENVIRONMENT, which the env-exec wrapper applies at every
  # spawn — a rotated token in a profile therefore reaches the session on its
  # next restart, while the arguments it started with stay put.
  sprofile="$($JQ -r '.profile // ""' <<<"$sjson")"
  case "$sprofile" in (*[!A-Za-z0-9_-]*) sprofile="" ;; esac
  # Did this session's LAST pane end in a crash? The flag is what makes a
  # post-mortem bash pane legible to every reader (issue #516); read here
  # only so the spawn below can clear the one it is answering.
  died="$($JQ -r '.died // empty' <<<"$sjson")"
  ip="$($JQ -r '.initialPrompt // ""' <<<"$sjson")"
  rp="$($JQ -r '.resumePrompt // ""' <<<"$sjson")"
  # The id this session was last LAUNCHED with (issue #282). Note what that
  # is NOT: it is not an id that survives the conversation, because a
  # segment rotation — clear, compact or resume — mints a new one and the
  # block below adopts it. It names the SEGMENT this spawn hands the agent,
  # which is why a consumer wanting "the conversation" has to follow the
  # rotation record rather than trust this value (issues #274, #277).
  #
  # Supervisor side file first, registry copy as the migration fallback (see
  # mark_started). `launched` — has this session ever been spawned at all —
  # comes from whichever answered: the side file exists only because a spawn
  # wrote it, and the registry's hasRun said the same thing before it moved.
  launched=false
  recorded="$(session_launch_id "$sname")"
  bid="$recorded"
  if [ -n "$bid" ]; then
    launched=true
  else
    bid="$($JQ -r '.boxSessionId // ""' <<<"$sjson")"
    if [ "$($JQ -r 'if .hasRun == true then "true" else "false" end' <<<"$sjson")" = true ]; then
      launched=true
    fi
  fi
  # A respawn ($launched) this reconcile loop is doing for a session that
  # was neither flagged `died` (mark-stopped.sh's crash branch) nor filtered
  # out as `stopped` (the loop's own select(), above) means its last pane
  # ended with NO epilogue at all -- kill-session, a reboot, an OOM-kill of
  # the tmux server (issue #535's incident: five sessions lost within one
  # second to a box update). $died is read from THIS call's own snapshot,
  # before the "answer to a prior crash" clear further down, so it names
  # what was true when the respawn was decided, not what this spawn is
  # about to make true. A no-op for every session with no open lease --
  # which is every session except a dispatched hook-* one.
  if [ "$launched" = true ] && [ -z "$died" ]; then
    lease_mark_outcome "$sname" vanished
  fi
  # Mint the launch id on the first spawn if nothing carries one yet
  # (legacy/seed sessions, hand-edited files). /proc/.../uuid is the
  # kernel's UUID source — a bash `read`, so nothing on PATH is needed
  # and the value is a valid UUID for Claude's --session-id.
  if [ -z "$bid" ] && [ -r /proc/sys/kernel/random/uuid ]; then
    read -r bid < /proc/sys/kernel/random/uuid || bid=
  fi
  # hasRun is DERIVED, never stored (issue #282). "Is there a conversation to
  # resume" is a question the disk already answers for claude, and
  # claude_has_transcript is the same check the resume arm below has always
  # made — a stored copy could only ever disagree with it, and did: a
  # reverted registry promised a resume of a transcript that was there, and a
  # deleted transcript promised one that was not. The other harnesses have
  # nothing equivalent to read (a codex rollout is found by a marker that
  # only a kickoff prompt carries; a shell session has no transcript at all),
  # so they keep answering from the launch record itself.
  if [ "$agent" = claude ]; then
    hasrun=false
    # One server may own several Claude-native conversations, none of which
    # is the agent-box launch id. The server restores its own bridge pointer
    # on restart; transcript-based resume belongs only to the interactive TUI.
    if [ "$rcdaemon" != true ]; then
      claude_has_transcript "$bid" && hasrun=true
    fi
  else
    hasrun=$launched
  fi
  # Segment rotation (issue #223): claude's live session id can rotate away
  # from the id this session was last launched with. Three triggers are
  # observed on the live box — clear, compact and resume — and all three do
  # the same thing: the process keeps running (and keeps its Remote Control
  # registration) while a NEW transcript opens under a new uuid. The
  # SessionStart hook (injected via AGENT_BOX_CLAUDE_SETTINGS below) fires on
  # each of them and records the live id, keyed by the launch id it finds in
  # the pane environment. Follow the record here: without it, `--resume
  # "$bid"` resurrects the segment the user rotated away from and orphans the
  # one that replaced it — and the Claude apps, which thread Remote Control
  # by NAME, then interleave both conversations in one app thread. The charset
  # check doubles as glob-safety for claude_has_transcript's -name lookup; the
  # adopted id is recorded below, so each record chains one hop at most.
  #
  # Gated on `launched`, not on a transcript: what makes a live-id record
  # meaningful is that this session has spawned before (nothing else writes
  # under our launch id), and an adoption is its own proof of a resumable
  # transcript. EAFP on the record — read it and handle the miss; a
  # readability test first would only add a syscall and a race.
  rotated=false
  if [ "$agent" = claude ] && [ "$rcdaemon" != true ] \
       && [ "$launched" = true ] && [ -n "$bid" ]; then
    live=""
    read -r live < "$HOME/.local/state/agent-box/live-session-id/$bid" 2>/dev/null \
      || live=""
    case "$live" in
      (*[!0-9a-fA-F-]*) live="" ;;
      (????????-????-????-????-????????????) ;;
      (*) live="" ;;
    esac
    if [ -n "$live" ] && [ "$live" != "$bid" ] && claude_has_transcript "$live"; then
      bid="$live"
      rotated=true
      hasrun=true
    fi
    # A hibernation freezes the same rotation in the session sidecar. It is
    # the durable fallback if the live hook record is pruned or unavailable
    # before activation, and is trusted only while Claude's own transcript
    # exists. Never override a newer live hook observation.
    if [ "$rotated" = false ]; then
      native="$(session_native_id "$sname")"
      if [ -n "$native" ] && [ "$native" != "$bid" ] \
          && claude_has_transcript "$native"; then
        bid="$native"
        rotated=true
        hasrun=true
      fi
    fi
  fi
  # Codex needs a concrete delivery target before a prompt can wake it. A
  # TUI session owns a rollout transcript; Remote Control owns whichever
  # app task last subscribed from this agent-box session. Requiring a live
  # filter for the latter keeps an old mapping from waking an unrelated task.
  codex_target=""
  if [ "$agent" = codex ] && [ "$hasrun" = true ]; then
    if [ "$rcdaemon" = true ]; then
      if session_watches_events "$sname"; then
        codex_target="$(codex_wake_thread "$sname")"
      fi
    else
      cxhome="$(resolve_codex_home "$sprofile" && printf x)"
      cxhome="${cxhome%x}"
      codex_target="$(codex_live_thread "$bid" "$cxhome")"
      [ -n "$codex_target" ] \
        || codex_target="$(codex_rollout_uuid "$bid" "$cxhome")"
      [ -n "$codex_target" ] \
        || codex_target="$(codex_native_thread "$sname" "$cxhome")"
      [ -n "$codex_target" ] \
        || codex_target="$(codex_registered_thread "$sname" "$cxhome")"
    fi
  fi

  # Resume on every respawn (hasRun already set); the kickoff prompt fires
  # only on the very first spawn. The default resume steer both continues
  # unfinished work AND lets an already-finished task exit instead of
  # looping — resumePrompt overrides it per session.
  resuming=false; prompt="$ip"
  if [ "$hasrun" = true ]; then
    resuming=true
    if [ -n "$rp" ]; then
      prompt="$rp"
    elif [ "$agent" = claude ] && ! claude_transcript_has_work "$bid"; then
      # /clear (or any respawn before a first real prompt lands) leaves a
      # transcript that exists but holds no actual work — see
      # claude_transcript_has_work. Run the normal kickoff instead of
      # claiming an interruption nothing backs up.
      prompt="$ip"
    elif { [ "$agent" = claude ] || { [ "$agent" = codex ] \
           && [ -n "$codex_target" ]; }; } \
         && restart_notice_wanted "$sname" "$bid" "$agent"; then
      # An interrupted session is caught up by --resume but starts no turn of
      # its own, so a session with outstanding work waits forever unless this
      # prompt starts one (issue #548). What it must NOT do is imply the
      # transcript is all there is to check: the events that decide whether
      # the work is still needed fired while the box was down, and no sender
      # replays them.
      prompt="You were interrupted and automatically restarted (agent-box session $bid). Your transcript is resumed, but no event that fired while you were down was replayed. Check the current state of whatever you were waiting on -- CI and reviews on a PR you opened, an issue you claimed -- and run 'agent-box-webhook status' to confirm both your subscriptions and their delivery peer are live, then subscribe again if they are not. Continue from there. If the work is already finished, say so in one line and stop rather than redoing it."
    else
      # Nothing outstanding (restart_notice_wanted), or the notice is turned
      # off: --resume restores the transcript on its own, so the agent wakes
      # up mid-transcript exactly as `claude --resume` would outside
      # agent-box, with nothing here claiming an interruption for it.
      prompt=""
    fi
  fi

  # Build the command with printf %q so runtime-provided fields
  # (extraArgs, remoteControlName, cwd, prompts, ids) can't inject into
  # the tmux command line — the runtime equivalent of lib.escapeShellArg.
  cmd="$(printf '%q' "$bin")"
  # extraArgs are appended by every branch below.
  append_extra() {
    while IFS= read -r xarg; do
      cmd="$cmd $(printf '%q' "$xarg")"
    done < <($JQ -r '.extraArgs // [] | .[]' <<<"$sjson")
  }
  # The codex resume arm builds its own `resume <target>`. A persisted
  # `resume THREAD_ID` in extraArgs (agent-box-session add NAME --harness
  # codex -- resume ID) would make a second one and codex would die with
  # "unexpected argument" (issue 845), so drop that leading pair there.
  append_extra_sans_resume() {
    while IFS= read -r xarg; do
      cmd="$cmd $(printf '%q' "$xarg")"
    done < <($JQ -r '(.extraArgs // []) as $a
      | (if ($a[0] // "") == "resume"
         then ($a[1:] | if (.[0] // "") == "--" then .[2:]
                        elif ((.[0] // "-") | startswith("-")) then .
                        else .[1:] end)
         else $a end) | .[]' <<<"$sjson")
  }
  # Both Claude Remote Control forms use the same human-facing name. Derive
  # it once before the interactive/server split so the two surfaces cannot
  # drift onto different host-label rules.
  if [ "$agent" = claude ] \
       && { [ "$rc" = true ] || [ "$rcdaemon" = true ]; } \
       && [ -z "$rcname" ]; then
    # AGENT_BOX_HOST_LABEL comes from remoteControlHost, then web.domain.
    # The kernel hostname is only the last fallback because a cloud kernel
    # name is usually an internal address nobody recognises in the app.
    host="${AGENT_BOX_HOST_LABEL:-}"
    if [ -z "$host" ] && [ -r /proc/sys/kernel/hostname ]; then
      read -r host < /proc/sys/kernel/hostname || host=
    fi
    rcname=$USER-$sname
    [ -z "$host" ] || rcname="$rcname@$host"
  fi
  # Autonomy for the codex TUI arms. skipPermissions = true takes the
  # documented flag. skipPermissions = false has to UNDO the box-wide default
  # when services.agent-box.codexFullAccess wrote /etc/codex/config.toml
  # (issue 234) — otherwise the session silently inherits full access from
  # that system layer and the per-session opt-out means nothing. The unit
  # exports AGENT_BOX_CODEX_FULL_ACCESS only when that file exists, because
  # without it codex's own defaults (which depend on project trust) are the
  # right answer and pinning would change them.
  codex_autonomy() {
    [ -z "${codex_local_arg:-}" ] || cmd="$cmd $codex_local_arg"
    if [ "$skip" = true ]; then
      cmd="$cmd --dangerously-bypass-approvals-and-sandbox"
    elif [ -n "${AGENT_BOX_CODEX_FULL_ACCESS:-}" ]; then
      cmd="$cmd -c approval_policy=on-request -c sandbox_mode=workspace-write"
    fi
  }
  case "$agent" in
    claude)
      if [ "$rcdaemon" = true ]; then
        # Claude's server is already a foreground process, unlike Codex's
        # detached app-server daemon, so tmux can own it directly. The server
        # creates and resumes its own conversations; do not append this
        # agent-box entry's session id, prompt, channels or hook settings,
        # which are flags for one interactive TUI and are rejected or
        # meaningless here. Server flags supplied through extraArgs follow
        # ours so an explicit --spawn/--capacity remains possible.
        cmd="$cmd remote-control --name $(printf '%q' "$rcname")"
        [ "$skip" = true ] \
          && cmd="$cmd --permission-mode bypassPermissions"
        append_extra
      else
        [ "$skip" = true ] && cmd="$cmd --dangerously-skip-permissions"
        if [ "$rc" = true ]; then
          cmd="$cmd --remote-control $(printf '%q' "$rcname")"
        fi
      fi
      if [ "$rcdaemon" != true ]; then
        # The SessionStart hook that records the live session id (see the
        # segment-rotation block above). ADDITIONAL settings only: claude
        # merges the file on top of the user/project settings.json, which
        # stay untouched, so only supervisor-spawned sessions carry the hook.
        [ -n "${AGENT_BOX_CLAUDE_SETTINGS:-}" ] \
          && cmd="$cmd --settings $(printf '%q' "$AGENT_BOX_CLAUDE_SETTINGS")"
        # Turn the webhook channel ON for this session (issue #257). Seeding
        # enabledPlugins (above) and allowedChannelPlugins (remote-settings.json)
        # only makes the plugin loadable and NAMABLE; --channels is what makes
        # claude accept its notifications/claude/channel messages. Without it a
        # session connects the MCP server, answers webhook_subscribe happily, and
        # then DROPS every event the receiver forwards to it - logging "Channel
        # notifications skipped: server plugin:local-webhook:local-webhook not in
        # --channels list for this session" and nothing else. That looked exactly
        # like a quiet repo, so it went unnoticed for weeks: no delivery ever
        # reached a live session, and only the dispatch path (--deliver-to
        # subagent, which hands the event to a NEW session as its prompt) worked.
        # The value is a TAGGED ref, plugin:<plugin>@<marketplace> - not the
        # plugin:<plugin>:<server> id the skip message prints. Placed before
        # append_extra so a session that names its own channels appends to (or
        # overrides) ours rather than the other way round.
        channels=""
        [ -z "${AGENT_BOX_WEBHOOK_REPO:-}" ] \
          || channels="plugin:$WEBHOOK_PLUGIN_REF"
        if "$JQ" -e '.whatsapp == true' <<<"$sjson" >/dev/null; then
          channels="$channels plugin:$WHATSAPP_PLUGIN_REF"
        fi
        [ -z "$channels" ] || cmd="$cmd --channels $channels"
        # Our own id: --resume it on respawn (exact, so concurrent sessions
        # never cross), but only when a transcript actually exists - else
        # reuse it as a fresh --session-id rather than erroring on resume.
        if [ -n "$bid" ]; then
          if [ "$resuming" = true ] && claude_has_transcript "$bid"; then
            cmd="$cmd --resume $(printf '%q' "$bid")"
          else
            cmd="$cmd --session-id $(printf '%q' "$bid")"
          fi
        fi
        append_extra
        # End-of-options guard before the positional prompt. Several claude
        # flags are VARIADIC (--channels, --add-dir, --allowedTools,
        # --betas, ...), so a session whose extraArgs end in one swallow the
        # prompt as one more value of that flag. The launch then dies in
        # argument parsing before the TUI ever starts, and the error quotes
        # our own prompt back as the offending value:
        #   --channels entries must be tagged: You were interrupted and
        #   automatically restarted (agent-box session <uuid>) ...
        # "--" ends option parsing, so the prompt stays positional whatever
        # extraArgs contain. Harmless when extraArgs are empty.
        [ -n "$prompt" ] && cmd="$cmd -- $(printf '%q' "$prompt")"
      fi
      ;;
    codex)
      # `codex app-server daemon` refuses to start unless the standalone
      # installer layout exists at a fixed path under $CODEX_HOME, so seed
      # it with the binary we are about to launch — here, at session start,
      # rather than when codex was installed (issue #572, and see
      # mirror_codex_standalone for why install time cannot be made to
      # cover every path). Unconditional across the rc/TUI branches below:
      # a TUI session does not need the layout, but it costs two symlinks
      # and it means a box whose first codex session is a TUI one is
      # already correct when someone later adds a remote-controlled one.
      # resolve_codex_home, not a bare $CODEX_HOME: this process never
      # sources this session's profile, only AGENT_BOX_ENV_EXEC does, once
      # inside the pane, so the supervisor's own environment cannot see a
      # profile's override here.
      _cx_mirror="$(resolve_codex_home "$sprofile" && printf x)"
      mirror_codex_standalone "$bin" "${_cx_mirror%x}"
      # Newer Codex TUIs can delegate to a shared server whose launch
      # environment belongs to another session. Keep ordinary terminal
      # sessions local so SessionStart sees this pane's launch id. Older
      # versions already run locally and do not recognize this flag.
      codex_local_arg=""
      if [ "$rcdaemon" != true ] && timeout --kill-after=1s 2s "$bin" --help 2>/dev/null \
          | $GREP -F -- '--no-daemon' >/dev/null; then
        codex_local_arg=--no-daemon
      fi
      if [ "$rcdaemon" = true ]; then
        # Codex remote control uses a dedicated app-server daemon, not a
        # TUI flag (issue 103), whereas claude takes a
        # `--remote-control <name>` flag on its normal TUI. So a
        # remote-controlled codex session runs a DIFFERENT program: the
        # foreground supervisor wrapper (the daemon itself detaches —
        # see codexRemoteControl), which takes the host label and then
        # the codex binary as its first two args and forwards the rest to
        # `app-server daemon start`. That subcommand rejects
        # --dangerously-bypass-approvals-and-sandbox, so honour
        # skipPermissions via the two -c overrides that flag sets
        # (codex's documented config-override path). A bare value that
        # isn't valid TOML is taken as a string literal, so no quoting is
        # needed.
        #
        # WARNING: those overrides do NOT reach the app-server today (issue
        # 234). `daemon start` parses them, then spawns the app-server with a
        # fixed argv, so the process that serves every remote thread runs on
        # the box's config alone — measured on a live box, and the reason a
        # paired phone still asked for approvals. What actually applies is
        # /etc/codex/config.toml (services.agent-box.codexFullAccess). The
        # flags stay: they cost nothing and become correct the day upstream
        # forwards them.
        #
        # remoteControlName is claude-only: the codex daemon takes
        # its machine name from gethostname(2) with no override, so the
        # wrapper gives it the host label through a private UTS namespace
        # instead (see codexRemoteControl). Pairing the
        # Codex apps to a running daemon uses `codex remote-control
        # pair`; the standalone-path shim seeded just above is what lets
        # the Nix codex serve as the app-server. The daemon itself takes no
        # prompt, so the wrapper queues one to the subscribed Codex task after
        # bringing the daemon back. The target is empty until a task in this
        # agent-box session has subscribed successfully.
        cmd="$(printf '%q' "${AGENT_BOX_CODEX_RC:?}") $(printf '%q' "${AGENT_BOX_HOST_LABEL:-}")"
        cmd="$cmd $(printf '%q' "$codex_target") $(printf '%q' "$prompt")"
        cmd="$cmd $(printf '%q' "$bin")"
        if [ "$skip" = true ]; then
          cmd="$cmd -c approval_policy=never -c sandbox_mode=danger-full-access"
        fi
        append_extra
      elif [ "$resuming" = true ]; then
        # Find THIS session's transcript by our injected marker. A concrete
        # match → resume it; no match → start fresh (never `resume --last`,
        # which could grab a sibling session's transcript in a shared cwd).
        # "--" before the positionals for the same reason as claude's:
        # codex's -i/--image takes MULTIPLE files, so extraArgs ending in
        # it would otherwise eat the resume target and the prompt. Here
        # "--" also protects the target, which `resume` reads as its first
        # positional (SESSION_ID) and the prompt as its second.
        if [ -n "$codex_target" ]; then
          cmd="$cmd resume"
          codex_autonomy
          append_extra_sans_resume
          cmd="$cmd -- $(printf '%q' "$codex_target")"
          [ -n "$prompt" ] && cmd="$cmd $(printf '%q' "$prompt")"
        else
          codex_autonomy
          append_extra
          [ -n "$prompt" ] && cmd="$cmd -- $(printf '%q' "[agent-box session $bid] $prompt")"
        fi
      else
        codex_autonomy
        append_extra
        # Stamp the box id into the kickoff prompt so the transcript is
        # findable on resume; skip the stamp when there's no prompt (an
        # interactive session with no task shouldn't burn an opening turn).
        # "--" as above: a trailing -i/--image in extraArgs would swallow
        # the prompt and codex would open with no task at all.
        if [ -n "$prompt" ]; then
          cmd="$cmd -- $(printf '%q' "[agent-box session $bid] $prompt")"
        fi
      fi
      if [ "$rcdaemon" != true ]; then
        # env-exec loads the profile before this wrapper sets the actual
        # Codex owner pid. Nested CLIs inherit it and the hook rejects them.
        cmd="$(printf '%q' "$BASH") -c $(printf '%q' 'export AGENT_BOX_CODEX_PID=$$; exec "$@"') agent-box-codex $cmd"
      fi
      ;;
    gemini)
      # Gemini CLI. -i runs the kickoff prompt and then stays interactive
      # (plain `gemini PROMPT` also does, but -i cannot be mistaken for the
      # headless -p). gemini_prepare_cmd handles GEMINI_CLI_HOME resolution
      # (including worktree-relative paths and empty HOME -> TMPDIR fallback),
      # project/worktree-scoped transcript classification, approval-mode
      # deduplication, per-session --session-file aliasing and retryable
      # imports, kickoff acceptance tracking, reserved ID handling, explicit
      # --resume preservation, and `-i` before `--`.
      gemini_stmp="$SESSION_TMP_DIR/$sname"
      gemini_stmp_ok=false
      if [ ! -L "$SESSION_TMP_DIR" ] && [ ! -L "$gemini_stmp" ]; then
        mkdir -p -m 700 "$SESSION_TMP_DIR" "$gemini_stmp" 2>/dev/null \
          && chmod 700 "$SESSION_TMP_DIR" "$gemini_stmp" 2>/dev/null \
          && gemini_stmp_ok=true
      fi
      if [ "$gemini_stmp_ok" = true ]; then
        gemini_pane_tmp="$gemini_stmp"
      else
        gemini_pane_tmp="${TMPDIR:-}"
      fi
      gemhome=""
      gemini_prepare_cmd || return 0
      ;;
    shell)
      append_extra
      ;;
    *)
      # Unknown/future harness: pass the prompt positionally (the common
      # convention) but skip id/resume wiring we can't verify.
      append_extra
      [ -n "$prompt" ] && cmd="$cmd $(printf '%q' "$prompt")"
      ;;
  esac
  if [ "$agent" = claude ]; then
    # Upstream claude-code bug: the client persists only
    # channelsEnabled to ~/.claude/remote-settings.json, losing the
    # org's channel-plugin allowlist; the next launch trusts the stale
    # cache and silently drops every channel notification. Clearing
    # the cache before each claude launch forces a full policy fetch.
    rm -f "$HOME"/.claude/remote-settings.json
    whatsapp_enabled="$($JQ -r '.whatsapp == true' <<<"$sjson")"
    seed_claude_state "$wd" "$skip" "$whatsapp_enabled" "$rcdaemon"
  elif [ "$agent" = codex ]; then
    seed_codex_state "$wd" "$sprofile" "$bin"
  fi
  # Seed the minimal editable AGENTS.md (points at the read-only canonical
  # guide) IFF absent, so the agent's own edits or a repo checkout there
  # never get clobbered. Not for shell sessions: no agent reads it there,
  # and scratch dirs shouldn't get littered. Unset (the user opted out with
  # agentsMd = null) seeds nothing.
  if [ -n "${AGENT_BOX_AGENTS_POINTER:-}" ] \
       && [ "$agent" != shell ] && [ ! -e "$wd/AGENTS.md" ]; then
    mkdir -p "$wd"
    install -m 0644 "$AGENT_BOX_AGENTS_POINTER" "$wd/AGENTS.md"
  fi
  # claude reads CLAUDE.md and NEVER AGENTS.md (issue #305), so the file
  # seeded above reaches a claude session only through a symlink. Two are
  # needed, one per memory scope: the project-scope one points at the
  # sibling AGENTS.md (relative target — a symlink, unlike a claude
  # `@import`, has no trouble reaching outside the project tree, but
  # AGENTS.md happens to sit right beside it), and the user-scope one
  # points straight at the canonical /etc guide, so it stays live across
  # box updates without ever being reseeded. Both IFF absent, so a repo's
  # own CLAUDE.md and any hand edits survive; the notes symlink only when
  # there IS an AGENTS.md beside it to point at (the line above just made
  # sure of that, unless the user opted out or something else owns the
  # file).
  if [ "$agent" = claude ]; then
    if [ -n "${AGENT_BOX_AGENTS_POINTER:-}" ] \
         && [ -e "$wd/AGENTS.md" ] && [ ! -e "$wd/CLAUDE.md" ]; then
      ln -s AGENTS.md "$wd/CLAUDE.md"
    fi
    if [ -n "${AGENT_BOX_GUIDE_TARGET:-}" ] \
         && [ ! -e "$HOME/.claude/CLAUDE.md" ]; then
      mkdir -p "$HOME"/.claude
      ln -s "$AGENT_BOX_GUIDE_TARGET" "$HOME"/.claude/CLAUDE.md
    fi
  fi
  # codex reads AGENTS.md natively, so it needs no rename — but only from
  # the project root DOWN to the cwd, plus one global file at
  # $CODEX_HOME/AGENTS.md. The seeded $wd/AGENTS.md therefore stops
  # reaching it the moment a session works inside a checkout below $wd,
  # which is what a session doing real work does. The global file is the
  # scope that survives that, so point it at the canonical guide — the
  # exact counterpart of claude's ~/.claude/CLAUDE.md above. IFF absent, so
  # an agent's own global instructions win. resolve_codex_home, not a bare
  # $CODEX_HOME, for the same reason the standalone mirror above needs it:
  # a profile's override never reaches this process's own environment.
  if [ "$agent" = codex ] && [ -n "${AGENT_BOX_GUIDE_TARGET:-}" ]; then
    cxhome="$(resolve_codex_home "$sprofile" && printf x)"
    cxhome="${cxhome%x}"
    if [ ! -e "$cxhome/AGENTS.md" ]; then
      mkdir -p "$cxhome"
      ln -s "$AGENT_BOX_GUIDE_TARGET" "$cxhome/AGENTS.md"
    fi
  fi
  # gemini reads GEMINI.md (never AGENTS.md) from the project root down,
  # plus one global file at $GEMINI_CLI_HOME/.gemini/GEMINI.md (defaulting to
  # ~/.gemini/GEMINI.md): the same two scopes as claude's CLAUDE.md, handled
  # the same way - a project-scope symlink to the seeded AGENTS.md and a
  # user-scope one to the canonical guide, both IFF absent so a repo's own
  # GEMINI.md and hand edits survive. resolve_gemini_home matches env-exec.py's
  # env-store + profile precedence, just like resolve_codex_home above.
  if [ "$agent" = gemini ]; then
    if [ -n "${AGENT_BOX_AGENTS_POINTER:-}" ] \
         && [ -e "$wd/AGENTS.md" ] && [ ! -e "$wd/GEMINI.md" ]; then
      ln -s AGENTS.md "$wd/GEMINI.md"
    fi
    if [ -n "${AGENT_BOX_GUIDE_TARGET:-}" ] && [ "${gemini_defer_global_guide:-false}" != true ]; then
      if [ -z "${gemhome:-}" ]; then
        gemhome="$(resolve_gemini_home "$sprofile" "${gemini_pane_wd:-$wd}" "${gemini_pane_tmp:-}" && printf x)"
        gemhome="${gemhome%x}"
      fi
      if [ -e "$gemhome/.gemini/GEMINI.md" ]; then
        rm -f "$SESSION_STATE_DIR/pending-guides/$sname.json" 2>/dev/null || :
      elif mkdir -p "$gemhome/.gemini" 2>/dev/null \
           && ln -s "$AGENT_BOX_GUIDE_TARGET" "$gemhome/.gemini/GEMINI.md" 2>/dev/null; then
        rm -f "$SESSION_STATE_DIR/pending-guides/$sname.json" 2>/dev/null || :
      fi
    fi
  fi
  # The env-exec wrapper loads ~/.config/agent-box/env NOW — at spawn
  # time, not unit start — then execs the agent (issue 89), so
  # settings-page secrets land on the next session (re)start.
  # The epilogue then sorts the agent's exit (the wrapper execs the
  # agent, so the exit status is the agent's) into the three cases:
  #   exit 0 — somebody ASKED it to quit (/quit, Ctrl+D): record
  #     stopped=true so the reconcile loop leaves the session down
  #     instead of respawning-and-resuming it (issue #167);
  #     `agent-box-session restart` clears the flag and revives it.
  #   non-zero — a POST-MORTEM shell: the dead session stays
  #     attachable for inspection and is NOT respawned over.
  #   killed (restart, reboot, Spot stop) — the pane ends without
  #     reaching either branch, so the reconcile loop respawns it.
  # Remote Control servers opt out of the parking branch. A zero exit is a
  # server ending, not one app-created conversation asking to be parked, so
  # let reconciliation bring the server back. `agent-box-session stop` kills
  # the pane outside this epilogue and remains the deliberate way to park it.
  # Codex needs this because its wrapper's health loop returns 0 when the
  # detached daemon dies; Claude needs the same ownership rule because one
  # foreground server owns several conversations.
  # Both branches call the epilogue, and the crash branch hands it the
  # agent's own exit status: `$?` inside the group is the status of whichever
  # command in the && list failed, which is the agent (the epilogue itself
  # always exits 0). Escaped, because this string is expanded by the pane's
  # shell and not by this one. Recording the crash is what lets every reader
  # tell a post-mortem bash pane from a running agent (issue #516) — tmux
  # only ever says the pane is alive.
  _mark="${AGENT_BOX_MARK_STOPPED:?}"
  _qname="$(printf '%q' "$sname")"
  epilogue=" && $_mark $_qname 0 || { $_mark $_qname \$?; exec bash; }"
  if [ "$rcdaemon" = true ]; then
    epilogue=" || { $_mark $_qname \$?; exec bash; }"
  fi
  # shell — the pane IS a login shell, so there is no separate agent whose
  # crash would be worth a nested post-mortem bash; whatever code it exits
  # with, typing `exit` (or Ctrl-D) is always the user asking to be done, not
  # a crash to self-heal over (issue #678). `;` runs the mark unconditionally,
  # unlike the `&&`/`||` pair above, and it is always told status 0 so the
  # session parks (stopped=true) instead of a spurious `died` — matching
  # `/quit` on every other harness: park, don't respawn, and `agent-box-session
  # restart` brings a fresh shell back on request.
  [ "$agent" = shell ] && epilogue=" ; $_mark $_qname 0"
  # A delete (settings page / agent-box-session rm: delist THEN kill) or
  # a stop (agent-box-session stop: flag THEN kill) can land while this
  # function is preparing the spawn — their kill hits the OLD session
  # and this spawn would resurrect it as a live session the reconcile
  # loop never kills (it tolerates unmanaged sessions on purpose, and
  # skips stopped ones): a permanent leak. Re-check the CURRENT file at
  # the last moment, and verify again AFTER the spawn — a delist/stop
  # landing before the post-check is honored here by killing what we
  # just started; one landing after it sees the session live and kills
  # it itself. (Seen as a CI flake in the sessions VM test, run
  # 30740226645.)
  listed() {
    $JQ -e --arg s "$sname" \
      '.sessions | has($s) and (.[$s].stopped != true)' \
      "$REGISTRY_FILE" >/dev/null 2>&1
  }
  # Pre-check, spawn, post-check and mark_started are ONE critical section
  # (issue #254), so the post-check is exact: without the lock a delete could
  # land between the post-check and mark_started, whose read-modify-write then
  # republished the deleted entry. Everything slow is deliberately already
  # done — seed_claude_state above can spend minutes inside `claude plugin
  # marketplace update` over the network, and no lock may be held across
  # that, so the section covers only reads and writes of this file.
  # A lock this tick could not take means the section cannot be honoured, so
  # nothing is spawned (issue #633): the pre-check would be answering from a
  # document another writer is in the middle of replacing, and a session
  # started against a stale answer is one a delete has already removed. The
  # loop comes back in ~2s, which is what makes refusing cheap here; sessions
  # already running are untouched either way.
  registry_lock || return 0
  listed || { registry_unlock; return 0; }
  # Reservations also constrain seed/reboot recovery and hand-edited state.
  if capacity_notice="$("${AGENT_BOX_CAPACITY_BIN:-agent-box-session-capacity}" spawn "$REGISTRY_FILE" "$sname" 2>&1)"; then
    _capacity_waiting="${_capacity_waiting// $sname / }"
  else
    case "$_capacity_waiting" in
      (*" $sname "*) ;;
      (*) echo "supervisor: $sname waiting: $capacity_notice" >&2
          _capacity_waiting="$_capacity_waiting$sname " ;;
    esac
    registry_unlock
    return 0
  fi
  # Per-session webhook identity, passed via `tmux new-session -e` so it
  # lands in the SESSION environment — inherited by the agent AND by
  # anything the agent runs in that pane, which is what makes
  # `agent-box-webhook` work with no arguments. The daemon fans every
  # verified delivery out to all of this user's sessions; each keeps its
  # own subscription filter keyed on LOCAL_WEBHOOK_SESSION, so
  # subscriptions never leak between sessions. LOCAL_WEBHOOK_PORT=0
  # makes any webhook.py started here a pure IPC peer: the daemon owns
  # the ingress and a session must never steal it. $sname was validated
  # [A-Za-z0-9_-] above and $HOME has no spaces, so the unquoted $whargs
  # expansion stays one argument per token.
  whargs=""
  if [ -n "${AGENT_BOX_WEBHOOK_REPO:-}" ]; then
    whargs="-e LOCAL_WEBHOOK_SESSION=$USER-$sname -e LOCAL_WEBHOOK_STATE_DIR=$WEBHOOK_STATE_DIR -e LOCAL_WEBHOOK_PORT=0"
    # A Claude Remote Control daemon cannot pass --channels to the
    # conversations it starts, so channel notifications from local-webhook are
    # dropped there. This tells the plugin in each conversation to deliver
    # through Claude's cross-session inbox instead (local-channels#149). Only
    # here: a session that has the channel would get every event twice.
    if [ "$agent" = claude ] && [ "$rcdaemon" = true ]; then
      whargs="$whargs -e LOCAL_WEBHOOK_CLAUDE_DELIVERY=send"
    fi
  fi
  # AGENT_BOX_SESSION_ID rides the same session environment: it is the
  # launch id the SessionStart hook keys its live-id record by (the
  # segment-rotation block above). Quoted on its own — unlike $whargs it
  # is runtime data from sessions.json, not supervisor-built tokens.
  # 9>&- closes the registry lock fd for this child: `new-session` STARTS the
  # tmux server when none is running, and that server daemonizes and outlives
  # us — inheriting the fd would hand it the lock forever and wedge every
  # other writer (the lock lives on the open file description, not the pid).
  # AGENT_BOX_PROFILE rides the same session environment, for the env-exec
  # wrapper's profile overlay (and so anything running in the pane can say
  # which profile it is). Charset-checked above, like $sname.
  pargs=""
  [ -n "$sprofile" ] && pargs="-e AGENT_BOX_PROFILE=$sprofile"
  # $sname was charset-checked above. A failed mkdir leaves TMPDIR unset, as
  # before, and must not stop the session from starting. For gemini, the temp
  # dir setup already ran before gemini_prepare_cmd so command preparation and
  # tmux agree on the exact TMPDIR the pane receives.
  stmp="$SESSION_TMP_DIR/$sname"
  if [ "$agent" = gemini ]; then
    if [ "${gemini_stmp_ok:-false}" = true ] \
         && [ ! -L "$SESSION_TMP_DIR" ] && [ ! -L "$stmp" ] && [ -d "$stmp" ]; then
      pargs="$pargs -e TMPDIR=$stmp"
    fi
  else
    # mkdir -m only sets the mode of a dir it creates, so chmod the pair too: a
    # dir left by an older run or another tool must not stay open.
    if [ ! -L "$SESSION_TMP_DIR" ] && [ ! -L "$stmp" ]; then
      mkdir -p -m 700 "$SESSION_TMP_DIR" "$stmp" 2>/dev/null &&
        chmod 700 "$SESSION_TMP_DIR" "$stmp" 2>/dev/null &&
        pargs="$pargs -e TMPDIR=$stmp"
    fi
  fi
  pane_wd="$wd"
  if [ "$agent" = gemini ] && [ -n "${gemini_pane_wd:-}" ]; then
    if [ -d "$gemini_pane_wd" ]; then
      pane_wd="$gemini_pane_wd"
    else
      echo "supervisor: $sname: Gemini worktree '$gemini_pane_wd' disappeared before launch; aborting spawn" >&2
      registry_unlock
      return 0
    fi
  fi
  if [ "$agent" = gemini ] && [ -n "${gemini_record_kickoff_id:-}" ]; then
    if ! record_gemini_kickoff_id "$sname" "$gemini_record_kickoff_id"; then
      echo "supervisor: $sname: failed to persist Gemini replacement session '$gemini_record_kickoff_id'; aborting spawn" >&2
      registry_unlock
      return 0
    fi
  fi
  if $TMUX new-session -d -s "$sname" -c "$pane_wd" $whargs $pargs \
       -e AGENT_BOX_SESSION_ID="$bid" \
       "${AGENT_BOX_ENV_EXEC:?} $cmd$epilogue" 9>&-; then
    if ! listed; then
      registry_unlock
      $TMUX kill-session -t "=$sname" 2>/dev/null || true
      return 0
    fi
    # Record the id this spawn launched with, whenever that is not already
    # what the record says: a first spawn, an adopted rotation, and the one
    # respawn that migrates a session predating the side file (issue #282).
    # Writing only on a CHANGE matters because a session that cannot start —
    # a claude with no credentials, say — is respawned every couple of
    # seconds, and neither file should be rewritten on that loop.
    #
    # The registry mirror is narrower still: it is a read-modify-write of the
    # file everything else edits, held under the registry lock, so it runs
    # only on a first-ever spawn or an adopted rotation — exactly when it has
    # something new to say. (Both ordered after the delist post-check:
    # mark_started's jq assignment would otherwise re-create a just-deleted
    # session as a stub entry, and the side file of a session deleted in this
    # window is left to the sweep.)
    if [ "$bid" != "$recorded" ] || [ "$rotated" = true ]; then
      record_launch "$sname" "$bid"
    fi
    if [ "$agent" = claude ] && [ "$rcdaemon" != true ]; then
      record_native_session "$sname" "$bid"
    elif [ "$agent" = codex ] && [ "$rcdaemon" != true ] \
         && [ -n "$codex_target" ]; then
      record_native_session "$sname" "$codex_target"
    elif [ "$agent" = gemini ]; then
      if [ -z "${gemini_record_kickoff_id:-}" ]; then
        [ -z "${gemini_record_id:-}" ] || record_gemini_session "$sname" "$gemini_record_id"
      fi
      [ -z "${gemini_record_import_alias:-}" ] || record_gemini_import_alias "$sname" "$gemini_record_import_alias"
      [ -z "${gemini_record_import_export_count:-}" ] || record_gemini_import_export_count "$sname" "$gemini_record_import_export_count"
      [ -z "${gemini_record_worktree_path:-}" ] || record_gemini_worktree_path "$sname" "$gemini_record_worktree_path"
      if [ "${gemini_defer_global_guide:-false}" = true ] \
           && [ -n "${AGENT_BOX_GUIDE_TARGET:-}" ] \
           && [ -n "${gemini_defer_worktree_path:-}" ] \
           && [ -n "${gemhome:-}" ]; then
        record_gemini_pending_guide "$sname" "$gemini_defer_worktree_path" "$gemhome"
      fi
    fi
    if [ "$agent" = gemini ] \
         && { [ "${gemini_import_pending:-false}" = true ] || [ "${gemini_kickoff_pending:-false}" = true ]; }; then
      if [ "$launched" != true ] || [ "$rotated" = true ]; then
        mark_started "$sname" "$bid" keep_prompt || true
      fi
    elif [ "$launched" != true ] || [ "$rotated" = true ] \
         || { [ "$agent" = gemini ] && [ "${gemini_import_confirmed:-false}" = true ]; }; then
      if mark_started "$sname" "$bid"; then
        if [ "$agent" = gemini ] && [ "${gemini_clear_kickoff_id:-false}" = true ]; then
          clear_gemini_kickoff_id "$sname"
        fi
      fi
    fi
    # A crash recorded died=<status> (src/mark-stopped.sh) and left a
    # post-mortem pane behind. THIS spawn is the answer to it, so the flag
    # goes: a stale one would leave every reader calling a healthy session
    # dead, which is issue #516 with the sign flipped. Guarded on the flag
    # being there, so an ordinary respawn still rewrites nothing.
    if [ -n "$died" ]; then
      registry_edit --arg s "$sname" \
        'if .sessions | has($s) then del(.sessions[$s].died) else . end' \
        2>/dev/null || true
    fi
  fi
  registry_unlock
}

# Sweep webhook filter files left by sessions that are no longer listed.
# 'agent-box-session rm' and the settings page now prune their own, so this
# is the backstop for the two paths that cannot: sessions delisted while the
# unit was down, and every orphan that accumulated before the prune existed.
# Startup only — the reconcile loop below runs every 2s and this reads a
# directory; the set only changes on a delist, which both delete paths
# already handle.
#
# Deliberately keyed on the sessions FILE, not on tmux liveness: a listed
# session that is merely down (stopped, or between respawns) keeps its
# subscriptions. Only "$USER-<name>" files are candidates, which leaves the
# shared filter.dispatch.json (standing watches, not owned by any session)
# and the bare filter.json untouched.
sweep_orphan_filters() {
  _sd="${LOCAL_WEBHOOK_STATE_DIR:-$HOME/.local/state/local-webhook}"
  [ -d "$_sd" ] || return 0
  for _f in "$_sd"/filter."$USER"-*.json; do
    [ -e "$_f" ] || continue
    _n=${_f##*/filter."$USER"-}; _n=${_n%.json}
    case "$_n" in (*[!A-Za-z0-9_-]*|"") continue ;; esac
    # A file jq cannot answer for is left alone: a transient read error must
    # not be read as "this session is gone" and unsubscribe a live session.
    if $JQ -e --arg s "$_n" '.sessions | has($s)' "$REGISTRY_FILE" >/dev/null 2>&1; then
      continue
    elif $JQ -e . "$REGISTRY_FILE" >/dev/null 2>&1; then
      rm -f "$_f"
    fi
  done
}
sweep_orphan_filters

# The personal WhatsApp transport belongs to the user, not a tmux session.
# Run it inside this unit's cgroup so a host restart stops and revives it
# without consuming one of the interactive session slots. Pairing writes the
# ready marker only after credentials have been saved; removing it stops the
# child. The pinned helper refreshes the optional runtime before every start,
# so a box update cannot leave an older home-directory bridge running until
# the user pairs again (issue #804).
whatsapp_pid=""
whatsapp_last_start=0
supervise_whatsapp() {
  ready="$HOME/.local/state/local-whatsapp/ready"
  if [ ! -f "$ready" ]; then
    if [ -n "$whatsapp_pid" ]; then
      kill "$whatsapp_pid" 2>/dev/null || true
      whatsapp_pid=""
    fi
    return
  fi
  whatsapp="${AGENT_BOX_WHATSAPP_BIN:-}"
  [ -x "$whatsapp" ] || return
  if [ -n "$whatsapp_pid" ] && kill -0 "$whatsapp_pid" 2>/dev/null; then
    return
  fi
  now="$(date +%s)"
  [ "$((now - whatsapp_last_start))" -ge 10 ] || return
  whatsapp_last_start="$now"
  session_cli="$(command -v agent-box-session)" || return
  codex_cli="$(agent_bin codex stable 2>/dev/null)" || codex_cli=""
  # Diagnostic receipts are opt-in from the env store; this unit does not load
  # the store itself, so read the one setting the bridge honours.
  # The message router's switches come from the store the same way, so
  # saving AGENT_BOX_WHATSAPP_ROUTER=off or a router backend/model takes
  # effect at the next bridge start. Empty keeps the bridge's default.
  wa_debug=""; wa_router=""; wa_backend=""; wa_model=""
  # LOCAL_WHATSAPP_PREFIX is different: an explicitly empty value turns the
  # "@agent " requirement off, so unset and empty must stay distinguishable.
  # It is only passed to the bridge when the store defines it (issue #1089).
  wa_prefix_env=()
  envstore="${AGENT_BOX_ENVSTORE_BIN:-}"
  if [ -x "$envstore" ]; then
    wa_env="$("$envstore" json 2>/dev/null)" || wa_env=""
    if [ -n "$wa_env" ]; then
      wa_debug="$("$JQ" -r '.LOCAL_WHATSAPP_DEBUG // empty' <<<"$wa_env" 2>/dev/null)" || wa_debug=""
      wa_router="$("$JQ" -r '.AGENT_BOX_WHATSAPP_ROUTER // empty' <<<"$wa_env" 2>/dev/null)" || wa_router=""
      wa_backend="$("$JQ" -r '.AGENT_BOX_ROUTER_BACKEND // empty' <<<"$wa_env" 2>/dev/null)" || wa_backend=""
      wa_model="$("$JQ" -r '.AGENT_BOX_ROUTER_MODEL // empty' <<<"$wa_env" 2>/dev/null)" || wa_model=""
      if [ "$("$JQ" -r 'if (type == "object" and has("LOCAL_WHATSAPP_PREFIX") and (.LOCAL_WHATSAPP_PREFIX | type) == "string") then "yes" else "no" end' <<<"$wa_env" 2>/dev/null)" = yes ]; then
        wa_prefix="$("$JQ" -r '.LOCAL_WHATSAPP_PREFIX' <<<"$wa_env")" || wa_prefix=""
        wa_prefix_env=("LOCAL_WHATSAPP_PREFIX=$wa_prefix")
      fi
    fi
  fi
  if [ -n "$codex_cli" ]; then
    env ${wa_prefix_env[@]+"${wa_prefix_env[@]}"} \
      LOCAL_WHATSAPP_SESSION_BIN="$session_cli" LOCAL_WHATSAPP_DEBUG="$wa_debug" \
      AGENT_BOX_WHATSAPP_ROUTER="$wa_router" AGENT_BOX_ROUTER_BACKEND="$wa_backend" \
      AGENT_BOX_ROUTER_MODEL="$wa_model" \
      LOCAL_WHATSAPP_CODEX_BIN="$codex_cli" "$whatsapp" serve &
  else
    env ${wa_prefix_env[@]+"${wa_prefix_env[@]}"} \
      LOCAL_WHATSAPP_SESSION_BIN="$session_cli" LOCAL_WHATSAPP_DEBUG="$wa_debug" \
      AGENT_BOX_WHATSAPP_ROUTER="$wa_router" AGENT_BOX_ROUTER_BACKEND="$wa_backend" \
      AGENT_BOX_ROUTER_MODEL="$wa_model" \
      "$whatsapp" serve &
  fi
  whatsapp_pid=$!
}

# local-slack (issue #864) runs in this unit's cgroup like the WhatsApp bridge:
# it is the user's connection, not a session, so it takes no session slot. It
# runs while both tokens are in the env store; clearing either stops it. The
# tokens go to the child's environment only, never its command line.
slack_tokens=""
slack_pid=""
slack_last_start=0
supervise_slack() {
  slack="${AGENT_BOX_SLACK_BIN:-}"
  envstore="${AGENT_BOX_ENVSTORE_BIN:-}"
  [ -x "$slack" ] && [ -x "$envstore" ] || return 0
  # No ingress, nowhere to emit: do not connect to Slack just to drop events.
  [ -n "${AGENT_BOX_WEBHOOK_SCRIPT:-}" ] || return 0
  # One read per tick: the store is a Python program, and this runs every 2s.
  store="$("$envstore" json 2>/dev/null)" || store="{}"
  app_token="$(printf '%s' "$store" | "$JQ" -r '.SLACK_APP_TOKEN // empty' 2>/dev/null)" || app_token=""
  bot_token="$(printf '%s' "$store" | "$JQ" -r '.SLACK_BOT_TOKEN // empty' 2>/dev/null)" || bot_token=""
  if [ -z "$app_token" ] || [ -z "$bot_token" ]; then
    if [ -n "$slack_pid" ]; then
      kill "$slack_pid" 2>/dev/null || true
      slack_pid=""
    fi
    return 0
  fi
  if [ -n "$slack_pid" ] && kill -0 "$slack_pid" 2>/dev/null; then
    # A replaced token must reach the daemon: it keeps the environment it
    # started with, and a revoked token would leave it reconnecting forever.
    [ "$app_token/$bot_token" != "$slack_tokens" ] || return 0
    kill "$slack_pid" 2>/dev/null || true
    slack_pid=""
  fi
  now="$(date +%s)"
  [ "$((now - slack_last_start))" -ge 10 ] || return 0
  slack_last_start="$now"
  slack_tokens="$app_token/$bot_token"
  # stderr goes to a file the user can read: the agent user is not in the
  # journal groups, so a bad token would otherwise crash-loop unseen. The
  # daemon logs one line per connect plus errors, so growth is slow.
  slack_log_dir="${HOME:-/tmp}/.local/state/local-slack"
  mkdir -p "$slack_log_dir" 2>/dev/null && chmod 700 "$slack_log_dir" 2>/dev/null || true
  SLACK_APP_TOKEN="$app_token" SLACK_BOT_TOKEN="$bot_token" "$slack" serve \
    2>>"$slack_log_dir/daemon.log" &
  slack_pid=$!
}

# Reclaim the supervisor's own per-session state for names the registry no
# longer lists (issue #282).
#
# Keyed on the registry, and run from the reconcile loop rather than hung off
# a delete path, because deletion is never guaranteed: nothing makes a hook
# agent call `agent-box-session rm`, a session can be delisted while this
# unit is down, and a box that upgrades into this file has no delete path to
# have taken. Both delete paths do prune their own as an OPTIMISATION — it
# closes the window in which a re-used name inherits the previous holder's
# launch id — but neither is what makes the state reclaimable.
#
# Stale state here is not merely litter: a session name is re-usable, so a
# file left by a deleted session would hand its launch id, and with it its
# transcript, to the next session that takes the name.
#
# One jq for the whole sweep, not one per file: this runs on every tick. A
# registry jq cannot answer for leaves everything alone — a transient read
# error, or a file being replaced by rename right now, must never be read as
# "no session exists". An EMPTY registry is a different answer from an
# unreadable one, and this sweeps on it: the last session deleted is exactly
# when the last file has to go.
NL="
"
sweep_session_state() {
  _listed="$($JQ -r '.sessions | keys[]' "$REGISTRY_FILE" 2>/dev/null)" || return 0
  for _f in "$SESSION_STATE_DIR"/*.json; do
    _n=${_f##*/}; _n=${_n%.json}
    # Also how an unmatched glob leaves this loop: the literal pattern is not
    # a legal session name, so nothing has to be stat'ed to skip it.
    case "$_n" in (*[!A-Za-z0-9_-]*|"") continue ;; esac
    case "$NL$_listed$NL" in (*"$NL$_n$NL"*) continue ;; esac
    rm -f "$_f"
  done
  if [ -d "$SESSION_STATE_DIR/imports" ] && [ ! -L "$SESSION_STATE_DIR/imports" ]; then
    _has_alias=false
    for _af in "$SESSION_STATE_DIR/imports"/*; do
      if [ -L "$_af" ]; then
        _has_alias=true
        break
      fi
    done
    if [ "$_has_alias" = true ]; then
      _listed_bids="$($JQ -r '
        .sessions | to_entries[]
        | select(.value.boxSessionId | type == "string" and length > 0)
        | .value.boxSessionId
      ' "$REGISTRY_FILE" 2>/dev/null)" || return 0
      _keep_aliases=""
      for _sf in "$SESSION_STATE_DIR"/*.json; do
        [ -r "$_sf" ] || continue
        _sa="$($JQ -r '.geminiImportAlias // empty' "$_sf" 2>/dev/null)" || _sa=""
        [ -n "$_sa" ] && _keep_aliases="${_keep_aliases}${_sa}${NL}"
      done
      for _af in "$SESSION_STATE_DIR/imports"/*; do
        [ -L "$_af" ] || continue
        case "$NL$_keep_aliases" in (*"$NL$_af$NL"*) continue ;; esac
        _ab="${_af##*/}"
        _ab="${_ab%.jsonl}"; _ab="${_ab%.json}"
        _ab_keep=false
        if [ -n "$_listed_bids" ]; then
          while IFS= read -r _lb; do
            [ -n "$_lb" ] || continue
            case "$_ab" in (*"-$_lb") _ab_keep=true; break ;; esac
          done <<<"$_listed_bids"
        fi
        if [ "$_ab_keep" = false ]; then
          rm -f "$_af"
        fi
      done
    fi
  fi
}

# Remove the scratch dir (see SESSION_TMP_DIR) of every session the registry no
# longer lists. Like sweep_session_state, an unreadable registry removes
# nothing. A missing or symlinked root is left alone, and so is a symlinked
# entry. It runs on the same tick as start_session, so it cannot race the
# mkdir there.
sweep_session_tmp() {
  [ -d "$SESSION_TMP_DIR" ] && [ ! -L "$SESSION_TMP_DIR" ] || return 0
  _listed="$($JQ -r '.sessions | keys[]' "$REGISTRY_FILE" 2>/dev/null)" || return 0
  for _d in "$SESSION_TMP_DIR"/*; do
    _n=${_d##*/}
    case "$_n" in (*[!A-Za-z0-9_-]*|"") continue ;; esac
    [ -d "$_d" ] && [ ! -L "$_d" ] || continue
    case "$NL$_listed$NL" in (*"$NL$_n$NL"*) continue ;; esac
    rm -rf "$_d"
  done
}

# Same backstop as sweep_session_state, for a lease (issue #535) left behind
# by a session `agent-box-session rm`'s own prune (or a hand-edited registry)
# never reached. A leftover lease is not just litter: a name is re-usable, and
# a stale "vanished"/"died:N" would hand a NEW session at that name somebody
# else's unresolved outcome the moment it is looked up.
#
# A GRACE PERIOD, not an immediate delete on a registry miss: webhook-spawn.sh
# writes the lease (lease_create) and only THEN execs into `agent-box-session
# add`, which is what actually creates the registry entry — so a lease can
# legitimately exist for a few moments before its session does. A sweep
# landing in that window would delete a lease the spawn had not even finished
# writing yet. 30s is generous next to the ~2s reconcile tick and the
# millisecond-scale gap the exec actually takes; it costs nothing but a
# slightly later cleanup for the genuinely-orphaned case this backstop exists
# for.
sweep_lease_state() {
  _listed="$($JQ -r '.sessions | keys[]' "$REGISTRY_FILE" 2>/dev/null)" || return 0
  _now="$(date +%s)" || return 0
  for _f in "$LEASE_DIR"/*.json; do
    _n=${_f##*/}; _n=${_n%.json}
    case "$_n" in (*[!A-Za-z0-9_-]*|"") continue ;; esac
    case "$NL$_listed$NL" in (*"$NL$_n$NL"*) continue ;; esac
    _mtime="$(stat -c %Y "$_f" 2>/dev/null)" || continue
    case "$_mtime" in (*[!0-9]*|"") continue ;; esac
    [ "$((_now - _mtime))" -ge 30 ] || continue
    rm -f "$_f"
  done
}

# Delist ONE-SHOT sessions that have been parked (--ephemeral, issue #167's
# other half).
#
# Parking is the right end for a NAMED session: `stopped` keeps its
# boxSessionId, which is the only record mapping the name to a conversation,
# so `agent-box-session restart` can resume it. A hook-* session has no such
# future — it is spawned for one event batch and nobody ever resumes it — so
# for those the same flag means "finished", and the entry is litter that
# outlives the work. The preamble does ask the agent to `agent-box-session rm`
# itself, but that is a request to a MODEL: `/quit` and Ctrl+D reach the clean
# exit without it, and a session parked by `agent-box-session stop` never had
# an agent to ask.
#
# Only the parked ones. A CRASH is flagged `died`, not `stopped` (issue
# #516), and only `stopped` is a reap candidate — so a hook session that died
# stays listed and attachable for inspection, exactly as before, and now says
# on every surface that that is what it is.
#
# The transcript is untouched — it lives under the harness's own state dir and
# outlives every registry entry. What goes is the name->conversation mapping,
# which is what makes the name reusable; sweep_session_state (above) then
# reclaims the launch id on this same tick, so the next holder of the name
# cannot inherit this one's transcript.
# Hibernation preserves even an ephemeral hook: its name and exact native
# conversation are needed by a later activation. Explicit stop clears that
# marker and returns the entry to the ordinary one-shot cleanup path.
reap_ephemeral() {
  _cand="$($JQ -r '.sessions | to_entries[]
                   | select(.value.ephemeral == true and .value.stopped == true
                            and .value.hibernatedAt == null)
                   | .key' "$REGISTRY_FILE" 2>/dev/null)" || return 0
  [ -n "$_cand" ] || return 0
  _gone=""
  # Same as start_session: a delist decided without the lock can revert a
  # `restart` that landed in the gap (issue #633). Next tick.
  registry_lock || return 0
  while IFS= read -r _n; do
    case "$_n" in (*[!A-Za-z0-9_-]*|"") continue ;; esac
    # A live pane still owns the name: mark-stopped runs as the epilogue of a
    # pane that is still exiting. Delisting under it would strand that pane as
    # an unmanaged tmux session the reconcile loop tolerates forever. Waiting
    # a tick costs nothing.
    $TMUX has-session -t "=$_n" 2>/dev/null && continue
    # Re-read under the lock: `restart` clears the flag, and a session revived
    # between the candidate scan and here must not be delisted by a decision
    # taken before it came back.
    $JQ -e --arg s "$_n" \
      '.sessions[$s].ephemeral == true and .sessions[$s].stopped == true
       and .sessions[$s].hibernatedAt == null' \
      "$REGISTRY_FILE" >/dev/null 2>&1 || continue
    registry_edit --arg s "$_n" 'del(.sessions[$s])'
    _gone=1
  done < <(printf '%s\n' "$_cand")
  registry_unlock
  # Startup-only otherwise, on the reasoning that both delete paths prune
  # their own filter file. This is the third delete path and it cannot, so it
  # pays for the sweep itself — only on a tick that actually delisted
  # something, which is rare.
  if [ -n "$_gone" ]; then
    sweep_orphan_filters
  fi
}

record_gemini_pending_guide() {
  [ -n "${1:-}" ] && [ -n "${2:-}" ] && [ -n "${3:-}" ] || return 0
  _pgdir="$SESSION_STATE_DIR/pending-guides"
  [ ! -L "$_pgdir" ] || return 0
  mkdir -p "$_pgdir" 2>/dev/null || return 0
  _f="$_pgdir/$1.json"
  _t="$(mktemp "$_f.XXXXXX" 2>/dev/null)" || return 0
  $JQ -n --arg wt "$2" --arg gh "$3" '{wt: $wt, gemhome: $gh}' \
    > "$_t" 2>/dev/null || { rm -f "$_t"; return 0; }
  if [ -s "$_t" ]; then
    mv -f "$_t" "$_f" 2>/dev/null || rm -f "$_t"
  else
    rm -f "$_t"
  fi
}

# Seed deferred global GEMINI.md symlinks once Gemini's `git worktree add` has
# completed checkout (<wt>/.git exists), so the first session receives the
# shipped global instructions while running without blocking worktree creation.
seed_pending_gemini_guides() {
  _pgdir="$SESSION_STATE_DIR/pending-guides"
  [ -d "$_pgdir" ] && [ ! -L "$_pgdir" ] || return 0
  _pg_listed="$($JQ -r '.sessions | keys[]' "$REGISTRY_FILE" 2>/dev/null)" || return 0
  for _pf in "$_pgdir"/*.json; do
    [ -r "$_pf" ] && [ ! -L "$_pf" ] || continue
    _pn="${_pf##*/}"; _pn="${_pn%.json}"
    case "$_pn" in (*[!A-Za-z0-9_-]*|"") continue ;; esac
    case "$NL$_pg_listed$NL" in
      (*"$NL$_pn$NL"*) ;;
      (*) rm -f "$_pf" 2>/dev/null || :; continue ;;
    esac
    if [ -z "${AGENT_BOX_GUIDE_TARGET:-}" ]; then
      rm -f "$_pf" 2>/dev/null || :
      continue
    fi
    _pwt="$($JQ -j '.wt // ""' "$_pf" 2>/dev/null && printf x)" || _pwt=""
    _pwt="${_pwt%x}"
    _pgh="$($JQ -j '.gemhome // ""' "$_pf" 2>/dev/null && printf x)" || _pgh=""
    _pgh="${_pgh%x}"
    if [ -z "$_pwt" ] || [ -z "$_pgh" ]; then
      rm -f "$_pf" 2>/dev/null || :
      continue
    fi
    if [ -d "$_pwt" ] && [ -e "$_pwt/.git" ]; then
      if [ ! -e "$_pgh/.gemini/GEMINI.md" ]; then
        if mkdir -p "$_pgh/.gemini" 2>/dev/null \
             && ln -s "$AGENT_BOX_GUIDE_TARGET" "$_pgh/.gemini/GEMINI.md" 2>/dev/null; then
          rm -f "$_pf" 2>/dev/null || :
        fi
      else
        rm -f "$_pf" 2>/dev/null || :
      fi
    fi
  done
  rmdir "$_pgdir" 2>/dev/null || :
}

# Park Claude sessions whose Remote Control conversation was archived in the
# app (#940): the TUI keeps running after the server closes the bridge, so
# nothing else ever frees the pane. Parked, not removed: `restart` resumes it.
park_archived_rc() {
  _arch="$("${AGENT_BOX_CAPACITY_BIN:-agent-box-session-capacity}" archived "$REGISTRY_FILE" 2>/dev/null)" || return 0
  while IFS= read -r _n; do
    case "$_n" in (*[!A-Za-z0-9_-]*|"") continue ;; esac
    agent-box-session stop "$_n" >/dev/null 2>&1 || true
  done < <(printf '%s\n' "$_arch")
}

# The tick's pause is a builtin `read -t` on a pipe nobody writes, not
# `sleep`: with the disk gone every exec dies at once (SIGBUS), and a
# failed `sleep 2` turned this loop into a fork storm (PR #1055).
exec {TICK_FD}<> <(:)

# Reconcile forever; systemd stop tears the whole tree down (ExecStop
# kill-server + cgroup kill), Restart=always revives a crashed loop.
# Sessions flagged stopped (a clean agent exit, or agent-box-session
# stop) stay listed but are left down until a restart clears the flag —
# except the one-shot ones, which reap_ephemeral delists instead.
while true; do
  # First, because everything below reads the registry and every one of those
  # reads answers "no sessions" to a document jq cannot parse (issue #279).
  # Corruption can arrive while the box is UP — a hand edit, a truncating
  # crash, a full disk caught mid-write by a writer that predates the atomic
  # rename — so this belongs on the tick and not only at startup, which is
  # also what makes the box come back on its own instead of waiting for
  # somebody to notice it is running nothing.
  ensure_tmux_server
  registry_selfheal "${AGENT_BOX_SESSIONS_SEED:-}"
  reap_ephemeral
  sweep_session_state
  sweep_session_tmp
  sweep_lease_state
  seed_pending_gemini_guides
  while IFS= read -r sname; do
    case "$sname" in
      (*[!A-Za-z0-9_-]*|"") continue ;;
    esac
    $TMUX has-session -t "=$sname" 2>/dev/null || start_session "$sname"
  done < <($JQ -r '.sessions | to_entries[] | select(.value.stopped != true) | .key' "$REGISTRY_FILE" 2>/dev/null)
  _arch_tick=$(( ${_arch_tick:-0} + 1 ))
  if [ $(( _arch_tick % 15 )) -eq 0 ]; then
    park_archived_rc
  fi
  sync_codex_threads
  supervise_whatsapp
  supervise_slack
  read -rt 2 -u "$TICK_FD" || :
done
