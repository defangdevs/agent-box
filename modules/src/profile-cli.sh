set -eu
# jq resolves from PATH (system packages + every agent unit's PATH); the
# installed-harness list comes from the AGENT_BOX_* env the generated wrapper
# exports, exactly as src/session-cli.sh does (issue #154, Phase 2).
JQ=jq
# An agent PROFILE (issue #321): the concrete worker, as opposed to the
# HARNESS (claude/codex/gemini/shell) that `agent-box-session --harness` selects. A
# profile names a harness plus the knobs that make two sessions on the same
# harness different workers — model, effort, an appended system prompt, and
# environment for the session.
#
# Runtime data, not a NixOS option: this is per-user preference a user must be
# able to change from chat with no root and no rebuild (issue #290/#291's
# precedent), so it lives beside ~/.config/agent-box/env in the same KEY=VALUE
# format the settings page and `agent-box-session env` already write.
DIR="$HOME/.config/agent-box/profiles"
HARNESSES="${AGENT_BOX_AGENTS:?}"
# ...minus `shell`, for a PROFILE (issue #493). A profile is a worker: a
# harness plus the model, effort and prompt that tell two workers on it
# apart. `shell` has none of those - it is a bare login shell, and
# launch_json below already has to warn that all three are ignored for it -
# so a profile built around it configures nothing. It stays in HARNESSES,
# because `agent-box-session add --harness shell` is still a session kind;
# it is only PROFILE_HARNESSES that refuses it.
PROFILE_HARNESSES=""
for _h in $HARNESSES; do
  [ "$_h" = shell ] && continue
  PROFILE_HARNESSES="${PROFILE_HARNESSES:+$PROFILE_HARNESSES }$_h"
done
# A profile file is the env store in another directory, so it is read and
# written by the store's one parser (issue #212) — not by a copy of the
# KEY=value loop that lives here. That is what lets a SYSTEM_PROMPT span
# lines.
ENVSTORE="${AGENT_BOX_ENVSTORE_BIN:?the env-store CLI is pinned by the generated wrapper; run this through the installed command}"

# Reserved keys are the LAUNCH config: this script turns them into harness
# arguments. Every other key in the file is environment for a session started
# with the profile (see the warning in usage() — env is not a boundary).
RESERVED="HARNESS MODEL EFFORT SYSTEM_PROMPT"

usage() {
  echo "usage: agent-box-profile ls"
  echo "       agent-box-profile show NAME"
  echo "       agent-box-profile set NAME KEY=VALUE..."
  echo "       agent-box-profile rm NAME [KEY...]"
  echo "       agent-box-profile default [NAME | --clear]"
  echo "       agent-box-profile launch NAME [HARNESS]   (JSON, for agent-box-session)"
  echo "       agent-box-profile seed                    (prepopulate, once per harness)"
  echo "A profile is a worker: a harness plus the knobs that tell two sessions"
  echo "on that harness apart. Start one with:"
  echo "       agent-box-session add [NAME] --profile PROFILE"
  echo "Reserved keys (turned into harness arguments):"
  echo "  HARNESS        $PROFILE_HARNESSES  (required; 'shell' is a session kind, not a worker)"
  echo "  MODEL          claude: --model VALUE; codex, gemini: -m VALUE"
  echo "  EFFORT         claude: --effort VALUE; codex: -c model_reasoning_effort=VALUE"
  echo "  SYSTEM_PROMPT  claude: --append-system-prompt VALUE"
  echo "Any OTHER key is HARNESS environment for sessions started with this"
  echo "profile, applied at spawn on top of 'agent-box-session env': API keys,"
  echo "endpoint URLs and other settings that control how the assistant runs."
  echo "The assistant and every tool it runs can read it. It is convenience,"
  echo "NOT isolation: a sibling session on this account reads it out of"
  echo "/proc/<pid>/environ (issue #135, wiki: Users-vs-Sessions)."
  echo "Secrets the assistant must NOT see live in the secret broker instead:"
  echo "'agent-box-secret --profile NAME set KEY --stdin'. A name is one or the"
  echo "other in a profile, never both."
  echo "NAME: letters, digits, '_' and '-', at most $NAME_MAX characters."
  echo "The DEFAULT profile (at most one) is preselected when a session is"
  echo "started from the settings page or workspace, and used by"
  echo "'agent-box-session add' given neither --profile nor --harness. Standing"
  echo "watches never use it. Deleting it clears the default."
  echo "Changes apply to sessions started AFTERWARDS: a running session keeps"
  echo "the arguments and environment it started with."
}

NAME_MAX=64
valid_name() {
  case "$1" in (*[!A-Za-z0-9_-]*|"") return 1 ;; esac
  [ "${#1}" -le "$NAME_MAX" ]
}
valid_key() {
  # Same charset as the env store and the settings daemon's KEY_RE: letters,
  # digits, underscore, not starting with a digit.
  case "$1" in (*[!A-Za-z0-9_]*|""|[0-9]*) return 1 ;; esac
}
file_for() { printf '%s/%s.env\n' "$DIR" "$1"; }
# secret_owns NAME KEY - succeeds when the secret broker holds KEY for profile
# NAME. A profile's plain KEY=VALUE keys are HARNESS environment (the assistant
# starts with them); broker secrets are the opposite - the assistant never
# sees them, and env-exec strips every broker name from its environment. A
# name in both would leave the harness setting silently unset, so `set`
# refuses it. Best effort: no broker, no CLI or no answer means "no".
secret_owns() {
  [ -n "${AGENT_BOX_SECRET_SOCKET:-}" ] || return 1
  command -v agent-box-secret >/dev/null 2>&1 || return 1
  agent-box-secret --profile "$1" --json list 2>/dev/null \
    | "$JQ" -e --arg k "$2" '.secrets[]? | select(.name == $k)' >/dev/null 2>&1
}

# The default profile is ONE pointer file naming it, not a DEFAULT=true key in
# each profile: a key could be set in two files at once and every reader would
# have to agree which one wins, while a pointer is at most one by construction.
# A pointer at a profile that no longer exists (deleted by hand, say) reads as
# no default at all, so nobody has to keep the two in step for it to be right.
DEFAULT_FILE="$DIR/.default"
default_name() {
  [ -r "$DEFAULT_FILE" ] || return 0
  d=""
  IFS= read -r d < "$DEFAULT_FILE" 2>/dev/null || [ -n "$d" ] || return 0
  valid_name "$d" || return 0
  [ -f "$(file_for "$d")" ] || return 0
  printf '%s\n' "$d"
}
# Written to a temporary file and renamed, so a reader never sees half a name
# and the directory's mtime moves (the settings page keys its caches on it).
default_write() {
  mkdir -p "$DIR"
  t="$(mktemp "$DIR/.default.XXXXXX")"
  printf '%s\n' "$1" > "$t"
  mv -f "$t" "$DEFAULT_FILE"
}

# warn_references NAME - after a delete, name every place that still stores
# the profile's name. Deleting it never fails anything loudly: a standing
# watch falls back to AGENT_BOX_HOOK_PROFILE or the box default agent (a
# delivery must never be dropped over a profile, see webhook-spawn.sh), and a
# listed session keeps its launch arguments but silently loses the profile's
# environment at its next restart. The settings page's delete confirm already
# lists the watches (#582); this is the CLI's half, so a delete from chat is
# not the quiet one. Advisory and best effort: an unreadable file is skipped,
# never a failed rm. Paths follow the same $HOME-relative defaults the
# session and webhook CLIs use, so this works on both backends.
warn_references() {
  n="$1"
  envf="$HOME/.config/agent-box/env"
  if [ -r "$envf" ] && v="$("$ENVSTORE" --file "$envf" get AGENT_BOX_HOOK_PROFILE 2>/dev/null)" \
     && [ "$v" = "$n" ]; then
    echo "warning: AGENT_BOX_HOOK_PROFILE still names '$n', so standing watches without a --profile of their own now start the box default agent" >&2
    echo "  fix: agent-box-session env set AGENT_BOX_HOOK_PROFILE OTHER (or: agent-box-session env rm AGENT_BOX_HOOK_PROFILE)" >&2
  fi
  dispatch="${LOCAL_WEBHOOK_STATE_DIR:-$HOME/.local/state/local-webhook}/filter.dispatch.json"
  if [ -r "$dispatch" ]; then
    # One line per watch: its topic, then " / NAME" for a named one.
    w="$("$JQ" -r --arg p "$n" \
      '(.topics // [])[] | select(type == "object" and (.spawnConfig | type) == "object"
         and .spawnConfig.profile == $p and (.topic // "") != "")
       | .topic + (if (.name // "") == "" then "" else " / " + .name end)' \
      "$dispatch" 2>/dev/null)" || w=""
    if [ -n "$w" ]; then
      while IFS= read -r label; do
        echo "warning: standing watch '$label' still names '$n' with --profile; its next event starts on AGENT_BOX_HOOK_PROFILE or the box default agent instead" >&2
      done <<<"$w"
      # Named once, not per watch: recreating the profile repairs every watch
      # at once and rewrites none of their rules.
      echo "  fix: recreate it (agent-box-profile set $n HARNESS=...), or give each watch another --profile (agent-box-webhook --help)" >&2
    fi
  fi
  reg="${REGISTRY_FILE:-$HOME/.config/agent-box/sessions.json}"
  if [ -r "$reg" ]; then
    s="$("$JQ" -r --arg p "$n" \
      '[(.sessions // {}) | to_entries[] | select((.value | type) == "object" and .value.profile == $p) | .key] | join(" ")' \
      "$reg" 2>/dev/null)" || s=""
    if [ -n "$s" ]; then
      echo "warning: listed session(s) $s were started with '$n'; they keep its harness, model and prompt, but its environment is no longer applied when they restart" >&2
    fi
  fi
  return 0
}

# read_profile NAME — set the res_<KEY> variables for the reserved keys and
# collect the remaining key NAMES in env_keys. The file is read by the env
# store's own parser (issue #212), so a value that spans lines arrives whole
# here, in the settings page and at session spawn alike.
read_profile() {
  res_HARNESS=""; res_MODEL=""; res_EFFORT=""; res_SYSTEM_PROMPT=""
  env_keys=""
  pf="$(file_for "$1")"
  [ -r "$pf" ] || return 1
  pj="$("$ENVSTORE" --file "$pf" json)" || return 1
  for k in $RESERVED; do
    # Command substitution strips EVERY trailing newline, and `jq -r` adds one
    # of its own. For the token-shaped keys that is what we want. For
    # SYSTEM_PROMPT it is not — a prompt's last blank line is content — so
    # there the value is fenced with a sentinel and only jq's own newline is
    # removed. A trailing newline in HARNESS would break the harness match
    # below, so it keeps the stripping.
    if [ "$k" = SYSTEM_PROMPT ]; then
      v="$(printf '%s' "$pj" | "$JQ" -r --arg k "$k" '.[$k] // ""'; printf X)"
      v="${v%X}"
      v="${v%$'\n'}"
    else
      v="$(printf '%s' "$pj" | "$JQ" -r --arg k "$k" '.[$k] // ""')"
    fi
    case "$k" in
      (HARNESS) res_HARNESS="$v" ;;
      (MODEL) res_MODEL="$v" ;;
      (EFFORT) res_EFFORT="$v" ;;
      (SYSTEM_PROMPT) res_SYSTEM_PROMPT="$v" ;;
    esac
  done
  # Every other key is environment; only the NAMES are needed here, and only
  # the names are ever printed.
  env_keys="$(printf '%s' "$pj" | "$JQ" -r --arg r " $RESERVED " \
    'keys[] | . as $k | select(($r | contains(" " + $k + " ")) | not)' \
    | tr '\n' ' ')"
  env_keys="${env_keys% }"
  [ -z "$env_keys" ] || env_keys=" $env_keys"
}

# launch_json NAME — {harness, args, envKeys, warnings} for the resolved
# profile. ONE resolver, because two would drift: `agent-box-session add
# --profile` reads it to pick the harness and the arguments it stores, and
# `show` prints the same answer so what an operator reads is what a session
# gets. The harness-specific mapping lives here rather than in the supervisor
# on purpose — the arguments are resolved once, when the session is created,
# and a later profile edit does not silently re-arm a running session (the
# same rule webhook.hookSessionArgs already states).
launch_json() {
  read_profile "$1" || { echo "no such profile: '$1' (see agent-box-profile ls)" >&2; return 2; }
  # $2 = a harness that overrides the profile's own (agent-box-session add
  # --profile P --harness H). It has to be resolved HERE and not corrected
  # afterwards: the arguments are harness-specific, so a profile resolved for
  # codex and then started on another harness would hand it codex's flags.
  h="${2:-}"
  if [ -n "$h" ]; then
    # An OVERRIDE may name any session kind, `shell` included: `--profile P
    # --harness shell` is how a profile's environment reaches a bare shell,
    # and the caller said which one they meant. It is checked against the
    # full list.
    case " $HARNESSES " in
      (*" $h "*) ;;
      (*) echo "profile '$1': harness '$h' is not available (available: $HARNESSES)" >&2; return 2 ;;
    esac
  else
    h="$res_HARNESS"
    # No fall back to a box-wide default harness (issue #493). A box now
    # starts with no harness installed and installs them on demand, so "the
    # default one" names nothing a user chose; a profile that resolved
    # through it would silently become a different worker the day the box's
    # configuration changed. A profile says which harness it is, or it is
    # not startable - and says so here rather than at the next spawn.
    [ -n "$h" ] || { echo "profile '$1': no HARNESS set (agent-box-profile set '$1' HARNESS=<$(printf '%s' "$PROFILE_HARNESSES" | tr ' ' '|')>)" >&2; return 2; }
    # What the profile itself NAMES is held to the profile list, so `shell`
    # is refused here too. `set` already refuses to write it, and so does
    # the settings page - but neither governs a file that predates this
    # release or was edited by hand, and the profile file is explicitly the
    # user's to edit. Without this, such a profile would be launchable and
    # yet unsaveable: opening its row and pressing Save answers 400.
    case " $PROFILE_HARNESSES " in
      (*" $h "*) ;;
      (*)
        if [ "$h" = shell ]; then
          echo "profile '$1': HARNESS=shell is a session kind, not a worker. Start a shell with 'agent-box-session add --harness shell', or with '--profile $1 --harness shell' to carry this profile's environment into it." >&2
        else
          echo "profile '$1': harness '$h' is not available (available: $PROFILE_HARNESSES)" >&2
        fi
        return 2 ;;
    esac
  fi
  warn=""
  set --
  case "$h" in
    claude)
      [ -n "$res_MODEL" ] && set -- "$@" --model "$res_MODEL"
      [ -n "$res_EFFORT" ] && set -- "$@" --effort "$res_EFFORT"
      [ -n "$res_SYSTEM_PROMPT" ] && set -- "$@" --append-system-prompt "$res_SYSTEM_PROMPT"
      ;;
    codex)
      [ -n "$res_MODEL" ] && set -- "$@" -m "$res_MODEL"
      # codex takes reasoning effort as a config override, not a flag.
      [ -n "$res_EFFORT" ] && set -- "$@" -c "model_reasoning_effort=$res_EFFORT"
      # codex has no --append-system-prompt equivalent; its instructions come
      # from AGENTS.md in the working directory. Say so instead of dropping
      # the key silently — a profile whose prompt never arrives is worse than
      # one that refuses to pretend.
      [ -n "$res_SYSTEM_PROMPT" ] && warn="$warn|SYSTEM_PROMPT is ignored for the codex harness (no --append-system-prompt equivalent); put the instructions in the working directory's AGENTS.md"
      ;;
    gemini)
      [ -n "$res_MODEL" ] && set -- "$@" -m "$res_MODEL"
      # gemini has neither a reasoning-effort flag nor an
      # --append-system-prompt equivalent; its instructions come from
      # GEMINI.md (seeded to point at the box guide). Say so rather than
      # dropping the keys silently.
      [ -n "$res_EFFORT" ] && warn="$warn|EFFORT is ignored for the gemini harness (no reasoning-effort flag)"
      [ -n "$res_SYSTEM_PROMPT" ] && warn="$warn|SYSTEM_PROMPT is ignored for the gemini harness (no --append-system-prompt equivalent); put the instructions in the working directory's GEMINI.md"
      ;;
    *)
      # shell, and any harness added later: no argument mapping exists, so
      # nothing is invented for it.
      for k in MODEL EFFORT SYSTEM_PROMPT; do
        eval "kv=\$res_$k"
        [ -n "$kv" ] && warn="$warn|$k is ignored for the '$h' harness"
      done
      ;;
  esac
  "$JQ" -n --arg h "$h" --arg ek "$env_keys" --arg w "$warn" \
    '{harness: $h,
      args: $ARGS.positional,
      envKeys: ($ek | split(" ") | map(select(length > 0))),
      warnings: ($w | split("|") | map(select(length > 0)))}' \
    --args -- "$@"
}

cmd="${1:-}"; shift || true
case "$cmd" in
  ls)
    [ -d "$DIR" ] || exit 0
    def="$(default_name)"
    printf '%-20s %-8s %-18s %s\n' NAME HARNESS MODEL EFFORT
    for f in "$DIR"/*.env; do
      [ -f "$f" ] || continue
      n="${f##*/}"; n="${n%.env}"
      valid_name "$n" || continue
      read_profile "$n" || continue
      label="$n"
      [ "$n" = "$def" ] && label="$n *"
      printf '%-20s %-8s %-18s %s\n' "$label" "${res_HARNESS:-?}" \
        "${res_MODEL:--}" "${res_EFFORT:--}"
    done
    [ -z "$def" ] || echo "* default: preselected for new sessions (agent-box-profile default --clear to unset)"
    ;;
  show)
    name="${1:-}"
    valid_name "$name" || { usage >&2; exit 2; }
    read_profile "$name" || { echo "no such profile: '$name' (see agent-box-profile ls)" >&2; exit 2; }
    j="$(launch_json "$name")" || exit 2
    if [ "$(default_name)" = "$name" ]; then
      printf 'profile %s (%s) [default]\n' "$name" "$(file_for "$name")"
    else
      printf 'profile %s (%s)\n' "$name" "$(file_for "$name")"
    fi
    printf '  HARNESS        %s\n' "$("$JQ" -r '.harness' <<<"$j")"
    printf '  MODEL          %s\n' "${res_MODEL:--}"
    printf '  EFFORT         %s\n' "${res_EFFORT:--}"
    printf '  SYSTEM_PROMPT  %s\n' "${res_SYSTEM_PROMPT:--}"
    # Environment KEYS only, never their values — the settings page and
    # `agent-box-session env ls` hold the same line, and a profile is where a
    # token is most likely to sit.
    if [ -n "$env_keys" ]; then
      printf '  env            %s\n' "$(printf '%s' "${env_keys# }")"
    else
      printf '  env            (none)\n'
    fi
    printf 'Launch: %s %s\n' "$("$JQ" -r '.harness' <<<"$j")" \
      "$("$JQ" -r '.args | map(@sh) | join(" ")' <<<"$j")"
    "$JQ" -r '.warnings[] | "warning: " + .' <<<"$j"
    printf 'Start it: agent-box-session add --profile %s\n' "$name"
    ;;
  set)
    name="${1:-}"; shift || true
    valid_name "$name" || { echo "invalid profile name '$name' (letters, digits, '_' and '-', at most $NAME_MAX characters)" >&2; exit 2; }
    # Reserved for the daemon pseudo-profiles `agent-box-session add --profile`
    # resolves itself (issue #942); a file by that name would be shadowed.
    case "$name" in
      (*-daemon)
        for _h in $HARNESSES; do
          # Only a NEW profile is refused: an existing file of that name keeps
          # working and stays editable until its owner renames it.
          if [ "$name" = "$_h-daemon" ] && [ ! -f "$(file_for "$name")" ]; then
            echo "'$name' is reserved for the $name pseudo-profile (agent-box-session add --profile $name); pick another name" >&2
            exit 2
          fi
        done ;;
    esac
    [ $# -gt 0 ] || { usage >&2; exit 2; }
    # Validate every assignment BEFORE writing any of them: a `set` that
    # stored the first two of three pairs and then failed would leave a
    # profile nobody asked for.
    assign=()
    for a in "$@"; do
      case "$a" in (*=*) ;; (*) echo "not a KEY=VALUE assignment: '$a'" >&2; exit 2 ;; esac
      k="${a%%=*}"; v="${a#*=}"
      valid_key "$k" || { echo "invalid key '$k' (use letters, digits, underscore; not starting with a digit)" >&2; exit 2; }
      if [ "$k" = HARNESS ]; then
        case " $PROFILE_HARNESSES " in
          (*" $v "*) ;;
          (*)
            if [ "$v" = shell ]; then
              echo "'shell' is a session kind, not a worker: it has no model, effort or system prompt to configure, so a profile cannot be built around it. Start one with 'agent-box-session add --harness shell'." >&2
            else
              echo "harness '$v' is not available (available: $PROFILE_HARNESSES)" >&2
            fi
            exit 2 ;;
        esac
      fi
      case " $RESERVED " in
        (*" $k "*) ;;
        (*)
          if secret_owns "$name" "$k"; then
            echo "'$k' is already a secret of profile '$name' (agent-box-secret --profile $name list). A secret is never in the assistant's environment, so a harness setting of that name would never arrive. Pick another name: a removed secret keeps its name reserved too." >&2
            exit 2
          fi ;;
      esac
      assign+=("$a")
    done
    # A newline in a value is no longer refused (issue #212): a SYSTEM_PROMPT
    # is prose, and prose has paragraphs. The store quotes it on the way in.
    "$ENVSTORE" --profile "$name" set "${assign[@]}"
    echo "profile '$name' updated — 'agent-box-session add --profile $name' starts a session with it"
    # Report what the profile now launches, so a key the harness cannot use
    # shows up here rather than silently at the next spawn.
    j="$(launch_json "$name")" || exit 0
    "$JQ" -r '.warnings[] | "warning: " + .' <<<"$j"
    ;;
  rm)
    name="${1:-}"; shift || true
    valid_name "$name" || { usage >&2; exit 2; }
    f="$(file_for "$name")"
    [ -f "$f" ] || { echo "no such profile: '$name' (see agent-box-profile ls)" >&2; exit 2; }
    if [ $# -eq 0 ]; then
      rm -f "$f"
      echo "profile '$name' removed — sessions already running with it are unaffected"
      # Deleting the default clears it rather than promoting another profile:
      # the next session asks which worker to start, instead of quietly
      # becoming one nobody picked.
      d=""
      [ -r "$DEFAULT_FILE" ] && { IFS= read -r d < "$DEFAULT_FILE" || :; }
      if [ "$d" = "$name" ]; then
        rm -f "$DEFAULT_FILE"
        echo "it was the default profile; there is no default now"
      fi
      warn_references "$name"
    else
      for k in "$@"; do
        valid_key "$k" || { usage >&2; exit 2; }
      done
      "$ENVSTORE" --profile "$name" unset "$@"
      echo "profile '$name': removed $*"
    fi
    ;;
  seed)
    # Prepopulate one profile per installed harness, named after it (issue
    # #493). "Add session" is profile-first, so a box with an empty profile
    # list offers nothing to start; these are what it offers.
    #
    # HARNESS only. MODEL and EFFORT are left EMPTY deliberately: launch_json
    # omits the flag when the value is empty, so the harness applies its own
    # default (codex reads ~/.codex/config.toml; claude has no on-disk
    # default on this box at all). A value baked in here would freeze that
    # default at first boot and go stale the next time a model alias moves.
    #
    # Named `claude`, not `claude-default`. The file is the user's to edit -
    # by hand, from the settings page, or by asking an agent to change it -
    # and a name carrying "default" is a lie the moment MODEL is set in it.
    #
    # ONCE PER NAME, recorded in the stamp. The supervisor calls this on
    # every start, so seeding whenever the file is absent would resurrect a
    # profile the user deleted on their next session: nothing should stop
    # somebody deleting the codex profile if they never use codex. Recording
    # the name instead of just testing the file also keeps the case that
    # matters later - a harness added in a FUTURE release is still seeded,
    # without reviving the ones that were deliberately removed. Delete the
    # stamp to be offered the whole set again.
    #
    # Not shown in usage() as something to run by hand, but harmless to: it
    # is idempotent, and it is the one way back to a profile you deleted.
    #
    # The stamp is read with `case`, not grep: grep is deliberately NOT on
    # the curated agent PATH (agentBaseTools), so reaching for it here would
    # mean a new pinned binary in the wrapper contract for a substring test
    # the shell already does.
    stamp="$DIR/.seeded"
    mkdir -p "$DIR" || exit 0
    seeded=" "
    [ -f "$stamp" ] && seeded=" $(tr '\n' ' ' < "$stamp") "
    for h in $PROFILE_HARNESSES; do
      case "$seeded" in (*" $h "*) continue ;; esac
      if [ ! -e "$(file_for "$h")" ]; then
        "$ENVSTORE" --profile "$h" set "HARNESS=$h" >/dev/null || continue
      fi
      printf '%s\n' "$h" >> "$stamp"
      echo "profile '$h' created - 'agent-box-session add --profile $h' starts a session with it"
    done
    ;;
  default)
    # No argument: print the default's name, or nothing when there is none -
    # the machine-readable answer agent-box-session add reads. Exit 0 either
    # way, so "no default" is an answer and not an error.
    case "${1:-}" in
      ("") default_name ;;
      (--clear)
        rm -f "$DEFAULT_FILE"
        echo "no default profile: new sessions ask which one to start"
        ;;
      (*)
        name="$1"
        valid_name "$name" || { usage >&2; exit 2; }
        [ -f "$(file_for "$name")" ] || { echo "no such profile: '$name' (see agent-box-profile ls)" >&2; exit 2; }
        default_write "$name"
        echo "profile '$name' is now the default: it is preselected for new sessions"
        ;;
    esac
    ;;
  launch)
    # The machine-readable half of `show`, for `agent-box-session add
    # --profile`. Warnings go to stderr there too, so the operator sees them
    # once, on the CLI they ran. The optional second argument is the harness
    # the caller settled on (`add --profile P --harness H`), which decides the
    # argument mapping.
    name="${1:-}"; shift || true
    valid_name "$name" || { usage >&2; exit 2; }
    launch_json "$name" "${1:-}" || exit 2
    ;;
  *)
    usage >&2
    exit 2
    ;;
esac
