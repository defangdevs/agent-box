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
          session_gemini_import_export_count record_gemini_import_export_count \
          session_gemini_kickoff_id record_gemini_kickoff_id clear_gemini_kickoff_id \
          session_gemini_worktree_path record_gemini_worktree_path \
          gemini_project_chats_dir gemini_worktree_project_root \
          gemini_find_worktree_wd gemini_transcript_state \
          gemini_find_imported_id gemini_export_message_count \
          gemini_import_kickoff_accepted \
          gemini_mint_uuid gemini_prepare_cmd \
          record_gemini_pending_guide seed_pending_gemini_guides \
          sweep_session_state; do
  extract_fn "$SUPERVISOR" "$fn" "$TEST_ROOT/fn_${fn}.sh"
  # shellcheck source=/dev/null
  . "$TEST_ROOT/fn_${fn}.sh"
done
NL="
"
extract_fn "$AGENTS_LIB" resolve_codex_home "$TEST_ROOT/fn_resolve_codex_home.sh"
# shellcheck source=/dev/null
. "$TEST_ROOT/fn_resolve_codex_home.sh"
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
if [ "\${2:-}" != "GEMINI_CLI_HOME" ]; then exit 1; fi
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
  ip="${IP:-}"
  sname="${SNAME:-gem1}"
  sprofile="${SPROFILE:-}"
  wd="${WD:-$proj_a}"
  gemhome="${GEMHOME-$HOME}"
  gemini_pane_tmp="${PANE_TMP:-}"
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

# Retryable missing file: first launch fails without creating a transcript; retry preserves --session-file AND initialPrompt!
SNAME=gem-missing BID="$bid_m" LAUNCHED=false RESUMING=false PROMPT="Kickoff task" \
  IP="Kickoff task" run_prepare "{\"extraArgs\":[\"--session-file\",\"$missing_path\"]}"
assert_eq "pending import flag on first launch" "true" "$gemini_import_pending"
alias_m="$gemini_record_import_alias"
record_gemini_import_alias gem-missing "$alias_m"
# Retry after operator restores file (containing an exported turn with the SAME text as the pending kickoff!)
# -> keeps --session-file, -i, and records geminiImportExportCount!
cat > "$missing_path" <<'EOF'
{"sessionId":"old-exp","messages":[{"id":"m0","type":"user","content":"Kickoff task"},{"id":"m1","type":"gemini","content":"previous answer"}]}
EOF
SNAME=gem-missing BID="$bid_m" LAUNCHED=true RESUMING=true PROMPT="" \
  IP="Kickoff task" run_prepare "{\"extraArgs\":[\"--session-file\",\"$missing_path\"]}"
assert_eq "pending import flag on retry" "true" "$gemini_import_pending"
assert_eq "export message count recorded from restored file" "2" "$gemini_record_import_export_count"
record_gemini_import_export_count gem-missing "$gemini_record_import_export_count"
assert_argv "retry on failed import keeps --session-file and kickoff prompt until transcript confirmed" \
  /bin/gemini --approval-mode yolo --skip-trust --session-file "$alias_m" -i "Kickoff task"
# Gemini CLI 0.47.0 writes the import marker BEFORE the exported turns!
# Even when an exported turn has the exact same text ("Kickoff task"), it must NOT count as kickoff acceptance!
imp_m_id="eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
cat > "$chats/session-1700000025-eeeeeeee.jsonl" <<EOF
{"sessionId":"$imp_m_id","projectHash":"abc","startTime":"2026-01-01T00:00:25Z"}
{"id":"import-4","type":"info","content":"Imported session from $alias_m"}
{"id":"m0","type":"user","content":"Kickoff task"}
{"id":"m1","type":"gemini","content":"previous answer"}
EOF
SNAME=gem-missing BID="$bid_m" LAUNCHED=true RESUMING=true PROMPT="" \
  IP="Kickoff task" run_prepare "{\"extraArgs\":[\"--session-file\",\"$missing_path\"]}"
assert_eq "kickoff pending when only exported turn matches kickoff" "true" "$gemini_kickoff_pending"
assert_eq "import not yet fully confirmed before new kickoff turn" "false" "$gemini_import_confirmed"
assert_argv "import confirmed with matching exported turn -> still resume imported id with -i" \
  /bin/gemini --approval-mode yolo --skip-trust --resume "$imp_m_id" -i "Kickoff task"

# Once the NEW kickoff prompt is recorded after the exported turns, respawn resumes without replaying -i!
printf '%s\n' '{"id":"m-kickoff","type":"user","content":"Kickoff task"}' \
  >> "$chats/session-1700000025-eeeeeeee.jsonl"
SNAME=gem-missing BID="$bid_m" LAUNCHED=true RESUMING=true PROMPT="" \
  IP="Kickoff task" run_prepare "{\"extraArgs\":[\"--session-file\",\"$missing_path\"]}"
assert_eq "confirmed import flag on resume after kickoff acceptance" "true" "$gemini_import_confirmed"
assert_eq "kickoff pending cleared after acceptance" "false" "$gemini_kickoff_pending"
assert_eq "pending import flag cleared on resume" "false" "$gemini_import_pending"
assert_argv "after kickoff accepted on imported session, respawn resumes without re-sending kickoff" \
  /bin/gemini --approval-mode yolo --skip-trust --resume "$imp_m_id"

# Expanded @file reference in kickoff prompt: displayContent matches original kickoff while content has expanded file!
exp_at_path="$TEST_ROOT/export-at.json"
cat > "$exp_at_path" <<'EOF'
{"sessionId":"old-at","messages":[{"id":"e0","type":"user","content":"prior turn"}]}
EOF
bid_at="abababab-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
SNAME=gem-at BID="$bid_at" LAUNCHED=false RESUMING=false PROMPT="Summarize @README.md" \
  IP="Summarize @README.md" run_prepare "{\"extraArgs\":[\"--session-file\",\"$exp_at_path\"]}"
alias_at="$gemini_record_import_alias"
record_gemini_import_alias gem-at "$alias_at"
record_gemini_import_export_count gem-at "$gemini_record_import_export_count"
imp_at_id="acacacac-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
cat > "$chats/session-1700000026-acacacac.jsonl" <<EOF
{"sessionId":"$imp_at_id","projectHash":"abc","startTime":"2026-01-01T00:00:26Z"}
{"id":"import-at","type":"info","content":"Imported session from $alias_at"}
{"id":"e0","type":"user","content":"prior turn"}
{"id":"u-at","type":"user","content":[{"text":"Summarize "},{"text":"README file contents..."}],"displayContent":"Summarize @README.md"}
EOF
SNAME=gem-at BID="$bid_at" LAUNCHED=true RESUMING=true PROMPT="" \
  IP="Summarize @README.md" run_prepare "{\"extraArgs\":[\"--session-file\",\"$exp_at_path\"]}"
assert_eq "expanded @file kickoff recognized via displayContent" "true" "$gemini_import_confirmed"
assert_eq "expanded @file kickoff clears pending flag" "false" "$gemini_kickoff_pending"
assert_argv "expanded @file kickoff resumes without re-sending -i" \
  /bin/gemini --approval-mode yolo --skip-trust --resume "$imp_at_id"

# Empty import rotation: when imported transcript has no resumable turns and dies before -i,
# retry rotates to a replacement ID bound via geminiKickoffId; once that replacement conversation
# records the kickoff (with no import marker!), next restart acknowledges kickoff and stops re-sending -i!
empty_exp_path="$TEST_ROOT/export-empty.json"
cat > "$empty_exp_path" <<'EOF'
{"sessionId":"old-empty","messages":[]}
EOF
bid_emp="dededede-dddd-4ddd-8ddd-dddddddddddd"
SNAME=gem-empty-imp BID="$bid_emp" LAUNCHED=false RESUMING=false PROMPT="Kickoff after empty import" \
  IP="Kickoff after empty import" run_prepare "{\"extraArgs\":[\"--session-file\",\"$empty_exp_path\"]}"
alias_emp="$gemini_record_import_alias"
record_gemini_import_alias gem-empty-imp "$alias_emp"
record_gemini_import_export_count gem-empty-imp "$gemini_record_import_export_count"
imp_emp_id="dfdfdfdf-dddd-4ddd-8ddd-dddddddddddd"
cat > "$chats/session-1700000027-dfdfdfdf.jsonl" <<EOF
{"sessionId":"$imp_emp_id","projectHash":"abc","startTime":"2026-01-01T00:00:27Z"}
{"id":"import-emp","type":"info","content":"Imported session from $alias_emp"}
EOF
SNAME=gem-empty-imp BID="$bid_emp" LAUNCHED=true RESUMING=true PROMPT="" \
  IP="Kickoff after empty import" run_prepare "{\"extraArgs\":[\"--session-file\",\"$empty_exp_path\"]}"
rot_emp_id="$gemini_record_id"
assert_eq "empty import rotation binds gemini_record_kickoff_id to replacement id" "$rot_emp_id" "$gemini_record_kickoff_id"
assert_eq "empty import rotation keeps kickoff pending" "true" "$gemini_kickoff_pending"
assert_argv "empty import rotation launches replacement --session-id with -i" \
  /bin/gemini --approval-mode yolo --skip-trust --session-id "$rot_emp_id" -i "Kickoff after empty import"
record_gemini_kickoff_id gem-empty-imp "$rot_emp_id"
assert_eq "record_gemini_kickoff_id atomically persists geminiSessionId too" "$rot_emp_id" \
  "$(session_gemini_id gem-empty-imp)"
assert_eq "record_gemini_kickoff_id persists geminiKickoffId" "$rot_emp_id" \
  "$(session_gemini_kickoff_id gem-empty-imp)"
# Retry after failed tmux spawn (replacement transcript missing, bid still old): publishes reserved ID in bid!
SNAME=gem-empty-imp BID="$bid_emp" LAUNCHED=true RESUMING=true PROMPT="" \
  IP="Kickoff after empty import" run_prepare "{\"extraArgs\":[\"--session-file\",\"$empty_exp_path\"]}"
assert_eq "failed-spawn retry updates bid to reserved replacement id" "$rot_emp_id" "$bid"
assert_eq "failed-spawn retry sets gemini_record_id to reserved replacement id" "$rot_emp_id" "$gemini_record_id"
assert_argv "failed-spawn retry launches reserved --session-id with -i" \
  /bin/gemini --approval-mode yolo --skip-trust --session-id "$rot_emp_id" -i "Kickoff after empty import"
# Malformed JSON sidecar is quarantined and rebuilt atomically by record_gemini_kickoff_id:
printf '{not valid json' > "$(session_state_file gem-corrupt-sc)"
record_gemini_kickoff_id gem-corrupt-sc "$rot_emp_id"
assert_eq "malformed sidecar rebuilt with geminiSessionId" "$rot_emp_id" \
  "$(session_gemini_id gem-corrupt-sc)"
assert_eq "malformed sidecar rebuilt with geminiKickoffId" "$rot_emp_id" \
  "$(session_gemini_kickoff_id gem-corrupt-sc)"
# Replacement conversation starts fresh (no import marker) and accepts the kickoff turn:
cat > "$chats/session-1700000028-${rot_emp_id:0:8}.jsonl" <<EOF
{"sessionId":"$rot_emp_id","projectHash":"abc","startTime":"2026-01-01T00:00:28Z"}
{"id":"u-rot","type":"user","content":"Kickoff after empty import"}
EOF
SNAME=gem-empty-imp BID="$rot_emp_id" LAUNCHED=true RESUMING=true PROMPT="" \
  IP="Kickoff after empty import" run_prepare "{\"extraArgs\":[\"--session-file\",\"$empty_exp_path\"]}"
assert_eq "rotated replacement conversation acknowledges kickoff without import marker" "true" "$gemini_import_confirmed"
assert_eq "rotated replacement clears kickoff pending" "false" "$gemini_kickoff_pending"
assert_eq "rotated replacement requests clearing geminiKickoffId" "true" "$gemini_clear_kickoff_id"
assert_argv "rotated replacement resumes without re-sending -i" \
  /bin/gemini --approval-mode yolo --skip-trust --resume "$rot_emp_id"

# --- 4. Profile HOME fallback, ownership check, symlinked chats, non-text turns, worktrees, alias failure, orphan sweep ---

# 4a. resolve_gemini_home honors profile HOME > box store HOME > supervisor HOME,
# treats empty GEMINI_CLI_HOME as unset, and uses Gemini's TMPDIR fallback when
# profile explicitly sets HOME="".
fake_envstore_home="$TEST_ROOT/fake-envstore-home"
cat > "$fake_envstore_home" <<EOF
#!${BASH}
case "\$*" in
  ("get GEMINI_CLI_HOME") exit 1 ;;
  ("get HOME") printf '%s' "/box-home" ;;
  ("get GEMINI_CLI_HOME --profile p-home") printf '%s' "" ;;
  ("get HOME --profile p-home") printf '%s' "/prof-home" ;;
  ("get GEMINI_CLI_HOME --profile p-box") exit 1 ;;
  ("get HOME --profile p-box") exit 1 ;;
  ("get GEMINI_CLI_HOME --profile p-empty-home") exit 1 ;;
  ("get HOME --profile p-empty-home") printf '%s' "" ;;
  ("get TMPDIR --profile p-empty-home") exit 1 ;;
  ("get GEMINI_CLI_HOME --profile p-rel-wt") printf '%s' "gem-state" ;;
  ("get GEMINI_CLI_HOME --profile p-nl") printf '/srv/gemini\n' ;;
  ("get CODEX_HOME --profile p-nl") printf '/srv/codex\n' ;;
  (*) exit 1 ;;
esac
EOF
chmod +x "$fake_envstore_home"
assert_eq "resolve_gemini_home uses profile HOME when GEMINI_CLI_HOME is empty" "/prof-home" \
  "$(AGENT_BOX_ENVSTORE_BIN="$fake_envstore_home" GEMINI_CLI_HOME=/ignored resolve_gemini_home p-home "$proj_a")"
assert_eq "resolve_gemini_home uses box store HOME when profile leaves HOME unset" "/box-home" \
  "$(AGENT_BOX_ENVSTORE_BIN="$fake_envstore_home" GEMINI_CLI_HOME="" resolve_gemini_home p-box "$proj_a")"
assert_eq "resolve_gemini_home uses pane TMPDIR fallback when profile sets HOME empty" "/pane-tmp" \
  "$(AGENT_BOX_ENVSTORE_BIN="$fake_envstore_home" GEMINI_CLI_HOME="" resolve_gemini_home p-empty-home "$proj_a" "/pane-tmp")"
nl_gem="$(AGENT_BOX_ENVSTORE_BIN="$fake_envstore_home" GEMINI_CLI_HOME="" resolve_gemini_home p-nl "$proj_a" && printf x)"
assert_eq "resolve_gemini_home preserves trailing newline" $'/srv/gemini\n' "${nl_gem%x}"
nl_codex="$(AGENT_BOX_ENVSTORE_BIN="$fake_envstore_home" CODEX_HOME="" resolve_codex_home p-nl && printf x)"
assert_eq "resolve_codex_home preserves trailing newline" $'/srv/codex\n' "${nl_codex%x}"

# 4b. Stale projects.json slug whose .project_root belongs to another project is rejected
# (both in tmp/<slug>/.project_root AND in history/<slug>/.project_root), and marker recovery
# also rejects slugs whose tmp and history markers conflict while accepting history-only markers.
stale_home="$TEST_ROOT/stale-home"
stale_proj_a="$TEST_ROOT/stale-proj-a"
stale_proj_b="$TEST_ROOT/stale-proj-b"
stale_proj_c="$TEST_ROOT/stale-proj-c"
mkdir -p "$stale_proj_a" "$stale_proj_b" "$stale_proj_c" \
  "$stale_home/.gemini/tmp/old/chats" "$stale_home/.gemini/tmp/real-a/chats" \
  "$stale_home/.gemini/tmp/hist-only/chats" "$stale_home/.gemini/history/hist-only"
printf '%s\n' "$stale_proj_b" > "$stale_home/.gemini/tmp/old/.project_root"
printf '%s\n' "$stale_proj_a" > "$stale_home/.gemini/tmp/real-a/.project_root"
printf '{"projects":{"%s":"old"}}\n' "$stale_proj_a" > "$stale_home/.gemini/projects.json"
assert_eq "stale projects.json slug rejected in favor of verified .project_root" \
  "$stale_home/.gemini/tmp/real-a/chats" \
  "$(gemini_project_chats_dir "$stale_proj_a" "$stale_home")"

# Conflicting markers: tmp/old names B while history/old names A -> marker recovery MUST reject old!
mkdir -p "$stale_home/.gemini/history/old"
printf '%s\n' "$stale_proj_a" > "$stale_home/.gemini/history/old/.project_root"
rm -rf "$stale_home/.gemini/tmp/real-a"
assert_eq "conflicting tmp vs history .project_root markers rejected in recovery" "" \
  "$(gemini_project_chats_dir "$stale_proj_a" "$stale_home")"

# Also when tmp/old/.project_root is absent, history/old/.project_root mismatch rejects stale slug!
mkdir -p "$stale_home/.gemini/tmp/real-a/chats"
printf '%s\n' "$stale_proj_a" > "$stale_home/.gemini/tmp/real-a/.project_root"
rm -f "$stale_home/.gemini/tmp/old/.project_root"
printf '%s\n' "$stale_proj_b" > "$stale_home/.gemini/history/old/.project_root"
assert_eq "stale projects.json slug rejected via history/<slug>/.project_root mismatch" \
  "$stale_home/.gemini/tmp/real-a/chats" \
  "$(gemini_project_chats_dir "$stale_proj_a" "$stale_home")"

# History-only marker (no tmp/<slug>/.project_root) IS accepted in recovery!
printf '%s\n' "$stale_proj_c" > "$stale_home/.gemini/history/hist-only/.project_root"
assert_eq "history-only .project_root marker accepted when tmp marker is absent" \
  "$stale_home/.gemini/tmp/hist-only/chats" \
  "$(gemini_project_chats_dir "$stale_proj_c" "$stale_home")"

# Embedded newline in --cwd / .project_root is read completely (not truncated to line 1).
nl_proj="$TEST_ROOT/proj-line1"$'\n'"line2"
mkdir -p "$nl_proj" "$stale_home/.gemini/tmp/nl-slug/chats"
printf '%s\n' "$nl_proj" > "$stale_home/.gemini/tmp/nl-slug/.project_root"
assert_eq "embedded newline in .project_root matched by marker recovery" \
  "$stale_home/.gemini/tmp/nl-slug/chats" \
  "$(gemini_project_chats_dir "$nl_proj" "$stale_home")"

# Content-based export message counting: JSONL stored in a .json file counts all records,
# while unrecognized JSON returns empty (unknown, not 0).
jsonl_named_json="$TEST_ROOT/jsonl-export.json"
cat > "$jsonl_named_json" <<'EOF'
{"sessionId":"old-jsonl","projectHash":"abc"}
{"id":"j1","type":"user","content":"first"}
{"id":"j2","type":"gemini","content":"reply"}
EOF
assert_eq "JSONL content in .json file counted by format not suffix" "2" \
  "$(gemini_export_message_count "$jsonl_named_json")"
bad_export="$TEST_ROOT/not-a-transcript.json"
printf '{"unrelated":true}\n' > "$bad_export"
assert_eq "unrecognized export returns empty instead of 0" "" \
  "$(gemini_export_message_count "$bad_export")"

# Relative --session-file with --worktree resolves from the worktree dir, not base checkout.
wt_sfile_repo="$TEST_ROOT/wt-sfile-repo"
wt_sfile_home="$TEST_ROOT/wt-sfile-home"
wt_sfile_dir="$wt_sfile_repo/.gemini/worktrees/wt-imp"
mkdir -p "$wt_sfile_dir" "$wt_sfile_home"
cat > "$wt_sfile_dir/rel-export.json" <<'EOF'
{"sessionId":"wt-exp","messages":[{"id":"w1","type":"user","content":"from worktree"}]}
EOF
WD="$wt_sfile_repo" GEMHOME="$wt_sfile_home" SNAME=gem-wt-sfile BID="9a9a9a9a-1111-4111-8111-111111111111" LAUNCHED=false RESUMING=false PROMPT="" \
  run_prepare '{"extraArgs":["--worktree","wt-imp","--session-file","rel-export.json"]}'
assert_eq "relative --session-file with --worktree resolves inside worktree" \
  "$wt_sfile_dir/rel-export.json" "$(readlink "$gemini_record_import_alias")"
assert_eq "relative --session-file with --worktree counts worktree export messages" "1" \
  "$gemini_record_import_export_count"

# 4c. Symlinked project chats directory is traversed by both transcript scans.
sym_home="$TEST_ROOT/sym-home"
sym_proj="$TEST_ROOT/sym-proj"
sym_target="$TEST_ROOT/sym-chats-storage"
mkdir -p "$sym_proj" "$sym_home/.gemini/tmp/symproj" "$sym_target"
printf '%s\n' "$sym_proj" > "$sym_home/.gemini/tmp/symproj/.project_root"
ln -s "$sym_target" "$sym_home/.gemini/tmp/symproj/chats"
sym_id="abababab-1111-4111-8111-111111111111"
sym_alias="$SESSION_STATE_DIR/imports/sym-test.jsonl"
cat > "$sym_target/session-1700000030-abababab.jsonl" <<EOF
{"sessionId":"$sym_id","projectHash":"sym","startTime":"2026-01-01T00:00:30Z"}
{"id":"imp-sym","type":"info","content":"Imported session from $sym_alias"}
{"id":"m1","type":"user","content":"hello from symlinked chats"}
EOF
assert_eq "symlinked chats dir found by gemini_transcript_state" "resumable" \
  "$(gemini_transcript_state "$sym_id" "$sym_home" "$sym_proj")"
assert_eq "symlinked chats dir found by gemini_find_imported_id" "$sym_id" \
  "$(gemini_find_imported_id "$sym_alias" "$sym_home" "$sym_proj")"

# 4d. Non-text (image-only inlineData) user turn is resumable, not empty.
img_id="cdcdcdcd-2222-4222-8222-222222222222"
cat > "$chats/session-1700000031-cdcdcdcd.jsonl" <<EOF
{"sessionId":"$img_id","projectHash":"abc"}
{"id":"m1","type":"user","content":[{"inlineData":{"mimeType":"image/png","data":"iVBORw0KGgo="}}]}
EOF
assert_eq "image-only inlineData user turn is resumable" "resumable" \
  "$(gemini_transcript_state "$img_id" "$HOME" "$proj_a")"

# 4e. If $SESSION_STATE_DIR/imports cannot be created (regular file), gemini_prepare_cmd fails cleanly.
bad_state_dir="$TEST_ROOT/bad-state"
mkdir -p "$bad_state_dir"
: > "$bad_state_dir/imports"
if (
  SESSION_STATE_DIR="$bad_state_dir"
  sname="gem-bad-alias"
  bid="f0f0f0f0-3333-4333-8333-333333333333"
  launched=false; resuming=false; skip=true; prompt=""; ip=""; rotated=false
  wd="$proj_a"; sprofile=""; gemhome="$HOME"
  sjson="{\"extraArgs\":[\"--session-file\",\"$import_path\"]}"
  cmd="/bin/gemini"
  gemini_prepare_cmd 2>/dev/null
); then
  echo "FAIL: expected gemini_prepare_cmd to fail when imports path is a regular file" >&2
  exit 1
fi

# 4f. Worktree restarts: named --worktree AND runtime-generated unnamed --worktree.
wt_repo="$TEST_ROOT/wt-repo"
wt_named="$wt_repo/.gemini/worktrees/feat-a"
wt_auto="$wt_repo/.gemini/worktrees/2026-12-04-auto1"
wt_other="$TEST_ROOT/unrelated-repo"
wt_home="$TEST_ROOT/wt-home"
mkdir -p "$wt_repo" "$wt_named" "$wt_auto" "$wt_other" \
  "$wt_home/.gemini/tmp/wt-named/chats" \
  "$wt_home/.gemini/tmp/wt-auto/chats" \
  "$wt_home/.gemini/tmp/other/chats"
printf '%s\n' "$wt_named" > "$wt_home/.gemini/tmp/wt-named/.project_root"
printf '%s\n' "$wt_auto" > "$wt_home/.gemini/tmp/wt-auto/.project_root"
printf '%s\n' "$wt_other" > "$wt_home/.gemini/tmp/other/.project_root"

wt_named_id="12121212-4444-4444-8444-444444444444"
cat > "$wt_home/.gemini/tmp/wt-named/chats/session-1700000040-12121212.jsonl" <<EOF
{"sessionId":"$wt_named_id","projectHash":"wtn"}
{"id":"m1","type":"user","content":"named worktree turn"}
EOF
WD="$wt_repo" GEMHOME="$wt_home" SNAME=gem-wt-named BID="$wt_named_id" LAUNCHED=true RESUMING=true PROMPT="" \
  run_prepare '{"extraArgs":["--worktree","feat-a","-m","gemini-2.5-pro"]}'
assert_eq "named worktree restart sets pane wd to existing worktree" "$wt_named" "$gemini_pane_wd"
assert_argv "named worktree restart resumes saved id and strips --worktree" \
  /bin/gemini --approval-mode yolo --skip-trust --resume "$wt_named_id" -m gemini-2.5-pro

# Unnamed --worktree: unrelated repo has same ID (must NOT match), auto worktree holds real transcript!
wt_auto_id="34343434-5555-4555-8555-555555555555"
cat > "$wt_home/.gemini/tmp/other/chats/session-1700000041-34343434.jsonl" <<EOF
{"sessionId":"$wt_auto_id","projectHash":"oth"}
{"id":"m1","type":"user","content":"unrelated project turn"}
EOF
cat > "$wt_home/.gemini/tmp/wt-auto/chats/session-1700000042-34343434.jsonl" <<EOF
{"sessionId":"$wt_auto_id","projectHash":"wta"}
{"id":"m1","type":"user","content":"auto worktree turn"}
EOF
WD="$wt_repo" GEMHOME="$wt_home" SNAME=gem-wt-auto BID="$wt_auto_id" LAUNCHED=true RESUMING=true PROMPT="" \
  run_prepare '{"extraArgs":["--worktree","-m","gemini-2.5-pro"]}'
assert_eq "unnamed worktree restart discovers runtime worktree path" "$wt_auto" "$gemini_record_worktree_path"
assert_eq "unnamed worktree restart sets pane wd to discovered worktree" "$wt_auto" "$gemini_pane_wd"
assert_argv "unnamed worktree restart resumes saved id and strips --worktree" \
  /bin/gemini --approval-mode yolo --skip-trust --resume "$wt_auto_id" -m gemini-2.5-pro

# First launch with bare --worktree assigns a unique per-session name and records geminiWorktreePath.
wt_first_id="56565656-6666-4666-8666-666666666666"
WD="$wt_repo" GEMHOME="$wt_home" SNAME=gem-wt-new BID="$wt_first_id" LAUNCHED=false RESUMING=false PROMPT="" \
  run_prepare '{"extraArgs":["--worktree","-m","gemini-2.5-pro"]}'
assert_eq "bare --worktree first launch records deterministic worktree path" \
  "$wt_repo/.gemini/worktrees/agent-box-gem-wt-new-56565656" "$gemini_record_worktree_path"
assert_eq "external gemhome does not defer global guide seeding" "false" "$gemini_defer_global_guide"
assert_argv "bare --worktree first launch rewrites to per-session name" \
  /bin/gemini --approval-mode yolo --skip-trust --session-id "$wt_first_id" \
  "--worktree=agent-box-gem-wt-new-56565656" -m gemini-2.5-pro

# Retry after failed bare --worktree creation (recorded path does not exist yet): reuses recorded generated name!
record_gemini_worktree_path gem-wt-new "$gemini_record_worktree_path"
WD="$wt_repo" GEMHOME="$wt_home" SNAME=gem-wt-new BID="$wt_first_id" LAUNCHED=true RESUMING=true PROMPT="" \
  run_prepare '{"extraArgs":["--worktree","-m","gemini-2.5-pro"]}'
assert_eq "failed bare --worktree retry leaves pane wd empty" "" "$gemini_pane_wd"
assert_argv "failed bare --worktree retry reapplies recorded generated name" \
  /bin/gemini --approval-mode yolo --skip-trust --session-id "$wt_first_id" \
  "--worktree=agent-box-gem-wt-new-56565656" -m gemini-2.5-pro

# Symlinked checkout under .gemini/worktrees deduplicates by resolved path (does not block recovery!).
wt_sym_repo="$TEST_ROOT/wt-sym-repo"
wt_sym_real="$wt_sym_repo/.gemini/worktrees/real-wt"
wt_sym_home="$TEST_ROOT/wt-sym-home"
mkdir -p "$wt_sym_real" "$wt_sym_home/.gemini/tmp/symwt/chats"
ln -s "$wt_sym_real" "$wt_sym_repo/.gemini/worktrees/alias-wt"
printf '%s\n' "$wt_sym_real" > "$wt_sym_home/.gemini/tmp/symwt/.project_root"
wt_sym_id="67676767-6666-4666-8666-666666666666"
cat > "$wt_sym_home/.gemini/tmp/symwt/chats/session-1700000045-67676767.jsonl" <<EOF
{"sessionId":"$wt_sym_id","projectHash":"wts"}
{"id":"m1","type":"user","content":"symlinked worktree turn"}
EOF
assert_eq "symlinked checkout under .gemini/worktrees deduplicates to single match" "$wt_sym_real" \
  "$(gemini_find_worktree_wd "$wt_sym_home" "$wt_sym_repo" id "$wt_sym_id")"

# Ambiguous unrecorded legacy unnamed --worktree (two worktrees share same explicit --session-id): must NOT pick one!
wt_auto2="$wt_repo/.gemini/worktrees/2026-12-04-auto2"
mkdir -p "$wt_auto2" "$wt_home/.gemini/tmp/wt-auto2/chats"
printf '%s\n' "$wt_auto2" > "$wt_home/.gemini/tmp/wt-auto2/.project_root"
cat > "$wt_home/.gemini/tmp/wt-auto2/chats/session-1700000043-34343434.jsonl" <<EOF
{"sessionId":"$wt_auto_id","projectHash":"wta2"}
{"id":"m1","type":"user","content":"second worktree with duplicate id"}
EOF
assert_eq "ambiguous unrecorded unnamed worktree refuses to guess" "" \
  "$(gemini_find_worktree_wd "$wt_home" "$wt_repo" id "$wt_auto_id")"

# Relative GEMINI_CLI_HOME inside an UNCREATED worktree defers global guide seeding so git worktree add succeeds,
# then seeds the guide on the reconcile tick once checkout (<wt>/.git) completes while the first session runs!
AGENT_BOX_ENVSTORE_BIN="$fake_envstore_home" SPROFILE=p-rel-wt \
  WD="$wt_repo" GEMHOME="" SNAME=gem-wt-uncreated BID="89898989-7777-4777-8777-777777777777" LAUNCHED=false RESUMING=false PROMPT="" \
  run_prepare '{"extraArgs":["--worktree","review-new"]}'
assert_eq "uncreated worktree with internal relative GEMINI_CLI_HOME defers global guide" "true" "$gemini_defer_global_guide"
assert_eq "deferred worktree path recorded for post-checkout seeding" \
  "$wt_repo/.gemini/worktrees/review-new" "$gemini_defer_worktree_path"
pg_guide_src="$TEST_ROOT/canonical-guide.md"
printf '# Guide\n' > "$pg_guide_src"
pg_reg="$TEST_ROOT/pg-sessions.json"
cat > "$pg_reg" <<'EOF'
{"version":1,"sessions":{"gem-wt-uncreated":{"boxSessionId":"89898989-7777-4777-8777-777777777777"}}}
EOF
record_gemini_pending_guide gem-wt-uncreated "$gemini_defer_worktree_path" "$gemhome"
record_gemini_pending_guide delisted-wt "$wt_repo/.gemini/worktrees/delisted" "$wt_repo/.gemini/worktrees/delisted/gem-state"
# Tick 1 (before checkout): must NOT create the worktree directory, and cleans up delisted session marker.
REGISTRY_FILE="$pg_reg" AGENT_BOX_GUIDE_TARGET="$pg_guide_src" seed_pending_gemini_guides
[ ! -e "$gemini_defer_worktree_path" ] \
  || { echo "FAIL: seed_pending_gemini_guides created worktree dir before checkout" >&2; exit 1; }
[ ! -e "$SESSION_STATE_DIR/pending-guides/delisted-wt.json" ] \
  || { echo "FAIL: seed_pending_gemini_guides kept pending marker for delisted session" >&2; exit 1; }
# Tick 2 (after git worktree add writes <wt>/.git): seeds global GEMINI.md and removes pending-guides dir!
mkdir -p "$gemini_defer_worktree_path"
printf 'gitdir: %s/.git/worktrees/review-new\n' "$wt_repo" > "$gemini_defer_worktree_path/.git"
REGISTRY_FILE="$pg_reg" AGENT_BOX_GUIDE_TARGET="$pg_guide_src" seed_pending_gemini_guides
assert_eq "post-checkout reconcile tick seeds global GEMINI.md symlink" "$pg_guide_src" \
  "$(readlink "$gemhome/.gemini/GEMINI.md")"
[ ! -d "$SESSION_STATE_DIR/pending-guides" ] \
  || { echo "FAIL: pending-guides dir not cleaned up after last guide seeded" >&2; exit 1; }

# Relative GEMINI_CLI_HOME with --worktree resolves from the worktree directory (not base checkout) once created!
wt_rel="$wt_repo/.gemini/worktrees/feat-rel"
mkdir -p "$wt_rel/gem-state/.gemini/tmp/wt-rel/chats"
printf '%s\n' "$wt_rel" > "$wt_rel/gem-state/.gemini/tmp/wt-rel/.project_root"
wt_rel_id="78787878-7777-4777-8777-777777777777"
cat > "$wt_rel/gem-state/.gemini/tmp/wt-rel/chats/session-1700000044-78787878.jsonl" <<EOF
{"sessionId":"$wt_rel_id","projectHash":"wtr"}
{"id":"m1","type":"user","content":"relative home inside worktree"}
EOF
AGENT_BOX_ENVSTORE_BIN="$fake_envstore_home" SPROFILE=p-rel-wt \
  WD="$wt_repo" GEMHOME="" SNAME=gem-wt-rel BID="$wt_rel_id" LAUNCHED=true RESUMING=true PROMPT="" \
  run_prepare '{"extraArgs":["--worktree","feat-rel"]}'
assert_eq "relative GEMINI_CLI_HOME resolves from worktree dir" "$wt_rel/gem-state" "$gemhome"
assert_eq "existing worktree allows global guide seeding" "false" "$gemini_defer_global_guide"
assert_argv "relative GEMINI_CLI_HOME worktree restart finds transcript and resumes" \
  /bin/gemini --approval-mode yolo --skip-trust --resume "$wt_rel_id"

# 4g. Orphan sweep removes abandoned import aliases while preserving listed sessions' aliases,
# and skips sidecar reads when imports/ has no symlinks.
sweep_dir="$TEST_ROOT/sweep-state"
mkdir -p "$sweep_dir/imports"
REGISTRY_FILE="$TEST_ROOT/sweep-sessions.json"
cat > "$REGISTRY_FILE" <<'EOF'
{"version":1,"sessions":{"keep-sess":{"boxSessionId":"11111111-1111-4111-8111-111111111111"}}}
EOF
printf '{"geminiImportAlias":"%s/imports/keep-sess-11111111-1111-4111-8111-111111111111.json"}\n' "$sweep_dir" \
  > "$sweep_dir/keep-sess.json"
printf '{"geminiImportAlias":"%s/imports/gone-sess-99999999-9999-4999-8999-999999999999.json"}\n' "$sweep_dir" \
  > "$sweep_dir/gone-sess.json"
ln -s "$import_path" "$sweep_dir/imports/keep-sess-11111111-1111-4111-8111-111111111111.json"
ln -s "$import_path" "$sweep_dir/imports/gone-sess-99999999-9999-4999-8999-999999999999.json"
SESSION_STATE_DIR="$sweep_dir" sweep_session_state
[ -L "$sweep_dir/imports/keep-sess-11111111-1111-4111-8111-111111111111.json" ] \
  || { echo "FAIL: sweep deleted alias for listed session" >&2; exit 1; }
[ ! -L "$sweep_dir/imports/gone-sess-99999999-9999-4999-8999-999999999999.json" ] \
  || { echo "FAIL: sweep left orphan alias for delisted session" >&2; exit 1; }

# Verify empty imports/ skips sidecar jq calls completely:
rm -f "$sweep_dir/imports"/*
jq_count_file="$TEST_ROOT/jq-count"
: > "$jq_count_file"
counting_jq="$TEST_ROOT/counting-jq.sh"
cat > "$counting_jq" <<EOF
#!${BASH}
echo x >> "$jq_count_file"
exec "$JQ" "\$@"
EOF
chmod +x "$counting_jq"
JQ="$counting_jq" SESSION_STATE_DIR="$sweep_dir" sweep_session_state
assert_eq "empty imports/ runs only 1 jq (registry keys) and 0 sidecar jq calls" "1" \
  "$(wc -l < "$jq_count_file" | tr -d ' ')"

# 4h. record_gemini_kickoff_id recovers from zero-byte and whitespace-only
# regular sidecar files (while still refusing symlinks).
empty_sidecar_dir="$TEST_ROOT/empty-sidecar-state"
mkdir -p "$empty_sidecar_dir"
: > "$empty_sidecar_dir/empty-sess.json"
SESSION_STATE_DIR="$empty_sidecar_dir" record_gemini_kickoff_id "empty-sess" "$id_res" \
  || { echo "FAIL: record_gemini_kickoff_id failed on zero-byte sidecar" >&2; exit 1; }
assert_eq "zero-byte sidecar records geminiSessionId" "$id_res" \
  "$($JQ -r '.geminiSessionId // empty' "$empty_sidecar_dir/empty-sess.json")"
assert_eq "zero-byte sidecar records geminiKickoffId" "$id_res" \
  "$($JQ -r '.geminiKickoffId // empty' "$empty_sidecar_dir/empty-sess.json")"

printf '   \n\t\n' > "$empty_sidecar_dir/ws-sess.json"
SESSION_STATE_DIR="$empty_sidecar_dir" record_gemini_kickoff_id "ws-sess" "$id_res" \
  || { echo "FAIL: record_gemini_kickoff_id failed on whitespace-only sidecar" >&2; exit 1; }
assert_eq "whitespace sidecar records geminiSessionId" "$id_res" \
  "$($JQ -r '.geminiSessionId // empty' "$empty_sidecar_dir/ws-sess.json")"
assert_eq "whitespace sidecar records geminiKickoffId" "$id_res" \
  "$($JQ -r '.geminiKickoffId // empty' "$empty_sidecar_dir/ws-sess.json")"

# --- 5. Wiring checks in supervisor.sh --------------------------------------
grep -qF 'ln -s "$AGENT_BOX_GUIDE_TARGET" "$gemhome/.gemini/GEMINI.md"' "$SUPERVISOR"
grep -qF 'gemini_defer_global_guide' "$SUPERVISOR"
grep -qF 'record_gemini_pending_guide "$sname" "$gemini_defer_worktree_path" "$gemhome"' "$SUPERVISOR"
grep -qF 'seed_pending_gemini_guides' "$SUPERVISOR"
grep -qF 'gemini_stmp_ok' "$SUPERVISOR"
grep -qF 'record_gemini_session "$sname" "$gemini_record_id"' "$SUPERVISOR"
grep -qF 'record_gemini_import_alias "$sname" "$gemini_record_import_alias"' "$SUPERVISOR"
grep -qF 'record_gemini_import_export_count "$sname" "$gemini_record_import_export_count"' "$SUPERVISOR"
grep -qF 'record_gemini_kickoff_id "$sname" "$gemini_record_kickoff_id"' "$SUPERVISOR"
grep -qF 'clear_gemini_kickoff_id "$sname"' "$SUPERVISOR"
grep -qF 'record_gemini_worktree_path "$sname" "$gemini_record_worktree_path"' "$SUPERVISOR"
grep -qF 'mark_started "$sname" "$bid" keep_prompt' "$SUPERVISOR"
grep -qF 'disappeared before launch; aborting spawn' "$SUPERVISOR"

echo "gemini supervisor: OK"
