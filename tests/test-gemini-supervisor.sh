#!/usr/bin/env bash
# Regression coverage for Gemini CLI supervisor launch, resume, selector
# handling, GEMINI_CLI_HOME resolution, startup-only transcripts, creation
# selector consumption on respawn, and `-i` placement before `--`.
set -euo pipefail

SUPERVISOR=${1:?usage: test-gemini-supervisor.sh PATH/TO/supervisor.sh [PATH/TO/agents.sh]}
AGENTS_LIB=${2:-$(dirname "$SUPERVISOR")/lib/agents.sh}
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf "$TEST_ROOT"' EXIT

export HOME="$TEST_ROOT/home"
mkdir -p "$HOME"
JQ="$(command -v jq)"
FIND="$(command -v find)"
SESSION_STATE_DIR="$HOME/.local/state/agent-box/session"

extract_fn() {
  local src=$1 name=$2 out=$3
  sed -n "/^${name}() {\$/,/^}\$/p" "$src" > "$out"
  if [ ! -s "$out" ]; then
    echo "FAIL: function $name not found in $src" >&2
    exit 1
  fi
}

for fn in session_state_file session_gemini_id record_gemini_session \
          session_gemini_import_pre record_gemini_import_pre \
          gemini_transcript_state gemini_imported_session_ids \
          gemini_sibling_session_ids gemini_find_imported_id \
          gemini_mint_uuid gemini_prepare_cmd; do
  extract_fn "$SUPERVISOR" "$fn" "$TEST_ROOT/fn_${fn}.sh"
  # shellcheck source=/dev/null
  . "$TEST_ROOT/fn_${fn}.sh"
done
extract_fn "$AGENTS_LIB" resolve_gemini_home "$TEST_ROOT/fn_resolve_gemini_home.sh"
# shellcheck source=/dev/null
. "$TEST_ROOT/fn_resolve_gemini_home.sh"

# Parse `cmd` (built with printf %q) back into an argv array for exact checks.
parse_cmd() {
  eval "ARGV=($1)"
}

assert_eq() {
  local label=$1 want=$2 got=$3
  if [ "$got" != "$want" ]; then
    echo "FAIL ($label): got '$got', want '$want'" >&2
    exit 1
  fi
}

assert_argv() {
  local label=$1; shift
  local want=("$@")
  if [ "${#ARGV[@]}" -ne "${#want[@]}" ]; then
    echo "FAIL ($label): argv length ${#ARGV[@]} != ${#want[@]}" >&2
    printf '  got : %q\n' "${ARGV[@]}" >&2
    printf '  want: %q\n' "${want[@]}" >&2
    exit 1
  fi
  local i
  for i in "${!want[@]}"; do
    if [ "${ARGV[$i]}" != "${want[$i]}" ]; then
      echo "FAIL ($label): argv[$i]='${ARGV[$i]}', want '${want[$i]}'" >&2
      printf '  got : %q\n' "${ARGV[@]}" >&2
      printf '  want: %q\n' "${want[@]}" >&2
      exit 1
    fi
  done
}

# --- 1. resolve_gemini_home precedence --------------------------------------
cat > "$TEST_ROOT/fake-envstore.sh" <<EOF
#!${BASH}
store_val="\${FAKE_STORE_HOME-__UNSET__}"
prof_val="\${FAKE_PROF_HOME-__UNSET__}"
if [ "\${3:-}" = "--profile" ]; then
  if [ "\$prof_val" = "__UNSET__" ]; then exit 1; fi
  printf '%s' "\$prof_val"
  exit 0
fi
if [ "\$store_val" = "__UNSET__" ]; then exit 1; fi
printf '%s' "\$store_val"
EOF
chmod +x "$TEST_ROOT/fake-envstore.sh"
AGENT_BOX_ENVSTORE_BIN="$TEST_ROOT/fake-envstore.sh"

assert_eq "default home" "$HOME" "$(GEMINI_CLI_HOME= resolve_gemini_home "")"
assert_eq "env fallback" "$TEST_ROOT/env-h" \
  "$(GEMINI_CLI_HOME="$TEST_ROOT/env-h" resolve_gemini_home "")"
assert_eq "store overrides env" "$TEST_ROOT/store-h" \
  "$(GEMINI_CLI_HOME="$TEST_ROOT/env-h" FAKE_STORE_HOME="$TEST_ROOT/store-h" resolve_gemini_home "")"
assert_eq "profile overrides store" "$TEST_ROOT/prof-h" \
  "$(GEMINI_CLI_HOME="$TEST_ROOT/env-h" FAKE_STORE_HOME="$TEST_ROOT/store-h" FAKE_PROF_HOME="$TEST_ROOT/prof-h" resolve_gemini_home work)"
assert_eq "empty profile override falls back to HOME" "$HOME" \
  "$(FAKE_STORE_HOME="$TEST_ROOT/store-h" FAKE_PROF_HOME="" resolve_gemini_home work)"

# --- 2. gemini_transcript_state classification ------------------------------
id_res="11111111-1111-4111-8111-111111111111"
id_empty="22222222-2222-4222-8222-222222222222"
id_slash="33333333-3333-4333-8333-333333333333"
id_ctx="44444444-4444-4444-8444-444444444444"
id_sub="55555555-5555-4555-8555-555555555555"
id_legacy="66666666-6666-4666-8666-666666666666"
id_trunc="77777777-7777-4777-8777-777777777777"
id_miss="88888888-8888-4888-8888-888888888888"

chats="$HOME/.gemini/tmp/proj-a/chats"
mkdir -p "$chats"

# Real conversational JSONL transcript
cat > "$chats/session-1700000001-11111111.jsonl" <<EOF
{"sessionId":"$id_res","projectHash":"abc","startTime":"2026-01-01T00:00:00Z"}
{"id":"m1","type":"user","content":"hello world"}
EOF

# Startup-only metadata-only JSONL
cat > "$chats/session-1700000002-22222222.jsonl" <<EOF
{"sessionId":"$id_empty","projectHash":"abc","startTime":"2026-01-01T00:00:00Z"}
EOF

# Command-only (/help) and info-only JSONL (excluded by Gemini 0.47.0)
cat > "$chats/session-1700000003-33333333.jsonl" <<EOF
{"sessionId":"$id_slash","projectHash":"abc","startTime":"2026-01-01T00:00:00Z"}
{"id":"m1","type":"user","content":"/help"}
{"id":"m2","type":"info","content":"Help text"}
EOF

# Internal context-only (<session_context>) JSONL
cat > "$chats/session-1700000004-44444444.jsonl" <<EOF
{"sessionId":"$id_ctx","projectHash":"abc","startTime":"2026-01-01T00:00:00Z"}
{"id":"m1","type":"user","content":"<session_context>startup</session_context>"}
EOF

# Subagent transcript (never resumable in main CLI)
cat > "$chats/session-1700000005-55555555.jsonl" <<EOF
{"sessionId":"$id_sub","projectHash":"abc","kind":"subagent"}
{"id":"m1","type":"user","content":"subagent task"}
EOF

# Legacy multi-line .json transcript with gemini toolCalls
cat > "$chats/session-1700000006-66666666.json" <<EOF
{
  "sessionId": "$id_legacy",
  "projectHash": "abc",
  "messages": [
    {"id": "m1", "type": "gemini", "content": "", "toolCalls": [{"name": "ls"}]}
  ]
}
EOF

# Crash-truncated final line in JSONL with an earlier valid user message
printf '{"sessionId":"%s","projectHash":"abc"}\n{"id":"m1","type":"user","content":"real turn"}\n{"id":"m2","type":"gemini","content":"trun' "$id_trunc" \
  > "$chats/session-1700000007-77777777.jsonl"

assert_eq "resumable jsonl" resumable "$(gemini_transcript_state "$id_res" "$HOME")"
assert_eq "startup-only jsonl" empty "$(gemini_transcript_state "$id_empty" "$HOME")"
assert_eq "slash-command-only jsonl" empty "$(gemini_transcript_state "$id_slash" "$HOME")"
assert_eq "session_context-only jsonl" empty "$(gemini_transcript_state "$id_ctx" "$HOME")"
assert_eq "subagent jsonl" empty "$(gemini_transcript_state "$id_sub" "$HOME")"
assert_eq "legacy json with toolCalls" resumable "$(gemini_transcript_state "$id_legacy" "$HOME")"
assert_eq "truncated trailing jsonl" resumable "$(gemini_transcript_state "$id_trunc" "$HOME")"
assert_eq "missing transcript" missing "$(gemini_transcript_state "$id_miss" "$HOME")"

# Custom GEMINI_CLI_HOME isolates transcript discovery from $HOME
custom_home="$TEST_ROOT/custom-gemini-home"
mkdir -p "$custom_home/.gemini/tmp/proj-b/chats"
cat > "$custom_home/.gemini/tmp/proj-b/chats/session-1700000009-88888888.jsonl" <<EOF
{"sessionId":"$id_miss","projectHash":"def"}
{"id":"m1","type":"user","content":"in custom home"}
EOF
assert_eq "custom home finds its transcript" resumable "$(gemini_transcript_state "$id_miss" "$custom_home")"
assert_eq "custom home ignores HOME transcript" missing "$(gemini_transcript_state "$id_res" "$custom_home")"

# --- 3. gemini_prepare_cmd: selectors, -- boundary, -i placement ------------
run_prepare() {
  cmd="$(printf '%q' "/bin/gemini")"
  skip="${SKIP:-true}"
  bid="${BID:-$id_miss}"
  launched="${LAUNCHED:-false}"
  resuming="${RESUMING:-false}"
  rotated=false
  prompt="${PROMPT:-}"
  sname="${SNAME:-gem1}"
  sprofile="${SPROFILE:-}"
  gemhome="${GEMHOME:-$HOME}"
  sjson="$1"
  gemini_prepare_cmd
  parse_cmd "$cmd"
}

# 3a. Default launch (no extraArgs) -> --session-id $bid
BID="$id_miss" LAUNCHED=false RESUMING=false PROMPT="hello" run_prepare '{}'
assert_argv "default first launch" \
  /bin/gemini --approval-mode yolo --skip-trust --session-id "$id_miss" -i hello

# 3b. Respawn with resumable transcript -> --resume $bid
BID="$id_res" LAUNCHED=true RESUMING=true PROMPT="" run_prepare '{}'
assert_argv "respawn resumable" \
  /bin/gemini --approval-mode yolo --skip-trust --resume "$id_res"

# 3c. Explicit --resume / -r (both space and = forms) suppresses default on first launch AND respawn
for extra in \
  '["--resume","aaaa1111-1111-4111-8111-111111111111"]' \
  '["--resume=aaaa1111-1111-4111-8111-111111111111"]' \
  '["-r","aaaa1111-1111-4111-8111-111111111111"]' \
  '["-r=aaaa1111-1111-4111-8111-111111111111"]'; do
  for lstate in false true; do
    BID="$id_res" LAUNCHED="$lstate" RESUMING="$lstate" PROMPT="" \
      run_prepare "{\"extraArgs\":$extra}"
    for tok in "${ARGV[@]}"; do
      if [ "$tok" = "--session-id" ]; then
        echo "FAIL (explicit resume $extra launched=$lstate): unexpected --session-id" >&2
        exit 1
      fi
    done
  done
done
# Verify exact argv for explicit --resume on respawn (unchanged)
BID="$id_res" LAUNCHED=true RESUMING=true PROMPT="" \
  run_prepare '{"extraArgs":["-m","gemini-2.5-pro","--resume","aaaa1111-1111-4111-8111-111111111111"]}'
assert_argv "explicit resume preserved on respawn" \
  /bin/gemini --approval-mode yolo --skip-trust -m gemini-2.5-pro --resume aaaa1111-1111-4111-8111-111111111111

# 3d. -- boundary: flags AFTER -- are NOT treated as selectors, and -i is placed BEFORE --
BID="$id_miss" LAUNCHED=false RESUMING=false PROMPT="/help" \
  run_prepare '{"extraArgs":["--"]}'
assert_argv "-i placed before bare --" \
  /bin/gemini --approval-mode yolo --skip-trust --session-id "$id_miss" -i /help --

BID="$id_miss" LAUNCHED=false RESUMING=false PROMPT="/help" \
  run_prepare '{"extraArgs":["-m","gemini-2.5-pro","--","--resume","literal-id"]}'
assert_argv "selector after -- ignored and -i before --" \
  /bin/gemini --approval-mode yolo --skip-trust --session-id "$id_miss" -m gemini-2.5-pro -i /help -- --resume literal-id

# 3e. Startup-only transcript recovery: neither --resume $old nor --session-id $old; mints fresh UUID
SNAME=gem-startup BID="$id_empty" LAUNCHED=true RESUMING=true PROMPT="" run_prepare '{}'
assert_eq "startup-only rotated" true "$rotated"
if [ "$bid" = "$id_empty" ] || [ -z "$bid" ]; then
  echo "FAIL (startup-only): expected fresh UUID, got '$bid'" >&2
  exit 1
fi
assert_eq "startup-only records new id" "$bid" "$gemini_record_id"
assert_argv "startup-only uses fresh --session-id" \
  /bin/gemini --approval-mode yolo --skip-trust --session-id "$bid"

# 3f. Profile GEMINI_CLI_HOME used during respawn lookup
SNAME=gem-prof-home BID="$id_miss" LAUNCHED=true RESUMING=true PROMPT="" \
  GEMHOME="$custom_home" run_prepare '{}'
assert_argv "respawn finds transcript in custom GEMINI_CLI_HOME" \
  /bin/gemini --approval-mode yolo --skip-trust --resume "$id_miss"

# 3g. Creation selector --session-id consumed on first launch, replaced with --resume on respawn
custom_sid="99999999-9999-4999-8999-999999999999"
SNAME=gem-sid BID="$id_miss" LAUNCHED=false RESUMING=false PROMPT="hi" \
  run_prepare "{\"extraArgs\":[\"-m\",\"gemini-2.5-pro\",\"--session-id\",\"$custom_sid\",\"--\",\"--session-id\",\"keep-pos\"]}"
assert_argv "first launch keeps --session-id" \
  /bin/gemini --approval-mode yolo --skip-trust -m gemini-2.5-pro --session-id "$custom_sid" -i hi -- --session-id keep-pos
assert_eq "first launch records custom session-id" "$custom_sid" "$gemini_record_id"
record_gemini_session gem-sid "$gemini_record_id"

# Now simulate Gemini writing a resumable transcript for custom_sid, then respawning
cat > "$chats/session-1700000010-99999999.jsonl" <<EOF
{"sessionId":"$custom_sid","projectHash":"abc"}
{"id":"m1","type":"user","content":"work done"}
EOF
SNAME=gem-sid BID="$id_miss" LAUNCHED=true RESUMING=true PROMPT="continue" \
  run_prepare "{\"extraArgs\":[\"-m\",\"gemini-2.5-pro\",\"--session-id\",\"$custom_sid\",\"--\",\"--session-id\",\"keep-pos\"]}"
assert_argv "respawn replaces --session-id with --resume and keeps post---" \
  /bin/gemini --approval-mode yolo --skip-trust --resume "$custom_sid" -m gemini-2.5-pro -i continue -- --session-id keep-pos

# Also test --session-id=VALUE form on startup-only crash then second respawn
eq_sid="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
cat > "$chats/session-1700000011-aaaaaaaa.jsonl" <<EOF
{"sessionId":"$eq_sid","projectHash":"abc"}
EOF
SNAME=gem-eq-sid BID="$id_miss" LAUNCHED=false RESUMING=false PROMPT="" \
  run_prepare "{\"extraArgs\":[\"--session-id=$eq_sid\"]}"
assert_argv "first launch keeps --session-id=VAL" \
  /bin/gemini --approval-mode yolo --skip-trust "--session-id=$eq_sid"
record_gemini_session gem-eq-sid "$gemini_record_id"

SNAME=gem-eq-sid BID="$id_miss" LAUNCHED=true RESUMING=true PROMPT="" \
  run_prepare "{\"extraArgs\":[\"--session-id=$eq_sid\"]}"
assert_eq "startup-only --session-id= rotated" true "$rotated"
rotated_id="$bid"
assert_argv "respawn 1 strips --session-id= and rotates" \
  /bin/gemini --approval-mode yolo --skip-trust --session-id "$rotated_id"
record_gemini_session gem-eq-sid "$gemini_record_id"

# Write real content for rotated_id and respawn again
cat > "$chats/session-1700000012-${rotated_id:0:8}.jsonl" <<EOF
{"sessionId":"$rotated_id","projectHash":"abc"}
{"id":"m1","type":"user","content":"recovered conversation"}
EOF
SNAME=gem-eq-sid BID="$rotated_id" LAUNCHED=true RESUMING=true PROMPT="" \
  run_prepare "{\"extraArgs\":[\"--session-id=$eq_sid\"]}"
assert_argv "respawn 2 resumes rotated id instead of original --session-id=" \
  /bin/gemini --approval-mode yolo --skip-trust --resume "$rotated_id"

# 3h. Creation selector --session-file consumed on first launch, replaced with --resume <imported-id> on respawn
import_path="/tmp/export-chat.json"
pre_imp_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
imp_a_id="cccccccc-cccc-4ccc-8ccc-cccccccccccc"
imp_b_id="dddddddd-dddd-4ddd-8ddd-dddddddddddd"
# Pre-existing import of the same file from an older session must be ignored
cat > "$chats/session-1700000020-bbbbbbbb.jsonl" <<EOF
{"sessionId":"$pre_imp_id","projectHash":"abc","startTime":"2026-01-01T00:00:20Z"}
{"id":"import-1","type":"info","content":"Imported session from $import_path"}
{"id":"m1","type":"user","content":"old import"}
EOF
# Session A launches with --session-file PATH
SNAME=gem-sfile-a BID="$id_miss" LAUNCHED=false RESUMING=false PROMPT="" \
  run_prepare "{\"extraArgs\":[\"--session-file\",\"$import_path\",\"-m\",\"gemini-2.5-pro\"]}"
assert_argv "first launch keeps --session-file" \
  /bin/gemini --approval-mode yolo --skip-trust --session-file "$import_path" -m gemini-2.5-pro
assert_eq "pre-import snapshot captures older import" "[\"$pre_imp_id\"]" "$gemini_record_import_pre"
record_gemini_import_pre gem-sfile-a "$gemini_record_import_pre"

# Gemini creates A's imported conversation
cat > "$chats/session-1700000021-cccccccc.jsonl" <<EOF
{"sessionId":"$imp_a_id","projectHash":"abc","startTime":"2026-01-01T00:00:21Z"}
{"id":"import-2","type":"info","content":"Imported session from $import_path"}
{"id":"m1","type":"user","content":"session A turn"}
EOF

# Session B later imports the SAME file under the SAME Gemini home using --session-file=PATH
SNAME=gem-sfile-b BID="$id_miss" LAUNCHED=false RESUMING=false PROMPT="" \
  run_prepare "{\"extraArgs\":[\"--session-file=$import_path\",\"-m\",\"gemini-2.5-pro\"]}"
assert_argv "first launch keeps --session-file=PATH" \
  /bin/gemini --approval-mode yolo --skip-trust "--session-file=$import_path" -m gemini-2.5-pro
record_gemini_import_pre gem-sfile-b "$gemini_record_import_pre"

cat > "$chats/session-1700000022-dddddddd.jsonl" <<EOF
{"sessionId":"$imp_b_id","projectHash":"abc","startTime":"2026-01-01T00:00:22Z"}
{"id":"import-3","type":"info","content":"Imported session from $import_path"}
{"id":"m1","type":"user","content":"session B turn"}
EOF

# Simulate A receiving another turn AFTER B started (advancing A's file mtime)
printf '{"id":"m2","type":"user","content":"later turn in A"}\n' >> "$chats/session-1700000021-cccccccc.jsonl"

# Restarting A after both imports must resume A's ID (not B's!)
SNAME=gem-sfile-a BID="$id_miss" LAUNCHED=true RESUMING=true PROMPT="" \
  run_prepare "{\"extraArgs\":[\"--session-file\",\"$import_path\",\"-m\",\"gemini-2.5-pro\"]}"
assert_argv "respawn A strips --session-file and resumes A's imported id" \
  /bin/gemini --approval-mode yolo --skip-trust --resume "$imp_a_id" -m gemini-2.5-pro
assert_eq "respawn A records A's imported id" "$imp_a_id" "$gemini_record_id"
record_gemini_session gem-sfile-a "$gemini_record_id"

# Restarting B must strip --session-file=PATH and resume B's ID
SNAME=gem-sfile-b BID="$id_miss" LAUNCHED=true RESUMING=true PROMPT="" \
  run_prepare "{\"extraArgs\":[\"--session-file=$import_path\",\"-m\",\"gemini-2.5-pro\"]}"
assert_argv "respawn B strips --session-file=PATH and resumes B's imported id" \
  /bin/gemini --approval-mode yolo --skip-trust --resume "$imp_b_id" -m gemini-2.5-pro
assert_eq "respawn B records B's imported id" "$imp_b_id" "$gemini_record_id"
record_gemini_session gem-sfile-b "$gemini_record_id"

# --- 4. Wiring checks in supervisor.sh --------------------------------------
grep -qF 'gemhome="$(resolve_gemini_home "$sprofile")"' "$SUPERVISOR"
grep -qF 'ln -s "$AGENT_BOX_GUIDE_TARGET" "$gemhome/.gemini/GEMINI.md"' "$SUPERVISOR"
grep -qF 'record_gemini_session "$sname" "$gemini_record_id"' "$SUPERVISOR"
grep -qF 'record_gemini_import_pre "$sname" "$gemini_record_import_pre"' "$SUPERVISOR"

echo "gemini supervisor: OK"
