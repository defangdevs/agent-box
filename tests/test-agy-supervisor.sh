#!/usr/bin/env bash
# Wiring and functional checks for the agy (Antigravity CLI) harness in
# supervisor.sh, claude-session-start-hook.sh, and agents.sh.
set -euo pipefail

SUPERVISOR="${1:?usage: test-agy-supervisor.sh PATH/TO/supervisor.sh [PATH/TO/agents.sh] [PATH/TO/claude-session-start-hook.sh]}"
AGENTS_LIB="${2:-$(dirname "$SUPERVISOR")/lib/agents.sh}"
HOOK="${3:-$(dirname "$SUPERVISOR")/claude-session-start-hook.sh}"

grep -qF '    agy)' "$SUPERVISOR"
grep -qF -- 'cmd="$cmd --dangerously-skip-permissions"' "$SUPERVISOR"
grep -qF 'ln -s "$AGENT_BOX_GUIDE_TARGET" "$HOME/.gemini/GEMINI.md"' "$SUPERVISOR"
grep -qF 'agy_target=""' "$SUPERVISOR"
grep -qF -- '--conversation' "$SUPERVISOR"
grep -qF 'AGENT_BOX_AGY_PID' "$SUPERVISOR"
grep -qF 'seed_agy_state' "$SUPERVISOR"
# agy reads AGENTS.md itself; no project GEMINI.md link is made.
if grep -qF 'ln -s AGENTS.md "$wd/GEMINI.md"' "$SUPERVISOR"; then
  echo "agy supervisor: unexpected project GEMINI.md link" >&2
  exit 1
fi
# The superseded Gemini CLI harness is gone.
if grep -qF -- '--approval-mode yolo' "$SUPERVISOR"; then
  echo "agy supervisor: Gemini CLI wiring is still present" >&2
  exit 1
fi

grep -qF "printf '%s\\n' claude codex agy" "$AGENTS_LIB"
grep -qF "(agy)    printf 'antigravity-cli\\n' ;;" "$AGENTS_LIB"

# Functional tests for conversation tracking, resume selection, hook seeding,
# and extraArgs filtering.
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf "$TEST_ROOT"' EXIT

export HOME="$TEST_ROOT/home"
JQ=jq
SESSION_STATE_DIR="$HOME/.local/state/agent-box/session"
convs="$HOME/.gemini/antigravity-cli/conversations"
mkdir -p "$convs" "$SESSION_STATE_DIR"

extract_fn() {
  local name="$1" indent="${2:-}"
  sed -n "/^${indent}${name}() {$/,/^${indent}}$/p" "$SUPERVISOR"
}

for fn in session_state_file session_native_id agy_has_conversation \
          agy_live_conversation agy_native_conversation agy_resume_target \
          seed_json seed_agy_state; do
  extract_fn "$fn" > "$TEST_ROOT/$fn.sh"
  [ -s "$TEST_ROOT/$fn.sh" ] || { echo "FAIL: $fn not found" >&2; exit 1; }
  # shellcheck source=/dev/null
  . "$TEST_ROOT/$fn.sh"
done
extract_fn append_extra_sans_agy_resume "  " > "$TEST_ROOT/extra.sh"
[ -s "$TEST_ROOT/extra.sh" ] || { echo "FAIL: append_extra_sans_agy_resume not found" >&2; exit 1; }
# shellcheck source=/dev/null
. "$TEST_ROOT/extra.sh"

launch="11111111-1111-4111-8111-111111111111"
sibling="22222222-2222-4222-8222-222222222222"
conv1="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
conv2="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
subconv="cccccccc-cccc-4ccc-8ccc-cccccccccccc"
gone="dddddddd-dddd-4ddd-8ddd-dddddddddddd"

touch "$convs/$conv1.db" "$convs/$conv2.db" "$convs/$subconv.db"

# Missing / invalid live-session-id records return empty and emit no stderr.
agy_live_conversation "$launch" 2> "$TEST_ROOT/missing.err"
[ ! -s "$TEST_ROOT/missing.err" ] \
  || { echo "FAIL: missing live-session-id wrote to stderr" >&2; exit 1; }
[ -z "$(agy_live_conversation "$launch")" ]
[ -z "$(agy_live_conversation "../escape")" ]

# agy_native_conversation checks session sidecar + .db presence.
printf '{"nativeSessionId":"%s"}\n' "$conv1" > "$SESSION_STATE_DIR/pseudomail.json"
[ "$(agy_native_conversation pseudomail)" = "$conv1" ]
printf '{"nativeSessionId":"%s"}\n' "$gone" > "$SESSION_STATE_DIR/stale.json"
[ -z "$(agy_native_conversation stale)" ]
printf '{"nativeSessionId":"../bad"}\n' > "$SESSION_STATE_DIR/bad.json"
[ -z "$(agy_native_conversation bad)" ]

# Exercise claude-session-start-hook.sh agy under a fake agy owner process.
cat > "$TEST_ROOT/fake-agy.sh" <<'SH'
if [ "${1:-}" = nested ]; then
  shift
  bash -c 'exec -a agy bash "$@"' agy "$0" "$@"
else
  box="$1"; payload="$2"
  if [ -n "$box" ]; then
    printf '%s\n' "$payload" | AGENT_BOX_SESSION_ID="$box" bash "$HOOK" agy
  else
    printf '%s\n' "$payload" | env -u AGENT_BOX_SESSION_ID bash "$HOOK" agy
  fi
fi
SH
export HOOK
run_agy_hook() {
  bash -c 'export AGENT_BOX_AGY_PID=$$; exec -a agy bash "$@"' \
    agy "$TEST_ROOT/fake-agy.sh" "$@"
}

# v1.5.22+: SessionStart with rootConversationId records immediately and prints {}.
out="$(run_agy_hook "$launch" "{\"hookEventName\":\"SessionStart\",\"conversationId\":\"$conv1\",\"rootConversationId\":\"$conv1\"}")"
[ "$out" = "{}" ] || { echo "FAIL: SessionStart stdout was $out" >&2; exit 1; }
[ "$(agy_live_conversation "$launch")" = "$conv1" ]

# v1.5.22+: PreInvocation updates live-session-id on conversation switch (/resume or /clear).
out="$(run_agy_hook "$launch" "{\"hookEventName\":\"PreInvocation\",\"conversationId\":\"$conv2\",\"rootConversationId\":\"$conv2\"}")"
[ "$out" = "{}" ]
[ "$(agy_live_conversation "$launch")" = "$conv2" ]

# Sibling session keeps its own independent conversation.
run_agy_hook "$sibling" "{\"hookEventName\":\"SessionStart\",\"conversationId\":\"$conv1\",\"rootConversationId\":\"$conv1\"}" >/dev/null
[ "$(agy_live_conversation "$sibling")" = "$conv1" ]
[ "$(agy_live_conversation "$launch")" = "$conv2" ]

# v1.5.22+: rootConversationId takes precedence over subagent conversationId.
run_agy_hook "$launch" "{\"hookEventName\":\"SessionStart\",\"conversationId\":\"$subconv\",\"rootConversationId\":\"$conv2\"}" >/dev/null
[ "$(agy_live_conversation "$launch")" = "$conv2" ]

# v1.5.21 fallback (no rootConversationId): fail closed when transcriptPath is missing, absent, or empty.
sub_dir="$HOME/.gemini/antigravity-cli/brain/$subconv/.system_generated/logs"
mkdir -p "$sub_dir"
out="$(run_agy_hook "$launch" "{\"hookEventName\":\"SessionStart\",\"conversationId\":\"$subconv\"}")"
[ "$out" = "{}" ]
[ "$(agy_live_conversation "$launch")" = "$conv2" ] \
  || { echo "FAIL: missing transcriptPath overwrote parent conversation" >&2; exit 1; }
out="$(run_agy_hook "$launch" "{\"hookEventName\":\"SessionStart\",\"conversationId\":\"$subconv\",\"transcriptPath\":\"~/.gemini/antigravity-cli/brain/$subconv/.system_generated/logs/missing.jsonl\"}")"
[ "$out" = "{}" ]
[ "$(agy_live_conversation "$launch")" = "$conv2" ] \
  || { echo "FAIL: absent transcript file overwrote parent conversation" >&2; exit 1; }
: > "$sub_dir/empty.jsonl"
out="$(run_agy_hook "$launch" "{\"hookEventName\":\"SessionStart\",\"conversationId\":\"$subconv\",\"transcriptPath\":\"~/.gemini/antigravity-cli/brain/$subconv/.system_generated/logs/empty.jsonl\"}")"
[ "$out" = "{}" ]
[ "$(agy_live_conversation "$launch")" = "$conv2" ] \
  || { echo "FAIL: empty transcript file overwrote parent conversation" >&2; exit 1; }

# v1.5.21 fallback (no rootConversationId): SYSTEM-sourced transcript is a subagent and must not overwrite.
printf '{"step_index":0,"source":"SYSTEM","type":"SYSTEM_MESSAGE"}\n' > "$sub_dir/transcript.jsonl"
run_agy_hook "$launch" "{\"hookEventName\":\"SessionStart\",\"conversationId\":\"$subconv\",\"transcriptPath\":\"~/.gemini/antigravity-cli/brain/$subconv/.system_generated/logs/transcript.jsonl\"}" >/dev/null
[ "$(agy_live_conversation "$launch")" = "$conv2" ] \
  || { echo "FAIL: v1.5.21 subagent overwrote parent conversation" >&2; exit 1; }

# v1.5.21 fallback (no rootConversationId): non-SYSTEM root transcript records cleanly.
root_dir="$HOME/.gemini/antigravity-cli/brain/$conv1/.system_generated/logs"
mkdir -p "$root_dir"
printf '{"step_index":0,"source":"USER_EXPLICIT","type":"USER_INPUT"}\n' > "$root_dir/transcript.jsonl"
out="$(run_agy_hook "$launch" "{\"hookEventName\":\"PreInvocation\",\"conversationId\":\"$conv1\",\"transcriptPath\":\"~/.gemini/antigravity-cli/brain/$conv1/.system_generated/logs/transcript.jsonl\"}")"
[ "$out" = "{}" ]
[ "$(agy_live_conversation "$launch")" = "$conv1" ] \
  || { echo "FAIL: v1.5.21 root transcript failed to record" >&2; exit 1; }
run_agy_hook "$launch" "{\"hookEventName\":\"PreInvocation\",\"conversationId\":\"$conv2\",\"rootConversationId\":\"$conv2\"}" >/dev/null
[ "$(agy_live_conversation "$launch")" = "$conv2" ]

# Nested agy invocation (different PID) must not overwrite the parent session.
out="$(run_agy_hook nested "$launch" "{\"hookEventName\":\"SessionStart\",\"conversationId\":\"$conv1\",\"rootConversationId\":\"$conv1\"}")"
[ "$out" = "{}" ]
[ "$(agy_live_conversation "$launch")" = "$conv2" ] \
  || { echo "FAIL: nested agy overwrote parent conversation" >&2; exit 1; }

# Missing AGENT_BOX_SESSION_ID is a no-op and prints {}.
out="$(run_agy_hook "" "{\"hookEventName\":\"SessionStart\",\"conversationId\":\"$conv1\",\"rootConversationId\":\"$conv1\"}")"
[ "$out" = "{}" ]

# agy_resume_target: uses native sidecar only when no live record exists;
# when live record points to a deleted .db (e.g. after /clear), do NOT fall
# back to an older sidecar conversation.
fresh_launch="33333333-3333-4333-8333-333333333333"
[ "$(agy_resume_target "$fresh_launch" pseudomail)" = "$conv1" ] \
  || { echo "FAIL: absent live record did not fall back to sidecar" >&2; exit 1; }
[ "$(agy_resume_target "$launch" pseudomail)" = "$conv2" ] \
  || { echo "FAIL: live record did not win over sidecar" >&2; exit 1; }

# Stale / deleted .db returns empty even when live-session-id points to it,
# and agy_resume_target must not resurrect the older sidecar conversation.
printf '%s\n' "$gone" > "$HOME/.local/state/agent-box/live-session-id/$launch"
[ -z "$(agy_live_conversation "$launch")" ]
[ -z "$(agy_resume_target "$launch" pseudomail)" ] \
  || { echo "FAIL: deleted live .db fell back to older sidecar conversation" >&2; exit 1; }

# seed_agy_state creates/updates ~/.gemini/config/hooks.json while preserving user hooks.
mkdir -p "$HOME/.gemini/config"
printf '{"user-lint":{"PostToolUse":[{"matcher":"run_command","hooks":[{"type":"command","command":"true"}]}]}}\n' \
  > "$HOME/.gemini/config/hooks.json"
AGENT_BOX_SESSION_HOOK_BIN="/nix/store/old-hook/bin/agent-box-claude-session-start-hook" seed_agy_state
jq -e '."user-lint".PostToolUse | length == 1' "$HOME/.gemini/config/hooks.json" >/dev/null
jq -e '."agent-box-session-id".SessionStart[0].command == "/nix/store/old-hook/bin/agent-box-claude-session-start-hook agy"' "$HOME/.gemini/config/hooks.json" >/dev/null
jq -e '."agent-box-session-id".PreInvocation[0].command == "/nix/store/old-hook/bin/agent-box-claude-session-start-hook agy"' "$HOME/.gemini/config/hooks.json" >/dev/null

# Re-seeding updates the hook path (e.g. after box update) without dropping user hooks.
AGENT_BOX_SESSION_HOOK_BIN="/nix/store/new-hook/bin/agent-box-claude-session-start-hook" seed_agy_state
jq -e '."user-lint".PostToolUse | length == 1' "$HOME/.gemini/config/hooks.json" >/dev/null
jq -e '."agent-box-session-id".SessionStart[0].command == "/nix/store/new-hook/bin/agent-box-claude-session-start-hook agy"' "$HOME/.gemini/config/hooks.json" >/dev/null

# append_extra_sans_agy_resume strips resume flags before `--` and preserves others + post-`--` args.
cmd="agy"
sjson='{"extraArgs":["--model","gemini-pro-orchestrator-neon","-r","old1","--resume","old2","--conversation","old3","--conversation=old4","-r=old5","--resume=old6","-c","--continue","--effort","high","--","-r","keep-me"]}'
append_extra_sans_agy_resume
[ "$cmd" = "agy --model gemini-pro-orchestrator-neon --effort high -- -r keep-me" ] \
  || { echo "FAIL: unexpected filtered cmd: $cmd" >&2; exit 1; }

echo "agy supervisor: OK"
