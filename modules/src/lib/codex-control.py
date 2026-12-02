# Bounded client for a RUNNING Codex app-server daemon's control socket.
#
# Included verbatim into settings-daemon.py (Remote Control pairing, #780) and
# conversation-cli.py (read-only thread discovery, #974), so the WebSocket
# framing and the handshake exist once. Stdlib only. The including file must
# already import base64, json, os, secrets, socket and time.
#
# Every name is codexctl_-prefixed: the settings daemon is a large program and
# a collision there is hard to diagnose.
#
# This client never STARTS anything. codexctl_daemon_socket() reads the
# output of `codex app-server daemon version`, which reports on a daemon and
# starts none; a caller that finds no running daemon reports that, and must
# not fall back to launching a second app-server.

CODEXCTL_FRAME_MAX = 4 * 1024 * 1024


class CodexControlError(Exception):
    """A control-socket call that failed. The message is NOT redacted:
    callers that show it to a person (the settings page) redact it first."""


class CodexControlRpcError(CodexControlError):
    """The daemon answered the request with a JSON-RPC error. The
    connection is still usable, unlike after any other CodexControlError."""


def _codexctl_recv_exact(sock, count, arm=None):
    buf = b""
    while len(buf) < count:
        if arm is not None:
            arm()
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise CodexControlError("control socket closed")
        buf += chunk
    return buf


def codexctl_ws_send(sock, data, opcode=1):
    data = data.encode("utf-8") if isinstance(data, str) else data
    size = len(data)
    head = bytes([0x80 | opcode])
    if size < 126:
        head += bytes([0x80 | size])
    elif size < 65536:
        head += bytes([0x80 | 126]) + size.to_bytes(2, "big")
    else:
        head += bytes([0x80 | 127]) + size.to_bytes(8, "big")
    mask = secrets.token_bytes(4)
    sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))


def codexctl_ws_recv(sock, arm=None):
    """One complete text message; ping/pong/close handled on the way.

    `arm`, when given, runs before every socket read and write and raises
    once the caller's overall deadline has passed: a socket timeout bounds
    one blocking operation, so a daemon that pings forever and never
    answers would otherwise never reach the deadline."""
    message = b""
    while True:
        b0, b1 = _codexctl_recv_exact(sock, 2, arm)
        opcode, fin, size = b0 & 0x0F, b0 & 0x80, b1 & 0x7F
        if b1 & 0x80:
            raise CodexControlError("control socket sent a masked frame")
        if size == 126:
            size = int.from_bytes(_codexctl_recv_exact(sock, 2, arm), "big")
        elif size == 127:
            size = int.from_bytes(_codexctl_recv_exact(sock, 8, arm), "big")
        if size > CODEXCTL_FRAME_MAX or len(message) + size > CODEXCTL_FRAME_MAX:
            raise CodexControlError("control socket frame too large")
        data = _codexctl_recv_exact(sock, size, arm)
        if opcode == 8:
            raise CodexControlError("control socket closed")
        if opcode == 9:
            if arm is not None:
                arm()
            codexctl_ws_send(sock, data, opcode=10)
            continue
        if opcode == 10:
            continue
        message += data
        if fin:
            return message.decode("utf-8", "replace")


class CodexControlConnection:
    """One initialized connection with ONE overall deadline.

    Handshake as the daemon's own client does it: HTTP/1.1 Upgrade,
    initialize with experimentalApi, `initialized`, then requests. Every
    blocking step is bounded by the deadline given at construction, so a
    wedged daemon costs at most `timeout` seconds in total, not per call.
    """

    def __init__(self, socket_path, timeout=10, client_name="agent-box"):
        self.deadline = time.monotonic() + timeout
        self.next_id = 1
        self.conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.conn.settimeout(timeout)
        try:
            self.conn.connect(socket_path)
            key = base64.b64encode(secrets.token_bytes(16)).decode()
            self.conn.sendall((
                "GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
                "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n" % key).encode())
            buf = b""
            while b"\r\n\r\n" not in buf:
                self._arm()
                chunk = self.conn.recv(1024)
                if not chunk or len(buf) > 8192:
                    raise CodexControlError("control socket refused the upgrade")
                buf += chunk
            head, _, rest = buf.partition(b"\r\n\r\n")
            if b" 101" not in head.split(b"\r\n")[0] or rest:
                raise CodexControlError("control socket refused the upgrade")
            self.call("initialize", {
                "clientInfo": {"name": client_name, "version": "1"},
                "capabilities": {"experimentalApi": True}})
            codexctl_ws_send(self.conn, json.dumps(
                {"jsonrpc": "2.0", "method": "initialized"}))
        except BaseException:
            self.conn.close()
            raise

    def _arm(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise CodexControlError("timed out")
        self.conn.settimeout(left)

    def _arm_for(self, method):
        def arm():
            try:
                self._arm()
            except CodexControlError:
                raise CodexControlError("timed out waiting for " + method)
        return arm

    def call(self, method, params=None):
        ident = self.next_id
        self.next_id += 1
        request = {"jsonrpc": "2.0", "id": ident, "method": method}
        if params is not None:
            request["params"] = params
        self._arm()
        codexctl_ws_send(self.conn, json.dumps(request))
        while True:
            try:
                self._arm()
            except CodexControlError:
                raise CodexControlError("timed out waiting for " + method)
            reply = json.loads(codexctl_ws_recv(self.conn, self._arm_for(method)))
            if not isinstance(reply, dict) or reply.get("id") != ident:
                continue    # a notification, not our answer
            if "error" in reply:
                detail = reply["error"]
                if isinstance(detail, dict):
                    detail = detail.get("message")
                raise CodexControlRpcError(str(detail) if detail else "request failed")
            return reply.get("result")

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def codexctl_daemon_info(stdout):
    """Parse `codex app-server daemon version` output: the last line's JSON
    object, or None."""
    try:
        info = json.loads((stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None
    return info if isinstance(info, dict) else None


def codexctl_daemon_socket(stdout):
    """The running daemon's control socket path from that output, or None.
    A stopped daemon, a missing socket or unparseable output all answer None:
    nothing here starts one."""
    info = codexctl_daemon_info(stdout)
    if info is None:
        return None
    path = info.get("socketPath")
    if (isinstance(path, str) and info.get("status") == "running"
            and os.path.exists(path)):
        return path
    return None
