#!/usr/bin/env bash
# Wiring checks for the agy (Antigravity CLI) harness in supervisor.sh and
# agents.sh. agy replaced Gemini CLI for individual Google accounts.
set -euo pipefail

SUPERVISOR="${1:?usage: test-agy-supervisor.sh PATH/TO/supervisor.sh [PATH/TO/agents.sh]}"
AGENTS_LIB="${2:-$(dirname "$SUPERVISOR")/lib/agents.sh}"

grep -qF '    agy)' "$SUPERVISOR"
grep -qF -- 'cmd="$cmd --dangerously-skip-permissions"' "$SUPERVISOR"
grep -qF 'ln -s "$AGENT_BOX_GUIDE_TARGET" "$HOME/.gemini/GEMINI.md"' "$SUPERVISOR"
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

echo "agy supervisor: OK"
