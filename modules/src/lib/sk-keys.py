# Client for the security-key agent's control socket (issue #1117).
#
# Included into settings-daemon.py. Keep every name sk_-prefixed: the daemon
# is a large stdlib-only program. The agent (modules/src/sk-agent.py) runs as
# its own unprivileged user and owns the key store; this process, which runs
# as the box user, can only ask it to list, enroll or delete keys.

SK_CONTROL_SOCK = os.environ.get("AGENT_BOX_SK_CONTROL") or (
    os.path.join(os.environ["AGENT_BOX_SK_DIR"], "control.sock")
    if os.environ.get("AGENT_BOX_SK_DIR")
    else "/run/agent-box-sk/%s/control.sock" % USER)


def sk_control(message):
    """One request to the running agent; None when it is not reachable."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(5)
            conn.connect(SK_CONTROL_SOCK)
            conn.sendall(json.dumps(message).encode() + b"\n")
            data = b""
            while b"\n" not in data and len(data) < 1 << 20:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
        reply = json.loads(data.split(b"\n")[0])
        return reply if isinstance(reply, dict) else None
    except (OSError, ValueError):
        return None


def sk_list():
    """The enrolled keys, or None when the agent is not reachable."""
    reply = sk_control({"op": "list"})
    if not reply or not reply.get("ok"):
        return None
    return [k for k in reply.get("keys", []) if isinstance(k, dict)
            and all(isinstance(k.get(f), str) for f in
                    ("id", "label", "rp_id", "authorized_key"))]
