#!/usr/bin/env bash
# Regression coverage for Gemini CLI supervisor launch, resume, selector
# handling, GEMINI_CLI_HOME resolution (including relative paths), project-
# scoped transcript classification, JSONL $rewindTo replay, approval-mode
# deduplication, reserved `latest` creation IDs, per-session --session-file
# aliasing and retryable imports, and `-i` placement before `--`.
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
          session_gemini_import_alias record_gemini_import_alias \
          gemini_project_chats_dir gemini_transcript_state \
          gemini_find_imported_id gemini_mint_uuid gemini_prepare_cmd; do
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

# --- 1. resolve_gemini_home precedence & relative path resolution -----------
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

assert_eq "default home" "$HOME" "$(GEMINI_CLI_HOME= resolve_gemini_home "" "$HOME")"
assert_eq "env fallback" "$TEST_ROOT/env-h" \
  "$(GEMINI_CLI_HOME="$TEST_ROOT/env-h" resolve_gemini_home "" "$HOME")"
assert_eq "store overrides env" "$TEST_ROOT/store-h" \
  "$(GEMINI_CLI_HOME="$TEST_ROOT/env-h" FAKE_STORE_HOME="$TEST_ROOT/store-h" resolve_gemini_home "" "$HOME")"
assert_eq "profile overrides store" "$TEST_ROOT/prof-h" \
  "$(GEMINI_CLI_HOME="$TEST_ROOT/env-h" FAKE_STORE_HOME="$TEST_ROOT/store-h" FAKE_PROF_HOME="$TEST_ROOT/prof-h" resolve_gemini_home work "$HOME")"
assert_eq "empty profile override falls back to HOME" "$HOME" \
  "$(FAKE_STORE_HOME="$TEST_ROOT/store-h" FAKE_PROF_HOME="" resolve_gemini_home work "$HOME")"
assert_eq "relative GEMINI_CLI_HOME resolves against pane cwd" "$TEST_ROOT/repo/gem-state" \
  "$(FAKE_PROF_HOME="gem-state" resolve_gemini_home work "$TEST_ROOT/repo")"
assert_eq "absolute GEMINI_CLI_HOME unchanged regardless of cwd" "/opt/gem" \
  "$(FAKE_PROF_HOME="/opt/gem" resolve_gemini_home work "$TEST_ROOT/repo")"

# --- 2. Project scoping & gemini_transcript_state (including $rewindTo) -----
proj_a="$TEST_ROOT/proj-a"
proj_b="$TEST_ROOT/proj-b"
proj_legacy="$TEST_ROOT/proj-legacy"
mkdir -p "$proj_a" "$proj_b" "$proj_legacy"

id_res="11111111-1111-4111-8111-111111111111"
id_empty="22222222-2222-4222-8222-222222222222"
id_slash="33333333-3333-4333-8333-333333333333"
id_ctx="44444444-4444-4444-8444-444444444444"
id_sub="55555555-5555-4555-8555-555555555555"
id_legacy="66666666-6666-4666-8666-666666666666"
id_trunc="77777777-7777-4777-8777-777777777777"
id_miss="88888888-8888-4888-8888-888888888888"
id_rewound="91111111-1111-4111-8111-111111111111"
id_cross="92222222-2222-4222-8222-222222222222"

chats="$HOME/.gemini/tmp/proj-a/chats"
chats_b="$HOME/.gemini/tmp/proj-b/chats"
mkdir -p "$chats" "$chats_b"
printf '{"projects":{"%s":"proj-a","%s":"proj-b"}}\n' "$proj_a" "$proj_b" \
  > "$HOME/.gemini/projects.json"

# Legacy sha256 project directory (no projects.json entry)
legacy_hash="$(printf '%s' "$proj_legacy" | sha256sum | cut -d' ' -f1)"
mkdir -p "$HOME/.gemini/tmp/$legacy_hash/chats"
assert_eq "projects.json lookup" "$chats" "$(gemini_project_chats_dir "$proj_a" "$HOME")"
assert_eq "legacy sha256 lookup" "$HOME/.gemini/tmp/$legacy_hash/chats" \
  "$(gemini_project_chats_dir "$proj_legacy" "$HOME")"

# Real conversational JSONL transcript
cat > "$chats/session-1700000001-11111111.jsonl" <<EOF
{"sessionId":"$id_res","projectHash":"abc","startTime":"2026-01-01T00:00:00Z"}
{"id":"m1","type":"user","content":"hello world"}
EOF

# Startup-only metadata-only JSONL
cat > "$chats/session-1700000002-22222222.jsonl" <<EOF
{"sessionId":"$id_empty","projectHash":"abc","startTime":"2026-01-01T00:00:00Z"}
EOF

# Command-only (/help) and info-only JSONL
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

# Subagent transcript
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

# JSONL with a real turn that is then rewound via $rewindTo -> empty!
cat > "$chats/session-1700000008-91111111.jsonl" <<EOF
{"sessionId":"$id_rewound","projectHash":"abc"}
{"id":"m1","type":"user","content":"first turn"}
{"id":"m2","type":"gemini","content":"reply"}
EOF
assert_eq "before rewind is resumable" resumable "$(gemini_transcript_state "$id_rewound" "$HOME" "$proj_a")"
printf '{"$rewindTo":"m1"}\n' >> "$chats/session-1700000008-91111111.jsonl"
assert_eq 'after $rewindTo first turn is empty' empty "$(gemini_transcript_state "$id_rewound" "$HOME" "$proj_a")"

# Cross-project isolation: same explicit ID is startup-only in proj-a, resumable in proj-b
cat > "$chats/session-1700000009-92222222.jsonl" <<EOF
{"sessionId":"$id_cross","projectHash":"a"}
EOF
cat > "$chats_b/session-1700000009-92222222.jsonl" <<EOF
{"sessionId":"$id_cross","projectHash":"b"}
{"id":"m1","type":"user","content":"real conversation in project B"}
EOF
assert_eq "proj-a sees startup-only, not proj-b" empty "$(gemini_transcript_state "$id_cross" "$HOME" "$proj_a")"
assert_eq "proj-b sees resumable" resumable "$(gemini_transcript_state "$id_cross" "$HOME" "$proj_b")"

assert_eq "resumable jsonl" resumable "$(gemini_transcript_state "$id_res" "$HOME" "$proj_a")"
assert_eq "startup-only jsonl" empty "$(gemini_transcript_state "$id_empty" "$HOME" "$proj_a")"
assert_eq "slash-command-only jsonl" empty "$(gemini_transcript_state "$id_slash" "$HOME" "$proj_a")"
assert_eq "session_context-only jsonl" empty "$(gemini_transcript_state "$id_ctx" "$HOME" "$proj_a")"
assert_eq "subagent jsonl" empty "$(gemini_transcript_state "$id_sub" "$HOME" "$proj_a")"
assert_eq "legacy json with toolCalls" resumable "$(gemini_transcript_state "$id_legacy" "$HOME" "$proj_a")"
assert_eq "truncated trailing jsonl" resumable "$(gemini_transcript_state "$id_trunc" "$HOME" "$proj_a")"
assert_eq "missing transcript" missing "$(gemini_transcript_state "$id_miss" "$HOME" "$proj_a")"

# Custom GEMINI_CLI_HOME isolates transcript discovery from $HOME
custom_home="$TEST_ROOT/custom-gemini-home"
mkdir -p "$custom_home/.gemini/tmp/proj-a/chats"
printf '{"projects":{"%s":"proj-a"}}\n' "$proj_a" > "$custom_home/.gemini/projects.json"
cat > "$custom_home/.gemini/tmp/proj-a/chats/session-1700000009-88888888.jsonl" <<EOF
{"sessionId":"$id_miss","projectHash":"def"}
{"id":"m1","type":"user","content":"in custom home"}
EOF
assert_eq "custom home finds its transcript" resumable "$(gemini_transcript_state "$id_miss" "$custom_home" "$proj_a")"
assert_eq "custom home ignores HOME transcript" missing "$(gemini_transcript_state "$id_res" "$custom_home" "$proj_a")"

# --- 3. gemini_prepare_cmd: selectors, approvals, -- boundary, -i -----------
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
  wd="${WD:-$proj_a}"
  gemhome="${GEMHOME:-$HOME}"
  sjson="$1"
  gemini_prepare_cmd
  parse_cmd "$cmd"
}

# 3a. Default launch (no extraArgs) -> --approval-mode yolo --skip-trust --session-id $bid
BID="$id_miss" LAUNCHED=false RESUMING=false PROMPT="hello" run_prepare '{}'
assert_argv "default first launch" \
  /bin/gemini --approval-mode yolo --skip-trust --session-id "$id_miss" -i hello

# 3b. Respawn with resumable transcript -> --resume $bid
BID="$id_res" LAUNCHED=true RESUMING=true PROMPT="" run_prepare '{}'
assert_argv "respawn resumable" \
  /bin/gemini --approval-mode yolo --skip-trust --resume "$id_res"

# 3c. Explicit approval options suppress default --approval-mode yolo (only before --)
BID="$id_miss" LAUNCHED=false RESUMING=false PROMPT="" run_prepare '{"extraArgs":["--yolo"]}'
assert_argv "explicit --yolo suppresses --approval-mode yolo" \
  /bin/gemini --skip-trust --session-id "$id_miss" --yolo

BID="$id_miss" LAUNCHED=false RESUMING=false PROMPT="" run_prepare '{"extraArgs":["-y"]}'
assert_argv "explicit -y suppresses --approval-mode yolo" \
  /bin/gemini --skip-trust --session-id "$id_miss" -y

BID="$id_miss" LAUNCHED=false RESUMING=false PROMPT="" run_prepare '{"extraArgs":["--approval-mode","plan"]}'
assert_argv "explicit --approval-mode plan suppresses default" \
  /bin/gemini --skip-trust --session-id "$id_miss" --approval-mode plan

BID="$id_miss" LAUNCHED=false RESUMING=false PROMPT="" run_prepare '{"extraArgs":["--","--yolo"]}'
assert_argv "--yolo after -- does not suppress default approval mode" \
  /bin/gemini --approval-mode yolo --skip-trust --session-id "$id_miss" -- --yolo

# 3d. Explicit --resume / -r (including `--resume latest`) preserved on first launch & respawn
for extra in \
  '["--resume","aaaa1111-1111-4111-8111-111111111111"]' \
  '["--resume=aaaa1111-1111-4111-8111-111111111111"]' \
  '["-r","aaaa1111-1111-4111-8111-111111111111"]' \
  '["-r=aaaa1111-1111-4111-8111-111111111111"]' \
  '["--resume","latest"]'; do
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
BID="$id_res" LAUNCHED=true RESUMING=true PROMPT="" \
  run_prepare '{"extraArgs":["-m","gemini-2.5-pro","--resume","latest"]}'
assert_argv "explicit --resume latest preserved on respawn" \
  /bin/gemini --approval-mode yolo --skip-trust -m gemini-2.5-pro --resume latest

# 3e. -- boundary: flags AFTER -- are NOT treated as selectors, and -i is placed BEFORE --
BID="$id_miss" LAUNCHED=false RESUMING=false PROMPT="/help" \
  run_prepare '{"extraArgs":["--"]}'
assert_argv "-i placed before bare --" \
  /bin/gemini --approval-mode yolo --skip-trust --session-id "$id_miss" -i /help --

BID="$id_miss" LAUNCHED=false RESUMING=false PROMPT="/help" \
  run_prepare '{"extraArgs":["-m","gemini-2.5-pro","--","--resume","literal-id"]}'
assert_argv "selector after -- ignored and -i before --" \
  /bin/gemini --approval-mode yolo --skip-trust --session-id "$id_miss" -m gemini-2.5-pro -i /help -- --resume literal-id

# 3f. Startup-only & cross-project startup-only recovery rotates to fresh UUID
SNAME=gem-startup BID="$id_cross" LAUNCHED=true RESUMING=true PROMPT="" WD="$proj_a" run_prepare '{}'
assert_eq "cross-project startup-only rotated in proj-a" true "$rotated"
if [ "$bid" = "$id_cross" ] || [ -z "$bid" ]; then
  echo "FAIL (startup-only): expected fresh UUID, got '$bid'" >&2
  exit 1
fi
assert_argv "startup-only uses fresh --session-id" \
  /bin/gemini --approval-mode yolo --skip-trust --session-id "$bid"

# 3g. Creation ID trimming (`--session-id ' work-123 '`) and reserved `latest`
SNAME=gem-trim BID="$id_miss" LAUNCHED=false RESUMING=false PROMPT="" \
  run_prepare '{"extraArgs":["--session-id"," work-123 "]}'
assert_argv "first launch preserves raw --session-id arg" \
  /bin/gemini --approval-mode yolo --skip-trust --session-id " work-123 "
assert_eq "trimmed ID recorded" "work-123" "$gemini_record_id"
record_gemini_session gem-trim "$gemini_record_id"
cat > "$chats/session-1700000015-work-123.jsonl" <<EOF
{"sessionId":"work-123","projectHash":"abc"}
{"id":"m1","type":"user","content":"trimmed id conversation"}
EOF
SNAME=gem-trim BID="$id_miss" LAUNCHED=true RESUMING=true PROMPT="" \
  run_prepare '{"extraArgs":["--session-id"," work-123 "]}'
assert_argv "respawn resumes trimmed ID" \
  /bin/gemini --approval-mode yolo --skip-trust --resume work-123

# Reserved creation ID `--session-id latest` must NEVER become `--resume latest`
SNAME=gem-latest BID="$id_miss" LAUNCHED=false RESUMING=false PROMPT="" \
  run_prepare '{"extraArgs":["--session-id"," latest "]}'
assert_argv "reserved --session-id latest replaced with managed UUID" \
  /bin/gemini --approval-mode yolo --skip-trust --session-id "$id_miss"

# 3h. Overlapping concurrent --session-file imports AND retryable missing file
import_path="$TEST_ROOT/export-chat.json"
missing_path="$TEST_ROOT/missing-chat.json"
imp_a_id="cccccccc-cccc-4ccc-8ccc-cccccccccccc"
imp_b_id="dddddddd-dddd-4ddd-8ddd-dddddddddddd"
bid_a="10000000-0000-4000-8000-00000000000a"
bid_b="10000000-0000-4000-8000-00000000000b"
bid_m="10000000-0000-4000-8000-00000000000c"

# Overlapping concurrent launches: A (--session-file PATH) and B (--session-file=PATH)
# BOTH launch before EITHER writes a transcript!
SNAME=gem-ov-a BID="$bid_a" LAUNCHED=false RESUMING=false PROMPT="" \
  run_prepare "{\"extraArgs\":[\"--session-file\",\"$import_path\",\"-m\",\"gemini-2.5-pro\"]}"
alias_a="$gemini_record_import_alias"
record_gemini_import_alias gem-ov-a "$alias_a"
assert_argv "A first launch uses A's per-session alias" \
  /bin/gemini --approval-mode yolo --skip-trust --session-file "$alias_a" -m gemini-2.5-pro
assert_eq "A alias points to import_path" "$import_path" "$(readlink "$alias_a")"

SNAME=gem-ov-b BID="$bid_b" LAUNCHED=false RESUMING=false PROMPT="" \
  run_prepare "{\"extraArgs\":[\"--session-file=$import_path\",\"-m\",\"gemini-2.5-pro\"]}"
alias_b="$gemini_record_import_alias"
record_gemini_import_alias gem-ov-b "$alias_b"
assert_argv "B first launch uses B's per-session alias (= form)" \
  /bin/gemini --approval-mode yolo --skip-trust "--session-file=$alias_b" -m gemini-2.5-pro

# A's import finishes FIRST; B restarts BEFORE B's import exists -> B must NOT steal A's transcript!
cat > "$chats/session-1700000021-cccccccc.jsonl" <<EOF
{"sessionId":"$imp_a_id","projectHash":"abc","startTime":"2026-01-01T00:00:21Z"}
{"id":"import-2","type":"info","content":"Imported session from $alias_a"}
{"id":"m1","type":"user","content":"session A turn"}
EOF
SNAME=gem-ov-b BID="$bid_b" LAUNCHED=true RESUMING=true PROMPT="" \
  run_prepare "{\"extraArgs\":[\"--session-file=$import_path\",\"-m\",\"gemini-2.5-pro\"]}"
assert_argv "B restart before B import stays on B's alias (never steals A)" \
  /bin/gemini --approval-mode yolo --skip-trust "--session-file=$alias_b" -m gemini-2.5-pro

# Now B's import completes; B restarts and resumes B's ID; A restarts and resumes A's ID!
cat > "$chats/session-1700000022-dddddddd.jsonl" <<EOF
{"sessionId":"$imp_b_id","projectHash":"abc","startTime":"2026-01-01T00:00:22Z"}
{"id":"import-3","type":"info","content":"Imported session from $alias_b"}
{"id":"m1","type":"user","content":"session B turn"}
EOF
SNAME=gem-ov-b BID="$bid_b" LAUNCHED=true RESUMING=true PROMPT="" \
  run_prepare "{\"extraArgs\":[\"--session-file=$import_path\",\"-m\",\"gemini-2.5-pro\"]}"
assert_argv "B resumes B's imported id" \
  /bin/gemini --approval-mode yolo --skip-trust --resume "$imp_b_id" -m gemini-2.5-pro

SNAME=gem-ov-a BID="$bid_a" LAUNCHED=true RESUMING=true PROMPT="" \
  run_prepare "{\"extraArgs\":[\"--session-file\",\"$import_path\",\"-m\",\"gemini-2.5-pro\"]}"
assert_argv "A resumes A's imported id" \
  /bin/gemini --approval-mode yolo --skip-trust --resume "$imp_a_id" -m gemini-2.5-pro

# Retryable missing file: first launch fails without creating a transcript; retry preserves --session-file!
SNAME=gem-missing BID="$bid_m" LAUNCHED=false RESUMING=false PROMPT="" \
  run_prepare "{\"extraArgs\":[\"--session-file\",\"$missing_path\"]}"
alias_m="$gemini_record_import_alias"
record_gemini_import_alias gem-missing "$alias_m"
# Retry after operator restores file (launched=true, still no transcript) -> keeps --session-file!
SNAME=gem-missing BID="$bid_m" LAUNCHED=true RESUMING=true PROMPT="" \
  run_prepare "{\"extraArgs\":[\"--session-file\",\"$missing_path\"]}"
assert_argv "retry on failed import keeps --session-file until transcript confirmed" \
  /bin/gemini --approval-mode yolo --skip-trust --session-file "$alias_m"
# Once Gemini creates the transcript, respawn strips --session-file and resumes it!
imp_m_id="eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
cat > "$chats/session-1700000025-eeeeeeee.jsonl" <<EOF
{"sessionId":"$imp_m_id","projectHash":"abc","startTime":"2026-01-01T00:00:25Z"}
{"id":"import-4","type":"info","content":"Imported session from $alias_m"}
{"id":"m1","type":"user","content":"imported after restore"}
EOF
SNAME=gem-missing BID="$bid_m" LAUNCHED=true RESUMING=true PROMPT="" \
  run_prepare "{\"extraArgs\":[\"--session-file\",\"$missing_path\"]}"
assert_argv "after confirmed import, respawn resumes imported id" \
  /bin/gemini --approval-mode yolo --skip-trust --resume "$imp_m_id"

# --- 4. Wiring checks in supervisor.sh --------------------------------------
grep -qF 'gemhome="$(resolve_gemini_home "$sprofile" "$wd")"' "$SUPERVISOR"
grep -qF 'ln -s "$AGENT_BOX_GUIDE_TARGET" "$gemhome/.gemini/GEMINI.md"' "$SUPERVISOR"
grep -qF 'record_gemini_session "$sname" "$gemini_record_id"' "$SUPERVISOR"
grep -qF 'record_gemini_import_alias "$sname" "$gemini_record_import_alias"' "$SUPERVISOR"

echo "gemini supervisor: OK"
