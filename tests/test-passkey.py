#!/usr/bin/env python3
"""Passkey sign-in (issue #999) against the real settings daemon payload.

Every WebAuthn response here is built by hand and signed with a real P-256
key through openssl, so each refusal test changes exactly one thing about an
otherwise valid ceremony: the origin, the RP ID hash, a flag, the challenge,
the signature, the sign count, the user handle, or the credential itself.

Runs the daemon as the module renders it (the golden web payload), so run
`nix run .#update-golden` after changing modules/src/settings-daemon.py."""

import base64
import hashlib
import http.server
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

REPO = pathlib.Path(__file__).resolve().parent.parent
DAEMON = (REPO / "tests" / "golden" / "web" / "payloads"
          / "agent-box-settings" / "bin" / "agent-box-settings")
HOST = "box.example.com"
ORIGIN = "https://" + HOST


def b64u(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64u(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def daemon_with(**env):
    saved = dict(os.environ)
    os.environ.clear()
    os.environ["PATH"] = saved.get("PATH", "/usr/bin:/bin")
    os.environ["AGENT_BOX_SETTINGS_USER"] = "agent"
    os.environ.update(env)
    try:
        loader = importlib.machinery.SourceFileLoader(
            "agent_box_settings_passkey_test_%d" % id(env), str(DAEMON))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        return module
    finally:
        os.environ.clear()
        os.environ.update(saved)


class Authenticator:
    """A software passkey: one P-256 key, a credential id, a sign count."""

    def __init__(self, work, name, counter=True):
        self.key = os.path.join(work, name + ".pem")
        subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey",
                        "-noout", "-out", self.key], check=True, capture_output=True)
        self.spki = subprocess.run(["openssl", "pkey", "-in", self.key, "-pubout",
                                    "-outform", "DER"], check=True, capture_output=True).stdout
        self.id = os.urandom(16)
        self.count = 0
        self.counter = counter
        self.work = work

    def auth_data(self, rp_id=HOST, flags=0x05, attested=False):
        if self.counter:
            self.count += 1
        data = hashlib.sha256(rp_id.encode()).digest() + bytes([flags | (0x40 if attested else 0)])
        data += (self.count if self.counter else 0).to_bytes(4, "big")
        if attested:
            data += bytes(16) + len(self.id).to_bytes(2, "big") + self.id + b"\xa5\x01\x02"
        return data

    def sign(self, message):
        path = os.path.join(self.work, "msg")
        with open(path, "wb") as handle:
            handle.write(message)
        return subprocess.run(["openssl", "dgst", "-sha256", "-sign", self.key, path],
                              check=True, capture_output=True).stdout


def client_data(kind, challenge, origin=ORIGIN, **extra):
    return json.dumps(dict({"type": kind, "challenge": challenge, "origin": origin}, **extra)).encode()


class PasskeyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.module, self.base = self.start("agent")
        self.device = Authenticator(self.root, "device")

    def start(self, user):
        conf = os.path.join(self.root, user, "agent-box")
        os.makedirs(conf)
        env_file = os.path.join(conf, "env")
        open(env_file, "w").close()
        module = daemon_with(
            AGENT_BOX_SETTINGS_USER=user,
            AGENT_BOX_SETTINGS_ENV_FILE=env_file,
            AGENT_BOX_SESSIONS_FILE=os.path.join(conf, "sessions.json"),
            AGENT_BOX_SETTINGS_BASE="/%s/settings" % user,
            HOME=os.path.join(self.root, user))
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), module.Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return module, "http://127.0.0.1:%d" % server.server_address[1]

    def call(self, path, body=None, cookie=None, host=HOST, base=None, site="same-origin"):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request((base or self.base) + path, data=data,
                                     method="POST" if data is not None else "GET")
        req.add_header("Host", host)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if site:
            req.add_header("Sec-Fetch-Site", site)
        if cookie:
            req.add_header("Cookie", "__Host-agent_box_session_agent=" + cookie)
        try:
            response = urllib.request.urlopen(req)
            status, raw, headers = response.status, response.read(), response.headers
        except urllib.error.HTTPError as exc:
            status, raw, headers = exc.code, exc.read(), exc.headers
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = raw.decode(errors="replace")
        return status, payload, headers

    # ------------------------------------------------------------ helpers

    def enroll(self, device=None, label="phone", flags=0x05, mutate=None, **call):
        device = device or self.device
        status, options, _ = self.call("/agent/settings/passkeys/options", {}, **call)
        if status != 200:
            return status, options
        self.assertEqual(options["rp_id"], call.get("host", HOST))
        body = {"id": b64u(device.id), "alg": -7, "label": label, "spki": b64u(device.spki),
                "clientDataJSON": b64u(client_data("webauthn.create", options["challenge"])),
                "authenticatorData": b64u(device.auth_data(flags=flags, attested=True))}
        if mutate:
            mutate(body, options)
        status, reply, _ = self.call("/agent/settings/passkeys/add", body, **call)
        return status, reply

    def assertion(self, device=None, origin=ORIGIN, rp_id=HOST, flags=0x05, kind="webauthn.get",
                  challenge=None, handle=True, sign=True):
        device = device or self.device
        if challenge is None:
            status, options, _ = self.call("/agent/auth/passkey/options", {})
            self.assertEqual(status, 200, options)
            challenge = options["challenge"]
        client = client_data(kind, challenge, origin)
        auth = device.auth_data(rp_id=rp_id, flags=flags)
        signature = device.sign(auth + hashlib.sha256(client).digest()) if sign else b"\x30\x06" + bytes(6)
        user = self.module.passkey_load()["user"]
        return {"id": b64u(device.id), "clientDataJSON": b64u(client),
                "authenticatorData": b64u(auth), "signature": b64u(signature),
                "userHandle": user if handle is True else handle}

    def login(self, body):
        status, reply, headers = self.call("/agent/auth/passkey/login", body)
        cookie = None
        for value in headers.get_all("Set-Cookie") or []:
            if value.startswith("__Host-agent_box_session_agent="):
                cookie = value.split(";")[0].split("=", 1)[1]
        return status, reply, cookie, headers

    def verify(self, cookie):
        return self.call("/agent/auth/verify", cookie=cookie)[0]

    # ------------------------------------------------------------ tests

    def test_nothing_is_exposed_until_a_passkey_exists(self):
        self.assertEqual(self.call("/agent/auth/passkey/")[0], 404)
        self.assertEqual(self.call("/agent/auth/passkey/options", {})[0], 404)
        self.assertEqual(self.call("/agent/auth/passkey/login", {})[0], 404)
        # Asking for sign-in options writes nothing for a stranger.
        self.assertFalse(os.path.exists(os.path.join(self.module.WEB_SESSION_DIR, "passkey")))

    def test_enroll_then_sign_in_without_a_username(self):
        status, reply = self.enroll()
        self.assertEqual((status, reply.get("ok")), (200, True), reply)
        page = self.call("/agent/auth/passkey/")
        self.assertEqual(page[0], 200)
        self.assertIn("Continue with passkey", page[1])
        csp = page[2]["Content-Security-Policy"]
        self.assertIn("default-src 'none'", csp)
        status, reply, cookie, headers = self.login(self.assertion())
        self.assertEqual((status, reply), (200, {"ok": True}))
        set_cookie = headers["Set-Cookie"]
        for attr in ("Path=/", "HttpOnly", "Secure", "SameSite=Lax"):
            self.assertIn(attr, set_cookie)
        self.assertNotIn("Domain", set_cookie)
        self.assertEqual(self.verify(cookie), 204)
        stored = self.module.passkey_load()["credentials"][0]
        self.assertEqual((stored["rp_id"], stored["sign_count"]), (HOST, 2))
        self.assertTrue(stored["last_used"])

    def test_every_tampered_assertion_is_refused(self):
        self.assertEqual(self.enroll()[0], 200)
        other = Authenticator(self.root, "stranger")
        _, register_options, _ = self.call("/agent/settings/passkeys/options", {})
        cases = {
            "wrong origin": self.assertion(origin="https://evil.example.com"),
            "wrong rp id": self.assertion(rp_id="evil.example.com"),
            "no user verification": self.assertion(flags=0x01),
            "no user presence": self.assertion(flags=0x04),
            "create instead of get": self.assertion(kind="webauthn.create"),
            "register challenge": self.assertion(challenge=register_options["challenge"]),
            "forged challenge": self.assertion(challenge=b64u(os.urandom(40))),
            "bad signature": self.assertion(sign=False),
            "unknown credential": self.assertion(device=other),
            "another account's user handle": self.assertion(handle=b64u(os.urandom(16))),
        }
        for name, body in cases.items():
            with self.subTest(name):
                status, reply, cookie, _ = self.login(body)
                self.assertEqual(status, 401, reply)
                self.assertIsNone(cookie)
                # One answer for every failure: nothing to tune against.
                self.assertEqual(reply["reason"], "that passkey did not sign in")

    def test_a_replayed_assertion_is_refused(self):
        device = Authenticator(self.root, "synced", counter=False)   # sign count always 0
        self.assertEqual(self.enroll(device=device)[0], 200)
        body = self.assertion(device=device)
        self.assertEqual(self.login(body)[0], 200)
        self.assertEqual(self.login(body)[0], 401)

    def test_an_expired_challenge_is_refused(self):
        self.assertEqual(self.enroll()[0], 200)
        self.module.PASSKEY_CHALLENGE_TTL = -5
        self.assertEqual(self.login(self.assertion())[0], 401)

    def test_a_sign_count_that_goes_backwards_is_refused(self):
        self.assertEqual(self.enroll()[0], 200)
        self.assertEqual(self.login(self.assertion())[0], 200)
        self.device.count = 0      # a clone that started from an older state
        self.assertEqual(self.login(self.assertion())[0], 401)

    def test_enrollment_refusals(self):
        self.assertEqual(self.enroll(host="203.0.113.7")[0], 400)
        self.assertEqual(self.enroll(flags=0x01)[0], 400)                     # no UV
        self.assertEqual(self.enroll(label="")[0], 400)
        self.assertEqual(self.enroll(mutate=lambda b, o: b.update(alg=-257))[0], 400)
        self.assertEqual(self.enroll(mutate=lambda b, o: b.update(id=b64u(os.urandom(16))))[0], 400)
        self.assertEqual(self.enroll(mutate=lambda b, o: b.update(
            clientDataJSON=b64u(client_data("webauthn.create", o["challenge"], "https://evil.example.com"))))[0], 400)
        self.assertEqual(self.module.passkey_load()["credentials"], [])
        self.assertEqual(self.enroll()[0], 200)
        self.assertEqual(self.enroll()[0], 400)                                # duplicate
        # Cross-site is refused before anything else.
        self.assertEqual(self.call("/agent/settings/passkeys/options", {}, site="cross-site")[0], 403)
        self.assertEqual(self.call("/agent/auth/passkey/options", {}, site="cross-site")[0], 403)

    def test_a_session_cookie_cannot_add_a_passkey(self):
        self.assertEqual(self.enroll()[0], 200)
        _, _, cookie, _ = self.login(self.assertion())
        second = Authenticator(self.root, "second")
        status, reply = self.enroll(device=second, cookie=cookie)
        self.assertEqual(status, 403, reply)
        self.assertEqual(len(self.module.passkey_load()["credentials"]), 1)

    def test_removing_a_passkey_ends_its_sessions(self):
        self.assertEqual(self.enroll()[0], 200)
        _, _, cookie, _ = self.login(self.assertion())
        self.assertEqual(self.verify(cookie), 204)
        cred = self.module.passkey_load()["credentials"][0]["id"]
        status, reply, _ = self.call("/agent/settings/passkeys/remove", {"id": cred})
        self.assertEqual((status, reply), (200, {"ok": True}))
        self.assertEqual(self.verify(cookie), 401)
        self.assertEqual(self.call("/agent/auth/passkey/")[0], 404)

    def test_sign_out_ends_only_this_session(self):
        self.assertEqual(self.enroll()[0], 200)
        _, _, one, _ = self.login(self.assertion())
        _, _, two, _ = self.login(self.assertion())
        status, reply, headers = self.call("/agent/settings/passkeys/signout", {}, cookie=one)
        self.assertEqual(status, 200)
        self.assertIn("Max-Age=0", headers["Set-Cookie"])
        self.assertEqual((self.verify(one), self.verify(two)), (401, 204))

    def test_password_change_and_portal_transfer_revoke(self):
        self.assertEqual(self.enroll()[0], 200)
        _, _, cookie, _ = self.login(self.assertion())
        self.module.passkey_revoke_sessions(None)          # what a password change does
        self.assertEqual(self.verify(cookie), 401)
        self.assertEqual(len(self.module.passkey_load()["credentials"]), 1)
        _, _, cookie, _ = self.login(self.assertion())
        self.module.passkey_remove_all()                    # what a portal transfer does
        self.assertEqual(self.verify(cookie), 401)
        self.assertEqual(self.module.passkey_load()["credentials"], [])

    def test_a_passkey_cannot_sign_in_to_another_user(self):
        self.assertEqual(self.enroll()[0], 200)
        robot, robot_base = self.start("robot")
        # robot has no passkeys: its sign-in routes do not exist at all.
        self.assertEqual(self.call("/robot/auth/passkey/options", {}, base=robot_base)[0], 404)
        # Even with one of its own, agent's passkey is unknown there.
        other = Authenticator(self.root, "robot-device")
        robot.passkey_save({"user": "x", "credentials": [{
            "id": b64u(other.id), "spki": b64u(other.spki), "rp_id": HOST, "label": "r",
            "created": 1, "last_used": 0, "sign_count": 0}]})
        _, options, _ = self.call("/robot/auth/passkey/options", {}, base=robot_base)
        body = self.assertion(challenge=options["challenge"])
        status, _, _ = self.call("/robot/auth/passkey/login", body, base=robot_base)
        self.assertEqual(status, 401)

    def test_next_stays_inside_this_users_tree(self):
        n = self.module.passkey_next
        self.assertEqual(n("/agent/settings/chat/"), "/agent/settings/chat/")
        for bad in ("https://evil.example.com/", "//evil.example.com/agent/", "/robot/",
                    "/agent//evil", "/agent/\\evil", "/agent/<script>", None):
            self.assertEqual(n(bad), "/agent/")

    def test_no_state_dir_means_no_passkeys_and_no_stray_files(self):
        # WEB_SESSION_DIR is derived from the env file; without one there is
        # nowhere to keep passkeys, and nothing may land in the daemon's cwd.
        cwd = os.path.join(self.root, "cwd")
        os.makedirs(cwd)
        old = os.getcwd()
        os.chdir(cwd)
        self.addCleanup(os.chdir, old)
        self.module.WEB_SESSION_DIR = ""
        for action in ("options", "add", "remove", "signout"):
            status, reply, _ = self.call("/agent/settings/passkeys/" + action, {})
            self.assertEqual(status, 503, (action, reply))
        for path, body in (("/agent/auth/passkey/", None), ("/agent/auth/passkey/options", {}),
                           ("/agent/auth/passkey/login", {})):
            self.assertEqual(self.call(path, body)[0], 404, path)
        page = self.call("/agent/settings/")[1]
        self.assertNotIn('id="passkey-section"', page)
        self.assertEqual(os.listdir(cwd), [])

    def test_settings_page_lists_passkeys(self):
        self.assertEqual(self.enroll(label="my phone")[0], 200)
        status, page, _ = self.call("/agent/settings/")
        self.assertEqual(status, 200)
        self.assertIn('id="passkey-section"', page)
        self.assertIn("my phone", page)
        self.assertIn("data-passkey-add", page)
        self.assertIn("/agent/auth/passkey/", page)


if __name__ == "__main__":
    unittest.main()
