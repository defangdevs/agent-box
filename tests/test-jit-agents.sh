#!/usr/bin/env bash
# Unit tests for modules/src/lib/agents.sh — harness resolution and the
# lazy (JIT) install (issue #416).
#
# This is where the lazy-harness model is actually pinned. The VM tests
# cannot cover it: a real install reaches the network, and a check that
# depends on channels.nixos.org being up is a check that goes red for
# someone else's outage. So `nix` and `flock` are shimmed and every branch
# is driven from the filesystem.
#
# What must not regress:
#   - the AGENT_BOX_AGENT_BINS table still WINS, so an eagerly installed
#     harness keeps its pinned store path and a conventional box is
#     unchanged;
#   - a name off the session registry can never become an arbitrary path;
#   - a failing install is rate-limited, because the supervisor respawns a
#     session that cannot start every couple of seconds.
set -u

LIB=${1:?usage: test-jit-agents.sh PATH/TO/lib/agents.sh}
[ -f "$LIB" ] || { echo "no such lib: $LIB" >&2; exit 2; }
LIB=$(cd "$(dirname "$LIB")" && pwd)/$(basename "$LIB")

# The sources carry @@include markers the assembler resolves; expand them the
# same way so the test sees the finished file. Markers sit alone on a line
# and name a path relative to the file that carries them.
resolve_includes() { # resolve_includes FILE SRCDIR
  while IFS= read -r _l || [ -n "$_l" ]; do
    case "$_l" in
      @@include:*@@) _p=${_l#@@include:}; cat "$2/${_p%@@}" ;;
      *) printf '%s\n' "$_l" ;;
    esac
  done < "$1"
}
_src=$(dirname "$LIB")

BASH_BIN=$(command -v bash)
[ -n "$BASH_BIN" ] || { echo "no bash on PATH" >&2; exit 2; }

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
resolve_includes "$LIB" "$_src" > "$work/agents.sh"
LIB=$work/agents.sh

fails=0
ok() { printf 'ok   %s\n' "$1"; }
no() { printf 'FAIL %s\n     %s\n' "$1" "${2:-}"; fails=$((fails + 1)); }
is() { # is LABEL EXPECTED ACTUAL
  if [ "$2" = "$3" ]; then ok "$1"; else no "$1" "expected [$2], got [$3]"; fi
}

# A fresh sandbox per case: $HOME is where both the profile and the JIT
# bookkeeping live, so cases must not share one.
setup() {
  HOME=$work/home.$1
  rm -rf "$HOME"; mkdir -p "$HOME/.nix-profile/bin"
  export HOME
  # The bookkeeping paths are derived from $HOME, not from environment
  # knobs (scripts/check_backend_parity.py reads an assigned AGENT_BOX_*
  # name as a host contract), so pointing $HOME at a scratch dir is what
  # isolates a case.
  JIT_DIR="$HOME/.local/state/agent-box/jit"
  export AGENT_BOX_NIXPKGS="https://example.invalid/nixpkgs.tar.xz"
  export AGENT_BOX_NIX_BIN="$work/bin/nix"
  export AGENT_BOX_FLOCK_BIN="$work/bin/flock"
  export AGENT_BOX_ENVSTORE_BIN="$work/bin/agent-box-envstore"
  export AGENT_BOX_AGENT_BINS="shell=/bin/bash"
  export NIX_CALLS="$HOME/nix-calls"
  : > "$NIX_CALLS"
  # shellcheck disable=SC1090
  . "$LIB"
}

mkdir -p "$work/bin"
# `nix-store` shim: --add-root LINK --indirect --realise PATH makes the link
# and records the root; --query --roots PATH lists the roots naming PATH.
cat > "$work/bin/nix-store" <<EOF
#!$BASH_BIN
printf 'nix-store %s\\n' "\$*" >> "\$HOME/store-calls"
case "\$1" in
  (--add-root)
    ln -sfn "\$5" "\$2" || exit 1
    printf '%s %s\\n' "\$2" "\$5" >> "\$HOME/roots"
    exit 0 ;;
  (--query)
    [ -r "\$HOME/roots" ] || exit 0
    while read -r _l _p; do
      [ "\$_p" = "\$3" ] && [ -L "\$_l" ] && printf '%s -> %s\\n' "\$_l" "\$_p"
    done < "\$HOME/roots"
    exit 0 ;;
esac
exit 1
EOF
chmod +x "$work/bin/nix-store"
cat > "$work/bin/nix-env" <<EOF
#!$BASH_BIN
printf '%s\\n' "\$*" >> "\$HOME/env-calls"
exit 0
EOF
chmod +x "$work/bin/nix-env"
# `nix` shim: records its argv, and installs a fake binary unless the case
# asked it to fail (NIX_FAIL).
cat > "$work/bin/nix" <<EOF
#!$BASH_BIN
printf '%s\n' "\$*" >> "\$NIX_CALLS"
[ -n "\${NIX_FAIL:-}" ] && exit 1
# The attribute a harness installs from, mapped back to the binary name it
# would land as.
_bin() {
  case "\$1" in
    (claude-code) printf claude ;;
    (codex) printf codex ;;
    (*) return 1 ;;
  esac
}
_attr() {
  case "\$1" in
    (claude) printf claude-code ;;
    (*) printf '%s' "\$1" ;;
  esac
}
# The binary lives in a fake store path and the profile links to it, as in
# a real profile, so the "is the pinned build the one that runs" check has
# something true to read.
_make() {
  mkdir -p "\$HOME/outs/\$(_attr "\$1")/bin"
  printf '#!$BASH_BIN\n' > "\$HOME/outs/\$(_attr "\$1")/bin/\$1"
  chmod +x "\$HOME/outs/\$(_attr "\$1")/bin/\$1"
  ln -sf "\$HOME/outs/\$(_attr "\$1")/bin/\$1" "\$HOME/.nix-profile/bin/\$1"
}
# The upgrade path drives three verbs beyond \`profile add\`, and each has to
# move the fake binary the way the real one moves the real one - a remove
# that left it in place would let a broken ordering pass. Dispatched BEFORE
# the attribute mapping below, because \`profile rollback\` takes no
# attribute at all and would fail that mapping.
case "\$1 \${2:-}" in
  ("build "*)
    # --print-out-paths: the path the pinned build would have.
    attr=\${@: -1}; attr=\${attr##*#}
    printf '%s\n' "\$HOME/outs/\$attr"
    exit 0 ;;
  ("profile list")
    # A case may write \$HOME/profile.json; the default is an empty profile.
    if [ -r "\$HOME/profile.json" ]; then cat "\$HOME/profile.json"
    else printf '{"elements":{}}\n'; fi
    exit 0 ;;
  ("profile remove")
    _n=\$(_bin "\$3") || exit 1
    rm -f "\$HOME/.nix-profile/bin/\$_n"
    # What a rollback would put back: nix restores the previous
    # GENERATION, so the shim remembers the element this one dropped.
    printf '%s' "\$_n" > "\$HOME/last-removed"
    exit 0 ;;
  ("profile rollback")
    _n=\$(cat "\$HOME/last-removed" 2>/dev/null) || exit 1
    [ -n "\$_n" ] || exit 1
    _make "\$_n"
    exit \${NIX_ROLLBACK_RC:-0} ;;
esac
# "\$AGENT_BOX_NIXPKGS#attr" is the last argument; map it back to a binary.
attr=\${@: -1}; attr=\${attr##*#}
_n=\$(_bin "\$attr") || exit 1
# NIX_ADD_FAIL is a SUBSTRING of the ref whose add must fail, not a flag:
# the restore branch adds at a different ref than the one that failed, and
# a test that failed both could not tell the two apart.
if [ -n "\${NIX_ADD_FAIL:-}" ]; then
  case "\${@: -1}" in (*"\$NIX_ADD_FAIL"*) exit 1 ;; esac
fi
_make "\$_n"
exit 0
EOF
chmod +x "$work/bin/nix"
# flock shim: these tests are single-threaded, so taking the lock always
# succeeds. It records its argv, because the one property that matters
# here IS in the arguments — see the bounded-wait case below.
cat > "$work/bin/flock" <<EOF
#!$BASH_BIN
printf '%s\n' "\$*" >> "\$HOME/flock-calls"
exit 0
EOF
chmod +x "$work/bin/flock"

# agent-box-envstore shim: `get KEY [--profile NAME]` only, against plain
# KEY=VALUE lines under \$HOME/.config/agent-box — no quoting support,
# these tests never write a value that needs it. Matches the real CLI's
# "get on a miss exits 1 with nothing on stdout" contract, which
# resolve_codex_home relies on to fall through its precedence.
cat > "$work/bin/agent-box-envstore" <<EOF
#!$BASH_BIN
cfg="\$HOME/.config/agent-box"
[ "\${1:-}" = get ] || { echo "unsupported verb: \${1:-}" >&2; exit 2; }
key=\$2
file="\$cfg/env"
[ "\${3:-}" = --profile ] && file="\$cfg/profiles/\${4:?}.env"
[ -f "\$file" ] || exit 1
v=\$(sed -n "s/^\$key=//p" "\$file" | tail -n1)
[ -n "\$v" ] || exit 1
printf '%s' "\$v"
EOF
chmod +x "$work/bin/agent-box-envstore"

# --- attribute mapping --------------------------------------------------
setup attr
is "agent_attr maps claude to the claude-code attribute" \
   "claude-code" "$(agent_attr claude)"
is "agent_attr maps codex to itself" "codex" "$(agent_attr codex)"
is "agent_attr maps agy to the antigravity-cli attribute" \
   "antigravity-cli" "$(agent_attr agy)"
if agent_attr shell >/dev/null 2>&1; then
  no "agent_attr refuses 'shell'" "it returned success"
else
  ok "agent_attr refuses 'shell'"
fi

# --- the table wins -----------------------------------------------------
setup table
mkdir -p "$HOME/eager/bin"
printf '#!%s\n' "$BASH_BIN" > "$HOME/eager/bin/claude"
chmod +x "$HOME/eager/bin/claude"
export AGENT_BOX_AGENT_BINS="claude=$HOME/eager/bin/claude shell=$BASH_BIN"
printf '#!%s\n' "$BASH_BIN" > "$HOME/.nix-profile/bin/claude"
chmod +x "$HOME/.nix-profile/bin/claude"
is "an eagerly installed harness keeps its pinned store path" \
   "$HOME/eager/bin/claude" "$(agent_bin claude)"
is "shell still resolves from the table" "$BASH_BIN" "$(agent_bin shell)"

# "shell" is the login shell: it has no profile alternative to fall
# through to, so it must resolve from the table even when the path is
# gone — failing at exec, with the path in the message, beats vanishing
# into "agent is not installed".
setup shell_missing
export AGENT_BOX_AGENT_BINS="shell=$HOME/gone/bash"
is "shell resolves from the table even when the path is missing" \
   "$HOME/gone/bash" "$(agent_bin shell)"

# The native backend names "<profile>/bin/<agent>" whether or not the
# profile was built with that agent, so a table entry that is not there
# must fall through to the profile instead of shadowing it with a path
# that execs into nothing.
setup stale_table
export AGENT_BOX_AGENT_BINS="claude=$HOME/gone/bin/claude shell=$BASH_BIN"
printf '#!%s\n' "$BASH_BIN" > "$HOME/.nix-profile/bin/claude"
chmod +x "$HOME/.nix-profile/bin/claude"
is "a table entry naming a missing binary falls through to the profile" \
   "$(readlink -f "$HOME/.nix-profile/bin/claude")" "$(agent_bin claude)"

# --- profile fallback ---------------------------------------------------
setup fallback
if agent_bin claude >/dev/null 2>&1; then
  no "an uninstalled harness does not resolve" "agent_bin succeeded"
else
  ok "an uninstalled harness does not resolve"
fi
printf '#!%s\n' "$BASH_BIN" > "$HOME/.nix-profile/bin/claude"
chmod +x "$HOME/.nix-profile/bin/claude"
is "a JIT-installed harness resolves from the user profile" \
   "$(readlink -f "$HOME/.nix-profile/bin/claude")" "$(agent_bin claude)"

# Issue #938: the profile element is removed and re-added during an
# upgrade. The path agent_bin returned must survive that flip.
setup upgrade_race
mkdir -p "$HOME/store1"
printf '#!%s\n' "$BASH_BIN" > "$HOME/store1/claude"; chmod +x "$HOME/store1/claude"
ln -s "$HOME/store1/claude" "$HOME/.nix-profile/bin/claude"
raced="$(agent_bin claude)"
rm -f "$HOME/.nix-profile/bin/claude"
is "a resolved harness path is not the mutable profile symlink" \
   "$HOME/store1/claude" "$raced"
if [ -x "$raced" ]; then ok "the resolved path still execs after the profile flip"
else no "the resolved path still execs after the profile flip" "$raced is gone"; fi

ln -s "$HOME/store1/claude" "$HOME/.nix-profile/bin/claude"
is "a long-lived consumer can ask for the stable profile path" \
   "$HOME/.nix-profile/bin/claude" "$(agent_bin claude stable)"

# --- a registry name can never become a path ----------------------------
setup hostile
mkdir -p "$HOME/evil"
printf '#!%s\n' "$BASH_BIN" > "$HOME/evil/x"; chmod +x "$HOME/evil/x"
for bad in "../evil/x" "/bin/sh" "claude; id" "" "opencode"; do
  if agent_bin "$bad" >/dev/null 2>&1; then
    no "agent_bin refuses [$bad]" "it resolved"
  else
    ok "agent_bin refuses [$bad]"
  fi
done

# --- a successful install ----------------------------------------------
setup install
if agent_install claude >/dev/null 2>&1; then ok "agent_install claude succeeds"
else no "agent_install claude succeeds" "it returned failure"; fi
is "the installed harness now resolves" \
   "$(readlink -f "$HOME/.nix-profile/bin/claude")" "$(agent_bin claude)"
call=$(cat "$NIX_CALLS")
case "$call" in
  *"profile add"*) ok "it ran 'nix profile add'" ;;
  *) no "it ran 'nix profile add'" "argv was [$call]" ;;
esac
case "$call" in
  *--impure*) ok "the install is --impure (unfree claude-code needs it)" ;;
  *) no "the install is --impure" "argv was [$call]" ;;
esac
case "$call" in
  *"https://example.invalid/nixpkgs.tar.xz#claude-code"*)
    ok "it installs from the box's pinned nixpkgs, not the flake registry" ;;
  *) no "it installs from the box's pinned nixpkgs" "argv was [$call]" ;;
esac

# --- the standalone mirror points at the binary it is handed -----------
# The mirror is seeded at SESSION START now, not at install time (issue
# #572): start_session hands it the binary it is about to launch, so the
# argument is the contract these cases pin. Driving it through
# agent_install instead — as this case used to — would only prove the JIT
# path, which is the one path that was never broken.
setup codexmirror
export AGENT_BOX_AGENT_BINS="shell=/bin/bash"
printf '#!%s\n' "$BASH_BIN" > "$HOME/.nix-profile/bin/codex"
chmod +x "$HOME/.nix-profile/bin/codex"
mirror_codex_standalone "$HOME/.nix-profile/bin/codex"
if [ -x "$HOME/.codex/packages/standalone/current/codex" ]; then
  ok "the standalone layout RC pairing needs is created"
else
  no "the standalone layout RC pairing needs is created" \
     "no symlink at ~/.codex/packages/standalone/current/codex"
fi
is "current/codex resolves to the binary it was handed" \
   "$(readlink -f "$HOME/.nix-profile/bin/codex")" \
   "$(readlink -f "$HOME/.codex/packages/standalone/current/codex")"

# issue #788: a current daemon on a fresh box reads app-server-daemon/, not
# standalone/, and needs current/bin/codex to be a file.
is "the app-server-daemon layout resolves to the binary it was handed" \
   "$(readlink -f "$HOME/.nix-profile/bin/codex")" \
   "$(readlink -f "$HOME/.codex/packages/app-server-daemon/current/bin/codex")"
if [ -f "$HOME/.codex/packages/app-server-daemon/current/bin/codex" ]; then
  ok "app-server-daemon/current/bin/codex passes is_file()"
else
  no "app-server-daemon/current/bin/codex passes is_file()" "not a file"
fi

# --- a codex nothing on the box can RESOLVE is still mirrored ----------
# The bug in issue #572: the settings page's Connections card runs its own
# `nix profile add` and the eager table names a path the runtime profile
# was built without, so at the moment the layout was seeded nothing could
# resolve a codex at all. Passing the binary explicitly is what makes the
# mirror independent of resolution — assert that with an AGENT_BOX_AGENT_BINS
# naming a codex that does not exist, which is exactly what a native box
# whose profile ships no harnesses has.
setup codexmirror_unresolvable
export AGENT_BOX_AGENT_BINS="codex=/nonexistent/profile/bin/codex shell=/bin/bash"
printf '#!%s\n' "$BASH_BIN" > "$HOME/card-installed-codex"
chmod +x "$HOME/card-installed-codex"
if agent_bin codex >/dev/null 2>&1; then
  no "the fixture really has an unresolvable codex" "agent_bin resolved one"
fi
mirror_codex_standalone "$HOME/card-installed-codex"
is "an explicitly passed codex is mirrored even when agent_bin resolves none" \
   "$HOME/card-installed-codex" \
   "$(readlink "$HOME/.codex/packages/standalone/agent-box-current/codex")"

# --- a bare call with no codex anywhere is a silent no-op --------------
# start_session only calls this from its codex branch, so the bare form is
# reached by nothing today — but it must not leave a half-built layout
# behind (a `current` symlink pointing at a codex that is not there would
# make `daemon start` fail with a dangling path instead of a clear one).
setup codexmirror_nocodex
export AGENT_BOX_AGENT_BINS="shell=/bin/bash"
if mirror_codex_standalone; then
  ok "a bare call with no codex installed returns success"
else
  no "a bare call with no codex installed returns success" "it returned failure"
fi
# `-e` alone follows the symlink and would call a DANGLING `current`
# absent too; `-L` catches the link itself regardless of its target.
if [ -e "$HOME/.codex/packages/standalone/current" ] ||
   [ -L "$HOME/.codex/packages/standalone/current" ]; then
  no "a bare call with no codex leaves no layout behind" \
     "current exists with no codex to point at"
else
  ok "a bare call with no codex leaves no layout behind"
fi

# --- the standalone mirror survives a pre-existing REAL directory ------
# issue #95: a curl-installed Codex with an unusual manual layout can leave
# `current` as a real directory instead of a symlink. `ln -sfn` cannot
# unlink a non-empty directory, so the naive version of this silently
# created `current/agent-box-current` INSIDE it and left the stale layout
# in place. A fresh VM never has a pre-existing directory there, so this
# case can only be caught here, not by the sessions VM test.
setup codexmirror_realdir
export AGENT_BOX_AGENT_BINS="shell=/bin/bash"
printf '#!%s\n' "$BASH_BIN" > "$HOME/.nix-profile/bin/codex"
chmod +x "$HOME/.nix-profile/bin/codex"
mkdir -p "$HOME/.codex/packages/standalone/current"
: > "$HOME/.codex/packages/standalone/current/stale-marker"
mirror_codex_standalone "$HOME/.nix-profile/bin/codex"
if [ -L "$HOME/.codex/packages/standalone/current" ]; then
  ok "a pre-existing real 'current' directory is replaced with a symlink"
else
  no "a pre-existing real 'current' directory is replaced with a symlink" \
     "current is still a real directory, not a symlink"
fi
if [ -x "$HOME/.codex/packages/standalone/current/codex" ]; then
  ok "the replaced symlink resolves to the mirrored codex binary"
else
  no "the replaced symlink resolves to the mirrored codex binary" \
     "no executable at current/codex"
fi
if [ -e "$HOME/.codex/packages/standalone/current/stale-marker" ]; then
  no "the stale directory's contents are gone, not nested underneath" \
     "stale-marker still resolves through current"
else
  ok "the stale directory's contents are gone, not nested underneath"
fi

# --- the mirror lands under an explicit CODEX_HOME, not $HOME/.codex ----
# issue #572 CodeRabbit follow-up: a session's profile can set CODEX_HOME,
# and only resolve_codex_home (below) sees it from this process — but
# mirror_codex_standalone itself just needs to honour whatever it is
# handed instead of hardcoding $HOME/.codex.
setup codexmirror_explicit_home
export AGENT_BOX_AGENT_BINS="shell=/bin/bash"
printf '#!%s\n' "$BASH_BIN" > "$HOME/.nix-profile/bin/codex"
chmod +x "$HOME/.nix-profile/bin/codex"
mirror_codex_standalone "$HOME/.nix-profile/bin/codex" "$HOME/custom-codex-home"
is "an explicit CODEX_HOME is mirrored into, not \$HOME/.codex" \
   "$HOME/.nix-profile/bin/codex" \
   "$(readlink "$HOME/custom-codex-home/packages/standalone/agent-box-current/codex")"
if [ -e "$HOME/.codex/packages/standalone/current" ]; then
  no "an explicit CODEX_HOME leaves \$HOME/.codex untouched" \
     "\$HOME/.codex/packages/standalone/current exists too"
else
  ok "an explicit CODEX_HOME leaves \$HOME/.codex untouched"
fi

# issue #946: codex looks for codex-code-mode-host beside the path it was
# started from, so every mirrored `codex` link needs its siblings next to it.
setup codexmirror_siblings
mkdir -p "$HOME/store/bin"
printf '#!%s\n' "$BASH_BIN" > "$HOME/store/bin/codex"
: > "$HOME/store/bin/codex-code-mode-host"
chmod +x "$HOME/store/bin/codex"
mirror_codex_standalone "$HOME/store/bin/codex"
is "the standalone mirror links codex-code-mode-host beside codex" \
   "$HOME/store/bin/codex-code-mode-host" \
   "$(readlink "$HOME/.codex/packages/standalone/current/codex-code-mode-host")"
is "the app-server-daemon mirror links codex-code-mode-host beside codex" \
   "$HOME/store/bin/codex-code-mode-host" \
   "$(readlink "$HOME/.codex/packages/app-server-daemon/current/bin/codex-code-mode-host")"

# issue #949: a managed daemon still running an older codex build keeps
# handing its command runner a store path that is gone, so mirroring the
# current codex stops it. Daemons that are not that - the mirrored codex's
# own, another profile's, or a TUI whose prompt merely mentions the flag -
# are left alone.
setup codexmirror_stale_daemon
mkdir -p "$HOME/old" "$HOME/store/bin" "$HOME/w"
cp "$BASH_BIN" "$HOME/old/codex"
cp "$BASH_BIN" "$HOME/gone-codex" && mkdir -p "$HOME/gone" && mv "$HOME/gone-codex" "$HOME/gone/codex"
cp "$BASH_BIN" "$HOME/store/bin/codex"
printf 'sleep 30; :\n' > "$HOME/w/app-server"
printf 'sleep 30; :\n' > "$HOME/w/tui-script"
cd "$HOME/w"
"$HOME/old/codex" app-server --managed-daemon & _stale=$!
"$HOME/gone/codex" app-server --managed-daemon & _deleted=$!
"$HOME/store/bin/codex" app-server --managed-daemon & _cur=$!
CODEX_HOME="$HOME/other-home" "$HOME/old/codex" app-server --managed-daemon & _other=$!
"$HOME/old/codex" tui-script "app-server --managed-daemon" & _tui=$!
cd "$work"
sleep 0.3
rm -f "$HOME/gone/codex"
mirror_codex_standalone "$HOME/store/bin/codex"
sleep 0.3
alive() { kill -0 "$1" 2>/dev/null; }
if alive "$_stale"; then no "mirroring stops a managed daemon running a different codex"
else ok "mirroring stops a managed daemon running a different codex"; fi
if alive "$_deleted"; then no "mirroring stops a daemon whose executable was deleted"
else ok "mirroring stops a daemon whose executable was deleted"; fi
if alive "$_cur"; then ok "mirroring leaves a daemon on the mirrored codex running"
else no "mirroring leaves a daemon on the mirrored codex running"; fi
if alive "$_other"; then ok "mirroring leaves another CODEX_HOME's daemon running"
else no "mirroring leaves another CODEX_HOME's daemon running"; fi
if alive "$_tui"; then ok "mirroring leaves a TUI whose prompt mentions the flag running"
else no "mirroring leaves a TUI whose prompt mentions the flag running"; fi
kill "$_cur" "$_other" "$_tui" 2>/dev/null || true
wait 2>/dev/null || true

# The same pathname, replaced: the old daemon's exe reads "... (deleted)" and
# equals the mirrored path once the suffix is gone, but it is still stale.
setup codexmirror_same_path_swap
mkdir -p "$HOME/swap" "$HOME/w"
cp "$BASH_BIN" "$HOME/swap/codex"
printf 'sleep 30; :\n' > "$HOME/w/app-server"
cd "$HOME/w"
"$HOME/swap/codex" app-server --managed-daemon & _swapped=$!
cd "$work"
# Wait until the original binary is the running image before replacing it.
for _i in $(seq 50); do
  [ "$(readlink "/proc/$_swapped/exe" 2>/dev/null)" = "$HOME/swap/codex" ] && break
  sleep 0.1
done
rm -f "$HOME/swap/codex"
cp "$BASH_BIN" "$HOME/swap/codex"
mirror_codex_standalone "$HOME/swap/codex"
sleep 0.3
if alive "$_swapped"; then no "mirroring stops a daemon whose executable was replaced at the same path"
else ok "mirroring stops a daemon whose executable was replaced at the same path"; fi
kill "$_swapped" 2>/dev/null || true
wait 2>/dev/null || true

# --- resolve_codex_home's precedence -------------------------------------
# The same precedence env-exec.py applies at spawn (box store, then the
# named profile on top), so the supervisor's own guess agrees with what
# the session's own env-exec pass will actually load.
setup resolve_codex_home_default
is "no store, no profile: falls back to \$HOME/.codex" \
   "$HOME/.codex" "$(resolve_codex_home '')"

setup resolve_codex_home_store
mkdir -p "$HOME/.config/agent-box"
printf 'CODEX_HOME=%s/from-store\n' "$HOME" > "$HOME/.config/agent-box/env"
is "the box-wide store's CODEX_HOME wins over the \$HOME/.codex fallback" \
   "$HOME/from-store" "$(resolve_codex_home '')"

setup resolve_codex_home_profile
mkdir -p "$HOME/.config/agent-box"
printf 'CODEX_HOME=%s/from-store\n' "$HOME" > "$HOME/.config/agent-box/env"
mkdir -p "$HOME/.config/agent-box/profiles"
printf 'CODEX_HOME=%s/from-profile\n' "$HOME" > "$HOME/.config/agent-box/profiles/myprofile.env"
is "a named profile's CODEX_HOME wins over the box-wide store's" \
   "$HOME/from-profile" "$(resolve_codex_home myprofile)"

setup resolve_codex_home_profile_unset
mkdir -p "$HOME/.config/agent-box"
printf 'CODEX_HOME=%s/from-store\n' "$HOME" > "$HOME/.config/agent-box/env"
is "a profile with no CODEX_HOME of its own falls through to the store's" \
   "$HOME/from-store" "$(resolve_codex_home noprofile)"

# --- failure is rate-limited -------------------------------------------
setup cooldown
export NIX_FAIL=1
agent_install claude >/dev/null 2>&1 && no "a failing install reports failure" "it returned success"
is "the failure was one nix call" "1" "$(wc -l < "$NIX_CALLS")"
agent_install claude >/dev/null 2>&1
is "a second attempt inside the window does not call nix again" \
   "1" "$(wc -l < "$NIX_CALLS")"
# Wind the marker back past the retry window and it tries once more.
printf '%s\n' "$(( $(date +%s) - 100000 ))" > "$JIT_DIR/claude.failed"
agent_install claude >/dev/null 2>&1
is "an attempt after the window calls nix again" \
   "2" "$(wc -l < "$NIX_CALLS")"
# And a success clears the marker, so the next miss is not pre-poisoned.
# The attempt above FAILED, which re-armed the cooldown — wind it back
# again or this call never reaches nix at all (which is exactly what the
# rate limit is for).
unset NIX_FAIL
printf '%s\n' "$(( $(date +%s) - 100000 ))" > "$JIT_DIR/claude.failed"
agent_install claude >/dev/null 2>&1
if [ -e "$JIT_DIR/claude.failed" ]; then
  no "a successful install clears the cooldown marker" "marker still there"
else
  ok "a successful install clears the cooldown marker"
fi

# --- the install lock is BOUNDED ----------------------------------------
# start_session calls agent_install from the supervisor's reconcile loop,
# so an unbounded wait on a wedged install would stop it starting or
# reaping every OTHER session too.
setup lockwait
agent_install claude >/dev/null 2>&1
case "$(cat "$HOME/flock-calls" 2>/dev/null)" in
  *-w*) ok "the install lock waits with a timeout, never forever" ;;
  *) no "the install lock waits with a timeout, never forever" \
        "flock argv was [$(cat "$HOME/flock-calls" 2>/dev/null)]" ;;
esac

# --- nix is resolved at use, not baked in -------------------------------
# A native box cannot pin a store path (doing so baked the building host's
# nix into a generated file), so an unset AGENT_BOX_NIX_BIN must still find
# nix on PATH.
setup nixfrompath
unset AGENT_BOX_NIX_BIN
PATH=$work/bin:$PATH
export PATH
if agent_install claude >/dev/null 2>&1; then
  ok "with no AGENT_BOX_NIX_BIN the install resolves nix from PATH"
else
  no "with no AGENT_BOX_NIX_BIN the install resolves nix from PATH" \
     "agent_install failed"
fi

# --- no pinned nixpkgs = no install, and no crash -----------------------
setup nopin
unset AGENT_BOX_NIXPKGS
if agent_install claude >/dev/null 2>&1; then
  no "without AGENT_BOX_NIXPKGS the install refuses" "it returned success"
else
  ok "without AGENT_BOX_NIXPKGS the install refuses"
fi

# --- the pin record: what an upgrade is measured against ----------------
#
# The whole of issues #559, #590 and #614 is that the box installed a
# harness and wrote nothing down, so a pin that moved could never reach an
# existing install. These cases pin the bookkeeping that fixes it.
setup pinrecord
agent_install claude >/dev/null 2>&1
is "an install records the pin it came from" \
   "$AGENT_BOX_NIXPKGS" "$(cat "$JIT_DIR/claude.pin" 2>/dev/null)"

# --- an upgrade at the same pin does nothing ----------------------------
setup upgradenoop
agent_install claude >/dev/null 2>&1
: > "$NIX_CALLS"
agent_upgrade claude >/dev/null 2>&1
# One read-only call: whether a DIFFERENT element wins the binary name is
# worth knowing even when the pin matches. Nothing is built or changed.
is "an upgrade at the same pin only reads the profile" \
   "profile list --json" "$(cat "$NIX_CALLS")"

# --- an upgrade to a moved pin: build, remove, add, in that order -------
#
# The ORDER is the assertion, not the fact that three commands ran. The
# closure must be realized while the old element is still installed, so
# the window with no harness is a symlink flip and not a download; and the
# remove must precede the add, because `nix profile add` over an existing
# attrPath appends a SECOND element rather than replacing it.
setup upgrademoved
agent_install claude >/dev/null 2>&1
: > "$NIX_CALLS"
export AGENT_BOX_NIXPKGS="https://example.invalid/moved.tar.xz"
agent_upgrade claude >/dev/null 2>&1
is "an upgrade realizes the new closure first" \
   "build" "$(sed -n 1p "$NIX_CALLS" | cut -d' ' -f1)"
is "an upgrade lists the profile before it removes" \
   "profile list --json" "$(sed -n 2p "$NIX_CALLS")"
is "an upgrade removes before it adds" \
   "profile remove claude-code" "$(sed -n 3p "$NIX_CALLS")"
is "an upgrade then adds at the new pin" \
   "profile add --impure https://example.invalid/moved.tar.xz#claude-code" \
   "$(sed -n 4p "$NIX_CALLS")"
is "an upgrade records the new pin" \
   "https://example.invalid/moved.tar.xz" "$(cat "$JIT_DIR/claude.pin")"
if [ -x "$HOME/.nix-profile/bin/claude" ]; then
  ok "the harness is installed after an upgrade"
else
  no "the harness is installed after an upgrade" "no binary in the profile"
fi

# --- an upgrade of something this user never installed is a clean no-op -
#
# The update service starts this unit for EVERY user, and most users have
# never run every harness. That must be success and silence, not a failed
# unit somebody has to go and read.
setup upgrademissing
if agent_upgrade codex >/dev/null 2>&1; then
  ok "upgrading a harness this user does not have succeeds"
else
  no "upgrading a harness this user does not have succeeds" "it failed"
fi
is "upgrading a harness this user does not have runs no nix" \
   "" "$(cat "$NIX_CALLS")"

# --- a failed add puts the old harness back -----------------------------
#
# The one state this must never leave behind is no harness at all: the
# remove has already happened by then. With a recorded pin it re-adds from
# that pin, precisely.
setup upgraderestore
agent_install claude >/dev/null 2>&1
was=$AGENT_BOX_NIXPKGS
: > "$NIX_CALLS"
export AGENT_BOX_NIXPKGS="https://example.invalid/moved.tar.xz"
export NIX_ADD_FAIL=moved.tar.xz
agent_upgrade claude >/dev/null 2>&1
is "a failed add re-adds from the pin the harness came from" \
   "profile add --impure $was#claude-code" "$(sed -n 5p "$NIX_CALLS")"
is "a failed add leaves the recorded pin at the version installed" \
   "$was" "$(cat "$JIT_DIR/claude.pin")"
unset NIX_ADD_FAIL

# --- with nothing recorded to restore from, roll the profile back -------
#
# Every box that predates this bookkeeping is in exactly this state, and
# it is the population the command exists for - so the fallback matters
# more than the precise path above.
setup upgraderollback
printf '#!%s\n' "$BASH_BIN" > "$HOME/.nix-profile/bin/claude"
chmod +x "$HOME/.nix-profile/bin/claude"
: > "$NIX_CALLS"
export NIX_ADD_FAIL=nixpkgs.tar.xz
agent_upgrade claude >/dev/null 2>&1
is "an unrecorded harness whose add fails is rolled back, not lost" \
   "profile rollback" "$(sed -n 5p "$NIX_CALLS")"
if [ -x "$HOME/.nix-profile/bin/claude" ]; then
  ok "the rollback leaves the harness installed"
else
  no "the rollback leaves the harness installed" "no binary in the profile"
fi
unset NIX_ADD_FAIL

# --- a detached ~/.nix-profile is re-attached (issue #1182) --------------
setup repair
unset XDG_STATE_HOME
unset XDG_STATE_HOME   # the fixture asserts on the scratch $HOME path
rm -rf "$HOME/.nix-profile"
mkdir -p "$HOME/.local/state/nix/profiles"
fakestore=$work/nix/store/abc-profile; mkdir -p "$fakestore"
ln -s "$fakestore" "$HOME/.nix-profile-2-link"
ln -s .nix-profile-2-link "$HOME/.nix-profile"
ln -s /nix/store/old-profile "$HOME/.local/state/nix/profiles/profile-13-link"
repair_nix_profile 2>/dev/null
is "repair: ~/.nix-profile points at the state-dir profile" \
   "$HOME/.local/state/nix/profiles/profile" "$(readlink "$HOME/.nix-profile")"
is "repair: a new generation follows the highest existing one" \
   "profile-14-link" "$(readlink "$HOME/.local/state/nix/profiles/profile")"
is "repair: the generation keeps the old profile's contents" \
   "$fakestore" "$(readlink "$HOME/.local/state/nix/profiles/profile-14-link")"
before=$(readlink "$HOME/.local/state/nix/profiles/profile")
repair_nix_profile 2>/dev/null
is "repair is idempotent" "$before" "$(readlink "$HOME/.local/state/nix/profiles/profile")"
setup repairother
rm -rf "$HOME/.nix-profile"; mkdir -p "$work/elsewhere"
ln -s "$work/elsewhere" "$HOME/.nix-profile"
repair_nix_profile 2>/dev/null
is "repair leaves a custom ~/.nix-profile link alone" \
   "$work/elsewhere" "$(readlink "$HOME/.nix-profile")"

# 09 is decimal, a directory name is skipped, a custom-link name is not ours.
setup repairdec
unset XDG_STATE_HOME
rm -rf "$HOME/.nix-profile"
mkdir -p "$HOME/.local/state/nix/profiles/profile-10-link"
ln -s /nix/store/old "$HOME/.local/state/nix/profiles/profile-09-link"
ln -s "$fakestore" "$HOME/.nix-profile-3-link"
ln -s .nix-profile-3-link "$HOME/.nix-profile"
repair_nix_profile 2>/dev/null
is "repair: 09 is decimal and an occupied directory name is skipped" \
   "profile-11-link" "$(readlink "$HOME/.local/state/nix/profiles/profile")"
setup repaircustom
unset XDG_STATE_HOME
rm -rf "$HOME/.nix-profile"; mkdir -p "$work/elsewhere2"
ln -s "$work/elsewhere2" "$HOME/.nix-profile-custom-link"
ln -s .nix-profile-custom-link "$HOME/.nix-profile"
repair_nix_profile 2>/dev/null
is "repair leaves .nix-profile-custom-link alone" \
   ".nix-profile-custom-link" "$(readlink "$HOME/.nix-profile")"

# --- the repaired generation is a real GC root (issue #1182) --------------
#
# A link made with a bare `ln` is not a root: the detached chain was the
# only thing pinning the profile, so pruning it would let GC take the
# user's tools. The shim records add-root calls; the generation must be one.
setup rooted
unset XDG_STATE_HOME
rm -rf "$HOME/.nix-profile"
mkdir -p "$HOME/.local/state/nix/profiles"
ln -s "$fakestore" "$HOME/.nix-profile-2-link"
ln -s .nix-profile-2-link "$HOME/.nix-profile"
repair_nix_profile 2>/dev/null
is "repair registers the new generation as a GC root" \
   "$HOME/.local/state/nix/profiles/profile-1-link $fakestore" "$(cat "$HOME/roots" 2>/dev/null)"

# A box repaired by the older, bare-ln version has an unrooted generation.
# It is rooted at the next session start, once, and then left alone.
setup unrooted
unset XDG_STATE_HOME
rm -rf "$HOME/.nix-profile"
D=$HOME/.local/state/nix/profiles; mkdir -p "$D"
ln -s "$fakestore" "$D/profile-1-link"; ln -s profile-1-link "$D/profile"
ln -s "$D/profile" "$HOME/.nix-profile"
repair_nix_profile 2>/dev/null
is "an already-repaired profile gets its root" \
   "$D/profile-1-link $fakestore" "$(cat "$HOME/roots" 2>/dev/null)"
repair_nix_profile 2>/dev/null
is "...and only once" "1" "$(wc -l < "$HOME/roots")"

# --- agent_prune ---------------------------------------------------------
setup prune
unset XDG_STATE_HOME
rm -rf "$HOME/.nix-profile"
D=$HOME/.local/state/nix/profiles; mkdir -p "$D"
ln -s "$fakestore" "$HOME/.nix-profile-1-link-1-link"
ln -s .nix-profile-1-link-1-link "$HOME/.nix-profile-1-link"
ln -s "$fakestore" "$HOME/.nix-profile-2-link"
ln -s "$work/elsewhere" "$HOME/.nix-profile-custom-link"
ln -s "$work/elsewhere" "$HOME/.nix-profile-12x-link"
ln -s "$fakestore" "$D/profile-1-link"; ln -s profile-1-link "$D/profile"
ln -s "$D/profile" "$HOME/.nix-profile"
agent_prune >/dev/null 2>&1
is "prune drops the detached chain" "" \
   "$(ls -d "$HOME"/.nix-profile-1-link* "$HOME"/.nix-profile-2-link 2>/dev/null)"
if [ -L "$HOME/.nix-profile-custom-link" ] && [ -L "$HOME/.nix-profile-12x-link" ]; then
  ok "prune leaves links that are not the exact generation shape"
else
  no "prune leaves links that are not the exact generation shape" "removed"
fi
is "prune keeps the newest 3 generations by default" \
   "--profile $D/profile --delete-generations +3" "$(cat "$HOME/env-calls")"
if grep -q "profile-1-link" "$HOME/roots"; then ok "prune roots the active generation before removing the chain"
else no "prune roots the active generation before removing the chain" "no root"; fi

setup prunekeep
unset XDG_STATE_HOME
rm -rf "$HOME/.nix-profile"
D=$HOME/.local/state/nix/profiles; mkdir -p "$D"
ln -s "$fakestore" "$HOME/.nix-profile-1-link"
ln -s "$fakestore" "$D/profile-1-link"; ln -s profile-1-link "$D/profile"
ln -s "$D/profile" "$HOME/.nix-profile"
AGENT_BOX_PROFILE_KEEP=5 agent_prune >/dev/null 2>&1
is "AGENT_BOX_PROFILE_KEEP sets how many generations stay" \
   "--profile $D/profile --delete-generations +5" "$(cat "$HOME/env-calls")"

# The chain is the only root while the profile is detached: leave it.
setup prunedetached
unset XDG_STATE_HOME
rm -rf "$HOME/.nix-profile"
ln -s "$fakestore" "$HOME/.nix-profile-2-link"
ln -s .nix-profile-2-link "$HOME/.nix-profile"
agent_prune >/dev/null 2>&1
if [ -L "$HOME/.nix-profile-2-link" ]; then ok "prune does nothing while ~/.nix-profile is detached"
else no "prune does nothing while ~/.nix-profile is detached" "removed the chain"; fi

# --- duplicate elements of one attribute (issue #1183) -------------------
setup dupes
mkdir -p "$HOME/.nix-profile/bin"
agent_install codex >/dev/null 2>&1
cat > "$HOME/profile.json" <<JSON
{"elements":{
 "codex":{"attrPath":"legacyPackages.x86_64-linux.codex","storePaths":["/nix/store/a-codex"],"priority":5},
 "codex-1":{"attrPath":"legacyPackages.x86_64-linux.codex","storePaths":["/nix/store/b-codex"],"priority":5},
 "codex-profile":{"storePaths":["/nix/store/c-codex-profile"],"priority":0}}}
JSON
: > "$NIX_CALLS"
export AGENT_BOX_NIXPKGS="https://example.invalid/moved.tar.xz"
agent_upgrade codex >/dev/null 2>&1
is "an upgrade removes every element of the attribute" \
   "profile remove codex
profile remove codex-1" "$(grep '^profile remove' "$NIX_CALLS")"

# The pin matching proves what was installed, not what runs.
setup override
agent_install codex >/dev/null 2>&1
mkdir -p "$HOME/wrap/bin"; printf '#!%s\n' "$BASH_BIN" > "$HOME/wrap/bin/codex"; chmod +x "$HOME/wrap/bin/codex"
ln -sf "$HOME/wrap/bin/codex" "$HOME/.nix-profile/bin/codex"
cat > "$HOME/profile.json" <<JSON
{"elements":{
 "codex":{"attrPath":"legacyPackages.x86_64-linux.codex","storePaths":["$HOME/outs/codex"],"priority":5},
 "codex-profile":{"storePaths":["$HOME/wrap"],"priority":0}}}
JSON
msg=$(agent_upgrade codex 2>&1 >/dev/null)
case "$msg" in
  (*WARNING*codex-profile*priority\ 0*) ok "an override that wins the binary name is reported" ;;
  (*) no "an override that wins the binary name is reported" "$msg" ;;
esac

# --- the closed set is named in exactly one place -----------------------
setup names
for n in $(agent_names); do
  if agent_attr "$n" >/dev/null 2>&1; then
    ok "agent_names lists '$n', which agent_attr accepts"
  else
    no "agent_names lists '$n', which agent_attr accepts" "agent_attr refused it"
  fi
done

echo
if [ "$fails" -eq 0 ]; then echo "all assertions passed"; else
  echo "$fails assertion(s) failed"; exit 1
fi
