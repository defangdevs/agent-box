#!/usr/bin/env bash
# The supervisor starts the web chat's routing worker only once the app has
# accepted a message, hands it the router settings from the env store, and
# never runs two.
set -euo pipefail

SUPERVISOR=${1:?usage: test-chat-supervisor.sh PATH/TO/supervisor.sh}
TEST_ROOT="$(mktemp -d)"
trap 'kill "${chat_pid:-0}" 2>/dev/null || true; rm -rf "$TEST_ROOT"' EXIT

export HOME="$TEST_ROOT/home"
export CALLS="$TEST_ROOT/calls"
mkdir -p "$HOME" "$TEST_ROOT/bin"
: > "$CALLS"

sed -n '/^supervise_chat() {$/,/^}$/p' "$SUPERVISOR" > "$TEST_ROOT/function.sh"
[ -s "$TEST_ROOT/function.sh" ] || { echo "FAIL: supervise_chat not found" >&2; exit 1; }
# shellcheck source=/dev/null
. "$TEST_ROOT/function.sh"

cat > "$TEST_ROOT/bin/agent-box-chat" <<'STUB'
#!/bin/sh
printf '%s\t%s\t%s\n' "$*" "${AGENT_BOX_ROUTER_BACKEND:-}" "${AGENT_BOX_ROUTER_MODEL:-}" >> "$CALLS"
trap 'exit 0' TERM INT
while :; do sleep 1; done
STUB
chmod +x "$TEST_ROOT/bin/agent-box-chat"
cat > "$TEST_ROOT/bin/envstore" <<'STUB'
#!/bin/sh
printf '{"AGENT_BOX_ROUTER_BACKEND":"codex","AGENT_BOX_ROUTER_MODEL":"gpt-6-luna"}\n'
STUB
chmod +x "$TEST_ROOT/bin/envstore"
AGENT_BOX_ENVSTORE_BIN="$TEST_ROOT/bin/envstore"
JQ="$(command -v jq)"
chat_pid=""
chat_last_start=0

fail() { echo "FAIL: $*" >&2; exit 1; }

# No binary: nothing.
AGENT_BOX_CHAT_BIN="$TEST_ROOT/bin/missing"
supervise_chat
[ -z "$chat_pid" ] || fail "started without a binary"

# A binary but no log yet (the app was never used): nothing.
AGENT_BOX_CHAT_BIN="$TEST_ROOT/bin/agent-box-chat"
supervise_chat
[ -z "$chat_pid" ] || fail "started before the app accepted a message"

# The first accepted message creates the log: the worker starts, once.
mkdir -p "$HOME/.local/state/agent-box/chat"
: > "$HOME/.local/state/agent-box/chat/log.jsonl"
supervise_chat
[ -n "$chat_pid" ] || fail "did not start once the log exists"
first="$chat_pid"
for _ in $(seq 50); do [ -s "$CALLS" ] && break; sleep 0.1; done
[ "$(cat "$CALLS")" = "$(printf 'serve\tcodex\tgpt-6-luna')" ] || fail "unexpected start: $(cat "$CALLS")"
supervise_chat
[ "$chat_pid" = "$first" ] || fail "started a second worker"
[ "$(wc -l < "$CALLS")" -eq 1 ] || fail "ran serve twice"

# A worker that died is restarted, but not more than once per 10 s.
kill "$chat_pid"; wait "$chat_pid" 2>/dev/null || true
supervise_chat
[ "$chat_pid" = "$first" ] || fail "restarted inside the 10 s back-off"
chat_last_start=0
supervise_chat
[ "$chat_pid" != "$first" ] || fail "did not restart a dead worker"
for _ in $(seq 50); do [ "$(wc -l < "$CALLS")" -eq 2 ] && break; sleep 0.1; done
[ "$(wc -l < "$CALLS")" -eq 2 ] || fail "restart did not run serve"
echo "chat supervisor: ok"
