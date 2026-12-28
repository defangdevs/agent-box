#!/usr/bin/env bash
# The supervisor parks a quiet hook on memory pressure (#1207): PSI or low
# MemAvailable, held for a while, one park per cooldown, never when calm.
set -euo pipefail

SUPERVISOR=${1:?usage: test-memory-pressure-park.sh PATH/TO/supervisor.sh}
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf "$TEST_ROOT"' EXIT
CALLS="$TEST_ROOT/calls"
: > "$CALLS"

sed -n '/^memory_pressure() {$/,/^}$/p;/^park_on_memory_pressure() {$/,/^}$/p' "$SUPERVISOR" > "$TEST_ROOT/function.sh"
grep -q '^park_on_memory_pressure()' "$TEST_ROOT/function.sh" || { echo "FAIL: function not found" >&2; exit 1; }
# shellcheck source=/dev/null
. "$TEST_ROOT/function.sh"

agent-box-session() { echo "$*" >> "$CALLS"; return 0; }
fail() { echo "FAIL: $*" >&2; exit 1; }
set_mem() {  # PSI some avg10, MemAvailable kB (MemTotal is 8000000)
  printf 'some avg10=%s avg60=0.00 avg300=0.00 total=1\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=1\n' "$1" > "$TEST_ROOT/psi"
  printf 'MemTotal:       8000000 kB\nMemAvailable:   %s kB\n' "$2" > "$TEST_ROOT/mem"
}
calls() { wc -l < "$CALLS" | tr -d ' '; }
export AGENT_BOX_PSI_FILE="$TEST_ROOT/psi" AGENT_BOX_MEMINFO_FILE="$TEST_ROOT/mem"
export AGENT_BOX_PARK_HOLD_S=0 AGENT_BOX_PARK_COOLDOWN_S=3600

set_mem 0.20 5000000
memory_pressure && fail "calm box read as pressured"
set_mem 12.50 5000000
memory_pressure || fail "PSI at 12.5 not read as pressure"
set_mem 0.00 900000
memory_pressure || fail "MemAvailable 11% not read as pressure"
set_mem 0.00 1200000
memory_pressure && fail "MemAvailable exactly 15% must not trigger"

# Unreadable inputs are calm, not pressure.
AGENT_BOX_PSI_FILE="$TEST_ROOT/none" AGENT_BOX_MEMINFO_FILE="$TEST_ROOT/none" memory_pressure && fail "missing files read as pressure"

set_mem 0.00 5000000
park_on_memory_pressure
[ "$(calls)" = 0 ] || fail "parked a calm box"

set_mem 12.0 5000000
park_on_memory_pressure
park_on_memory_pressure
[ "$(calls)" = 1 ] || fail "cooldown: expected 1 park, got $(calls)"
grep -qx 'hibernate' "$CALLS" || fail "did not call 'agent-box-session hibernate'"

# The hold time: pressure that has not lasted long enough parks nothing.
: > "$CALLS"; _mp_last=0; _mp_since=""
AGENT_BOX_PARK_HOLD_S=30 park_on_memory_pressure
[ "$(calls)" = 0 ] || fail "parked before the hold time passed"
# Calm resets the hold.
set_mem 0.00 5000000
park_on_memory_pressure
[ -z "$_mp_since" ] || fail "calm did not reset the hold"
echo "ok: memory-pressure park"
