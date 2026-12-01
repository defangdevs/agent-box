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
import socket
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
                if self.mode == "hang" and method != "initialize":
                    time.sleep(30)
                    return
                params = msg.get("params") or {}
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

    def process(self, pid, ppid, start, argv):
        d = self.proc / str(pid)
        d.mkdir(exist_ok=True)
        (d / "stat").write_text(stat_line(pid, ppid, start))
        (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")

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
        panes.write_text("".join("%s\t%s\n" % kv for kv in self.panes.items()))
        script = self.bin / "tmux"
        script.write_text("#!/bin/sh\nif [ -e %s ]; then echo 'no server running on /tmp/x' >&2; exit 1; fi\n"
                          "cat %s\n" % (self.tmp / "tmux-down", panes))
        script.chmod(0o755)

    def pane(self, pane, name):
        self.panes[pane] = name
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
        catalog = json.loads((self.box.home / ".local/state/agent-box/conversations/catalog.json").read_text())
        self.assertEqual(len(catalog["bindings"]), 3)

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
        b.pane("%4", "work")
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
        path = self.box.home / ".local/state/agent-box/conversations/catalog.json"
        path.write_text("{broken")
        err = self.box.json("list", rc=1)
        self.assertEqual(err["error"]["code"], "catalog_unreadable")
        self.assertEqual(path.read_text(), "{broken")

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
