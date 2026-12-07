#!/usr/bin/env python3
"""agent-box-conversation, the read-only conversation catalog (issue #974).

Everything here runs against fixtures: a fake /proc (the CLI reads its proc
root from AGENT_BOX_CONVERSATION_PROC, and its own ancestry from that root's
`self` entry), a fake HOME with Claude session records and the Agentbox
registry, a fake `tmux`, and a fake `codex` whose `app-server daemon
version` names a control socket served by a real WebSocket server in this
file. What the tests pin:

* IDs are minted once, persisted, stable across restart, distinct per state
  root, never inherited by a deleted session's reused name;
* daemon children are separate conversations in one container;
* liveness needs a matching procStart, stale records are skipped;
* partial coverage (timeout, malformed record) is never an empty success;
* the Codex daemon is asked only initialize / thread/loaded/list /
  thread/read, every page is followed, and nothing is started;
* whoami resolves from native evidence only, and the MCP facade returns the
  same results as the CLI.

The subject is the resolved source (bin/assemble-module.py --resolve), so
the test needs no Nix; the flake check runs it the same way.
"""
import base64
import hashlib
import json
import os
import pathlib
import shutil
import selectors
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
U1 = "11111111-1111-4111-8111-111111111111"
U2 = "22222222-2222-4222-8222-222222222222"
U3 = "33333333-3333-4333-8333-333333333333"
T1 = "01a00000-0000-7000-8000-000000000001"
T2 = "01a00000-0000-7000-8000-000000000002"
T3 = "01a00000-0000-7000-8000-000000000003"
TUI_THREAD = "01a00000-0000-7000-8000-0000000000aa"


def build_subject(dest):
    proc = subprocess.run(
        [sys.executable, str(REPO / "bin" / "assemble-module.py"), "--resolve",
         str(REPO / "modules" / "src" / "conversation-cli.py")],
        capture_output=True, text=True, check=True)
    assert "@@include" not in proc.stdout
    dest.write_text("#!%s\n%s" % (sys.executable, proc.stdout))
    dest.chmod(0o755)


def stat_line(pid, ppid, start):
    fields = ["S", str(ppid)] + ["0"] * 17 + [str(start)] + ["0"] * 10
    return "%d (fake (proc)) %s\n" % (pid, " ".join(fields))


class FakeCodexDaemon:
    """A codex app-server control socket: HTTP Upgrade, masked client frames,
    JSON-RPC. Records every method it is asked for."""

    def __init__(self, path, threads, page_size=2, mode="ok"):
        self.path = path
        self.threads = threads
        self.page_size = page_size
        self.mode = mode
        self.methods = []
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(path)
        self.sock.listen(8)
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def close(self):
        self.sock.close()

    def recv_exact(self, conn, n):
        buf = b""
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise EOFError
            buf += chunk
        return buf

    def recv_frame(self, conn):
        b0, b1 = self.recv_exact(conn, 2)
        size = b1 & 0x7F
        if size == 126:
            size = int.from_bytes(self.recv_exact(conn, 2), "big")
        elif size == 127:
            size = int.from_bytes(self.recv_exact(conn, 8), "big")
        mask = self.recv_exact(conn, 4)
        data = self.recv_exact(conn, size)
        return bytes(b ^ mask[i % 4] for i, b in enumerate(data)).decode()

    def send_frame(self, conn, text):
        data = text.encode()
        head = bytes([0x81])
        if len(data) < 126:
            head += bytes([len(data)])
        elif len(data) < 65536:
            head += bytes([126]) + len(data).to_bytes(2, "big")
        else:
            head += bytes([127]) + len(data).to_bytes(8, "big")
        conn.sendall(head + data)

    def serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def handle(self, conn):
        try:
            buf = b""
            while b"\r\n\r\n" not in buf:
                buf += conn.recv(1024)
            key = [line.split(b":", 1)[1].strip() for line in buf.split(b"\r\n")
                   if line.lower().startswith(b"sec-websocket-key")][0]
            accept = base64.b64encode(hashlib.sha1(key + GUID.encode()).digest())
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                         b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n")
            while True:
                msg = json.loads(self.recv_frame(conn))
                method = msg.get("method")
                self.methods.append(method)
                if "id" not in msg:
                    continue
                params = msg.get("params") or {}
                if self.mode == "hang" and method != "initialize":
                    time.sleep(30)
                    return
                if self.mode == "ping" and method != "initialize":
                    # pings forever, never an answer
                    for _ in range(100):
                        conn.sendall(b"\x89\x00")
                        time.sleep(0.3)
                    return
                if self.mode == "page-hang" and method == "thread/loaded/list" and params.get("cursor"):
                    time.sleep(30)
                    return
                if self.mode == "read-hang" and method == "thread/read":
                    time.sleep(30)
                    return
                if self.mode == "read-close" and method == "thread/read":
                    return
                if self.mode == "read-error" and method == "thread/read" and params.get("threadId") == self.threads[0]["id"]:
                    self.send_frame(conn, json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                                                      "error": {"message": "no such thread"}}))
                    continue
                if self.mode == "empty-read" and method == "thread/read":
                    self.send_frame(conn, json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {}}))
                    continue
                if self.mode == "bad-cursor" and method == "thread/loaded/list":
                    self.send_frame(conn, json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {
                        "data": [t["id"] for t in self.threads], "nextCursor": []}}))
                    continue
                if method == "initialize":
                    result = {"userAgent": "fake"}
                elif method == "thread/loaded/list":
                    start = int(params.get("cursor") or 0)
                    page = self.threads[start:start + self.page_size]
                    nxt = start + self.page_size
                    # a notification first: the client must skip it
                    self.send_frame(conn, json.dumps({"jsonrpc": "2.0", "method": "thread/started", "params": {}}))
                    result = {"data": [t["id"] for t in page],
                              "nextCursor": str(nxt) if nxt < len(self.threads) else None}
                elif method == "thread/read":
                    assert params.get("includeTurns") is False
                    found = [t for t in self.threads if t["id"] == params.get("threadId")]
                    result = {"thread": dict(found[0], turns=[])}
                else:
                    self.send_frame(conn, json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                                                      "error": {"message": "unexpected"}}))
                    continue
                self.send_frame(conn, json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}))
        except (EOFError, OSError, ValueError, IndexError):
            pass
        finally:
            conn.close()


class Box:
    """One fixture box: HOME, /proc, tmux, codex."""

    def __init__(self, tmp):
        self.tmp = pathlib.Path(tmp)
        self.home = self.tmp / "home"
        self.proc = self.tmp / "proc"
        self.bin = self.tmp / "bin"
        for d in (self.home / ".claude" / "sessions", self.proc, self.bin,
                  self.home / ".config" / "agent-box",
                  self.home / ".local" / "state" / "agent-box" / "session",
                  self.home / ".local" / "state" / "agent-box" / "live-session-id",
                  self.home / ".codex"):
            d.mkdir(parents=True, exist_ok=True)
        self.panes = {}
        self.registry = {}
        self.codex_socket = None
        self.subject = self.tmp / "agent-box-conversation"
        build_subject(self.subject)
        self.write_tmux()
        self.write_codex()
        self.set_self(ppid=1)

    def process(self, pid, ppid, start, argv, env=None):
        d = self.proc / str(pid)
        d.mkdir(exist_ok=True)
        (d / "stat").write_text(stat_line(pid, ppid, start))
        (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
        if env is not None:
            (d / "environ").write_bytes(b"".join(("%s=%s" % kv).encode() + b"\0" for kv in env.items()))

    def codex_tui(self, pane, name, pid, codex_home=None):
        """A pane whose process tree holds a codex TUI, launched with
        `codex_home` (None: unset, so ~/.codex)."""
        self.process(pid, 1, pid * 10, ["bash"])
        env = {"HOME": str(self.home)}
        if codex_home:
            env["CODEX_HOME"] = str(codex_home)
        self.process(pid + 1, pid, pid * 10 + 1, ["codex", "resume"], env=env)
        self.pane(pane, name, pid)

    def kill(self, pid):
        shutil.rmtree(self.proc / str(pid))

    def set_self(self, ppid):
        d = self.proc / "self"
        d.mkdir(exist_ok=True)
        (d / "stat").write_text(stat_line(99999, ppid, 1))

    def claude_record(self, pid, start, session_id, tmux, name, status="idle",
                      entrypoint="cli", root=None):
        root = root or (self.home / ".claude")
        (root / "sessions").mkdir(parents=True, exist_ok=True)
        (root / "sessions" / ("%d.json" % pid)).write_text(json.dumps({
            "pid": pid, "sessionId": session_id, "procStart": str(start),
            "cwd": "/work/" + name, "kind": "interactive", "entrypoint": entrypoint,
            "tmux": tmux, "name": name, "nameSource": "derived", "status": status,
            "messagingSocketPath": str(self.tmp / ("cc-%d.sock" % pid)),
            "messagingToken": "SECRET-TOKEN-NEVER-SHOWN", "version": "2.1.329"}))

    def session(self, name, **entry):
        self.registry[name] = entry
        (self.home / ".config" / "agent-box" / "sessions.json").write_text(
            json.dumps({"sessions": self.registry}))

    def drop_session(self, name):
        self.registry.pop(name)
        self.session_file_write()

    def session_file_write(self):
        (self.home / ".config" / "agent-box" / "sessions.json").write_text(
            json.dumps({"sessions": self.registry}))

    def state(self, name, **values):
        (self.home / ".local" / "state" / "agent-box" / "session" / (name + ".json")).write_text(json.dumps(values))

    def live_id(self, launch, thread):
        (self.home / ".local" / "state" / "agent-box" / "live-session-id" / launch).write_text(thread + "\n")

    def write_tmux(self):
        panes = self.tmp / "panes.txt"
        panes.write_text("".join("%s\t%s\t%s\n" % (k, v[0], v[1] or "") for k, v in self.panes.items()))
        script = self.bin / "tmux"
        script.write_text("#!/bin/sh\necho \"$TMUX_TMPDIR\" > %s\n"
                          "if [ -e %s ]; then echo 'no server running on /tmp/x' >&2; exit 1; fi\n"
                          "if [ -e %s ]; then echo 'error connecting to /tmp/x (Permission denied)' >&2; exit 1; fi\n"
                          "if [ -e %s ]; then echo 'error connecting to /tmp/x (No such file or directory)' >&2; exit 1; fi\n"
                          "cat %s\n" % (self.tmp / "tmux-tmpdir", self.tmp / "tmux-down",
                                         self.tmp / "tmux-denied", self.tmp / "tmux-nosocket", panes))
        script.chmod(0o755)

    def pane(self, pane, name, pid=None):
        self.panes[pane] = (name, pid)
        self.write_tmux()

    def unpane(self, pane):
        self.panes.pop(pane, None)
        self.write_tmux()

    def write_codex(self):
        script = self.bin / "codex"
        if self.codex_socket:
            info = {"status": "running", "socketPath": str(self.codex_socket), "appServerVersion": "0.165.0"}
        else:
            info = {"status": "stopped"}
        script.write_text("#!/bin/sh\necho %s >> %s\necho '%s'\n" % (
            "\"$*\"", self.tmp / "codex-calls.log", json.dumps(info)))
        script.chmod(0o755)

    def env(self, **extra):
        env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
               "AGENT_BOX_CONVERSATION_PROC": str(self.proc),
               "AGENT_BOX_TMUX_BIN": str(self.bin / "tmux"),
               "AGENT_BOX_CONVERSATION_CODEX_BIN": str(self.bin / "codex"),
               "AGENT_BOX_CONVERSATION_CODEX_TIMEOUT": "2"}
        env.update(extra)
        return {k: v for k, v in env.items() if v is not None}

    def run(self, *args, env=None, stdin=None):
        proc = subprocess.run([str(self.subject)] + list(args), capture_output=True, text=True,
                              env=self.env(**(env or {})), input=stdin, timeout=60)
        return proc

    def catalog_path(self):
        return self.home / ".local/state/agent-box/conversations/catalog.sqlite3"

    def json(self, *args, env=None, rc=0):
        proc = self.run(*args, "--json", env=env)
        if proc.returncode != rc:
            raise AssertionError("exit %d (wanted %d): %s %s" % (proc.returncode, rc, proc.stdout, proc.stderr))
        return json.loads(proc.stdout)


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="conv-test-")
        self.box = Box(self.tmpdir)
        self.daemon = None

    def tearDown(self):
        if self.daemon:
            self.daemon.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # -- helpers ---------------------------------------------------------
    def claude_daemon_box(self):
        b = self.box
        b.session("tui", agent="claude", remoteControl=True, boxSessionId="box-tui")
        b.session("rc", agent="claude", remoteControl=True, remoteControlServer=True,
                  remoteControlDaemon=True, boxSessionId="box-rc")
        b.session("sh", agent="shell", boxSessionId="box-sh")
        b.pane("%1", "tui")
        b.pane("%2", "rc")
        b.pane("%3", "sh")
        b.process(100, 10, 1000, ["claude", "--dangerously-skip-permissions"])
        b.claude_record(100, 1000, U1, "tui:@1.%1", "same title")
        b.process(200, 1, 2000, ["claude", "remote-control", "--permission-mode", "bypassPermissions"])
        b.process(201, 200, 2001, [".claude-wrapped", "--print", "--permission-mode", "bypassPermissions"])
        b.process(202, 200, 2002, [".claude-wrapped", "--print", "--permission-mode=acceptEdits"])
        b.claude_record(201, 2001, U2, "rc:@2.%2", "same title", status="busy", entrypoint="sdk-cli")
        b.claude_record(202, 2002, U3, "rc:@2.%2", "child two", entrypoint="sdk-cli")

    def by_native(self, result):
        return {i["native"]["id"]: i for i in result["items"]}

    def start_codex(self, threads, page_size=2, mode="ok"):
        path = self.box.tmp / "codex.sock"
        if path.exists():
            path.unlink()
        self.daemon = FakeCodexDaemon(str(path), threads, page_size, mode)
        self.box.codex_socket = path
        self.box.write_codex()

    # -- tests -----------------------------------------------------------
    def test_daemon_children_are_separate_conversations_in_one_container(self):
        self.claude_daemon_box()
        result = self.box.json("list")
        self.assertEqual(result["schemaVersion"], 1)
        self.assertTrue(result["complete"], result["coverage"])
        items = self.by_native(result)
        self.assertEqual(set(items), {U1, U2, U3})
        self.assertEqual(len({i["id"] for i in items.values()}), 3)
        for item in items.values():
            self.assertEqual(item["address"], "conversation:" + item["id"])
            self.assertEqual(item["capabilities"]["send"]["status"], "unsupported")
            self.assertTrue(item["capabilities"]["send"]["reason"])
            self.assertEqual(item["residency"], "loaded")
        self.assertEqual(items[U2]["managedSession"]["name"], "rc")
        self.assertEqual(items[U3]["managedSession"]["name"], "rc")
        self.assertEqual(items[U2]["managedSession"]["kind"], "daemon")
        self.assertEqual(items[U2]["runtime"]["kind"], "claude-daemon-child")
        self.assertEqual(items[U1]["runtime"]["kind"], "claude-tui")
        self.assertEqual(items[U2]["turnState"], "active")
        self.assertEqual(items[U3]["turnState"], "idle")
        # duplicate titles are both present and do not merge
        self.assertEqual(items[U1]["title"], items[U2]["title"])
        # route metadata only, and the messaging token never leaves the record
        self.assertEqual(items[U2]["routes"][0]["permissionMode"], "bypassPermissions")
        self.assertEqual(items[U3]["routes"][0]["permissionMode"], "acceptEdits")
        self.assertTrue(items[U1]["routes"][0]["dangerouslySkipPermissions"])
        self.assertNotIn("SECRET-TOKEN", json.dumps(result))
        containers = {c["name"]: c for c in result["containers"]}
        self.assertEqual(containers["sh"]["kind"], "shell")
        self.assertEqual(containers["sh"]["conversations"], [])
        self.assertEqual(sorted(containers["rc"]["conversations"]),
                         sorted([items[U2]["id"], items[U3]["id"]]))
        human = self.box.run("list")
        self.assertEqual(human.returncode, 0)
        self.assertIn("shell: no conversations", human.stdout)

    def test_ids_are_stable_and_survive_restart(self):
        self.claude_daemon_box()
        first = self.by_native(self.box.json("list"))
        again = self.by_native(self.box.json("list"))
        self.assertEqual({k: v["id"] for k, v in first.items()},
                         {k: v["id"] for k, v in again.items()})
        # restart: same native conversation in a new process
        self.box.kill(100)
        (self.box.home / ".claude" / "sessions" / "100.json").unlink()
        self.box.process(150, 10, 1500, ["claude"])
        self.box.claude_record(150, 1500, U1, "tui:@1.%1", "renamed")
        after = self.by_native(self.box.json("list"))
        self.assertEqual(after[U1]["id"], first[U1]["id"])
        self.assertEqual(after[U1]["title"], "renamed")
        self.assertNotEqual(after[U1]["activation"]["id"], first[U1]["activation"]["id"])
        db = sqlite3.connect(str(self.box.catalog_path()))
        try:
            self.assertEqual(db.execute("SELECT count(*) FROM conversations").fetchone()[0], 3)
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        finally:
            db.close()
        self.assertEqual(self.box.catalog_path().stat().st_mode & 0o777, 0o600)

    def test_stale_and_malformed_records(self):
        self.claude_daemon_box()
        # a record whose pid was reused by another process
        self.box.process(300, 1, 9999, ["bash"])
        self.box.claude_record(300, 3000, "44444444-4444-4444-8444-444444444444", "tui:@1.%1", "stale")
        # a record of a pid that is gone, with only a socket left
        self.box.claude_record(301, 3001, "55555555-5555-4555-8555-555555555555", "tui:@1.%1", "gone")
        result = self.box.json("list")
        self.assertEqual(len(result["items"]), 3)
        self.assertTrue(result["complete"])
        (self.box.home / ".claude" / "sessions" / "400.json").write_text("{not json")
        partial = self.box.json("list")
        self.assertFalse(partial["complete"])
        claude = [c for c in partial["coverage"] if c["source"] == "claude"][0]
        self.assertEqual(claude["status"], "partial")
        self.assertEqual(len(partial["items"]), 3)
        self.assertIn("PARTIAL", self.box.run("list").stdout)

    def test_separate_state_roots_get_separate_ids(self):
        self.claude_daemon_box()
        a = self.by_native(self.box.json("list"))[U1]["id"]
        other = self.box.tmp / "other-claude"
        self.box.claude_record(100, 1000, U1, "tui:@1.%1", "same", root=other)
        b = self.by_native(self.box.json("list", env={"CLAUDE_CONFIG_DIR": str(other)}))[U1]
        self.assertNotEqual(a, b["id"])
        self.assertEqual(b["native"]["stateRoot"]["path"], os.path.realpath(other))

    def test_binding_conflict_is_flagged(self):
        self.claude_daemon_box()
        self.box.process(110, 10, 1100, ["claude"])
        self.box.claude_record(110, 1100, U1, "tui:@1.%1", "second writer")
        result = self.box.json("list")
        hits = [i for i in result["items"] if i["native"]["id"] == U1]
        self.assertEqual(len(hits), 1)
        self.assertTrue(hits[0]["binding"]["conflict"])
        self.assertEqual(hits[0]["capabilities"]["discover"]["status"], "unverified")
        self.assertEqual(len(hits[0]["conflictingRuntimes"]), 2)

    def test_codex_daemon_pagination_and_read_only_methods(self):
        threads = [
            {"id": T1, "name": "first", "cwd": "/a", "status": {"type": "idle"}},
            {"id": T2, "name": None, "cwd": "/b", "status": {"type": "active", "activeFlags": []}},
            {"id": T3, "name": "third", "cwd": "/c", "status": {"type": "active", "activeFlags": ["waitingOnApproval"]}},
        ]
        self.start_codex(threads, page_size=2)
        self.box.session("codex", agent="codex", remoteControl=True, boxSessionId="box-codex")
        self.box.pane("%9", "codex")
        result = self.box.json("list")
        self.assertTrue(result["complete"], result["coverage"])
        items = self.by_native(result)
        self.assertEqual(set(items), {T1, T2, T3})
        self.assertEqual(items[T1]["turnState"], "idle")
        self.assertEqual(items[T2]["turnState"], "active")
        self.assertEqual(items[T3]["turnState"], "blocked")
        self.assertIsNone(items[T2]["title"])
        self.assertEqual(items[T1]["managedSession"]["name"], "codex")
        self.assertEqual(items[T1]["routes"][0]["thread"], T1)
        self.assertEqual(set(self.daemon.methods),
                         {"initialize", "initialized", "thread/loaded/list", "thread/read"})
        self.assertEqual(self.daemon.methods.count("thread/loaded/list"), 2)
        calls = (self.box.tmp / "codex-calls.log").read_text().split("\n")
        self.assertEqual({c for c in calls if c}, {"app-server daemon version"})

    def test_codex_timeout_is_partial_not_empty(self):
        self.claude_daemon_box()
        self.start_codex([{"id": T1, "name": "x", "status": {"type": "idle"}}], mode="hang")
        started = time.monotonic()
        result = self.box.json("list")
        self.assertLess(time.monotonic() - started, 20)
        self.assertFalse(result["complete"])
        codex = [c for c in result["coverage"] if c["source"] == "codex-daemon"][0]
        self.assertEqual(codex["status"], "partial")
        self.assertTrue(codex["errors"])
        self.assertEqual(len(result["items"]), 3)

    def test_codex_daemon_not_running_is_a_note(self):
        self.claude_daemon_box()
        result = self.box.json("list")
        codex = [c for c in result["coverage"] if c["source"] == "codex-daemon"][0]
        self.assertEqual(codex["status"], "complete")
        # but a live daemon SESSION whose daemon is down is a coverage failure
        self.box.session("codex", agent="codex", remoteControl=True, boxSessionId="box-codex")
        self.box.pane("%9", "codex")
        down = self.box.json("list")
        self.assertFalse(down["complete"])

    def test_tmux_down_is_not_nobody(self):
        self.claude_daemon_box()
        (self.box.tmp / "tmux-down").write_text("")
        result = self.box.json("list")
        # "no server running" is an answer, so tmux is complete...
        self.assertTrue([c for c in result["coverage"] if c["source"] == "tmux"][0]["status"] == "complete")
        self.box.write_tmux()
        (self.box.bin / "tmux").write_text("#!/bin/sh\nexit 3\n")
        broken = self.box.json("list")
        self.assertFalse(broken["complete"])

    def test_codex_tui_binding_and_name_reuse(self):
        b = self.box
        b.session("work", agent="codex", remoteControl=False, boxSessionId="box-old")
        b.state("work", launchSessionId=U1)
        b.live_id(U1, TUI_THREAD)
        b.codex_tui("%4", "work", 400)
        live = self.by_native(b.json("list"))
        self.assertEqual(live[TUI_THREAD]["residency"], "loaded")
        self.assertEqual(live[TUI_THREAD]["runtime"]["kind"], "codex-tui")
        old_id = live[TUI_THREAD]["id"]
        # stopped: same managed session identity, so the conversation is cold
        b.unpane("%4")
        b.registry["work"]["stopped"] = True
        b.session_file_write()
        cold = self.by_native(b.json("list"))
        self.assertEqual(cold[TUI_THREAD]["residency"], "cold")
        self.assertEqual(cold[TUI_THREAD]["id"], old_id)
        # deleted, and a NEW session reuses the name (new boxSessionId) with a
        # stale state file still naming the old thread: it must not inherit
        b.drop_session("work")
        b.session("work", agent="codex", remoteControl=False, boxSessionId="box-new", stopped=True)
        reused = self.by_native(b.json("list"))
        self.assertNotIn(TUI_THREAD, reused)
        # tmux cannot be asked: the reused name's stale pointer is
        # unverified, and must not rebind the old thread either
        (b.bin / "tmux").write_text("#!/bin/sh\nexit 3\n")
        unknown = b.json("list")
        self.assertFalse(unknown["complete"])
        self.assertNotIn(TUI_THREAD, self.by_native(unknown))
        b.write_tmux()
        hist = self.by_native(b.json("list", "--historical"))
        self.assertEqual(hist[TUI_THREAD]["residency"], "historical")
        self.assertEqual(hist[TUI_THREAD]["id"], old_id)
        self.assertEqual(hist[TUI_THREAD]["managedSession"]["id"], "box-old")

    def test_inspect(self):
        self.claude_daemon_box()
        result = self.box.json("list")
        item = result["items"][0]
        for ident in (item["id"], item["address"]):
            got = self.box.json("inspect", ident)
            self.assertEqual(got["conversation"]["id"], item["id"])
        self.assertEqual(self.box.json("inspect", "nonsense", rc=2)["error"]["code"], "invalid_input")
        missing = self.box.json("inspect", "conversation:9e2d7b8a-0000-4000-8000-000000000000", rc=1)
        self.assertEqual(missing["error"]["code"], "target_not_found")
        # an exited conversation stays inspectable as historical, same ID
        self.box.kill(202)
        u3 = self.by_native(result)[U3]["id"]
        self.assertEqual(self.box.json("inspect", u3)["conversation"]["residency"], "historical")
        self.assertNotIn(U3, self.by_native(self.box.json("list")))

    def test_pagination_and_input_validation(self):
        self.claude_daemon_box()
        full = [i["id"] for i in self.box.json("list")["items"]]
        page1 = self.box.json("list", "--limit", "2")
        self.assertEqual(len(page1["items"]), 2)
        self.assertTrue(page1["nextCursor"])
        page2 = self.box.json("list", "--limit", "2", "--cursor", page1["nextCursor"])
        self.assertIsNone(page2["nextCursor"])
        self.assertEqual([i["id"] for i in page1["items"] + page2["items"]], full)
        self.assertEqual(self.box.json("list", "--limit", "500", rc=2)["error"]["code"], "invalid_input")
        self.assertEqual(self.box.json("list", "--cursor", "!!", rc=2)["error"]["code"], "invalid_input")
        rc = self.box.json("list", "--harness", "claude", "--session", "rc")
        self.assertEqual({i["native"]["id"] for i in rc["items"]}, {U2, U3})

    def test_unreadable_catalog_is_never_overwritten(self):
        self.claude_daemon_box()
        self.box.json("list")
        path = self.box.catalog_path()
        for f in path.parent.glob(path.name + "-*"):
            f.unlink()
        path.write_text("{broken")
        err = self.box.json("list", rc=1)
        self.assertEqual(err["error"]["code"], "catalog_unreadable")
        self.assertEqual(path.read_text(), "{broken")
        self.assertEqual(self.box.json("inspect", "conversation:9e2d7b8a-0000-4000-8000-000000000000",
                                       rc=1)["error"]["code"], "catalog_unreadable")
        self.assertEqual(path.read_text(), "{broken")

    def test_newer_catalog_version_is_refused(self):
        self.claude_daemon_box()
        self.box.json("list")
        db = sqlite3.connect(str(self.box.catalog_path()))
        db.execute("PRAGMA user_version = 99")
        db.commit()
        db.close()
        before = self.box.catalog_path().read_bytes()
        err = self.box.json("list", rc=1)
        self.assertEqual(err["error"]["code"], "catalog_unreadable")
        self.assertIn("newer", err["error"]["message"])
        self.assertEqual(self.box.catalog_path().read_bytes(), before)

    def test_locked_catalog_is_capacity_refused(self):
        self.claude_daemon_box()
        self.box.json("list")
        db = sqlite3.connect(str(self.box.catalog_path()), isolation_level=None)
        db.execute("BEGIN IMMEDIATE")
        try:
            started = time.monotonic()
            err = self.box.json("list", rc=75)
            self.assertEqual(err["error"]["code"], "capacity_refused")
            self.assertTrue(err["error"]["retryable"])
            self.assertLess(time.monotonic() - started, 30)
        finally:
            db.execute("ROLLBACK")
            db.close()

    # -- review regressions ----------------------------------------------
    def test_conflict_does_not_flip_the_binding(self):
        self.claude_daemon_box()
        first = self.by_native(self.box.json("list"))[U1]
        # a second live runtime in ANOTHER container claims U1; it runs
        # under daemon child 201 (U2), the outer Claude ancestor whoami
        # must not fall back to
        self.box.process(110, 201, 1100, ["claude"])
        self.box.claude_record(110, 1100, U1, "rc:@2.%2", "second writer")
        a = self.by_native(self.box.json("list"))[U1]
        b = self.by_native(self.box.json("list"))[U1]
        self.assertTrue(a["binding"]["conflict"])
        self.assertEqual(a["binding"]["revision"], first["binding"]["revision"])
        self.assertEqual(b["binding"]["revision"], first["binding"]["revision"])
        # whoami under the conflicted runtime that is NOT displayed is
        # unresolved, never an outer conversation
        self.box.process(600, 110, 6000, ["bash"])
        self.box.set_self(ppid=600)
        me = self.box.json("whoami", rc=1)
        self.assertEqual(me["status"], "identity_unresolved")
        self.box.set_self(ppid=1)

    def test_stale_cursor_is_refused(self):
        self.claude_daemon_box()
        page1 = self.box.json("list", "--limit", "2")
        self.box.kill(100)
        err = self.box.json("list", "--limit", "2", "--cursor", page1["nextCursor"], rc=2)
        self.assertEqual(err["error"]["code"], "cursor_stale")
        self.assertTrue(err["error"]["retryable"])

    def test_mcp_session_id_exception_is_daemon_children_only(self):
        self.claude_daemon_box()
        self.box.process(500, 100, 5000, ["python3"])
        self.box.set_self(ppid=500)
        res = self.mcp([("get_current_conversation", {})],
                       env={"CLAUDE_CODE_SESSION_ID": U2})[0]
        self.assertTrue(res["isError"])
        self.assertEqual(res["structuredContent"]["status"], "identity_unresolved")
        # in a daemon child the record still wins (PR #1109)
        self.box.process(501, 202, 5001, ["python3"])
        self.box.set_self(ppid=501)
        res = self.mcp([("get_current_conversation", {})],
                       env={"CLAUDE_CODE_SESSION_ID": U2})[0]
        self.assertFalse(res["isError"])

    def test_tmux_socket_is_the_units_not_the_callers(self):
        self.claude_daemon_box()
        self.box.json("list", env={"TMUX_TMPDIR": "/somewhere/else"})
        got = (self.box.tmp / "tmux-tmpdir").read_text().strip()
        self.assertTrue(got.startswith("/run/agent-box-"), got)

    def test_codex_tui_root_is_its_process(self):
        b = self.box
        launched = b.tmp / "launched-codex"
        launched.mkdir()
        # A profile edited since launch, and a caller with its own
        # CODEX_HOME, must not move the root: the process's own value wins,
        # wherever it came from (profile, env store or the agent unit).
        (b.home / ".config" / "agent-box" / "profiles").mkdir()
        (b.home / ".config" / "agent-box" / "profiles" / "p.env").write_text(
            "CODEX_HOME=%s\n" % (b.tmp / "edited-since"))
        b.session("work", agent="codex", remoteControl=False, boxSessionId="box-w", profile="p")
        b.state("work", launchSessionId=U1)
        b.live_id(U1, TUI_THREAD)
        b.codex_tui("%4", "work", 400, codex_home=launched)
        one = self.by_native(b.json("list"))[TUI_THREAD]
        two = self.by_native(b.json("list", env={"CODEX_HOME": str(b.tmp / "elsewhere")}))[TUI_THREAD]
        self.assertEqual(one["native"]["stateRoot"]["path"], os.path.realpath(launched))
        self.assertEqual(one["id"], two["id"])
        self.assertEqual(one["runtime"]["pid"], 401)
        # stopped: the catalog's root for this managed session is used
        b.unpane("%4")
        b.registry["work"]["stopped"] = True
        b.session_file_write()
        cold = self.by_native(b.json("list"))[TUI_THREAD]
        self.assertEqual((cold["residency"], cold["id"]), ("cold", one["id"]))

    def test_codex_tui_with_no_verifiable_process_is_not_bound(self):
        b = self.box
        b.session("work", agent="codex", remoteControl=False, boxSessionId="box-w")
        b.state("work", launchSessionId=U1)
        b.live_id(U1, TUI_THREAD)
        b.pane("%4", "work")    # no codex process under the pane
        result = b.json("list")
        self.assertNotIn(TUI_THREAD, self.by_native(result))
        self.assertFalse(result["complete"])
        # bound once with a verified process; the process then goes while
        # the pane stays: the cached root names it, but not as loaded
        b.codex_tui("%4", "work", 400)
        self.assertEqual(self.by_native(b.json("list"))[TUI_THREAD]["residency"], "loaded")
        b.kill(401)
        gone = self.by_native(b.json("list"))[TUI_THREAD]
        self.assertEqual(gone["residency"], "unknown")
        self.assertIsNone(gone["activation"])

    def test_codex_tui_root_needs_one_agreeing_process(self):
        b = self.box
        b.session("work", agent="codex", remoteControl=False, boxSessionId="box-w")
        b.state("work", launchSessionId=U1)
        b.live_id(U1, TUI_THREAD)
        b.codex_tui("%4", "work", 400)
        own = os.path.realpath(b.home / ".codex")
        # a `codex exec` in a second pane of the same session, another
        # root: it is not the session's TUI, so it never decides the root
        b.process(500, 1, 5000, ["bash"])
        b.process(501, 500, 5001, [".codex-wrapped", "exec"],
                  env={"HOME": str(b.home), "CODEX_HOME": str(b.tmp / "other")})
        b.pane("%5", "work", 500)
        item = self.by_native(b.json("list"))[TUI_THREAD]
        self.assertEqual(item["native"]["stateRoot"]["path"], own)
        first = item["id"]
        # the TUI exits and only the `codex exec` remains: unverified, and
        # the binding keeps its own root
        b.kill(401)
        result = b.json("list")
        item = self.by_native(result)[TUI_THREAD]
        self.assertEqual((item["residency"], item["id"]), ("unknown", first))
        self.assertEqual(item["native"]["stateRoot"]["path"], own)
        self.assertFalse(result["complete"])
        # nor is a codex resuming ANOTHER thread taken for it
        b.process(401, 400, 4001, ["codex", "resume", T3],
                  env={"HOME": str(b.home), "CODEX_HOME": str(b.tmp / "other")})
        self.assertEqual(self.by_native(b.json("list"))[TUI_THREAD]["residency"], "unknown")
        # two TUI candidates that disagree: unknown too
        b.process(401, 400, 4001, ["codex", "resume", TUI_THREAD], env={"HOME": str(b.home)})
        b.process(502, 500, 5002, ["codex"], env={"HOME": str(b.home), "CODEX_HOME": str(b.tmp / "other")})
        self.assertEqual(self.by_native(b.json("list"))[TUI_THREAD]["residency"], "unknown")
        b.kill(502)
        self.assertEqual(self.by_native(b.json("list"))[TUI_THREAD]["residency"], "loaded")

    def test_relative_codex_home_resolves_against_the_process_cwd(self):
        b = self.box
        work = b.tmp / "sessiondir"
        (work / ".codex-work").mkdir(parents=True)
        b.session("work", agent="codex", remoteControl=False, boxSessionId="box-w")
        b.state("work", launchSessionId=U1)
        b.live_id(U1, TUI_THREAD)
        b.codex_tui("%4", "work", 400, codex_home=".codex-work")
        os.symlink(str(work), str(b.proc / "401" / "cwd"))
        item = self.by_native(b.json("list"))[TUI_THREAD]
        self.assertEqual(item["native"]["stateRoot"]["path"], os.path.realpath(work / ".codex-work"))
        # no readable cwd: unverified, not the caller's directory
        (b.proc / "401" / "cwd").unlink()
        result = b.json("list")
        self.assertEqual(self.by_native(result)[TUI_THREAD]["residency"], "unknown")
        self.assertFalse(result["complete"])

    def test_historical_order_change_makes_the_cursor_stale(self):
        self.claude_daemon_box()
        self.box.json("list")
        self.seed_historical(5)
        page1 = self.box.json("list", "--residency", "historical", "--limit", "1")
        self.assertTrue(page1["nextCursor"])
        # an older historical row is observed (loaded) and unloads again
        db = sqlite3.connect(str(self.box.catalog_path()))
        older = db.execute("SELECT id FROM conversations WHERE session_name LIKE 'old-%'"
                           " ORDER BY last_observed_at LIMIT 1").fetchone()[0]
        db.execute("UPDATE conversations SET last_observed_at = '2099-01-01T00:00:00Z' WHERE id = ?", (older,))
        db.commit()
        db.close()
        err = self.box.json("list", "--residency", "historical", "--limit", "1",
                            "--cursor", page1["nextCursor"], rc=2)
        self.assertEqual(err["error"]["code"], "cursor_stale")

    def test_whoami_accepts_the_wrapped_codex_name(self):
        self.start_codex([{"id": T2, "name": "u", "status": {"type": "idle"}}])
        self.box.session("codex", agent="codex", remoteControl=True, boxSessionId="box-codex")
        self.box.pane("%9", "codex")
        self.box.process(700, 1, 7000, ["/nix/store/x/bin/.codex-wrapped"])
        self.box.process(701, 700, 7001, ["bash"])
        self.box.set_self(ppid=701)
        me = self.box.json("whoami", env={"CODEX_THREAD_ID": T2})
        self.assertEqual(me["status"], "resolved")

    def test_missing_index_is_added_and_both_filters_seek(self):
        self.claude_daemon_box()
        self.box.json("list")
        db = sqlite3.connect(str(self.box.catalog_path()))
        db.execute("DROP INDEX conversations_harness_session")
        db.commit()
        db.close()
        self.box.json("list")
        db = sqlite3.connect(str(self.box.catalog_path()))
        try:
            names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
            self.assertIn("conversations_harness_session", names)
            plan = " ".join(r[3] for r in db.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM conversations WHERE harness = ? AND session_name = ?"
                " AND id NOT IN (?) ORDER BY last_observed_at DESC, id DESC LIMIT 5", ("claude", "s", "x")))
        finally:
            db.close()
        self.assertIn("conversations_harness_session", plan)

    def test_codex_probe_failure_is_partial(self):
        self.claude_daemon_box()
        (self.box.bin / "codex").write_text("#!/bin/sh\necho boom >&2\nexit 1\n")
        # no control socket and no daemon session: codex 0.165.0 fails the
        # probe exactly like this when nothing runs, so it is a note
        result = self.box.json("list")
        codex = [c for c in result["coverage"] if c["source"] == "codex-daemon"][0]
        self.assertEqual(codex["status"], "complete")
        # a socket that exists: the failure establishes nothing
        sock = self.box.home / ".codex" / "app-server-control" / "app-server-control.sock"
        sock.parent.mkdir(parents=True)
        sock.write_text("")
        result = self.box.json("list")
        codex = [c for c in result["coverage"] if c["source"] == "codex-daemon"][0]
        self.assertEqual(codex["status"], "partial")
        self.assertFalse(result["complete"])
        # absence that cannot be inspected is not absence
        sock.unlink()
        sock.parent.chmod(0)
        try:
            if not os.access(str(sock.parent), os.X_OK):
                result = self.box.json("list")
                self.assertFalse(result["complete"])
        finally:
            sock.parent.chmod(0o755)
        # a registered daemon session: likewise
        self.box.session("codex", agent="codex", remoteControl=True, boxSessionId="box-codex")
        result = self.box.json("list")
        self.assertFalse(result["complete"])

    def test_codex_ids_survive_paging_and_read_timeouts(self):
        threads = [{"id": t, "name": t[-1], "status": {"type": "idle"}} for t in (T1, T2, T3)]
        self.start_codex(threads, page_size=2, mode="page-hang")
        result = self.box.json("list")
        self.assertFalse(result["complete"])
        self.assertEqual(set(self.by_native(result)), {T1, T2})
        self.daemon.close()
        self.start_codex(threads, page_size=2, mode="read-hang")
        result = self.box.json("list")
        self.assertFalse(result["complete"])
        items = self.by_native(result)
        self.assertEqual(set(items), {T1, T2, T3})
        self.assertIsNone(items[T1]["title"])

    def test_codex_ping_only_daemon_hits_the_deadline(self):
        self.claude_daemon_box()
        self.start_codex([{"id": T1, "name": "x", "status": {"type": "idle"}}], mode="ping")
        started = time.monotonic()
        result = self.box.json("list")
        self.assertLess(time.monotonic() - started, 15)
        self.assertFalse(result["complete"])
        self.assertEqual(len(result["items"]), 3)

    # -- second review ---------------------------------------------------
    def codex_items(self, mode, threads=None):
        threads = threads or [{"id": t, "name": t[-1], "cwd": "/x", "status": {"type": "idle"}}
                              for t in (T1, T2, T3)]
        self.start_codex(threads, page_size=5, mode=mode)
        return self.box.json("list")

    def test_codex_invalid_cursor_and_empty_read_are_partial(self):
        result = self.codex_items("bad-cursor")
        self.assertFalse(result["complete"])
        self.assertEqual(set(self.by_native(result)), {T1, T2, T3})
        self.daemon.close()
        result = self.codex_items("empty-read")
        self.assertFalse(result["complete"])
        self.assertEqual(set(self.by_native(result)), {T1, T2, T3})

    def test_codex_rpc_error_continues_but_a_closed_socket_stops(self):
        result = self.codex_items("read-error")
        items = self.by_native(result)
        self.assertFalse(result["complete"])
        self.assertIsNone(items[T1]["title"])
        self.assertEqual(items[T2]["title"], T2[-1])
        self.assertEqual(items[T3]["title"], T3[-1])
        self.daemon.close()
        self.daemon.methods.clear()
        result = self.codex_items("read-close")
        self.assertFalse(result["complete"])
        self.assertEqual(set(self.by_native(result)), {T1, T2, T3})
        self.assertEqual(self.daemon.methods.count("thread/read"), 1)
        errors = [c for c in result["coverage"] if c["source"] == "codex-daemon"][0]["errors"]
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("did not answer", errors[0])

    def test_codex_unrecognised_probe_status_is_partial(self):
        self.claude_daemon_box()
        (self.box.bin / "codex").write_text("#!/bin/sh\necho '{}'\n")
        result = self.box.json("list")
        codex = [c for c in result["coverage"] if c["source"] == "codex-daemon"][0]
        self.assertEqual(codex["status"], "partial")
        (self.box.bin / "codex").write_text("#!/bin/sh\necho '{\"status\": \"notRunning\"}'\n")
        result = self.box.json("list")
        codex = [c for c in result["coverage"] if c["source"] == "codex-daemon"][0]
        self.assertEqual(codex["status"], "complete")

    def test_rollout_path_is_kept_exactly(self):
        odd = self.box.home / ".codex" / "sessions" / "a\nb"
        odd.mkdir(parents=True)
        rollout = odd / "rollout.jsonl"
        rollout.write_text("{}\n")
        result = self.codex_items("ok", [{"id": T1, "name": "a", "path": str(rollout), "status": {"type": "idle"}}])
        self.assertEqual(self.by_native(result)[T1]["native"]["transcript"], {"path": str(rollout), "exists": True})
        human = self.box.run("inspect", self.by_native(result)[T1]["id"]).stdout
        self.assertNotIn("a\nb", human)

    def test_first_conflicted_mint_has_no_session(self):
        self.claude_daemon_box()
        self.box.process(110, 10, 1100, ["claude"])
        self.box.claude_record(110, 1100, "66666666-6666-4666-8666-666666666666", "rc:@2.%2", "x")
        self.box.process(111, 10, 1110, ["claude"])
        self.box.claude_record(111, 1110, "66666666-6666-4666-8666-666666666666", "tui:@1.%1", "y")
        self.box.json("list")
        db = sqlite3.connect(str(self.box.catalog_path()))
        try:
            row = db.execute("SELECT session_id, session_name FROM conversations WHERE native_id = ?",
                             ("66666666-6666-4666-8666-666666666666",)).fetchone()
        finally:
            db.close()
        self.assertEqual(row, (None, None))
        # both runtimes stop and the TUI session names the thread: no
        # session was ever verified, so it is not reported as cold
        self.box.state("tui", nativeSessionId="66666666-6666-4666-8666-666666666666")
        for pid in (110, 111, 100):
            self.box.kill(pid)
            (self.box.home / ".claude" / "sessions" / ("%d.json" % pid)).unlink()
        self.box.unpane("%1")
        listed = self.by_native(self.box.json("list"))
        self.assertNotIn("66666666-6666-4666-8666-666666666666", listed)

    def test_cold_binding_accepts_any_matching_session(self):
        b = self.box
        b.session("a", agent="claude", remoteControl=False, boxSessionId="box-a")
        b.session("b", agent="claude", remoteControl=False, boxSessionId="box-b")
        b.pane("%2", "b")
        b.process(100, 10, 1000, ["claude"])
        b.claude_record(100, 1000, U1, "b:@2.%2", "moved")
        first = self.by_native(b.json("list"))[U1]
        self.assertEqual(first["managedSession"]["name"], "b")
        # both stop; "a" (sorted first) still names the same thread
        b.kill(100)
        (b.home / ".claude" / "sessions" / "100.json").unlink()
        b.unpane("%2")
        b.state("a", nativeSessionId=U1)
        b.state("b", nativeSessionId=U1)
        cold = self.by_native(b.json("list"))
        self.assertEqual(cold[U1]["residency"], "cold")
        self.assertEqual(cold[U1]["managedSession"]["name"], "b")
        self.assertEqual(cold[U1]["id"], first["id"])

    def test_wal_is_not_set_on_a_refused_file(self):
        path = self.box.catalog_path()
        path.parent.mkdir(parents=True)
        db = sqlite3.connect(str(path))
        db.execute("CREATE TABLE other (x)")
        db.commit()
        db.close()
        err = self.box.json("list", rc=1)
        self.assertEqual(err["error"]["code"], "catalog_unreadable")
        db = sqlite3.connect(str(path))
        try:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "delete")
        finally:
            db.close()

    def test_selected_residency_is_the_only_one_returned(self):
        self.claude_daemon_box()
        self.box.json("list")
        self.box.kill(202)
        got = self.box.json("list", "--residency", "loaded", "--historical")
        self.assertEqual({i["residency"] for i in got["items"]}, {"loaded"})
        hist = self.box.json("list", "--residency", "historical")
        self.assertEqual({i["residency"] for i in hist["items"]}, {"historical"})

    def test_residency_change_makes_the_cursor_stale(self):
        self.claude_daemon_box()
        self.box.state("tui", nativeSessionId=U1)
        page1 = self.box.json("list", "--residency", "loaded", "--limit", "1")
        self.assertTrue(page1["nextCursor"])
        # the TUI stops: U1 turns cold, same ids in the same order
        self.box.kill(100)
        (self.box.home / ".claude" / "sessions" / "100.json").unlink()
        self.box.unpane("%1")
        self.assertEqual(self.by_native(self.box.json("list"))[U1]["residency"], "cold")
        err = self.box.json("list", "--residency", "loaded", "--limit", "1",
                            "--cursor", page1["nextCursor"], rc=2)
        self.assertEqual(err["error"]["code"], "cursor_stale")

    def test_whoami_rejects_a_conflicted_codex_thread(self):
        self.start_codex([{"id": TUI_THREAD, "name": "t", "status": {"type": "idle"}}])
        self.box.session("codex", agent="codex", remoteControl=True, boxSessionId="box-codex")
        self.box.pane("%9", "codex")
        self.box.session("work", agent="codex", remoteControl=False, boxSessionId="box-w")
        self.box.state("work", launchSessionId=U1)
        self.box.live_id(U1, TUI_THREAD)
        self.box.codex_tui("%4", "work", 400)
        item = self.by_native(self.box.json("list"))[TUI_THREAD]
        self.assertTrue(item["binding"]["conflict"])
        self.box.process(700, 1, 7000, ["/nix/store/x/bin/codex", "app-server"])
        self.box.process(701, 700, 7001, ["bash"])
        self.box.set_self(ppid=701)
        me = self.box.json("whoami", rc=1, env={"CODEX_THREAD_ID": TUI_THREAD})
        self.assertEqual(me["status"], "identity_unresolved")

    def test_human_transcript_states(self):
        self.claude_daemon_box()
        items = self.by_native(self.box.json("list"))
        self.assertIn("(missing)", self.box.run("inspect", items[U1]["id"]).stdout)
        projects = self.box.home / ".claude" / "projects"
        projects.mkdir()
        projects.chmod(0)
        try:
            if os.access(str(projects), os.X_OK):
                self.skipTest("running with privileges that ignore directory modes")
            out = self.box.run("inspect", items[U1]["id"]).stdout
            self.assertIn("(not accessible)", out)
            self.assertNotIn("(missing)", out)
        finally:
            projects.chmod(0o755)

    # -- transcripts and resume -------------------------------------------
    def test_transcripts_and_resume_metadata(self):
        self.claude_daemon_box()
        # Claude names the projects/ directory after the cwd with every
        # non-alphanumeric character replaced by '-': "/work/same title".
        projects = self.box.home / ".claude" / "projects" / "-work-same-title"
        projects.mkdir(parents=True)
        (projects / (U1 + ".jsonl")).write_text("{}\n")
        items = self.by_native(self.box.json("list"))
        t1 = items[U1]["native"]["transcript"]
        self.assertEqual(t1, {"path": os.path.realpath(self.box.home / ".claude") + "/projects/-work-same-title/"
                              + U1 + ".jsonl", "exists": True})
        self.assertEqual(items[U2]["native"]["transcript"]["exists"], False)
        act = items[U2]["capabilities"]["activateExact"]
        self.assertEqual(act["status"], "unverified")
        self.assertIn("claude --resume " + U2, act["reason"])
        self.assertEqual(act["nativeResume"], {"argv": ["claude", "--resume", U2], "cwd": "/work/same title"})
        # The daemon stops: its children are historical, and still carry
        # the ordinary transcript and the native resume, from the catalog.
        (projects / (U2 + ".jsonl")).write_text("{}\n")
        for pid in (200, 201, 202):
            self.box.kill(pid)
        hist = self.by_native(self.box.json("list", "--historical"))
        self.assertEqual(hist[U2]["residency"], "historical")
        self.assertEqual(hist[U2]["cwd"], "/work/same title")
        self.assertTrue(hist[U2]["native"]["transcript"]["exists"])
        self.assertEqual(hist[U2]["capabilities"]["activateExact"]["nativeResume"]["argv"],
                         ["claude", "--resume", U2])
        self.assertEqual(hist[U3]["native"]["transcript"]["exists"], False)
        inspected = self.box.json("inspect", hist[U2]["id"])["conversation"]
        self.assertEqual(inspected["native"]["transcript"], hist[U2]["native"]["transcript"])

    def test_codex_rollout_path_only_from_thread_read(self):
        rollout = self.box.home / ".codex" / "sessions" / "rollout-t1.jsonl"
        rollout.parent.mkdir(parents=True)
        rollout.write_text("{}\n")
        self.start_codex([{"id": T1, "name": "a", "cwd": "/a", "path": str(rollout), "status": {"type": "idle"}},
                          {"id": T2, "name": "b", "cwd": "/b", "status": {"type": "idle"}}])
        self.box.session("codex", agent="codex", remoteControl=True, boxSessionId="box-codex")
        self.box.pane("%9", "codex")
        items = self.by_native(self.box.json("list"))
        self.assertEqual(items[T1]["native"]["transcript"], {"path": str(rollout), "exists": True})
        self.assertIsNone(items[T2]["native"]["transcript"]["path"])
        self.assertTrue(items[T2]["native"]["transcript"]["reason"])
        act = items[T1]["capabilities"]["activateExact"]
        self.assertEqual(act["status"], "unverified")
        self.assertEqual(act["nativeResume"]["argv"], ["codex", "resume", T1])
        # historical: the catalog remembers the rollout path thread/read gave
        self.daemon.close()
        self.daemon = None
        self.box.codex_socket = None
        self.box.write_codex()
        self.box.unpane("%9")
        hist = self.by_native(self.box.json("list", "--historical"))
        self.assertEqual(hist[T1]["residency"], "historical")
        self.assertEqual(hist[T1]["native"]["transcript"], {"path": str(rollout), "exists": True})

    # -- scale -------------------------------------------------------------
    def seed_historical(self, count):
        """Write `count` historical rows straight into the catalog, with
        observation times that tie in groups so the keyset needs its id
        tiebreak."""
        db = sqlite3.connect(str(self.box.catalog_path()))
        rows = []
        for n in range(count):
            native = "%08x-0000-4000-8000-%012x" % (n, n)
            rows.append(("%08x-aaaa-4aaa-8aaa-%012x" % (n, n), hashlib.sha256(native.encode()).hexdigest(),
                         "agent", "claude" if n % 2 else "codex", "claude-config", "/seed", native,
                         "2026-01-01T00:00:00Z", None, "old-%d" % (n % 50),
                         "2026-01-%02dT00:00:%02dZ" % (1 + n % 28, n % 7), "seed %d" % n, "/seed/%d" % n))
        db.executemany(
            "INSERT INTO conversations (id, binding_key, user, harness, state_root_kind, state_root,"
            " native_id, created_at, session_id, session_name, last_observed_at, last_title, last_cwd)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        db.commit()
        db.close()
        return {r[0] for r in rows}

    def test_scale_live_listing_is_independent_of_catalog_size(self):
        self.claude_daemon_box()
        small = time.monotonic()
        live = self.box.json("list")
        small = time.monotonic() - small
        seeded = self.seed_historical(50000)
        before = self.box.catalog_path().stat().st_size
        started = time.monotonic()
        result = self.box.json("list")
        elapsed = time.monotonic() - started
        self.assertEqual({i["id"] for i in result["items"]}, {i["id"] for i in live["items"]})
        self.assertEqual(result["total"], 3)
        self.assertIsNone(result["nextCursor"])
        # A full parse or rewrite of 50k rows would show; an indexed touch
        # of three rows does not. Generous bound for a loaded CI runner.
        self.assertLess(elapsed, max(5.0, small * 4), "list took %.2fs with 50k rows" % elapsed)
        print("SCALE small=%.3f big=%.3f" % (small, elapsed), file=sys.stderr)
        self.assertLess(self.box.catalog_path().stat().st_size, before * 2)
        # inspect one historical row by id: one indexed lookup
        some = sorted(seeded)[12345]
        got = self.box.json("inspect", "conversation:" + some)["conversation"]
        self.assertEqual(got["residency"], "historical")
        self.assertEqual(got["cwd"], "/seed/12345")
        # historical keyset pages: live items first, then every seeded row
        # exactly once, newest observation first, across tied timestamps.
        calls = []
        seen = []
        cursor = None
        pages = 0
        server = subprocess.Popen([str(self.box.subject), "mcp"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True, env=self.box.env())

        def stop():
            server.stdin.close()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=10)
            server.stdout.close()
        self.addCleanup(stop)
        reader = selectors.DefaultSelector()
        reader.register(server.stdout, selectors.EVENT_READ)
        self.addCleanup(reader.close)
        while True:
            args = {"includeHistorical": True, "limit": 200}
            if cursor:
                args["cursor"] = cursor
            server.stdin.write(json.dumps({"jsonrpc": "2.0", "id": pages, "method": "tools/call",
                                           "params": {"name": "list_conversations",
                                                      "arguments": args}}) + "\n")
            server.stdin.flush()
            if not reader.select(timeout=60):
                server.kill()
                self.fail("the MCP server did not answer page %d within 60s" % pages)
            res = json.loads(server.stdout.readline())["result"]["structuredContent"]
            self.assertNotIn("error", res)
            calls.append(res)
            seen += [(i["id"], i["residency"], i["binding"]["lastObservedAt"]) for i in res["items"]]
            pages += 1
            cursor = res["nextCursor"]
            if not cursor:
                break
            self.assertLess(pages, 400)
        ids = [s[0] for s in seen]
        self.assertEqual(len(ids), len(set(ids)), "duplicate across pages")
        self.assertEqual(set(ids), seeded | {i["id"] for i in live["items"]})
        self.assertEqual([s[1] for s in seen[:3]], ["loaded"] * 3)
        hist = [(s[2], s[0]) for s in seen[3:]]
        self.assertEqual(hist, sorted(hist, reverse=True))
        self.assertIsNone(calls[0]["total"])
        # filtered historical pages seek an index: a zero-match session and
        # a sparse harness answer without walking 50k rows
        for args in (("--session", "no-such-session"), ("--harness", "claude", "--session", "old-3")):
            started = time.monotonic()
            self.box.json("list", "--historical", "--limit", "200", *args)
            self.assertLess(time.monotonic() - started, max(5.0, small * 4))
        db = sqlite3.connect(str(self.box.catalog_path()))
        try:
            plan = " ".join(r[3] for r in db.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM conversations WHERE harness = ? AND id NOT IN (?)"
                " ORDER BY last_observed_at DESC, id DESC LIMIT 5", ("claude", "x")))
        finally:
            db.close()
        self.assertIn("conversations_harness", plan)
        # the same cursor gives the same page
        again = self.box.json("list", "--historical", "--limit", "200", "--cursor", calls[5]["nextCursor"])
        self.assertEqual([i["id"] for i in again["items"]], [i["id"] for i in calls[6]["items"]])

    # -- whoami ----------------------------------------------------------
    def test_whoami_claude_child_from_ancestry_and_env(self):
        self.claude_daemon_box()
        self.box.process(500, 202, 5000, ["bash"])
        self.box.set_self(ppid=500)
        items = self.by_native(self.box.json("list"))
        me = self.box.json("whoami", env={"CLAUDE_PID": "202", "CLAUDE_CODE_SESSION_ID": U3})
        self.assertEqual(me["status"], "resolved")
        self.assertEqual(me["conversation"]["id"], items[U3]["id"])
        # a wrong session id is a contradiction for the CLI ...
        bad = self.box.json("whoami", rc=1, env={"CLAUDE_PID": "202", "CLAUDE_CODE_SESSION_ID": U2})
        self.assertEqual(bad["status"], "identity_unresolved")
        self.assertIsNone(bad["conversation"])
        # ... a CLAUDE_PID that is not our ancestor too
        bad = self.box.json("whoami", rc=1, env={"CLAUDE_PID": "201", "CLAUDE_CODE_SESSION_ID": U2})
        self.assertEqual(bad["status"], "identity_unresolved")

    def test_whoami_never_uses_daemon_wide_names(self):
        self.claude_daemon_box()
        self.box.set_self(ppid=1)
        out = self.box.json("whoami", rc=1, env={"LOCAL_WEBHOOK_SESSION": "agent-rc", "TMUX_PANE": "%2"})
        self.assertEqual(out["status"], "identity_unresolved")
        out = self.box.json("whoami", rc=1, env={"CLAUDE_PID": "202", "CLAUDE_CODE_SESSION_ID": U3})
        self.assertEqual(out["status"], "identity_unresolved")

    def test_whoami_codex_thread(self):
        self.start_codex([{"id": T1, "name": "t", "status": {"type": "idle"}},
                          {"id": T2, "name": "u", "status": {"type": "idle"}}])
        self.box.session("codex", agent="codex", remoteControl=True, boxSessionId="box-codex")
        self.box.pane("%9", "codex")
        self.box.process(700, 1, 7000, ["/nix/store/x/bin/codex", "app-server"])
        self.box.process(701, 700, 7001, ["bash"])
        self.box.set_self(ppid=701)
        items = self.by_native(self.box.json("list"))
        me = self.box.json("whoami", env={"CODEX_THREAD_ID": T2})
        self.assertEqual(me["conversation"]["id"], items[T2]["id"])
        bad = self.box.json("whoami", rc=1, env={"CODEX_THREAD_ID": T2, "LOCAL_WEBHOOK_CODEX_THREAD": T1})
        self.assertEqual(bad["status"], "identity_unresolved")
        bad = self.box.json("whoami", rc=1, env={"CODEX_THREAD_ID": T3})
        self.assertEqual(bad["status"], "identity_unresolved")
        self.box.set_self(ppid=1)
        bad = self.box.json("whoami", rc=1, env={"CODEX_THREAD_ID": T2})
        self.assertEqual(bad["status"], "identity_unresolved")

    # -- review round 6: CodeRabbit on 3a3a969e --------------------------
    def test_resume_prompt_named_like_a_subcommand_is_still_the_tui(self):
        b = self.box
        b.session("work", agent="codex", remoteControl=False, boxSessionId="box-w")
        b.state("work", launchSessionId=U1)
        b.live_id(U1, TUI_THREAD)
        b.process(400, 1, 4000, ["bash"])
        # `codex resume -- THREAD exec`: the words after `--` are the resume
        # target and its prompt, not a subcommand.
        b.process(401, 400, 4001, ["codex", "resume", "--", TUI_THREAD, "exec"],
                  env={"HOME": str(b.home)})
        b.pane("%4", "work", 400)
        item = self.by_native(b.json("list"))[TUI_THREAD]
        self.assertEqual(item["residency"], "loaded")
        self.assertEqual(item["runtime"]["pid"], 401)
        # a real `codex exec` before any `--` is still not the TUI
        b.process(401, 400, 4001, ["codex", "exec", "--", TUI_THREAD], env={"HOME": str(b.home)})
        item = self.by_native(b.json("list"))[TUI_THREAD]
        self.assertEqual(item["residency"], "unknown")

    def test_tmux_permission_error_is_not_an_absent_server(self):
        self.claude_daemon_box()
        (self.box.tmp / "tmux-denied").write_text("")
        denied = self.box.json("list")
        tmux = [c for c in denied["coverage"] if c["source"] == "tmux"][0]
        self.assertNotEqual(tmux["status"], "complete")
        self.assertFalse(denied["complete"])
        (self.box.tmp / "tmux-denied").unlink()
        (self.box.tmp / "tmux-nosocket").write_text("")
        absent = self.box.json("list")
        self.assertEqual([c for c in absent["coverage"] if c["source"] == "tmux"][0]["status"], "complete")

    def test_a_claude_status_that_is_not_a_string_is_partial_not_fatal(self):
        self.claude_daemon_box()
        path = self.box.home / ".claude" / "sessions" / "100.json"
        record = json.loads(path.read_text())
        record["status"] = []
        path.write_text(json.dumps(record))
        result = self.box.json("list")
        self.assertEqual(len(result["items"]), 3)
        self.assertEqual(self.by_native(result)[U1]["turnState"], "unknown")
        self.assertFalse(result["complete"])
        self.assertEqual([c for c in result["coverage"] if c["source"] == "claude"][0]["status"], "partial")

    def test_observation_times_strictly_increase_and_the_cursor_boundary_is_strict(self):
        self.claude_daemon_box()
        stamps = [self.box.json("list")["observedAt"] for _ in range(4)]
        for stamp in stamps:
            self.assertRegex(stamp, r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}\.[0-9]{6}Z$")
        self.assertEqual(stamps, sorted(set(stamps)))
        self.seed_historical(5)
        page1 = self.box.json("list", "--residency", "historical", "--limit", "1")
        data = json.loads(base64.urlsafe_b64decode(page1["nextCursor"] + "=" * (-len(page1["nextCursor"]) % 4)))
        mark = data["b"]
        db = sqlite3.connect(str(self.box.catalog_path()))
        oldest = db.execute("SELECT id FROM conversations WHERE session_name LIKE 'old-%'"
                            " ORDER BY last_observed_at, id LIMIT 1").fetchone()[0]
        # Stamped exactly the boundary: that is the first page's own write
        # (or a tie in its second), not a later one.
        db.execute("UPDATE conversations SET last_observed_at = ? WHERE id = ?", (mark, oldest))
        db.commit()
        ok = self.box.json("list", "--residency", "historical", "--limit", "1", "--cursor", page1["nextCursor"])
        self.assertIn("items", ok)
        # One microsecond later is a write after the first page.
        later = mark[:-8] + "%06dZ" % (int(mark[-7:-1]) + 1) if int(mark[-7:-1]) < 999999 else None
        if later:
            db.execute("UPDATE conversations SET last_observed_at = ? WHERE id = ?", (later, oldest))
            db.commit()
            err = self.box.json("list", "--residency", "historical", "--limit", "1",
                                "--cursor", page1["nextCursor"], rc=2)
            self.assertEqual(err["error"]["code"], "cursor_stale")
        db.close()

    def test_an_older_scan_never_overwrites_a_newer_binding(self):
        b = self.box
        b.session("a", agent="claude", remoteControl=False, boxSessionId="box-a")
        b.session("b", agent="claude", remoteControl=False, boxSessionId="box-b")
        b.pane("%2", "b")
        b.process(100, 10, 1000, ["claude"])
        b.claude_record(100, 1000, U1, "b:@2.%2", "moved")
        first = self.by_native(b.json("list"))[U1]
        self.assertEqual(first["managedSession"]["name"], "b")
        # A newer scan already wrote this row; now an older one finds the
        # thread in session a.
        db = sqlite3.connect(str(b.catalog_path()))
        db.execute("UPDATE conversations SET scan_at = '2099-01-01T00:00:00.000000Z'")
        db.commit()
        b.unpane("%2")
        b.pane("%1", "a")
        b.claude_record(100, 1000, U1, "a:@1.%1", "moved")
        def row():
            conn = sqlite3.connect(str(b.catalog_path()))
            try:
                return conn.execute("SELECT session_name, revision FROM conversations").fetchone()
            finally:
                conn.close()

        b.json("list")
        self.assertEqual(row(), ("b", 1))
        # The same observation from a genuinely newer scan is a move.
        db.execute("UPDATE conversations SET scan_at = '2000-01-01T00:00:00.000000Z'")
        db.commit()
        db.close()
        b.json("list")
        self.assertEqual(row(), ("a", 2))

    def test_cold_root_follows_the_verified_association_not_the_latest_observation(self):
        b = self.box
        root_a = b.tmp / "root-a"
        root_b = b.tmp / "root-b"
        root_a.mkdir()
        root_b.mkdir()
        b.session("work", agent="codex", remoteControl=False, boxSessionId="box-w")
        b.state("work", launchSessionId=U1)
        b.live_id(U1, TUI_THREAD)
        b.codex_tui("%4", "work", 400, codex_home=root_a)
        id_a = self.by_native(b.json("list"))[TUI_THREAD]["id"]
        b.kill(400)
        b.kill(401)
        b.unpane("%4")
        b.codex_tui("%4", "work", 500, codex_home=root_b)
        id_b = self.by_native(b.json("list"))[TUI_THREAD]["id"]
        self.assertNotEqual(id_a, id_b)
        # A later observation of root A that verified nothing (a conflict or
        # a cached cold look) moves its observation time, not the association.
        db = sqlite3.connect(str(b.catalog_path()))
        db.execute("UPDATE conversations SET last_observed_at = '2099-01-01T00:00:00.000000Z' WHERE id = ?",
                   (id_a,))
        db.commit()
        db.close()
        b.kill(500)
        b.kill(501)
        b.unpane("%4")
        b.registry["work"]["stopped"] = True
        b.session_file_write()
        cold = self.by_native(b.json("list"))[TUI_THREAD]
        self.assertEqual((cold["residency"], cold["id"]), ("cold", id_b))

    def test_whoami_codex_tui_must_be_an_ancestor(self):
        b = self.box
        b.session("work", agent="codex", remoteControl=False, boxSessionId="box-w")
        b.state("work", launchSessionId=U1)
        b.live_id(U1, TUI_THREAD)
        b.codex_tui("%4", "work", 400)
        b.process(402, 401, 4002, ["bash"])
        b.set_self(ppid=402)
        me = b.json("whoami", env={"CODEX_THREAD_ID": TUI_THREAD})
        self.assertEqual(me["status"], "resolved")
        # A hand-run codex in another CODEX_HOME that carries the managed
        # TUI's thread ID is not that TUI.
        b.process(800, 1, 8000, ["codex"], env={"HOME": str(b.home)})
        b.process(801, 800, 8001, ["bash"])
        b.set_self(ppid=801)
        bad = b.json("whoami", rc=1, env={"CODEX_THREAD_ID": TUI_THREAD})
        self.assertEqual(bad["status"], "identity_unresolved")

    # -- MCP facade ------------------------------------------------------
    def mcp(self, calls, env=None):
        lines = [json.dumps({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}}),
                 json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                 json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})]
        for i, (name, args) in enumerate(calls):
            lines.append(json.dumps({"jsonrpc": "2.0", "id": 10 + i, "method": "tools/call",
                                     "params": {"name": name, "arguments": args}}))
        proc = self.box.run("mcp", env=env, stdin="\n".join(lines) + "\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        replies = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual(len(replies), 2 + len(calls))
        self.assertEqual({t["name"] for t in replies[1]["result"]["tools"]},
                         {"list_conversations", "get_conversation", "get_current_conversation"})
        return [r["result"] for r in replies[2:]]

    def normalize(self, value):
        if isinstance(value, dict):
            return {k: self.normalize(v) for k, v in value.items()
                    if k not in ("observedAt", "lastObservedAt", "createdAt", "evidence", "mode")}
        if isinstance(value, list):
            return [self.normalize(v) for v in value]
        return value

    def test_mcp_matches_cli(self):
        self.claude_daemon_box()
        self.box.process(500, 202, 5000, ["python3"])
        self.box.set_self(ppid=500)
        env = {"CLAUDE_PID": "202", "CLAUDE_CODE_SESSION_ID": U3}
        cli_list = self.box.json("list", env=env)
        target = cli_list["items"][0]["address"]
        cli_inspect = self.box.json("inspect", target, env=env)
        cli_self = self.box.json("whoami", env=env)
        res = self.mcp([("list_conversations", {}), ("get_conversation", {"id": target}),
                        ("get_current_conversation", {})], env=env)
        self.assertEqual(self.normalize(res[0]["structuredContent"]), self.normalize(cli_list))
        self.assertEqual(self.normalize(res[1]["structuredContent"]), self.normalize(cli_inspect))
        self.assertEqual(self.normalize(res[2]["structuredContent"]), self.normalize(cli_self))
        self.assertEqual(json.loads(res[0]["content"][0]["text"])["total"], cli_list["total"])
        # the MCP peer of a daemon child can see a different session ID than
        # Bash (PR #1109): ancestry decides, the env value is only noted
        res = self.mcp([("get_current_conversation", {})],
                       env={"CLAUDE_PID": "202", "CLAUDE_CODE_SESSION_ID": U2})
        self.assertEqual(res[0]["structuredContent"]["conversation"]["id"],
                         cli_self["conversation"]["id"])
        # unresolved is equivalent too, and is an MCP error result
        self.box.set_self(ppid=1)
        res = self.mcp([("get_current_conversation", {}), ("get_conversation", {"id": "x"})])
        cli_bad = self.box.json("whoami", rc=1)
        self.assertTrue(res[0]["isError"])
        self.assertEqual(self.normalize(res[0]["structuredContent"]), self.normalize(cli_bad))
        self.assertEqual(res[1]["structuredContent"]["error"]["code"], "invalid_input")


if __name__ == "__main__":
    unittest.main(verbosity=2)
