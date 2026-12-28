#!/usr/bin/env python3
"""The web chat channel: durable accept, ordered routing with retry, replies.

Runs the real store (modules/src/lib/chat-store.py) and the real CLI
(modules/src/chat-cli.py) composed the way both backends build them, against a
fake `agent-box-whatsapp` whose behaviour each test chooses."""

import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "modules/src/lib/chat-store.py"
SOURCE = ROOT / "modules/src/chat-cli.py"


def load_cli(home):
    module = types.ModuleType("chat_cli_under_test")
    module.__file__ = str(SOURCE)
    code = STORE.read_text() + "\n\n" + SOURCE.read_text()
    exec(compile(code, str(SOURCE), "exec"), module.__dict__)
    module.CHAT_DIR = str(home / ".local/state/agent-box/chat")
    return module


FAKE_ROUTER = """#!%s
import json, os, sys
request = json.load(sys.stdin)
log = os.environ["FAKE_ROUTE_LOG"]
with open(log, "a") as f:
    f.write(json.dumps(request) + "\\n")
mode = open(os.environ["FAKE_ROUTE_MODE"]).read().strip()
if mode == "fail":
    print("no backend answered", file=sys.stderr)
    sys.exit(1)
print(json.dumps({"session": "web-" + request["message"]["text"].split()[0], "action": "NEW"}))
"""


class ChatTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.cli = load_cli(self.home)
        self.router = self.home / "agent-box-whatsapp"
        self.router.write_text(FAKE_ROUTER % sys.executable)
        self.router.chmod(0o700)
        self.mode = self.home / "mode"
        self.mode.write_text("ok")
        self.routes = self.home / "routes.jsonl"
        env = {"AGENT_BOX_WHATSAPP_BIN": str(self.router), "FAKE_ROUTE_LOG": str(self.routes),
               "FAKE_ROUTE_MODE": str(self.mode)}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def accept(self, text, re=None, cid=None):
        mid = self.cli.chat_new_id("w")
        self.cli.chat_append({"t": "in", "id": mid, "text": text, "re": re, "cid": cid})
        return mid

    def messages(self):
        return self.cli.chat_fold(self.cli.chat_read(0)[2])

    def requests(self):
        if not self.routes.exists():
            return []
        return [json.loads(line) for line in self.routes.read_text().splitlines()]

    def drain(self, state=None, rounds=10):
        state = {} if state is None else state
        for _ in range(rounds):
            self.cli.serve_once(state)
        return state

    def test_log_is_private_and_starts_with_an_epoch(self):
        self.accept("hello")
        log, lock = self.cli.chat_paths()
        self.assertEqual(stat.S_IMODE(os.stat(self.cli.CHAT_DIR).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(log).st_mode), 0o600)
        epoch, size, records = self.cli.chat_read(0)
        self.assertTrue(epoch)
        self.assertEqual(os.path.getsize(log), size)
        self.assertEqual([r["t"] for _, r in records], ["in"])

    def test_read_after_an_offset_returns_only_newer_records(self):
        self.accept("one")
        _, offset, _ = self.cli.chat_read(0)
        self.accept("two")
        _, _, records = self.cli.chat_read(offset)
        self.assertEqual([r["text"] for _, r in records], ["two"])

    def test_a_torn_last_line_is_left_for_the_next_read(self):
        self.accept("one")
        log = self.cli.chat_paths()[0]
        with open(log, "ab") as f:
            f.write(b'{"t":"in","id":"wpartial"')
        _, offset, records = self.cli.chat_read(0)
        self.assertEqual(len(records), 1)
        self.assertLess(offset, os.path.getsize(log))
        # A writer that died mid-record must not swallow the next record.
        self.accept("two")
        texts = [r["text"] for _, r in self.cli.chat_read(0)[2]]
        self.assertEqual(texts, ["one", "two"])

    def test_a_short_write_is_rolled_back_not_reported(self):
        self.accept("one")
        log = self.cli.chat_paths()[0]
        size = os.path.getsize(log)
        real_write = os.write
        calls = []

        def short_then_full(fd, data):
            calls.append(len(data))
            if len(calls) == 1:
                return real_write(fd, bytes(data[:5]))
            raise OSError(28, "No space left on device")
        with mock.patch.object(self.cli.chat_os, "write", side_effect=short_then_full):
            with self.assertRaises(OSError):
                self.accept("two")
        self.assertEqual(os.path.getsize(log), size)
        self.accept("three")
        self.assertEqual([r["text"] for _, r in self.cli.chat_read(0)[2]], ["one", "three"])

    def test_messages_route_in_order_on_the_web_channel(self):
        first = self.accept("alpha first")
        second = self.accept("beta second")
        self.drain()
        sent = self.requests()
        self.assertEqual([r["message"]["id"] for r in sent], [first, second])
        self.assertEqual(sent[0]["channel"], "web")
        self.assertEqual(sent[0]["reply"], "agent-box-chat reply " + first)
        self.assertEqual(sent[0]["ack"], "agent-box-chat ack " + first)
        states = {m["id"]: (m["state"], m["session"]) for m in self.messages()}
        self.assertEqual(states[first], ("routed", "web-alpha"))
        self.assertEqual(states[second], ("routed", "web-beta"))

    def test_a_failed_route_is_retried_and_never_overtaken(self):
        self.mode.write_text("fail")
        first = self.accept("alpha")
        state = self.drain()
        self.accept("beta")
        self.drain(state)
        self.assertEqual({r["message"]["id"] for r in self.requests()}, {first})
        message = self.messages()[0]
        self.assertEqual(message["state"], "pending")
        self.assertIn("no backend answered", message["error"])
        # One attempt per retry window, not one per worker tick.
        waits = [r for _, r in self.cli.chat_read(0)[2] if r["t"] == "wait"]
        self.assertEqual(len(waits), 1)
        self.assertEqual(state["backoff"], self.cli.RETRY_AFTER)
        self.mode.write_text("ok")
        state["retry_at"] = 0
        self.drain(state)
        self.assertEqual([m["state"] for m in self.messages()], ["routed", "routed"])

    def test_cancelling_a_stuck_message_lets_the_next_one_through(self):
        self.mode.write_text("fail")
        first = self.accept("alpha")
        state = self.drain()
        second = self.accept("beta")
        self.cli.chat_append({"t": "cancel", "id": first})
        self.mode.write_text("ok")
        self.drain(state)
        states = {m["id"]: m["state"] for m in self.messages()}
        self.assertEqual(states, {first: "cancelled", second: "routed"})

    def test_a_cancel_cannot_land_while_a_route_is_in_flight(self):
        mid = self.accept("alpha")
        self.assertTrue(self.cli.claim(mid))
        self.cli.chat_append({"t": "cancel", "id": mid})
        message = self.messages()[0]
        self.assertEqual((message["state"], message["claimed"]), ("pending", True))
        # A failed route releases the claim; then a cancel holds, and the
        # worker no longer claims the message.
        self.cli.chat_append({"t": "wait", "id": mid, "error": "down"})
        self.cli.chat_append({"t": "cancel", "id": mid})
        self.assertEqual(self.messages()[0]["state"], "cancelled")
        self.assertFalse(self.cli.claim(mid))
        self.drain()
        self.assertEqual(self.requests(), [])

    def test_a_stale_claim_from_a_dead_worker_is_taken_over(self):
        mid = self.accept("alpha")
        self.cli.chat_append({"t": "claim", "id": mid})
        self.drain()
        self.assertEqual(self.messages()[0]["state"], "routed")

    def test_a_failed_read_is_retried_on_the_next_tick(self):
        mid = self.accept("alpha")
        state = {"retry_at": float("inf")}
        with mock.patch.object(self.cli, "chat_read", side_effect=OSError("transient")):
            with self.assertRaises(OSError):
                self.cli.serve_once(state)
        self.assertNotIn("fingerprint", state)
        self.drain(state)
        self.assertEqual([m["id"] for m in self.messages() if m["state"] == "routed"], [mid])

    def test_history_is_trimmed_to_the_router_input_limit(self):
        wide = "\u6c49" * 2000   # escapes to six characters each in the request
        earlier = [{"id": "w%020d" % n, "state": "routed", "session": "web-s",
                    "answers": [{"id": "o%020d" % n, "text": wide}]} for n in range(50)]
        message = {"id": "wtarget", "text": "next", "state": "pending", "re": None, "at": 1}
        request = self.cli.route_request(earlier + [message], message)
        self.assertLessEqual(len(json.dumps(request)), self.cli.ROUTER_INPUT)
        self.assertTrue(request["recent"])
        self.assertEqual(request["recent"][-1]["id"], earlier[-1]["id"])
        small = self.cli.route_request(earlier[:3] + [message], message)
        self.assertEqual(len(small["recent"]), 3)

    def test_reply_refuses_a_nul(self):
        mid = self.accept("alpha")
        with self.assertRaises(self.cli.ChatError):
            self.cli.main(["reply", mid, "bad\x00text"])

    def test_reply_and_ack_attach_to_the_message(self):
        mid = self.accept("alpha")
        self.drain()
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(self.cli.main(["ack", mid]), 0)
            self.assertEqual(self.cli.main(["ack", mid]), 0)
            self.assertEqual(self.cli.main(["reply", mid, "Done:", "it", "works"]), 0)
            with mock.patch("sys.stdin", io.StringIO("line one\nline two\n")):
                self.assertEqual(self.cli.main(["reply", mid, "-"]), 0)
        message = self.messages()[0]
        self.assertTrue(message["acked"])
        self.assertEqual([a["text"] for a in message["answers"]], ["Done: it works", "line one\nline two"])
        acks = [r for _, r in self.cli.chat_read(0)[2] if r["t"] == "ack"]
        self.assertEqual(len(acks), 1)

    def test_a_lone_help_flag_prints_usage_and_sends_nothing(self):
        mid = self.accept("alpha")
        for argv in (["--help"], ["-h"], ["reply", mid, "--help"], ["reply", mid, "-h"]):
            out = io.StringIO()
            with mock.patch("sys.stdout", out):
                self.assertEqual(self.cli.main(argv), 0)
            self.assertIn("usage: agent-box-chat", out.getvalue())
        self.assertEqual(self.messages()[0].get("answers", []), [])
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(self.cli.main(["reply", mid, "--help", "me"]), 0)
        self.assertEqual([a["text"] for a in self.messages()[0]["answers"]], ["--help me"])

    def test_reply_refuses_an_unknown_or_malformed_id(self):
        with self.assertRaises(self.cli.ChatError):
            self.cli.main(["reply", "wnosuchmessage000000", "hi"])
        with self.assertRaises(self.cli.ChatError):
            self.cli.main(["reply", "../etc/passwd", "hi"])

    def test_a_quote_routes_with_a_reply_hint_and_history(self):
        first = self.accept("alpha")
        self.drain()
        with mock.patch("sys.stdout", io.StringIO()):
            self.cli.main(["reply", first, "the answer"])
        answer = self.messages()[0]["answers"][0]["id"]
        self.accept("gamma follow up", re=answer)
        self.drain()
        last = self.requests()[-1]
        self.assertEqual(last["message"]["reply_to_message"], first)
        self.assertEqual(last["message"]["reply_to_session"], "web-alpha")
        self.assertEqual(last["recent"], [{"id": first, "session": "web-alpha", "reply": "the answer"}])

    def test_compaction_keeps_recent_and_pending_messages_under_a_new_epoch(self):
        self.cli.CHAT_MAX_BYTES = 6000
        self.cli.CHAT_KEEP_MESSAGES = 5
        epoch = None
        state = {}
        ids = []
        for n in range(40):
            if n == 30:
                self.mode.write_text("fail")   # the router goes down: 30..39 stay pending
            ids.append(self.accept("m%d %s" % (n, "x" * 100), cid="c%d" % n))
            self.drain(state, rounds=2)
            if epoch is None:
                epoch = self.cli.chat_read(0)[0]
        new_epoch, size, records = self.cli.chat_read(0)
        self.assertNotEqual(epoch, new_epoch)
        kept = [r["id"] for _, r in records if r["t"] == "in"]
        # Every message still waiting to route survives, however many there are.
        self.assertEqual(kept[-10:], ids[30:])
        self.assertLess(len(kept), 40)
        self.assertEqual([m["state"] for m in self.messages()][-10:], ["pending"] * 10)
        # The dropped messages' client ids are remembered for retries.
        dropped = set(ids) - set(kept)
        receipts = set(self.cli.chat_receipts())
        self.assertTrue(dropped)
        self.assertEqual(receipts, {"c%d" % ids.index(mid) for mid in dropped})

    def test_symlinked_log_is_refused(self):
        self.accept("alpha")
        log = Path(self.cli.chat_paths()[0])
        log.unlink()
        target = self.home / "elsewhere"
        target.write_text("")
        log.symlink_to(target)
        with self.assertRaises(OSError):
            self.accept("beta")
        self.assertEqual(target.read_text(), "")

    def test_a_torn_record_longer_than_the_repair_window_keeps_the_earlier_history(self):
        # A valid message can be 70,000+ bytes once JSON-escaped; a writer that
        # died after 70,000 of them leaves no newline in the last 64 KiB.
        self.accept("one")
        pending = self.accept("two")
        log = self.cli.chat_paths()[0]
        with open(log, "ab") as f:
            f.write(b'{"t":"in","id":"wtorn","text":"' + b"x" * 70000)
        self.accept("three")
        texts = [r["text"] for _, r in self.cli.chat_read(0)[2] if r["t"] == "in"]
        self.assertEqual(texts, ["one", "two", "three"])
        self.assertIn(pending, [m["id"] for m in self.messages()])

    def test_a_torn_log_with_no_newline_at_all_is_emptied_not_kept(self):
        log = self.cli.chat_paths()[0]
        os.makedirs(os.path.dirname(log), mode=0o700)
        with open(log, "wb") as f:
            f.write(b'{"t":"head"')
        self.accept("one")
        self.assertEqual([r["text"] for _, r in self.cli.chat_read(0)[2]], ["one"])

    def test_every_append_syncs_the_log_directory_and_the_ones_above_it(self):
        synced = []
        real = self.cli._chat_fsync_dir
        self.cli._chat_fsync_dir = lambda path: (synced.append(path), real(path))[1]
        self.accept("one")
        directory = os.path.dirname(self.cli.chat_paths()[0])
        # The log's directory, and the ones made for it, up the tree.
        self.assertEqual(synced[0], directory)
        self.assertIn(str(self.home / ".local/state/agent-box"), synced)
        self.assertIn(str(self.home / ".local"), synced)
        # Not only the first time: whether a directory exists proves nothing
        # about whether an earlier writer got its entry to disk.
        del synced[:]
        self.accept("two")
        self.assertEqual(synced[0], directory)

    def test_a_failed_directory_sync_fails_the_send_and_is_tried_again_on_the_next(self):
        real = self.cli._chat_fsync_dir
        calls = []

        def flaky(path):
            calls.append(path)
            if len(calls) == 1:
                raise OSError(5, "Input/output error")
            return real(path)

        self.cli._chat_fsync_dir = flaky
        with self.assertRaises(OSError):
            self.accept("one")      # the send is not acknowledged
        self.accept("two")          # the retry syncs again, and succeeds
        self.assertGreater(len(calls), 1)
        self.assertEqual([r["text"] for _, r in self.cli.chat_read(0)[2]], ["one", "two"])

    def test_a_failed_compaction_does_not_fail_the_append_that_triggered_it(self):
        self.cli.CHAT_MAX_BYTES = 500
        self.accept("a" * 100)
        with mock.patch.object(self.cli, "_chat_compact", side_effect=OSError(28, "No space left on device")):
            with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                self.cli.chat_append({"t": "in", "id": "wbig", "text": "b" * 600, "re": None, "cid": None})
        # The record is on disk exactly once: a retry would have added it twice.
        self.assertEqual([r["id"] for _, r in self.cli.chat_read(0)[2] if r["id"] == "wbig"], ["wbig"])
        self.assertIn("compaction failed", err.getvalue())

    def test_a_read_with_no_lock_file_is_the_empty_first_use_snapshot(self):
        self.accept("one")
        os.unlink(self.cli.chat_paths()[1])
        self.assertEqual(self.cli.chat_read(0), ("", 0, []))

    def test_a_reader_waits_for_a_writer_instead_of_seeing_an_append_in_flight(self):
        import threading
        self.accept("one")
        entered, release, seen = threading.Event(), threading.Event(), []

        def writer():
            def hold():
                entered.set()
                release.wait(5)
            self.cli.chat_locked(hold)

        thread = threading.Thread(target=writer)
        thread.start()
        entered.wait(5)
        reader = threading.Thread(target=lambda: seen.append(self.cli.chat_read(0)))
        reader.start()
        reader.join(0.3)
        self.assertTrue(reader.is_alive(), "the read must wait for the writer lock")
        release.set()
        thread.join(5)
        reader.join(5)
        self.assertEqual(len(seen), 1)

    def test_retained_history_above_the_limit_is_not_rewritten_on_every_append(self):
        self.cli.CHAT_MAX_BYTES = 4000
        self.cli.CHAT_KEEP_MESSAGES = 500
        epochs = set()
        for n in range(60):
            self.accept("m%d %s" % (n, "x" * 200), cid="c%d" % n)
            epochs.add(self.cli.chat_read(0)[0])
        # Everything is retained (the keep count is high), so the log sits
        # above the limit after the first compaction. It is rewritten only
        # after real growth, not once per append: far fewer than 60 epochs.
        self.assertLess(len(epochs), 12)
        self.assertEqual(len([r for _, r in self.cli.chat_read(0)[2] if r["t"] == "in"]), 60)

    def test_a_claim_that_failed_is_retried_after_the_worker_was_idle(self):
        state = {}
        self.cli.serve_once(state)   # empty pass: idle until the log changes
        self.assertEqual(state["retry_at"], float("inf"))
        mid = self.accept("alpha")
        with mock.patch.object(self.cli, "claim", side_effect=OSError("lock busy")):
            with self.assertRaises(OSError):
                self.cli.serve_once(state)
        self.assertNotIn("fingerprint", state)
        self.drain(state)   # the log did not change since, and it must still go
        self.assertEqual([m["id"] for m in self.messages() if m["state"] == "routed"], [mid])

    def test_only_one_worker_holds_the_worker_lock(self):
        import fcntl
        first = self.cli.worker_lock()
        other = os.open(os.path.join(self.cli.CHAT_DIR, "worker.lock"), os.O_RDWR)
        self.addCleanup(os.close, other)
        with self.assertRaises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.close(first)   # what the lock's holder dying does
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

    def write(self, name, data):
        path = self.home / name
        path.write_bytes(data)
        return str(path)

    def test_reply_file_stores_media_outside_the_log_and_records_the_facts(self):
        mid = self.accept("chart please")
        picture = self.write("chart.txt", self.PNG)   # the name lies; the bytes decide
        notes = self.write("notes.svg", b"<svg onload=alert(1)/>")
        self.assertEqual(self.cli.main(["reply", mid, "--file", picture, "--file", notes, "here", "you", "go"]), 0)
        answer = self.messages()[0]["answers"][0]
        self.assertEqual(answer["text"], "here you go")
        png, svg = answer["files"]
        self.assertEqual((png["type"], png["name"], png["size"]), ("image/png", "chart.txt", len(self.PNG)))
        self.assertTrue(png["id"].endswith(".png"))
        self.assertEqual(svg["type"], "application/octet-stream")   # SVG is download-only
        self.assertTrue(svg["id"].endswith(".svg"))
        self.assertEqual(sorted(png), ["id", "name", "size", "type"])
        stored = Path(self.cli.chat_media_dir()) / png["id"]
        self.assertEqual(stored.read_bytes(), self.PNG)
        self.assertEqual(stat.S_IMODE(stored.stat().st_mode), 0o600)
        self.assertNotIn(self.PNG.decode("latin-1"), Path(self.cli.chat_paths()[0]).read_text())

    def test_reply_with_only_files_needs_no_text_and_no_stdin(self):
        mid = self.accept("x")
        with mock.patch("sys.stdin", io.StringIO("")):
            self.cli.main(["reply", mid, "--file", self.write("a.png", self.PNG)])
        self.assertEqual(self.messages()[0]["answers"][0]["text"], "")

    def test_a_text_file_alone_is_refused_as_a_mistaken_answer(self):
        mid = self.accept("x")
        answer = self.write("answer.TXT", b"the long answer")
        with self.assertRaisesRegex(self.cli.ChatError, "reply %s - < FILE" % mid):
            self.cli.main(["reply", mid, "--file", answer])
        self.assertEqual(self.messages()[0]["answers"], [])
        self.assertEqual(self.cli.main(["reply", mid, "--file", answer, "the log"]), 0)

    def test_reply_file_refuses_what_it_should(self):
        mid = self.accept("x")
        with self.assertRaises(self.cli.ChatError):
            self.cli.main(["reply", mid, "--file", str(self.home / "missing")])
        with self.assertRaises(self.cli.ChatError):
            self.cli.main(["reply", mid, "--file", str(self.home)])          # a directory
        fifo = self.home / "fifo"
        os.mkfifo(fifo)
        with self.assertRaises(self.cli.ChatError):
            self.cli.main(["reply", mid, "--file", str(fifo)])               # would block a read
        big = self.write("big.bin", b"\x01" * (self.cli.CHAT_MEDIA_MAX + 1))
        with self.assertRaises(self.cli.ChatError):
            self.cli.main(["reply", mid, "--file", big])
        one = self.write("one.png", self.PNG)
        with self.assertRaises(self.cli.ChatError):
            self.cli.main(["reply", mid] + ["--file", one] * 6)
        with self.assertRaises(self.cli.ChatError):
            self.cli.main(["reply", mid, "--file", self.write("empty", b"")])
        self.assertEqual(self.messages()[0].get("answers"), None)
        media = Path(self.cli.chat_media_dir())
        self.assertEqual([p.name for p in media.iterdir()] if media.exists() else [], [])

    def test_a_double_dash_ends_the_options(self):
        self.assertEqual(self.cli.split_files(["--", "--file", "x"]), (["--file", "x"], []))
        self.assertEqual(self.cli.split_files(["--file=a", "hi", "--file", "b"]), (["hi"], ["a", "b"]))

    def test_the_router_request_names_the_stored_attachments(self):
        shot = self.cli.chat_media_store(io.BytesIO(self.PNG), "shot [1].png")
        mid = self.cli.chat_new_id("w")
        self.cli.chat_append({"t": "in", "id": mid, "text": "see this", "files": [shot]})
        self.drain()
        line = self.requests()[0]["message"]["attachments"]
        self.assertEqual(line, "%s (shot _1_.png, image/png, %d bytes)" % (
            os.path.join(self.cli.chat_media_dir(), shot["id"]), len(self.PNG)))

    def test_media_validation_rebuilds_the_record_from_the_file(self):
        shot = self.cli.chat_media_store(io.BytesIO(self.PNG), "a.png")
        files = self.cli.chat_media_files([{"id": shot["id"], "name": "../../etc/passwd", "type": "text/html", "size": 1}])
        self.assertEqual(files, [{"id": shot["id"], "name": "passwd", "type": "image/png", "size": len(self.PNG)}])
        for bad in ({"id": "../x"}, {"id": "fabcdefghijklmnopqrst.png"}, {"id": shot["id"] + "/.."}, {}, "str"):
            with self.assertRaises(self.cli.ChatError):
                self.cli.chat_media_files([bad])
        with self.assertRaises(self.cli.ChatError):
            self.cli.chat_media_files([{"id": shot["id"]}] * 5 + [{"id": shot["id"]}])
        link = Path(self.cli.chat_media_dir()) / "fzzzzzzzzzzzzzzzzzzzz.png"
        link.symlink_to("/etc/hostname")
        self.assertIsNone(self.cli.chat_media_describe({"id": link.name}))

    def test_compaction_removes_the_media_of_dropped_messages_and_old_orphans(self):
        cli = self.cli
        old = cli.chat_media_store(io.BytesIO(self.PNG), "old.png")
        orphan = cli.chat_media_store(io.BytesIO(self.PNG), "never-sent.png")
        fresh = cli.chat_media_store(io.BytesIO(self.PNG), "fresh.png")
        kept = cli.chat_media_store(io.BytesIO(self.PNG), "kept.png")
        first = cli.chat_new_id("w")
        cli.chat_append({"t": "in", "id": first, "text": "old", "files": [old]})
        cli.chat_append({"t": "routed", "id": first, "session": "s", "action": "NEW"})
        last = cli.chat_new_id("w")
        cli.chat_append({"t": "in", "id": last, "text": "new", "files": [kept]})
        cli.chat_append({"t": "routed", "id": last, "session": "s", "action": "NEW"})
        past = __import__("time").time() - cli.CHAT_MEDIA_GRACE - 60
        os.utime(Path(cli.chat_media_dir()) / orphan["id"], (past, past))
        with mock.patch.object(cli, "CHAT_KEEP_MESSAGES", 1):
            cli.chat_locked(lambda: cli._chat_compact(cli.chat_paths()[0]))
        left = sorted(p.name for p in Path(cli.chat_media_dir()).iterdir())
        self.assertEqual(left, sorted([kept["id"], fresh["id"]]))   # a recent upload may still be sent


    WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 40

    def fake_transcriber(self, body):
        script = self.home / "agent-box-transcribe"
        script.write_text("#!%s\nimport os, sys\nopen(os.environ['FAKE_TRANSCRIBE_LOG'], 'a').write(' '.join(sys.argv[1:]) + '\\n')\n%s\n"
                          % (sys.executable, body))
        script.chmod(0o700)
        patcher = mock.patch.dict(os.environ, {"AGENT_BOX_TRANSCRIBE_BIN": str(script),
                                               "FAKE_TRANSCRIBE_LOG": str(self.home / "transcribe.log")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def voice(self, text=""):
        clip = self.cli.chat_media_store(io.BytesIO(self.WEBM), "voice-1.webm")
        mid = self.cli.chat_new_id("w")
        self.cli.chat_append({"t": "in", "id": mid, "text": text, "files": [clip]})
        return mid, clip

    def test_audio_is_recognised_from_its_bytes_not_its_name(self):
        clip = self.cli.chat_media_store(io.BytesIO(self.WEBM), "notes.txt")
        self.assertEqual((clip["type"], clip["id"].rsplit(".", 1)[1]), ("audio/webm", "webm"))
        for head, kind in ((b"OggS" + b"\0" * 12, "audio/ogg"), (b"\0\0\0\x18ftypM4A ", "audio/mp4"),
                           (b"ID3\x04" + b"\0" * 12, "audio/mpeg"), (b"RIFF\0\0\0\0WAVE", "audio/wav")):
            self.assertEqual(self.cli.chat_sniff(head), kind)

    def test_a_voice_message_is_transcribed_before_it_is_routed(self):
        self.fake_transcriber("print('  new   topic: buy milk ')")
        mid, clip = self.voice()
        self.drain()
        (request,) = self.requests()
        self.assertEqual(request["message"]["text"], "[voice message, transcribed on this box] new topic: buy milk")
        self.assertEqual(self.messages()[0]["transcript"], "new topic: buy milk")
        args = (self.home / "transcribe.log").read_text().split()
        self.assertEqual(args[:4], ["--model", "base", "--lang", "auto"])
        self.assertEqual(args[4], os.path.join(self.cli.chat_media_dir(), clip["id"]))

    def test_typed_text_and_a_transcript_are_both_routed(self):
        self.fake_transcriber("print('hello there')")
        self.voice("context first")
        self.drain()
        self.assertEqual(self.requests()[0]["message"]["text"],
                         "context first\n[voice message, transcribed on this box] hello there")

    def test_a_failed_transcription_routes_nothing_and_is_retried_without_overtaking(self):
        self.fake_transcriber("sys.exit('whisper broke')")
        self.voice()
        later = self.accept("second")
        self.drain()
        self.assertEqual(self.requests(), [])
        self.assertEqual(self.messages()[0]["error"], "whisper broke")
        self.assertEqual(self.messages()[1]["id"], later)
        self.assertEqual(self.messages()[1]["state"], "pending")

    def test_a_transcript_is_made_once_across_route_retries(self):
        self.fake_transcriber("print('hi')")
        self.voice()
        self.mode.write_text("fail")
        state = self.drain(rounds=2)
        self.mode.write_text("ok")
        state["retry_at"] = 0
        self.drain(state)
        self.assertEqual(len((self.home / "transcribe.log").read_text().splitlines()), 1)
        self.assertEqual(len(self.requests()), 2)

    def test_silence_is_routed_with_a_marker_so_the_session_can_say_so(self):
        self.fake_transcriber("print('')")
        self.voice()
        self.drain()
        self.assertEqual(self.requests()[0]["message"]["text"],
                         "[voice message, transcribed on this box] " + self.cli.NO_SPEECH)

    def test_a_clip_cut_short_keeps_what_was_heard_and_says_so(self):
        self.fake_transcriber("print('WARNING: the audio is longer than 15 minutes', file=sys.stderr); print('part')")
        self.voice()
        self.drain(rounds=1)
        self.assertIn("part " + self.cli.CUT_SHORT, self.requests()[0]["message"]["text"])

    def test_a_file_that_is_not_audio_does_not_block_later_messages(self):
        self.fake_transcriber("print('could not decode x as audio: bad', file=sys.stderr); sys.exit(1)")
        self.voice()
        later = self.accept("second")
        self.drain()
        self.assertEqual([m["state"] for m in self.messages()], ["routed", "routed"])
        self.assertIn(self.cli.NOT_AUDIO, self.requests()[0]["message"]["text"])
        self.assertEqual(self.messages()[1]["id"], later)

    def test_a_very_long_transcript_is_cut_to_fit_the_router(self):
        self.fake_transcriber("print('x' * 50000)")
        self.voice()
        self.drain()
        self.assertLess(len(self.requests()[0]["message"]["text"]), self.cli.TRANSCRIPT_MAX + 200)

    def test_a_symlinked_media_directory_is_refused(self):
        real = self.home / "elsewhere"
        real.mkdir()
        self.cli.chat_ensure_dir()
        os.symlink(real, self.cli.chat_media_dir())
        with self.assertRaises(self.cli.ChatError):
            self.cli.chat_media_store(io.BytesIO(self.WEBM), "v.webm")
        self.assertEqual(list(real.iterdir()), [])

    def test_an_abandoned_upload_is_swept_without_the_log_growing(self):
        old = self.cli.chat_media_store(io.BytesIO(self.WEBM), "v.webm")
        fresh = self.cli.chat_media_store(io.BytesIO(self.WEBM), "w.webm")
        path = os.path.join(self.cli.chat_media_dir(), old["id"])
        past = time.time() - self.cli.CHAT_MEDIA_GRACE - 60
        os.utime(path, (past, past))
        self.cli.chat_sweep_media()
        self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.exists(os.path.join(self.cli.chat_media_dir(), fresh["id"])))

    def test_a_message_without_audio_never_starts_the_transcriber(self):
        self.fake_transcriber("print('x')")
        self.accept("plain")
        shot = self.cli.chat_media_store(io.BytesIO(self.PNG), "a.png")
        self.cli.chat_append({"t": "in", "id": self.cli.chat_new_id("w"), "text": "pic", "files": [shot]})
        self.drain()
        self.assertFalse((self.home / "transcribe.log").exists())
        self.assertEqual(len(self.requests()), 2)


if __name__ == "__main__":
    unittest.main()
