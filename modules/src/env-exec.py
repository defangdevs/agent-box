"""Session-spawn env loader (issue 89), then exec the agent.

Sessions are (re)created by the long-lived supervisor inside the agent unit,
so a unit-level EnvironmentFile= snapshot of the user's env file goes stale
the moment the settings page (or a hand edit) changes it — "restart the
sessions to apply" silently applied nothing. This wrapper re-reads the file at
EVERY session spawn and then execs the agent, making the file the single live
source for those keys (it is deliberately NOT in the unit's EnvironmentFile,
so a DELETED key disappears on restart too).

Python since issue #212: a value may now span lines, and the parser that
understands that lives in src/lib/envstore.py, spliced in above this file.
Values still reach the child as literal strings — nothing here is eval'd or
expanded, so a secret full of shell metacharacters cannot break or inject
anything.

Best effort by construction: a missing, unreadable or half-corrupt store
costs the keys it holds, never the session. The exec at the bottom is the only
step allowed to fail.
"""
# The library above already imported os and json; only what it does not is
# imported here.
import pwd
import shutil
import subprocess
import sys


def load_into(environ, path, skip=()):
    for key, value in load(path):
        if key in skip:
            continue
        environ[key] = value


def main(argv):
    if not argv:
        sys.stderr.write("agent-box-env-exec: nothing to exec\n")
        return 2
    home = os.path.expanduser("~")
    config = os.path.join(home, ".config", "agent-box")

    # Find the two session-start helpers BEFORE the env store and the profile
    # load: either may set PATH, and a PATH without the runtime bin would
    # hide them. A missing resolver fails silently - "@self" then mutes
    # nobody, and a session receives (and the box eyes-reacts to) its own
    # comments - so look them up with the PATH the unit gave us. The
    # helpers still RUN below, after the load, because they need the token.
    # The load can also ADD them (a launcher that inherited a narrow PATH),
    # so a helper missing now is looked up again after the load.
    resolver = shutil.which("agent-box-webhook-self")
    sweeper = shutil.which("agent-box-webhook-backfill")
    # The secret CLI too: a profile that sets PATH=/usr/bin:/bin would hide
    # it, the guard below would skip the strip, and the harness would keep
    # stale protected values from the files above. Looked up again after the
    # load only as a fallback.
    secret_cli = shutil.which("agent-box-secret")

    # Captured before the env store and profile loads below can touch
    # os.environ, not read back out of it afterwards: a profile is user-
    # writable content (issue #321 - "every other key becomes session
    # environment"), and `AGENT_BOX_SECRET_SOCKET=` in one would otherwise
    # turn this session's own secret stripping off from inside the very
    # file it is supposed to protect.
    secret_socket = os.environ.get("AGENT_BOX_SECRET_SOCKET")
    if not secret_socket:
        # Enabling custody on a box whose agent unit is already running
        # writes the socket into the unit's env file, but a running
        # supervisor (and its tmux server) keeps the environment it started
        # with, and restarting the unit would end every session. The file
        # is root-owned, so read it afresh at each spawn instead: new
        # sessions are protected at once, running ones are untouched.
        unit_env = os.environ.get("AGENT_BOX_UNIT_ENV_FILE") or os.path.join(
            "/etc/agent-box/units", f"{pwd.getpwuid(os.getuid()).pw_name}.env"
        )
        secret_socket = dict(load(unit_env)).get("AGENT_BOX_SECRET_SOCKET")

    # The per-user secrets file the settings page and `agent-box-session env`
    # manage.
    load_into(os.environ, os.path.join(config, "env"))

    # The agent profile's own environment (issue #321), on top of the file
    # above: every key in profiles/<name>.env that is not one of the reserved
    # LAUNCH keys agent-box-profile turns into harness arguments. The
    # supervisor passes the name through the tmux session environment, so this
    # applies at every spawn — an edited profile reaches the session on its
    # next restart, exactly like the file above.
    #
    # Convenience, NOT isolation: this process's environment is readable
    # through /proc/<pid>/environ by every other session of this user (issue
    # #135, wiki Users-vs-Sessions), so a secret in a profile is a secret all
    # of them have. What a profile buys is that sessions started with OTHER
    # profiles do not get it handed to them, not that they cannot reach it.
    profile = os.environ.get("AGENT_BOX_PROFILE", "")
    # The profile's own harness-environment names, kept for the strip below:
    # a name that is ALSO a broker secret never reaches the assistant, and
    # that is said once at start rather than discovered as a missing key.
    profile_keys = set()
    if profile and all(
        char.isascii() and (char.isalnum() or char in "_-") for char in profile
    ):
        profile_keys = {
            key for key, _ in load(
                os.path.join(config, "profiles", f"{profile}.env"))
            if key not in PROFILE_RESERVED
        }
        load_into(
            os.environ,
            os.path.join(config, "profiles", f"{profile}.env"),
            skip=PROFILE_RESERVED,
        )

    # Secret custody (issue #922): a box with the broker enabled strips every
    # name IT knows about for THIS session's own scope from the environment,
    # regardless of which file above set it (a legacy copy in the env store
    # or a profile is not migrated away by this alone - see agent-box-
    # secret's migrate verb). There is no separate global scope to query on
    # top of it: a session with no profile resolves to the box's current
    # default profile, exactly like `agent-box-secret` itself does with no
    # --profile (lib/secret-protocol.py's resolve_profile - deprecating the
    # old global bucket outright, 2026-11-13). EVERY name `list` returns is
    # stripped, tombstoned ones included: a tombstone exists precisely so a
    # retired name does not reappear from a stale legacy copy (Store.
    # remove's own docstring), and stripping only "configured" names would
    # defeat that the moment someone ran `agent-box-secret remove`. Absent,
    # not a placeholder: a nonempty value in an auth variable such as
    # ANTHROPIC_API_KEY can make a harness think it is already signed in and
    # then fail on the first call with a confusing error (issue #922
    # thread).
    #
    # A box with secrets disabled has no AGENT_BOX_SECRET_SOCKET, so this
    # whole block is a no-op - existing launches are unaffected by
    # construction. Failure here (no CLI, no default profile, broker
    # unreachable, a slow or corrupt reply) is silent and leaves the
    # environment exactly as the loads above left it: this is the same
    # best-effort posture the rest of this file documents ("a missing,
    # unreadable or half-corrupt store costs the keys it holds, never the
    # session"), applied to the one query that can also fail. There is no
    # stronger guarantee to fall back on without making a hung or
    # restarting broker block every session on this user's box from
    # starting at all.
    secret_cli = secret_cli or shutil.which("agent-box-secret")
    if secret_socket:
        # An empty AGENT_BOX_SECRET_SOCKET= in a file above must not reach
        # the harness: put the unit's own value back.
        os.environ["AGENT_BOX_SECRET_SOCKET"] = secret_socket
    if secret_cli and secret_socket:
        env = dict(os.environ, AGENT_BOX_SECRET_SOCKET=secret_socket)
        query = ["--json"]
        if profile:
            query += ["--profile", profile]
        query.append("list")
        try:
            result = subprocess.run(
                [secret_cli, *query],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, timeout=10, env=env,
            )
        except (OSError, subprocess.TimeoutExpired):
            result = None
        if result is not None and result.returncode == 0:
            try:
                payload = json.loads(result.stdout)
            except ValueError:
                payload = None
            if payload is not None:
                for item in payload.get("secrets", []):
                    if item["name"] in profile_keys:
                        sys.stderr.write(
                            "agent-box: %s is a secret of profile %s AND a "
                            "harness setting in its profile file; the secret "
                            "wins and the assistant is started without it "
                            "(agent-box-profile rm %s %s, or pick another "
                            "name).\n" % (item["name"], profile, profile,
                                          item["name"]))
                    os.environ.pop(item["name"], None)

    # A Defang access token is minted for one fixed workspace. v3.15.5
    # rejects a conflicting DEFANG_WORKSPACE instead of silently deploying
    # elsewhere, so let the token carry its own workspace whenever both a
    # box-wide setting and a profile overlay leave the two keys present.
    if os.environ.get("DEFANG_ACCESS_TOKEN"):
        os.environ.pop("DEFANG_WORKSPACE", None)

    resolver = resolver or shutil.which("agent-box-webhook-self")
    sweeper = sweeper or shutil.which("agent-box-webhook-backfill")

    # The GitHub login this box acts as, for local-webhook's "@self" sender
    # mute (issue #261). Resolved HERE because this is the one process that
    # holds the token: the loop above just set it, and the identity is a
    # property of that token, not of the deployment. A value the env store set
    # wins (the resolver echoes it straight back); otherwise the resolver
    # answers from its cache, and only calls GitHub when the token changed.
    # --throttled because this runs at EVERY session start: one failed lookup
    # per token per hour is enough. It bounds how OFTEN the resolver calls
    # GitHub, though, not how long one call may take, so the timeout below is
    # what actually keeps a session from waiting on the network: a box whose
    # DNS or egress is broken must still start its sessions. Best effort — no
    # token, no network, no resolver or a slow one leaves the key unset, which
    # is what a box that writes nothing to GitHub wants anyway.
    if resolver:
        try:
            result = subprocess.run(
                [resolver, "--throttled"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=10,
            )
            login = result.stdout.strip() if result.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            login = ""
        if login:
            os.environ["LOCAL_WEBHOOK_SELF"] = login

    # The other half of issue #605. A webhook delivery is fire-and-forget:
    # everything GitHub tried to hand this box while its front door was down
    # is lost, and no sender retries - so an outage ends in permanent loss
    # that the waiting session reads as a quiet repo. An outage also almost
    # always ends in a restart or a reboot, which restarts this box's
    # sessions, so session start is exactly when to ask GitHub what it could
    # not deliver. It has to happen HERE for the same reason the login above
    # does: the token lives in the env store and only this process holds it.
    #
    # --throttled makes it a no-op when a sweep ran in the last quarter hour,
    # so a reboot that starts five sessions still calls GitHub once (the
    # sweeper also holds a lock, for the five that start in the same second),
    # and it stays silent on a box with no token, no gh or no network.
    #
    # Backgrounded, because a session start must not wait on the network:
    # `sh -c '... &'` forks the sweep off and exits at once, so waiting for
    # the sh costs nothing and leaves no unreaped child in the agent's
    # process table. Setting AGENT_BOX_WEBHOOK_BACKFILL to 0 in the env store
    # turns it off, which is a per-user preference and so deliberately not a
    # module option. (Spelled that way round on purpose: `<NAME>=` in any
    # rendered payload, comment included, is what backend-parity reads as a
    # backend SUPPLYING the name, and neither backend supplies this one.)
    if sweeper and os.environ.get("AGENT_BOX_WEBHOOK_BACKFILL", "1") != "0":
        try:
            subprocess.run(
                ["sh", "-c", 'exec "$0" --throttled >/dev/null 2>&1 &',
                 sweeper],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass

    try:
        os.execvp(argv[0], argv)
    except OSError as error:
        sys.stderr.write(f"agent-box-env-exec: cannot exec {argv[0]}: {error}\n")
        return 127


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
