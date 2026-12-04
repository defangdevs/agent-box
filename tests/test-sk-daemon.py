#!/usr/bin/env python3
"""Settings-daemon routes for security keys (issue #1117).

Drives the assembled daemon over HTTP and a real agent broker and control
socket, with a software P-256 key in place of the browser's authenticator:

    python3 tests/test-sk-daemon.py
"""

import base64
import hashlib
import http.client
import http.server
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import threading
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent
DAEMON = (REPO / "tests" / "golden" / "web" / "payloads"
          / "agent-box-settings" / "bin" / "agent-box-settings")
AGENT = REPO / "modules" / "src" / "sk-agent.py"
WORK = None
daemon = None
sk = None


def load_source(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def b64u(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def setUpModule():
    global WORK, daemon, sk
    WORK = tempfile.mkdtemp(prefix="agent-box-sk-daemon-")
    saved = dict(os.environ)
    os.environ.clear()
    os.environ.update({
        "PATH": saved.get("PATH", "/usr/bin:/bin"),
        "HOME": WORK,
        "AGENT_BOX_SETTINGS_USER": "alice",
        "AGENT_BOX_SETTINGS_ENV_FILE": os.path.join(WORK, "env"),
        "AGENT_BOX_SESSIONS_FILE": os.path.join(WORK, "sessions.json"),
        "AGENT_BOX_SETTINGS_BASE": "/alice/settings",
        "AGENT_BOX_SK_KEYS": os.path.join(WORK, "sk-keys.json"),
        "AGENT_BOX_SK_CONTROL": os.path.join(WORK, "sk", "control.sock"),
    })
    try:
        daemon = load_source("agent_box_sk_daemon_under_test", DAEMON)
    finally:
        os.environ.clear()
        os.environ.update(saved)
    daemon.Handler.log_message = lambda self, fmt, *args: None
    sk = load_source("sk_agent", AGENT)


def tearDownModule():
    shutil.rmtree(WORK, ignore_errors=True)


class SkDaemonTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), daemon.Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever,
                         daemon=True).start()
        pem = os.path.join(WORK, "k.pem")
        subprocess.run(["openssl", "ecparam", "-name", "prime256v1",
                        "-genkey", "-noout", "-out", pem], check=True,
                       capture_output=True)
        cls.pem = pem
        cls.spki = subprocess.run(
            ["openssl", "ec", "-in", pem, "-pubout", "-outform", "DER"],
            check=True, capture_output=True).stdout

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        for name in ("sk-keys.json",):
            try:
                os.unlink(os.path.join(WORK, name))
            except OSError:
                pass

    def call(self, method, path, body=None, site="same-origin"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Sec-Fetch-Site": site}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn.request(method, "/alice/settings" + path, data, headers)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, raw

    def enroll(self, label="yubikey"):
        return self.call("POST", "/sk/enroll", {
            "credential_id": b64u(b"cred-id-0123456789"),
            "spki": b64u(self.spki), "rp_id": "box.example.test",
            "label": label})

    def test_enroll_list_delete_and_page(self):
        status, raw = self.enroll()
        self.assertEqual(status, 200, raw)
        line = json.loads(raw)["authorized_key"]
        self.assertTrue(line.startswith(
            "sk-ecdsa-sha2-nistp256@openssh.com AAAA"))
        # Must match what the agent advertises for the same key.
        point = self.spki[-65:]
        self.assertEqual(line, sk.authorized_keys_line(
            point, b"box.example.test", "yubikey"))
        self.assertEqual(oct(os.stat(daemon.SK_KEYS_PATH).st_mode & 0o777),
                         "0o600")
        self.assertEqual(self.enroll()[0], 400)  # duplicate
        status, raw = self.call("GET", "/sk/keys")
        self.assertEqual(len(json.loads(raw)["keys"]), 1)
        status, page = self.call("GET", "")
        self.assertIn(b'id="sk-section"', page)
        self.assertIn(b"yubikey", page)
        status, _ = self.call("POST", "/sk/delete",
                              {"id": b64u(b"cred-id-0123456789")})
        self.assertEqual(status, 200)
        self.assertEqual(self.call("GET", "/sk/keys")[0], 200)
        self.assertEqual(
            json.loads(self.call("GET", "/sk/keys")[1])["keys"], [])

    def test_enroll_rejects_bad_input(self):
        base = {"credential_id": b64u(b"abc"), "spki": b64u(self.spki),
                "rp_id": "box.example.test", "label": "ok"}
        for patch in ({"spki": b64u(b"short")}, {"rp_id": "a b"},
                      {"label": 'x"y'}, {"credential_id": "!!"},
                      {"label": 5}):
            self.assertEqual(
                self.call("POST", "/sk/enroll", dict(base, **patch))[0], 400)
        self.assertEqual(daemon.sk_load(), [])

    def test_bad_content_length_refused(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.putrequest("POST", "/alice/settings/sk/enroll")
        conn.putheader("Sec-Fetch-Site", "same-origin")
        conn.putheader("Content-Length", "-1")
        conn.endheaders()
        self.assertEqual(conn.getresponse().status, 400)
        conn.close()

    def test_cross_site_negative_length_does_not_hang(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.putrequest("POST", "/alice/settings/sk/enroll")
        conn.putheader("Sec-Fetch-Site", "cross-site")
        conn.putheader("Content-Length", "-1")
        conn.endheaders()
        self.assertEqual(conn.getresponse().status, 403)
        conn.close()

    def test_cross_site_post_refused(self):
        status, _ = self.call("POST", "/sk/enroll", {}, site="cross-site")
        self.assertEqual(status, 403)
        self.assertEqual(daemon.sk_load(), [])

    def test_pending_without_agent(self):
        try:
            os.unlink(daemon.SK_CONTROL_SOCK)  # a test above may have bound it
        except OSError:
            pass
        status, raw = self.call("GET", "/sk/pending")
        self.assertEqual(status, 200)
        reply = json.loads(raw)
        # An answer that cannot reach the agent is not a refusal.
        status, raw = self.call("POST", "/sk/answer", {"id": "r1", "deny": True})
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(raw)["reason"], "agent unavailable")
        self.assertEqual(reply["pending"], [])
        self.assertFalse(reply["agent"])

    def test_answer_flow_through_agent_control_socket(self):
        self.assertEqual(self.enroll()[0], 200)
        broker = sk.Broker(timeout=20)
        threading.Thread(target=sk.serve_control, args=(
            daemon.SK_CONTROL_SOCK, broker), daemon=True).start()
        for _ in range(100):
            if os.path.exists(daemon.SK_CONTROL_SOCK):
                break
            threading.Event().wait(0.05)
        keys = sk.load_keys(daemon.SK_KEYS_PATH)
        self.assertEqual(len(keys), 1)
        agent = sk.Agent(keys, broker.ask)
        blob = sk.public_blob(keys[0]["point"], keys[0]["application"])
        payload = (sk.pack_string(b"\x11" * 32) + bytes([50])
                   + sk.pack_string(b"git") + sk.pack_string(b"ssh-connection")
                   + sk.pack_string(b"publickey") + b"\x01"
                   + sk.pack_string(sk.SK_TYPE) + sk.pack_string(blob))
        message = (bytes([sk.SIGN_REQUEST]) + sk.pack_string(blob)
                   + sk.pack_string(payload) + b"\0\0\0\0")
        result = {}
        worker = threading.Thread(
            target=lambda: result.update(
                reply=agent.handle(message, {})))
        worker.start()
        pending = []
        for _ in range(100):
            pending = json.loads(self.call("GET", "/sk/pending")[1])["pending"]
            if pending:
                break
            threading.Event().wait(0.05)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["user"], "git")
        auth = (hashlib.sha256(b"box.example.test").digest() + b"\x01"
                + (7).to_bytes(4, "big"))
        # Browser-shaped clientDataJSON: compact, in the key order sshd
        # compares byte for byte.
        client = json.dumps({"type": "webauthn.get",
                             "challenge": pending[0]["challenge"],
                             "origin": "https://box.example.test",
                             "crossOrigin": False},
                            separators=(",", ":")).encode()
        der = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", self.pem],
            input=auth + hashlib.sha256(client).digest(), check=True,
            capture_output=True).stdout
        status, raw = self.call("POST", "/sk/answer", {
            "id": pending[0]["id"], "authenticator_data": b64u(auth),
            "client_data_json": b64u(client), "signature": b64u(der)})
        self.assertEqual((status, json.loads(raw)["ok"]), (200, True))
        worker.join(10)
        self.assertEqual(result["reply"][0], sk.SIGN_RESPONSE)
        # The signature carries clientData unchanged, and it starts with the
        # preamble OpenSSH expects for this challenge and origin.
        blob = sk.Reader(sk.Reader(result["reply"][1:]).string())
        self.assertEqual(blob.string(), sk.WEBAUTHN_SIG)
        blob.string()
        blob.byte()
        blob.take(4)
        origin = blob.string()
        sent = blob.string()
        self.assertEqual(origin, b"https://box.example.test")
        self.assertTrue(sent.startswith(
            b'{"type":"webauthn.get","challenge":"%s","origin":"%s"' % (
                pending[0]["challenge"].encode(), origin)))
        # An id that is already answered is refused.
        status, _ = self.call("POST", "/sk/answer", {
            "id": pending[0]["id"], "deny": True})
        self.assertEqual(status, 404)

    def test_deny(self):
        self.assertEqual(self.enroll()[0], 200)
        broker = sk.Broker(timeout=20)
        outcome = []
        threading.Thread(target=lambda: outcome.append(
            broker.ask({"user": "u"}))).start()
        for _ in range(100):
            if broker.list():
                break
            threading.Event().wait(0.05)
        rid = broker.list()[0]["id"]
        self.assertTrue(sk.control_request(broker, {
            "op": "answer", "id": rid, "deny": True})["ok"])
        for _ in range(100):
            if outcome:
                break
            threading.Event().wait(0.05)
        self.assertEqual(outcome, [None])


if __name__ == "__main__":
    unittest.main()
