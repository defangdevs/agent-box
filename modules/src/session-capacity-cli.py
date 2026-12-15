import json as capacity_json
import sys


def capacity_main():
    if len(sys.argv) < 3:
        print("usage: agent-box-session-capacity "
              "check|spawn|hibernate-candidate|hibernate-verify REGISTRY [ARGS...]",
              file=sys.stderr)
        return 2
    try:
        with open(sys.argv[2], encoding="utf-8") as handle:
            sessions = capacity_json.load(handle)["sessions"]
    except FileNotFoundError:
        # No registry yet — first boot, before the supervisor's own seed
        # has run — is zero pending sessions, not an error. A read-only
        # capacity check must never be what CREATES the registry: a file
        # this call conjured up "exists" for the seed that runs after it,
        # and a seed never overwrites an existing file (issue #59), so the
        # NixOS-declared sessions would silently never get seeded.
        sessions = {}
    command = sys.argv[1]
    try:
        if command == "archived":
            for archived_name in archived_sessions(sessions):
                print(archived_name)
            return 0
        if command == "archived-delist":
            # May this archived session be removed instead of parked? Exit 0
            # means yes. Re-probes from scratch: the caller acts on the answer
            # at once, and `rm` is not something `restart` can take back.
            if len(sys.argv) != 4:
                print("usage: agent-box-session-capacity archived-delist REGISTRY NAME",
                      file=sys.stderr)
                return 2
            try:
                archived_live = capacity_live_checked()
                archived_ok = archived_delistable(
                    sys.argv[3], sessions.get(sys.argv[3]), archived_live)
            except (SessionCapacityError, SessionHibernationError, OSError):
                return 1
            return 0 if archived_ok else 1
        if command == "archived-removable":
            # Second look at a session the supervisor has already parked for
            # an archive: exit 0 means it may be removed now (#1170).
            if len(sys.argv) != 4:
                print("usage: agent-box-session-capacity archived-removable REGISTRY NAME",
                      file=sys.stderr)
                return 2
            return 0 if archived_removable(
                sys.argv[3], sessions.get(sys.argv[3])) else 1
        if command == "hibernate-candidate":
            result = hibernation_candidate(sessions, excludes=sys.argv[3:])
            if result is None:
                return 1
            print(capacity_json.dumps(result))
            return 0
        if command == "hibernate-verify":
            if len(sys.argv) != 5:
                print("usage: agent-box-session-capacity hibernate-verify REGISTRY NAME TOKEN",
                      file=sys.stderr)
                return 2
            result = hibernation_candidate(
                sessions, name=sys.argv[3], token=sys.argv[4])
            if result is None:
                return 1
            print(capacity_json.dumps(result))
            return 0
        if command == "hibernate-quiet":
            # Has native input or routing state moved since verification?
            # Exit 1 means yes: the caller must not leave the session parked.
            if len(sys.argv) != 5:
                print("usage: agent-box-session-capacity hibernate-quiet REGISTRY NAME QUIET",
                      file=sys.stderr)
                return 2
            result = hibernation_candidate(
                sessions, name=sys.argv[3], quiet=sys.argv[4])
            return 1 if result is None else 0
        if command == "finish-state":
            # May a session that ran `finish` be removed yet? See
            # finish_state(): idle, busy, input or unknown on stdout.
            if len(sys.argv) != 5:
                print("usage: agent-box-session-capacity finish-state REGISTRY NAME SINCE",
                      file=sys.stderr)
                return 2
            try:
                since = float(sys.argv[4])
            except ValueError:
                print("finish-state: SINCE must be epoch seconds", file=sys.stderr)
                return 2
            print(finish_state(sys.argv[3], sessions.get(sys.argv[3]), since))
            return 0
        if command not in ("check", "spawn"):
            print("unknown capacity command: %s" % command, file=sys.stderr)
            return 2
        result = capacity_check(sessions, sys.argv[3:],
                                spawning=command == "spawn")
        print(capacity_json.dumps(result))
        return 0
    except SessionHibernationError as exc:
        print("Cannot inspect session quiescence: %s" % exc, file=sys.stderr)
        return 75
    except SessionCapacityError as exc:
        print(str(exc), file=sys.stderr)
        return 75
    except (OSError, ValueError, KeyError,
            capacity_subprocess.TimeoutExpired) as exc:
        print("Cannot check session capacity: %s" % exc, file=sys.stderr)
        return 75


if __name__ == "__main__":
    sys.exit(capacity_main())
