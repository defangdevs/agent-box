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
import calendar
import contextlib
import hashlib
import json
import os
import pwd
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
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


def stamp_micros(text):
    """Microseconds since the epoch of a catalog observation time, or 0."""
    try:
        whole = calendar.timegm(time.strptime(text[:19], "%Y-%m-%dT%H:%M:%S"))
        micro = int(text[20:26]) if len(text) >= 27 and text[19] == "." else 0
    except (TypeError, ValueError):
        return 0
    return whole * 1000000 + micro


def micros_stamp(micros):
    """A fixed-width UTC time with microseconds. The catalog's observation
    times use it, so two writes in one second still order."""
    return (time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(micros // 1000000))
            + ".%06dZ" % (micros % 1000000))


def now_stamp():
    return micros_stamp(int(time.time() * 1000000))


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


def proc_environ(pid):
    try:
        with open(os.path.join(proc_root(), str(pid), "environ"), "rb") as fh:
            raw = fh.read(1 << 20)
    except OSError:
        return None
    env = {}
    for part in raw.split(b"\0"):
        key, sep, value = part.partition(b"=")
        if sep:
            env[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return env


class ProcTree:
    """Children by parent, read once and only when asked."""

    def __init__(self):
        self.children = None

    def descendants(self, roots, limit=4096):
        """PIDs under `roots`, nearest first, roots included."""
        if self.children is None:
            self.children = {}
            try:
                names = os.listdir(proc_root())
            except OSError:
                names = []
            for name in names:
                if name.isdigit():
                    st = proc_stat(name)
                    if st:
                        self.children.setdefault(st[0], []).append(int(name))
        queue = list(roots)
        seen = set()
        while queue and len(seen) < limit:
            pid = queue.pop(0)
            if pid in seen:
                continue
            seen.add(pid)
            yield pid
            queue.extend(sorted(self.children.get(pid, [])))


CODEX_BASENAMES = ("codex", ".codex-wrapped")
# codex subcommands that are not the interactive TUI a session launches.
CODEX_NON_TUI = frozenset((
    "exec", "e", "app-server", "mcp", "mcp-server", "login", "logout", "apply", "a",
    "cloud", "completion", "sandbox", "debug", "proto", "help", "features", "queue"))


def is_session_codex_tui(argv, thread):
    """Whether argv can be the registered session's interactive TUI: no
    non-TUI subcommand, and a `resume` names this thread if it names one."""
    rest = argv[1:]
    # Words after `--` are positionals (the resume target and the resume
    # prompt), never subcommands: a prompt that reads `exec` is not one.
    options = rest[:rest.index("--")] if "--" in rest else rest
    if any(a in CODEX_NON_TUI for a in options):
        return False
    if "resume" in rest:
        after = rest[rest.index("resume") + 1:]
        named = [a for a in after if UUID_RE.match(a)]
        if named and named[0].lower() != thread.lower():
            return False
    return True


def codex_process_root(pid):
    """(starttime, CODEX_HOME root) one codex process really uses, or None
    when it cannot be verified. A relative CODEX_HOME is resolved against
    the PROCESS's working directory, never the caller's; the start time is
    read again after the environment, so a PID reused between the two reads
    is never paired with another process's root."""
    st = proc_stat(pid)
    env = proc_environ(pid)
    if st is None or env is None:
        return None
    root = env.get("CODEX_HOME") or os.path.join(env.get("HOME") or home_dir(), ".codex")
    if not os.path.isabs(root):
        try:
            cwd = os.readlink(os.path.join(proc_root(), str(pid), "cwd"))
        except OSError:
            return None
        if not os.path.isabs(cwd):
            return None
        root = os.path.join(cwd, root)
    again = proc_stat(pid)
    if again is None or again[1] != st[1]:
        return None
    return st[1], os.path.realpath(root)


def codex_tui_process(tree, pane_pids, thread):
    """(pid, starttime, CODEX_HOME root) of the codex TUI under a session's
    panes, or None. Only a process that can be the session's TUI counts
    (not `codex exec` and the like, not a resume of another thread), and
    every such process must verify and agree on the root; otherwise the
    registered TUI's root is not known and None is returned rather than
    another process's root."""
    found = []
    for pid in tree.descendants(pane_pids):
        argv = proc_cmdline(pid)
        if not argv or os.path.basename(argv[0]) not in CODEX_BASENAMES:
            continue
        if not is_session_codex_tui(argv, thread):
            continue
        got = codex_process_root(pid)
        if got is None:
            return None
        found.append((pid, got[0], got[1]))
    if not found or len({f[2] for f in found}) != 1:
        return None
    return found[0]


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
        self.pane_pids = {}
        self.error = None
        binary = os.environ.get("AGENT_BOX_TMUX_BIN") or "tmux"
        # The socket directory is the agent unit's RuntimeDirectory, never
        # the caller's TMUX_TMPDIR: an SSH login shell can export another
        # one (the same rule as session-cli.sh, issue #268).
        env = dict(os.environ, TMUX_TMPDIR="/run/agent-box-" + user_name(),
                   LC_ALL="C", LANG="C")
        try:
            proc = subprocess.run(
                [binary, "-L", "agent-box", "list-panes", "-a", "-F",
                 "#{pane_id}\t#{session_name}\t#{pane_pid}"],
                capture_output=True, text=True, timeout=5, env=env)
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.error = "tmux did not run (%s)" % exc.__class__.__name__
            return
        if proc.returncode != 0:
            # No server is the one non-zero answer that IS an answer.
            # Only an absent socket is "no server": tmux prints the same
            # "error connecting to" prefix for a permission error, and then
            # the panes of a server that IS running are unknown.
            if "no server running" in proc.stderr or "(No such file or directory)" in proc.stderr:
                self.ok = True
                return
            self.error = "tmux list-panes failed"
            return
        self.ok = True
        for line in proc.stdout.splitlines():
            pane, _, rest = line.partition("\t")
            name, _, pid = rest.partition("\t")
            if pane and name:
                self.panes[pane] = name
                self.sessions.add(name)
                if pid.isdigit():
                    self.pane_pids.setdefault(name, []).append(int(pid))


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
        if not isinstance(status, str):
            # A list or object is unhashable in the map below and would
            # abort the whole discovery: unknown turn state, partial coverage.
            if status is not None:
                malformed += 1
            status = None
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
                        "pid": pid, "procStart": info[1],
                        "daemonPid": info[0] if daemon_child else None,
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
            # The root comes from the catalog's existing binding for this
            # managed session (discover); a stopped session shows no
            # process to verify it from.
            "stateRoot": {"kind": "claude-config", "path": None},
            "nativeId": native, "title": None, "titleSource": None,
            "cwd": clean_text(entry.get("workingDirectory"), 4096),
            "residency": "cold", "turnState": "unknown", "nativeStatus": None,
            "runtime": {"kind": "claude-tui", "pid": None, "procStart": None, "daemonPid": None,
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
    tree = ProcTree()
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
        # The state root is the CODEX_HOME the running codex process was
        # launched with, read from its environment: not the caller's, and
        # not recomputed from a profile or env store that may have been
        # edited since (or overridden by the agent unit itself). With no
        # process to read, discover() uses the root the catalog bound for
        # this managed session, or binds nothing.
        proc = codex_tui_process(tree, tmux.pane_pids.get(name, []), native) if live else None
        if live and proc is None:
            # Not proven loaded: a cached root may still name the binding,
            # but nothing here verified a running runtime.
            residency = "unknown"
            cov.error("codex-tui", "live Codex session %s: its codex process and CODEX_HOME "
                      "could not be verified under its panes" % name)
        out.append({
            "harness": "codex",
            "stateRoot": {"kind": "codex-home", "path": proc[2] if proc else None},
            "nativeId": native,
            "title": None, "titleSource": None,
            "cwd": clean_text(entry.get("workingDirectory"), 4096),
            "residency": residency,
            "turnState": "unknown",
            "nativeStatus": None,
            "runtime": {"kind": "codex-tui", "pid": proc[0] if proc else None,
                        "procStart": proc[1] if proc else None, "daemonPid": None,
                        "version": None, "tmuxPane": None},
            "container": name,
            "containerSource": "registry",
            "requireSessionId": entry.get("boxSessionId"),
            "activation": "codex-tui:%s:%s" % (name, entry.get("boxSessionId") or "-"),
            "provenance": ["agent-box-supervisor:" + how]
            + (["proc-environ:CODEX_HOME"] if proc else []),
            "routes": [{"kind": "codex-queue", "status": "metadata-only", "thread": native}],
        })
    if not tmux.ok:
        cov.error("codex-tui", "tmux could not be asked which sessions are live: " + (tmux.error or ""))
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


# The statuses `codex app-server daemon version` reports (codex 0.165.0's
# enum also has alreadyRunning/started/restarted, which belong to start).
DAEMON_STATUSES = ("running", "stopped", "notRunning")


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
    if info is None:
        # codex 0.165.0 fails this probe outright when its control socket
        # does not exist. Absence is established only by a read-only look at
        # that path, and only when no Codex daemon session is registered;
        # otherwise a failed probe establishes nothing.
        expected = os.path.join(root, "app-server-control", "app-server-control.sock")
        absent = False
        if proc.returncode != 0 and not daemons:
            try:
                os.lstat(expected)
            except FileNotFoundError:
                absent = True    # only a clean "no such file" proves absence
            except OSError:
                pass
        if absent:
            cov.note("codex-daemon", "no Codex app-server control socket at %s" % expected)
            return out
        cov.error("codex-daemon", "codex app-server daemon version %s"
                  % ("exited %d" % proc.returncode if proc.returncode else "gave no status"))
        return out
    status = info.get("status")
    if status not in DAEMON_STATUSES:
        cov.error("codex-daemon", "codex app-server daemon version gave an unrecognised status")
        return out
    sock = codexctl_daemon_socket(proc.stdout)
    if sock is None:
        if status == "running":
            cov.error("codex-daemon", "the app-server daemon reports running but its control "
                      "socket is missing", "unavailable")
        elif live_daemons:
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

    def observation(tid):
        return {
            "harness": "codex",
            "stateRoot": {"kind": "codex-home", "path": root},
            "nativeId": tid,
            "title": None, "titleSource": None, "cwd": None,
            "residency": "loaded", "turnState": "unknown", "nativeStatus": None,
            "runtime": {"kind": "codex-daemon-thread", "pid": None, "procStart": None, "daemonPid": None,
                        "version": version, "tmuxPane": None},
            "container": container,
            "containerSource": "registry" if container else None,
            "activation": activation,
            "provenance": ["codex-app-server:thread/loaded/list"],
            "routes": [{"kind": "codex-queue", "status": "metadata-only", "thread": tid,
                        "daemonSocket": sock}],
        }

    # Every ID thread/loaded/list supplied is kept, whatever fails after it:
    # a paging or thread/read timeout makes coverage partial and leaves the
    # missing metadata unknown, never drops a loaded thread.
    ids = []
    try:
        with CodexControlConnection(sock, timeout=timeout,
                                    client_name="agent-box-conversation") as conn:
            usable = True
            try:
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
                    if cursor is None:
                        break
                    if not isinstance(cursor, str) or not cursor:
                        raise CodexControlError("thread/loaded/list returned an invalid nextCursor")
                else:
                    cov.error("codex-daemon", "thread/loaded/list still had pages after %d; truncated"
                              % CODEX_PAGE_MAX)
            except (CodexControlError, OSError, ValueError) as exc:
                usable = False
                cov.error("codex-daemon", "thread/loaded/list incomplete (%s); %d thread(s) "
                          "listed before it failed are kept"
                          % (clean_text(str(exc), 120) or exc.__class__.__name__, len(ids)))
            for tid in ids:
                obs = observation(tid)
                out.append(obs)
                if not usable:
                    continue
                try:
                    detail = conn.call("thread/read", {"threadId": tid, "includeTurns": False})
                except CodexControlRpcError:
                    # an error REPLY: the connection is fine, try the next
                    cov.error("codex-daemon", "thread/read failed for one loaded thread")
                    continue
                except (CodexControlError, OSError, ValueError) as exc:
                    # the connection itself failed: stop using it
                    usable = False
                    cov.error("codex-daemon", "thread/read did not answer (%s); the remaining "
                              "threads have no metadata" % (clean_text(str(exc), 120)
                                                            or exc.__class__.__name__))
                    continue
                thread = detail.get("thread") if isinstance(detail, dict) else None
                if not isinstance(thread, dict):
                    cov.error("codex-daemon", "thread/read returned no thread object for one loaded thread")
                if isinstance(thread, dict):
                    obs["title"] = clean_text(thread.get("name"))
                    obs["titleSource"] = "codex-thread-name" if obs["title"] else None
                    obs["cwd"] = clean_text(thread.get("cwd"), 4096)
                    # The rollout path only when thread/read reports it:
                    # nothing crawls CODEX_HOME for one.
                    # Kept exactly as given, for the stat and the catalog;
                    # only the human output cleans it.
                    rollout = thread.get("path")
                    obs["transcriptPath"] = (rollout if isinstance(rollout, str) and rollout.startswith("/")
                                             and "\0" not in rollout and len(rollout) <= 4096 else None)
                    obs["turnState"] = codex_turn_state(thread.get("status"))
                    status = thread.get("status")
                    obs["nativeStatus"] = clean_text(
                        status.get("type") if isinstance(status, dict) else status, 64)
                    obs["provenance"].append("codex-app-server:thread/read(includeTurns=false)")
    except CodexControlError as exc:
        cov.error("codex-daemon", "control socket: %s" % clean_text(str(exc), 120))
    except (OSError, ValueError) as exc:
        cov.error("codex-daemon", "control socket unavailable (%s)" % exc.__class__.__name__)
    cov.source("codex-daemon")["items"] = len(out)
    return out


# ---------------------------------------------------------------------------
# The persistent catalog: one SQLite database (stdlib sqlite3) in WAL mode,
# mode 0600. Rows are never deleted, so an ID is never reused.
#
# Discovery must not be O(n) in catalog size (owner decision, #974 and
# local-channels#90): every access is an indexed lookup by binding key or
# ID, a write of only the rows the current observations touch, or a keyset
# scan bounded by LIMIT. So a `list` costs O(live conversations * log n).
#
# An earlier draft of this branch kept catalog.json. No release shipped it,
# so a leftover catalog.json is ignored, not migrated.

CATALOG_FILE = "catalog.sqlite3"
CATALOG_SCHEMA = (
    "CREATE TABLE conversations ("
    " id TEXT PRIMARY KEY,"
    " binding_key TEXT NOT NULL UNIQUE,"
    " user TEXT NOT NULL,"
    " harness TEXT NOT NULL,"
    " state_root_kind TEXT NOT NULL,"
    " state_root TEXT NOT NULL,"
    " native_id TEXT NOT NULL,"
    " created_at TEXT NOT NULL,"
    " revision INTEGER NOT NULL DEFAULT 1,"
    " session_id TEXT,"
    " session_name TEXT,"
    " last_observed_at TEXT NOT NULL,"
    " last_title TEXT,"
    " last_cwd TEXT,"
    " last_runtime_kind TEXT,"
    " last_transcript TEXT,"
    " scan_at TEXT,"
    " bound_at TEXT)",
)
# Columns added after the first catalogs were created: added once, in place.
CATALOG_COLUMNS = (("scan_at", "TEXT"), ("bound_at", "TEXT"))
CATALOG_INDEXES = (
    ("conversations_observed", "(last_observed_at, id)"),
    # So a filtered historical page seeks instead of scanning every row,
    # whichever of the two filters (or both) is given.
    ("conversations_harness", "(harness, last_observed_at, id)"),
    ("conversations_session", "(session_name, last_observed_at, id)"),
    ("conversations_harness_session", "(harness, session_name, last_observed_at, id)"),
    # A stopped session's thread is found under the root last verified.
    ("conversations_native", "(native_id)"),
)
MINT_ATTEMPTS = 8


def binding_key(user, harness, state_root, native_id):
    raw = json.dumps([user, harness, state_root, native_id], separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def catalog_failure(path, exc):
    """Map a sqlite3 error to the contract's failures. A lock held past the
    busy timeout is capacity_refused (exit 75, retryable); anything else is
    catalog_unreadable, and the file is left exactly as it was."""
    text = str(exc).lower()
    if isinstance(exc, sqlite3.OperationalError) and ("locked" in text or "busy" in text):
        return Failure("capacity_refused", "the conversation catalog is locked by another writer",
                       retryable=True, exit_code=75)
    return Failure("catalog_unreadable", "cannot use %s (%s: %s)"
                   % (path, exc.__class__.__name__, clean_text(str(exc), 120)))


def entry_from(row):
    """A catalog row as the dict item_from() reads."""
    return {
        "id": row["id"], "harness": row["harness"],
        "stateRoot": {"kind": row["state_root_kind"], "path": row["state_root"]},
        "nativeId": row["native_id"], "createdAt": row["created_at"],
        "revision": row["revision"],
        "managedSession": {"id": row["session_id"], "name": row["session_name"]},
        "lastObservedAt": row["last_observed_at"],
        "lastObserved": {"title": row["last_title"], "cwd": row["last_cwd"],
                         "runtimeKind": row["last_runtime_kind"],
                         "transcript": row["last_transcript"]},
    }


class Catalog:
    """The open catalog. Never recreates or overwrites a database it cannot
    read: that would mint new IDs for every conversation and break every
    address already handed out."""

    def __init__(self):
        directory = state_dir()
        self.path = os.path.join(directory, CATALOG_FILE)
        try:
            os.makedirs(directory, mode=0o700, exist_ok=True)
            # Create it 0600 ourselves; SQLite gives the -wal and -shm files
            # the database file's mode.
            os.close(os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600))
        except OSError as exc:
            raise Failure("catalog_unreadable", "cannot open %s (%s)" % (self.path, exc.__class__.__name__))
        self.db = None
        try:
            self.db = sqlite3.connect(self.path, timeout=LOCK_WAIT, isolation_level=None)
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA busy_timeout = %d" % int(LOCK_WAIT * 1000))
            self._prepare()
        except sqlite3.Error as exc:
            self.close()
            raise catalog_failure(self.path, exc)
        except Failure:
            self.close()
            raise

    def _version(self):
        return self.db.execute("PRAGMA user_version").fetchone()[0]

    def _prepare(self):
        version = self._version()    # a non-database file fails here, untouched
        if version > CATALOG_VERSION:
            raise Failure("catalog_unreadable", "%s has catalog version %d, newer than %d"
                          % (self.path, version, CATALOG_VERSION))
        if version not in (0, CATALOG_VERSION):
            raise Failure("catalog_unreadable", "%s has catalog version %d, expected %d"
                          % (self.path, version, CATALOG_VERSION))
        if version == 0:
            with self.write():
                if self._version() == 0:    # another writer may have won
                    if self.db.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]:
                        raise Failure("catalog_unreadable", "%s holds tables but no catalog version"
                                      % self.path)
                    for stmt in CATALOG_SCHEMA:
                        self.db.execute(stmt)
                    self.db.execute("PRAGMA user_version = %d" % CATALOG_VERSION)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(conversations)")}
        late = [(n, t) for n, t in CATALOG_COLUMNS if n not in cols]
        if late:
            with self.write():
                have_now = {r[1] for r in self.db.execute("PRAGMA table_info(conversations)")}
                for name, kind in late:
                    if name not in have_now:    # another writer may have won
                        self.db.execute("ALTER TABLE conversations ADD COLUMN %s %s" % (name, kind))
        # An index added since a catalog was created is added to it once.
        have = {r[0] for r in self.db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'conversations'")}
        missing = [(n, c) for n, c in CATALOG_INDEXES if n not in have]
        if missing:
            with self.write():
                for name, cols in missing:
                    self.db.execute("CREATE INDEX IF NOT EXISTS %s ON conversations %s" % (name, cols))
        # Only an accepted catalog has its journal mode changed.
        self.db.execute("PRAGMA journal_mode = WAL")

    @contextlib.contextmanager
    def write(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def next_stamp(self, floor):
        """An observation time for the write transaction now open: not
        before `floor`, and after every time already stored. Taken under
        the write lock, so a later commit always carries a later time and
        a cursor can tell that a row was written after its first page."""
        row = self.db.execute("SELECT MAX(last_observed_at) FROM conversations").fetchone()
        last = stamp_micros(row[0]) if row and row[0] else 0
        return micros_stamp(max(stamp_micros(floor), last + 1))

    @contextlib.contextmanager
    def read(self):
        """One read snapshot: every query inside sees the same commits."""
        self.db.execute("BEGIN")
        try:
            yield
        finally:
            self.db.execute("ROLLBACK")

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None

    def by_key(self, key):
        return self.db.execute("SELECT * FROM conversations WHERE binding_key = ?", (key,)).fetchone()

    def by_id(self, cid):
        return self.db.execute("SELECT * FROM conversations WHERE id = ?", (cid,)).fetchone()

    def bound_root(self, user, harness, native_id, session_id, kind):
        """The state root this managed session's thread was last verified
        under, or None. Ordered by when the association itself was
        verified (a live runtime of that session), never by a conflict or
        a cached cold observation, which only move the observation time."""
        row = self.db.execute(
            "SELECT state_root FROM conversations WHERE native_id = ? AND harness = ? AND user = ?"
            " AND session_id = ? AND state_root_kind = ?"
            " ORDER BY bound_at DESC, last_observed_at DESC, id DESC LIMIT 1",
            (native_id, harness, user, session_id, kind)).fetchone()
        return row["state_root"] if row else None

    def observed_since(self, boundary, exclude, harness, session):
        """Whether a row not in `exclude` was observed after `boundary`
        (within the filters). Observation times are strictly increasing
        commit by commit, so the first page's own writes (stamped exactly
        `boundary`) are not later ones."""
        sql = "SELECT 1 FROM conversations WHERE last_observed_at > ?"
        args = [boundary]
        if harness:
            sql += " AND harness = ?"
            args.append(harness)
        if session:
            sql += " AND session_name = ?"
            args.append(session)
        if exclude:
            sql += " AND id NOT IN (%s)" % ",".join("?" * len(exclude))
            args.extend(sorted(exclude))
        return self.db.execute(sql + " LIMIT 1", args).fetchone() is not None

    def historical(self, exclude, harness, session, after, limit):
        """One keyset page of rows not in `exclude`, newest observation
        first. `after` is the (last_observed_at, id) of the previous page's
        last row; the scan walks the (last_observed_at, id) index."""
        where = []
        args = []
        if harness:
            where.append("harness = ?")
            args.append(harness)
        if session:
            where.append("session_name = ?")
            args.append(session)
        if exclude:
            where.append("id NOT IN (%s)" % ",".join("?" * len(exclude)))
            args.extend(sorted(exclude))
        if after:
            where.append("(last_observed_at, id) < (?, ?)")
            args.extend(after)
        sql = "SELECT * FROM conversations"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY last_observed_at DESC, id DESC LIMIT ?"
        args.append(limit)
        return self.db.execute(sql, args).fetchall()


def bind(cat, user, obs, registry, now, conflict=False, verified=False, scan_at=None):
    """Find or mint the conversation for one native binding, inside the
    caller's write transaction, once per binding. `obs` is the observation
    that represents it. With `conflict` (two live runtimes claim it), the
    last verified managed-session association is kept as it was. With
    `verified` (a live runtime of that managed session was seen) the
    association's own verification time moves. `scan_at` is when the
    observation was made: a scan older than the one that last wrote the
    row never overwrites it, so a slow scan that obtains the write lock
    late cannot undo a newer binding. Returns the entry dict."""
    key = binding_key(user, obs["harness"], obs["stateRoot"]["path"], obs["nativeId"])
    container = obs.get("container")
    reg = registry.get(container) if container else None
    session = {"id": reg.get("boxSessionId") if reg else None, "name": container}
    # A binding first seen under conflict is minted with no managed-session
    # association: none was verified, and a later cold check must not
    # accept whichever runtime happened to be listed first.
    mint_session = {"id": None, "name": None} if conflict else session
    row = cat.by_key(key)
    for _ in range(MINT_ATTEMPTS):
        if row is not None:
            break
        try:
            # uuid4 plus the UNIQUE binding key: a collision is an
            # IntegrityError and another try, never a scan of used IDs.
            cat.db.execute(
                "INSERT INTO conversations (id, binding_key, user, harness, state_root_kind,"
                " state_root, native_id, created_at, revision, session_id, session_name,"
                " last_observed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
                (str(uuid.uuid4()), key, user, obs["harness"], obs["stateRoot"]["kind"],
                 obs["stateRoot"]["path"], obs["nativeId"], now, mint_session["id"],
                 mint_session["name"], now))
        except sqlite3.IntegrityError:
            pass
        row = cat.by_key(key)
    if row is None:
        raise Failure("internal_error", "could not mint a conversation ID")
    if scan_at and row["scan_at"] and scan_at < row["scan_at"]:
        return entry_from(row)
    revision = row["revision"]
    sid, sname = row["session_id"], row["session_name"]
    if conflict:
        pass
    elif session["id"] and sid != session["id"]:
        # The same native conversation now runs in another managed session
        # (a resume elsewhere). That is a proven continuation of the native
        # binding, so the ID stays and the revision moves.
        revision += 1
        sid, sname = session["id"], session["name"]
    elif session["name"] and sname != session["name"] and not session["id"]:
        sid, sname = session["id"], session["name"]
    cat.db.execute(
        "UPDATE conversations SET revision = ?, session_id = ?, session_name = ?,"
        " last_observed_at = ?, last_title = COALESCE(?, last_title),"
        " last_cwd = COALESCE(?, last_cwd), last_runtime_kind = ?,"
        " last_transcript = COALESCE(?, last_transcript), scan_at = ?,"
        " bound_at = CASE WHEN ? THEN ? ELSE bound_at END WHERE id = ?",
        (revision, sid, sname, now, obs.get("title"), obs.get("cwd"), obs["runtime"]["kind"],
         obs.get("transcriptPath"), scan_at, 1 if (verified and not conflict and session["id"]) else 0,
         now, row["id"]))
    return entry_from(cat.by_id(row["id"]))


# ---------------------------------------------------------------------------
# Transcripts and resume: descriptive metadata only. A transcript is located
# with one stat and never read; exact activation is not performed.

CLAUDE_PROJECT_KEY_MAX = 200


def claude_project_key(cwd):
    """Claude Code's directory name under projects/ for a cwd: every
    character that is not an ASCII letter or digit becomes '-' (checked
    against ~/.claude/projects on a live box). Daemon children and TUIs
    both write <key>/<sessionId>.jsonl there."""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def transcript_info(entry, cwd, codex_path):
    if entry["harness"] == "claude":
        if not cwd or not cwd.startswith("/"):
            return {"path": None, "exists": None, "reason": "no absolute cwd is known"}
        key = claude_project_key(cwd)
        if len(key) > CLAUDE_PROJECT_KEY_MAX:
            return {"path": None, "exists": None,
                    "reason": "Claude shortens a project directory name over %d characters "
                              "with a hash this catalog does not reproduce" % CLAUDE_PROJECT_KEY_MAX}
        path = os.path.join(entry["stateRoot"]["path"], "projects", key, entry["nativeId"] + ".jsonl")
    else:
        if not codex_path:
            return {"path": None, "exists": None,
                    "reason": "the Codex app-server reported no rollout path; none is searched for"}
        path = codex_path
    try:
        os.stat(path)
        exists = True
    except FileNotFoundError:
        exists = False
    except OSError:
        exists = None
    return {"path": path, "exists": exists}


def activate_capability(entry, cwd):
    if entry["harness"] == "claude":
        argv = ["claude", "--resume", entry["nativeId"]]
        how = "the native resume is `claude --resume %s` run from %s" % (
            entry["nativeId"], cwd or "the conversation's cwd (unknown)")
    else:
        argv = ["codex", "resume", entry["nativeId"]]
        how = "the native resume is `codex resume %s`" % entry["nativeId"]
    return {"status": "unverified",
            "reason": how + "; agent-box does not perform exact activation yet, because the "
                            "contract allows it only after an adapter proves it",
            "nativeResume": {"argv": argv, "cwd": cwd}}


def capabilities(entry, cwd):
    return {
        "discover": {"status": "supported", "reason": "found by a verified read-only source"},
        "send": {"status": "unsupported", "reason": SEND_REASON},
        "inspectHistory": {"status": "unsupported", "reason": HISTORY_REASON},
        "activateExact": activate_capability(entry, cwd),
    }


def item_from(entry, obs, registry, observed_at, conflict):
    container = obs.get("container") if obs else entry.get("managedSession", {}).get("name")
    reg = registry.get(container) if container else None
    managed = {"id": (reg or {}).get("boxSessionId") if obs else entry.get("managedSession", {}).get("id"),
               "name": container,
               "kind": container_kind(reg) if reg else ("unmanaged" if container else None),
               "source": obs.get("containerSource") if obs else "catalog"}
    last = entry.get("lastObserved") or {}
    cwd = (obs.get("cwd") if obs else None) or last.get("cwd")
    codex_path = (obs.get("transcriptPath") if obs else None) or last.get("transcript")
    item = {
        "id": entry["id"],
        "address": "conversation:" + entry["id"],
        "harness": entry["harness"],
        "title": obs.get("title") if obs else last.get("title"),
        "cwd": cwd,
        "managedSession": managed,
        "native": {"id": entry["nativeId"], "stateRoot": entry["stateRoot"],
                   "transcript": transcript_info(entry, cwd, codex_path)},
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
        "capabilities": capabilities(entry, cwd),
        "ownership": {"status": "unknown", "reason": OWNERSHIP_REASON, "claims": []},
    }
    if conflict:
        item["turnState"] = "unknown"
        item["capabilities"]["discover"] = {
            "status": "unverified",
            "reason": "two live runtimes claim this native conversation; neither is "
                      "treated as its writer"}
    return item


def discover(then=None):
    """Run every adapter, bind observations in the catalog, and return
    (items, coverage, containers, observed_at, extra). Items are the live
    and cold conversations only. `then(catalog, items, observed_at,
    registry)`, when given, runs on the same open catalog after the write
    commits, and its result is `extra`. Writes only the catalog."""
    cov = Coverage()
    tmux = Tmux()
    registry = load_registry(cov)
    observations = []
    observations += scan_claude(cov, tmux, registry)
    observations += scan_codex_tui(cov, tmux, registry)
    observations += scan_codex_daemon(cov, tmux, registry)
    scan_at = now_stamp()    # when the observations were made
    observed_at = scan_at
    user = user_name()
    items = []
    extra = None
    grouped = {}
    cat = Catalog()
    try:
        try:
            # Group by native binding first, so a binding is written once
            # per discovery and a conflict is known before it is written.
            by_key = {}
            for obs in observations:
                if obs["stateRoot"]["path"] is None:
                    # No process verified the root: use the one the catalog
                    # bound for this managed session's thread, or bind
                    # nothing (the adapter reported why).
                    bound = None
                    if obs.get("requireSessionId"):
                        bound = cat.bound_root(user, obs["harness"], obs["nativeId"],
                                               obs["requireSessionId"], obs["stateRoot"]["kind"])
                    if not bound:
                        continue
                    obs["stateRoot"] = dict(obs["stateRoot"], path=bound)
                key = binding_key(user, obs["harness"], obs["stateRoot"]["path"], obs["nativeId"])
                by_key.setdefault(key, []).append(obs)
            with cat.write():
                # The observation time is taken under the write lock, after
                # every time already stored, so a commit that lands after a
                # list's first page is always later than that page.
                observed_at = cat.next_stamp(scan_at)
                for key, group in by_key.items():
                    loaded = [o for o in group if o["residency"] == "loaded"]
                    if not loaded:
                        # Without a verified live runtime (cold, or tmux
                        # could not be asked), a session's recorded thread
                        # only names a binding the catalog already holds for
                        # the SAME managed session identity: a deleted
                        # session's name reused by a new one carries a new
                        # boxSessionId and so never inherits it.
                        # Any observation of the group may carry it: after
                        # a move from session A to B, A's stopped entry can
                        # still name the thread.
                        old = cat.by_key(key)
                        match = [o for o in group if old is not None and o.get("requireSessionId")
                                 and o["requireSessionId"] == old["session_id"]]
                        if not match:
                            continue
                        group = match + [o for o in group if o not in match]
                    conflict = len({o["activation"] for o in loaded}) > 1
                    entry = bind(cat, user, (loaded or group)[0], registry, observed_at, conflict,
                                 verified=bool(loaded), scan_at=scan_at)
                    grouped[entry["id"]] = (entry, group, conflict)
            for cid, (entry, group, conflict) in grouped.items():
                loaded = [o for o in group if o["residency"] == "loaded"]
                items.append(item_from(entry, (loaded or group)[0], registry, observed_at, conflict))
            items.sort(key=lambda i: (i["managedSession"]["name"] or "~", i["harness"], i["id"]))
            if then is not None:
                extra = then(cat, items, observed_at, registry)
        except sqlite3.Error as exc:
            raise catalog_failure(cat.path, exc)
    finally:
        cat.close()
    for item in items:
        if item["binding"]["conflict"]:
            item["conflictingRuntimes"] = [o["runtime"] for o in grouped[item["id"]][1]
                                           if o["residency"] == "loaded"]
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
    return items, cov, containers, observed_at, extra


# ---------------------------------------------------------------------------
# Operations: one backend for the CLI and the MCP facade.
#
# A list cursor is opaque: base64 of {"v": 2, "p": "l", "o": offset} while
# paging the live items (a bounded set), or {"v": 2, "p": "h", "k": [ts, id]}
# for the historical keyset (k null = from the newest). Both carry "s", a
# digest of the ordered live set the page was cut from: if that set changed,
# an offset would skip or repeat items and a row could cross between the
# phases unseen, so the cursor is refused as cursor_stale and the caller
# lists again from the start.

CURSOR_VERSION = 3


def live_digest(items):
    raw = "\n".join("%s %s" % (i["id"], i["residency"]) for i in items)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def parse_cursor(cursor):
    """(phase, position, live digest, boundary); a first page has neither
    digest nor boundary."""
    if cursor in (None, ""):
        return "l", 0, None, None
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor.encode() + b"=" * (-len(cursor) % 4)))
        if not isinstance(data, dict) or data.get("v") != CURSOR_VERSION:
            raise ValueError
        snap, boundary = data["s"], data["b"]
        if not isinstance(snap, str) or not isinstance(boundary, str):
            raise ValueError
        if data.get("p") == "l":
            offset = data["o"]
            if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
                raise ValueError
            return "l", offset, snap, boundary
        if data.get("p") == "h":
            key = data["k"]
            if key is None:
                return "h", None, snap, boundary
            if (not isinstance(key, list) or len(key) != 2
                    or not all(isinstance(k, str) for k in key)):
                raise ValueError
            return "h", (key[0], key[1]), snap, boundary
        raise ValueError
    except (ValueError, KeyError, TypeError):
        raise Failure("invalid_input", "invalid cursor", exit_code=2)


def make_cursor(phase, pos, snap, boundary):
    data = {"v": CURSOR_VERSION, "p": phase, "s": snap, "b": boundary}
    if phase == "l":
        data["o"] = pos
    else:
        data["k"] = list(pos) if pos else None
    return base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).decode().rstrip("=")


def op_list(harness=None, session=None, residency=None, historical=False, limit=None, cursor=None):
    if harness is not None and harness not in HARNESSES:
        raise Failure("invalid_input", "harness must be one of: " + ", ".join(HARNESSES), exit_code=2)
    if residency is not None and residency not in RESIDENCIES:
        raise Failure("invalid_input", "residency must be one of: " + ", ".join(RESIDENCIES), exit_code=2)
    if limit is None:
        limit = LIST_DEFAULT_LIMIT
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > LIST_MAX_LIMIT:
        raise Failure("invalid_input", "limit must be 1..%d" % LIST_MAX_LIMIT, exit_code=2)
    phase, pos, snap, boundary = parse_cursor(cursor)
    # A selected residency is the only one returned: `--residency loaded
    # --historical` lists loaded conversations, and nothing historical.
    want_live = residency != "historical"
    want_hist = residency == "historical" or (historical and residency is None)

    def page(cat, items, observed_at, registry):
        live = items
        if harness:
            live = [i for i in live if i["harness"] == harness]
        if session:
            live = [i for i in live if i["managedSession"]["name"] == session]
        # The digest covers every live item the filters other than
        # residency keep, with its residency: that is both the ordered
        # live page set and the set the historical phase excludes.
        digest = live_digest(live)
        if snap is not None and snap != digest:
            raise Failure("cursor_stale", "the live conversations changed since this cursor was "
                          "issued; list again without a cursor", retryable=True, exit_code=2)
        live_ids = {i["id"] for i in items}
        # The historical order is stable only while no row turns live and
        # historical again: such a row gets a newer observation time and
        # would jump ahead of the keyset unseen. Every row observed since
        # the first page (the boundary) that is not live now is exactly
        # that, so the cursor is refused. An index range on the newest
        # rows answers it.
        mark = boundary or observed_at
        # The stale check and the page itself read one snapshot, so a
        # commit between them can neither slip past the check nor move a
        # row ahead of the keyset unseen.
        with cat.read():
            if (snap is not None and want_hist
                    and cat.observed_since(boundary, live_ids, harness, session)):
                raise Failure("cursor_stale", "the historical conversations changed since this "
                              "cursor was issued; list again without a cursor",
                              retryable=True, exit_code=2)
            return page_body(cat, live, live_ids, digest, mark, observed_at, registry)

    def page_body(cat, live, live_ids, digest, mark, observed_at, registry):
        if residency:
            live = [i for i in live if i["residency"] == residency]
        out = []
        nxt = None
        if want_live and phase == "l":
            out = live[pos:pos + limit]
            if pos + limit < len(live):
                nxt = make_cursor("l", pos + limit, digest, mark)
        if want_hist and nxt is None:
            need = limit - len(out)
            after = pos if phase == "h" else None
            rows = cat.historical(live_ids, harness, session, after, need + 1)
            more = len(rows) > need
            rows = rows[:need]
            out += [item_from(entry_from(r), None, registry, observed_at, False) for r in rows]
            if more:
                nxt = make_cursor("h", (rows[-1]["last_observed_at"], rows[-1]["id"]) if rows else after,
                                  digest, mark)
        return out, nxt, (None if want_hist else len(live))

    _, cov, containers, observed_at, (out, nxt, total) = discover(page)
    if session:
        containers = [c for c in containers if c["name"] == session]
    return {
        "schemaVersion": SCHEMA_VERSION, "kind": "conversation-list",
        "observedAt": observed_at, "scope": "historical" if want_hist else "registered+loaded",
        "complete": cov.complete(), "total": total,
        "items": out, "nextCursor": nxt,
        "coverage": cov.as_list(), "containers": containers,
    }


def op_inspect(ident):
    if not isinstance(ident, str):
        raise Failure("invalid_input", "a conversation ID is required", exit_code=2)
    m = CONVERSATION_ID_RE.match(ident.strip())
    if not m:
        raise Failure("invalid_input", "not a conversation ID or address: use the id or "
                      "address that list returned", exit_code=2)
    cid = m.group(1)

    def find(cat, items, observed_at, registry):
        for item in items:
            if item["id"] == cid:
                return item
        row = cat.by_id(cid)
        return item_from(entry_from(row), None, registry, observed_at, False) if row else None

    _, cov, _, observed_at, item = discover(find)
    if item is None:
        raise Failure("target_not_found", "no conversation with that ID in this user's catalog")
    return {"schemaVersion": SCHEMA_VERSION, "kind": "conversation",
            "observedAt": observed_at, "complete": cov.complete(),
            "conversation": item, "coverage": cov.as_list()}


def resolve_self(mode):
    """Exact caller from native evidence; never a guess."""
    items, cov, _, observed_at, _ = discover()
    evidence = []
    # Every verified Claude runtime, conflicting ones included, keyed by
    # (pid, start time): a PID reused since discovery verified it never
    # matches, and the nearest runtime is found even when its binding is
    # conflicted and another runtime is the one displayed.
    by_pid = {}
    for item in items:
        if item["harness"] != "claude" or item["residency"] != "loaded":
            continue
        for rt in [item.get("runtime") or {}] + item.get("conflictingRuntimes", []):
            if rt.get("pid") and rt.get("procStart") is not None:
                by_pid[(rt["pid"], str(rt["procStart"]))] = item
    chain = self_ancestry()
    nearest = None
    for pid, start in chain:
        if (pid, start) in by_pid:
            nearest = ("claude", pid, start)
            break
        argv = proc_cmdline(pid)
        if argv and os.path.basename(argv[0]) in CODEX_BASENAMES:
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
        item = by_pid[(nearest[1], nearest[2])]
        evidence.append("process ancestor %d has a live Claude session record "
                        "with a matching start time" % nearest[1])
        if item["binding"]["conflict"]:
            return unresolved("process ancestor %d belongs to a conversation that two live "
                              "runtimes claim" % nearest[1])
        if env_pid:
            if env_pid != str(nearest[1]):
                return unresolved("CLAUDE_PID=%s is not the nearest live Claude ancestor (%d)"
                                  % (clean_text(env_pid, 20), nearest[1]))
            evidence.append("CLAUDE_PID matches that ancestor")
        if env_sid and env_sid != item["native"]["id"]:
            if mode == "mcp" and (item.get("runtime") or {}).get("kind") == "claude-daemon-child":
                # PR #1109: an MCP server in a daemon child sees a different
                # session ID than Bash does. Only there is the ancestor's
                # record the verified source and the env value only noted;
                # any other contradiction stays unresolved.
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
        ancestors = {(pid, str(start)) for pid, start in chain}

        def ours(item):
            # A TUI's runtime is a process with a PID and a start time: it
            # must be one of this caller's ancestors, or a thread ID copied
            # into another CODEX_HOME could name a TUI that is not ours.
            # A daemon thread has no runtime process of its own: its
            # control socket is the evidence, and several threads share it.
            rt = item.get("runtime") or {}
            if rt.get("kind") != "codex-tui":
                return True
            return (rt.get("pid"), str(rt.get("procStart"))) in ancestors

        matches = [i for i in items if i["harness"] == "codex"
                   and i["native"]["id"].lower() == thread and i["residency"] == "loaded"]
        if matches and not any(ours(i) for i in matches):
            return unresolved("the Codex thread in the environment names a TUI that is not a "
                              "process ancestor of this caller")
        matches = [i for i in matches if ours(i)]
        if len(matches) != 1:
            return unresolved("the Codex thread in the environment is %s"
                              % ("not a loaded conversation in the catalog" if not matches
                                 else "bound to more than one loaded conversation"))
        if matches[0]["binding"]["conflict"]:
            return unresolved("the Codex thread in the environment is claimed by two live runtimes")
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
    transcript = item["native"].get("transcript") or {}
    if transcript.get("path"):
        state = {True: "", False: " (missing)"}.get(transcript.get("exists"), " (not accessible)")
        out.append("  transcript: %s%s" % (clean_text(transcript["path"], 4096), state))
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
