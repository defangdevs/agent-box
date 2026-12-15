set -u
# Conversation-id recorder hook for supervisor-spawned Claude, Codex, and
# Antigravity (agy) sessions (issues #223, #825).
#
# - Claude & Codex: fired on SessionStart (`session_id` in stdin JSON). A
#   clear, compact, or resume rotates Claude's live session id mid-process;
#   Codex's native id cannot be chosen up front and a prompt-less session has
#   no launch marker.
# - agy: fired on SessionStart and PreInvocation (`conversationId` and, on
#   v1.5.22+, `rootConversationId` in stdin JSON), recording conversation
#   starts and `/resume` / `/clear` switches while ignoring subagents and
#   nested `agy -p` calls.
#
# Records the live conversation/session id keyed by the LAUNCH id the
# supervisor put in the pane environment; the supervisor follows that record
# on the next respawn.
#
# A hook must never break a session, and Claude's SessionStart stdout is shown
# to the user (while agy expects `{}` on stdout): any missing/invalid input is
# a no-op (also the case outside a supervised session, where
# AGENT_BOX_SESSION_ID is absent). Validation is glob-only — grep is
# deliberately not on the pane PATH (agentBaseTools) — and doubles as
# filename-safety for the launch id, which names the record.
mode="${1:-}"
finish() {
  [ "$mode" != agy ] || printf '{}\n'
  exit 0
}
valid_uuid() {
  case "$1" in
    (*[!0-9a-fA-F-]*) return 1 ;;
    (????????-????-????-????-????????????) return 0 ;;
  esac
  return 1
}
codex_process_matches() {
  # Tool shells inherit the launch id. Only the nearest Codex owner may
  # update it; a nested `codex exec` has its own pid and must not replace
  # the terminal's conversation. exec-server is a transport child, not a
  # conversation owner. The launch wrapper sets the pid just before exec.
  local expected="${AGENT_BOX_CODEX_PID:-}" parent=$PPID next key value rest n binary
  local -a args
  case "$expected" in (""|*[!0-9]*) return 1 ;; esac
  for ((n = 0; n < 64; n++)); do
    [ "$parent" -gt 1 ] || return 1
    mapfile -d '' -t args 2>/dev/null < "/proc/$parent/cmdline" || return 1
    binary="${args[0]:-}"
    case "${binary##*/}" in
      codex|.codex-wrapped)
        if [ "${args[1]:-}" != exec-server ]; then
          [ "$parent" = "$expected" ]
          return
        fi
        ;;
    esac
    next=""
    while read -r key value rest; do
      if [ "$key" = PPid: ]; then next=$value; break; fi
    done 2>/dev/null < "/proc/$parent/status"
    case "$next" in (""|*[!0-9]*) return 1 ;; esac
    parent=$next
  done
  return 1
}
agy_process_matches() {
  # Tool shells inherit the launch id. Only the nearest agy owner may
  # update it; a nested `agy -p` has its own pid and must not replace
  # the terminal's conversation. The launch wrapper sets the pid just
  # before exec.
  local expected="${AGENT_BOX_AGY_PID:-}" parent=$PPID next key value rest n binary
  local -a args
  case "$expected" in (""|*[!0-9]*) return 1 ;; esac
  for ((n = 0; n < 64; n++)); do
    [ "$parent" -gt 1 ] || return 1
    mapfile -d '' -t args 2>/dev/null < "/proc/$parent/cmdline" || return 1
    binary="${args[0]:-}"
    case "${binary##*/}" in
      agy|.agy-wrapped)
        [ "$parent" = "$expected" ]
        return
        ;;
    esac
    next=""
    while read -r key value rest; do
      if [ "$key" = PPid: ]; then next=$value; break; fi
    done 2>/dev/null < "/proc/$parent/status"
    case "$next" in (""|*[!0-9]*) return 1 ;; esac
    parent=$next
  done
  return 1
}
# Drain stdin BEFORE any gate can exit (the #220/#222 lesson): claude is
# still writing the payload, and an early exit would slam the pipe shut
# under it. Unreachable-in-practice gates are exactly the ones that bite.
payload="$(cat 2>/dev/null)" || payload=""
if [ "$mode" = codex ]; then
  codex_process_matches || finish
elif [ "$mode" = agy ]; then
  agy_process_matches || finish
fi
box="${AGENT_BOX_SESSION_ID:-}"
valid_uuid "$box" || finish
if [ "$mode" = agy ]; then
  root_id="$(printf '%s' "$payload" | jq -r '.rootConversationId // empty' 2>/dev/null)" || root_id=""
  if valid_uuid "$root_id"; then
    sid="$root_id"
  else
    sid="$(printf '%s' "$payload" | jq -r '.conversationId // empty' 2>/dev/null)" || finish
    # On agy <= 1.5.21 (before rootConversationId was added), subagents
    # fire SessionStart before their transcript file exists and start their
    # transcript with a SYSTEM/SYSTEM_MESSAGE step rather than USER_INPUT.
    # Fail closed until a non-empty transcript exists and its first step is
    # not SYSTEM; root PreInvocation runs once the user step is logged.
    tp="$(printf '%s' "$payload" | jq -r '.transcriptPath // empty' 2>/dev/null)" || tp=""
    case "$tp" in
      ('~/'*) tp="$HOME/${tp#\~/}" ;;
    esac
    [ -n "$tp" ] && [ -s "$tp" ] || finish
    IFS= read -r first_line < "$tp" 2>/dev/null || first_line=""
    first_src="$(printf '%s' "$first_line" | jq -r '.source // empty' 2>/dev/null)" || first_src=""
    [ -n "$first_src" ] && [ "$first_src" != SYSTEM ] || finish
  fi
else
  sid="$(printf '%s' "$payload" | jq -r '.session_id // empty' 2>/dev/null)" || finish
fi
valid_uuid "$sid" || finish
d="$HOME/.local/state/agent-box/live-session-id"
mkdir -p "$d" 2>/dev/null || finish
if printf '%s\n' "$sid" > "$d/$box.tmp" 2>/dev/null; then
  mv -f "$d/$box.tmp" "$d/$box" 2>/dev/null || rm -f "$d/$box.tmp"
else
  rm -f "$d/$box.tmp"
fi
finish
