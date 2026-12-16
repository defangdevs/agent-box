# The pid-managed daemon backend records and probes its app-server child by
# shelling out to a bare `ps` — procps sits on the agent unit's PATH
# (agentBaseTools), which every session inherits. Without it every start
# dies with "failed to invoke ps for pid-managed app server" and no
# control socket is ever created.
# The name the Codex apps label this box with ("serverName") comes straight
# from gethostname(2): codex exposes no env var, config key or flag for it
# (HOSTNAME does not even appear in the binary, and every candidate -c key
# is rejected by --strict-config). On a cloud box the kernel name is the
# INTERNAL fqdn (ip-10-x-x-x.<region>.compute.internal), which is useless in
# the apps — so when a public host label is configured, re-exec inside a
# private UTS namespace whose hostname is that label. An UNPRIVILEGED user
# namespace suffices: --keep-caps grants CAP_SYS_ADMIN inside the new
# namespace ONLY (the uid is unchanged, and the caps confer nothing
# outside), and unshare execs in place, so this stays the session's
# foreground pid and the trap below still tears the daemon down. The daemon
# inherits the namespace and keeps it alive after it detaches.
# /proc/sys/kernel/hostname is read-only under ProtectKernelTunables, so
# setting it needs a real sethostname(2) caller rather than a shell
# redirect. $1 is that label (empty = keep the kernel name).
rcname=$1; shift
if [ -n "$rcname" ] && [ -z "${AGENT_BOX_CODEX_UTS:-}" ]; then
  export AGENT_BOX_CODEX_UTS=1
  # The UTS-hostname trick needs an unprivileged user namespace, and not
  # every host allows one: Ubuntu ships kernel.apparmor_restrict_unprivileged_userns=1
  # by default, so on a native (non-NixOS) box `unshare --user` fails while
  # writing /proc/self/uid_map ("Operation not permitted") — issue #428. This
  # is the session's foreground `exec`, so that failure took the whole codex
  # session down with it, dropping the pane to a bare shell. The label is
  # cosmetic (it only sets serverName in the Codex apps), so probe once and
  # skip the re-exec when namespaces are denied: the session then runs under
  # the kernel hostname instead of crashing. `unshare ... true` costs a fast
  # fork and leaves no namespace behind.
  if unshare --user --map-current-user --keep-caps --uts true 2>/dev/null; then
    exec unshare --user --map-current-user --keep-caps --uts \
      bash -c \
      '"${AGENT_BOX_HOSTNAME_BIN:-hostname}" "$1" || exit 1; shift; exec "$@"' \
      -- "$rcname" "$0" "$rcname" "$@"
  fi
fi
wake_thread=$1; shift
wake_prompt=$1; shift
codex=$1; shift
@@include:lib/codex-stop.sh@@
# An older CLI, run from packages/standalone, records its app-server in the
# legacy app-server.pid. Once packages/app-server-daemon/current exists (the
# mirror seeds it, issue #788) a current CLI reads daemon.pid instead, so its
# `daemon stop` cannot see the old app-server, and `daemon start` then dies
# with "app server is running but is not managed by codex app-server daemon"
# (issue #904). End that orphan ourselves. The recorded start time and the
# argv must both still match, so a reused pid is never killed.
stop_legacy_app_server() {
  _lpf="${CODEX_HOME:-$HOME/.codex}/app-server-daemon/app-server.pid"
  [ -r "$_lpf" ] || return 0
  _lrec=$(cat "$_lpf" 2>/dev/null) || return 0
  case "$_lrec" in *'"pid":'*'"processStartTime":"'*) ;; *) return 0 ;; esac
  _lpid=${_lrec#*'"pid":'}; _lpid=${_lpid%%[!0-9]*}
  _lstart=${_lrec#*'"processStartTime":"'}; _lstart=${_lstart%%'"'*}
  [ -n "$_lpid" ] || return 0
  # Word splitting collapses ps's padding ("Oct  6") to compare like for like.
  # shellcheck disable=SC2086,SC2116
  _lnow=$(ps -o lstart= -p "$_lpid" 2>/dev/null) && _lnow=$(echo $_lnow) || return 0
  # shellcheck disable=SC2086,SC2116
  [ "$_lnow" = "$(echo $_lstart)" ] || return 0
  case "$(ps -o args= -p "$_lpid" 2>/dev/null)" in
    *codex*" app-server"*) ;;
    *) return 0 ;;
  esac
  stop_codex_pid "$_lpid"
}
stop() {
  "$codex" app-server daemon stop >/dev/null 2>&1 || true
  stop_legacy_app_server
}
# A daemon left over from an earlier start would make ours a no-op and
# leave us supervising nothing, so clear it first, then own a fresh one.
stop
trap 'stop; exit 0' HUP INT TERM
# This wrapper is the session's foreground command, so its stdout IS what
# the browser terminal shows, and its stdin IS the pane's keyboard. Without
# the output below the pane is a lone line of daemon-start JSON and then
# silence forever, with no hint that the session is healthy or that Remote
# Control cannot enroll until someone signs in (issue #159).
hr() { printf '%s\n' "────────────────────────────────────────────────────────────"; }
signed_in() { "$codex" login status >/dev/null 2>&1; }
# When the settings page drives pairing (its /codex/pairing API, issue #780),
# a code minted HERE would be a second live code beside the page's, and it
# would print to a pane the user never needed to open. The page's
# `AGENT_BOX_CODEX_SESSION_DEFAULT=daemon` is the signal. In that mode the
# pane signs in and reports status on its own; it mints a code only when
# someone presses Enter. Keep the old `remote-control` value for compatibility.
# The same key may sit in a profile (issue #1111): the daemon pane has no
# profile of its own, so look where the settings page looks - the default
# profile when it runs codex, else the starter profile named `codex` - and
# fall back to this environment, which is the env store's copy.
session_default="${AGENT_BOX_CODEX_SESSION_DEFAULT:-}"
profdir="${AGENT_BOX_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/agent-box}/profiles"
profval() { # FILE KEY -> last unquoted KEY=value line, if any
  [ -r "$1" ] || return 0
  sed -n "s/^$2=//p" "$1" | tail -n 1 | tr -d '"'
}
for cand in "$(head -n 1 "$profdir/.default" 2>/dev/null)" codex; do
  case "$cand" in ''|*[!A-Za-z0-9._-]*) continue ;; esac
  f="$profdir/$cand.env"
  [ "$cand" = codex ] || [ "$(profval "$f" HARNESS)" = codex ] || continue
  v="$(profval "$f" AGENT_BOX_CODEX_SESSION_DEFAULT)"
  if [ -n "$v" ]; then session_default=$v; break; fi
done
quiet=false
case "$session_default" in
  daemon|remote-control) quiet=true ;;
esac
# Run the sign-in HERE rather than printing the command for someone to paste
# into another session. This box is headless, so device auth is the only
# flow that works: plain `codex login` serves a localhost URL no outside
# browser can reach. codex prints the verification URL plus a one-time code
# (15 min) and blocks polling until the browser side finishes, which is
# exactly the foreground behaviour this pane wants.
#
# DANGER: `codex login --device-auth` REMOVES ~/.codex/auth.json as it
# starts and does not restore it if the flow is abandoned, so calling it on
# an already-signed-in box logs that box out. Never call it without the
# signed_in guard below. Supervision pauses while it blocks — a daemon that
# dies mid-login is noticed once the flow ends, which beats making sign-in
# someone else's job.
device_login() {
  if signed_in; then return 0; fi
  cat <<EOF

  Signing this box in to ChatGPT — you do not need another terminal.
  Open the link below on any device and enter the code it shows.

EOF
  "$codex" login --device-auth
}
# `login status` is a LOCAL check: it reports how ~/.codex/auth.json was
# minted, not whether the backend still honours it. Credentials the server
# has invalidated (password change, revoked session, expired refresh token)
# keep reporting "Logged in using ChatGPT", so signed_in() stays true,
# device_login() correctly declines, and PAIRING is the first thing that
# notices — with an HTTP 401 whose body names the reason. Recognise that
# shape so the pane can re-authenticate itself instead of printing the
# transport guts and waiting for a user who would have to know the
# undocumented `login` word to get out of it (issue 187). Deliberately
# narrow: enrollment races and network failures must NOT match, because
# retrying is the right answer for those and dropping credentials is not.
auth_rejected() {
  # Shell globs, not grep: the agent unit's PATH is curated (coreutils, but
  # no gnugrep), and a `grep: command not found` here would silently read as
  # "not an auth failure" and quietly restore the old dead end.
  case "$1" in
    *token_invalidated*|*invalid_grant*|*"HTTP 401"*|*[Uu]nauthorized* \
      |*"sign in again"*|*"signing in again"*) return 0 ;;
  esac
  return 1
}
# Remote Control enrollment can require an account-side MFA change even when
# the stored credentials are otherwise valid. Re-authentication alone cannot
# satisfy that policy, so keep it separate from auth_rejected(): the latter
# deliberately logs out and starts device auth again. Match both the status and
# the server's exact reason so an unrelated 403 keeps the ordinary retry path.
mfa_required() {
  printf '%s' "$1" | python3 -c '
import sys

@@include:lib/codex-pairing-errors.py@@

sys.exit(0 if codex_pairing_error_code(sys.stdin.read()) == "mfa_required" else 1)
'
}
# The only part of the JSON-RPC blob worth showing a human is the server's
# own message; the URL, cf-ray and status code belong in a bug report.
auth_reason() {
  reason=$1
  case "$reason" in
    *'"message":"'*)
      reason=${reason#*'"message":"'}
      reason=${reason%%'"'*}
      ;;
    *) reason="the stored credentials were rejected" ;;
  esac
  printf '%s' "$reason"
}
# A pairing code is what the Codex desktop/mobile apps ask for to adopt this
# box, so mint it here too. The first attempt after a cold daemon start
# races enrollment and fails with either "timed out waiting for
# remoteControl/pairing/start response" or "pairing is unavailable until
# enrollment completes"; both clear on a retry, so retry instead of handing
# the error to the user. The last attempt re-enables Remote Control first:
# enrollment cannot complete while logged out, so a daemon that came up
# before sign-in needs the nudge once credentials exist.
#
# Exit status: 0 paired, 2 the credentials were rejected (caller
# re-authenticates), 3 the account requires MFA (caller explains the account
# change), 1 anything else (already reported, retryable).
pair() {
  attempt=0
  while [ "$attempt" -lt 3 ]; do
    attempt=$((attempt + 1))
    if [ "$attempt" -eq 3 ]; then
      "$codex" app-server daemon enable-remote-control >/dev/null 2>&1 || true
    fi
    if pairout=$("$codex" remote-control pair 2>&1); then
      printf '\n  ✓ %s\n' "$pairout"
      cat <<EOF
    Enter it in the Codex desktop or mobile app to adopt this box
    ("$(uname -n)"). Codes expire quickly — press Enter here for a
    fresh one. Already paired? Nothing to do; ignore this code.
EOF
      return 0
    fi
    # Neither a rejected token nor an unmet account policy can change during
    # this retry loop, so hand both to the caller after the first attempt.
    if mfa_required "$pairout"; then return 3; fi
    if auth_rejected "$pairout"; then return 2; fi
    sleep 2
  done
  printf '\n  ✗ Could not mint a pairing code:\n' >&2
  printf '%s\n' "$pairout" >&2
  printf '%s\n' "    Press Enter to try again." >&2
  return 1
}
# One key for "do whatever is next": sign in if logged out, then pair. Run
# on startup and on every Enter, so a session that is already paired, one
# waiting on sign-in, and one whose code just expired all respond to the
# same keystroke.
#
# Rejected credentials are the one failure Enter cannot fix on its own, so
# onboard fixes it: sign in again automatically. Guarded by a flag rather
# than run unconditionally — `logout` is destructive, and a backend
# answering 401 for some reason a fresh token won't cure would otherwise
# put the pane in a logout/device-auth spin. The flag clears on a
# successful pairing, so a token that expires later in the same pane's life
# still gets one automatic recovery.
relogin_tried=false
# $1 = "key" when a person pressed Enter, so quiet mode still mints.
onboard() {
  device_login || true
  if signed_in && [ "$quiet" = true ] && [ "${1:-}" != key ]; then
    printf '\n%s\n' "  ✓ Signed in. Remote Control is running: pair from your Station's"
    printf '%s\n' "    page, or press Enter here for a pairing code."
  elif signed_in; then
    pair; pairrc=$?
    if [ "$pairrc" -eq 0 ]; then
      relogin_tried=false
    elif [ "$pairrc" -eq 2 ] && [ "$relogin_tried" = false ]; then
      relogin_tried=true
      # No "signing in again" line here: device_login's own banner says
      # exactly that, and says it right before the URL and code.
      printf '\n  ✗ ChatGPT rejected this box'"'"'s stored credentials:\n'
      printf '    %s\n' "$(auth_reason "$pairout")"
      relogin
    elif [ "$pairrc" -eq 2 ]; then
      # Already re-authenticated once this cycle and still rejected: the
      # account itself is the problem (wrong account, revoked access), which
      # no amount of retrying here can tell apart. Say so instead of looping.
      printf '\n  ✗ ChatGPT still rejects the credentials: %s\n' "$(auth_reason "$pairout")" >&2
      printf '%s\n' "    Sign-in was already retried once. Type: login  to try again," >&2
      printf '%s\n' "    or check that the account you signed in with has Codex access." >&2
    elif [ "$pairrc" -eq 3 ]; then
      printf '\n%s\n' "  ChatGPT requires multi-factor authentication before Remote Control"
      printf '%s\n' "    can enroll this box. Open https://chatgpt.com/settings/security and"
      printf '%s\n' "    enable or complete MFA. If it is already enabled, ask your ChatGPT"
      printf '%s\n' "    workspace admin to confirm Remote Control access. Then type: login  here"
      printf '%s\n' "    to refresh the credentials and retry pairing. Pressing Enter alone cannot"
      printf '%s\n' "    fix this requirement."
    fi
  else
    cat <<EOF

  ✗ Not signed in — Remote Control cannot enroll, so pairing will fail.
    Press Enter to run the device-code sign-in again.
EOF
  fi
}
# Drop credentials that satisfy `login status` but the backend rejects (or
# that belong to the wrong account), so device_login stops declining and the
# device flow can run. Reached two ways: automatically from onboard when
# pairing came back 401, and by typing `login` — still worth keeping as a
# typed word, because the wrong-ACCOUNT case produces no error string to
# detect and only the user knows about it.
relogin() {
  "$codex" logout >/dev/null 2>&1 || true
  onboard
  # The logout may be ALL that happened — a device flow the user walked away
  # from leaves the box signed out. Say so, so the health loop's transition
  # check notices whenever sign-in does complete.
  signed_in || was_signed_in=false
}
daemon_failed() {
  cat >&2 <<EOF

  Codex Remote Control daemon failed to $1.
  Log: ${CODEX_HOME:-$HOME/.codex}/app-server-daemon/app-server.stderr.log
  The shell you are dropped into is a post-mortem, not the session;
  restart from the settings page once the cause is fixed.
EOF
}
# Daemon-start chatter is a JSON blob that means nothing to a human; keep it
# in the log the failure path points at rather than as the pane's first
# impression.
# A daemon command can lose its control websocket once in a while ("Connection
# reset without closing handshake", issue #1186). That is an upstream Codex
# bug (openai/codex#23954): the client should handle the reset and instead
# exits non-zero with nothing wrong underneath. Retry ONLY when the command's
# own error says so; any other failure (auth, missing binary, a real daemon
# fault) goes straight to daemon_failed so triage is unchanged.
# Start and enable are ONE startup operation: enabling remote control stops
# the daemon and respawns it, so a retry of enablement alone can see the saved
# setting already true, report success and leave no daemon running. A retry
# therefore begins again at start.
daemon_err=$(mktemp) || daemon_err=/dev/null
daemon_run() {
  daemon_step=$1
  shift
  "$@" >/dev/null 2>"$daemon_err" && return 0
  cat "$daemon_err" >&2
  return 1
}
daemon_startup() {
  daemon_run start "$codex" app-server daemon start "$@" || return 1
  daemon_run "enable remote control" "$codex" app-server daemon enable-remote-control
}
# A start can also race a loaded box or a fresh package swap: the app-server
# is spawned but its control socket does not appear before the client gives
# up ("app server did not become ready", openai/codex#50978). Nothing is
# wrong underneath, so that is retryable too, but only after a stop: the
# half-started app-server would otherwise make the retry a no-op.
daemon_transient() {
  grep -q -e 'Connection reset without closing handshake' \
    -e 'app server did not become ready' "$daemon_err" 2>/dev/null
}
daemon_attempt=1
while ! daemon_startup "$@"; do
  if [ "$daemon_attempt" -ge 3 ] || ! daemon_transient; then
    daemon_failed "$daemon_step"; stop; exit 1
  fi
  printf '%s\n' "  agent-box: codex daemon $daemon_step failed transiently (try $daemon_attempt of 3); retrying." >&2
  daemon_attempt=$((daemon_attempt + 1))
  stop
  sleep $((daemon_attempt * 5))
done
rm -f "$daemon_err"
wake_task() {
  [ -n "$wake_thread" ] && [ -n "$wake_prompt" ] || return 0
  if "$codex" queue --thread "$wake_thread" --message "$wake_prompt" >/dev/null 2>&1; then
    printf '%s\n' "  agent-box: queued the restart notice to Codex task $wake_thread."
  else
    printf '%s\n' "  agent-box: could not wake Codex task $wake_thread; open it manually." >&2
  fi
}
wake_task
hr
printf '%s\n' "  agent-box: codex Remote Control daemon is running."
printf '%s\n' "  This pane is not a codex prompt — it signs the box in and pairs it."
printf '%s\n' "  Machine name in the Codex apps: $(uname -n)"
hr
onboard
printf '\n%s\n' "  [Enter] fresh pairing code   ·   [type: login] sign in again"
# `sleep & wait` (not a bare sleep) so a signal interrupts the wait at
# once and the trap fires without waiting the interval out.
was_signed_in=false
signed_in && was_signed_in=true
# Read the keyboard only where there is one: with no terminal (a systemd
# unit, a pane fed from /dev/null) read returns EOF instantly and the health
# loop below would spin at full tilt.
keyboard=false
[ -t 0 ] && keyboard=true
while "$codex" app-server daemon version >/dev/null 2>&1; do
  if [ "$keyboard" = true ]; then
    # Enter re-runs onboard (fresh pairing code, or another sign-in attempt),
    # which is why the interval is a read timeout rather than a sleep: the
    # daemon health probe still runs every 5s either way. Exit >128 is that
    # timeout; anything else is EOF (Ctrl-D, or the terminal went away), the
    # same spin risk as having no terminal at all — so stop reading and fall
    # back to sleeping, still supervising the daemon.
    IFS= read -r -t 5 key; rc=$?
    if [ "$rc" -eq 0 ]; then
      case "$key" in
        login|relogin|logout)
          printf '\n  Dropping stored credentials and signing in again.\n'
          relogin_tried=true
          relogin
          ;;
        "") onboard key ;;
        # Anything else is not a word this pane understands — most often a
        # remote Codex conversation's inherited $TMUX_PANE catching a
        # /rename or other line meant for a real Codex prompt (issue #691).
        # Refuse it rather than treating it as Enter: onboard() used to run
        # for every unrecognised line, so a rename attempt silently minted a
        # fresh pairing code instead of failing loudly.
        *)
          printf '\n  ✗ "%s" is not a Codex prompt: this pane only signs the box in and\n' "$key" >&2
          printf '    pairs it. Type: login   or press Enter for a fresh pairing code.\n' >&2
          ;;
      esac
    elif [ "$rc" -le 128 ]; then
      keyboard=false
    fi
  else
    sleep 5 & wait $!
  fi
  # Sign-in can still complete somewhere else (a shell session, an
  # `agent-box-session env`-provided token), so poll for the transition and
  # pair on it — otherwise the pane sits on "not signed in" long after it
  # stopped being true and the user has no idea pairing is now unblocked.
  # Short-circuited on purpose: once signed in this costs no `login status`
  # subprocess every 5s. relogin() resets the flag when it leaves the box
  # signed out, which is the only way it goes back to false.
  if [ "$was_signed_in" = false ] && signed_in; then
    was_signed_in=true
    printf '\n  ✓ Signed in.\n'
    # onboard, not a bare pair: it owns the rejected-credentials handling,
    # and its device_login is a no-op now that signed_in() is true.
    onboard
  fi
done
