"""agent-box-sk-agent: an ssh-agent whose signatures come from a browser.

Issue #1117. The agent holds no private key. It lists enrolled WebAuthn
P-256 credentials as sk-ecdsa-sha2-nistp256@openssh.com identities and, for a
SSH userauth sign request, hands the payload to a browser as a WebAuthn
challenge. The browser's assertion is turned into OpenSSH's
webauthn-sk-ecdsa-sha2-nistp256@openssh.com signature (PROTOCOL.u2f), which
stock sshd verifies.

This file is the protocol core: wire parsing, the userauth gate, signature
conversion, and a small socket server with a pluggable "asker". The browser
transport lives in the settings daemon.
"""

import base64
import hashlib
import json
import os
import pwd
import re
import secrets
import select
import socket
import struct
import threading
import time

SK_TYPE = b"sk-ecdsa-sha2-nistp256@openssh.com"
WEBAUTHN_SIG = b"webauthn-sk-ecdsa-sha2-nistp256@openssh.com"

AGENT_FAILURE = 5
AGENT_SUCCESS = 6
REQUEST_IDENTITIES = 11
IDENTITIES_ANSWER = 12
SIGN_REQUEST = 13
SIGN_RESPONSE = 14
EXTENSION = 27
USERAUTH_REQUEST = 50
MAX_MESSAGE = 262144
MAX_STRING = 65536

SESSION_BIND = b"session-bind@openssh.com"


class ProtocolError(Exception):
    pass


def pack_string(data):
    return struct.pack(">I", len(data)) + data


def pack_mpint(value):
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    if raw and raw[0] & 0x80:
        raw = b"\0" + raw
    return pack_string(raw)


class Reader:
    def __init__(self, data):
        self.data = data
        self.pos = 0

    def take(self, count):
        if count < 0 or self.pos + count > len(self.data):
            raise ProtocolError("truncated message")
        out = self.data[self.pos:self.pos + count]
        self.pos += count
        return out

    def byte(self):
        return self.take(1)[0]

    def u32(self):
        return struct.unpack(">I", self.take(4))[0]

    def string(self):
        size = self.u32()
        if size > MAX_STRING:
            raise ProtocolError("string too long")
        return self.take(size)

    def done(self):
        return self.pos == len(self.data)


def public_blob(point, application):
    """The authorized_keys blob of an sk-ecdsa key (point is 65 bytes)."""
    if len(point) != 65 or point[0] != 4:
        raise ValueError("expected an uncompressed P-256 point")
    return (pack_string(SK_TYPE) + pack_string(b"nistp256")
            + pack_string(point) + pack_string(application))


def authorized_keys_line(point, application, label):
    blob = public_blob(point, application)
    return "%s %s %s" % (SK_TYPE.decode(), base64.b64encode(blob).decode(),
                         label)


def spki_point(spki):
    """The uncompressed point from a P-256 SubjectPublicKeyInfo DER."""
    point = spki[-65:]
    if len(spki) < 65 or point[0] != 4:
        raise ValueError("not a P-256 SubjectPublicKeyInfo")
    return point


def der_ecdsa_to_rs(der):
    """(r, s) integers from a DER ECDSA-Sig-Value."""
    def length(buf, pos):
        if pos >= len(buf):
            raise ValueError("truncated DER")
        first = buf[pos]
        if first < 0x80:
            return first, pos + 1
        count = first & 0x7F
        if count == 0 or count > 2:
            raise ValueError("bad DER length")
        return int.from_bytes(buf[pos + 1:pos + 1 + count], "big"), \
            pos + 1 + count

    if not der or der[0] != 0x30:
        raise ValueError("not a DER sequence")
    total, pos = length(der, 1)
    if pos + total != len(der):
        raise ValueError("bad DER sequence length")
    values = []
    for _ in range(2):
        if pos >= len(der) or der[pos] != 0x02:
            raise ValueError("expected a DER integer")
        size, pos = length(der, pos + 1)
        if pos + size > len(der):
            raise ValueError("truncated DER integer")
        values.append(int.from_bytes(der[pos:pos + size], "big"))
        pos += size
    if pos != len(der):
        raise ValueError("trailing DER bytes")
    return tuple(values)


def parse_userauth(payload):
    """Parse the data ssh asks an agent to sign, or raise ProtocolError.

    Only an SSH userauth request for the publickey method passes. That keeps
    the agent from signing arbitrary data (for example ssh-keygen -Y sign).
    """
    rd = Reader(payload)
    session_id = rd.string()
    if rd.byte() != USERAUTH_REQUEST:
        raise ProtocolError("not a userauth request")
    user = rd.string()
    service = rd.string()
    method = rd.string()
    if method != b"publickey" and method != b"publickey-hostbound-v00@openssh.com":
        raise ProtocolError("not publickey authentication")
    if rd.byte() != 1:
        raise ProtocolError("not a signed publickey request")
    rd.string()  # algorithm name
    key_blob = rd.string()
    host_key = b""
    if method != b"publickey":
        host_key = rd.string()
    if not rd.done():
        raise ProtocolError("trailing userauth bytes")
    if service != b"ssh-connection":
        raise ProtocolError("unexpected service")
    # SHA-256, SHA-384 or SHA-512 exchange hash
    if len(session_id) not in (32, 48, 64):
        raise ProtocolError("unexpected session id length")
    return {"session_id": session_id, "user": user.decode("utf-8", "replace"),
            "key_blob": key_blob, "host_key": host_key}


def build_signature(assertion):
    """The webauthn sk-ecdsa signature blob from a browser assertion.

    assertion: authenticator_data, client_data_json, signature (DER), all
    bytes. The origin is taken from clientDataJSON exactly as written.
    """
    auth = assertion["authenticator_data"]
    client = assertion["client_data_json"]
    if len(auth) < 37:
        raise ValueError("authenticator data too short")
    r, s = der_ecdsa_to_rs(assertion["signature"])
    flags = auth[32]
    counter = auth[33:37]
    try:
        data = json.loads(client)
        if not isinstance(data, dict):
            raise ValueError("clientDataJSON is not an object")
        origin = data["origin"].encode()
    except (ValueError, KeyError, AttributeError, TypeError):
        raise ValueError("clientDataJSON has no origin")
    extensions = b""
    if flags & 0x80:
        extensions = auth[37:]
    inner = pack_mpint(r) + pack_mpint(s)
    body = (pack_string(WEBAUTHN_SIG) + pack_string(inner)
            + bytes([flags]) + counter + pack_string(origin)
            + pack_string(client) + pack_string(extensions))
    return body


def sign_response(signature_body):
    # sk signatures are flat: type string, then the fields, all inside the
    # single string of the agent's SIGN_RESPONSE.
    return bytes([SIGN_RESPONSE]) + pack_string(signature_body)


def challenge_b64url(payload):
    return base64.urlsafe_b64encode(payload).rstrip(b"=").decode()


class Agent:
    """Protocol handler. asker(request) -> assertion dict or None."""

    def __init__(self, keys, asker):
        # keys: list of {"point": bytes, "application": bytes, "label": str,
        #                "credential_id": bytes}
        self.keys = keys
        self.asker = asker

    def current_keys(self):
        return self.keys() if callable(self.keys) else self.keys

    def identities(self):
        keys = self.current_keys()
        out = bytes([IDENTITIES_ANSWER]) + struct.pack(">I", len(keys))
        for key in keys:
            out += pack_string(public_blob(key["point"], key["application"]))
            out += pack_string(key["label"].encode())
        return out

    def find(self, blob):
        for key in self.current_keys():
            if public_blob(key["point"], key["application"]) == blob:
                return key
        return None

    def handle(self, message, state):
        rd = Reader(message)
        kind = rd.byte()
        if kind == REQUEST_IDENTITIES:
            return self.identities()
        if kind == EXTENSION:
            name = rd.string()
            if name == SESSION_BIND:
                # Record the server host key for the prompt. The signature
                # proof is not checked: the agent only displays the key.
                state["host_key"] = rd.string()
                return bytes([AGENT_SUCCESS])
            return bytes([AGENT_FAILURE])
        if kind != SIGN_REQUEST:
            return bytes([AGENT_FAILURE])
        blob = rd.string()
        payload = rd.string()
        rd.u32()  # flags
        key = self.find(blob)
        if key is None:
            return bytes([AGENT_FAILURE])
        try:
            info = parse_userauth(payload)
        except ProtocolError:
            return bytes([AGENT_FAILURE])
        if info["key_blob"] != blob:
            return bytes([AGENT_FAILURE])
        host_key = info["host_key"] or state.get("host_key", b"")
        fingerprint = ""
        if host_key:
            fingerprint = "SHA256:" + base64.b64encode(
                hashlib.sha256(host_key).digest()).decode().rstrip("=")
        assertion = self.asker({
            "challenge": challenge_b64url(payload),
            "credential_id": base64.urlsafe_b64encode(
                key["credential_id"]).rstrip(b"=").decode(),
            "rp_id": key["application"].decode(),
            "user": info["user"],
            "host_fingerprint": fingerprint,
        })
        if not assertion:
            return bytes([AGENT_FAILURE])
        try:
            return sign_response(build_signature(assertion))
        except ValueError:
            return bytes([AGENT_FAILURE])


def serve_connection(agent, conn):
    state = {}
    try:
        while True:
            head = b""
            while len(head) < 4:
                chunk = conn.recv(4 - len(head))
                if not chunk:
                    return
                head += chunk
            size = struct.unpack(">I", head)[0]
            if size == 0 or size > MAX_MESSAGE:
                return
            body = b""
            while len(body) < size:
                chunk = conn.recv(size - len(body))
                if not chunk:
                    return
                body += chunk
            try:
                reply = agent.handle(body, state)
            except ProtocolError:
                reply = bytes([AGENT_FAILURE])
            conn.sendall(pack_string(reply))
    finally:
        conn.close()


def b64u_decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def b64u_encode(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


B64U_RE = re.compile(r"^[A-Za-z0-9_-]{1,2048}\Z")
RPID_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?\Z")
LABEL_RE = re.compile(r"^[A-Za-z0-9 ._@-]{1,64}\Z")
MAX_KEYS = 16
P256_SPKI_HEADER = bytes.fromhex(
    "3059301306072a8648ce3d020106082a8648ce3d030107034200")


def valid_entry(item):
    """A stored key the agent can offer: every field decodes and has shape."""
    if not isinstance(item, dict):
        return False
    if not all(isinstance(item.get(f), str)
               for f in ("id", "point", "rp_id", "label")):
        return False
    try:
        point = b64u_decode(item["point"])
        cred = b64u_decode(item["id"])
    except ValueError:
        return False
    # The label is checked against the enrollment contract: a lone surrogate
    # would pass every other check and then fail to encode, which would
    # close the connection before any key was listed.
    return (len(point) == 65 and point[0] == 4 and 1 <= len(cred) <= 1023
            and bool(RPID_RE.match(item["rp_id"]))
            and bool(LABEL_RE.match(item["label"])))


class StoreError(Exception):
    pass


class Store:
    """The enrolled keys, owned by this process's (unprivileged) user.

    Only public data lives here, but its integrity decides which identities
    are offered, so the user's sessions cannot write the file: they go
    through the control socket, which validates every field.
    """

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()

    def raw(self, strict=False):
        """The stored items; [] only when there is no file yet.

        Raises StoreError when a file exists but cannot be read or parsed,
        so a mutation never replaces an unreadable store with a new list.
        With strict set (every mutation) an entry that is not a well-formed
        key is an error too, so a save cannot drop it; display and the agent
        itself just skip such entries.
        """
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                items = json.load(handle)["keys"]
        except FileNotFoundError:
            return []
        except (OSError, ValueError, KeyError, TypeError):
            raise StoreError("key store unreadable")
        if not isinstance(items, list):
            raise StoreError("key store unreadable")
        good = [i for i in items if valid_entry(i)]
        if strict and len(good) != len(items):
            raise StoreError("key store unreadable")
        return good

    def keys(self):
        out = []
        try:
            items = self.raw()
        except StoreError:
            return []
        for item in items:
            try:
                out.append({
                    "point": b64u_decode(item["point"]),
                    "application": item["rp_id"].encode(),
                    "label": item["label"] or "key",
                    "credential_id": b64u_decode(item["id"]),
                })
            except ValueError:
                continue
        return out

    def listing(self):
        """Display list; raises StoreError when the store is unreadable."""
        out = []
        for item in self.raw():
            out.append({
                "id": item["id"], "label": item["label"],
                "rp_id": item["rp_id"],
                "authorized_key": authorized_keys_line(
                    b64u_decode(item["point"]), item["rp_id"].encode(),
                    item["label"]),
            })
        return out

    def save(self, items):
        """Replace the file atomically. A failure leaves the old file."""
        tmp = "%s.%d.tmp" % (self.path, os.getpid())
        try:
            os.makedirs(os.path.dirname(self.path), mode=0o700,
                        exist_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"keys": items}, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        except OSError as exc:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise StoreError("key store not writable") from exc

    def enroll(self, doc):
        """Validate and store one key. Returns (entry, error)."""
        cred = doc.get("credential_id")
        spki = doc.get("spki")
        rp_id = doc.get("rp_id")
        label = doc.get("label") or "security key"
        if not all(isinstance(v, str) for v in (cred, spki, rp_id, label)):
            return None, "bad request"
        if not (B64U_RE.match(cred) and B64U_RE.match(spki)
                and RPID_RE.match(rp_id) and LABEL_RE.match(label)):
            return None, "bad request"
        try:
            der = b64u_decode(spki)
        except ValueError:
            return None, "bad request"
        # The only SubjectPublicKeyInfo accepted: the fixed P-256 header
        # (id-ecPublicKey, prime256v1, BIT STRING of 66 bytes) and then an
        # uncompressed point. A credential id must decode and be a WebAuthn
        # length, or the agent could not offer the key.
        if len(der) != 91 or der[:26] != P256_SPKI_HEADER or der[26] != 4:
            return None, "not a P-256 key"
        try:
            cred_len = len(b64u_decode(cred))
        except ValueError:
            return None, "bad request"
        if not 1 <= cred_len <= 1023:
            return None, "bad request"
        with self.lock:
            try:
                items = self.raw(strict=True)
            except StoreError:
                return None, "key store unreadable"
            if any(i["id"] == cred for i in items):
                return None, "already enrolled"
            if len(items) >= MAX_KEYS:
                return None, "too many keys"
            entry = {"id": cred, "point": b64u_encode(der[-65:]),
                     "rp_id": rp_id, "label": label}
            items.append(entry)
            try:
                self.save(items)
            except StoreError:
                return None, "key store not writable"
        return entry, ""

    def delete(self, cred):
        with self.lock:
            try:
                items = self.raw(strict=True)
            except StoreError:
                return False
            rest = [i for i in items if i["id"] != cred]
            if len(rest) == len(items):
                return False
            self.save(rest)
        return True


class Broker:
    """Holds sign requests until the browser answers or the wait runs out."""

    def __init__(self, timeout=60.0):
        self.timeout = timeout
        self.cond = threading.Condition()
        self.pending = {}
        self.counter = 0
        # A restarted agent must not reuse an id a browser tab still holds.
        self.prefix = secrets.token_hex(6)

    def ask(self, request):
        with self.cond:
            self.counter += 1
            rid = "%s-%d" % (self.prefix, self.counter)
            deadline = time.monotonic() + self.timeout
            entry = {"request": dict(request, id=rid), "answer": None,
                     "done": False, "deadline": deadline}
            self.pending[rid] = entry
            while not entry["done"]:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self.cond.wait(left)
            self.pending.pop(rid, None)
            return entry["answer"]

    def list(self):
        with self.cond:
            now = time.monotonic()
            return [dict(e["request"],
                         expires_in=max(1, int(e["deadline"] - now)))
                    for e in self.pending.values()
                    if not e["done"] and e["deadline"] > now]

    def answer(self, rid, assertion):
        """assertion None is a denial. False for an unknown or late id."""
        if not isinstance(rid, str):
            return False
        with self.cond:
            entry = self.pending.get(rid)
            if (entry is None or entry["done"]
                    or entry["deadline"] <= time.monotonic()):
                return False
            entry["answer"] = assertion
            entry["done"] = True
            self.cond.notify_all()
            return True


def control_request(broker, store, message):
    op = message.get("op")
    if op == "pending":
        return {"ok": True, "pending": broker.list()}
    if op == "list":
        try:
            return {"ok": True, "keys": store.listing()}
        except StoreError:
            return {"ok": False, "reason": "key store unreadable"}
    if op == "enroll":
        entry, error = store.enroll(message)
        if entry is None:
            return {"ok": False, "reason": error}
        return {"ok": True, "authorized_key": authorized_keys_line(
            b64u_decode(entry["point"]), entry["rp_id"].encode(),
            entry["label"])}
    if op == "delete":
        cred = message.get("id")
        try:
            return {"ok": isinstance(cred, str) and store.delete(cred)}
        except StoreError:
            return {"ok": False, "reason": "key store not writable"}
    if op == "answer":
        rid = message.get("id")
        if message.get("deny"):
            return {"ok": broker.answer(rid, None)}
        try:
            assertion = {
                "authenticator_data": b64u_decode(
                    message["authenticator_data"]),
                "client_data_json": b64u_decode(message["client_data_json"]),
                "signature": b64u_decode(message["signature"]),
            }
        except (KeyError, ValueError, TypeError):
            return {"ok": False}
        return {"ok": broker.answer(rid, assertion)}
    return {"ok": False}


def peer_allowed(conn, allowed_uid):
    """Defense in depth behind the socket's own 0600 mode."""
    if allowed_uid is None:
        return True
    try:
        creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", creds)
    except OSError:
        return False
    return uid == allowed_uid


READ_ONLY_OPS = ("pending", "list")


def control_connection(broker, store, conn, allowed_uid):
    """Serve one control request. Returns False for a read-only one, so the
    idle timer does not count it as use of the agent."""
    try:
        if not peer_allowed(conn, allowed_uid):
            return
        data = b""
        while b"\n" not in data and len(data) < MAX_MESSAGE:
            chunk = conn.recv(65536)
            if not chunk:
                break
            data += chunk
        counts = True
        try:
            message = json.loads(data.split(b"\n")[0])
            reply = control_request(broker, store, message)
            # A poll that only reads state must not keep the agent alive:
            # a browser asks every couple of seconds, and the agent would
            # never reach its idle exit while a tab is open.
            counts = message.get("op") not in READ_ONLY_OPS
        except (ValueError, AttributeError):
            reply = {"ok": False}
        conn.sendall(json.dumps(reply).encode() + b"\n")
        return counts
    finally:
        conn.close()


def agent_connection(agent, conn, allowed_uid):
    if not peer_allowed(conn, allowed_uid):
        conn.close()
        return
    serve_connection(agent, conn)


def bind_unix(path):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    if os.path.exists(path):
        os.unlink(path)
    old = os.umask(0o177)
    try:
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(path)
    finally:
        os.umask(old)
    listener.listen(8)
    return listener


def inherited_sockets():
    """Sockets passed by systemd socket activation, by name."""
    try:
        if int(os.environ.get("LISTEN_PID", "0")) != os.getpid():
            return {}
        count = int(os.environ.get("LISTEN_FDS", "0"))
    except ValueError:
        return {}
    names = os.environ.get("LISTEN_FDNAMES", "").split(":")
    out = {}
    for index in range(count):
        name = names[index] if index < len(names) else str(index)
        out[name] = socket.socket(fileno=3 + index)
    return out


def allowed_uid_from_env():
    user = os.environ.get("AGENT_BOX_SK_USER")
    if not user:
        return None
    return pwd.getpwnam(user).pw_uid


class Activity:
    """Open connections and the time of the last one, for idle exit.

    Accepting a connection and deciding to exit take the same lock, so a
    connection is either registered before the exit decision or still
    waiting in the kernel queue, where systemd starts the agent again.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.open = 0
        self.last = time.monotonic()

    def leave(self, counts=True):
        with self.lock:
            self.open -= 1
            if counts:
                self.last = time.monotonic()

    def accept(self, listener):
        """Accept one connection and register it, or None if none waits."""
        with self.lock:
            try:
                conn, _ = listener.accept()
            except (BlockingIOError, InterruptedError):
                return None
            conn.setblocking(True)
            self.open += 1
            return conn

    def exit_if_idle(self, limit):
        with self.lock:
            if self.open == 0 and time.monotonic() - self.last >= limit:
                os._exit(0)


def idle_watch(activity, broker, store, idle_seconds, empty_seconds):
    """Exit when nothing has used the agent for a while.

    Only meaningful under socket activation, where systemd keeps the sockets
    and starts the agent again on the next connection. With no enrolled key
    the wait is short, so a user who never enrolls pays for the process only
    for the moments an ssh client asks it for its (empty) identity list.
    """
    while True:
        time.sleep(0.5)
        if broker.list():
            continue
        activity.exit_if_idle(idle_seconds if store.keys() else empty_seconds)


def env_seconds(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


def main():
    state = os.environ.get("STATE_DIRECTORY") or os.environ.get(
        "AGENT_BOX_SK_DIR") or os.path.join(
            os.path.expanduser("~"), ".local", "state", "agent-box", "sk")
    state = state.split(":")[0]
    store = Store(os.path.join(state, "keys.json"))
    broker = Broker()
    allowed = allowed_uid_from_env()
    agent = Agent([], broker.ask)
    agent.keys = store.keys  # re-read per request: enrollment is live
    socks = inherited_sockets()
    agent_listener = socks.get("agent") or bind_unix(
        os.path.join(state, "agent.sock"))
    control_listener = socks.get("control") or bind_unix(
        os.environ.get("AGENT_BOX_SK_CONTROL")
        or os.path.join(state, "control.sock"))
    activity = Activity()

    def accept_loop(listener, handler):
        listener.setblocking(False)
        while True:
            select.select([listener], [], [], 1.0)
            conn = activity.accept(listener)
            if conn is None:
                continue
            try:
                threading.Thread(target=tracked_run, args=(handler, conn),
                                 daemon=True).start()
            except RuntimeError:
                # No thread to spare (TasksMax): drop this connection, keep
                # accepting, and do not leave the open count raised.
                activity.leave()
                conn.close()

    def tracked_run(handler, conn):
        counts = True
        try:
            counts = handler(conn) is not False
        finally:
            activity.leave(counts)

    # Under socket activation systemd restarts the agent on demand, so it
    # may leave when idle; run by hand it stays until stopped.
    if socks:
        threading.Thread(
            target=idle_watch, daemon=True,
            args=(activity, broker, store,
                  env_seconds("AGENT_BOX_SK_IDLE_SECONDS", 60),
                  env_seconds("AGENT_BOX_SK_EMPTY_IDLE_SECONDS", 2))).start()
    threading.Thread(
        target=accept_loop, daemon=True,
        args=(control_listener, lambda c: control_connection(
            broker, store, c, allowed))).start()
    accept_loop(agent_listener, lambda c: agent_connection(agent, c, allowed))


if __name__ == "__main__":
    main()
