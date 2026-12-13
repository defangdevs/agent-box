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

    def accept(self, text, re=None):
        mid = self.cli.chat_new_id("w")
        self.cli.chat_append({"t": "in", "id": mid, "text": text, "re": re, "cid": None})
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
        # One wait record per distinct error, not one per attempt.
        waits = [r for _, r in self.cli.chat_read(0)[2] if r["t"] == "wait"]
        self.assertEqual(len(waits), 1)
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
        self.assertEqual(last["recent"], [{"id": first, "session": "web-alpha", "reply": "the answer"}])

    def test_compaction_keeps_recent_messages_under_a_new_epoch(self):
        self.cli.CHAT_MAX_BYTES = 4000
        self.cli.CHAT_KEEP_MESSAGES = 5
        epoch = None
        for n in range(40):
            self.accept("message %d %s" % (n, "x" * 100))
            if epoch is None:
                epoch = self.cli.chat_read(0)[0]
        new_epoch, size, records = self.cli.chat_read(0)
        self.assertNotEqual(epoch, new_epoch)
        self.assertLessEqual(size, 4000 + 200)
        texts = [r["text"] for _, r in records if r["t"] == "in"]
        self.assertEqual(texts[-1].split()[1], "39")
        self.assertGreaterEqual(len(texts), 5)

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


if __name__ == "__main__":
    unittest.main()
