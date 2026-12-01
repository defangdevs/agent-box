# agent-box-conversation: read-only conversation catalog (issue #974).
#
# Contract: the wiki page Conversation-Discovery-and-Messaging. This is its
# first slice: stable conversation IDs, discovery, inspection and self
# identity, through one backend with a CLI and an MCP (stdio) facade. It does
# NOT message anybody: the `send` capability is reported, with its reason,
# and addressed delivery is #840.
#
# Rules this file is built around, each learned the hard way (#974, #975):
# - Discovery starts, resumes and submits nothing. It reads Claude's session
#   records, Agentbox's own registry and supervisor state, tmux's session
#   list, and asks an ALREADY RUNNING Codex app-server for its loaded threads
#   with a non-resuming thread/read. It never launches an app-server.
# - A Claude record is live only when /proc/<pid> exists and its start time
#   equals the record's procStart. cc-socks/ is never enumerated: it keeps
#   sockets of dead processes.
# - The record's tmux field is the CONTAINER (a daemon's pane is shared by
#   every child), and its name is a display title. Neither is an address.
# - Native ListAgents and SendMessage name lookup are not sources. Nothing
#   here calls them.
# - Self identity comes from native evidence checked against a live record or
#   a loaded thread, never from LOCAL_WEBHOOK_SESSION or TMUX_PANE, which are
#   daemon-wide. Missing or contradictory evidence is identity_unresolved.
# - Partial is not empty: a source that timed out or could not be read says
#   so in `coverage`, and `complete` is false.

import argparse
import base64
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import pwd
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid

@@include-verbatim:lib/codex-control.py@@


SCHEMA_VERSION = 1
CATALOG_VERSION = 1
LIST_DEFAULT_LIMIT = 50
LIST_MAX_LIMIT = 200
CODEX_PAGE_MAX = 50
ANCESTRY_MAX = 32
LOCK_WAIT = 5.0
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z")
CONVERSATION_ID_RE = re.compile(r"^(?:conversation:)?([0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})\Z")
NATIVE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")
SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9_.@:+-]{1,128}\Z")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
RESIDENCIES = ("loaded", "cold", "historical", "unknown")
HARNESSES = ("claude", "codex")

SEND_REASON = ("this slice is read-only: addressed delivery with durable "
               "receipts is #840, and no other recipient is ever guessed")
HISTORY_REASON = "history reading is not part of this slice"
ACTIVATE_REASON = "exact activation is not part of this slice"
OWNERSHIP_REASON = ("conversation-scoped claims are #976; today's claims are "
                    "keyed by managed session, so no per-conversation owner "
                    "is asserted here")


class Failure(Exception):
    """A structured failure: stable code, retryable flag, CLI exit code."""

    def __init__(self, code, message, retryable=False, exit_code=1):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.exit_code = exit_code

    def as_dict(self):
        return {"schemaVersion": SCHEMA_VERSION, "error": {
            "code": self.code, "message": self.message,
            "retryable": self.retryable}}


def now_iso(ts=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts if ts is not None else time.time()))


def home_dir():
    return os.environ.get("HOME") or os.path.expanduser("~")


def user_name():
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return str(os.getuid())


def proc_root():
    return os.environ.get("AGENT_BOX_CONVERSATION_PROC") or "/proc"


def state_dir():
    return os.environ.get("AGENT_BOX_CONVERSATION_STATE_DIR") or os.path.join(
        home_dir(), ".local", "state", "agent-box", "conversations")


def agent_box_state_dir():
    return os.path.join(home_dir(), ".local", "state", "agent-box")


def registry_file():
    return os.environ.get("AGENT_BOX_SESSIONS_FILE") or os.path.join(
        home_dir(), ".config", "agent-box", "sessions.json")


def claude_config_dir():
    return os.path.realpath(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(home_dir(), ".claude"))


def codex_home():
    return os.path.realpath(os.environ.get("CODEX_HOME") or os.path.join(home_dir(), ".codex"))


def clean_text(value, limit=300):
    """Untrusted display metadata: a string with no control characters."""
    if not isinstance(value, str):
        return None
    value = CONTROL_RE.sub(" ", value).strip()
    return value[:limit] if value else None


def read_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


# ---------------------------------------------------------------------------
# /proc helpers. The root is overridable so tests run against fixtures.

def proc_stat(pid):
    """(ppid, starttime) for pid, or None. Field 22 of stat is the start
    time; the comm field may hold spaces and parentheses, so split after the
    LAST ')'."""
    try:
        with open(os.path.join(proc_root(), str(pid), "stat"), encoding="utf-8", errors="replace") as fh:
            fields = fh.read().rpartition(")")[2].split()
        return int(fields[1]), fields[19]
    except (OSError, ValueError, IndexError):
        return None


def proc_cmdline(pid):
    try:
        with open(os.path.join(proc_root(), str(pid), "cmdline"), "rb") as fh:
            raw = fh.read(65536)
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def self_ancestry():
    """[(pid, starttime), ...] from our parent upwards, bounded."""
    start = proc_stat("self")
    chain = []
    if start is None:
        return chain
    pid = start[0]
    seen = set()
    for _ in range(ANCESTRY_MAX):
        if pid <= 1 or pid in seen:
            break
        seen.add(pid)
        info = proc_stat(pid)
        if info is None:
            break
        chain.append((pid, info[1]))
        pid = info[0]
    return chain


def permission_mode(argv):
    """The target's permission settings from its argv: route metadata for
    the eventual send adapter (#840, local-channels#163), nothing more."""
    mode = None
    skip = False
    for i, arg in enumerate(argv):
        if arg == "--permission-mode" and i + 1 < len(argv):
            mode = argv[i + 1]
        elif arg.startswith("--permission-mode="):
            mode = arg.split("=", 1)[1]
        elif arg == "--dangerously-skip-permissions":
            skip = True
    return {"permissionMode": clean_text(mode, 64),
            "dangerouslySkipPermissions": skip}


# ---------------------------------------------------------------------------
# Agentbox's own lifecycle sources: the registry, supervisor state and tmux.

def load_registry(cov):
    path = registry_file()
    try:
        data = read_json(path)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        cov.error("registry", "cannot read the session registry (%s)" % exc.__class__.__name__)
        return {}
    sessions = data.get("sessions") if isinstance(data, dict) else None
    if not isinstance(sessions, dict):
        cov.error("registry", "the session registry has no sessions object")
        return {}
    return {k: v for k, v in sessions.items()
            if isinstance(k, str) and isinstance(v, dict)}


def container_kind(entry):
    harness = entry.get("agent")
    if harness == "shell":
        return "shell"
    if harness == "claude" and (entry.get("remoteControlServer") or entry.get("remoteControlDaemon")):
        return "daemon"
    if harness == "codex" and entry.get("remoteControl"):
        return "daemon"
    if harness in HARNESSES:
        return "tui"
    return "unknown"


class Tmux:
    """One snapshot of the agent-box tmux server. `ok` False means the
    question could not be asked, which is never the same as "nothing live"."""

    def __init__(self):
        self.ok = False
        self.sessions = set()
        self.panes = {}
        self.error = None
        binary = os.environ.get("AGENT_BOX_TMUX_BIN") or "tmux"
        try:
            proc = subprocess.run(
                [binary, "-L", "agent-box", "list-panes", "-a", "-F",
                 "#{pane_id}\t#{session_name}"],
                capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.error = "tmux did not run (%s)" % exc.__class__.__name__
            return
        if proc.returncode != 0:
            # No server is the one non-zero answer that IS an answer.
            if "no server running" in proc.stderr or "error connecting" in proc.stderr:
                self.ok = True
                return
            self.error = "tmux list-panes failed"
            return
        self.ok = True
        for line in proc.stdout.splitlines():
            pane, _, name = line.partition("\t")
            if pane and name:
                self.panes[pane] = name
                self.sessions.add(name)


def session_native_hint(name):
    """The supervisor's view of a session's current native ID, exactly as
    `agent-box-session peers` reads it (#1031): the live id SessionStart
    recorded for the launch, else the launch-time nativeSessionId."""
    path = os.path.join(agent_box_state_dir(), "session", name + ".json")
    try:
        state = read_json(path)
    except (OSError, ValueError):
        return None, None
    if not isinstance(state, dict):
        return None, None
    lid = state.get("launchSessionId")
    if isinstance(lid, str) and UUID_RE.match(lid):
        try:
            with open(os.path.join(agent_box_state_dir(), "live-session-id", lid), encoding="utf-8") as fh:
                live = fh.readline().strip()
            if UUID_RE.match(live):
                return live.lower(), "live-session-id"
        except OSError:
            pass
    native = state.get("nativeSessionId")
    if isinstance(native, str) and UUID_RE.match(native):
        return native.lower(), "nativeSessionId"
    return None, None


# ---------------------------------------------------------------------------
# Coverage: one entry per source, partial is never empty.

class Coverage:
    def __init__(self):
        self.sources = {}

    def source(self, name, root=None):
        if name not in self.sources:
            self.sources[name] = {"source": name, "root": root, "status": "complete",
                                  "items": 0, "errors": [], "notes": []}
        elif root and not self.sources[name]["root"]:
            self.sources[name]["root"] = root
        return self.sources[name]

    def error(self, name, message, status="partial"):
        src = self.source(name)
        src["errors"].append(message)
        order = {"complete": 0, "partial": 1, "unavailable": 2}
        if order.get(status, 1) > order.get(src["status"], 0):
            src["status"] = status

    def note(self, name, message):
        self.source(name)["notes"].append(message)

    def complete(self):
        return all(s["status"] == "complete" for s in self.sources.values())

    def as_list(self):
        return [self.sources[k] for k in sorted(self.sources)]


# ---------------------------------------------------------------------------
# Adapters. Each returns observations: dicts with the native binding, the
# runtime facts and the route metadata. The catalog turns them into items.

def scan_claude(cov, tmux, registry):
    root = claude_config_dir()
    sessions_dir = os.path.join(root, "sessions")
    src = cov.source("claude", sessions_dir)
    cov.note("claude", "only this configuration root is scanned; a profile "
             "with its own CLAUDE_CONFIG_DIR is not covered")
    out = []
    try:
        names = os.listdir(sessions_dir)
    except FileNotFoundError:
        cov.note("claude", "no sessions directory: no Claude conversation has run here")
        return out
    except OSError as exc:
        cov.error("claude", "cannot list the sessions directory (%s)" % exc.__class__.__name__, "unavailable")
        return out
    stale = malformed = 0
    for fname in sorted(names):
        m = re.match(r"^([0-9]{1,10})\.json\Z", fname)
        if not m:
            continue
        pid = int(m.group(1))
        try:
            record = read_json(os.path.join(sessions_dir, fname))
        except FileNotFoundError:
            continue    # the process exited while we listed
        except (OSError, ValueError):
            malformed += 1
            continue
        if (not isinstance(record, dict) or record.get("pid") != pid
                or not isinstance(record.get("sessionId"), str)
                or not NATIVE_ID_RE.match(record["sessionId"])
                or record.get("procStart") is None):
            malformed += 1
            continue
        info = proc_stat(pid)
        if info is None or info[1] != str(record.get("procStart")):
            stale += 1
            continue
        argv = proc_cmdline(pid)
        parent_argv = proc_cmdline(info[0])
        daemon_child = (record.get("entrypoint") == "sdk-cli"
                        and "remote-control" in parent_argv)
        pane = None
        container = None
        container_source = None
        tm = record.get("tmux")
        if isinstance(tm, str) and ":" in tm:
            rec_name, _, coords = tm.partition(":")
            pane = coords.rpartition(".")[2] or None
            if pane and pane in tmux.panes:
                container = tmux.panes[pane]
                container_source = "tmux-pane"
            elif SESSION_NAME_RE.match(rec_name):
                container = rec_name
                container_source = "record-only"
        sock = record.get("messagingSocketPath")
        route = {"kind": "claude-uds", "status": "metadata-only",
                 "messagingSocketPath": sock if isinstance(sock, str) else None,
                 "socketPresent": bool(isinstance(sock, str) and os.path.exists(sock))}
        route.update(permission_mode(argv))
        status = record.get("status")
        out.append({
            "harness": "claude",
            "stateRoot": {"kind": "claude-config", "path": root},
            "nativeId": record["sessionId"],
            "title": clean_text(record.get("name")),
            "titleSource": clean_text(record.get("nameSource"), 32),
            "cwd": clean_text(record.get("cwd"), 4096),
            "residency": "loaded",
            "turnState": {"busy": "active", "idle": "idle"}.get(status, "unknown"),
            "nativeStatus": clean_text(status, 64),
            "runtime": {"kind": "claude-daemon-child" if daemon_child else "claude-tui",
                        "pid": pid, "daemonPid": info[0] if daemon_child else None,
                        "version": clean_text(record.get("version"), 64),
                        "tmuxPane": pane},
            "container": container,
            "containerSource": container_source,
            "activation": "claude-pid:%d:%s" % (pid, info[1]),
            "provenance": ["claude-session-record:" + os.path.join(sessions_dir, fname),
                           "proc-start-verified"],
            "routes": [route],
        })
    # A stopped Claude TUI session is a cold container: the supervisor
    # recorded which native conversation it holds, and discover() only
    # reports it when the catalog already bound that conversation to the
    # SAME managed session identity (boxSessionId), so a deleted session's
    # reused name never inherits it. Daemon children have no such record.
    live_native = {o["nativeId"] for o in out}
    for name in sorted(registry):
        entry = registry[name]
        if entry.get("agent") != "claude" or container_kind(entry) != "tui":
            continue
        if not tmux.ok or name in tmux.sessions:
            continue
        native, how = session_native_hint(name)
        if native is None or native in live_native:
            continue
        out.append({
            "harness": "claude",
            "stateRoot": {"kind": "claude-config", "path": root},
            "nativeId": native, "title": None, "titleSource": None,
            "cwd": clean_text(entry.get("workingDirectory"), 4096),
            "residency": "cold", "turnState": "unknown", "nativeStatus": None,
            "runtime": {"kind": "claude-tui", "pid": None, "daemonPid": None,
                        "version": None, "tmuxPane": None},
            "container": name, "containerSource": "registry",
            "requireSessionId": entry.get("boxSessionId"),
            "activation": "cold",
            "provenance": ["agent-box-supervisor:" + how],
            "routes": [],
        })
    src["items"] = len(out)
    if stale:
        cov.note("claude", "%d record(s) of exited processes skipped" % stale)
    if malformed:
        cov.error("claude", "%d malformed session record(s) could not be read" % malformed)
    return out


def scan_codex_tui(cov, tmux, registry):
    cov.source("codex-tui", os.path.join(agent_box_state_dir(), "live-session-id"))
    out = []
    root = codex_home()
    for name in sorted(registry):
        entry = registry[name]
        if entry.get("agent") != "codex" or container_kind(entry) != "tui":
            continue
        native, how = session_native_hint(name)
        live = tmux.ok and name in tmux.sessions and entry.get("died") is None
        if native is None:
            if live:
                cov.error("codex-tui", "live Codex session %s has no recorded thread" % name)
            continue
        if not tmux.ok:
            residency = "unknown"
        else:
            residency = "loaded" if live else "cold"
        out.append({
            "harness": "codex",
            "stateRoot": {"kind": "codex-home", "path": root},
            "nativeId": native,
            "title": None, "titleSource": None,
            "cwd": clean_text(entry.get("workingDirectory"), 4096),
            "residency": residency,
            "turnState": "unknown",
            "nativeStatus": None,
            "runtime": {"kind": "codex-tui", "pid": None, "daemonPid": None,
                        "version": None, "tmuxPane": None},
            "container": name,
            "containerSource": "registry",
            "requireSessionId": entry.get("boxSessionId"),
            "activation": "codex-tui:%s:%s" % (name, entry.get("boxSessionId") or "-"),
            "provenance": ["agent-box-supervisor:" + how],
            "routes": [{"kind": "codex-queue", "status": "metadata-only", "thread": native}],
        })
    if not tmux.ok:
        cov.error("codex-tui", "tmux could not be asked which sessions are live: " + (tmux.error or ""))
    cov.note("codex-tui", "CODEX_HOME of the session is assumed to be this caller's")
    cov.source("codex-tui")["items"] = len(out)
    return out


def codex_binary():
    explicit = os.environ.get("AGENT_BOX_CONVERSATION_CODEX_BIN")
    if explicit:
        return explicit
    for part in (os.environ.get("AGENT_BOX_AGENT_BINS") or "").split():
        name, _, path = part.partition("=")
        if name == "codex" and path and os.access(path, os.X_OK):
            return path
    return shutil.which("codex")


def codex_turn_state(status):
    kind = status.get("type") if isinstance(status, dict) else status
    flags = status.get("activeFlags") if isinstance(status, dict) else None
    if kind == "active":
        if isinstance(flags, list) and any("waiting" in str(f).lower() for f in flags):
            return "blocked"
        return "active"
    if kind == "idle":
        return "idle"
    return "unknown"


def scan_codex_daemon(cov, tmux, registry):
    daemons = [n for n, e in registry.items()
               if e.get("agent") == "codex" and container_kind(e) == "daemon"]
    live_daemons = [n for n in daemons if tmux.ok and n in tmux.sessions]
    root = codex_home()
    cov.source("codex-daemon", root)
    out = []
    timeout = float(os.environ.get("AGENT_BOX_CONVERSATION_CODEX_TIMEOUT") or "5")
    binary = codex_binary()
    if not binary:
        if daemons:
            cov.error("codex-daemon", "no codex binary to ask whether its daemon runs", "unavailable")
        else:
            cov.note("codex-daemon", "no codex binary and no Codex daemon session")
        return out
    env = dict(os.environ)
    try:
        proc = subprocess.run([binary, "app-server", "daemon", "version"],
                              capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        cov.error("codex-daemon", "codex app-server daemon version timed out", "unavailable")
        return out
    except OSError as exc:
        cov.error("codex-daemon", "codex did not run (%s)" % exc.__class__.__name__, "unavailable")
        return out
    info = codexctl_daemon_info(proc.stdout) if proc.returncode == 0 else None
    sock = codexctl_daemon_socket(proc.stdout) if info else None
    if sock is None:
        if live_daemons:
            cov.error("codex-daemon", "session %s is live but its app-server daemon is not running"
                      % ", ".join(sorted(live_daemons)), "unavailable")
        else:
            cov.note("codex-daemon", "no running Codex app-server daemon")
        return out
    cov.source("codex-daemon")["root"] = sock
    container = live_daemons[0] if len(live_daemons) == 1 else None
    if len(live_daemons) > 1:
        cov.note("codex-daemon", "several Codex daemon sessions are live; threads are not attributed to one")
    try:
        st = os.stat(sock)
        activation = "codex-daemon:" + hashlib.sha256(
            ("%s:%d:%d" % (sock, st.st_ino, int(st.st_mtime))).encode()).hexdigest()[:16]
    except OSError:
        activation = "codex-daemon:unknown"
    version = clean_text(info.get("appServerVersion"), 64)
    try:
        with CodexControlConnection(sock, timeout=timeout,
                                    client_name="agent-box-conversation") as conn:
            ids = []
            cursor = None
            for _ in range(CODEX_PAGE_MAX):
                page = conn.call("thread/loaded/list", {"cursor": cursor} if cursor else {})
                if not isinstance(page, dict) or not isinstance(page.get("data"), list):
                    raise CodexControlError("thread/loaded/list returned an unexpected shape")
                for tid in page["data"]:
                    tid = tid.get("id") if isinstance(tid, dict) else tid
                    if isinstance(tid, str) and NATIVE_ID_RE.match(tid) and tid not in ids:
                        ids.append(tid)
                cursor = page.get("nextCursor")
                if not cursor:
                    break
            else:
                cov.error("codex-daemon", "thread/loaded/list still had pages after %d; truncated" % CODEX_PAGE_MAX)
            for tid in ids:
                obs = {
                    "harness": "codex",
                    "stateRoot": {"kind": "codex-home", "path": root},
                    "nativeId": tid,
                    "title": None, "titleSource": None, "cwd": None,
                    "residency": "loaded", "turnState": "unknown", "nativeStatus": None,
                    "runtime": {"kind": "codex-daemon-thread", "pid": None, "daemonPid": None,
                                "version": version, "tmuxPane": None},
                    "container": container,
                    "containerSource": "registry" if container else None,
                    "activation": activation,
                    "provenance": ["codex-app-server:thread/loaded/list"],
                    "routes": [{"kind": "codex-queue", "status": "metadata-only", "thread": tid,
                                "daemonSocket": sock}],
                }
                try:
                    detail = conn.call("thread/read", {"threadId": tid, "includeTurns": False})
                    thread = detail.get("thread") if isinstance(detail, dict) else None
                    if isinstance(thread, dict):
                        obs["title"] = clean_text(thread.get("name"))
                        obs["titleSource"] = "codex-thread-name" if obs["title"] else None
                        obs["cwd"] = clean_text(thread.get("cwd"), 4096)
                        obs["turnState"] = codex_turn_state(thread.get("status"))
                        status = thread.get("status")
                        obs["nativeStatus"] = clean_text(
                            status.get("type") if isinstance(status, dict) else status, 64)
                        obs["provenance"].append("codex-app-server:thread/read(includeTurns=false)")
                except CodexControlError as exc:
                    if "timed out" in str(exc):
                        raise
                    cov.error("codex-daemon", "thread/read failed for one loaded thread")
                out.append(obs)
    except CodexControlError as exc:
        cov.error("codex-daemon", "control socket: %s" % clean_text(str(exc), 120))
    except (OSError, ValueError) as exc:
        cov.error("codex-daemon", "control socket unavailable (%s)" % exc.__class__.__name__)
    cov.source("codex-daemon")["items"] = len(out)
    return out


# ---------------------------------------------------------------------------
# The persistent catalog. One JSON file under flock, replaced atomically.
# Entries are never deleted, so an ID is never reused.

def binding_key(user, harness, state_root, native_id):
    raw = json.dumps([user, harness, state_root, native_id], separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


@contextlib.contextmanager
def catalog_lock():
    directory = state_dir()
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd = os.open(os.path.join(directory, "catalog.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES) or time.monotonic() > deadline:
                    raise Failure("capacity_refused", "the conversation catalog is locked by another writer",
                                  retryable=True, exit_code=75)
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def catalog_path():
    return os.path.join(state_dir(), "catalog.json")


def load_catalog():
    try:
        data = read_json(catalog_path())
    except FileNotFoundError:
        return {"version": CATALOG_VERSION, "bindings": {}}
    except (OSError, ValueError) as exc:
        # Never overwrite a catalog we cannot read: that would mint new IDs
        # for every conversation and break every address already handed out.
        raise Failure("catalog_unreadable", "cannot read %s (%s)" % (catalog_path(), exc.__class__.__name__))
    if not isinstance(data, dict) or not isinstance(data.get("bindings"), dict):
        raise Failure("catalog_unreadable", "%s has an unexpected shape" % catalog_path())
    if data.get("version") != CATALOG_VERSION:
        raise Failure("catalog_unreadable", "%s has catalog version %r, expected %d"
                      % (catalog_path(), data.get("version"), CATALOG_VERSION))
    return data


def save_catalog(data):
    directory = state_dir()
    fd, tmp = tempfile.mkstemp(prefix=".catalog.", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, catalog_path())
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    with contextlib.suppress(OSError):
        dfd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)


def bind(catalog, user, obs, registry, now):
    """Find or mint the conversation for one observation. Returns the
    catalog entry; mutates the catalog."""
    key = binding_key(user, obs["harness"], obs["stateRoot"]["path"], obs["nativeId"])
    bindings = catalog["bindings"]
    entry = bindings.get(key)
    container = obs.get("container")
    reg = registry.get(container) if container else None
    session = {"id": reg.get("boxSessionId") if reg else None, "name": container}
    if entry is None:
        used = {e.get("id") for e in bindings.values()}
        new_id = str(uuid.uuid4())
        while new_id in used:
            new_id = str(uuid.uuid4())
        entry = bindings[key] = {
            "id": new_id, "user": user, "harness": obs["harness"],
            "stateRoot": obs["stateRoot"], "nativeId": obs["nativeId"],
            "createdAt": now, "revision": 1, "managedSession": session,
        }
    elif session["id"] and entry.get("managedSession", {}).get("id") != session["id"]:
        # The same native conversation now runs in another managed session
        # (a resume elsewhere). That is a proven continuation of the native
        # binding, so the ID stays and the revision moves.
        entry["revision"] = int(entry.get("revision") or 1) + 1
        entry["managedSession"] = session
    elif session["name"] and entry.get("managedSession", {}).get("name") != session["name"] and not session["id"]:
        entry["managedSession"] = session
    entry["lastObservedAt"] = now
    entry["lastObserved"] = {"title": obs.get("title"), "cwd": obs.get("cwd"),
                             "runtimeKind": obs["runtime"]["kind"]}
    return entry


def capabilities():
    return {
        "discover": {"status": "supported", "reason": "found by a verified read-only source"},
        "send": {"status": "unsupported", "reason": SEND_REASON},
        "inspectHistory": {"status": "unsupported", "reason": HISTORY_REASON},
        "activateExact": {"status": "unsupported", "reason": ACTIVATE_REASON},
    }


def item_from(entry, obs, registry, observed_at, conflict):
    container = obs.get("container") if obs else entry.get("managedSession", {}).get("name")
    reg = registry.get(container) if container else None
    managed = {"id": (reg or {}).get("boxSessionId") if obs else entry.get("managedSession", {}).get("id"),
               "name": container,
               "kind": container_kind(reg) if reg else ("unmanaged" if container else None),
               "source": obs.get("containerSource") if obs else "catalog"}
    item = {
        "id": entry["id"],
        "address": "conversation:" + entry["id"],
        "harness": entry["harness"],
        "title": obs.get("title") if obs else (entry.get("lastObserved") or {}).get("title"),
        "cwd": obs.get("cwd") if obs else (entry.get("lastObserved") or {}).get("cwd"),
        "managedSession": managed,
        "native": {"id": entry["nativeId"], "stateRoot": entry["stateRoot"]},
        "residency": obs["residency"] if obs else "historical",
        "turnState": obs["turnState"] if obs else "unknown",
        "nativeStatus": obs.get("nativeStatus") if obs else None,
        "runtime": obs["runtime"] if obs else None,
        "activation": ({"id": obs["activation"], "observedAt": observed_at}
                       if obs and obs["residency"] == "loaded" else None),
        "binding": {"revision": entry.get("revision", 1), "createdAt": entry.get("createdAt"),
                    "lastObservedAt": entry.get("lastObservedAt"), "conflict": conflict},
        "provenance": obs["provenance"] if obs else ["catalog"],
        "routes": obs["routes"] if obs else [],
        "capabilities": capabilities(),
        "ownership": {"status": "unknown", "reason": OWNERSHIP_REASON, "claims": []},
    }
    if conflict:
        item["turnState"] = "unknown"
        item["capabilities"]["discover"] = {
            "status": "unverified",
            "reason": "two live runtimes claim this native conversation; neither is "
                      "treated as its writer"}
    return item


def discover(include_historical=False):
    """Run every adapter, bind observations in the catalog, and return
    (items, coverage, containers, observed_at). Writes only the catalog."""
    cov = Coverage()
    tmux = Tmux()
    registry = load_registry(cov)
    observations = []
    observations += scan_claude(cov, tmux, registry)
    observations += scan_codex_tui(cov, tmux, registry)
    observations += scan_codex_daemon(cov, tmux, registry)
    observed_at = now_iso()
    user = user_name()
    items = []
    with catalog_lock():
        catalog = load_catalog()
        before = json.dumps(catalog, sort_keys=True)
        grouped = {}
        for obs in observations:
            # A Codex TUI binding only names its session's current thread
            # when that session is the one the catalog last saw it in: a
            # deleted session's name reused by a new one carries a new
            # boxSessionId and so never inherits the old binding.
            if obs.get("residency") == "cold":
                key = binding_key(user, obs["harness"], obs["stateRoot"]["path"], obs["nativeId"])
                old = catalog["bindings"].get(key)
                want = obs.get("requireSessionId")
                if old is None or not want or old.get("managedSession", {}).get("id") != want:
                    continue
            entry = bind(catalog, user, obs, registry, observed_at)
            grouped.setdefault(entry["id"], (entry, []))[1].append(obs)
        for cid, (entry, group) in grouped.items():
            loaded = [o for o in group if o["residency"] == "loaded"]
            conflict = len({o["activation"] for o in loaded}) > 1
            items.append(item_from(entry, (loaded or group)[0], registry, observed_at, conflict))
        if include_historical:
            for entry in catalog["bindings"].values():
                if entry["id"] not in grouped:
                    items.append(item_from(entry, None, registry, observed_at, False))
        if json.dumps(catalog, sort_keys=True) != before:
            save_catalog(catalog)
    for item in items:
        for o in grouped.get(item["id"], (None, []))[1]:
            if o is not None and item["binding"]["conflict"]:
                item.setdefault("conflictingRuntimes", []).append(o["runtime"])
    containers = []
    names = set(registry) | (tmux.sessions if tmux.ok else set())
    for name in sorted(names):
        reg = registry.get(name)
        live = (name in tmux.sessions) if tmux.ok else None
        containers.append({
            "name": name,
            "id": (reg or {}).get("boxSessionId"),
            "harness": (reg or {}).get("agent"),
            "kind": container_kind(reg) if reg else "unmanaged",
            "live": live,
            "stopped": bool((reg or {}).get("stopped")),
            "died": (reg or {}).get("died"),
            "conversations": sorted(i["id"] for i in items
                                    if i["managedSession"]["name"] == name),
            "routes": [],
        })
    if not tmux.ok:
        cov.error("tmux", tmux.error or "tmux unavailable", "unavailable")
    else:
        cov.source("tmux", "tmux -L agent-box")["items"] = len(tmux.sessions)
    items.sort(key=lambda i: (i["managedSession"]["name"] or "~", i["harness"], i["id"]))
    return items, cov, containers, observed_at


# ---------------------------------------------------------------------------
# Operations: one backend for the CLI and the MCP facade.

def parse_cursor(cursor):
    if cursor in (None, ""):
        return 0
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor.encode() + b"=" * (-len(cursor) % 4)))
        offset = int(data["o"])
        if data.get("v") != 1 or offset < 0:
            raise ValueError
        return offset
    except (ValueError, KeyError, TypeError):
        raise Failure("invalid_input", "invalid cursor", exit_code=2)


def make_cursor(offset):
    return base64.urlsafe_b64encode(json.dumps({"v": 1, "o": offset}).encode()).decode().rstrip("=")


def op_list(harness=None, session=None, residency=None, historical=False, limit=None, cursor=None):
    if harness is not None and harness not in HARNESSES:
        raise Failure("invalid_input", "harness must be one of: " + ", ".join(HARNESSES), exit_code=2)
    if residency is not None and residency not in RESIDENCIES:
        raise Failure("invalid_input", "residency must be one of: " + ", ".join(RESIDENCIES), exit_code=2)
    if limit is None:
        limit = LIST_DEFAULT_LIMIT
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > LIST_MAX_LIMIT:
        raise Failure("invalid_input", "limit must be 1..%d" % LIST_MAX_LIMIT, exit_code=2)
    offset = parse_cursor(cursor)
    items, cov, containers, observed_at = discover(include_historical=historical or residency == "historical")
    if harness:
        items = [i for i in items if i["harness"] == harness]
    if session:
        items = [i for i in items if i["managedSession"]["name"] == session]
        containers = [c for c in containers if c["name"] == session]
    if residency:
        items = [i for i in items if i["residency"] == residency]
    page = items[offset:offset + limit]
    nxt = make_cursor(offset + limit) if offset + limit < len(items) else None
    return {
        "schemaVersion": SCHEMA_VERSION, "kind": "conversation-list",
        "observedAt": observed_at, "scope": "historical" if historical else "registered+loaded",
        "complete": cov.complete(), "total": len(items),
        "items": page, "nextCursor": nxt,
        "coverage": cov.as_list(), "containers": containers,
    }


def op_inspect(ident):
    if not isinstance(ident, str):
        raise Failure("invalid_input", "a conversation ID is required", exit_code=2)
    m = CONVERSATION_ID_RE.match(ident.strip())
    if not m:
        raise Failure("invalid_input", "not a conversation ID or address: use the id or "
                      "address that list returned", exit_code=2)
    items, cov, _, observed_at = discover(include_historical=True)
    for item in items:
        if item["id"] == m.group(1):
            return {"schemaVersion": SCHEMA_VERSION, "kind": "conversation",
                    "observedAt": observed_at, "complete": cov.complete(),
                    "conversation": item, "coverage": cov.as_list()}
    raise Failure("target_not_found", "no conversation with that ID in this user's catalog")


def resolve_self(mode):
    """Exact caller from native evidence; never a guess."""
    items, cov, _, observed_at = discover()
    evidence = []
    by_pid = {}
    for item in items:
        rt = item.get("runtime") or {}
        if item["harness"] == "claude" and rt.get("pid") and item["residency"] == "loaded":
            by_pid[rt["pid"]] = item
    chain = self_ancestry()
    nearest = None
    for pid, _start in chain:
        if pid in by_pid:
            nearest = ("claude", pid)
            break
        argv = proc_cmdline(pid)
        if argv and os.path.basename(argv[0]).startswith("codex"):
            nearest = ("codex", pid)
            break

    def unresolved(reason):
        return {"schemaVersion": SCHEMA_VERSION, "kind": "conversation-self",
                "observedAt": observed_at, "status": "identity_unresolved",
                "conversation": None, "reason": reason, "evidence": evidence,
                "mode": mode, "complete": cov.complete(), "coverage": cov.as_list()}

    def resolved(item):
        return {"schemaVersion": SCHEMA_VERSION, "kind": "conversation-self",
                "observedAt": observed_at, "status": "resolved",
                "conversation": item, "reason": None, "evidence": evidence,
                "mode": mode, "complete": cov.complete(), "coverage": cov.as_list()}

    env_pid = os.environ.get("CLAUDE_PID")
    env_sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if nearest and nearest[0] == "claude":
        item = by_pid[nearest[1]]
        evidence.append("process ancestor %d has a live Claude session record "
                        "with a matching start time" % nearest[1])
        if env_pid:
            if env_pid != str(nearest[1]):
                return unresolved("CLAUDE_PID=%s is not the nearest live Claude ancestor (%d)"
                                  % (clean_text(env_pid, 20), nearest[1]))
            evidence.append("CLAUDE_PID matches that ancestor")
        if env_sid and env_sid != item["native"]["id"]:
            if mode == "mcp":
                # PR #1109: an MCP server in a daemon child sees a different
                # session ID than Bash does. The ancestor's record is the
                # verified source; the env value is only noted.
                evidence.append("CLAUDE_CODE_SESSION_ID in this MCP process differs from the "
                                "record; the verified record wins")
            else:
                return unresolved("CLAUDE_CODE_SESSION_ID does not match the live record of "
                                  "process %d" % nearest[1])
        elif env_sid:
            evidence.append("CLAUDE_CODE_SESSION_ID matches the record")
        return resolved(item)
    if nearest is None and (env_pid or env_sid):
        if env_pid and env_pid.isdigit():
            evidence.append("CLAUDE_PID=%s is not a live, verified process ancestor" % env_pid)
        return unresolved("Claude environment present but no live Claude session record "
                          "is a process ancestor of this caller")
    thread_env = {}
    for var in ("CODEX_THREAD_ID", "LOCAL_WEBHOOK_CODEX_THREAD"):
        value = os.environ.get(var)
        if value:
            thread_env[var] = value.strip().lower()
    if thread_env:
        if len(set(thread_env.values())) > 1:
            return unresolved("CODEX_THREAD_ID and LOCAL_WEBHOOK_CODEX_THREAD disagree")
        thread = next(iter(thread_env.values()))
        evidence.append("thread from " + ", ".join(sorted(thread_env)))
        if nearest is None:
            evidence.append("no codex process is an ancestor of this caller")
            return unresolved("a Codex thread is named in the environment but no codex "
                              "process is a process ancestor of this caller")
        matches = [i for i in items if i["harness"] == "codex"
                   and i["native"]["id"].lower() == thread and i["residency"] == "loaded"]
        if len(matches) != 1:
            return unresolved("the Codex thread in the environment is %s"
                              % ("not a loaded conversation in the catalog" if not matches
                                 else "bound to more than one loaded conversation"))
        evidence.append("thread is loaded per %s" % matches[0]["provenance"][0])
        return resolved(matches[0])
    if not cov.complete():
        evidence.append("discovery coverage is partial")
    return unresolved("no native conversation context: neither a live Claude ancestor "
                      "nor a verified Codex thread")


# ---------------------------------------------------------------------------
# Human output. Metadata is untrusted: clean_text already removed control
# characters, and nothing here is passed to a shell.

def human_list(result):
    lines = []
    by_container = {}
    for item in result["items"]:
        by_container.setdefault(item["managedSession"]["name"] or "(no managed session)", []).append(item)
    kinds = {c["name"]: c for c in result["containers"]}
    for name in sorted(set(by_container) | set(kinds)):
        c = kinds.get(name)
        label = name
        if c:
            state = "live" if c["live"] else ("stopped" if c["stopped"] else "not running")
            if c["died"] is not None:
                state = "died(%s)" % c["died"]
            label = "%s [%s %s, %s]" % (name, c["harness"] or "?", c["kind"], state)
        lines.append(label)
        rows = by_container.get(name, [])
        if not rows and c and c["kind"] == "shell":
            lines.append("    (shell: no conversations, no routes)")
        for item in rows:
            lines.append("    %s  %s %s/%s  %s" % (
                item["address"], item["harness"], item["residency"], item["turnState"],
                item["title"] or "(untitled)"))
    if result["nextCursor"]:
        lines.append("more: --cursor %s" % result["nextCursor"])
    if not result["complete"]:
        lines.append("COVERAGE IS PARTIAL - missing results are not proof of absence:")
    for src in result["coverage"]:
        for err in src["errors"]:
            lines.append("  %s: %s" % (src["source"], err))
    return "\n".join(lines)


def human_item(item):
    out = ["%s" % item["address"],
           "  harness:   %s (%s)" % (item["harness"], (item.get("runtime") or {}).get("kind")),
           "  title:     %s" % (item["title"] or "(untitled)"),
           "  cwd:       %s" % (item["cwd"] or "-"),
           "  session:   %s" % (item["managedSession"]["name"] or "-"),
           "  native:    %s" % item["native"]["id"],
           "  residency: %s, turn %s" % (item["residency"], item["turnState"])]
    for route in item["routes"]:
        out.append("  route:     %s (%s)" % (route["kind"], route["status"]))
    for cap, val in sorted(item["capabilities"].items()):
        out.append("  %-14s %s - %s" % (cap + ":", val["status"], val["reason"]))
    return "\n".join(out)


def emit(result, as_json, human):
    if as_json:
        json.dump(result, sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
    else:
        print(human(result))


# ---------------------------------------------------------------------------
# MCP facade: newline-delimited JSON-RPC over stdio, the same backend.

MCP_TOOLS = [
    {"name": "list_conversations",
     "description": "List this user's Claude and Codex conversations on this box, with "
                    "stable addresses, residency, turn state, capabilities and per-source "
                    "coverage. Read-only: starts, resumes and messages nothing.",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
         "harness": {"type": "string", "enum": list(HARNESSES)},
         "session": {"type": "string", "description": "managed session name"},
         "residency": {"type": "string", "enum": list(RESIDENCIES)},
         "includeHistorical": {"type": "boolean"},
         "limit": {"type": "integer", "minimum": 1, "maximum": LIST_MAX_LIMIT},
         "cursor": {"type": "string"}}}},
    {"name": "get_conversation",
     "description": "Inspect one conversation by the id or address list_conversations returned.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["id"],
                     "properties": {"id": {"type": "string"}}}},
    {"name": "get_current_conversation",
     "description": "This caller's own conversation address, verified against native "
                    "evidence; identity_unresolved rather than a guess.",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}}},
]


def mcp_call(name, args):
    args = args if isinstance(args, dict) else {}
    if name == "list_conversations":
        return op_list(harness=args.get("harness"), session=args.get("session"),
                       residency=args.get("residency"),
                       historical=bool(args.get("includeHistorical")),
                       limit=args.get("limit"), cursor=args.get("cursor"))
    if name == "get_conversation":
        return op_inspect(args.get("id"))
    if name == "get_current_conversation":
        return resolve_self("mcp")
    raise Failure("invalid_input", "unknown tool", exit_code=2)


def mcp_serve(stdin, stdout):
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
            stdout.write(json.dumps(reply) + "\n")
            stdout.flush()
            continue
        if not isinstance(msg, dict) or "id" not in msg:
            continue    # a notification
        method = msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        reply = {"jsonrpc": "2.0", "id": msg["id"]}
        if method == "initialize":
            reply["result"] = {
                "protocolVersion": params.get("protocolVersion") or "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "agent-box-conversation", "version": str(SCHEMA_VERSION)}}
        elif method == "ping":
            reply["result"] = {}
        elif method == "tools/list":
            reply["result"] = {"tools": MCP_TOOLS}
        elif method == "tools/call":
            try:
                result = mcp_call(params.get("name"), params.get("arguments"))
                is_error = result.get("status") == "identity_unresolved"
            except Failure as exc:
                result, is_error = exc.as_dict(), True
            except Exception as exc:    # one bad call must not end the server
                result = Failure("internal_error", "%s while answering" % exc.__class__.__name__).as_dict()
                is_error = True
            reply["result"] = {"content": [{"type": "text", "text": json.dumps(result, sort_keys=True)}],
                               "structuredContent": result, "isError": is_error}
        else:
            reply["error"] = {"code": -32601, "message": "method not found"}
        stdout.write(json.dumps(reply) + "\n")
        stdout.flush()
    return 0


# ---------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="agent-box-conversation",
        description="Read-only conversation catalog: discover Claude and Codex "
                    "conversations on this box, with stable addresses. Starts, "
                    "resumes and messages nothing.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_list = sub.add_parser("list", help="list conversations")
    p_list.add_argument("--json", action="store_true")
    p_list.add_argument("--harness", choices=HARNESSES)
    p_list.add_argument("--session", help="managed session name")
    p_list.add_argument("--residency", choices=RESIDENCIES)
    p_list.add_argument("--historical", action="store_true",
                        help="also list catalogued conversations that are not loaded")
    p_list.add_argument("--limit", type=int)
    p_list.add_argument("--cursor")
    p_inspect = sub.add_parser("inspect", help="inspect one conversation")
    p_inspect.add_argument("id")
    p_inspect.add_argument("--json", action="store_true")
    p_who = sub.add_parser("whoami", help="this caller's own conversation")
    p_who.add_argument("--json", action="store_true")
    sub.add_parser("mcp", help="serve the same operations as MCP tools on stdio")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code not in (0, None) else 0
    try:
        if args.cmd == "mcp":
            return mcp_serve(sys.stdin, sys.stdout)
        if args.cmd == "list":
            result = op_list(harness=args.harness, session=args.session, residency=args.residency,
                             historical=args.historical, limit=args.limit, cursor=args.cursor)
            emit(result, args.json, human_list)
            return 0
        if args.cmd == "inspect":
            result = op_inspect(args.id)
            emit(result, args.json, lambda r: human_item(r["conversation"]))
            return 0
        result = resolve_self("cli")
        emit(result, args.json, lambda r: (r["conversation"]["address"] if r["conversation"]
                                           else "identity_unresolved: " + r["reason"]))
        return 0 if result["status"] == "resolved" else 1
    except Failure as exc:
        if getattr(args, "json", False):
            json.dump(exc.as_dict(), sys.stdout, indent=2, sort_keys=True)
            sys.stdout.write("\n")
        print("agent-box-conversation: %s: %s" % (exc.code, exc.message), file=sys.stderr)
        return exc.exit_code


if __name__ == "__main__":
    sys.exit(main())
