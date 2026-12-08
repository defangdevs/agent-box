#!/usr/bin/env python3
"""Tests for agent-box-sk-agent (issue #1117).

A software P-256 key stands in for the browser's authenticator: sshd cannot
tell the difference. The last test runs the real ssh client against a real
sshd on loopback when both are installed:

    python3 tests/test-sk-agent.py
"""

import base64
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import pwd
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parent.parent


def load():
    path = REPO / "modules" / "src" / "sk-agent.py"
    loader = importlib.machinery.SourceFileLoader("sk_agent", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


sk = load()
RP = b"box.example.test"
ORIGIN = "https://box.example.test"


class SoftKey:
    def __init__(self, work):
        self.pem = os.path.join(work, "soft.pem")
        subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey",
                        "-noout", "-out", self.pem], check=True,
                       capture_output=True)
        spki = subprocess.run(["openssl", "ec", "-in", self.pem, "-pubout",
                               "-outform", "DER"], check=True,
                              capture_output=True).stdout
        self.point = sk.spki_point(spki)
        self.cred = os.urandom(16)
        self.flags = 0x01
        self.counter = 0
        self.seen = []

    def entry(self):
        return {"point": self.point, "application": RP, "label": "soft",
                "credential_id": self.cred}

    def ask(self, request):
        self.seen.append(request)
        self.counter += 1
        auth = (hashlib.sha256(RP).digest() + bytes([self.flags])
                + self.counter.to_bytes(4, "big"))
        client = json.dumps({"type": "webauthn.get",
                             "challenge": request["challenge"],
                             "origin": ORIGIN, "crossOrigin": False},
                            separators=(",", ":")).encode()
        digest_in = auth + hashlib.sha256(client).digest()
        der = subprocess.run(["openssl", "dgst", "-sha256", "-sign", self.pem],
                             input=digest_in, check=True,
                             capture_output=True).stdout
        return {"authenticator_data": auth, "client_data_json": client,
                "signature": der}


def userauth(key_blob, host_key=b"", user=b"git"):
    method = b"publickey-hostbound-v00@openssh.com" if host_key else b"publickey"
    out = (sk.pack_string(b"\x11" * 32) + bytes([50]) + sk.pack_string(user)
           + sk.pack_string(b"ssh-connection") + sk.pack_string(method)
           + b"\x01" + sk.pack_string(sk.SK_TYPE) + sk.pack_string(key_blob))
    if host_key:
        out += sk.pack_string(host_key)
    return out


def sign_msg(blob, payload):
    return (bytes([sk.SIGN_REQUEST]) + sk.pack_string(blob)
            + sk.pack_string(payload) + b"\0\0\0\0")


class Core(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.work)
        self.key = SoftKey(self.work)
        self.agent = sk.Agent([self.key.entry()], self.key.ask)
        self.blob = sk.public_blob(self.key.point, RP)

    def test_identities(self):
        reply = self.agent.handle(bytes([sk.REQUEST_IDENTITIES]), {})
        rd = sk.Reader(reply)
        self.assertEqual(rd.byte(), sk.IDENTITIES_ANSWER)
        self.assertEqual(rd.u32(), 1)
        self.assertEqual(rd.string(), self.blob)

    def test_sign_reply_shape(self):
        payload = userauth(self.blob, b"hostkey")
        reply = self.agent.handle(sign_msg(self.blob, payload), {})
        rd = sk.Reader(reply)
        self.assertEqual(rd.byte(), sk.SIGN_RESPONSE)
        blob = sk.Reader(rd.string())
        self.assertEqual(blob.string(), sk.WEBAUTHN_SIG)
        blob.string()  # r, s container
        blob.byte()
        blob.take(4)
        self.assertEqual(blob.string(), ORIGIN.encode())
        self.assertIn(b"webauthn.get", blob.string())
        self.assertEqual(self.key.seen[0]["user"], "git")
        self.assertTrue(
            self.key.seen[0]["host_fingerprint"].startswith("SHA256:"))

    def test_refuses_non_userauth(self):
        for payload in (b"arbitrary data to sign",
                        sk.pack_string(b"x" * 32) + bytes([51]),
                        userauth(self.blob)[:-3]):
            reply = self.agent.handle(sign_msg(self.blob, payload), {})
            self.assertEqual(reply, bytes([sk.AGENT_FAILURE]))
        self.assertEqual(self.key.seen, [])

    def test_refuses_other_key_and_mismatched_blob(self):
        other = sk.public_blob(b"\4" + b"\1" * 64, RP)
        for blob, inner in ((other, other), (self.blob, other)):
            reply = self.agent.handle(sign_msg(blob, userauth(inner)), {})
            self.assertEqual(reply, bytes([sk.AGENT_FAILURE]))
        self.assertEqual(self.key.seen, [])

    def test_truncated_der_fails_cleanly(self):
        for der in (b"\x30\x02\x02\x00", b"\x30\x03\x02\x05\x01",
                    b"\x30", b"\x30\x80"):
            with self.assertRaises(ValueError):
                sk.der_ecdsa_to_rs(der)
        agent = sk.Agent([self.key.entry()], lambda request: {
            "authenticator_data": b"\0" * 37, "client_data_json": b"{}",
            "signature": b"\x30\x02\x02\x00"})
        reply = agent.handle(sign_msg(self.blob, userauth(self.blob)), {})
        self.assertEqual(reply, bytes([sk.AGENT_FAILURE]))

    def test_accepts_sha384_session_id(self):
        payload = userauth(self.blob).replace(
            sk.pack_string(b"\x11" * 32), sk.pack_string(b"\x11" * 48), 1)
        self.assertEqual(sk.parse_userauth(payload)["user"], "git")

    def test_denied(self):
        agent = sk.Agent([self.key.entry()], lambda request: None)
        reply = agent.handle(sign_msg(self.blob, userauth(self.blob)), {})
        self.assertEqual(reply, bytes([sk.AGENT_FAILURE]))

    def test_unknown_extension_fails(self):
        msg = bytes([sk.EXTENSION]) + sk.pack_string(b"other@x")
        self.assertEqual(self.agent.handle(msg, {}),
                         bytes([sk.AGENT_FAILURE]))


class StoreAndMain(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="skm")
        self.addCleanup(shutil.rmtree, self.work)
        self.key = SoftKey(self.work)

    def enroll_doc(self, **patch):
        spki = subprocess.run(["openssl", "ec", "-in", self.key.pem,
                               "-pubout", "-outform", "DER"], check=True,
                              capture_output=True).stdout
        doc = {"credential_id": sk.b64u_encode(self.key.cred),
               "spki": sk.b64u_encode(spki), "rp_id": "box.example.test",
               "label": "yk"}
        doc.update(patch)
        return doc

    def test_store_validates_and_persists(self):
        store = sk.Store(os.path.join(self.work, "s", "keys.json"))
        entry, error = store.enroll(self.enroll_doc())
        self.assertEqual(error, "")
        self.assertEqual(store.keys()[0]["point"], self.key.point)
        self.assertEqual(oct(os.stat(store.path).st_mode & 0o777), "0o600")
        self.assertEqual(store.enroll(self.enroll_doc())[1],
                         "already enrolled")
        for patch in ({"spki": sk.b64u_encode(b"x" * 91)},
                      {"rp_id": "bad host"}, {"label": "a\"b"},
                      {"credential_id": 7}):
            doc = self.enroll_doc(credential_id=sk.b64u_encode(b"other"))
            doc.update(patch)
            self.assertIsNone(store.enroll(doc)[0])
        self.assertTrue(store.delete(entry["id"]))
        self.assertFalse(store.delete(entry["id"]))

    def test_store_limit(self):
        store = sk.Store(os.path.join(self.work, "keys.json"))
        for index in range(sk.MAX_KEYS):
            doc = self.enroll_doc(credential_id=sk.b64u_encode(
                b"c%d" % index))
            self.assertIsNotNone(store.enroll(doc)[0])
        self.assertEqual(store.enroll(self.enroll_doc(
            credential_id=sk.b64u_encode(b"more")))[1], "too many keys")

    def test_main_process_enroll_then_identities(self):
        state = os.path.join(self.work, "st")
        env = dict(os.environ, AGENT_BOX_SK_DIR=state,
                   AGENT_BOX_SK_USER=pwd.getpwuid(os.getuid()).pw_name)
        proc = subprocess.Popen(
            [sys.executable, str(REPO / "modules" / "src" / "sk-agent.py")],
            env=env)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.terminate)
        control = os.path.join(state, "control.sock")
        agent_sock = os.path.join(state, "agent.sock")
        for _ in range(100):
            if os.path.exists(control) and os.path.exists(agent_sock):
                break
            time.sleep(0.05)

        def ask(path, payload, raw=False):
            with socket.socket(socket.AF_UNIX) as conn:
                conn.connect(path)
                conn.sendall(payload)
                data = b""
                while True:
                    chunk = conn.recv(65536)
                    if not chunk or (not raw and data.endswith(b"\n")):
                        break
                    data += chunk
                    if raw and len(data) >= 4 and len(data) >= 4 + \
                            struct.unpack(">I", data[:4])[0]:
                        break
                return data
        reply = json.loads(ask(control, json.dumps(
            dict(self.enroll_doc(), op="enroll")).encode() + b"\n"))
        self.assertTrue(reply["ok"], reply)
        data = ask(agent_sock, sk.pack_string(
            bytes([sk.REQUEST_IDENTITIES])), raw=True)
        body = sk.Reader(data[4:])
        self.assertEqual(body.byte(), sk.IDENTITIES_ANSWER)
        self.assertEqual(body.u32(), 1)
        self.assertEqual(oct(os.stat(agent_sock).st_mode & 0o777), "0o600")

    def test_unreadable_store_is_never_replaced(self):
        store = sk.Store(os.path.join(self.work, "keys.json"))
        for text in ("{not json", '{"keys": null}', '{"keys": 5}', "[]"):
            with open(store.path, "w") as handle:
                handle.write(text)
            self.assertEqual(store.enroll(self.enroll_doc())[1],
                             "key store unreadable")
            self.assertFalse(store.delete("x"))
            self.assertEqual(pathlib.Path(store.path).read_text(), text)
            self.assertEqual(store.keys(), [])
            self.assertFalse(sk.control_request(
                sk.Broker(), store, {"op": "list"})["ok"])

    def test_mutation_never_drops_a_malformed_entry(self):
        store = sk.Store(os.path.join(self.work, "keys.json"))
        self.assertIsNotNone(store.enroll(self.enroll_doc())[0])
        doc = json.loads(pathlib.Path(store.path).read_text())
        doc["keys"].append({"id": 5})
        text = json.dumps(doc)
        pathlib.Path(store.path).write_text(text)
        self.assertEqual(store.enroll(self.enroll_doc(
            credential_id=sk.b64u_encode(b"other")))[1],
            "key store unreadable")
        self.assertFalse(store.delete(sk.b64u_encode(self.key.cred)))
        self.assertEqual(pathlib.Path(store.path).read_text(), text)
        # Display and the agent still see the good entry.
        self.assertEqual(len(store.keys()), 1)
        self.assertEqual(len(store.listing()), 1)

    def test_broker_list_reads_the_clock_under_the_lock(self):
        broker = sk.Broker(timeout=5)
        worker = threading.Thread(target=lambda: broker.ask({"user": "u"}))
        worker.start()
        for _ in range(200):
            if broker.list():
                break
            time.sleep(0.01)
        rid = broker.list()[0]["id"]
        # A lister blocked on the lock must judge expiry after getting it.
        results = []
        with broker.cond:
            lister = threading.Thread(
                target=lambda: results.append(broker.list()))
            lister.start()
            time.sleep(0.2)
            broker.pending[rid]["deadline"] = time.monotonic() - 1
        lister.join(5)
        self.assertEqual(results, [[]])
        broker.answer(rid, None)
        with broker.cond:
            broker.pending[rid]["deadline"] = time.monotonic() + 5
        self.assertTrue(broker.answer(rid, None))
        worker.join(5)

    def test_enroll_rejects_fake_spki_and_bad_credential_ids(self):
        store = sk.Store(os.path.join(self.work, "keys.json"))
        fake = b"\0" * 26 + b"\x04" + b"\0" * 64
        self.assertEqual(store.enroll(self.enroll_doc(
            spki=sk.b64u_encode(fake)))[1], "not a P-256 key")
        for cred in ("A", sk.b64u_encode(b"x" * 1024)):
            self.assertIsNone(store.enroll(
                self.enroll_doc(credential_id=cred))[0])
        self.assertEqual(store.raw(), [])

    def test_broker_ids_deadline_and_types(self):
        first, second = sk.Broker(), sk.Broker()
        self.assertNotEqual(first.prefix, second.prefix)
        for bad in (["x"], {"a": 1}, None, 5):
            self.assertFalse(first.answer(bad, None))
        late = sk.Broker(timeout=0.2)
        seen = []
        worker = threading.Thread(target=lambda: seen.append(
            late.ask({"user": "u"})))
        worker.start()
        polled = []
        for _ in range(100):
            polled = late.list()
            if polled:
                break
            time.sleep(0.01)
        self.assertTrue(polled, "the request never appeared")
        rid = polled[0]["id"]
        time.sleep(0.4)
        self.assertEqual(late.list(), [])
        self.assertFalse(late.answer(rid, None))
        worker.join(5)
        self.assertEqual(seen, [None])

    def spawn_activated(self, state, **extra_env):
        """Run the agent the way a systemd socket unit does."""
        os.makedirs(state, exist_ok=True)
        socks = []
        for name in ("agent", "control"):
            listener = socket.socket(socket.AF_UNIX)
            listener.bind(os.path.join(state, name + ".sock"))
            listener.listen(4)
            socks.append(os.dup(os.dup(listener.fileno()) + 0) + 0)
            self.addCleanup(listener.close)
        env = dict(os.environ, AGENT_BOX_SK_DIR=state, **extra_env)
        env.pop("AGENT_BOX_SK_USER", None)
        env["LISTEN_FDS"] = "2"
        env["LISTEN_FDNAMES"] = "agent:control"
        script = (REPO / "modules" / "src" / "sk-agent.py")

        def place():
            os.dup2(socks[0], 3)
            os.dup2(socks[1], 4)
        # $$ is the shell's pid, which exec keeps for the agent.
        proc = subprocess.Popen(
            ["/bin/sh", "-c", 'LISTEN_PID=$$ exec "$0" "$1"',
             sys.executable, str(script)],
            env=env, preexec_fn=place, close_fds=False)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc

    def test_idle_exit_without_keys_is_quick(self):
        proc = self.spawn_activated(
            os.path.join(self.work, "a"), AGENT_BOX_SK_EMPTY_IDLE_SECONDS="1",
            AGENT_BOX_SK_IDLE_SECONDS="30")
        started = time.monotonic()
        self.assertEqual(proc.wait(timeout=10), 0)
        self.assertLess(time.monotonic() - started, 6)

    def test_idle_exit_with_keys_waits_then_exits(self):
        state = os.path.join(self.work, "b")
        proc = self.spawn_activated(
            state, AGENT_BOX_SK_EMPTY_IDLE_SECONDS="1",
            AGENT_BOX_SK_IDLE_SECONDS="3")
        store = sk.Store(os.path.join(state, "keys.json"))
        self.assertIsNotNone(store.enroll(self.enroll_doc())[0])
        started = time.monotonic()
        self.assertEqual(proc.wait(timeout=15), 0)
        self.assertGreater(time.monotonic() - started, 2)

    def test_non_object_client_data_is_a_signing_failure(self):
        for client in (b"[]", b"5", b'"x"', b"null"):
            agent = sk.Agent([self.key.entry()], lambda request, c=client: {
                "authenticator_data": b"\0" * 37, "client_data_json": c,
                "signature": b"\x30\x06\x02\x01\x01\x02\x01\x01"})
            blob = sk.public_blob(self.key.point, RP)
            reply = agent.handle(sign_msg(blob, userauth(blob)), {})
            self.assertEqual(reply, bytes([sk.AGENT_FAILURE]))

    def test_undecodable_stored_key_is_skipped_not_fatal(self):
        store = sk.Store(os.path.join(self.work, "keys.json"))
        self.assertIsNotNone(store.enroll(self.enroll_doc())[0])
        doc = json.loads(pathlib.Path(store.path).read_text())
        doc["keys"].append({"id": sk.b64u_encode(b"x"), "point": "AA",
                            "rp_id": "box.example.test", "label": "bad"})
        text = json.dumps(doc)
        pathlib.Path(store.path).write_text(text)
        self.assertEqual(len(store.keys()), 1)
        self.assertEqual(len(store.listing()), 1)
        agent = sk.Agent(store.keys, lambda request: None)
        self.assertEqual(sk.Reader(agent.identities()[1:]).u32(), 1)
        self.assertEqual(store.enroll(self.enroll_doc(
            credential_id=sk.b64u_encode(b"other")))[1],
            "key store unreadable")
        self.assertEqual(pathlib.Path(store.path).read_text(), text)

    def test_exit_decision_and_accept_share_a_lock(self):
        activity = sk.Activity()
        listener = socket.socket(socket.AF_UNIX)
        path = os.path.join(self.work, "act.sock")
        listener.bind(path)
        listener.listen(4)
        listener.setblocking(False)
        self.addCleanup(listener.close)
        self.assertIsNone(activity.accept(listener))
        client = socket.socket(socket.AF_UNIX)
        client.connect(path)
        self.addCleanup(client.close)
        conn = activity.accept(listener)
        self.assertIsNotNone(conn)
        self.assertEqual(activity.open, 1)
        # An open connection prevents exit, however long it has been idle.
        # os._exit is replaced so a regression fails this test instead of
        # ending the whole test process.
        activity.last -= 1000
        with mock.patch.object(sk.os, "_exit") as leave_process:
            activity.exit_if_idle(1)
        leave_process.assert_not_called()
        # Once closed and idle for long enough, it does leave.
        activity.leave(counts=False)
        with mock.patch.object(sk.os, "_exit") as leave_process:
            activity.exit_if_idle(1)
        leave_process.assert_called_once_with(0)
        self.assertEqual(activity.open, 0)
        conn.close()

    def test_broker_list_reports_time_left(self):
        broker = sk.Broker(timeout=30)
        worker = threading.Thread(target=lambda: broker.ask({"user": "u"}))
        worker.start()
        for _ in range(200):
            if broker.list():
                break
            time.sleep(0.01)
        item = broker.list()[0]
        self.assertTrue(1 <= item["expires_in"] <= 30)
        # A controlled clock: 10 seconds into a 30-second wait leaves 20,
        # and the last fraction of a second is reported as 1, never 0 (the
        # browser reads 0 as "use the default minute").
        real = sk.time.monotonic
        start = real()
        with mock.patch.object(sk.time, "monotonic") as clock:
            deadline = broker.pending[item["id"]]["deadline"]
            clock.return_value = deadline - 20
            self.assertEqual(broker.list()[0]["expires_in"], 20)
            clock.return_value = deadline - 0.2
            self.assertEqual(broker.list()[0]["expires_in"], 1)
        self.assertGreaterEqual(real(), start)
        broker.answer(item["id"], None)
        worker.join(5)

    def test_surrogate_label_is_skipped_not_fatal(self):
        store = sk.Store(os.path.join(self.work, "keys.json"))
        self.assertIsNotNone(store.enroll(self.enroll_doc())[0])
        doc = json.loads(pathlib.Path(store.path).read_text())
        bad = dict(doc["keys"][0], id=sk.b64u_encode(b"other-cred"),
                   label="\ud800")
        doc["keys"].append(bad)
        pathlib.Path(store.path).write_text(json.dumps(doc))
        self.assertEqual(len(store.keys()), 1)
        agent = sk.Agent(store.keys, lambda request: None)
        self.assertEqual(sk.Reader(agent.identities()[1:]).u32(), 1)
        # Strict mutations refuse a store holding an entry like that.
        self.assertEqual(store.enroll(self.enroll_doc(
            credential_id=sk.b64u_encode(b"third")))[1],
            "key store unreadable")

    def test_write_failure_is_a_structured_error(self):
        store = sk.Store(os.path.join(self.work, "keys.json"))
        self.assertIsNotNone(store.enroll(self.enroll_doc())[0])
        before = pathlib.Path(store.path).read_text()
        with mock.patch.object(sk.os, "replace", side_effect=OSError("full")):
            entry, error = store.enroll(self.enroll_doc(
                credential_id=sk.b64u_encode(b"second-cred")))
            self.assertIsNone(entry)
            self.assertEqual(error, "key store not writable")
            reply = sk.control_request(
                sk.Broker(), store, {"op": "delete", "id": store.listing()[0]["id"]})
            self.assertEqual(reply, {"ok": False,
                                     "reason": "key store not writable"})
        self.assertEqual(pathlib.Path(store.path).read_text(), before)
        self.assertEqual([p for p in os.listdir(self.work)
                          if p.endswith(".tmp")], [])

    def test_read_only_polls_do_not_reset_the_idle_timer(self):
        activity = sk.Activity()
        activity.last -= 1000
        old = activity.last
        # What accept_loop's tracked_run does with a handler's return value.
        activity.open += 1
        activity.leave(counts=False)
        self.assertEqual(activity.last, old)
        activity.open += 1
        activity.leave()
        self.assertGreater(activity.last, old)
        # And the control handler reports which requests are read-only.
        for op, counts in (("pending", False), ("list", False),
                           ("enroll", True), ("answer", True)):
            a, b = socket.socketpair()
            b.sendall(json.dumps({"op": op}).encode() + b"\n")
            result = sk.control_connection(sk.Broker(), sk.Store(
                os.path.join(self.work, "k2.json")), a, None)
            b.close()
            self.assertIs(result is not False, counts, op)

    def test_peer_check(self):
        a, b = socket.socketpair(socket.AF_UNIX)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        self.assertTrue(sk.peer_allowed(a, os.getuid()))
        self.assertFalse(sk.peer_allowed(a, os.getuid() + 1))
        self.assertTrue(sk.peer_allowed(a, None))


# sshd refuses a user whose shell does not exist, as in the Nix build sandbox.
HAVE_SSHD = bool(shutil.which("sshd") and shutil.which("ssh")
                 and shutil.which("ssh-keygen")
                 and os.path.exists(pwd.getpwuid(os.getuid()).pw_shell))


@unittest.skipUnless(HAVE_SSHD, "needs ssh, sshd and a login shell")
class RealSsh(unittest.TestCase):
    def test_sshd_accepts_webauthn_signature(self):
        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work)
        key = SoftKey(work)
        agent = sk.Agent([key.entry()], key.ask)
        sock = os.path.join(work, "agent.sock")
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(sock)
        listener.listen(4)

        def accept():
            while True:
                try:
                    conn, _ = listener.accept()
                except OSError:
                    return
                threading.Thread(target=sk.serve_connection,
                                 args=(agent, conn), daemon=True).start()
        threading.Thread(target=accept, daemon=True).start()
        self.addCleanup(listener.close)

        hostkey = os.path.join(work, "host")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f",
                        hostkey], check=True)
        user = subprocess.run(["id", "-un"], capture_output=True,
                              text=True).stdout.strip()
        auth_file = os.path.join(work, "authorized_keys")
        pathlib.Path(auth_file).write_text(
            sk.authorized_keys_line(key.point, RP, "soft") + "\n")
        os.chmod(auth_file, 0o600)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        config = os.path.join(work, "sshd_config")
        pathlib.Path(config).write_text(
            "Port %d\nListenAddress 127.0.0.1\nHostKey %s\n"
            "AuthorizedKeysFile %s\nPubkeyAuthentication yes\n"
            "PasswordAuthentication no\nKbdInteractiveAuthentication no\n"
            "LogLevel DEBUG1\nUsePAM no\nStrictModes no\nPidFile %s\n"
            % (port, hostkey, auth_file, os.path.join(work, "pid")))
        sshd = subprocess.Popen([shutil.which("sshd"), "-D", "-e", "-f",
                                 config], stderr=subprocess.PIPE)
        self.addCleanup(sshd.stderr.close)
        self.addCleanup(sshd.wait)
        self.addCleanup(sshd.terminate)
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        env = dict(os.environ, SSH_AUTH_SOCK=sock)
        result = subprocess.run(
            ["ssh", "-p", str(port), "-F", "/dev/null",
             "-o", "BatchMode=yes", "-o", "IdentitiesOnly=no",
             "-o", "StrictHostKeyChecking=no",
             "-o", "UserKnownHostsFile=/dev/null",
             "%s@127.0.0.1" % user, "echo", "webauthn-ok"],
            env=env, capture_output=True, text=True, timeout=30)
        if result.stdout.strip() != "webauthn-ok":
            sshd.terminate()
            log = sshd.stderr.read().decode()
            self.fail(result.stderr[-1500:] + "\nSSHD:\n" + log[-2500:])
        self.assertTrue(key.seen)


if __name__ == "__main__":
    unittest.main()
