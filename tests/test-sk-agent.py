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
import subprocess
import tempfile
import threading
import time
import unittest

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
