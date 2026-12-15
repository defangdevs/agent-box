set -eu
# jq/tmux resolve from PATH (system packages + every agent unit's PATH);
# the installed-agent list and default come from the AGENT_BOX_* env the
# generated wrapper exports (issue #154, Phase 2).
JQ=jq
# The session registry — where it lives, how it is locked and how it is
# rewritten — is one file every shell writer splices in (issue #254). This CLI
# is one of five writers, and the lock it takes has to be the same lock the
# supervisor, the pane epilogue, the webhook spawner and the settings daemon
# take, or it is not a lock.
#
# A lock it cannot take refuses the verb outright and writes nothing (issue
# #633). Under the `set -e` above that needs no ceremony at any call site:
# registry_ensure, registry_lock and registry_edit all return
# REGISTRY_BUSY_RC (75, EX_TEMPFAIL), so the CLI exits 75 with the library's
# own reason on stderr. That is the code a caller can retry on, and it is
# distinct from 2 (a usage error) and 1 (a write that will not work next
# time either) -- agent-box-webhook-spawn execs into this CLI and hands 75
# straight back to its dispatcher, which re-offers the batch.
REGISTRY_PROG=agent-box-session
@@include:lib/registry.sh@@
@@include:lib/lease.sh@@
# This script, for the detached half of `rm` (it must re-enter by path:
# the caller's PATH is not the waiter's).
SESSION_SELF="${AGENT_BOX_SESSION_BIN:-$0}"
AGENTS="${AGENT_BOX_AGENTS:?}"
DEFAULT_AGENT="${AGENT_BOX_DEFAULT_AGENT:?}"
# NOT ${TMUX_TMPDIR:-...}: the socket dir is the agent unit's
# RuntimeDirectory, never the caller's to choose (issue #268). Deferring to
# an inherited value let any system-wide setting repoint the whole CLI at an
# empty directory, where every verb finds no sessions and reports success --
# `programs.tmux` with secureSocket on exports TMUX_TMPDIR through
# /etc/profile, so an SSH login shell did exactly that.
export TMUX_TMPDIR="/run/agent-box-${USER:-$(id -un)}"

# tmux, which is NOT on every PATH this CLI runs from: the webhook receiver
# unit's PATH is jq, coreutils and this script, deliberately (src/webhook-spawn.sh
# says so where it pins the same binary). A `tmux` that cannot be run makes
# every verb here answer as if no session were live — `ls` reports a running
# session as merely `starting` (issue #287), and `peers` would report a busy
# box as empty, which is the reading a yield rule must never get. So take the
# pinned path when the caller has one, exactly as the settings daemon and the
# spawn wrapper do; unset means the PATH tmux, which is what a pane has.
TMUX_BIN="${AGENT_BOX_TMUX_BIN:-tmux}"
t() { "$TMUX_BIN" -L agent-box "$@"; }

# A kill that did not happen must never be reported as a removal (issue
# #268): the entry leaves sessions.json while the session keeps running, and
# nothing collects it afterwards -- the supervisor's reconcile loop is
# ensure-only and never kills. But "already gone" is success for every caller
# here, and it arrives two ways: no such session, or no server at all (killing
# the LAST session takes the server down with it, so `restart main` on a
# single-session box legitimately finds nothing). Ask tmux what is true now
# instead of matching its error text, which differs by version.
kill_session() {
  kerr="$(t kill-session -t "=$1" 2>&1)" && return 0
  t has-session -t "=$1" 2>/dev/null || return 0
  echo "agent-box-session: could not kill tmux session '$1': $kerr" >&2
  return 1
}

# Put back the archive marks a restart replaced when its kill failed: the pane
# is still running with its old marks, and a refreshed archivedAckAt would hide
# its archive warning for good (#1170). PRIOR is the JSON the restart read.
restore_archive_marks() {
  registry_lock
  # $3 is the archivedAckAt THIS restart wrote. A later restart that wrote its
  # own has taken over the marks, so leave them alone.
  registry_edit --arg n "$1" --argjson p "$2" --argjson mine "${3:-null}" \
    '(.sessions[$n] // empty | select(.archivedAckAt == $mine)) |= (del(.archivedAt) | del(.archivedAckAt)
       | if $p.archivedAt != null then .archivedAt = $p.archivedAt else . end
       | if $p.archivedAckAt != null then .archivedAckAt = $p.archivedAckAt
         else . end)'
  registry_unlock
}

usage() {
  echo "usage: agent-box-session ls | capacity"
  echo "Hook starts share one RAM-sized limit (about one/GiB); manual sessions bypass it."
  echo "Stop a hook session to free a slot. A refused start exits 75; retry is safe."
  echo "       agent-box-session peers"
  echo "       agent-box-session add [NAME] [--harness HARNESS] [--profile PROFILE]"
  echo "                             [--cwd DIR] [--remote-control true|false] [--daemon]"
  echo "                             [--prompt TEXT] [--resume-prompt TEXT] [--ephemeral]"
  echo "                             [--whatsapp true|false]"
  echo "                             [-- EXTRA_ARGS...]"
  echo "       agent-box-session rm [--now] NAME"
  echo "       agent-box-session stop NAME"
  echo "       agent-box-session hibernate [--exclude NAME...]"
  echo "       agent-box-session restart NAME | --all"
  echo "       agent-box-session route candidates | wake NAME ROUTE_ID"
  echo "       agent-box-session whatsapp candidates | ls | select NAME | activate NAME | wake NAME | clear"
  echo "                             | spawn PROFILE|default | NAME on|off|status"
  echo "       agent-box-session env ls | set KEY VALUE | set KEY --stdin | rm KEY"
  echo "         (--stdin reads the value from stdin: for a multi-line secret"
  echo "          such as a PEM, and to keep any secret out of the command line)"
  echo "NAME: letters, digits, '_' and '-', at most $NAME_MAX characters, and"
  echo "not one of: $RESERVED_NAMES (each is already a path under /<user>/). (a"
  echo "longer name would be invisible in the web UI)."
  echo "harnesses: $AGENTS (default: $DEFAULT_AGENT) — the CLI PROGRAM to run."
  echo "--profile names an agent profile (agent-box-profile ls): a harness plus"
  echo "a model, an effort level, an appended system prompt and session env."
  echo "--harness and a '-- EXTRA_ARGS' tail override what the profile resolved."
  echo "With neither --profile nor --harness, the default profile is used when"
  echo "one is set (agent-box-profile default)."
  echo "--profile HARNESS-daemon (claude-daemon, codex-daemon) is a pseudo-profile for"
  echo "--harness HARNESS --daemon. They are not files and never the default."
  echo "(--agent is the old name for --harness and still works. It is"
  echo "deprecated: claude and opencode both spell --agent for the PROFILE,"
  echo "which is this box's --profile, so the two meanings collided.)"
  echo '--cwd is where the session starts (default $HOME, shared by every'
  echo "session). To work a repo another session is already in, give this one"
  echo "a checkout of its own: git worktree add ~/worktrees/NAME -b BRANCH."
  echo "--cwd must already exist and stay inside \$HOME (like the settings"
  echo "page's add-session form); it is resolved to an absolute path before"
  echo "the session is registered, so 'add' fails up front on a typo or an"
  echo "outside path instead of registering a session that can only ever"
  echo "fail to start."
  echo "--prompt kicks the session off with a task (first spawn only); a later"
  echo "respawn resumes the prior transcript instead of redoing it."
  echo "--remote-control controls Claude's ordinary TUI mirroring and defaults to"
  echo "true (false for codex). --daemon runs the persistent multi-session process:"
  echo "'claude remote-control' or codex's app-server pairing daemon. The legacy"
  echo "'--remote-control server' spelling is accepted but deprecated."
  echo "--ephemeral marks a ONE-SHOT session: parking it (a clean agent exit, or"
  echo "'stop') delists it outright, because nobody is going to resume it. A"
  echo "CRASH still parks nothing and leaves the post-mortem shell attachable."
  echo "The transcript is kept either way; only the registry entry goes."
  echo "Listed sessions are (re)started by the per-user supervisor within ~2s."
  echo "peers: the OTHER live sessions, where each one works and what it claims"
  echo "(its webhook subscriptions) — ask before you touch a worktree, a branch"
  echo "or an issue somebody else may already have."
  echo "ls/peers flag 'UNRESOLVED ASSIGNMENT' when a hook-* session's worker"
  echo "died or vanished (crash, reboot, OOM-kill) before saying it was done —"
  echo "check its pane or worktree; nothing here retries the work for you."
  echo "rm run BY a one-shot (--ephemeral) session on itself returns at once and"
  echo "removes it only once its last turn is closed and nothing is queued behind"
  echo "it, so an event delivered a moment ago is read first (and cancels the"
  echo "removal) instead of dying with the pane. --now removes at once."
  echo "stop parks a session (no respawn; an agent quitting cleanly does the"
  echo "same) until 'restart NAME' revives it; rm delists it for good."
  echo "hibernate is demand-driven: only at the hook limit, park the oldest"
  echo "conservatively quiescent resumable hook. User sessions are never hibernated."
  echo "Attach: tmux -L agent-box attach -t NAME, or the browser terminal /<user>/?arg=NAME"
}
# The settings daemon's SESSION_RE bounds a name at NAME_MAX and DROPS what
# does not match, so a longer session runs, holds subscriptions and receives
# events while having no row in the Sessions list and none in the webhook
# panel — it cannot be attached, restarted or deleted from the web UI, and
# its claimed topic silences a standing watch for a session nobody can see
# (issue #236). Keep this number equal to the daemon's: it is the length
# every name-minting path is allowed to reach (hook-<owner/repo>-<4 hex> for
# GitHub's maxima), never a length names get shortened to fit.
NAME_MAX=150
valid_name() {
  case "$1" in (*[!A-Za-z0-9_-]*|"") return 1 ;; esac
}
# Names the vhost already spends on something else. A session's terminal
# lives at /<user>/<session>/, so a session called "settings" would collide
# with the settings page — the more specific route wins and the session
# becomes unreachable, with nothing on the page to say why. Mirrored by the
# daemon's RESERVED_NAMES and the module's session-name assertion.
RESERVED_NAMES="settings downloads receive webhook sessions token ws auth"
reserved_name() {
  for r in $RESERVED_NAMES; do
    [ "$1" = "$r" ] && return 0
  done
  return 1
}
valid_new_name() {
  # The length and reserved-name rules belong on CREATION only — this is the
  # one gate every creation path passes through (add, and the webhook spawn
  # wrapper through it), so refusing here is what keeps such a name from
  # existing. rm, stop and restart deliberately keep to the charset: a name
  # minted before these bounds existed, or written into sessions.json by
  # hand, is invisible in the UI and the CLI is the only way left to get rid
  # of it.
  valid_name "$1" && [ "${#1}" -le "$NAME_MAX" ] && ! reserved_name "$1"
}
valid_key() {
  # env var name charset — mirrors the settings daemon's KEY_RE and the
  # env-exec wrapper: letters/digits/underscore, not starting with a digit.
  case "$1" in (*[!A-Za-z0-9_]*|""|[0-9]*) return 1 ;; esac
}
prune_filter() {
  # Drop the delisted session's webhook filter file. webhook.py names it
  # filter.<LOCAL_WEBHOOK_SESSION>.json and the supervisor sets that to
  # "<user>-<session>" (webhookSessionEnvArgs); the spawn wrapper seeds one
  # for every dispatched hook-* session, and webhook_subscribe writes one for
  # any session that subscribes. Nothing removed them, so they accumulated
  # one per session that ever existed (31 files for 3 live sessions).
  #
  # Only ever called for a name that has just been DELISTED. A live session's
  # file must stay: it IS that session's subscriptions, so deleting it
  # silently unsubscribes a session that is still running. (Before
  # local-webhook 0.13.0 it was worse than that — routing failed open, so the
  # deletion handed that session the whole bus instead.) Removing a dead
  # session's file is the right end state and not merely tidy: the name is
  # reusable, and a later 'add' of the same name would otherwise inherit the
  # dead session's subscriptions.
  _sd="${LOCAL_WEBHOOK_STATE_DIR:-$HOME/.local/state/local-webhook}"
  rm -f "$_sd/filter.$(id -un)-$1.json"
  # Also forget which Codex app task owned those subscriptions.
  _cw="$HOME/.local/state/agent-box/codex-wake/$(id -un)-$1"
  rm -f "$_cw"
}
session_state_file() {
  # session_state_file NAME — the supervisor's per-session observations
  # (issue #282), spelled in one place per program: this accessor, the
  # supervisor's function of the same name, and the settings daemon's
  # session_state_path. Keying on the session NAME is a placeholder for a
  # harness-minted id (issue #284), and going through an accessor is what
  # makes that re-key a change to three functions rather than a migration.
  printf '%s/%s.json\n' "$HOME/.local/state/agent-box/session" "$1"
}

record_hibernated_native() {
  # Freeze the exact native transcript identity proven by the quiescence
  # probe before its runtime disappears. This is a pointer, not transcript
  # ownership: Claude/Codex remain the authority and the supervisor refuses
  # it if the named transcript no longer exists.
  _state="$(session_state_file "$1")"
  _native="$2"
  case "$_native" in
    (*[!0-9a-fA-F-]*|"") return 75 ;;
    (????????-????-????-????-????????????) ;;
    (*) return 75 ;;
  esac
  mkdir -p "${_state%/*}" 2>/dev/null || return 75
  _pending="$(mktemp "$_state.XXXXXX" 2>/dev/null)" || return 75
  if [ -r "$_state" ]; then
    "$JQ" --arg n "$_native" \
      '(if type == "object" then . else {} end) | .nativeSessionId = $n' \
      "$_state" > "$_pending" 2>/dev/null \
      || { rm -f "$_pending"; return 75; }
  else
    "$JQ" -n --arg n "$_native" '{nativeSessionId: $n}' \
      > "$_pending" 2>/dev/null || { rm -f "$_pending"; return 75; }
  fi
  chmod 600 "$_pending" 2>/dev/null \
    && mv -f "$_pending" "$_state" 2>/dev/null \
    || { rm -f "$_pending"; return 75; }
}

hibernate_one() {
  # hibernate_one [EXCLUDED_NAME...] -- free one worker slot, but only while
  # capacity is actually full. The capacity helper performs the expensive
  # transcript/state probe outside the registry lock and returns an evidence
  # token. Re-probing that exact token under the lock prevents a completed
  # turn, subscription, lease or queued WhatsApp message from going stale
  # between selection and the stopped transition.
  _cap="${AGENT_BOX_CAPACITY_BIN:-agent-box-session-capacity}"
  _candidate="$("$_cap" hibernate-candidate "$REGISTRY_FILE" "$@")" || return $?
  _name="$(printf '%s' "$_candidate" | "$JQ" -r '.name // empty')"
  _token="$(printf '%s' "$_candidate" | "$JQ" -r '.token // empty')"
  _native="$(printf '%s' "$_candidate" | "$JQ" -r '.nativeSessionId // empty')"
  valid_name "$_name" && [ -n "$_token" ] && [ -n "$_native" ] || return 1

  # Check pressure outside the registry lock: the helper shells out to tmux,
  # and issue #748's rule is that no writer holds the shared file lock across
  # that potentially slow subprocess. A second check after the transition,
  # while the old pane still counts live, closes the slot-freed race.
  if _capacity="$("$_cap" check "$REGISTRY_FILE")"; then
    :
  else
    return $?
  fi
  printf '%s' "$_capacity" | "$JQ" -e '.used >= .max' >/dev/null 2>&1 \
    || return 1

  registry_lock || return "$REGISTRY_BUSY_RC"
  if _verified="$(AGENT_BOX_HIBERNATE_ASSUME_LIVE="$_name" \
      "$_cap" hibernate-verify "$REGISTRY_FILE" "$_name" "$_token")"; then
    :
  else
    _rc=$?
    registry_unlock
    return "$_rc"
  fi
  # The verified candidate can be newer than the pointer recorded when the
  # process launched (Claude segment rotation is the common case). Persist
  # it before making the runtime cold; a failed pointer write leaves the
  # session resident because exact resume is an invariant, not best effort.
  record_hibernated_native "$_name" "$_native" || {
    _rc=$?
    registry_unlock
    return "$_rc"
  }
  _at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  _generation="$_at-$$-$RANDOM"
  if registry_edit --arg n "$_name" --arg at "$_at" --arg gen "$_generation" \
      'if .sessions | has($n)
       then .sessions[$n] |= (.stopped = true | .hibernatedAt = $at
                              | .hibernationGeneration = $gen)
       else . end'; then
    :
  else
    _rc=$?
    registry_unlock
    return "$_rc"
  fi
  registry_unlock

  _undo_hibernation() {
    registry_lock || return 75
    if registry_edit --arg n "$_name" --arg gen "$_generation" \
        'if (.sessions[$n].hibernationGeneration // "") == $gen
         then .sessions[$n] |= (del(.stopped) | del(.hibernatedAt)
                                | del(.hibernationGeneration))
         else . end'; then
      :
    else
      _urc=$?
      registry_unlock
      return "$_urc"
    fi
    registry_unlock
  }

  # Demand-driven, never an idle reaper. The stopped candidate still has a
  # live pane and therefore still counts here; a value below max means some
  # OTHER slot became free while selection was running, so undo without
  # killing anything.
  if _capacity="$("$_cap" check "$REGISTRY_FILE")"; then
    if ! printf '%s' "$_capacity" | "$JQ" -e \
        '.used >= .max' >/dev/null 2>&1; then
      _undo_hibernation || return $?
      # The waiting admission should retry now: another runtime released the
      # needed slot, so no hibernation is justified and no dispatcher delay
      # is useful. An empty name tells callers that nothing was parked.
      "$JQ" -cn '{name: null, slotAvailable: true}'
      return 0
    fi
  else
    _rc=$?
    _undo_hibernation || return $?
    return "$_rc"
  fi

  # Native input does not take the registry lock, so it can land after
  # hibernate-verify. Re-check just before the kill (skips a pointless kill)
  # and again after it (closes the window the first check leaves): input
  # seen after the runtime is gone means the turn was cut off, so un-park
  # and let the supervisor resume that exact conversation.
  _quiet="$(printf '%s' "$_verified" | "$JQ" -r '.quiet // empty')"
  # True while any process is in process group $1. Read from /proc rather
  # than pgrep: a webhook spawn's PATH does not carry procps.
  _pgroup_alive() {
    _pg="$1"
    for _f in /proc/[0-9]*/stat; do
      read -r _stat < "$_f" 2>/dev/null || continue
      # Field 2 (comm) may hold spaces; what follows the last ") " is
      # state, ppid, pgrp.
      _rest="${_stat##*) }"
      _rest="${_rest#* }"
      _rest="${_rest#* }"
      [ "${_rest%% *}" = "$_pg" ] && return 0
    done
    return 1
  }
  _still_quiet() {
    [ -n "$_quiet" ] || return 1
    _q="$(AGENT_BOX_HIBERNATE_ASSUME_LIVE="$_name" \
      "$_cap" hibernate-quiet "$REGISTRY_FILE" "$_name" "$_quiet" 2>&1)"
  }
  if ! _still_quiet; then
    _undo_hibernation || return $?
    return 1
  fi

  # tmux kill-session returns once the session is destroyed, not once the
  # native process has exited, so it can still land one last transcript write
  # after the second _still_quiet snapshot. Remember the pane pids and wait
  # (bounded) for them and their process groups to go before re-checking.
  _panepids="$(t list-panes -t "=$_name" -F '#{pane_pid}' 2>/dev/null || true)"
  if ! kill_session "$_name"; then
    # A failed kill freed no slot. Undo only our own transition; a concurrent
    # explicit stop/restart is authoritative and changes hibernatedAt first.
    _undo_hibernation || return $?
    return 1
  fi

  _i=0
  while [ "$_i" -lt 50 ]; do
    _alive=0
    for _pp in $_panepids; do
      if kill -0 "$_pp" 2>/dev/null \
          || _pgroup_alive "$_pp"; then
        _alive=1
      fi
    done
    [ "$_alive" = 1 ] || break
    _i=$((_i + 1))
    sleep 0.1
  done
  # A writer that outlives the wait can still append after the snapshot, so
  # the quiet check proves nothing: un-park and let the supervisor resume.
  if [ "$_alive" = 1 ]; then
    _undo_hibernation || return $?
    return 1
  fi
  if ! _still_quiet; then
    _undo_hibernation || return $?
    return 1
  fi

  # Activation can race between the flag write and the kill. In that case
  # the target remains resident by definition: its activator cleared our
  # marker and the supervisor will resume it. Do not tell the waiting spawn a
  # slot was reclaimed when it was not.
  registry_lock || return 75
  _still="$($JQ -r --arg n "$_name" --arg gen "$_generation" \
    '(.sessions[$n].stopped == true)
     and ((.sessions[$n].hibernationGeneration // "") == $gen)' \
    "$REGISTRY_FILE" 2>/dev/null)" || _still=false
  registry_unlock
  [ "$_still" = true ] || return 1
  printf '%s\n' "$_verified"
}
prune_session_state() {
  # Only ever called for a name that has just been DELISTED, and only as an
  # OPTIMISATION: the supervisor sweeps this directory against the registry
  # on every reconcile tick, because nothing guarantees anybody runs `rm` at
  # all. What the prune buys is the window in between — `rm foo` followed
  # straight by `add foo` would otherwise hand the new session the dead
  # one's launch id, and with it the dead one's transcript.
  rm -f "$(session_state_file "$1")"
}
taken() { "$JQ" -e --arg n "$1" '.sessions | has($n)' "$REGISTRY_FILE" >/dev/null; }
# The session this shell runs in, or empty. Same rule as `peers`: ask tmux only
# when there is a client ($TMUX guard: display-message without one answers with
# the most recently active session), else the supervisor's LOCAL_WEBHOOK_SESSION.
self_session() {
  _sme=""
  if [ -n "${TMUX:-}" ]; then
    _sme="$(t display-message -p '#S' 2>/dev/null || true)"
  fi
  if [ -z "$_sme" ] && [ -n "${LOCAL_WEBHOOK_SESSION:-}" ]; then
    _sme="${LOCAL_WEBHOOK_SESSION#"$(id -un)-"}"
  fi
  printf '%s' "$_sme"
}

# Wait until a session that ran `rm` on itself can be delisted without losing input,
# then delist it (the `rm` verb, so the prune and lease steps stay in one
# place). Runs detached, as `finish-wait`, because the caller IS the session
# and `rm` kills its pane.
#
# What is waited for is the transcript's word (finish_state in
# session-hibernation.py): the last turn is closed and no input is queued behind
# it. A delivery that arrives after the caller's last look is queued by the
# harness and read only AFTER the current turn, which a self-`rm` used to cut
# short (PR 1076: five review comments landed 0.1 s before the delist). The
# waiter therefore never kills a turn: busy means wait, new input means stand
# down. The subscription (the claim) stays in force until the last moment so an
# event in the window reaches THIS session; it is taken away only for a final
# look, and put back if that look finds input after all. What lands after the
# claim is gone goes to the standing watch, which spawns for it as for any
# unowned event.
finish_wait() {
  _fname="$1"; _fsince="$2"; _fbid="${3:-}"
  _ftimeout="${AGENT_BOX_FINISH_TIMEOUT_S:-900}"
  _fpoll="${AGENT_BOX_FINISH_POLL_S:-2}"
  _fquiet_need="${AGENT_BOX_FINISH_QUIET_POLLS:-2}"
  _fdeadline=$(( $(date +%s) + _ftimeout ))
  _fquiet=0; _funknown=0
  _fsd="${LOCAL_WEBHOOK_STATE_DIR:-$HOME/.local/state/local-webhook}"
  _ffilter="$_fsd/filter.$(id -un)-$_fname.json"
  _fstate() {
    "${AGENT_BOX_CAPACITY_BIN:-agent-box-session-capacity}" finish-state \
      "$REGISTRY_FILE" "$_fname" "$_fsince" 2>/dev/null || echo unknown
  }
  while :; do
    if [ "$(date +%s)" -ge "$_fdeadline" ]; then
      echo "rm $_fname: still busy after ${_ftimeout}s; left running, remove it with 'agent-box-session rm $_fname'"
      return 1
    fi
    taken "$_fname" || { echo "rm $_fname: already gone"; return 0; }
    # The name alone is not the session: if it was removed and the name reused,
    # the replacement is not ours to remove.
    if [ -n "$_fbid" ] && [ "$("$JQ" -r --arg n "$_fname" '.sessions[$n].boxSessionId // ""' \
        "$REGISTRY_FILE" 2>/dev/null)" != "$_fbid" ]; then
      echo "rm $_fname: the name now belongs to a different launch; leaving it alone"
      return 0
    fi
    case "$(_fstate)" in
      idle)
        _funknown=0
        _fquiet=$((_fquiet + 1))
        if [ "$_fquiet" -ge "$_fquiet_need" ]; then
          # Final look with routing off. Move the filter aside rather than
          # delete it: if input slipped in before this instant the session
          # is not finished, and it must still hold its claim.
          _fkeep="$(mktemp "$_ffilter.keep.XXXXXX" 2>/dev/null)" || _fkeep=""
          if [ -f "$_ffilter" ] && [ -n "$_fkeep" ]; then mv -f "$_ffilter" "$_fkeep"; else rm -f "$_fkeep"; _fkeep=""; fi
          if [ "$(_fstate)" = idle ]; then
            echo "rm $_fname: idle, nothing queued; removing"
            if "$SESSION_SELF" rm --now "$_fname"; then
              [ -z "$_fkeep" ] || rm -f "$_fkeep"
              return 0
            else
              _frc=$?
              # Failed. Put the claim back only if the session is still listed;
              # a delisted name must not keep claiming topics.
              if [ -n "$_fkeep" ]; then
                if taken "$_fname" && [ ! -e "$_ffilter" ]; then mv -f "$_fkeep" "$_ffilter"; else rm -f "$_fkeep"; fi
              fi
              return "$_frc"
            fi
          fi
          [ -z "$_fkeep" ] || { [ -e "$_ffilter" ] && rm -f "$_fkeep" || mv -f "$_fkeep" "$_ffilter"; }
          _fquiet=0
        fi
        ;;
      input)
        echo "rm $_fname: new input reached the session after rm; standing down (run rm again when it is done)"
        return 0
        ;;
      busy) _fquiet=0; _funknown=0 ;;
      *)
        _fquiet=0
        _funknown=$((_funknown + 1))
        if [ "$_funknown" -ge 15 ]; then
          echo "rm $_fname: no transcript to read; left running, remove it with 'agent-box-session rm $_fname'"
          return 1
        fi
        ;;
    esac
    sleep "$_fpoll"
  done
}
# Free to MINT, which is not the same question as `taken`: stop and start ask
# whether a session exists, and answering "yes" for a reserved name would have
# them write a stub entry under it. Only auto-naming asks this one — and it
# must, because the name can come from a WORKING DIRECTORY's own basename, so
# a session in ~/ws or ~/settings would otherwise be minted with exactly the
# name the vhost cannot route to a terminal.
mintable() {
  ! reserved_name "$1" && ! taken "$1"
}
gen_name() {
  # gen_name BASE [CWD] — echo a unique session name derived from BASE: the
  # bare name when free ("claude"), else the working directory's own name
  # ("portal", then "portal-2"). BASE is the profile name when the session
  # was started with one, else the harness — a validated name either way, so
  # this takes it as given; CWD is whatever the caller will store, so it is
  # untrusted text and gets folded into the name charset here.
  #
  # A random "claude-a3f9" named nothing an operator could recognise, and the
  # web UI's row shows only name, agent, cwd and state — so two auto-named
  # claude sessions under one project tree were indistinguishable and the
  # wrong transcript got downloaded (issue #277). Naming from the PROFILE
  # rather than the harness is the same fix applied one layer up: with
  # "Add session" profile-first (issue #493), two profiles on the same
  # harness ("triage" and "reviewer", both claude) used to mint "claude" and
  # "claude-2" — indistinguishable again, and for the same reason issue #277
  # named. The directory name is the next-best fact when BASE collides, since
  # it says WHERE this session works.
  a="$1"
  mintable "$a" && { printf '%s' "$a"; return; }
  # HOME is deliberately not used: its basename is the user's own name, which
  # says nothing (every default session sits there), so those keep the hex.
  base="${2:-}"
  [ "$base" != "$HOME" ] || base=""
  base="${base%/}"
  base="${base##*/}"
  base="${base//[!A-Za-z0-9_-]/-}"     # bash-only, like the $RANDOM below
  base="${base#-}"
  base="${base%-}"
  if [ -n "$base" ] && [ "${#base}" -le "$((NAME_MAX - 2))" ]; then
    mintable "$base" && { printf '%s' "$base"; return; }
    n=2
    while [ "$n" -le 9 ]; do
      cand="$base-$n"
      mintable "$cand" && { printf '%s' "$cand"; return; }
      n=$((n + 1))
    done
  fi
  # Last resort: no usable directory name, or nine sessions already work in
  # that directory. Random cannot collide the way a tenth "-N" guess would.
  while :; do
    cand="$a-$(printf '%04x' $((RANDOM % 65536)))"
    mintable "$cand" && { printf '%s' "$cand"; return; }
  done
}

cmd="${1:-}"; shift || true
delivery_candidates() {
  local routed="$1"
  if [ -s "$REGISTRY_FILE" ]; then
    "$JQ" -c --argjson routed "$routed" '[.sessions | to_entries[] |
      select((.value.agent == "claude" or .value.agent == "codex" or
              ($routed and .value.agent == "agy" and (.value.routeStart | type == "string")))
             and ((.value.agent != "claude") or
                  ((.value.remoteControlDaemon != true) and (.value.remoteControlServer != true)))) |
      {name: .key, harness: .value.agent, stopped: (.value.stopped == true),
       selected: (.value.whatsapp == true), id: (.value.boxSessionId // null),
       start: (.value.routeStart // null)}]' "$REGISTRY_FILE"
  else
    echo '[]'
  fi
}

wake_delivery_session() {
  local selected="$1" wa_verb="$2" wake_route="$3" harness stopped rc
  valid_name "$selected" || { usage >&2; exit 2; }
  registry_ensure
  while :; do
    registry_lock
    taken "$selected" || {
      echo "no such session: '$selected'" >&2
      exit 2
    }
    harness="$("$JQ" -r --arg n "$selected" '.sessions[$n].agent // ""' "$REGISTRY_FILE")"
    if [ -n "$wake_route" ]; then
      [ "$harness" = agy ] && "$JQ" -e --arg n "$selected" --arg route "$wake_route" \
          '.sessions[$n].routeStart == $route' "$REGISTRY_FILE" >/dev/null || {
        echo "Route for '$selected' no longer matches its Antigravity worker" >&2
        exit 2
      }
      "$JQ" -e --arg n "$selected" '(.sessions[$n].died // "") == ""' "$REGISTRY_FILE" >/dev/null || {
        echo "The Antigravity worker for '$selected' exited; restart it with agent-box-session restart $selected" >&2
        exit 2
      }
    elif [ "$harness" != claude ] && [ "$harness" != codex ]; then
      echo "WhatsApp delivery to '$harness' sessions is not supported" >&2
      exit 2
    fi
    if [ "$harness" = claude ] && "$JQ" -e --arg n "$selected" \
        '(.sessions[$n].remoteControlDaemon == true or .sessions[$n].remoteControlServer == true)' "$REGISTRY_FILE" >/dev/null; then
      echo "WhatsApp cannot target a Claude Remote Control server's app-created conversations" >&2
      exit 2
    fi
    [ "$wa_verb" = wake ] || "$JQ" -e --arg n "$selected" '.sessions[$n].whatsapp == true' \
      "$REGISTRY_FILE" >/dev/null || {
        echo "session '$selected' is not the selected WhatsApp target" >&2
        exit 2
      }
    stopped="$("$JQ" -r --arg n "$selected" '.sessions[$n].stopped == true' "$REGISTRY_FILE")"
    if [ "$stopped" = true ]; then
      # A stopped session is a cold conversation. If its activation is
      # the work that needs a full box's next slot, reclaim one OTHER
      # quiescent runtime and retry this exact target.
      if "${AGENT_BOX_CAPACITY_BIN:-agent-box-session-capacity}" check \
          "$REGISTRY_FILE" "$selected" >/dev/null; then
        :
      else
        rc=$?
        registry_unlock
        if [ "$rc" = 75 ] && hibernate_one "$selected" >/dev/null; then
          continue
        fi
        exit "$rc"
      fi
      registry_edit --arg n "$selected" \
        '.sessions[$n] |= (del(.stopped) | del(.hibernatedAt)
                           | del(.hibernationGeneration))'
    fi
    "$JQ" -cn --arg name "$selected" --arg harness "$harness" \
      --argjson activated "$stopped" \
      '{name: $name, harness: $harness, activated: $activated}'
    registry_unlock
    exit 0
  done
}

case "$cmd" in
  capacity)
    # No registry_ensure: this is read-only, and creating an empty registry
    # here — before the supervisor's own first-boot seed runs — would make
    # that seed find a file that already "exists" and skip seeding the
    # NixOS-declared sessions for good (issue #59's seed-never-clobbers
    # rule cuts both ways). A missing file reads as zero pending sessions.
    "${AGENT_BOX_CAPACITY_BIN:-agent-box-session-capacity}" check "$REGISTRY_FILE"
    ;;
  ls)
    live="$(t list-sessions -F '#S' 2>/dev/null || true)"
    printf '%-24s %-8s %s\n' NAME HARNESS STATE
    if [ -s "$REGISTRY_FILE" ]; then
      # A fourth column the state needs but nobody prints: the exit status a
      # crashed pane recorded (issue #516). tmux says a post-mortem bash pane
      # is alive, so liveness alone cannot tell a dead agent from a running
      # one, and this used to report the crash as `live`.
      "$JQ" -r '.sessions | to_entries[] | [.key, (.value.agent // "?"), (if .value.stopped == true and (.value.hibernatedAt | type) == "string" then "hibernated" elif .value.stopped == true and (.value.archivedAt | type) == "number" then "archived" elif .value.stopped == true then "stopped" else "starting" end), (.value.died // "" | tostring)] | @tsv' "$REGISTRY_FILE" \
      | while IFS="$(printf '\t')" read -r n a state dead; do
        case $'\n'"$live"$'\n' in
          *$'\n'"$n"$'\n'*)
            if [ -n "$dead" ]; then state="died($dead)"; else state=live; fi ;;
        esac
        # A hook session's accepted assignment this box cannot say finished
        # (issue #535) — looked up by NAME, never folded into the @tsv
        # above: a lease has its own file, so there is no shared-column
        # empty-field collapse to worry about here.
        outcome="$(lease_outcome "$n")" || outcome=""
        [ -z "$outcome" ] || state="$state, UNRESOLVED ASSIGNMENT ($outcome)"
        printf '%-24s %-8s %s\n' "$n" "$a" "$state"
      done
    fi
    # Live tmux sessions nobody listed (started by hand): show, don't hide.
    printf '%s\n' "$live" | while IFS= read -r n; do
      [ -n "$n" ] || continue
      if [ ! -s "$REGISTRY_FILE" ] || ! "$JQ" -e --arg n "$n" '.sessions | has($n)' "$REGISTRY_FILE" >/dev/null; then
        printf '%-24s %-8s %s\n' "$n" '-' 'unmanaged'
      fi
    done
    ;;
  hibernate)
    excludes=()
    while [ $# -gt 0 ]; do
      [ "$1" = --exclude ] && [ $# -ge 2 ] && valid_name "$2" \
        || { usage >&2; exit 2; }
      excludes+=("$2")
      shift 2
    done
    registry_ensure
    if hibernate_one "${excludes[@]}"; then
      :
    else
      rc=$?
      [ "$rc" = 1 ] && echo "no quiescent resumable session can be hibernated" >&2
      exit "$rc"
    fi
    ;;
  peers)
    # Who ELSE is live, where they work, and what they claim.
    #
    # `ls` says which sessions EXIST. It does not say what any of them is
    # doing, and that is the question that decides whether a second session
    # may touch an object. Three facts settle it between cooperating agents,
    # and each one lives somewhere else: liveness in tmux, the working
    # directory in the registry, and the webhook claim in that session's own
    # filter file — which nothing else could read, because agent-box-webhook
    # only ever reads its OWN (defangdevs/local-channels#27). So a session
    # asking "is anybody already on this?" had no way to find out: PR #417's
    # dispatched session walked into a live session's git worktree and
    # committed over it, and said afterwards that nothing in
    # `agent-box-session ls` distinguished an owned worktree from an
    # abandoned one (issue #420).
    #
    # The caller that needs this most is a dispatched hook-* session: it was
    # started by an EVENT, not by a person, so it knows nothing about the
    # session that may already own the object. Its spawn preamble therefore
    # carries this output verbatim (src/webhook-spawn.sh) and tells it to
    # yield to any interactive session that has the work — the snapshot goes
    # stale as it runs, so the command exists for it to ask again.
    #
    # A READER, so it takes no lock (lib/registry.sh), and it must stay one:
    # the webhook spawn wrapper runs this while HOLDING the registry lock
    # across its exec into `add`, so a lock taken here would deadlock every
    # dispatch on the box.
    #
    # Coordination, never containment: a session is not a security boundary
    # (the wiki's Users-vs-Sessions page), and this tells a cooperating agent
    # what its neighbours are doing. It cannot stop one that ignores it.
    if ! "$TMUX_BIN" -V >/dev/null 2>&1; then
      # An empty answer is the honest one for a box whose tmux server is
      # down, but "I could not ask" must never read as "nobody is live" —
      # that is the reading that makes a yield rule fail open.
      echo "agent-box-session: cannot ask tmux which sessions are live (tmux did not run)" >&2
      exit 1
    fi
    live="$(t list-sessions -F '#S' 2>/dev/null || true)"
    # The caller's own session, so it is not reported as its own neighbour.
    #
    # The $TMUX guard is load-bearing, not a shortcut. `display-message` with
    # no target does not FAIL outside a pane: with no client to ask, tmux
    # falls back to the most recently active session and prints that name
    # (verified — two sessions on a fresh server, no $TMUX, and it answers
    # `beta`). Unguarded, a caller with no pane of its own — the webhook spawn
    # wrapper, a cron job, a `su -c` — would therefore drop the most recently
    # active session from the list, which is exactly the session most likely
    # to be the busy owner this command exists to reveal. So ask tmux only
    # when there IS a client; otherwise take the supervisor's own
    # LOCAL_WEBHOOK_SESSION (<user>-<session>), which every pane carries; and
    # failing both, exclude nothing, because then every live session really is
    # a peer.
    user="$(id -un)"
    me=""
    if [ -n "${TMUX:-}" ]; then
      me="$(t display-message -p '#S' 2>/dev/null || true)"
    fi
    if [ -z "$me" ] && [ -n "${LOCAL_WEBHOOK_SESSION:-}" ]; then
      me="${LOCAL_WEBHOOK_SESSION#"$user-"}"
    fi
    # The state dir local-webhook keeps its per-session filter files in,
    # spelled the same way prune_filter above spells it.
    sd="${LOCAL_WEBHOOK_STATE_DIR:-$HOME/.local/state/local-webhook}"
    peers=0
    out=""
    while IFS= read -r n; do
      [ -n "$n" ] || continue
      [ "$n" != "$me" ] || continue
      peers=$((peers + 1))
      harness="-"; cwd="-"; unmanaged="managed"; dead="-"; rc="false"
      if [ -s "$REGISTRY_FILE" ]; then
        # One read per session, and a session tmux knows but the registry
        # does not is reported as `unmanaged` rather than skipped: it is
        # running, so it can be in your files (issue #284).
        meta="$("$JQ" -r --arg n "$n" '
          if (.sessions | has($n)) then
            [(.sessions[$n].agent // "-"),
             ((.sessions[$n].workingDirectory // "-") | if . == "" then "-" else . end),
             "managed",
             (.sessions[$n].died // "-" | tostring),
             (.sessions[$n].remoteControl // false | tostring)] | @tsv
          else "-\t-\tunmanaged\t-\tfalse" end' "$REGISTRY_FILE" 2>/dev/null)" || meta=""
        # EVERY field carries a non-empty sentinel, and that is load-bearing
        # rather than tidy: tab is an IFS WHITESPACE character, so bash `read`
        # folds a run of them into one delimiter and an empty field simply
        # vanishes. A live session (died unset) used to emit `agent<TAB>cwd
        # <TAB><TAB>`, whose empty third field collapsed — `unmanaged` took
        # the fourth, so every registered session read as "not in the
        # registry" and a crash never reported DIED (CodeRabbit on PR #522).
        IFS="$(printf '\t')" read -r harness cwd unmanaged dead rc <<<"$meta"
        # A jq that failed leaves all four empty; put the sentinels back, or
        # an unreadable registry reads as a corpse with no exit status.
        [ -n "$harness" ] || harness="-"
        [ -n "$cwd" ] || cwd="-"
        [ -n "$unmanaged" ] || unmanaged="managed"
        [ -n "$dead" ] || dead="-"
        [ -n "$rc" ] || rc="false"
        # No recorded working directory means the supervisor starts it in
        # $HOME — say that, rather than a dash a reader has to interpret. It
        # is where the session STARTED either way: an agent can cd anywhere,
        # so this narrows where to look and never proves where it is.
        [ "$cwd" != "-" ] || cwd="$HOME (its default)"
      fi
      # hook-* is the name every dispatched session gets (webhook-spawn.sh),
      # and the rank the yield rule turns on: a hook session was started by
      # an event, an interactive one by a person or by the box's own config.
      # A session tmux knows and the registry does not keeps BOTH facts: it
      # is running whoever started it, so it can be in your files.
      [ "$harness" != "-" ] || harness="harness unknown"
      kind="interactive"
      case "$n" in (hook-*) kind="dispatched (hook session)" ;; esac
      [ "$unmanaged" = "managed" ] || kind="$kind, not in the registry"
      # A codex session with remote control is the app-server pairing daemon,
      # not a TUI: it hosts app-created threads, and the filter file below is
      # keyed by this tmux name while the claim belongs to ONE thread inside
      # it. Say so, and name the thread the daemon registered, so a reader
      # does not take the daemon for the worker or message the wrong name.
      if [ "$harness" = codex ] && [ "$rc" = true ]; then
        kind="$kind, Codex Remote Control daemon: its claims below are held by a thread it hosts, not by this tmux session"
        tf="$sd/codex/$user-$n.json"
        if [ -s "$tf" ]; then
          th="$("$JQ" -r '.thread // empty' "$tf" 2>/dev/null)" || th=""
          [ -z "$th" ] || kind="$kind (thread $th)"
        else
          # local-webhook keys its peer record by thread (codex/pin-*.json),
          # not by tmux name, so the file above is usually absent (#1015).
          # Attribute a peer to THIS daemon only on evidence: the process
          # must really be that thread's codex-peer (a recycled pid is not),
          # and the tmux pane it inherited must belong to this session.
          th=""
          for pf in "$sd"/codex/*.json; do
            [ -s "$pf" ] || continue
            pp="$("$JQ" -r '.pid // empty' "$pf" 2>/dev/null)" || pp=""
            t1="$("$JQ" -r '.thread // empty' "$pf" 2>/dev/null)" || t1=""
            case "$pp" in (""|*[!0-9]*) continue ;; esac
            [ -n "$t1" ] || continue
            [ -r "/proc/$pp/cmdline" ] || continue
            cl="$(tr '\0' ' ' < "/proc/$pp/cmdline" 2>/dev/null)" || cl=""
            case "$cl" in (*"codex-peer --thread $t1"*) ;; (*) continue ;; esac
            pane=""
            while IFS= read -r -d '' ev; do
              case "$ev" in (TMUX_PANE=*) pane="${ev#TMUX_PANE=}"; break ;; esac
            done < "/proc/$pp/environ" 2>/dev/null || true
            [ -n "$pane" ] || continue
            [ "$(t display-message -p -t "$pane" '#S' 2>/dev/null)" = "$n" ] || continue
            th="${th:+$th, }$t1"
          done
          [ -z "$th" ] || kind="$kind (thread $th)"
        fi
      fi
      # A plain Codex TUI is not in ListAgents either, so SendMessage cannot
      # reach it; `codex queue --thread` can, once the thread is known. The
      # supervisor records it (#1031): SessionStart's live id follows /new and
      # /resume, the launch-time nativeSessionId is the fallback.
      if [ "$harness" = codex ] && [ "$rc" != true ]; then
        sf="$(session_state_file "$n")"
        th=""
        lid="$("$JQ" -r '.launchSessionId // empty' "$sf" 2>/dev/null)" || lid=""
        case "$lid" in
          (*[!0-9a-fA-F-]*|"") ;;
          (????????-????-????-????-????????????)
            read -r th 2>/dev/null < "$HOME/.local/state/agent-box/live-session-id/$lid" || th="" ;;
        esac
        case "$th" in
          (*[!0-9a-fA-F-]*|"") th="" ;;
          (????????-????-????-????-????????????) ;;
          (*) th="" ;;
        esac
        if [ -z "$th" ]; then
          th="$("$JQ" -r '.nativeSessionId // empty' "$sf" 2>/dev/null)" || th=""
          case "$th" in
            (*[!0-9a-fA-F-]*|"") th="" ;;
            (????????-????-????-????-????????????) ;;
            (*) th="" ;;
          esac
        fi
        [ -z "$th" ] || kind="$kind (thread $th)"
      fi
      # A session whose agent CRASHED is still a live tmux session, because
      # the pane it left behind is a post-mortem shell (issue #516). Nobody
      # is working in it, so it is not a peer to yield to — and yielding to
      # one is exactly what this command exists to prevent.
      [ "$dead" = "-" ] \
        || kind="$kind, DIED (exit $dead) — its pane is a post-mortem shell, so nobody is working in it"
      # A lease (issue #535) outlives the respawn that resolved it or not: a
      # session live right now can still carry "vanished" from an EARLIER
      # pane that ended with no epilogue at all, which is exactly the peer
      # worth telling a sibling about — it may not know its own assignment
      # was interrupted once already.
      outcome="$(lease_outcome "$n")" || outcome=""
      [ -z "$outcome" ] \
        || kind="$kind, UNRESOLVED ASSIGNMENT ($outcome) — this box accepted work it cannot say finished"
      out="$out$(printf '%s — %s, %s, cwd %s' "$n" "$harness" "$kind" "$cwd")"$'\n'
      ff="$sd/filter.$user-$n.json"
      claims=""
      if [ -s "$ff" ]; then
        # An entry with NO `include` predicate is deliberately not a claim —
        # the dispatcher spawns for such an event anyway (local-channels#16),
        # because one session must not silence a watch for every unrelated
        # object in a repo. Say which kind each topic is: "subscribed" and
        # "claimed" are different answers to "is this session on my object?".
        claims="$("$JQ" -r '
          if (.enabled // true) == false then
            "    claims nothing — its subscriptions are switched off"
          elif ((.topics // []) | length) == 0 then
            "    claims nothing — subscribed to no topic"
          else
            # An entry expires ttlHours after subscribedAt (a per-entry
            # ttlHours beats the file one; 0 = pinned) and stays in the file
            # until a later write prunes it. An expired entry claims nothing,
            # so say that instead of CLAIMS, and how long ago it lapsed: it
            # reads differently from "never subscribed" (#1031).
            # Match local-webhook read_filter for a SESSION filter: an absent
            # or invalid file ttlHours is 1, and 0 or anything above 8 is
            # clamped to 8 (capped_ttl), pinned entries included. An entry
            # without its own ttlHours takes the clamped file value.
            def cap: if . == 0 or . > 8 then 8 else . end;
            ((.ttlHours | if type == "number" and . >= 0 then . else 1 end) | cap) as $ft
            | .topics[]
            | (if (.ttlHours | type) == "number" and .ttlHours >= 0 then (.ttlHours | cap) else $ft end) as $ttl
            | (try ((.subscribedAt | sub("\\.[0-9]+Z$"; "Z") | fromdate)) catch null) as $at
            | if $ttl > 0 and $at != null and ($now - $at) > ($ttl * 3600) then
                "    claims nothing — its subscription to " + (.topic // "?")
                + " expired " + ((($now - $at - $ttl * 3600) / 3600 | floor) | tostring)
                + "h ago (a subscription lasts " + ($ttl | tostring)
                + "h unless renewed), so an event on its work spawns a session beside it"
              else
                "    " + (if .include then "CLAIMS " else "listens to (no predicate, so not a claim) " end)
                + (.topic // "?")
                + (if (.note // "") == "" then ""
                   else " — note: \"" + ((.note | gsub("[\r\n\t]"; " "))[:200]) + "\"" end)
              end
          end' --argjson now "$(date +%s)" "$ff" 2>/dev/null)" || claims=""
        [ -n "$claims" ] || claims="    claims nothing — its filter file is unreadable"
      else
        claims="    claims nothing — no subscription file, so an event on its work spawns a session beside it"
      fi
      out="$out$claims"$'\n'
    done <<<"$live"
    if [ "$peers" = 0 ]; then
      echo "No other session is live on this box."
    else
      printf '%s live session(s) beside you, and what each one says it is working on:\n' "$peers"
      printf '%s' "$out"
      # The reading that matters, printed with the facts rather than left in
      # a guide: this is what the rule in a hook session's spawn preamble
      # (src/webhook-spawn.sh) and in the shipped guide turn on.
      echo "A note is what that session chose to say; a CLAIM is what suppresses"
      echo "a standing watch. Neither proves the session is idle — read its pane"
      echo "(tmux -L agent-box capture-pane -pt NAME | tail -40) or ask it."
    fi
    ;;
  route)
    case "${1:-}" in
      candidates)
        [ $# -eq 1 ] || { usage >&2; exit 2; }
        delivery_candidates true
        ;;
      wake)
        [ $# -eq 3 ] && [[ "$3" =~ ^[0-9a-f]{32}$ ]] || { usage >&2; exit 2; }
        wake_delivery_session "$2" wake "$3"
        ;;
      *) usage >&2; exit 2 ;;
    esac
    ;;
  whatsapp)
    name="${1:-}"
    if [ "$name" = candidates ]; then
      [ $# -eq 1 ] || { usage >&2; exit 2; }
      delivery_candidates false
      exit 0
    fi
    if [ "$name" = ls ]; then
      [ $# -eq 1 ] || { usage >&2; exit 2; }
      if [ -s "$REGISTRY_FILE" ]; then
        "$JQ" -c '[.sessions | to_entries[] |
          select(.value.whatsapp == true
                 and (.value.agent == "claude" or .value.agent == "codex")
                 and ((.value.agent != "claude") or
                      ((.value.remoteControlDaemon != true) and (.value.remoteControlServer != true)))) |
          {name: .key, harness: .value.agent, stopped: (.value.stopped == true)}]' "$REGISTRY_FILE"
      else
        echo '[]'
      fi
      exit 0
    fi
    if [ "$name" = select ]; then
      selected="${2:-}"
      [ $# -eq 2 ] && valid_name "$selected" || { usage >&2; exit 2; }
      registry_ensure
      registry_lock
      taken "$selected" || {
        echo "no such session: '$selected' (send @$(id -un) /sessions)" >&2; exit 2;
      }
      harness="$("$JQ" -r --arg n "$selected" '.sessions[$n].agent // ""' "$REGISTRY_FILE")"
      if [ "$harness" != claude ] && [ "$harness" != codex ]; then
        echo "WhatsApp delivery to '$harness' sessions is not supported" >&2
        exit 2
      fi
      if [ "$harness" = claude ] && "$JQ" -e --arg n "$selected" \
          '(.sessions[$n].remoteControlDaemon == true or .sessions[$n].remoteControlServer == true)' "$REGISTRY_FILE" >/dev/null; then
        echo "WhatsApp cannot target a Claude Remote Control server's app-created conversations" >&2
        exit 2
      fi
      registry_edit --arg n "$selected" \
        '.sessions |= with_entries(.value.whatsapp = (.key == $n))'
      "$JQ" -cn --arg name "$selected" --arg harness "$harness" \
        --argjson stopped "$("$JQ" -r --arg n "$selected" '.sessions[$n].stopped == true' "$REGISTRY_FILE")" \
        '{name: $name, harness: $harness, stopped: $stopped}'
      registry_unlock
      exit 0
    fi
    if [ "$name" = activate ] || [ "$name" = wake ]; then
      [ $# -eq 2 ] || { usage >&2; exit 2; }
      wake_delivery_session "$2" "$name" ""
      exit 0
    fi
    if [ "$name" = clear ]; then
      [ $# -eq 1 ] || { usage >&2; exit 2; }
      registry_ensure
      registry_edit '.sessions |= with_entries(.value.whatsapp = false)'
      echo '{}'
      exit 0
    fi
    if [ "$name" = spawn ]; then
      profile="${2:-}"
      [ $# -eq 2 ] || { usage >&2; exit 2; }
      if [ "$profile" = default ]; then
        profile="$("${AGENT_BOX_PROFILE_BIN:-agent-box-profile}" default 2>/dev/null)" || profile=""
      fi
      if [ -z "$profile" ]; then
        echo "No WhatsApp profile is selected and this box has no default profile." >&2
        exit 2
      fi
      p_harness="$("${AGENT_BOX_PROFILE_BIN:-agent-box-profile}" launch "$profile" 2>/dev/null \
        | "$JQ" -r '.harness // empty')" || p_harness=""
      if [ -n "$p_harness" ] && [ "$p_harness" != claude ] && [ "$p_harness" != codex ]; then
        echo "WhatsApp delivery to '$p_harness' sessions is not supported (profile '$profile'); select a Claude or Codex profile." >&2
        exit 2
      fi
      "$0" add --profile "$profile" --whatsapp true \
        --prompt "WhatsApp is connected to this session. Reply to incoming messages with the WhatsApp reply tool." >&2
      "$JQ" -ce '[.sessions | to_entries[] |
        select(.value.whatsapp == true
               and (.value.agent == "claude" or .value.agent == "codex")
               and ((.value.agent != "claude") or
                    ((.value.remoteControlDaemon != true) and (.value.remoteControlServer != true)))) |
        {name: .key, harness: .value.agent, stopped: (.value.stopped == true)}] | if length == 1 then .[0] else error("expected one WhatsApp session") end' \
        "$REGISTRY_FILE"
      exit 0
    fi
    valid_name "$name" || { usage >&2; exit 2; }
    action="${2:-}"
    [ $# -eq 2 ] || { usage >&2; exit 2; }
    case "$action" in
      status)
        [ -s "$REGISTRY_FILE" ] && taken "$name" || {
          echo "no such session: '$name' (see agent-box-session ls)" >&2; exit 2;
        }
        "$JQ" -r --arg n "$name" 'if .sessions[$n].whatsapp == true then "on" else "off" end' "$REGISTRY_FILE"
        ;;
      on|off)
        registry_ensure
        registry_lock
        taken "$name" || {
          echo "no such session: '$name' (see agent-box-session ls)" >&2; exit 2;
        }
        harness="$("$JQ" -r --arg n "$name" '.sessions[$n].agent // ""' "$REGISTRY_FILE")"
        if [ "$action" = on ] && [ "$harness" != claude ] && [ "$harness" != codex ]; then
          echo "WhatsApp delivery to '$harness' sessions is not supported" >&2
          exit 2
        fi
        if [ "$action" = on ] && [ "$harness" = claude ] \
             && "$JQ" -e --arg n "$name" \
               '(.sessions[$n].remoteControlDaemon == true or .sessions[$n].remoteControlServer == true)' "$REGISTRY_FILE" >/dev/null; then
          echo "WhatsApp cannot target a Claude Remote Control server's app-created conversations" >&2
          exit 2
        fi
        if [ "$action" = on ]; then
          registry_edit --arg n "$name" \
            '.sessions |= with_entries(.value.whatsapp = (.key == $n))'
        else
          registry_edit --arg n "$name" '.sessions[$n].whatsapp = false'
        fi
        registry_unlock
        echo "WhatsApp $action for session '$name'"
        [ "$harness" != claude ] || echo "Restart the Claude session to apply its channel setting."
        ;;
      *) usage >&2; exit 2 ;;
    esac
    ;;
  add)
    # NAME is optional and positional: a leading non-flag arg is the name,
    # otherwise the name is auto-derived from the agent below.
    name=""
    case "${1:-}" in
      ""|-*) ;;
      *) name="$1"; shift; valid_new_name "$name" || { usage >&2; exit 2; } ;;
    esac
    harness="$DEFAULT_AGENT"; cwd=""; prompt=""; rprompt=""; has_prompt=0; has_rprompt=0
    profile=""; has_harness=0; ephemeral=0; remote_control=""; remote_control_daemon=false; daemon_option=false; whatsapp=false
    origin="user"; hook_source=""; hook_repo=""; route_start=""; expect_harness=""
    while [ $# -gt 0 ]; do
      case "$1" in
        --harness) harness="${2:?--harness needs a value}"; has_harness=1; shift 2 ;;
        # `--agent` is what this flag was called until the harnesses took the
        # word for something else: `claude --agent` and `opencode --agent` both
        # name a WORKER — a prompt, a model, an effort level — which is this
        # box's `--profile`. Kept working, because it is written down in every
        # note, transcript and README a box has; deprecated, because a reader
        # who knows one of those CLIs reads it as the other thing.
        --agent)
          harness="${2:?--agent needs a value}"; has_harness=1; shift 2
          echo "agent-box-session: --agent is deprecated, use --harness (it picks the CLI program; --profile picks the worker)" >&2
          ;;
        --profile) profile="${2:?--profile needs a value}"; shift 2 ;;
        --cwd) cwd="${2:?--cwd needs a value}"; shift 2 ;;
        --remote-control)
          case "${2:?--remote-control needs 'true', 'false' or 'server'}" in
            (true|false) remote_control="$2" ;;
            (server)
              remote_control=true; remote_control_daemon=true
              echo "agent-box-session: '--remote-control server' is deprecated, use --daemon" >&2
              ;;
            (*) echo "agent-box-session: --remote-control must be 'true', 'false' or 'server'" >&2
                exit 2 ;;
          esac
          shift 2 ;;
        --daemon) remote_control_daemon=true; daemon_option=true; shift ;;
        --whatsapp)
          case "${2:?--whatsapp needs 'true' or 'false'}" in
            (true|false) whatsapp="$2" ;;
            (*) echo "agent-box-session: --whatsapp must be 'true' or 'false'" >&2; exit 2 ;;
          esac
          shift 2 ;;
        --prompt) prompt="${2?--prompt needs a value}"; has_prompt=1; shift 2 ;;
        --resume-prompt) rprompt="${2?--resume-prompt needs a value}"; has_rprompt=1; shift 2 ;;
        --ephemeral) ephemeral=1; shift ;;
        # Recorded for the web session list (issue #787); the webhook
        # spawner passes both. --hook is SOURCE then REPOSITORY.
        --origin)
          case "${2:?--origin needs a value}" in
            (user|agent|webhook) origin="$2" ;;
            (*) echo "agent-box-session: --origin must be user, agent or webhook" >&2
                exit 2 ;;
          esac
          shift 2 ;;
        --hook) hook_source="${2:?--hook needs SOURCE REPOSITORY}"; hook_repo="${3?--hook needs SOURCE REPOSITORY}"; shift 3 ;;
        # The message router's mark of the start that created this session
        # (agent-box-whatsapp route). Unlike the kickoff prompt, which the
        # supervisor clears at the first spawn, it stays for the session's
        # life, so an interrupted route can prove the session is its own.
        --expect-harness)
          expect_harness="${2:?--expect-harness needs a harness name}"; shift 2 ;;
        --route-start)
          case "${2:?--route-start needs 32 hex characters}" in
            (*[!0-9a-f]*) echo "agent-box-session: --route-start must be 32 lowercase hex characters" >&2; exit 2 ;;
          esac
          [ "${#2}" -eq 32 ] || { echo "agent-box-session: --route-start must be 32 lowercase hex characters" >&2; exit 2; }
          route_start="$2"; shift 2 ;;
        --) shift; break ;;
        *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
      esac
    done
    # `claude-daemon` and `codex-daemon` are pseudo-profiles (issue #942), the
    # CLI twin of the settings picker's `:claude-daemon` / `:codex-daemon`
    # entries. They are not files: a daemon is not one worker, so there is no
    # model or effort to carry. They mean `--harness X --daemon`.
    # Any HARNESS-daemon name works, so a harness that grows daemon support
    # needs no change here; the check below refuses one that has none.
    pseudo="${profile#:}"
    # A file profile that already has the name keeps resolving as itself (it
    # predates the reservation); `:NAME` always means the pseudo-profile.
    if [ "$pseudo" = "$profile" ] && [ "${pseudo%-daemon}" != "$pseudo" ] \
         && "${AGENT_BOX_PROFILE_BIN:-agent-box-profile}" launch "$profile" >/dev/null 2>&1; then
      pseudo=""
    fi
    case "$pseudo" in
      (*-daemon)
        pseudo="${pseudo%-daemon}"
        case " $AGENTS " in
          (*" $pseudo "*)
            if [ "$has_harness" = 1 ] && [ "$harness" != "$pseudo" ]; then
              echo "--profile $pseudo-daemon means --harness $pseudo, not '$harness'" >&2
              exit 2
            fi
            harness="$pseudo"; has_harness=1
            remote_control_daemon=true; daemon_option=true
            profile=""
            ;;
        esac
        ;;
    esac
    # Canonicalize --cwd the same way the settings page's add-session form
    # already does (resolve_session_cwd/resolve_browse_dir in
    # settings-daemon.py) — issue #597. Stored verbatim, a relative path, a
    # "~"-prefixed one, or a trailing slash lands in sessions.json as text
    # that does not match the ABSOLUTE, symlink-resolved cwd claude itself
    # reports once it actually starts there (tmux `-c` and every shell in
    # between just chdir, they don't normalize). seed_claude_state keys
    # claude's pre-accepted-trust record by this same string, so a mismatch
    # there means the seed silently misses and a session started this way —
    # the only way to get a new one before `claude rc` server mode landed
    # (issue #383): asking a running session to `agent-box-session add` a
    # sibling — comes up parked on "Do you trust this folder?" with nobody
    # watching. Resolve now, once, so every later use (gen_name's basename,
    # the registry, tmux's start dir, the seeded trust key) agrees.
    if [ -n "$cwd" ]; then
      case "$cwd" in
        ("~") cwd="$HOME" ;;
        ("~/"*) cwd="$HOME/${cwd#\~/}" ;;
      esac
      case "$cwd" in
        (/*) ;;
        (*) cwd="$PWD/$cwd" ;;
      esac
      abscwd="$(cd -- "$cwd" 2>/dev/null && pwd -P)" || {
        echo "agent-box-session: --cwd '$cwd' does not exist" >&2
        exit 2
      }
      # Same containment rule the settings page's add-session form already
      # enforces (resolve_browse_dir in settings-daemon.py): confined to
      # HOME, checked AFTER symlink resolution so a symlink cannot launder a
      # path that escapes it. Without this the CLI and the web UI accepted
      # different --cwd contracts once both started resolving to an
      # absolute path.
      case "$abscwd" in
        ("$HOME" | "$HOME/"*) ;;
        (*)
          echo "agent-box-session: --cwd '$cwd' resolves to '$abscwd', outside \$HOME ('$HOME')" >&2
          exit 2
          ;;
      esac
      cwd="$abscwd"
    fi
    # An agent PROFILE (issue #321) resolves to a harness plus the arguments
    # that make this session a particular worker — model, effort, appended
    # system prompt. Resolved by agent-box-profile, the one place that mapping
    # lives, and resolved NOW rather than at every spawn: what a session was
    # started with must not change under it when the profile is later edited
    # (the same rule webhook.hookSessionArgs states). The profile's remaining
    # keys are session ENVIRONMENT, which the env-exec wrapper applies at each
    # spawn from the profile name recorded below — so a rotated token in a
    # profile reaches the session on its next restart.
    #
    # The binary is pinned by the generated wrapper (AGENT_BOX_PROFILE_BIN):
    # this CLI also runs from the webhook receiver unit's PATH, which carries
    # jq, coreutils and this script and nothing else.
    pargs=()
    # Neither --profile nor --harness: the DEFAULT profile, when one is set
    # (agent-box-profile default). An explicit --harness still means that bare
    # harness, so a script that names one keeps getting exactly it. A daemon
    # is not one profile's worker, so its explicit mode also bypasses
    # the default profile.
    if [ -z "$profile" ] && [ "$has_harness" = 0 ] \
         && [ "$remote_control_daemon" != true ]; then
      profile="$("${AGENT_BOX_PROFILE_BIN:-agent-box-profile}" default 2>/dev/null)" || profile=""
    fi
    if [ -n "$profile" ]; then
      # --harness on the command line wins over the profile's harness, the same
      # override order the env file has over the NixOS option elsewhere here —
      # and it is passed INTO the resolver, because the arguments a profile
      # resolves to are harness-specific (`--model` for claude, `-m` for
      # codex, none at all for a shell session).
      povr=""
      [ "$has_harness" = 1 ] && povr="$harness"
      pjson="$("${AGENT_BOX_PROFILE_BIN:-agent-box-profile}" launch "$profile" "$povr")" || exit 2
      harness="$("$JQ" -r '.harness' <<<"$pjson")"
      "$JQ" -r --arg p "$profile" \
        '.warnings[] | "agent-box-session: profile \($p): " + .' <<<"$pjson" >&2
      # Profile args go FIRST so an explicit `-- EXTRA_ARGS` tail still has the
      # last word (both harness CLIs take the last occurrence of a flag).
      #
      # NUL-delimited, not one-per-line: an argument may CONTAIN newlines now
      # that a SYSTEM_PROMPT can (issue #212), and a newline-separated list
      # cannot tell ONE multi-line argument from SEVERAL arguments — a
      # two-paragraph prompt silently reached the agent CLI as three separate
      # flags. NUL is the one byte a value cannot hold: the env store refuses
      # to write one and skips an entry that holds one (src/lib/envstore.py),
      # so a profile file cannot put the frame byte inside a frame.
      while IFS= read -r -d '' parg; do
        pargs+=("$parg")
      done < <("$JQ" -j '.args[] + "\u0000"' <<<"$pjson")
    fi
    # codex's remote control is a different PROGRAM entirely - the app-server
    # pairing daemon, not a TUI flag (see supervisor.sh) - so an unqualified
    # codex session now opens the TUI by default (issue #623); claude's own
    # remote control is just a flag on its ordinary TUI and keeps its old
    # default. Resolved AFTER the profile above, since a profile can change
    # $harness. An explicit --remote-control always wins.
    if [ -z "$remote_control" ]; then
      remote_control=true
      [ "$harness" = codex ] && remote_control=false
      # agy's remote control is not wired up; record false so the registry
      # never claims a mirror that does not exist.
      [ "$harness" = agy ] && remote_control=false
    fi
    # Compatibility: before issue #915 Codex used remoteControl itself as
    # its daemon discriminator. Preserve that input while writing the new,
    # harness-neutral marker for all newly created records.
    if [ "$harness" = codex ] && [ "$remote_control" = true ]; then
      remote_control_daemon=true
    fi
    case " $AGENTS " in
      (*" $harness "*) ;;
      (*) echo "harness '$harness' is not available (available: $AGENTS)" >&2; exit 2 ;;
    esac
    if [ "$remote_control_daemon" = true ]; then
      remote_control=true
      case "$harness" in
        claude)
          if [ -n "$profile" ]; then
            echo "Claude daemon mode does not run one agent profile" >&2
            exit 2
          fi
          ;;
        codex)
          if [ "$daemon_option" = true ] && [ -n "$profile" ]; then
            echo "Codex daemon mode does not run one agent profile" >&2
            exit 2
          fi
          ;;
        *) echo "Daemon mode is not supported for '$harness'" >&2
           exit 2 ;;
      esac
    fi
    # A daemon hosts app-created conversations and a shell has no agent to
    # prompt, so a stored prompt would never be used (issue #1201): refuse it
    # instead of accepting it silently.
    if { [ "$has_prompt" = 1 ] || [ "$has_rprompt" = 1 ]; } \
         && { [ "$remote_control_daemon" = true ] || [ "$harness" = shell ]; }; then
      if [ "$harness" = shell ]; then
        echo "A shell session cannot take an initial or resume prompt" >&2
      else
        echo "${harness^} daemon mode cannot target one initial or resume prompt" >&2
      fi
      exit 2
    fi
    if [ "$remote_control_daemon" = true ] && [ "$harness" = claude ] && [ "$whatsapp" = true ]; then
      echo "WhatsApp cannot target a Claude daemon's app-created conversations" >&2
      exit 2
    fi
    if [ "$whatsapp" = true ] && [ "$harness" != claude ] && [ "$harness" != codex ]; then
      echo "WhatsApp delivery to '$harness' sessions is not supported" >&2
      exit 2
    fi
    if [ -n "$route_start" ] && [ "$harness" != claude ] && [ "$harness" != codex ] && [ "$harness" != agy ]; then
      echo "Routed delivery to '$harness' sessions is not supported" >&2
      exit 2
    fi
    if [ -n "$expect_harness" ] && [ "$harness" != "$expect_harness" ]; then
      echo "agent-box-session: the profile now selects '$harness', not the expected '$expect_harness'; route the message again" >&2
      exit 2
    fi
    if [ -n "$route_start" ] && [ "$harness" = agy ] && { [ "$has_prompt" = 1 ] || [ "$has_rprompt" = 1 ]; }; then
      echo "agent-box-session: a routed Antigravity session takes no --prompt or --resume-prompt; queue the message with agent-box-routed-worker submit" >&2
      exit 2
    fi
    registry_ensure
    # Name choice and write are one critical section (issue #254): gen_name
    # and taken() both decide from a READ of the file, so two concurrent adds
    # could pick the same free name and the second rename would drop the first
    # session outright.
    registry_lock
    # The profile is the more specific name when there is one (see gen_name):
    # two profiles on the same harness should mint two different names, not
    # "claude" and "claude-2" for workers nobody would call the same thing.
    [ -n "$name" ] || name="$(gen_name "${profile:-$harness}" "$cwd")"
    if taken "$name"; then
      echo "session '$name' already exists — 'agent-box-session rm $name' first, or 'restart $name' to bounce it" >&2
      exit 2
    fi
    # Only event-created workers reserve capacity. Manual adds must remain
    # available even when all hook slots are occupied.
    if [ "$origin" = webhook ] && [ "$harness" != shell ]; then
      "${AGENT_BOX_CAPACITY_BIN:-agent-box-session-capacity}" check "$REGISTRY_FILE" "$name" >/dev/null
    fi
    # The id this session's FIRST spawn is launched with (Claude
    # --session-id / --resume; Codex transcript marker). Not a stable handle
    # on the conversation: a clear, a compact or a resume rotates the agent
    # onto a NEW segment, and the supervisor adopts that id in its own side
    # file (issue #282) — so this is where the session starts, not what it
    # is. Minted here so it is set before the first spawn; the supervisor
    # mints one too for legacy sessions.
    bid=""
    [ -r /proc/sys/kernel/random/uuid ] && read -r bid < /proc/sys/kernel/random/uuid || true
    # `--` after --args: jq otherwise still option-parses positional
    # args, so a dashed extra arg like --model would error out.
    # One argument vector: the profile's args first, the caller's own `--`
    # tail after them, so an explicit flag still has the last word.
    sargs=("${pargs[@]}" "$@")
    registry_edit --arg n "$name" --arg a "$harness" --arg c "$cwd" \
      --arg p "$prompt" --arg pp "$has_prompt" \
      --arg rp "$rprompt" --arg rpp "$has_rprompt" --arg bid "$bid" \
      --arg prof "$profile" --arg eph "$ephemeral" --argjson rc "$remote_control" \
      --argjson rcd "$remote_control_daemon" \
      --argjson whatsapp "$whatsapp" \
      --arg origin "$origin" --arg hsrc "$hook_source" --arg hrepo "$hook_repo" \
      --arg rstart "$route_start" \
      '(if $whatsapp then .sessions |= with_entries(.value.whatsapp = false) else . end)
       | .sessions[$n] = ({agent: $a, skipPermissions: true, remoteControl: $rc,
                        remoteControlDaemon: $rcd,
                        # Compatibility for releases before issue #915.
                        remoteControlServer: ($rcd and $a == "claude"),
                        whatsapp: $whatsapp,
                        remoteControlName: null,
                        workingDirectory: (if $c == "" then null else $c end),
                        extraArgs: $ARGS.positional,
                        profile: (if $prof == "" then null else $prof end),
                        initialPrompt: (if $pp == "1" then $p else null end),
                        resumePrompt: (if $rpp == "1" then $rp else null end),
                        boxSessionId: (if $bid == "" then null else $bid end),
                        hasRun: false,
                        origin: $origin,
                        createdAt: (now | floor)}
                       # Who started it, for the web list (issue #787); the
                       # webhook spawner says which event source and repo.
                       + (if $hsrc != "" and $hrepo != "" then
                            {hook: {source: $hsrc, repository: $hrepo}}
                          else {} end)
                       # Added only when set, so every session that is NOT
                       # one-shot keeps the entry shape it has always had.
                       + (if $eph == "1" then {ephemeral: true} else {} end)
                       + (if $rstart != "" then {routeStart: $rstart} else {} end))' \
      --args -- "${sargs[@]}"
    registry_unlock

    # A dispatched spawn has a caller that can RETRY it: local-webhook keeps
    # a batch when its spawn command exits EX_TEMPFAIL (75). Do not turn an
    # infrastructure failure before the harness starts into a post-mortem
    # shell that owns the event forever (issue #938). The supervisor records
    # hasRun immediately after tmux accepted the pane; give the pane one more
    # short window after that publication to report the exec-shaped statuses
    # 126/127 through mark-stopped. Any other status, or the same status after
    # this startup window, is an ordinary agent crash and keeps the inspectable
    # post-mortem behavior.
    #
    # Bounded on both sides: the supervisor normally reconciles within ~2s,
    # but a first-use harness fetch can take minutes and must not hold the
    # webhook dispatcher's spawn process for its whole download. The tick
    # overrides are test seams, not user-facing settings.
    if [ "$origin" = webhook ]; then
      _sw_wait_ticks="${AGENT_BOX_START_WAIT_TICKS:-50}"
      _sw_grace_ticks="${AGENT_BOX_START_GRACE_TICKS:-10}"
      case "$_sw_wait_ticks:$_sw_grace_ticks" in
        (*[!0-9:]*|:*|*:) _sw_wait_ticks=50; _sw_grace_ticks=10 ;;
      esac
      _sw_tick=0; _sw_grace=-1; _sw_died=""
      while [ "$_sw_tick" -lt "$_sw_wait_ticks" ]; do
        _sw_state="$($JQ -r --arg n "$name" \
          '(.sessions[$n] // {}) as $s
           | [($s.hasRun == true), ($s.died // "")] | @tsv' \
          "$REGISTRY_FILE" 2>/dev/null)" || _sw_state=""
        IFS=$'\t' read -r _sw_started _sw_died <<<"$_sw_state"
        case "$_sw_died" in (126|127) break ;; esac
        if [ "$_sw_started" = true ]; then
          if [ "$_sw_grace" -lt 0 ]; then
            _sw_grace=$_sw_grace_ticks
          elif [ "$_sw_grace" -eq 0 ]; then
            break
          else
            _sw_grace=$((_sw_grace - 1))
          fi
        fi
        _sw_tick=$((_sw_tick + 1))
        sleep 0.1
      done

      case "$_sw_died" in
        (126|127)
          # Preserve the useful line before killing the post-mortem pane, but
          # never echo arbitrary pane contents into the receiver journal.
          _sw_error=""
          while IFS= read -r _sw_line; do
            case "$_sw_line" in
              (agent-box-env-exec:*) _sw_error="$_sw_line" ;;
            esac
          done < <(t capture-pane -p -t "=$name:" -S -20 2>/dev/null || true)

          # Delete only the exact launch this add minted. A concurrent remove
          # and name reuse must not let an old startup observation kill the
          # replacement. mark-stopped has already published died under this
          # same lock, so the normal path takes it on the first attempt.
          _sw_removed=false
          _sw_lock_try=0
          while [ "$_sw_lock_try" -lt 3 ]; do
            if registry_lock 2>/dev/null; then
              if "$JQ" -e --arg n "$name" --arg b "$bid" \
                   '(.sessions[$n] // {}) as $s
                    | ($s.boxSessionId == $b
                       and (($s.died == 126) or ($s.died == 127)))' \
                   "$REGISTRY_FILE" >/dev/null 2>&1; then
                registry_edit --arg n "$name" --arg b "$bid" \
                  'if (.sessions[$n] // {}) as $s
                       | ($s.boxSessionId == $b
                          and (($s.died == 126) or ($s.died == 127)))
                   then del(.sessions[$n]) else . end'
                _sw_removed=true
              fi
              registry_unlock
              break
            fi
            _sw_lock_try=$((_sw_lock_try + 1))
            sleep 0.1
          done
          if [ "$_sw_removed" = true ]; then
            kill_session "$name" || exit 1
            # A retry at the same deterministic hook name must be a FIRST
            # spawn again, with its kickoff prompt and a fresh launch id.
            prune_session_state "$name"
            echo "agent-box-session: '$name' failed during startup (exit $_sw_died); removed so its caller can retry" >&2
            [ -z "$_sw_error" ] || echo "$_sw_error" >&2
            # Not EX_TEMPFAIL: that means capacity. The webhook spawn wrapper
            # maps 76 to the receiver's retry status without evicting anyone.
            exit 76
          fi
          ;;
      esac
    fi
    # The mascot (issue #185) marks the closest thing this CLI has to
    # "an agent just started". Small on purpose: this runs in webhook
    # spawns and scripts too, and nothing parses the lines below it.
    printf '%s\n' \
        "   .-~~-." \
        "  ( (o) )" \
        "   \`-~~-'"
    what="$harness"
    [ -n "$profile" ] && what="$harness, profile $profile"
    if [ "$has_prompt" = 1 ]; then
      echo "session '$name' ($what) added with a kickoff prompt — the supervisor starts it within ~2s"
    else
      echo "session '$name' ($what) added — the supervisor starts it within ~2s"
    fi
    # A fresh session can stop at a prompt nobody sees (a folder-trust or
    # sign-in dialog), and the parent is not told. Say so where the spawner
    # reads it.
    echo "note: a newly launched session may need handholding (e.g. a folder-trust prompt); check its pane shortly: tmux -L agent-box capture-pane -pt $name | tail -20"
    ;;
  rm)
    now=0
    ifarchived=0
    if [ "${1:-}" = "--now" ]; then now=1; shift; fi
    # --if-archived: the supervisor's removal of a session it parked for an
    # archive (#1170). It removes only if, under the registry lock, the row is
    # STILL a parked archive nobody has since claimed; otherwise it leaves it.
    if [ "${1:-}" = "--if-archived" ]; then ifarchived=1; now=1; shift; fi
    name="${1:-}"
    valid_name "$name" || { usage >&2; exit 2; }
    registry_ensure
    if [ "$ifarchived" = 1 ]; then
      registry_lock
      if ! "${AGENT_BOX_CAPACITY_BIN:-agent-box-session-capacity}" archived-removable "$REGISTRY_FILE" "$name" >/dev/null 2>&1; then
        registry_unlock
        echo "session '$name' kept — no longer an unclaimed archived park" >&2
        exit 1
      fi
      registry_edit --arg n "$name" 'del(.sessions[$n])'
      registry_unlock
      kill_session "$name" || exit 1
      prune_filter "$name"
      prune_session_state "$name"
      hooklog_end "$name" rm
      lease_clear "$name"
      echo "session '$name' removed"
      exit 0
    fi
    # A one-shot session removing ITSELF kills the pane running the turn that
    # called us, and anything queued behind that turn dies unread. Defer to a
    # detached waiter that removes it once the turn is closed and the queue
    # is empty (finish_wait). --now, and any other caller, removes at once.
    if [ "$now" = 0 ] && [ "$(self_session)" = "$name" ] && taken "$name" &&
      "$JQ" -e --arg n "$name" '.sessions[$n].ephemeral == true' \
        "$REGISTRY_FILE" >/dev/null 2>&1; then
      _fdir="$HOME/.local/state/agent-box/finish"
      mkdir -p "$_fdir" 2>/dev/null
      since="$(date +%s.%N)"
      bid="$("$JQ" -r --arg n "$name" '.sessions[$n].boxSessionId // ""' "$REGISTRY_FILE")"
      # setsid: the Bash tool kills its children when the call returns, and the
      # waiter has to outlive that to see the turn close.
      "${AGENT_BOX_SETSID_BIN:-setsid}" -f "$SESSION_SELF" finish-wait "$name" "$since" "$bid" \
        </dev/null >>"$_fdir/$name.log" 2>&1
      echo "session '$name' will be removed once its turn is closed and nothing is queued; new input cancels that, then run rm again (log: $_fdir/$name.log; 'rm --now $name' removes at once)"
      exit 0
    fi
    registry_edit --arg n "$name" 'del(.sessions[$n])'
    kill_session "$name" || exit 1
    prune_filter "$name"
    prune_session_state "$name"
    hooklog_end "$name" rm
    lease_clear "$name"
    echo "session '$name' removed"
    ;;
  finish-wait)
    # Internal: the detached half of `finish`.
    name="${1:-}"; since="${2:-}"; bid="${3:-}"
    valid_name "$name" || exit 2
    case "$since" in (""|*[!0-9.]*) exit 2 ;; esac
    registry_ensure
    finish_wait "$name" "$since" "$bid"
    ;;
  stop)
    # Park a listed session (issue #167): flag it stopped FIRST so the
    # supervisor's post-spawn re-check catches a spawn racing this kill,
    # then take the live session down. The entry (agent, cwd, transcript
    # id) stays listed for a later 'restart' to revive — unless the session
    # is one-shot (--ephemeral), for which parked means finished and the
    # supervisor reaps the entry on its next tick.
    # --archived is the supervisor's park of a Remote Control conversation
    # archived in the app (#1170): it only changes how the row reads in `ls`.
    archived=0
    expect_ack=""
    if [ "${1:-}" = "--archived" ]; then archived=1; shift; fi
    # --expect-ack JSON: park only if archivedAckAt is still the value the
    # supervisor saw when it decided (a restart since then changes it).
    if [ "$archived" = 1 ] && [ "${1:-}" = "--expect-ack" ]; then
      expect_ack="${2:-null}"; shift 2
    fi
    name="${1:-}"
    valid_name "$name" || { usage >&2; exit 2; }
    registry_ensure
    # Existence check and flag write together (issue #254): jq's assignment
    # CREATES a missing key, so a session deleted between the two came back as
    # a stub {stopped: true} — listed forever, startable by nobody, and the
    # name is then taken for a later add.
    registry_lock
    if ! taken "$name"; then
      echo "no such session: '$name' (see agent-box-session ls)" >&2
      exit 2
    fi
    if [ -n "$expect_ack" ] && ! "$JQ" -e --arg n "$name" --argjson e "$expect_ack" \
        '(.sessions[$n].archivedAckAt) == $e and .sessions[$n].stopped != true' \
        "$REGISTRY_FILE" >/dev/null 2>&1; then
      registry_unlock
      echo "session '$name' left running — it was restarted since the archive was seen" >&2
      exit 3
    fi
    # Read before the write, under the same lock the write takes: what is
    # printed below must describe the entry this command actually parked.
    eph=0
    "$JQ" -e --arg n "$name" '.sessions[$n].ephemeral == true' \
      "$REGISTRY_FILE" >/dev/null 2>&1 && eph=1
    registry_edit --arg n "$name" --argjson arch "$archived" \
      '.sessions[$n] |= (.stopped = true | del(.hibernatedAt)
                         | del(.hibernationGeneration) | del(.archivedAt)
                         | if $arch == 1 then .archivedAt = now else . end)'
    registry_unlock
    kill_session "$name" || exit 1
    if [ "$eph" != 1 ] && [ "$archived" = 1 ]; then
      echo "session '$name' stopped — its conversation was archived in the app; 'agent-box-session restart $name' revives the pane, 'agent-box-session rm $name' delists it"
    elif [ "$eph" = 1 ]; then
      echo "session '$name' stopped — one-shot (--ephemeral), so the supervisor delists it within ~2s; its transcript is kept"
    else
      echo "session '$name' stopped — still listed, not respawned; 'agent-box-session restart $name' revives it"
    fi
    ;;
  restart)
    # Clearing the stopped flag makes restart double as the revive verb
    # for parked sessions; kill-session tolerates one with nothing live.
    if [ "${1:-}" = "--all" ]; then
      registry_ensure
      registry_lock
      mapfile -t restart_names < <("$JQ" -r '.sessions | keys[]' "$REGISTRY_FILE")
      "${AGENT_BOX_CAPACITY_BIN:-agent-box-session-capacity}" check "$REGISTRY_FILE" "${restart_names[@]}" >/dev/null
      restart_marks="$("$JQ" -c '.sessions | map_values({archivedAt, archivedAckAt})' "$REGISTRY_FILE")"
      registry_edit 'del(.sessions[].stopped) | del(.sessions[].hibernatedAt)
                     | del(.sessions[].hibernationGeneration)
                     | .sessions |= map_values(if (has("archivedAt") or has("archivedAckAt"))
                         then .archivedAckAt = now | del(.archivedAt) else . end)'
      restart_acks="$("$JQ" -c '.sessions | map_values(.archivedAckAt)' "$REGISTRY_FILE")"
      registry_unlock
      "$JQ" -r '.sessions | keys[]' "$REGISTRY_FILE" | while IFS= read -r n; do
        [ -n "$n" ] || continue
        kill_session "$n" || restore_archive_marks "$n" \
          "$("$JQ" -c --arg n "$n" '.[$n] // {}' <<<"$restart_marks")" \
          "$("$JQ" -c --arg n "$n" '.[$n]' <<<"$restart_acks")" || true
      done
      echo "all sessions killed — the supervisor restarts each within ~2s (re-reading env)"
    else
      name="${1:-}"
      valid_name "$name" || { usage >&2; exit 2; }
      registry_ensure
      # Listed-or-not decides which branch runs, so read it under the lock
      # (issue #254) — the flag write must apply to the file the check saw.
      registry_lock
      if taken "$name"; then
        "${AGENT_BOX_CAPACITY_BIN:-agent-box-session-capacity}" check "$REGISTRY_FILE" "$name" >/dev/null
        restart_marks="$("$JQ" -c --arg n "$name" '.sessions[$n] | {archivedAt, archivedAckAt}' "$REGISTRY_FILE")"
        registry_edit --arg n "$name" \
          '.sessions[$n] |= (del(.stopped) | del(.hibernatedAt)
                             | del(.hibernationGeneration)
                             | if (has("archivedAt") or has("archivedAckAt"))
                               then .archivedAckAt = now | del(.archivedAt)
                               else . end)'
        restart_ack="$("$JQ" -c --arg n "$name" '.sessions[$n].archivedAckAt' "$REGISTRY_FILE")"
        registry_unlock
        # A stopped session has no live tmux session to kill; kill_session
        # treats that "can't find session" as success.
        kill_session "$name" || { restore_archive_marks "$name" "$restart_marks" "$restart_ack"; exit 1; }
        echo "session '$name' killed — the supervisor restarts it within ~2s"
      else
        registry_unlock
        # Unlisted (hand-started) session: the kill is all there is, and
        # its own error covers the name-typo case.
        t kill-session -t "=$name"
        echo "session '$name' killed — unlisted, so nothing restarts it"
      fi
    fi
    ;;
  env)
    # Manages the same ~/.config/agent-box/env the settings page writes and
    # the env-exec wrapper reads at every session spawn. Applies on the next
    # (re)start — see 'restart'. ls shows KEYS only, never values (matching
    # the settings page, which never surfaces a stored secret).
    #
    # The format has ONE owner (issue #212) and this verb delegates to it
    # rather than carrying a second KEY=value parser: a value that spans lines
    # — a PEM, an SSH key — has to mean the same thing here, on the settings
    # page and at session spawn, or setting it in one place corrupts it in
    # another.
    ENVSTORE="${AGENT_BOX_ENVSTORE_BIN:?the env-store CLI is pinned by the generated wrapper; run this through the installed command}"
    sub="${1:-}"; shift || true
    case "$sub" in
      ls)
        "$ENVSTORE" keys
        ;;
      set)
        k="${1:-}"
        valid_key "$k" || { echo "invalid key '$k' (use letters, digits, underscore; not starting with a digit)" >&2; exit 2; }
        if [ "${2-}" = "--stdin" ]; then
          # The way to set a multi-line secret, and the safer way to set any
          # secret: the value never reaches a command line, so it is not in
          # the shell history and not in anyone's `ps` output.
          "$ENVSTORE" set --stdin "$k"
        else
          "$ENVSTORE" set "$k=${2-}"
        fi
        echo "env '$k' set — applies on the next session (re)start ('agent-box-session restart --all')"
        ;;
      rm)
        k="${1:-}"
        valid_key "$k" || { usage >&2; exit 2; }
        # "no store, nothing to remove" is the store's own answer: this CLI
        # does not know where the file is, which is what keeps it right when
        # AGENT_BOX_CONFIG_DIR moves it.
        "$ENVSTORE" unset "$k"
        echo "env '$k' removed — applies on the next session (re)start ('agent-box-session restart --all')"
        ;;
      *) usage >&2; exit 2 ;;
    esac
    ;;
  *)
    usage >&2
    exit 2
    ;;
esac
