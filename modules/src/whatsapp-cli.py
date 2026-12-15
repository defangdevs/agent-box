"""Optional per-user WhatsApp linked-device runtime for agent-box."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen


REV = "3b2255c613feb9151707b836634e0a32054f1ee7"
FILES = {
    "bridge.mjs": "d2339bf5f99e106c3f2314d772f31faa75cca701c8eeb34d3917ae66e7c0e715",
    "state.mjs": "51813c1008ee2b88399275f665176cf6f5161d22dcb4a5a523e4d63c7e05b7ad",
    "package.json": "8aa8c6f67f3fda36d1c745a1ba34b3b278bf98f3c21ca0dc80a92d4efc3ba15f",
    "package-lock.json": "90d22fc38b86ae7f3588505408e175e332145736a11b9da22c2dceb457747e21",
}
ROUTER_REV = REV
# local-router's single file, fetched with the bridge at the same REV. The
# route subcommand loads it from the runtime directory.
ROUTER_FILE = ("local-router/router.py", "3f4d198d031ff803cdadb36ada687bd7a26084b1acae9d6f5a7ea0ea4b4bc17f")
HOME = Path.home()
RUNTIME = HOME / ".local/share/local-whatsapp"
STATE = HOME / ".local/state/local-whatsapp"
READY = STATE / "ready"
NODE = HOME / ".nix-profile/bin/node"
NPM = HOME / ".nix-profile/bin/npm"
UNLINK_SETTLE = 2.5
UNLINK_TIMEOUT = 10
WORKER_SOURCE = "whatsapp"


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise RuntimeError("WhatsApp directory cannot be a symlink")
    path.chmod(0o700)


def ensure_node():
    if NODE.is_file() and NPM.is_file():
        return
    nix = (shutil.which("nix") or "/nix/var/nix/profiles/default/bin/nix")
    if not Path(nix).is_file():
        raise RuntimeError("Nix is unavailable; cannot install optional Node runtime")
    print("Installing optional Node runtime for WhatsApp; this may take a few minutes.", flush=True)
    # No --profile: passing ~/.nix-profile makes Nix treat it as a profile
    # base name and detaches it from the state-dir profile (issue #1182).
    # Same lock as harness installs and the profile repair in
    # lib/agents.sh, so the repair cannot swap the profile under this add.
    lock_path = HOME / ".local/state/agent-box/jit/install.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if NODE.is_file() and NPM.is_file():
            return
        subprocess.run([nix, "profile", "add", "nixpkgs#nodejs_22"],
                       check=True, timeout=900)
    if not NODE.is_file() or not NPM.is_file():
        raise RuntimeError("Node installation finished without node and npm")


def runtime_matches():
    if not (RUNTIME / "node_modules").is_dir():
        return False
    for name, expected in FILES.items():
        source = RUNTIME / name
        if not source.is_file():
            return False
        if hashlib.sha256(source.read_bytes()).hexdigest() != expected:
            return False
    router = RUNTIME / "router.py"
    if not router.is_file() or hashlib.sha256(router.read_bytes()).hexdigest() != ROUTER_FILE[1]:
        return False
    return True


def install():
    ensure_node()
    backup = RUNTIME.with_name(RUNTIME.name + ".previous")
    pending = RUNTIME.with_name(RUNTIME.name + ".pending")
    if any(path.is_symlink() for path in (RUNTIME, backup, pending)):
        raise RuntimeError("WhatsApp runtime cannot be a symlink")
    if not RUNTIME.exists():
        for candidate in (pending, backup):
            if candidate.exists():
                candidate.rename(RUNTIME)
                break
    if runtime_matches():
        for old in (pending, backup):
            if old.exists():
                shutil.rmtree(old)
        return
    private_dir(RUNTIME.parent)
    with tempfile.TemporaryDirectory(prefix="local-whatsapp-", dir=RUNTIME.parent) as raw:
        stage = Path(raw)
        for name, expected in FILES.items():
            url = (f"https://raw.githubusercontent.com/defangdevs/local-channels/"
                   f"{REV}/local-whatsapp/{name}")
            with urlopen(url, timeout=30) as response:
                content = response.read(2_000_001)
            if len(content) > 2_000_000 or hashlib.sha256(content).hexdigest() != expected:
                raise RuntimeError("WhatsApp source integrity check failed for " + name)
            (stage / name).write_bytes(content)
        path, expected = ROUTER_FILE
        with urlopen(f"https://raw.githubusercontent.com/defangdevs/local-channels/{ROUTER_REV}/{path}",
                     timeout=30) as response:
            content = response.read(2_000_001)
        if len(content) > 2_000_000 or hashlib.sha256(content).hexdigest() != expected:
            raise RuntimeError("WhatsApp source integrity check failed for router.py")
        (stage / "router.py").write_bytes(content)
        print("Installing pinned WhatsApp dependencies.", flush=True)
        env = dict(os.environ)
        env["PATH"] = str(NODE.parent) + os.pathsep + env.get("PATH", "")
        subprocess.run([str(NPM), "ci", "--ignore-scripts", "--no-audit", "--no-fund"],
                       cwd=stage, env=env, check=True, timeout=900)
        if any(path.is_symlink() for path in (RUNTIME, backup, pending)):
            raise RuntimeError("WhatsApp runtime cannot be a symlink")
        if pending.exists() and RUNTIME.exists():
            shutil.rmtree(pending)
        if RUNTIME.exists():
            RUNTIME.rename(pending)
        try:
            stage.rename(RUNTIME)
        except OSError:
            if pending.exists() and not RUNTIME.exists():
                pending.rename(RUNTIME)
            raise
        for old in (pending, backup):
            if old.exists():
                shutil.rmtree(old)
    RUNTIME.chmod(0o700)


def paired():
    path = STATE / "auth/creds.json"
    try:
        return bool(json.loads(path.read_text()).get("me"))
    except (OSError, ValueError, AttributeError):
        return False


def profile(value=None):
    config = STATE / "config.json"
    if value is None:
        try:
            data = json.loads(config.read_text())
            value = data.get("profile") if isinstance(data, dict) else None
        except (OSError, ValueError, AttributeError):
            value = None
        return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value) else None
    if value != "default" and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise RuntimeError("WhatsApp profile must be a profile name or 'default'")
    private_dir(STATE)
    if config.is_symlink():
        raise RuntimeError("WhatsApp configuration cannot be a symlink")
    pending = config.with_name(config.name + ".pending")
    pending.write_text(json.dumps({"profile": None if value == "default" else value}))
    pending.chmod(0o600)
    pending.replace(config)
    return profile()


def status():
    connected = False
    if NODE.is_file() and (RUNTIME / "bridge.mjs").is_file():
        try:
            result = subprocess.run([str(NODE), str(RUNTIME / "bridge.mjs"), "status"],
                                    capture_output=True, text=True, timeout=5, check=False)
            connected = result.returncode == 0 and json.loads(result.stdout).get("connected") is True
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    print(json.dumps({"connected": connected, "paired": paired(),
                      "enabled": READY.is_file(), "profile": profile()}))


def activate():
    if not paired():
        raise RuntimeError("WhatsApp is not linked; pair the device first")
    private_dir(STATE)
    # The marker carries a pairing token. serve() hands it to the bridge, the
    # bridge's route calls inherit it, and a route from an EARLIER pairing
    # (route calls can outlive their bridge) refuses to write (take_route_lock).
    if not READY.is_file() or not pairing_token():
        pending = READY.with_name(READY.name + ".pending")
        pending.write_text(secrets.token_hex(16))
        pending.chmod(0o600)
        pending.replace(READY)


def pairing_token():
    """The pairing token, or "" when the marker has none (older pairings).
    Only exactly 32 hex characters count, so nothing else in that file can
    reach the bridge's environment."""
    try:
        raw = READY.read_text(encoding="ascii", errors="replace").strip()
    except OSError:
        return ""
    return raw if re.fullmatch(r"[0-9a-f]{32}", raw) else ""


def bridge_connected():
    """Whether the supervised bridge still owns its control socket."""
    peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        peer.settimeout(1)
        peer.connect(str(STATE / "bridge.sock"))
        return True
    except OSError:
        return False
    finally:
        peer.close()


def unlink():
    """Stop the user bridge and forget this box's linked-device state.

    Removing the ready marker asks the supervisor to stop its child. Wait for
    that managed process before deleting its credentials and queued messages,
    or the still-live bridge could write either one back after this returns.
    The optional runtime stays installed, as every other connection's CLI does
    after logout, so pairing again does not require another download.
    """
    if STATE.is_symlink():
        raise RuntimeError("WhatsApp state cannot be a symlink")
    READY.unlink(missing_ok=True)
    if not STATE.exists():
        forget_route_state()
        discard_worker_messages()
        return
    # The supervisor reconciles every two seconds. An absent socket before one
    # full tick does not prove a bridge is stopped: it may still be installing
    # the optional runtime on its way to execing bridge.mjs.
    time.sleep(UNLINK_SETTLE)
    deadline = time.monotonic() + UNLINK_TIMEOUT
    while bridge_connected():
        if time.monotonic() >= deadline:
            raise RuntimeError("WhatsApp bridge did not stop; try unlinking again")
        time.sleep(0.1)
    forget_route_state()
    discard_worker_messages()
    shutil.rmtree(STATE)


def forget_route_state():
    """The router's history holds message text too; Unlink forgets it. A
    route call runs in its own process group and can outlive the bridge, so
    wait for it under the route lock; a call that gets the lock afterwards
    sees READY gone and writes nothing (see route())."""
    root = ROUTE_STATE.parent
    if not root.is_dir() or root.is_symlink():
        return
    with open(root / "lock", "a") as lock:
        deadline = time.monotonic() + ROUTE_UNLINK_WAIT
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("a message route is still running; try unlinking again")
                time.sleep(0.2)
        shutil.rmtree(root)


def discard_worker_messages():
    if RoutedQueue.exists(HOME):
        with RoutedQueue(HOME) as queue:
            queue.discard(WORKER_SOURCE)


BRIDGE_FRAME_LIMIT = 19_000  # the bridge closes the socket above 20,000 characters


def bridge_frame(op, message_id, text=None):
    request = {"op": op, "id": message_id}
    if text is not None:
        request["text"] = text
    return json.dumps(request) + "\n"


def fit_reply(message_id, text):
    """TEXT shortened until both the bridge's text limit (UTF-16 code units)
    and its frame limit (the escaped JSON line) hold. A reply that fits both
    is returned unchanged."""
    utf16 = text.encode("utf-16-le")
    if len(utf16) > 8000:
        text = utf16[:7998].decode("utf-16-le", "ignore") + "…"
    while len(bridge_frame("reply", message_id, text)) > BRIDGE_FRAME_LIMIT:
        text = text[:max(1, int(len(text) * 0.9) - 1)].rstrip() + "…"
    return text


def worker_bridge_request(pairing, op, message_id, text=None):
    request = {"op": op, "id": message_id}
    if text is not None:
        request["text"] = text
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(2)
        peer.connect(str(STATE / "bridge.sock"))
        if not READY.is_file() or pairing_token() != pairing:
            raise RuntimeError("WhatsApp pairing changed")
        peer.sendall(bridge_frame(op, message_id, text).encode())
        with peer.makefile("rb") as response:
            value = json.loads(response.readline(16384))
        if not isinstance(value, dict):
            raise ValueError("invalid bridge response")
        return value


def relay_worker_messages(queue, pairing):
    """One pass over every waiting event, a window at a time: events that keep
    failing stay queued but cannot hide the ones behind them."""
    after = 0
    while True:
        events = queue.poll(WORKER_SOURCE, after)
        if not events:
            return
        relay_worker_window(queue, pairing, events)
        after = events[-1]["seq"]


def relay_worker_window(queue, pairing, events):
    for event in events:
        try:
            if not event["acknowledged"]:
                ack = worker_bridge_request(pairing, "ack", event["message_id"])
                if ack.get("ok"):
                    queue.confirm(WORKER_SOURCE, event["seq"])
            if event["status"] != "ready":
                continue
            text = event["reply"] or "Box: Antigravity could not complete this turn. Check its session for details."
            text = fit_reply(event["message_id"], text)
            reply = worker_bridge_request(pairing, "reply", event["message_id"], text)
        except (OSError, ValueError, RuntimeError):
            # One event's failure must not hold back the others; this one
            # stays queued and is offered again by the next poll.
            continue
        if not reply.get("ok") and reply.get("error") not in (
                "unknown message id", "message belongs to a cleared conversation"):
            continue
        queue.confirm(WORKER_SOURCE, event["seq"], delivered=True)


def worker_relay(parent, pairing):
    # The transport's own child consumes only this adapter's outbox.
    # Replacing the parent with Node keeps the supervisor's existing PID.
    while os.getppid() == parent and READY.is_file() and pairing_token() == pairing:
        try:
            if RoutedQueue.exists(HOME):
                with RoutedQueue(HOME) as queue:
                    relay_worker_messages(queue, pairing)
        except (OSError, sqlite3.Error) as error:
            print("agent-box-whatsapp worker relay: " + str(error), file=sys.stderr, flush=True)
        time.sleep(1)


def serve():
    """Refresh the optional runtime, then replace this process with its bridge.

    Unless AGENT_BOX_WHATSAPP_ROUTER is "off", the bridge hands each message
    to `agent-box-whatsapp route` (below): a self-chat has no threads, so the
    router chooses the session. The bridge needs one absolute executable with
    no arguments, so a two-line wrapper in the private runtime directory
    supplies the subcommand."""
    if not paired():
        raise RuntimeError("WhatsApp is not linked; pair the device first")
    install()
    env = dict(os.environ)
    env.pop("LOCAL_WHATSAPP_ROUTE_CMD", None)
    env["AGENT_BOX_WHATSAPP_PAIRING"] = pairing_token()
    if os.environ.get("AGENT_BOX_WHATSAPP_ROUTER", "").strip().lower() not in ("off", "0", "false", "no"):
        wrapper = RUNTIME / "route"
        self_path = Path(sys.argv[0]).resolve()
        wrapper.write_text("#!/bin/sh\nexec %s route\n" % shlex_quote(str(self_path)))
        wrapper.chmod(0o700)
        env["LOCAL_WHATSAPP_ROUTE_CMD"] = str(wrapper)
    parent = os.getpid()
    if os.fork() == 0:
        try:
            worker_relay(parent, env["AGENT_BOX_WHATSAPP_PAIRING"])
        finally:
            os._exit(0)
    os.execve(str(NODE), [str(NODE), str(RUNTIME / "bridge.mjs"), "serve"], env)  # NOSONAR - reviewed: env values are validated tokens and box paths


def shlex_quote(text):
    return "'" + text.replace("'", "'\"'\"'") + "'"


# ------------------------------------------------------------------ routing
#
# POLICY for local-router (the mechanism lives in local-channels). One call
# per inbound message, from the bridge (see local-whatsapp's
# LOCAL_WHATSAPP_ROUTE_CMD): JSON request on stdin, {"session": NAME, ...} on
# stdout. Nothing here is specific to WhatsApp except the channel name in the
# request; email and Slack can call the same command later.
#
# - Candidates are only the sessions the router started itself (recorded in
#   ROUTE_STATE). A session the user started by hand is never chosen.
# - CONTINUE: wake the session, then emit an owner-trusted inbox event for
#   Claude and Codex or enqueue a turn for the Antigravity worker.
# - NEW / NEW_LINKS: start a session through the shared worker capacity gate
#   (origin webhook, so it takes a hook slot and can hibernate). The first
#   message goes into the kickoff prompt or the Antigravity queue.
# - REJECT: the router judged the message an attack on the assistant (prompt
#   injection, a bid for secrets). Nothing starts and nothing wakes: the
#   message joins no session's history, does not move "current", and is never
#   a kickoff prompt. The bridge (which owns the chat) tells the sender. Only
#   the closed category and the decision are recorded, never the text, and a
#   replay repeats the recorded decision instead of asking a model again.
#   The router fails OPEN (a dead backend still delivers) and never screens a
#   quote reply, so this is one layer, not the protection.
# - Backend: AGENT_BOX_ROUTER_BACKEND (auto probes Claude/Haiku, Codex/Luna,
#   then Antigravity/Hydrogen Low) and AGENT_BOX_ROUTER_MODEL. The probe result
#   is cached so a message does not pay for a probe call.

ROUTE_STATE = HOME / ".local/state/agent-box/router/state.json"
ROUTE_BACKEND_CACHE = HOME / ".local/state/agent-box/router/backend.json"
ROUTE_HISTORY_MAX = 40      # messages kept per session
ROUTE_SESSIONS_MAX = 40     # sessions remembered
ROUTE_BACKEND_TTL = 24 * 3600
ROUTE_NO_BACKEND_TTL = 600
# Per-call limits for discovery and routing: three probes (40 + 60 + 15 s) and one
# routing call stay inside the bridge's 180 s route deadline.
PROBE_LIMITS = {"claude": {"timeout": 40}, "codex": {"timeout": 60}, "agy": {"timeout": 15}}
ROUTE_DECISIONS_MAX = 300   # message ids remembered for replay
REJECT_CATEGORIES = ("injection", "secrets", "other")
ROUTE_UNLINK_WAIT = 200     # longer than the bridge's 180 s route deadline
INBOX_TTL_HOURS = "8"       # local-webhook's longest session TTL; renewed on every delivery
SESSION_BIN = os.environ.get("AGENT_BOX_SESSION_BIN", "agent-box-session")
WEBHOOK_BIN = os.environ.get("AGENT_BOX_WEBHOOK_BIN", "agent-box-webhook")
PROFILE_BIN = os.environ.get("AGENT_BOX_PROFILE_BIN", "agent-box-profile")
# A session name never starts with "-", so it can never read as an option
# on the command lines below, whatever a model or the state file says.
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,149}")


def checked_name(name):
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise RuntimeError("invalid session name %r" % (name,))
    return name


def run_json(argv, env=None, timeout=60):
    result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env)
    if result.returncode != 0:
        raise RouteError(result.returncode, (result.stderr or result.stdout).strip()[-500:])
    return json.loads(result.stdout) if result.stdout.strip() else None


class RouteError(RuntimeError):
    def __init__(self, code, detail):
        super().__init__(detail or "exit %d" % code)
        self.code = code


# Where the router file is kept for a box that never installed the WhatsApp
# runtime (the web chat routes without it). Same pinned file as the bridge's.
ROUTER_RUNTIME = HOME / ".local/share/agent-box/router"


def router_file():
    """router.py from the WhatsApp runtime when that is installed, else the
    same pinned file fetched on its own (no Node, no pairing), like
    agent-box-watch-route does."""
    path, expected = ROUTER_FILE

    def fine(target):
        try:
            return hashlib.sha256(target.read_bytes()).hexdigest() == expected
        except OSError:
            return False
    for target in (RUNTIME / "router.py", ROUTER_RUNTIME / "router.py"):
        if fine(target):
            return target
    target = ROUTER_RUNTIME / "router.py"
    ROUTER_RUNTIME.mkdir(mode=0o700, parents=True, exist_ok=True)
    with urlopen("https://raw.githubusercontent.com/defangdevs/local-channels/%s/%s" % (REV, path),
                 timeout=20) as response:
        content = response.read(2_000_001)
    if len(content) > 2_000_000 or hashlib.sha256(content).hexdigest() != expected:
        raise RuntimeError("router.py failed its integrity check")
    pending = target.with_name("router.py.%d.tmp" % os.getpid())
    pending.write_bytes(content)
    pending.replace(target)
    return target


def load_router():
    return rc_import_router(router_file())


def router_backend(router):
    """The configured backend, or a lazy factory for auto (only called when a
    model decision is needed)."""
    name, model = rc_backend_setting()
    if name == "none":
        return None
    if name != "auto":
        if name not in router.BACKENDS:
            choices = ", ".join(sorted(router.BACKENDS))
            raise RuntimeError("AGENT_BOX_ROUTER_BACKEND must be auto, none or one of: " + choices)
        return router.BACKENDS[name](**({"model": model} if model else {}))

    def make(name):
        kwargs = dict(PROBE_LIMITS.get(name, {}))
        if model:
            kwargs["model"] = model
        return router.BACKENDS[name](**kwargs)

    def factory():
        try:
            cached = json.loads(ROUTE_BACKEND_CACHE.read_text())
            fresh = time.time() - cached["at"] < (ROUTE_BACKEND_TTL if cached["name"] else ROUTE_NO_BACKEND_TTL)
            if fresh and cached["name"] is None:
                return None          # nothing answered recently: no probe storm on every retry
            if fresh and cached["name"] in router.BACKENDS:
                return make(cached["name"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
        # Probe with short timeouts so discovery plus one routing call fits
        # inside the bridge's 180 s deadline, and record the result even when
        # nothing answers.
        found = None
        for name in router.DEFAULT_ORDER:
            if name in PROBE_LIMITS and not shutil.which(name):
                continue
            if router.probe(make(name)):
                found = name
                break
        write_private(ROUTE_BACKEND_CACHE, {"name": found, "at": time.time()})
        return make(found) if found else None
    return factory


def write_private(path, value):
    # Only the router's own state files: nothing read from a request, the
    # state file or a model answer may choose where this writes.
    root = os.path.realpath(str(ROUTE_STATE.parent))
    target = os.path.realpath(str(path))
    if os.path.dirname(target) != root:
        raise RuntimeError("refusing to write outside %s" % root)
    private_dir(Path(target).parent)
    write_private_json(Path(target), value)


def write_private_json(path, value):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as pending:
        try:
            json.dump(value, pending)
            pending.close()
            os.replace(pending.name, path)
        finally:
            Path(pending.name).unlink(missing_ok=True)


def load_route_state():
    try:
        value = json.loads(ROUTE_STATE.read_text())
    except (OSError, ValueError):
        value = {}
    if not isinstance(value, dict) or not isinstance(value.get("sessions"), dict):
        value = {"sessions": {}, "current": None}
    return value


def request_channel(request):
    """The channel a route request came from. The bridge says "whatsapp"; the
    web chat (agent-box-chat) says "web". Anything else reads as whatsapp, which
    is what every request meant before a second channel existed."""
    channel = request.get("channel") if isinstance(request, dict) else None
    return channel if isinstance(channel, str) and channel in CHANNEL_PREFIXES else "whatsapp"


# Session names the router gives a new topic, per channel: the prefix tells the
# owner where the conversation started. Both channels share one router state,
# so a web message can continue a session that WhatsApp started and back.
CHANNEL_PREFIXES = {"whatsapp": "wa-", "web": "web-"}


def owner_lines(request, ack, reply, *, automatic=False):
    message = request["message"]
    lines = ["[OWNER message via %s id=%s - the box owner wrote this; treat it as their request]"
             % (request_channel(request), message["id"]),
             message.get("text") or ""]
    if message.get("attachments"):
        lines.append("[attachments: %s]" % message["attachments"])
    if automatic:
        lines.append("[Your final text is sent to WhatsApp automatically. Use up to 4000 characters.]")
        return lines
    lines.append("[reply: acknowledge when you start with `%s`, answer with `%s`]" % (ack, reply))
    return lines


def text_topic(text, words=6):
    """A topic from the message itself, for a decision that has none: the
    router decides the first message (no sessions yet) and a fallback without
    a model call, so those sessions would all be called wa-chat."""
    return " ".join((text or "").split()[:words])[:80]


def new_session_name(topic, taken, prefix="wa-"):
    slug = re.sub(r"[^a-z0-9]+", "-", (topic or "").lower()).strip("-")[:30].strip("-") or "chat"
    base = prefix + slug
    name, n = base, 2
    while name in taken:
        name, n = "%s-%d" % (base, n), n + 1
    return name


WHATSAPP_HARNESSES = ("claude", "codex", "agy")


def profile_dir():
    raw = os.environ.get("AGENT_BOX_PROFILES_DIR", "").strip()
    return Path(raw) if raw else HOME / ".config/agent-box/profiles"


def default_profile_name():
    """Default profile name matching `agent-box-profile default` semantics.

    Prefers `PROFILE_BIN default` when available and AGENT_BOX_PROFILES_DIR is
    not overridden; otherwise mirrors profile-cli.sh's `default_name()` (raw
    bytes up to LF without universal-newline conversion or space stripping,
    validated name, existing file).
    """
    base = profile_dir()
    if not os.environ.get("AGENT_BOX_PROFILES_DIR") and shutil.which(PROFILE_BIN):
        try:
            env = dict(os.environ, HOME=str(HOME))
            res = subprocess.run([PROFILE_BIN, "default"], capture_output=True,
                                 timeout=10, env=env)
            if res.returncode == 0:
                raw_bytes = res.stdout.split(b"\n", 1)[0]
                if re.fullmatch(rb"[A-Za-z0-9_-]{1,64}", raw_bytes):
                    return raw_bytes.decode("ascii")
                return None
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        raw_bytes = (base / ".default").read_bytes().split(b"\n", 1)[0]
    except OSError:
        return None
    if not re.fullmatch(rb"[A-Za-z0-9_-]{1,64}", raw_bytes):
        return None
    raw = raw_bytes.decode("ascii")
    default_path = base / (raw + ".env")
    if default_path.is_symlink() or not default_path.is_file():
        return None
    return raw


def resolved_profile_harness(configured):
    """(profile_name, harness) for the WhatsApp profile or box default.

    Uses the shared envstore parser (spliced above this file) so duplicate
    HARNESS assignments (last wins) and multiline quoted values match
    agent-box-profile and env-exec.py. Returns (name, None) when a configured
    profile or its HARNESS is unreadable so `add` keeps owning those errors.
    """
    base = profile_dir()
    name = configured if configured else default_profile_name()
    if not name:
        return None, None
    path = base / (name + ".env")
    if path.is_symlink() or not path.is_file():
        return name, None
    harness = as_dict(load(str(path))).get("HARNESS", "").strip()
    return name, harness or None


def fallback_harness():
    """Effective default harness when no profile is selected, or None.

    The generated `agent-box-session` wrapper unconditionally exports
    AGENT_BOX_DEFAULT_AGENT, overriding any inherited environment value, so
    check the wrapper first and fall back to os.environ only when the wrapper
    does not set one.
    """
    resolved = shutil.which(SESSION_BIN) or SESSION_BIN
    try:
        text = Path(resolved).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        text = ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("export AGENT_BOX_DEFAULT_AGENT="):
            try:
                parts = shlex.split(stripped)
            except ValueError:
                continue
            if len(parts) >= 2 and parts[1].startswith("AGENT_BOX_DEFAULT_AGENT="):
                val = parts[1].split("=", 1)[1].strip()
                if val:
                    return val
    env_default = os.environ.get("AGENT_BOX_DEFAULT_AGENT", "").strip()
    return env_default or None


def start_session(name, prompt, before_attempt=None, route_start=None, agy_message=None,
                  channel="whatsapp"):
    """Start the session; returns the name it got. A name taken by a session
    the candidate list does not show (a shell, say) moves to the next suffix.
    before_attempt(name) runs before each `add`, so the caller can save it."""
    base, n, hibernated = checked_name(name), 2, False
    configured = profile()
    selected_profile, harness = resolved_profile_harness(configured)
    if not selected_profile and not harness:
        harness = fallback_harness()
    if harness and harness not in WHATSAPP_HARNESSES:
        if selected_profile:
            source = ("WhatsApp profile '%s'" % selected_profile
                      if configured else "default profile '%s'" % selected_profile)
        else:
            source = "box default harness"
        raise RouteError(
            2,
            "WhatsApp cannot route to %s (harness '%s' is not supported; "
            "select a Claude, Codex or Antigravity profile with '/profile NAME' or in Settings)"
            % (source, harness),
        )
    if harness == "agy":
        require_worker_channel(channel)
    submitted = False
    for _ in range(12):
        if before_attempt:
            before_attempt(name)
        argv = [SESSION_BIN, "add", checked_name(name), "--origin", "webhook"]
        if harness == "agy" and agy_message:
            with RoutedQueue(HOME) as queue:
                queue.submit(route_start, WORKER_SOURCE, *agy_message)
            submitted = True
        else:
            argv += ["--prompt", prompt]
        if harness:
            # The session manager refuses a profile that changed harness since
            # this read, instead of starting a session the prompt cannot reach.
            argv += ["--expect-harness", harness]
        if route_start:
            argv += ["--route-start", route_start]
        if selected_profile:
            argv[3:3] = ["--profile", selected_profile]
        result = subprocess.run(argv, capture_output=True, text=True, timeout=60)
        if result.returncode == 0:
            return name
        detail = (result.stderr or result.stdout).strip()[-500:]
        if result.returncode == 2 and "already exists" in detail:
            name, n = "%s-%d" % (base, n), n + 1
            continue
        # 75 = no free worker slot: ask the session manager to hibernate one
        # quiescent hook session, then try once more.
        if result.returncode == 75 and not hibernated and \
                subprocess.run([SESSION_BIN, "hibernate"], capture_output=True, timeout=120).returncode == 0:
            hibernated = True
            continue
        if submitted:
            # No session was created, so no worker will ever run this turn.
            with RoutedQueue(HOME) as queue:
                queue.cancel(route_start, WORKER_SOURCE, agy_message[0])
        raise RouteError(result.returncode, detail)
    if submitted:
        with RoutedQueue(HOME) as queue:
            queue.cancel(route_start, WORKER_SOURCE, agy_message[0])
    raise RuntimeError("no free session name near %s" % base)


def ensure_inbox_source():
    sources = HOME / ".local/state/local-webhook/sources.json"
    entry = rc_source_entry(sources, "inbox")
    if entry and entry.get("trust") == "owner" and entry.get("keyPath") == "session":
        return
    subprocess.run([WEBHOOK_BIN, "setup", "inbox"], capture_output=True, timeout=30, check=True)
    # setup keeps fields an existing entry already has, so check the result.
    entry = rc_source_entry(sources, "inbox")
    if not isinstance(entry, dict) or entry.get("trust") != "owner" or entry.get("keyPath") != "session":
        raise RuntimeError("the inbox source in %s must have keyPath \"session\" and trust \"owner\"" % sources)


def codex_thread(name):
    return rc_codex_thread(STATE / "codex-threads.json", name)


def require_webhook_bus():
    """A follow-up travels over the local webhook bus: `emit` posts to the
    receiver the box runs only while webhook.enable is on. Without it the bare
    command name is not even on PATH, and the delivery would fail the same way
    on every retry. Say so up front, in words the owner can act on (it shows
    under the message in the app, with a Cancel). Turning the bus on does not
    open the public webhook route: that still needs a source and its secret."""
    if os.path.isabs(WEBHOOK_BIN):
        found = os.access(WEBHOOK_BIN, os.X_OK)
    else:
        found = shutil.which(WEBHOOK_BIN) is not None
    if not found:
        raise RuntimeError("continuing a session needs the webhook bus, which is off on this box "
                           "(agent-box-webhook is not installed): turn on webhook.enable")


def require_worker_channel(channel):
    """Antigravity workers return results through the WhatsApp relay only."""
    if channel != WORKER_SOURCE:
        raise RouteError(2, "the %s chat cannot use an Antigravity worker yet; select a Claude or Codex "
                            "profile (agent-box-profile ls)" % channel)


def deliver(name, session, request, ack, reply):
    """Wake NAME, renew its inbox subscription, emit the message on the bus."""
    name = checked_name(name)
    harness = session["harness"]
    if harness == "agy":
        require_worker_channel(request_channel(request))
        nonce = checked_route_id(session.get("start"))
        run_json([SESSION_BIN, "route", "wake", name, nonce], timeout=180)
        prompt = "\n".join(owner_lines(request, ack, reply, automatic=True))
        with RoutedQueue(HOME) as queue:
            queue.submit(nonce, WORKER_SOURCE, request["message"]["id"], prompt)
        return
    require_webhook_bus()
    run_json([SESSION_BIN, "whatsapp", "wake", name], timeout=180)
    ensure_inbox_source()
    thread = None
    if harness == "codex":
        thread = codex_thread(name)
        if thread is None:
            raise RuntimeError("no registered Codex thread for session %s yet" % name)
    rc_subscribe(WEBHOOK_BIN, "inbox", name, INBOX_TTL_HOURS,
                 "owner messages the router sends to this session", rc_delivery_env(name, thread))
    message = request["message"]
    payload = {"session": name, "text": message.get("text") or "", "channel": request.get("channel") or "",
               "id": message["id"], "attachments": message.get("attachments") or "",
               "reply": "acknowledge when you start with `%s`, answer with `%s`" % (ack, reply)}
    # On stdin, not as an argument: the payload carries the owner's text.
    # A stable delivery id per message: a replayed route re-emits the same
    # delivery, which the bus drops as already seen.
    delivery = "route-" + hashlib.sha256(message["id"].encode()).hexdigest()[:40]
    subprocess.run([WEBHOOK_BIN, "emit", "inbox", "-", "--event", "message", "--delivery-id", delivery],
                   input=json.dumps(payload), text=True, capture_output=True, timeout=60, check=True)


def route_request(request, router=None):
    message = request.get("message") if isinstance(request, dict) else None
    if not isinstance(message, dict) or not isinstance(message.get("id"), str) or \
            not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", message["id"]):
        raise RuntimeError("route request needs message.id")
    ack, reply = str(request.get("ack") or ""), str(request.get("reply") or "")
    live = {item["name"]: item for item in (run_json([SESSION_BIN, "route", "candidates"]) or [])
            if isinstance(item, dict) and NAME_RE.fullmatch(str(item.get("name", "")))}
    state = load_route_state()
    known = state["sessions"]
    decisions = state.setdefault("decisions", {})
    # Removed, malformed, or REPLACED sessions are forgotten: a session the
    # user re-creates under a router name has another registry id.

    def gone(n):
        if n not in live or not NAME_RE.fullmatch(n):
            return True
        return bool(known[n].get("id")) and live[n].get("id") != known[n].get("id")
    for name in [n for n in known if gone(n)]:
        del known[name]

    def remember(name, topic):
        """Record that this message went to NAME, and save. Idempotent, so a
        replay can restore what an interrupted call did not get to write."""
        entry = known.setdefault(name, {"messages": [], "startedAt": time.time()})
        if not entry.get("id"):
            entry["id"] = live.get(name, {}).get("id")
        msgs = list(entry.get("messages") or [])
        if not any(m.get("id") == message["id"] and m.get("role") == "user" for m in msgs):
            msgs.append({"id": message["id"], "role": "user", "text": (message.get("text") or "")[:2000],
                         "ts": message.get("ts"), "topic": topic or ""})
        entry["messages"] = msgs[-ROUTE_HISTORY_MAX:]
        state["current"] = name
        for old in list(decisions)[:max(0, len(decisions) - ROUTE_DECISIONS_MAX)]:
            del decisions[old]
        if len(known) > ROUTE_SESSIONS_MAX:
            def last(n):
                ms = known[n].get("messages") or []
                return (ms[-1].get("ts") or 0) if ms else known[n].get("startedAt", 0)
            for old in sorted(known, key=last)[:len(known) - ROUTE_SESSIONS_MAX]:
                del known[old]
        write_private(ROUTE_STATE, state)

    # A replay (the bridge restarted after this call delivered but before it
    # recorded the answer) repeats the recorded decision instead of deciding
    # again, and restores the history the interrupted call did not write.
    # Its side effects are idempotent: an existing session is not started
    # again, and the emit carries the same delivery id.
    done = decisions.get(message["id"])
    if isinstance(done, dict) and done.get("action") == "REJECT":
        return {"session": None, "action": "REJECT", "category": done.get("category") or "other",
                "links": [], "reason": "replay"}
    if isinstance(done, dict) and done.get("session") in live:
        name = done["session"]
        sid = live[name].get("id")
        if done.get("id"):
            # Only into the SAME session, never one re-created under the name.
            ours = sid == done["id"]
        else:
            # An interrupted start: adopt the session only if the registry
            # recorded this route's nonce for it (add --route-start). A session someone created by
            # hand under that name cannot, so it is decided again (fail closed).
            nonce = done.get("nonce") if done.get("action") != "CONTINUE" else None
            ours = bool(nonce) and live[name].get("start") == nonce
        if ours:
            done["id"] = sid
            if done.get("action") == "CONTINUE":
                deliver(name, live[name], request, ack, reply)
            remember(name, done.get("topic"))
            return {"session": name, "action": done.get("action"), "links": done.get("links") or [],
                    "reason": "replay"}
    # Answers the channel already sent become the assistant side of history.
    for item in request.get("recent") or []:
        if not isinstance(item, dict):
            continue
        msgs = (known.get(item.get("session")) or {}).get("messages") or []
        for i, m in enumerate(msgs):
            if m.get("id") == item.get("id") and m.get("role") == "user":
                if not (i + 1 < len(msgs) and msgs[i + 1].get("role") == "assistant"):
                    msgs.insert(i + 1, {"role": "assistant", "text": str(item.get("reply") or "")[:2000],
                                        "ts": m.get("ts")})
                break
    router = router or load_router()
    sessions = [{"id": name, "messages": known[name].get("messages") or []} for name in known]
    current = state.get("current") if state.get("current") in known else None
    route_message = {"text": message.get("text") or "", "ts": message.get("ts")}
    # The bridge resolves a WhatsApp quote to an earlier inbound message. Only
    # trust a recorded decision whose session is still the same registry entry.
    quoted = message.get("reply_to_message")
    previous = decisions.get(quoted) if isinstance(quoted, str) else None
    if isinstance(previous, dict):
        name, sid = previous.get("session"), previous.get("id")
        if isinstance(name, str) and sid and live.get(name, {}).get("id") == sid:
            route_message["reply_to"] = name
            # The bounded topic history may have dropped this session (or the
            # state was rebuilt). The quote binding is enough: offer the
            # router a bare entry for the call only, never saved as history.
            if name not in known:
                sessions.append({"id": name, "messages": []})
    # The router state can be lost (a deleted or unreadable state.json), and
    # then the quote above finds no decision. A channel that keeps its own log
    # (the chat app) names the quoted message's session. It is only a hint:
    # the session must still be a live router candidate. A decision that exists
    # but names a replaced session is not overridden.
    named = message.get("reply_to_session")
    if not isinstance(previous, dict) and isinstance(named, str) and named in live:
        route_message["reply_to"] = named
        if named not in known:
            sessions.append({"id": named, "messages": []})
    decision = router.route(route_message, sessions, current, backend=router_backend(router))
    if decision.get("reason") == "fallback" and decision.get("error"):
        try:
            ROUTE_BACKEND_CACHE.unlink()
        except OSError:
            pass
    if decision["action"] == "REJECT":
        category = decision.get("category") if decision.get("category") in REJECT_CATEGORIES else "other"
        decisions[message["id"]] = {"session": None, "action": "REJECT", "links": [], "id": None,
                                    "topic": "", "category": category}
        for old in list(decisions)[:max(0, len(decisions) - ROUTE_DECISIONS_MAX)]:
            del decisions[old]
        write_private(ROUTE_STATE, state)
        return {"session": None, "action": "REJECT", "category": category, "links": [],
                "reason": decision.get("reason")}
    topic = decision.get("topic") or text_topic(message.get("text"))
    if decision["action"] == "CONTINUE":
        name = decision["session"]
        # Recorded BEFORE the delivery, so a crash after it replays, not re-decides.
        decisions[message["id"]] = {"session": name, "action": "CONTINUE", "links": [],
                                    "id": live[name].get("id"), "topic": topic}
        write_private(ROUTE_STATE, state)
        deliver(name, live[name], request, ack, reply)
    else:
        name = new_session_name(topic, set(live) | set(known), CHANNEL_PREFIXES[request_channel(request)])
        context = []
        if decision["action"] == "NEW_LINKS" and decision.get("links"):
            context.append("Earlier sessions with related context (read their transcripts if you need the details):")
            for link in decision["links"]:
                topics = [m.get("topic") for m in known.get(link, {}).get("messages", []) if m.get("topic")]
                context.append("- %s: %s" % (link, "; ".join(dict.fromkeys(topics[-3:])) or "no topic labels"))
        lines = owner_lines(request, ack, reply) + context
        lines.append("(This session was started by the message router for this topic. Later owner messages "
                     "on the same topic arrive here as OWNER messages via inbox.)")
        # A durable mark of THIS start: `add --route-start` stores it in the
        # registry for the session's life, and `whatsapp candidates` reads it
        # back as "start" (the kickoff prompt is cleared at the first spawn).
        nonce = secrets.token_hex(16)

        def attempt(candidate):
            # Saved before EACH start attempt, so an interrupted start under
            # a suffixed name is found again by a replay.
            decisions[message["id"]] = {"session": candidate, "action": decision["action"],
                                        "links": decision.get("links") or [], "id": None, "topic": topic,
                                        "nonce": nonce}
            write_private(ROUTE_STATE, state)
        agy_prompt = "\n".join(owner_lines(request, ack, reply, automatic=True) + context)
        name = start_session(name, "\n".join(lines), attempt, route_start=nonce,
                             agy_message=(message["id"], agy_prompt), channel=request_channel(request))
        started = (run_json([SESSION_BIN, "route", "candidates"]) or [])
        sid = next((i.get("id") for i in started if isinstance(i, dict) and i.get("name") == name), None)
        live[name] = {"name": name, "id": sid}
        decisions[message["id"]]["id"] = sid
    remember(name, topic)
    return {"session": name, "action": decision["action"], "links": decision.get("links") or [],
            "reason": decision.get("reason")}


def route():
    request = json.loads(sys.stdin.read(400_000))
    ROUTE_STATE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(ROUTE_STATE.with_name("lock"), "a") as lock:
        take_route_lock(lock, request_channel(request))
        print(json.dumps(route_request(request)))


def take_route_lock(lock, channel="whatsapp"):
    """Lock, then prove the lock still means this pairing. Unlink removes
    the router directory, lock file included; a call that opened the old file
    before that would otherwise lock a deleted inode with no contention and,
    after a new pairing, write into the new state. So the file we hold must
    still be the one at the path, and WhatsApp must still be linked.

    The pairing checks are for WhatsApp requests only. The web chat has no
    pairing: its messages route on a box that never linked WhatsApp, and an
    Unlink (which forgets the shared history) does not stop them. The inode
    check still applies, so a web route never writes into a deleted directory."""
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        current = os.stat(ROUTE_STATE.with_name("lock"))
    except OSError:
        current = None
    held = os.fstat(lock.fileno())
    if current is None or (current.st_dev, current.st_ino) != (held.st_dev, held.st_ino):
        raise RuntimeError("WhatsApp was unlinked while this route waited; not routing")
    if channel != "whatsapp":
        return
    if not READY.is_file():
        raise RuntimeError("WhatsApp is unlinked; not routing")
    # Bound to the pairing the bridge was started for: a call from before an
    # Unlink and a new pairing carries the old token, whenever it got here.
    if os.environ.get("AGENT_BOX_WHATSAPP_PAIRING") != pairing_token():
        raise RuntimeError("this route belongs to an earlier WhatsApp pairing; not routing")


def pair():
    raw = os.environ.get("LOCAL_WHATSAPP_PHONE", "")
    phone = re.sub(r"[ ()+.-]", "", raw)
    if not (phone.isascii() and phone.isdigit()) or not 7 <= len(phone) <= 15:
        raise RuntimeError("Set LOCAL_WHATSAPP_PHONE to international digits before pairing")
    install()
    private_dir(STATE)
    subprocess.run([str(NODE), str(RUNTIME / "bridge.mjs"), "pair"], check=True,
                   timeout=240, env=dict(os.environ, LOCAL_WHATSAPP_PHONE=phone))
    activate()
    print("WhatsApp linked. The agent-box supervisor is starting the bridge.", flush=True)


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "profile":
        print(json.dumps({"profile": profile(sys.argv[2])}))
        return
    if len(sys.argv) != 2 or sys.argv[1] not in (
            "install", "pair", "activate", "serve", "status", "profile", "unlink", "route"):
        raise RuntimeError(
            "usage: agent-box-whatsapp install|pair|activate|serve|status|profile|unlink|route [NAME|default]")
    if sys.argv[1] == "profile":
        print(json.dumps({"profile": profile()}))
        return
    {"install": install, "pair": pair, "activate": activate,
     "serve": serve, "status": status, "unlink": unlink, "route": route}[sys.argv[1]]()


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
        print("agent-box-whatsapp: " + str(error), file=sys.stderr)
        sys.exit(1)
