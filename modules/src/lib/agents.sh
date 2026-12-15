# Harness resolution and lazy installation (issue #416).
#
# Sourced by the supervisor, and unit-tested directly by
# tests/test-jit-agents.sh — which is the reason it is a lib rather than a
# run of straight-line code in supervisor.sh: everything here is decided by
# what is on disk and what the network does, and neither is reachable from a
# VM test that has to stay offline.
#
# From the environment: $HOME and $AGENT_BOX_AGENT_BINS always;
# $AGENT_BOX_NIXPKGS and $AGENT_BOX_FLOCK_BIN for installs.
# $AGENT_BOX_NIX_BIN is optional — see agent_install.

# Where the lazy-harness machinery (issue #416) keeps its bookkeeping: a
# per-harness cooldown marker so a failing install cannot become one network
# call per respawn, and a lock so two sessions starting at once do not both
# pay for the same download. Under ~/.local/state like the session side
# files, so a reboot keeps them and a fresh $HOME starts clean.
#
# Plain locals, NOT AGENT_BOX_* names: neither backend supplies these and
# neither should, but scripts/check_backend_parity.py reads any assigned
# AGENT_BOX_<NAME>= as a host contract one side was missing. Tests point
# them somewhere scratch by setting $HOME, which is the only input they
# have.
_jit_dir="$HOME/.local/state/agent-box/jit"
_jit_lock="$_jit_dir/install.lock"

# Which pin each harness was installed FROM, one file per harness beside
# the markers above. agent_install writes it; agent_upgrade compares it
# with the pin the box carries NOW and re-installs when the two differ.
#
# The box could not answer that question before: it installed into the
# user's profile and recorded nothing, so a pin that moved reached an
# existing box never (issues #559, #590 and #614 are the same report three
# times, and both "bump nixpkgs" PRs that answered them could not have
# worked). Provenance is written down here rather than guessed from the
# profile manifest, because the manifest says only where an element came
# from - on a box whose flake registry resolves to the same URL the box
# pins, a package the USER added by hand is indistinguishable from ours.
_jit_pin_file() { printf '%s' "$_jit_dir/$1.pin"; }

agent_bin() {
  # agent_bin NAME [stable] — resolve an agent (or "shell") to its binary via
  # the unit's AGENT_BOX_AGENT_BINS ("name=/path ..." pairs; store and
  # shell paths never contain whitespace, so word-splitting is safe).
  #
  # A JIT-installed harness (issue #416) is NOT in that table and never
  # can be: the table is built at EVAL time from installAgents, while a
  # lazily installed CLI lands in the user's own profile long after the
  # system closure was fixed. ~/.nix-profile/bin is FIRST on the session
  # PATH, so resolving it here finds exactly the binary a pane would —
  # and, because that directory is already on PATH, an install performed
  # now is visible to a pane that is ALREADY running.
  #
  # The table still wins when it has an entry, so an eagerly installed
  # harness keeps its pinned store path and nothing about a conventional
  # box changes — but only if that path is really there. The native
  # backend builds this table from a fixed layout ("<profile>/bin/claude")
  # rather than from resolved store paths, so an entry can name a harness
  # the runtime profile was built without; returning it would exec into
  # nothing AND shadow the profile copy a JIT install just put down.
  for pair in ${AGENT_BOX_AGENT_BINS:?}; do
    case "$pair" in
      ("$1"=*)
        _ab_path=${pair#*=}
        # Falling through is only ever useful for something a profile
        # could supply instead. "shell" is the login shell and has no
        # second source, so it resolves from the table unconditionally,
        # exactly as it always did — a missing one must fail at exec with
        # the path in the message, not vanish into "not installed".
        if [ -x "$_ab_path" ] || ! agent_attr "$1" >/dev/null 2>&1; then
          printf '%s\n' "$_ab_path"
          return 0
        fi
        break
        ;;
    esac
  done
  # Only ever a harness name we know; never an arbitrary string off the
  # registry turned into a path.
  agent_attr "$1" >/dev/null 2>&1 || return 1
  # Return the immutable store path, not the profile symlink. A harness
  # upgrade is a `nix profile remove` then `add`, so for one generation
  # ~/.nix-profile/bin/NAME does not exist; a launch holding that path
  # between this check and exec would die with exit 127 (issue #938). The
  # store path stays valid, because the old generation roots it. The flip
  # can also land between the -x test and the resolve, so retry that pair
  # once; a harness that is simply not installed still fails at once.
  #
  # A long-lived consumer (the WhatsApp bridge reads the path once and keeps
  # it for its lifetime) passes "stable" instead: it wants the profile path,
  # which follows upgrades, because a store path it holds can be garbage
  # collected after the next one.
  if [ "${2:-}" = stable ]; then
    [ -x "$HOME/.nix-profile/bin/$1" ] || return 1
    printf '%s\n' "$HOME/.nix-profile/bin/$1"
    return 0
  fi
  for _ab_try in 1 2; do
    [ -x "$HOME/.nix-profile/bin/$1" ] || return 1
    _ab_real="$(readlink -f "$HOME/.nix-profile/bin/$1" 2>/dev/null)" || _ab_real=""
    if [ -n "$_ab_real" ] && [ -x "$_ab_real" ]; then
      printf '%s\n' "$_ab_real"
      return 0
    fi
  done
  return 1
}

agent_names() {
  # Every harness this box knows how to install, one per line. The case in
  # agent_attr below is the closed set and this is the same set spelled as
  # a list: agent-box-harness needs to ITERATE it (an `upgrade` with no
  # argument means all of them), and a second hand-written list somewhere
  # else is a list that drifts.
  printf '%s\n' claude codex agy
}

agent_attr() {
  # agent_attr NAME — the nixpkgs attribute a harness installs from.
  # Not derivable from the binary name (claude's is claude-code), and
  # deliberately a closed set: this is the only place a session's
  # registry data is allowed to name something to install.
  case "$1" in
    (claude) printf 'claude-code\n' ;;
    (codex)  printf 'codex\n' ;;
    (agy)    printf 'antigravity-cli\n' ;;
    (*) return 1 ;;
  esac
}

agent_nix_bin() {
  # The nix to install WITH, or failure when this box has none.
  #
  # Hoisted out of agent_install (it had this body inline) because
  # agent_upgrade needs exactly the same answer. The probe order is the
  # point: $AGENT_BOX_NIX_BIN is what the NixOS module pins and what the
  # unit tests shim, then PATH, then the two standard install layouts -
  # multi-user Nix puts nix in the default profile, which is NOT on the
  # session PATH, while single-user puts it in the user profile, which is.
  # A pane's PATH carries neither on this box, which is why a CLI that
  # simply ran `nix` failed with "command not found" (issue #544).
  _anb="${AGENT_BOX_NIX_BIN:-}"
  if [ -z "$_anb" ]; then
    for _anb_cand in \
        "$(command -v nix 2>/dev/null || true)" \
        /nix/var/nix/profiles/default/bin/nix \
        "$HOME/.nix-profile/bin/nix"; do
      if [ -n "$_anb_cand" ] && [ -x "$_anb_cand" ]; then _anb=$_anb_cand; break; fi
    done
  fi
  [ -n "$_anb" ] || return 1
  printf '%s' "$_anb"
}

# True when $1 is exactly the detached shape: [$HOME/].nix-profile-<N>-link
# with a nonempty decimal N (no slash, no ".nix-profile-custom-link").
_rp_detached() {
  _rp_x="${1#"$HOME"/}"
  case "$_rp_x" in
    (.nix-profile-*-link) ;;
    (*) return 1 ;;
  esac
  _rp_x="${_rp_x#.nix-profile-}"; _rp_x="${_rp_x%-link}"
  case "$_rp_x" in (""|*[!0-9]*) return 1 ;; esac
  return 0
}

# nix-store (and nix-env) live next to the nix agent_nix_bin found; the
# tests shim all three in one directory, so no new environment knob is needed.
_rp_nixtool() {
  _rp_nb="$(agent_nix_bin)" || return 1
  _rp_nt="${_rp_nb%/*}/$1"
  [ -x "$_rp_nt" ] || return 1
  printf '%s' "$_rp_nt"
}

# _rp_addroot STOREPATH LINK: make LINK a symlink to STOREPATH AND register
# it as an indirect GC root with the daemon. Fails (changing nothing the
# caller relies on) when there is no nix-store to ask.
_rp_addroot() {
  _rp_ns="$(_rp_nixtool nix-store)" || return 1
  "$_rp_ns" --add-root "$2" --indirect --realise "$1" >/dev/null
}

# _rp_rooted STOREPATH DIR: true when some GC root under DIR/profile-*
# keeps STOREPATH alive. `nix-store --query --roots` prints "ROOT -> PATH".
_rp_rooted() {
  _rp_ns="$(_rp_nixtool nix-store)" || return 1
  "$_rp_ns" --query --roots "$1" 2>/dev/null \
    | while IFS= read -r _rp_l; do
        case "${_rp_l%% -> *}" in ("$2"/profile-*) echo y; break ;; esac
      done | grep -q y
}

# Make sure the ACTIVE generation of the state-dir profile is a GC root.
# Boxes repaired before this check existed hold a profile-N-link made with
# a bare `ln`; until `nix profile` writes another generation it is rooted
# only through the old detached chain. Stamped, so the common case costs
# one file read per session start.
_rp_ensure_root() {
  _re_dir="${XDG_STATE_HOME:-$HOME/.local/state}/nix/profiles"
  [ "$(readlink "$HOME/.nix-profile" 2>/dev/null)" = "$_re_dir/profile" ] || return 0
  _re_gen="$(readlink "$_re_dir/profile" 2>/dev/null)" || return 0
  case "$_re_gen" in (profile-[0-9]*-link) ;; (*) return 0 ;; esac
  _re_cur="$(readlink -f "$_re_dir/profile" 2>/dev/null)" || return 0
  [ -d "$_re_cur" ] || return 0
  _re_stamp="$_jit_dir/profile-rooted"
  _re_seen=""
  [ -r "$_re_stamp" ] && read -r _re_seen < "$_re_stamp"
  [ "$_re_seen" = "$_re_cur" ] && return 0
  if ! _rp_rooted "$_re_cur" "$_re_dir"; then
    _rp_addroot "$_re_cur" "$_re_dir/$_re_gen" || return 1
    echo "session: registered $_re_dir/$_re_gen as a GC root (issue #1182)" >&2
  fi
  mkdir -p "$_jit_dir" && printf '%s\n' "$_re_cur" > "$_re_stamp"
  return 0
}

repair_nix_profile() {
  # Re-attach a detached ~/.nix-profile to the user's state-dir profile
  # (issue #1182).
  #
  # `nix profile add --profile ~/.nix-profile` (the WhatsApp Node install
  # used to pass it) makes Nix treat ~/.nix-profile as the profile BASE
  # NAME: it writes ~/.nix-profile-N-link generations and points
  # ~/.nix-profile at them. Every later plain `nix profile add` then
  # resolves the default profile one hop from ~/.nix-profile and nests
  # again as ~/.nix-profile-1-link-N-link. The state-dir profile is
  # orphaned and each generation pins an old codex/claude-code build.
  #
  # Only the exact detached shape is touched (a relative link named
  # .nix-profile-N-link); any other layout is the user's own and is left
  # alone. The current generation's store profile becomes the next
  # generation of the state-dir profile, so installed packages are kept
  # without re-adding anything. Old ~/.nix-profile-*-link generations are
  # not deleted here. Idempotent: a repaired link no longer matches.
  _rp_link="$HOME/.nix-profile"
  [ -L "$_rp_link" ] || return 0
  _rp_t="$(readlink "$_rp_link")" || return 0
  _rp_detached "$_rp_t" || { _rp_ensure_root || true; return 0; }
  _rp_dir="${XDG_STATE_HOME:-$HOME/.local/state}/nix/profiles"
  mkdir -p "$_rp_dir" "$(dirname "$_jit_lock")" || return 1
  # Same lock as harness installs: a concurrent `nix profile` write must
  # not race the swap. NOT a waiting lock: this is best-effort and runs
  # before every session start, so a busy lock (a long install) must not
  # stall a session whose harness is already there. The next start retries.
  exec 8>>"$_jit_lock"
  if ! "${AGENT_BOX_FLOCK_BIN:?}" -n 8; then
    exec 8>&-
    return 1
  fi
  # Re-check under the lock: another session may have repaired it.
  _rp_t="$(readlink "$_rp_link")" || { exec 8>&-; return 0; }
  _rp_detached "$_rp_t" || { exec 8>&-; return 0; }
  _rp_cur="$(readlink -f "$_rp_link")" || { exec 8>&-; return 1; }
  [ -d "$_rp_cur" ] || { exec 8>&-; return 1; }
  _rp_n=0
  for _rp_g in "$_rp_dir"/profile-*-link; do
    [ -L "$_rp_g" ] || continue
    _rp_i="${_rp_g##*/profile-}"; _rp_i="${_rp_i%-link}"
    case "$_rp_i" in (""|*[!0-9]*) continue ;; esac
    # Base 10 (09 is not octal) and bounded, so $(( )) cannot overflow.
    [ "${#_rp_i}" -le 15 ] || { exec 8>&-; return 1; }
    _rp_i=$((10#$_rp_i))
    [ "$_rp_i" -gt "$_rp_n" ] && _rp_n=$_rp_i
  done
  _rp_n=$((_rp_n + 1))
  # Never reuse an occupied name (a stray directory is not a generation).
  while [ -e "$_rp_dir/profile-$_rp_n-link" ] \
        || [ -L "$_rp_dir/profile-$_rp_n-link" ]; do
    _rp_n=$((_rp_n + 1))
  done
  # `nix-store --add-root --indirect`, not `ln`: a link made by hand is not
  # a GC root, and the detached .nix-profile-*-link chain this repair leaves
  # behind is the ONLY thing that pins the profile until something else
  # writes a generation. Removing that chain (agent_prune) would then let GC
  # collect the user's whole profile. Nix registers the root itself when it
  # writes a generation; this does the same for the one made here.
  if _rp_addroot "$_rp_cur" "$_rp_dir/profile-$_rp_n-link" \
     && ln -s "profile-$_rp_n-link" "$_rp_dir/profile.new.$$" \
     && mv -Tf "$_rp_dir/profile.new.$$" "$_rp_dir/profile" \
     && ln -s "$_rp_dir/profile" "$_rp_link.new.$$" \
     && mv -Tf "$_rp_link.new.$$" "$_rp_link"; then
    exec 8>&-
    echo "session: re-attached ~/.nix-profile to $_rp_dir/profile" \
         "(generation $_rp_n, issue #1182)" >&2
    return 0
  fi
  rm -f "$_rp_dir/profile.new.$$" "$_rp_link.new.$$"
  exec 8>&-
  return 1
}

agent_prune() {
  # agent_prune - drop what a profile no longer needs, so the daily GC can
  # free it (issue #1182). Two things, in this order:
  #
  #   1. The detached ~/.nix-profile-*-link chain a pre-#1185 box left
  #      behind. Each link is a GC root and each pinned an old codex,
  #      claude-code or chromium (~600 MB apiece). Removed only once the
  #      state-dir profile is rooted by Nix itself, because until then this
  #      chain is the only thing keeping the user's current tools alive.
  #   2. Old generations of the state-dir profile, keeping the newest
  #      AGENT_BOX_PROFILE_KEEP (default 3), the current one included.
  #
  # This user's profile only. The box's own runtime profile (the update
  # rollback target) is root's and is not touched here. Nothing is
  # collected here either: the root-owned daily nix-collect-garbage does
  # that once the roots are gone.
  _ap_dir="${XDG_STATE_HOME:-$HOME/.local/state}/nix/profiles"
  if [ "$(readlink "$HOME/.nix-profile" 2>/dev/null)" != "$_ap_dir/profile" ]; then
    echo "prune: ~/.nix-profile is not the state-dir profile; nothing to do" \
         "(a detached one is re-attached at the next session start)" >&2
    return 0
  fi
  _ap_keep="${AGENT_BOX_PROFILE_KEEP:-3}"
  case "$_ap_keep" in (""|*[!0-9]*|0) _ap_keep=3 ;; esac
  mkdir -p "$_jit_dir" "$(dirname "$_jit_lock")"
  exec 8>>"$_jit_lock"
  if ! "${AGENT_BOX_FLOCK_BIN:?}" -w "${AGENT_BOX_JIT_LOCK_WAIT_S:-900}" 8; then
    exec 8>&-
    echo "prune: another session holds the harness lock; try again later" >&2
    return 1
  fi
  _rp_ensure_root || true
  _ap_cur="$(readlink -f "$_ap_dir/profile" 2>/dev/null)" || _ap_cur=""
  if [ -z "$_ap_cur" ] || ! _rp_rooted "$_ap_cur" "$_ap_dir"; then
    exec 8>&-
    echo "prune: the active profile is not a GC root under $_ap_dir," \
         "so the old links are NOT removed" >&2
    return 1
  fi
  _ap_n=0
  for _ap_l in "$HOME"/.nix-profile-*; do
    [ -L "$_ap_l" ] || continue
    # Only the exact shape: .nix-profile(-<digits>-link)+
    _ap_x="${_ap_l##*/}"; _ap_x="${_ap_x#.nix-profile}"
    while :; do
      case "$_ap_x" in
        ("") break ;;
        (-[0-9]*-link*)
          _ap_d="${_ap_x#-}"; _ap_d="${_ap_d%%-*}"
          case "$_ap_d" in (""|*[!0-9]*) _ap_x=bad; break ;; esac
          _ap_x="${_ap_x#-"$_ap_d"-link}" ;;
        (*) _ap_x=bad; break ;;
      esac
    done
    [ -z "$_ap_x" ] || continue
    rm -f "$_ap_l" && _ap_n=$((_ap_n + 1))
  done
  [ "$_ap_n" -eq 0 ] || echo "prune: removed $_ap_n old ~/.nix-profile-*-link" \
    "generation link(s)" >&2
  if _ap_env="$(_rp_nixtool nix-env)"; then
    "$_ap_env" --profile "$_ap_dir/profile" --delete-generations "+$_ap_keep" >&2 \
      || echo "prune: could not delete old generations (profile kept)" >&2
  fi
  exec 8>&-
  return 0
}

agent_install() {
  # agent_install NAME — fetch a harness into the user's own profile
  # (issue #416).
  #
  # Lazy harnesses are what let the box ship without ~1 GB of agent CLI
  # in its closure: nothing is installed until a session actually asks
  # for one. The cost is paid once, at first use, and the result is a
  # normal profile generation — a GC root, rollback-able, and upgraded
  # with `nix profile upgrade` instead of a system rebuild.
  _ai_agent="$1"
  _ai_attr="$(agent_attr "$_ai_agent")" || return 1
  if [ -z "${AGENT_BOX_NIXPKGS:-}" ]; then
    echo "session: '$_ai_agent' is not installed and cannot be fetched" \
         "(no AGENT_BOX_NIXPKGS in this unit)" >&2
    return 1
  fi
  # The NixOS module pins a store path; a native box cannot, because
  # resolving one at apply time would bake that host's nix into a generated
  # file and break on the next upgrade. So resolve here, at use, and cover
  # both install layouts: multi-user Nix puts nix in the default profile,
  # which is NOT on the native session PATH, while single-user puts it in
  # the user profile, which is.
  if ! _ai_nix="$(agent_nix_bin)"; then
    echo "session: '$_ai_agent' is not installed and cannot be fetched" \
         "(no nix on this box)" >&2
    return 1
  fi

  # One attempt per retry window, for the same reason seed_claude_state
  # rate-limits itself: a session that cannot start is respawned every
  # couple of seconds, so an install that fails offline must not become a
  # network call per respawn.
  mkdir -p "$_jit_dir"
  _ai_marker="$_jit_dir/$_ai_agent.failed"
  _ai_now="$(date +%s)"
  _ai_retry="${AGENT_BOX_JIT_RETRY_S:-300}"
  if [ -s "$_ai_marker" ]; then
    read -r _ai_ts _ai_rest < "$_ai_marker" || true
    case "${_ai_ts:-x}" in (""|*[!0-9]*) _ai_ts=0 ;; esac
    if [ $((_ai_now - _ai_ts)) -lt "$_ai_retry" ]; then
      echo "session: '$_ai_agent' install failed $((_ai_now - _ai_ts))s ago," \
           "not retrying for another $((_ai_retry - _ai_now + _ai_ts))s" >&2
      return 1
    fi
  fi

  # Serialize installs across this user's sessions. `nix profile` takes
  # its own profile lock, but two sessions racing here would still both
  # pay the download; worse, the loser's error is indistinguishable from
  # a real failure and would set the cooldown marker above.
  #
  # BOUNDED, not a plain flock: the supervisor's reconcile loop calls this
  # from start_session, so waiting forever on a wedged install would stop
  # it starting or reaping every OTHER session too. Generous enough for a
  # real download over a slow link, and giving up just means this pass
  # skips the session and the next one retries.
  mkdir -p "$(dirname "$_jit_lock")"
  exec 8>>"$_jit_lock"
  if ! "${AGENT_BOX_FLOCK_BIN:?}" -w "${AGENT_BOX_JIT_LOCK_WAIT_S:-900}" 8; then
    exec 8>&-
    echo "session: another session is still fetching a harness; leaving" \
         "'$_ai_agent' for the next pass" >&2
    return 1
  fi
  # The winner of the race installed it while we waited; nothing to do.
  if [ -x "$HOME/.nix-profile/bin/$_ai_agent" ]; then
    exec 8>&-
    return 0
  fi

  echo "session: fetching '$_ai_agent' ($_ai_attr) from the box's pinned" \
       "nixpkgs — first use of this harness, so this can take a few minutes" >&2
  # --impure + NIXPKGS_ALLOW_UNFREE: claude-code is unfree, and a profile
  # install gets none of the module's allowUnfreePredicate (that governs
  # the module's OWN second nixpkgs import, not this user's profile).
  # AGENT_BOX_NIXPKGS is the SAME pinned channel the module resolves the
  # eager harnesses from, so a box that also ships one gets a byte-
  # identical store path here rather than a second copy.
  #
  # BOUNDED, same reason as the flock above: this runs inside the
  # supervisor's reconcile loop, so a wedged fetch (a stalled substituter,
  # a hung download) must not stop every OTHER session from starting.
  # Giving up sets the cooldown marker below and the next pass retries.
  if NIXPKGS_ALLOW_UNFREE=1 timeout "${AGENT_BOX_JIT_INSTALL_TIMEOUT_S:-1800}" \
       "$_ai_nix" profile add --impure \
       "$AGENT_BOX_NIXPKGS#$_ai_attr" >&2; then
    rm -f "$_ai_marker"
    printf '%s\n' "$AGENT_BOX_NIXPKGS" > "$(_jit_pin_file "$_ai_agent")" \
      || true
    exec 8>&-
    # No mirror_codex_standalone call here: start_session mirrors the
    # binary it is about to launch, which on this path is the one just
    # installed, on this same reconcile pass (issue #572).
    return 0
  fi
  # Stamp the marker at WRITE time, not with the pre-attempt $_ai_now: the
  # flock wait and the install itself can together run long past
  # AGENT_BOX_JIT_RETRY_S, and a marker backdated to before the attempt
  # would already read as expired on the very next reconcile pass —
  # defeating the cooldown it exists to enforce.
  printf '%s\n' "$(date +%s)" > "$_ai_marker"
  exec 8>&-
  echo "session: could not fetch '$_ai_agent' — is the box offline?" >&2
  return 1
}

_au_elements() {
  # _au_elements NIX ATTR - the profile elements installed from nixpkgs
  # attribute ATTR, one name per line (empty when none or when `nix profile
  # list --json` or jq is unavailable, so the caller falls back to ATTR).
  command -v jq >/dev/null 2>&1 || return 1
  "$1" profile list --json 2>/dev/null \
    | jq -r --arg a "$2" '.elements // {} | to_entries[]
        | select((.value.attrPath // "") | endswith("." + $a))
        | .key' 2>/dev/null
}

_au_check_selected() {
  # _au_check_selected NIX AGENT [OUTPATHS] - say so when the binary a
  # session will run is not from the pinned build. Reports; never fails the
  # upgrade, because a deliberate override (a user's own wrapper with a
  # lower priority number) is theirs to keep, and failing here would make
  # every update re-run the whole remove/add cycle. OUTPATHS is what this
  # run just built; without it (the already-at-the-pin path) the harness's
  # own elements stand in for it.
  _cs_real="$(readlink -f "$HOME/.nix-profile/bin/$2" 2>/dev/null)" || return 0
  [ -n "$_cs_real" ] || return 0
  command -v jq >/dev/null 2>&1 || return 0
  _cs_json="$("$1" profile list --json 2>/dev/null)" || return 0
  _cs_want="${3:-}"
  if [ -z "$_cs_want" ]; then
    _cs_attr="$(agent_attr "$2")" || return 0
    _cs_want="$(printf '%s' "$_cs_json" | jq -r --arg a "$_cs_attr" \
      '.elements // {} | to_entries[]
       | select((.value.attrPath // "") | endswith("." + $a))
       | .value.storePaths[]?' 2>/dev/null)"
    [ -n "$_cs_want" ] || return 0
  fi
  for _cs_o in $_cs_want; do
    case "$_cs_real" in ("$_cs_o"/*) return 0 ;; esac
  done
  # Name the element that actually provides it: the one with a store path
  # the resolved binary sits under.
  _cs_who="$(printf '%s' "$_cs_json" | jq -r --arg r "$_cs_real" \
    '.elements // {} | to_entries[]
     | select(any(.value.storePaths[]?; . as $s | $r | startswith($s + "/")))
     | "\(.key) (priority \(.value.priority // "?"))"' 2>/dev/null | head -n 1)"
  echo "upgrade: WARNING: '$2' resolves to $_cs_real, not the pinned build." \
       "Provided by profile element ${_cs_who:-(unknown)}; the element with" \
       "the lowest priority number wins the name. Remove it with" \
       "\`nix profile remove NAME\` if it is not meant to stay." >&2
  return 0
}

agent_upgrade() {
  # agent_upgrade NAME - move an installed harness onto the pin this box
  # carries NOW, and write down that it did.
  #
  # NOT `nix profile upgrade`, and the reason is the pin. That command
  # re-resolves the ref an element was installed from, so it can only move
  # an element whose ref is MUTABLE. The ref this box installs from is
  # deliberately an immutable channel RELEASE, and re-resolving one of
  # those returns the same content for ever - measured on a scratch
  # profile, where an element installed from a release URL "upgrades" from
  # that URL to the identical URL. A box therefore chooses between a
  # reproducible pin and `nix profile upgrade`; this takes the pin. It is
  # also the only shape that works for a CLI pinned by TAG rather than by
  # channel, so the box has one upgrade verb instead of two.
  #
  # `nix profile upgrade` would carry a second, quieter defect even where
  # it works: a mutable tarball ref is resolved through nix's own tarball
  # cache, whose tarball-ttl is 3600s by default, so an upgrade run inside
  # the hour reports nothing to do however far the channel has moved.
  # Nothing here reads that cache - the pin arrives already resolved, by
  # an updater that followed the channel redirect itself.
  _au_agent="${1:?agent_upgrade NAME}"
  _au_attr="$(agent_attr "$_au_agent")" || {
    echo "upgrade: '$_au_agent' is not a harness this box installs" >&2
    return 1
  }

  # An EAGERLY installed harness is part of the box's own closure and
  # moves with the release, exactly like gh. Reading the table the way
  # agent_bin does (an entry can name a path the runtime profile was built
  # without) keeps this from claiming a harness that is not really there.
  for _au_pair in ${AGENT_BOX_AGENT_BINS:-}; do
    case "$_au_pair" in
      ("$_au_agent"=*)
        if [ -x "${_au_pair#*=}" ]; then
          echo "upgrade: '$_au_agent' ships with the box and moves with it" >&2
          return 0
        fi
        ;;
    esac
  done

  # Nothing installed for this user is not an error: the update service
  # calls this for every user on the box, and most users have never
  # started every harness. The next session that names one fetches it at
  # the current pin anyway.
  if [ ! -x "$HOME/.nix-profile/bin/$_au_agent" ]; then
    echo "upgrade: '$_au_agent' is not installed for $(id -un 2>/dev/null)" >&2
    return 0
  fi

  if [ -z "${AGENT_BOX_NIXPKGS:-}" ]; then
    echo "upgrade: cannot move '$_au_agent' (no AGENT_BOX_NIXPKGS here)" >&2
    return 1
  fi

  if ! _au_nix="$(agent_nix_bin)"; then
    echo "upgrade: cannot move '$_au_agent' (no nix on this box)" >&2
    return 1
  fi

  # Same lock as the install path, for the same reason and against the
  # same competitors: a session starting right now may be inside
  # agent_install for this very harness.
  mkdir -p "$_jit_dir"
  exec 8>>"$_jit_lock"
  if ! "${AGENT_BOX_FLOCK_BIN:?}" -w "${AGENT_BOX_JIT_LOCK_WAIT_S:-900}" 8; then
    exec 8>&-
    echo "upgrade: another session holds the harness lock; leaving" \
         "'$_au_agent' for the next run" >&2
    return 1
  fi

  # Read the pin only NOW, holding the lock: two upgrades for the same
  # agent can both reach this function before either acquires it (the
  # update service loops over every user; a person can run this by hand
  # at the same moment). Reading it earlier let the second process act on
  # a pin the first had already moved past - if the second's own `nix
  # profile add` then failed, its recovery path restored what it still
  # believed was "the previous pin", silently undoing the first process's
  # already-successful upgrade.
  _au_pin="$(_jit_pin_file "$_au_agent")"
  _au_was=""
  [ -r "$_au_pin" ] && read -r _au_was < "$_au_pin"
  if [ "$_au_was" = "$AGENT_BOX_NIXPKGS" ]; then
    # A matching pin says what was INSTALLED, not what runs: report a
    # different element that wins the binary name (issue #1183).
    _au_check_selected "$_au_nix" "$_au_agent" ""
    exec 8>&-
    echo "upgrade: '$_au_agent' is already at this box's pin" >&2
    return 0
  fi
  # An install from before this bookkeeping existed has no record, so the
  # first run on such a box re-installs once and writes one. That is the
  # right direction: the harness a long-lived box is holding is precisely
  # the stale one.

  echo "upgrade: moving '$_au_agent' to $AGENT_BOX_NIXPKGS" >&2
  # Realize the new closure BEFORE touching the profile. Between the
  # remove and the add this user has no harness at all, so that window
  # must be a symlink flip and not a multi-minute download that can fail
  # halfway - the same ordering `agentbox update` uses for its own profile
  # swap, for the same reason.
  if ! _au_out="$(NIXPKGS_ALLOW_UNFREE=1 \
       timeout "${AGENT_BOX_JIT_INSTALL_TIMEOUT_S:-1800}" \
       "$_au_nix" build --no-link --print-out-paths --impure \
       "$AGENT_BOX_NIXPKGS#$_au_attr")"; then
    exec 8>&-
    echo "upgrade: could not build '$_au_agent' at the new pin - is the" \
         "box offline? Nothing was changed." >&2
    return 1
  fi

  # Remove first: `nix profile add` of an attribute the profile already
  # holds does NOT replace it, it appends a SECOND element with the same
  # attrPath (measured: two elements, `hello` and `hello-1`, one binary
  # name and no way to say which one wins). A failure here stops the run
  # rather than adding on top of it.
  #
  # ALL of them, not just the one named after the attribute (issue #1183):
  # a profile that already holds `codex` AND `codex-1` (the same attribute
  # from two pins) kept the second one, which could still win the binary
  # name, while the pin file said the upgrade worked. Elements are matched
  # on their attrPath, so an unrelated package whose name merely starts
  # with the harness name (codex-profile, a user's own wrapper) is left alone.
  _au_names="$(_au_elements "$_au_nix" "$_au_attr")" || _au_names="$_au_attr"
  [ -n "$_au_names" ] || _au_names="$_au_attr"
  for _au_el in $_au_names; do
    if ! "$_au_nix" profile remove "$_au_el" >&2; then
      exec 8>&-
      echo "upgrade: could not remove the old '$_au_agent' element" \
           "'$_au_el' - check \`nix profile list\`. Nothing was changed." >&2
      return 1
    fi
  done

  if NIXPKGS_ALLOW_UNFREE=1 \
       timeout "${AGENT_BOX_JIT_INSTALL_TIMEOUT_S:-1800}" \
       "$_au_nix" profile add --impure \
       "$AGENT_BOX_NIXPKGS#$_au_attr" >&2; then
    printf '%s\n' "$AGENT_BOX_NIXPKGS" > "$_au_pin" || true
    _au_check_selected "$_au_nix" "$_au_agent" "$_au_out"
    exec 8>&-
    # A session that is ALREADY running keeps the binary it started, since
    # its process holds the old store path open. New sessions get this one.
    echo "upgrade: '$_au_agent' moved; running sessions keep the old" \
         "binary until they restart" >&2
    return 0
  fi

  # The add failed with the old element already gone, which is the one
  # state this function must not leave behind: no harness, and a pin file
  # still naming the version that is no longer installed. Put the old one
  # back from the pin it came from - its closure is still in the store,
  # so this is local and fast.
  echo "upgrade: adding '$_au_agent' at the new pin failed; restoring" \
       "the previous one" >&2
  if [ -n "$_au_was" ] && NIXPKGS_ALLOW_UNFREE=1 \
       timeout "${AGENT_BOX_JIT_INSTALL_TIMEOUT_S:-1800}" \
       "$_au_nix" profile add --impure "$_au_was#$_au_attr" >&2; then
    echo "upgrade: '$_au_agent' is back at $_au_was" >&2
  elif "$_au_nix" profile rollback >&2; then
    # No record to restore FROM - the case every box predating this
    # bookkeeping is in, which is exactly the population this command
    # exists for. The previous generation still has the element, so roll
    # the profile back to it rather than leave the user with no harness.
    # Broader than the targeted restore above (a generation is the whole
    # profile), so it is the second choice and it says what it did.
    rm -f "$_au_pin"
    echo "upgrade: rolled this profile back one generation to keep" \
         "'$_au_agent' installed - anything else added since that" \
         "generation is rolled back too" >&2
  else
    # Both recoveries are gone. Drop the record rather than leave one
    # that lies: with no pin file the next session's agent_install
    # fetches the harness at the current pin, which is the outcome this
    # was trying to reach anyway.
    rm -f "$_au_pin"
    echo "upgrade: '$_au_agent' is NOT installed now - the next session" \
         "that names it will fetch it" >&2
  fi
  exec 8>&-
  return 1
}

# Codex remote-control pairing requires a managed install under
# ~/.codex/packages: standalone/current/codex (older daemons) and
# app-server-daemon/current/bin/codex (current ones, issue #788).
# Mirror that fixed path to the provided Codex so pairing works
# without a curl-installed second copy.
#
# CALLED AT SESSION START, from start_session's codex branch, and nowhere
# else (issue #572). Seeding it at INSTALL time instead needs a hook on
# every path that can put a codex on this box, and there are more of them
# than there were when this began: the eager closure, the JIT fetch
# (issue #416), the settings page's Connections card — which grew its own
# `nix profile add` and mirrored nothing, so every session on a default
# box died with "managed standalone Codex install not found" — and a
# user's own `nix profile add nixpkgs#codex`, which the platform guide
# actively suggests and which no hook of ours can ever observe. Session
# start is the one place that sees the binary about to run whatever put it
# there, and this is two ln(1)s on an idempotent path, so re-running it
# per launch costs nothing worth measuring.
#
# $1 is the codex binary to mirror (start_session passes the resolved,
# already-JIT-installed one). A bare call resolves it like agent_bin does
# and no-ops when there is no codex to point at.
#
# $2 is the CODEX_HOME to mirror it under, defaulting like every other
# reader of that variable to $HOME/.codex — but a bare fallback to the
# environment here would read supervisor.sh's own process, not the
# session's: a profile's CODEX_HOME only reaches the actual process
# through AGENT_BOX_ENV_EXEC, inside the tmux pane this call is preparing
# for. resolve_codex_home is what start_session passes instead, so the
# layout lands where that session's app-server daemon will actually look
# for it.
@@include:codex-stop.sh@@

# Stop this user's managed codex daemons that run a different build than $1
# and whose CODEX_HOME is $2 (issue #949).
#
# A running daemon keeps the binary it started from and hands that store
# path to its command runner. After an upgrade, or a build that lacked the
# helpers, it still names a build that is gone or incomplete: "failed to
# spawn code-mode host /nix/store/<old>/bin/codex-code-mode-host", and
# restarting the session does not touch it. The next client starts a fresh
# daemon.
#
# Identify it by its real argv, not a flattened string (a TUI whose prompt
# text mentions the flag must survive): argv[1] is `app-server` and some
# argument is exactly `--managed-daemon`. A binary that the swap removed
# reads as "... (deleted)" in /proc/PID/exe, and is stale by definition.
# Another profile's daemon (a different CODEX_HOME) is left alone, since
# only this session's mirror was updated.
_mcs_stop_stale_daemons() {
  _sd_real=$1 _sd_home=$2
  for _sd_p in /proc/[0-9]*; do
    [ -O "$_sd_p" ] || continue
    _sd_exe="$(readlink "$_sd_p/exe" 2>/dev/null)" || continue
    _sd_del=
    case "$_sd_exe" in (*" (deleted)") _sd_del=1 _sd_exe=${_sd_exe% (deleted)} ;; esac
    case "${_sd_exe##*/}" in (codex) ;; (*) continue ;; esac
    # A deleted exe is stale even at the mirrored path: the file there now
    # is a replacement, not the build this daemon runs.
    [ -n "$_sd_del" ] || [ "$_sd_exe" != "$_sd_real" ] || continue
    _sd_n=0 _sd_sub= _sd_flag=
    while IFS= read -r -d '' _sd_a; do
      [ "$_sd_n" -ne 1 ] || _sd_sub=$_sd_a
      [ "$_sd_a" != --managed-daemon ] || _sd_flag=1
      _sd_n=$((_sd_n + 1))
    done 2>/dev/null < "$_sd_p/cmdline"
    [ "$_sd_sub" = app-server ] && [ -n "$_sd_flag" ] || continue
    _sd_dh=
    while IFS= read -r -d '' _sd_e; do
      case "$_sd_e" in (CODEX_HOME=*) _sd_dh=${_sd_e#CODEX_HOME=} ;; esac
    done 2>/dev/null < "$_sd_p/environ"
    [ "${_sd_dh:-$HOME/.codex}" = "$_sd_home" ] || continue
    stop_codex_pid "${_sd_p#/proc/}"
  done
}

mirror_codex_standalone() {
  if [ -n "${1:-}" ]; then
    cbin=$1
  else
    cbin="$(agent_bin codex)" || return 0
  fi
  cxhome="${2:-${CODEX_HOME:-$HOME/.codex}}"
  # Two layouts, one binary. The legacy `packages/standalone` root is what
  # an older daemon reads. A current daemon reads `packages/app-server-daemon`
  # instead whenever that root has a `current`, or when no prior launch left
  # artifacts under app-server-daemon/ — which is every fresh box (issue
  # #788). Without it the daemon tries to copy the running CLI's own package,
  # finds no codex-package.json beside a nixpkgs binary, and dies with "this
  # CLI has no complete local package". With `current/bin/codex` present it
  # uses that file in place and copies nothing.
  _mcs_swap "$cxhome/packages/standalone" agent-box-current "$cbin" codex
  _mcs_swap "$cxhome/packages/app-server-daemon" agent-box-current "$cbin" bin/codex
  # codex finds its helpers (codex-code-mode-host, logs_client) NEXT TO the
  # path it was started from, without resolving the symlink above. Mirror
  # them beside each link, or the daemon's codex dies with
  # "codex-code-mode-host is missing" (issue #946).
  _mcs_real="$(readlink -f "$cbin" 2>/dev/null)" || _mcs_real=
  if [ -n "$_mcs_real" ]; then
    for _mcs_sib in "$(dirname "$_mcs_real")"/*; do
      [ -f "$_mcs_sib" ] && [ "$_mcs_sib" != "$_mcs_real" ] || continue
      ln -sfn "$_mcs_sib" "$cxhome/packages/standalone/agent-box-current/$(basename "$_mcs_sib")"
      ln -sfn "$_mcs_sib" "$cxhome/packages/app-server-daemon/agent-box-current/bin/$(basename "$_mcs_sib")"
    done
    _mcs_stop_stale_daemons "$_mcs_real" "$cxhome"
  fi
}

# Point $1/$2/$4 at $3 and swap $1/current to $2.
# `ln -sfn` only replaces `current` when it is already a symlink or a
# plain file (issue #95). If a curl-installed Codex ever leaves `current`
# as a REAL directory — an unusual manual layout, but a possible one —
# `-sfn` can't unlink a non-empty directory, so it silently creates
# `current/agent-box-current` INSIDE it instead of replacing it, and
# remote-control pairing keeps resolving the stale copy underneath.
#
# Clear a real directory first (the `-L` check excludes a
# symlink-to-a-directory, which `-sfn` already replaces correctly, so
# this only ever fires on the broken layout). `rename()` cannot swap a
# symlink over a non-empty directory in one step, so this branch is not
# atomic: a session reading `current` between the `rm -rf` and the `mv`
# below sees it briefly missing. That is an acceptable one-time cost to
# repair the broken layout, and every run after this one takes the
# atomic path below, because `current` is a symlink from here on.
#
# Build the new symlink under a temp name in the same directory and
# rename it over `current` — `rename()` is atomic, so a session reading
# `current` mid-update here sees either the old or the new target, never
# a missing path (except immediately following the repair above).
_mcs_swap() {
  _mcs_root=$1 _mcs_dir=$2 _mcs_target=$3 _mcs_rel=$4
  mkdir -p "$_mcs_root/$_mcs_dir/$(dirname "$_mcs_rel")"
  ln -sfn "$_mcs_target" "$_mcs_root/$_mcs_dir/$_mcs_rel"
  _mcs_current="$_mcs_root/current"
  if [ -d "$_mcs_current" ] && [ ! -L "$_mcs_current" ]; then
    rm -rf "$_mcs_current"
  fi
  _mcs_tmp="$_mcs_current.tmp.$$"
  rm -f "$_mcs_tmp"
  ln -sfn "$_mcs_dir" "$_mcs_tmp"
  mv -T "$_mcs_tmp" "$_mcs_current"
}

# The $CODEX_HOME a session's own codex process will actually see once
# AGENT_BOX_ENV_EXEC applies its environment inside the tmux pane: the box
# store's value, overridden by the named profile's — the same precedence
# env-exec.py's two load_into() calls apply, since a profile's env loads
# ON TOP of the box-wide store there. Called from the supervisor's own
# process, which never sources either file itself, so this is what lets
# mirror_codex_standalone (and the AGENTS.md seed below) agree with a
# daemon that starts under a non-default CODEX_HOME instead of always
# landing in $HOME/.codex (issue #572 CodeRabbit follow-up).
#
# $1 is the session's profile name, or empty for none. Best-effort like
# env-exec.py's own load(): a missing store, a missing profile or a key
# neither sets falls back to $HOME/.codex, never an error.
resolve_codex_home() {
  _rch_home="${CODEX_HOME:-}"
  _rch_v="$("${AGENT_BOX_ENVSTORE_BIN:?}" get CODEX_HOME 2>/dev/null)" \
    && [ -n "$_rch_v" ] && _rch_home="$_rch_v"
  if [ -n "${1:-}" ]; then
    _rch_v="$("$AGENT_BOX_ENVSTORE_BIN" get CODEX_HOME --profile "$1" 2>/dev/null)" \
      && [ -n "$_rch_v" ] && _rch_home="$_rch_v"
  fi
  printf '%s' "${_rch_home:-$HOME/.codex}"
}
