# Security-key store and agent control client (issue #1117).
#
# Included into settings-daemon.py. Keep every name sk_-prefixed: the daemon
# is a large stdlib-only program. The key store is read by agent-box-sk-agent
# (modules/src/sk-agent.py, load_keys), so keep the two formats in step.

SK_KEYS_PATH = os.environ.get("AGENT_BOX_SK_KEYS") or os.path.join(
    HOME_DIR, ".config", "agent-box", "sk-keys.json")
SK_CONTROL_SOCK = os.environ.get("AGENT_BOX_SK_CONTROL") or os.path.join(
    HOME_DIR, ".local", "state", "agent-box", "sk", "control.sock")
SK_TYPE = "sk-ecdsa-sha2-nistp256@openssh.com"
SK_B64U_RE = re.compile(r"^[A-Za-z0-9_-]{1,2048}\Z")
SK_RPID_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?\Z")
SK_LABEL_RE = re.compile(r"^[A-Za-z0-9 ._@-]{1,64}\Z")
SK_MAX_KEYS = 16


def sk_b64u_decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sk_b64u_encode(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def sk_string(raw):
    return struct.pack(">I", len(raw)) + raw


def sk_authorized_line(entry):
    """The authorized_keys line for one stored key."""
    point = sk_b64u_decode(entry["point"])
    blob = (sk_string(SK_TYPE.encode()) + sk_string(b"nistp256")
            + sk_string(point) + sk_string(entry["rp_id"].encode()))
    return "%s %s %s" % (SK_TYPE, base64.b64encode(blob).decode("ascii"),
                         entry["label"])


def sk_load():
    try:
        with open(SK_KEYS_PATH, "r", encoding="utf-8") as handle:
            keys = json.load(handle).get("keys", [])
    except (OSError, ValueError, AttributeError):
        return []
    return [k for k in keys if isinstance(k, dict)
            and all(isinstance(k.get(f), str) for f in
                    ("id", "point", "rp_id", "label"))]


def sk_save(keys):
    directory = os.path.dirname(SK_KEYS_PATH)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    tmp = "%s.%d.tmp" % (SK_KEYS_PATH, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"keys": keys}, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, SK_KEYS_PATH)


def sk_enroll(doc):
    """Validate an enrollment body and store it. Returns (entry, error)."""
    cred = doc.get("credential_id")
    spki = doc.get("spki")
    rp_id = doc.get("rp_id")
    label = (doc.get("label") or "security key")
    if not all(isinstance(v, str) for v in (cred, spki, rp_id, label)):
        return None, "bad request"
    if not (SK_B64U_RE.match(cred) and SK_B64U_RE.match(spki)
            and SK_RPID_RE.match(rp_id) and SK_LABEL_RE.match(label)):
        return None, "bad request"
    try:
        der = sk_b64u_decode(spki)
    except ValueError:
        return None, "bad request"
    point = der[-65:]
    # A P-256 SubjectPublicKeyInfo is 91 bytes and ends in the point.
    if len(der) != 91 or point[0] != 4:
        return None, "not a P-256 key"
    keys = sk_load()
    if any(k["id"] == cred for k in keys):
        return None, "already enrolled"
    if len(keys) >= SK_MAX_KEYS:
        return None, "too many keys"
    entry = {"id": cred, "point": sk_b64u_encode(point), "rp_id": rp_id,
             "label": label}
    keys.append(entry)
    sk_save(keys)
    return entry, ""


def sk_delete(cred):
    keys = sk_load()
    rest = [k for k in keys if k["id"] != cred]
    if len(rest) == len(keys):
        return False
    sk_save(rest)
    return True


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
        return json.loads(data.split(b"\n")[0])
    except (OSError, ValueError):
        return None
