"""Optional per-user SimpleX Chat runtime for agent-box (issue #1237, slice a).

This slice installs the pinned official `simplex-chat` binary on demand, pairs
ONE owner contact through a one-time invitation link, pins that contact's
numeric id, and supervises the daemon so that every other contact is refused.
Routing messages to sessions, replies, voice notes and files come later
(slices b and c); until then an owner message is dropped, never stored.
"""

import base64
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen

VERSION = "v7.1.7"
# One checksum-pinned asset per architecture. The ubuntu-22_04 build has the
# older glibc, so it runs on every distro image agent-box ships.
ASSETS = {
    "x86_64": ("simplex-chat-ubuntu-22_04-x86_64",
               "5704a2ddaeb2431c554c53301f8d6c740dfb8332a86eec4b59e0d47f979fd64a"),
    "aarch64": ("simplex-chat-ubuntu-22_04-aarch64",
                "761383d4ffaf11f16686234a5069ba5e912669dc345b43ae3175414493ddfa74"),
}
MAX_BINARY = 200_000_000
HOME = Path.home()
RUNTIME = HOME / ".local/share/simplex-chat"
BINARY = RUNTIME / "simplex-chat"
STATE = HOME / ".local/state/simplex-chat"
DB_PREFIX = STATE / "db" / "chat"
OWNER = STATE / "owner.json"
READY = STATE / "ready"
PIDFILE = STATE / "daemon.pid"
PAIR_TIMEOUT = 600
STOP_TIMEOUT = 15


def port():
    """Loopback WebSocket port: AGENT_BOX_SIMPLEX_PORT, else one per Linux user."""
    raw = os.environ.get("AGENT_BOX_SIMPLEX_PORT", "")
    if raw.isdigit() and 1024 <= int(raw) <= 65535:
        return int(raw)
    return 40000 + os.getuid() % 10000


def private_dir(path):
    if path.is_symlink():
        raise RuntimeError("SimpleX directory cannot be a symlink")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)


def write_private(path, text):
    pending = path.with_name(path.name + ".pending")
    pending.write_text(text)
    pending.chmod(0o600)
    pending.replace(path)


# ------------------------------------------------------------------ install

def asset():
    machine = platform.machine()
    if machine not in ASSETS:
        raise RuntimeError("SimpleX has no pinned build for " + machine)
    return ASSETS[machine]


def runtime_matches():
    try:
        return hashlib.sha256(BINARY.read_bytes()).hexdigest() == asset()[1]
    except OSError:
        return False


def install():
    if RUNTIME.is_symlink():
        raise RuntimeError("SimpleX runtime cannot be a symlink")
    if runtime_matches():
        return
    name, expected = asset()
    private_dir(RUNTIME)
    url = "https://github.com/simplex-chat/simplex-chat/releases/download/%s/%s" % (VERSION, name)
    print("Downloading SimpleX Chat %s (about 100 MB)." % VERSION, flush=True)
    digest = hashlib.sha256()
    with tempfile.NamedTemporaryFile(dir=RUNTIME, prefix="download-", delete=False) as out:
        try:
            with urlopen(url, timeout=60) as response:
                size = 0
                while True:
                    chunk = response.read(1 << 20)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_BINARY:
                        raise RuntimeError("SimpleX download is larger than expected")
                    digest.update(chunk)
                    out.write(chunk)
            if digest.hexdigest() != expected:
                raise RuntimeError("SimpleX binary integrity check failed")
            os.chmod(out.name, 0o700)
            os.replace(out.name, BINARY)
        finally:
            Path(out.name).unlink(missing_ok=True)


# --------------------------------------------------------- WebSocket client
#
# simplex-chat -p PORT serves its chat API over a plain WebSocket on
# 127.0.0.1. The client below is the smallest one that API needs: text frames
# only, client frames masked, no fragmentation.

class Socket:
    def __init__(self, wsport, timeout=5):
        self.sock = socket.create_connection(("127.0.0.1", wsport), timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(("GET / HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nUpgrade: websocket\r\n"
                           "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
                           "Sec-WebSocket-Version: 13\r\n\r\n" % (wsport, key)).encode())
        head = b""
        while b"\r\n\r\n" not in head:
            head += self.read(1)
            if len(head) > 8192:
                raise RuntimeError("SimpleX WebSocket handshake too long")
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise RuntimeError("SimpleX WebSocket handshake refused")
        self.counter = 0

    def read(self, count):
        data = b""
        while len(data) < count:
            chunk = self.sock.recv(count - len(data))
            if not chunk:
                raise EOFError("SimpleX WebSocket closed")
            data += chunk
        return data

    def send(self, command):
        self.counter += 1
        body = json.dumps({"corrId": str(self.counter), "cmd": command}).encode()
        mask = os.urandom(4)
        if len(body) < 126:
            head = bytes([0x81, 0x80 | len(body)])
        else:
            head = bytes([0x81, 0x80 | 126]) + struct.pack(">H", len(body))
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(body)))
        return str(self.counter)

    def receive(self):
        """The next JSON message from the daemon (socket timeout applies)."""
        while True:
            head = self.read(2)
            opcode, length = head[0] & 15, head[1] & 127
            if length == 126:
                length = struct.unpack(">H", self.read(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self.read(8))[0]
            if length > 16_000_000:
                raise RuntimeError("SimpleX WebSocket frame is too large")
            payload = self.read(length)
            if opcode == 8:
                raise EOFError("SimpleX WebSocket closed")
            if opcode == 1:
                return json.loads(payload.decode())

    def close(self):
        self.sock.close()


# ------------------------------------------------------------------- policy

def read_owner():
    """The pinned owner contact id, or None."""
    try:
        value = json.loads(OWNER.read_text()).get("contact_id")
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def decide(event, owner):
    """What to do with one daemon event, given the pinned OWNER id (or None
    while pairing). Pure, so the trust boundary can be tested without a daemon.

    Returns ("pin", id), ("delete", id), ("group", id) or None. A contact is
    pinned by its numeric id: display names are not unique. With an owner pinned,
    every other contact is deleted and every group invitation is refused."""
    resp = event.get("resp") if isinstance(event, dict) else None
    if not isinstance(resp, dict):
        return None
    kind = resp.get("type")
    if kind == "contactConnected":
        contact = resp.get("contact")
        cid = contact.get("contactId") if isinstance(contact, dict) else None
        if not isinstance(cid, int) or isinstance(cid, bool):
            return None
        if owner is None:
            return ("pin", cid)
        return None if cid == owner else ("delete", cid)
    if kind in ("receivedGroupInvitation", "groupInvitation"):
        group = resp.get("groupInfo")
        gid = group.get("groupId") if isinstance(group, dict) else None
        return ("group", gid) if isinstance(gid, int) and not isinstance(gid, bool) else None
    return None


def apply(ws, action):
    if action is None:
        return
    verb, ident = action
    if verb == "delete":
        ws.send("/_delete @%d full notify=off" % ident)
    elif verb == "group":
        ws.send("/_delete #%d" % ident)


# ------------------------------------------------------------------- daemon

def daemon_pid():
    """The running daemon's pid, or None. The pid file is only believed when
    that process really is our pinned binary."""
    try:
        pid = int(PIDFILE.read_text())
        cmdline = Path("/proc/%d/cmdline" % pid).read_bytes().split(b"\0")
    except (OSError, ValueError):
        return None
    return pid if cmdline and cmdline[0] == str(BINARY).encode() else None


def start_daemon():
    if daemon_pid():
        return
    private_dir(STATE)
    private_dir(DB_PREFIX.parent)
    log = open(STATE / "daemon.log", "ab")
    os.chmod(STATE / "daemon.log", 0o600)
    proc = subprocess.Popen(
        [str(BINARY), "-d", str(DB_PREFIX), "-p", str(port()), "--user-display-name", "agent-box"],
        stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    write_private(PIDFILE, str(proc.pid))


def stop_daemon():
    pid = daemon_pid()
    if pid:
        os.kill(pid, 15)
        deadline = time.monotonic() + STOP_TIMEOUT
        while daemon_pid() and time.monotonic() < deadline:
            time.sleep(0.1)
        if daemon_pid():
            raise RuntimeError("SimpleX daemon did not stop; try again")
    PIDFILE.unlink(missing_ok=True)


def connect(timeout=60):
    deadline = time.monotonic() + timeout
    while True:
        try:
            return Socket(port())
        except (OSError, RuntimeError):
            if time.monotonic() >= deadline:
                raise RuntimeError("SimpleX daemon did not start; see " + str(STATE / "daemon.log"))
            time.sleep(1)


def invitation_link(ws):
    ident = ws.send("/c")
    while True:
        message = ws.receive()
        if message.get("corrId") != ident:
            continue
        resp = message.get("resp", {})
        link = resp.get("connLinkInvitation", {}).get("connFullLink") if resp.get("type") == "invitation" else None
        if not isinstance(link, str) or not link.startswith("simplex:/"):
            raise RuntimeError("SimpleX did not return an invitation link")
        return link


# ----------------------------------------------------------------- commands

def paired():
    return read_owner() is not None


def pair():
    """Print a one-time invitation, wait for the first contact, pin its id."""
    if paired():
        raise RuntimeError("SimpleX is already paired; unlink it first")
    install()
    start_daemon()
    ws = connect()
    try:
        link = invitation_link(ws)
        print("Open this link in SimpleX Chat (or paste it under Connect via link):\n\n" + link + "\n", flush=True)
        ws.sock.settimeout(5)
        deadline = time.monotonic() + PAIR_TIMEOUT
        while time.monotonic() < deadline:
            try:
                action = decide(ws.receive(), None)
            except socket.timeout:
                continue
            if action and action[0] == "pin":
                write_private(OWNER, json.dumps({"contact_id": action[1]}))
                write_private(READY, "1")
                print("SimpleX paired. Contact %d is the owner; every other contact is refused." % action[1])
                return
        raise RuntimeError("nobody accepted the invitation within %d minutes" % (PAIR_TIMEOUT // 60))
    finally:
        ws.close()
        stop_daemon()
        if not paired():
            # An unfinished pairing leaves no half-trusted contact behind.
            shutil.rmtree(STATE, ignore_errors=True)


def serve():
    """Run the daemon and enforce the owner boundary until stopped."""
    owner = read_owner()
    if owner is None:
        raise RuntimeError("SimpleX is not paired; run pair first")
    install()
    start_daemon()
    ws = connect()
    ws.sock.settimeout(30)
    ws.send("/contacts")
    try:
        while True:
            try:
                apply(ws, decide(ws.receive(), owner))
            except socket.timeout:
                if not daemon_pid():
                    raise RuntimeError("SimpleX daemon exited")
    finally:
        ws.close()
        stop_daemon()


def status():
    print(json.dumps({"installed": runtime_matches(), "paired": paired(),
                      "enabled": READY.is_file(), "running": daemon_pid() is not None,
                      "version": VERSION}))


def unlink():
    """Stop the daemon, then erase the keys and the database.

    The ready marker goes first so a supervisor does not restart the daemon;
    deleting the state only after the process is gone stops it writing the
    database back. The runtime binary stays, so pairing again needs no download."""
    if STATE.is_symlink():
        raise RuntimeError("SimpleX state cannot be a symlink")
    READY.unlink(missing_ok=True)
    stop_daemon()
    shutil.rmtree(STATE, ignore_errors=True)


def main():
    commands = {"install": install, "pair": pair, "serve": serve, "status": status, "unlink": unlink}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        raise RuntimeError("usage: agent-box-simplex install|pair|serve|status|unlink")
    commands[sys.argv[1]]()


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, EOFError, subprocess.SubprocessError) as error:
        print("agent-box-simplex: " + str(error), file=sys.stderr)
        sys.exit(1)
