#!/usr/bin/env python3
"""agent-box-simplex: pinned install, owner pinning, refusal of every other contact."""

import hashlib
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

SOURCE = Path(__file__).resolve().parent.parent / "modules/src/simplex-cli.py"


def load_cli(root):
    module = types.ModuleType("simplex_cli_under_test")
    module.__file__ = str(SOURCE)
    exec(compile(SOURCE.read_text(), str(SOURCE), "exec"), module.__dict__)
    module.HOME = root
    module.RUNTIME = root / "runtime"
    module.BINARY = module.RUNTIME / "simplex-chat"
    module.STATE = root / "state"
    module.DB_PREFIX = module.STATE / "db" / "chat"
    module.OWNER = module.STATE / "owner.json"
    module.READY = module.STATE / "ready"
    module.PIDFILE = module.STATE / "daemon.pid"
    return module


def connected(contact_id):
    return {"resp": {"type": "contactConnected", "contact": {"contactId": contact_id}}}


class PolicyTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cli = load_cli(Path(self.temp.name))

    def test_first_contact_is_pinned_while_pairing(self):
        self.assertEqual(self.cli.decide(connected(7), None), ("pin", 7))

    def test_owner_is_left_alone_and_others_are_deleted(self):
        self.assertIsNone(self.cli.decide(connected(7), 7))
        self.assertEqual(self.cli.decide(connected(8), 7), ("delete", 8))

    def test_group_invitations_are_refused(self):
        event = {"resp": {"type": "receivedGroupInvitation", "groupInfo": {"groupId": 3}}}
        self.assertEqual(self.cli.decide(event, 7), ("group", 3))

    def test_malformed_events_do_nothing(self):
        for event in (None, [], {}, {"resp": None}, {"resp": {"type": "contactConnected"}},
                      {"resp": {"type": "contactConnected", "contact": {"contactId": True}}},
                      {"resp": {"type": "contactConnected", "contact": {"contactId": "7"}}},
                      {"resp": {"type": "newChatItems"}}):
            self.assertIsNone(self.cli.decide(event, 7), event)

    def test_owner_file_must_hold_a_positive_integer(self):
        self.cli.STATE.mkdir()
        for text, expected in (('{"contact_id": 4}', 4), ('{"contact_id": "4"}', None),
                               ('{"contact_id": true}', None), ('{"contact_id": 0}', None),
                               ("not json", None)):
            self.cli.OWNER.write_text(text)
            self.assertEqual(self.cli.read_owner(), expected, text)

    def test_apply_sends_the_delete_commands(self):
        ws = mock.Mock()
        self.cli.apply(ws, ("delete", 8))
        self.cli.apply(ws, ("group", 3))
        self.cli.apply(ws, ("pin", 9))
        self.cli.apply(ws, None)
        self.assertEqual([c.args[0] for c in ws.send.call_args_list],
                         ["/_delete @8 full notify=off", "/_delete #3"])


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cli = load_cli(Path(self.temp.name))

    def test_every_supported_architecture_is_pinned(self):
        for machine, (name, digest) in self.cli.ASSETS.items():
            self.assertTrue(name.startswith("simplex-chat-"), machine)
            self.assertRegex(digest, r"^[0-9a-f]{64}$")

    def fake_download(self, data, expected):
        self.cli.ASSETS = {self.cli.platform.machine(): ("asset", expected)}
        response = mock.MagicMock()
        response.__enter__.return_value = response
        chunks = [data, b""]
        response.read.side_effect = lambda n: chunks.pop(0)
        return mock.patch.object(self.cli, "urlopen", return_value=response)

    def test_install_verifies_the_checksum_and_marks_executable(self):
        data = b"binary"
        with self.fake_download(data, hashlib.sha256(data).hexdigest()):
            with mock.patch("builtins.print"):
                self.cli.install()
        self.assertEqual(self.cli.BINARY.read_bytes(), data)
        self.assertEqual(self.cli.BINARY.stat().st_mode & 0o777, 0o700)
        self.assertEqual([p.name for p in self.cli.RUNTIME.iterdir()], ["simplex-chat"])

    def test_install_refuses_a_wrong_checksum_and_leaves_nothing(self):
        with self.fake_download(b"tampered", hashlib.sha256(b"binary").hexdigest()):
            with mock.patch("builtins.print"):
                with self.assertRaisesRegex(RuntimeError, "integrity"):
                    self.cli.install()
        self.assertEqual(list(self.cli.RUNTIME.iterdir()), [])

    def test_matching_runtime_is_not_downloaded_again(self):
        data = b"binary"
        self.cli.ASSETS = {self.cli.platform.machine(): ("asset", hashlib.sha256(data).hexdigest())}
        self.cli.RUNTIME.mkdir()
        self.cli.BINARY.write_bytes(data)
        with mock.patch.object(self.cli, "urlopen", side_effect=AssertionError("downloaded")):
            self.cli.install()


class UnlinkTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cli = load_cli(Path(self.temp.name))

    def test_unlink_erases_state_and_keeps_the_runtime(self):
        self.cli.RUNTIME.mkdir()
        self.cli.BINARY.write_text("binary")
        self.cli.DB_PREFIX.parent.mkdir(parents=True)
        (self.cli.DB_PREFIX.parent / "chat_agent.db").write_text("keys")
        self.cli.OWNER.write_text('{"contact_id": 4}')
        self.cli.READY.write_text("1")
        self.cli.unlink()
        self.assertFalse(self.cli.STATE.exists())
        self.assertTrue(self.cli.BINARY.exists())

    def test_a_stale_pid_file_is_not_trusted(self):
        self.cli.STATE.mkdir()
        self.cli.PIDFILE.write_text(str(__import__("os").getpid()))  # a real pid, not our binary
        self.assertIsNone(self.cli.daemon_pid())
        with mock.patch.object(self.cli.os, "kill", side_effect=AssertionError("killed")):
            self.cli.unlink()

    def test_unlink_refuses_a_symlinked_state(self):
        target = Path(self.temp.name) / "elsewhere"
        target.mkdir()
        self.cli.STATE.symlink_to(target)
        with self.assertRaisesRegex(RuntimeError, "symlink"):
            self.cli.unlink()
        self.assertTrue(target.exists())


class WebSocketTest(unittest.TestCase):
    """The hand-written client against a minimal server, both frame lengths."""

    def serve(self, replies):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        self.addCleanup(server.close)
        seen = []

        def run():
            conn, _ = server.accept()
            head = b""
            while b"\r\n\r\n" not in head:
                head += conn.recv(1)
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\n\r\n")
            frame = conn.recv(65536)
            length = frame[1] & 127
            offset = 2 if length < 126 else 4
            mask = frame[offset:offset + 4]
            body = bytes(b ^ mask[i % 4] for i, b in enumerate(frame[offset + 4:]))
            seen.append(json.loads(body))
            for reply in replies:
                data = json.dumps(reply).encode()
                if len(data) < 126:
                    conn.sendall(bytes([0x81, len(data)]) + data)
                else:
                    conn.sendall(bytes([0x81, 126]) + len(data).to_bytes(2, "big") + data)
            conn.close()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return server.getsockname()[1], seen, thread

    def test_round_trip_with_short_and_long_frames(self):
        cli = load_cli(Path("/nonexistent"))
        long_reply = {"resp": {"type": "x", "pad": "y" * 500}}
        wsport, seen, thread = self.serve([{"resp": {"type": "a"}}, long_reply])
        ws = cli.Socket(wsport)
        ident = ws.send("/c")
        self.assertEqual(ws.receive(), {"resp": {"type": "a"}})
        self.assertEqual(ws.receive(), long_reply)
        thread.join(5)
        self.assertEqual(seen, [{"corrId": ident, "cmd": "/c"}])
        with self.assertRaises(EOFError):
            ws.receive()


if __name__ == "__main__":
    unittest.main(verbosity=2)
