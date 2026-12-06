#!/usr/bin/env bash
# Minimal wiring checks for Gemini CLI support in supervisor.sh and agents.sh.
set -euo pipefail

SUPERVISOR="${1:?usage: test-gemini-supervisor.sh PATH/TO/supervisor.sh [PATH/TO/agents.sh]}"
AGENTS_LIB="${2:-$(dirname "$SUPERVISOR")/lib/agents.sh}"

grep -qF 'gemini)' "$SUPERVISOR"
grep -qF -- '--approval-mode yolo' "$SUPERVISOR"
grep -qF 'ln -s AGENTS.md "$wd/GEMINI.md"' "$SUPERVISOR"
grep -qF 'ln -s "$AGENT_BOX_GUIDE_TARGET" "$HOME/.gemini/GEMINI.md"' "$SUPERVISOR"

grep -qF "printf '%s\\n' claude codex gemini" "$AGENTS_LIB"
grep -qF "(gemini) printf 'gemini-cli\\n' ;;" "$AGENTS_LIB"

echo "gemini supervisor: OK"
