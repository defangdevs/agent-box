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
        status, options, _ = self.call("/agent/settings/passkeys/options", {"label": label}, **call)
        if status != 200:
            return status, options
        self.assertEqual(options["rp_id"], call.get("host", HOST))
        body = {"id": b64u(device.id), "alg": -7, "label": label, "spki": b64u(device.spki),
                "clientDataJSON": b64u(client_data("webauthn.create", options["challenge"],
                                                   "https://" + call.get("host", HOST))),
                "authenticatorData": b64u(device.auth_data(rp_id=call.get("host", HOST),
                                                           flags=flags, attested=True))}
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
        _, register_options, _ = self.call("/agent/settings/passkeys/options", {"label": "x"})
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

    def age_session(self, cookie, seconds):
        path = self.module.portal_record_path("sessions", cookie)
        with open(path) as handle:
            record = json.load(handle)
        record["created"] -= seconds
        with open(path, "w") as handle:
            json.dump(record, handle)

    def test_a_fresh_passkey_session_can_add_a_passkey(self):
        # No password recovery exists, so a passkey is allowed to add the next one.
        self.assertEqual(self.enroll()[0], 200)
        _, _, cookie, _ = self.login(self.assertion())
        second = Authenticator(self.root, "second")
        status, reply = self.enroll(device=second, cookie=cookie)
        self.assertEqual(status, 200, reply)
        self.assertEqual(len(self.module.passkey_load()["credentials"]), 2)

    def test_an_old_session_cookie_cannot_add_a_passkey(self):
        self.assertEqual(self.enroll()[0], 200)
        _, _, cookie, _ = self.login(self.assertion())
        self.age_session(cookie, self.module.PASSKEY_ADD_FRESH + 5)
        self.assertEqual(self.verify(cookie), 204)          # still signed in
        second = Authenticator(self.root, "second")
        status, reply = self.enroll(device=second, cookie=cookie)
        self.assertEqual(status, 403, reply)
        self.assertEqual(len(self.module.passkey_load()["credentials"]), 1)

    def test_removing_the_authorizing_passkey_stops_a_pending_add(self):
        self.assertEqual(self.enroll()[0], 200)
        first = self.module.passkey_load()["credentials"][0]["id"]
        _, _, cookie, _ = self.login(self.assertion())
        real = self.module.portal_session_fresh
        calls = []

        def removed_after_the_door_check(value):
            # Calls: options (door), add (door), add (under the store lock).
            # The owner removes the authorizing passkey right after the add
            # request passed its door check.
            ok = real(value)
            calls.append(ok)
            if len(calls) == 2:
                self.module.passkey_remove(first)
            return ok if len(calls) < 3 else real(value)
        self.module.portal_session_fresh = removed_after_the_door_check
        try:
            status, reply = self.enroll(device=Authenticator(self.root, "second"),
                                        cookie=cookie)
        finally:
            self.module.portal_session_fresh = real
        self.assertEqual(status, 400, reply)
        self.assertEqual(self.module.passkey_load()["credentials"], [])

    def test_fresh_session_page_keeps_sign_out(self):
        self.assertEqual(self.enroll()[0], 200)
        _, _, cookie, _ = self.login(self.assertion())
        self.module._request_local.session_cookie = True
        self.module._request_local.session_value = cookie
        self.assertIn("data-passkey-signout", self.module.render_passkey_section())
        self.assertIn("data-passkey-add", self.module.render_passkey_section())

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
        self.module.passkey_bump_epoch()                   # what a password change does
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
                    "/agent//evil", "/agent/\\evil", "/agent/<script>", None,
                    "/agent/../robot/", "/agent/..", "/agent/%2E%2e/robot/"):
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
        # On an IP-only box the hint links to Maintenance -> Custom domain.
        self.assertIn('id="passkey-ip-hint"', page)
        self.assertIn('href="#custom-domain" data-domain-link', page)

    # ------------------------------------------- review follow-ups (PR 1194)

    def store(self):
        return self.module.passkey_store_path()

    def session_files(self):
        sessions = os.path.join(self.module.WEB_SESSION_DIR, "sessions")
        return [n for n in os.listdir(sessions) if not n.startswith(".")]

    def test_malformed_base64_and_deep_json_get_a_400(self):
        self.assertEqual(self.enroll()[0], 200)
        # A character set that passes the regex but cannot decode (length 1 mod 4).
        status, reply = self.enroll(device=Authenticator(self.root, "b"),
                                    mutate=lambda b, o: b.update(spki="A"))
        self.assertEqual(status, 400, reply)
        status, reply, _ = self.call("/agent/settings/passkeys/add", {"id": "A"})
        self.assertEqual(status, 400, reply)
        # Nesting deeper than the interpreter allows: a refusal, not a crash.
        deep = "[" * 50000 + "]" * 50000
        for path in ("/agent/settings/passkeys/add", "/agent/auth/passkey/login"):
            req = urllib.request.Request(self.base + path, data=deep.encode(), method="POST")
            req.add_header("Host", HOST)
            req.add_header("Sec-Fetch-Site", "same-origin")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req)
            self.assertIn(ctx.exception.code, (400, 413), path)
        status, reply = self.enroll(device=Authenticator(self.root, "c"), mutate=lambda b, o: b.update(
            clientDataJSON=b64u(b"[" * 5000 + b"]" * 5000)))
        self.assertEqual(status, 400, reply)

    def test_an_unreadable_store_is_never_overwritten_or_used_to_end_sessions(self):
        self.assertEqual(self.enroll()[0], 200)
        _, _, cookie, _ = self.login(self.assertion())
        good = open(self.store()).read()
        for broken in ("{not json", '{"credentials": 5}', '{"credentials": {"a": 1}}',
                       '{"credentials": [{"id": "x"}], "user": ""}', "[]"):
            with self.subTest(broken):
                with open(self.store(), "w") as handle:
                    handle.write(broken)
                # Enrollment is refused (503), and the file is left alone.
                status, reply, _ = self.call("/agent/settings/passkeys/options", {"label": "ok"})
                self.assertEqual(status, 503, reply)
                self.assertEqual(open(self.store()).read(), broken)
                # Access is denied, but the session record is kept...
                self.assertEqual(self.verify(cookie), 401)
                self.assertEqual(len(self.session_files()), 1)
                # ...so it works again once the store is readable.
                with open(self.store(), "w") as handle:
                    handle.write(good)
                self.assertEqual(self.verify(cookie), 204)
        # A mix of valid and malformed entries is not filtered and rewritten.
        doc = json.loads(good)
        doc["credentials"].append({"id": 7})
        with open(self.store(), "w") as handle:
            json.dump(doc, handle)
        mixed = open(self.store()).read()
        self.assertEqual(self.call("/agent/settings/passkeys/options", {"label": "ok"})[0], 503)
        self.assertEqual(open(self.store()).read(), mixed)

    def test_a_storage_fault_during_sign_in_is_503_not_a_refusal(self):
        self.assertEqual(self.enroll()[0], 200)
        original = self.module.passkey_session_new

        def broken(*args):
            raise OSError("disk full")
        self.module.passkey_session_new = broken
        status, reply, cookie, _ = self.login(self.assertion())
        self.assertEqual(status, 503, reply)
        self.assertIsNone(cookie)
        self.module.passkey_session_new = original
        self.assertEqual(self.login(self.assertion())[0], 200)

    def test_sign_in_loses_a_race_with_removal(self):
        self.assertEqual(self.enroll()[0], 200)
        cred = self.module.passkey_load()["credentials"][0]["id"]
        real = self.module.passkey_signature_ok

        def verify_then_remove(*args):
            ok = real(*args)
            self.module.passkey_remove(cred)       # lands between verify and session
            return ok
        self.module.passkey_signature_ok = verify_then_remove
        status, reply, cookie, _ = self.login(self.assertion())
        self.assertEqual(status, 401, reply)       # not {"ok": true}
        self.assertIsNone(cookie)
        self.assertEqual(self.session_files(), [])

    def test_a_sign_in_verified_before_a_password_change_is_refused(self):
        self.assertEqual(self.enroll()[0], 200)
        real = self.module.passkey_signature_ok

        def verify_then_rotate(*args):
            ok = real(*args)
            self.module.passkey_bump_epoch()       # the password handler, mid sign-in
            self.module.passkey_revoke_sessions(None)
            return ok
        self.module.passkey_signature_ok = verify_then_rotate
        status, reply, cookie, _ = self.login(self.assertion())
        self.assertEqual(status, 401, reply)       # verified in the OLD state
        self.assertIsNone(cookie)
        self.module.passkey_signature_ok = real
        status, _, cookie, _ = self.login(self.assertion())   # a fresh sign-in works
        self.assertEqual((status, self.verify(cookie)), (200, 204))
        # A session minted in the old epoch is dead whatever the scan saw.
        path = self.module.portal_record_path("sessions", cookie)
        record = json.load(open(path))
        record["epoch"] -= 1
        json.dump(record, open(path, "w"))
        self.assertEqual(self.verify(cookie), 401)

    def test_password_change_revokes_even_unreadable_session_records(self):
        self.assertEqual(self.enroll()[0], 200)
        _, _, cookie, _ = self.login(self.assertion())
        path = self.module.portal_record_path("sessions", cookie)
        good = open(path).read()
        open(path, "w").write("")                  # unreadable during rotation
        self.module.passkey_bump_epoch()
        self.module.passkey_revoke_sessions(None)
        open(path, "w").write(good)                # readable again afterwards
        self.assertEqual(self.verify(cookie), 401)

    def test_epoch_bump_creates_nothing_on_a_box_without_passkeys(self):
        self.module.passkey_bump_epoch()
        self.assertFalse(os.path.exists(self.store()))

    def test_password_change_outcomes(self):
        self.assertEqual(self.enroll()[0], 200)
        self.module.PASSWORD_CMD = "x"
        form = ("previous_password=old-password-123456&new_password=new-password-1234567"
                "&confirm_password=new-password-1234567")
        for code, live in ((5, 204), (6, 401), (0, 401)):
            with self.subTest(code):
                self.module.change_password = lambda *a, code=code: code
                _, _, cookie, _ = self.login(self.assertion())
                req = urllib.request.Request(self.base + "/agent/settings/password",
                                             data=form.encode(), method="POST")
                req.add_header("Host", HOST)
                req.add_header("Sec-Fetch-Site", "same-origin")
                try:
                    urllib.request.urlopen(req)
                except urllib.error.HTTPError:
                    pass
                # 5: the helper replaced nothing, so nobody is signed out.
                self.assertEqual(self.verify(cookie), live)

    def test_a_registration_challenge_does_not_survive_a_transfer(self):
        status, options, _ = self.call("/agent/settings/passkeys/options", {"label": "x"})
        self.assertEqual(status, 200)
        self.assertEqual(self.enroll()[0], 200)    # a first passkey exists
        status, options, _ = self.call("/agent/settings/passkeys/options", {"label": "x"})
        self.module.passkey_remove_all()           # the box changes hands
        second = Authenticator(self.root, "late")
        body = {"id": b64u(second.id), "alg": -7, "label": "late", "spki": b64u(second.spki),
                "clientDataJSON": b64u(client_data("webauthn.create", options["challenge"])),
                "authenticatorData": b64u(second.auth_data(attested=True))}
        self.assertEqual(self.call("/agent/settings/passkeys/add", body)[0], 400)
        self.assertEqual(self.module.passkey_load()["credentials"], [])

    def test_the_challenge_deadline_is_checked_when_it_is_spent(self):
        raw = base64.urlsafe_b64decode(self.module.passkey_challenge_new("login") + "==")
        self.assertTrue(self.module.passkey_challenge_spend(raw))
        self.assertFalse(self.module.passkey_challenge_spend(raw))      # single use
        spent = os.path.join(self.module.WEB_SESSION_DIR, "passkey-spent")
        for name in os.listdir(spent):
            self.assertIn("expires", json.load(open(os.path.join(spent, name))))
        old = bytes(16) + (1).to_bytes(8, "big") + bytes(16)           # expired in 1970
        self.assertFalse(self.module.passkey_challenge_spend(old))

    def test_a_failed_first_key_write_does_not_wedge_enrollment(self):
        key = os.path.join(self.module.portal_dir("passkey"), "challenge.key")
        open(key, "wb").close()                    # what a failed write used to leave
        self.assertEqual(len(self.module.passkey_hmac_key()), 32)
        self.assertEqual(self.enroll()[0], 200)

    def test_prune_leaves_young_unreadable_records(self):
        marker = os.path.join(self.module.portal_dir("passkey-spent"), "young")
        open(marker, "w").close()
        self.module.portal_prune()
        self.assertTrue(os.path.exists(marker))    # a writer may still be filling it
        old = os.stat(marker).st_mtime - 3600
        os.utime(marker, (old, old))
        self.module.portal_prune()
        self.assertFalse(os.path.exists(marker))

    def test_removal_can_be_retried_through_cleanup(self):
        self.assertEqual(self.enroll()[0], 200)
        _, _, cookie, _ = self.login(self.assertion())
        cred = self.module.passkey_load()["credentials"][0]["id"]
        real = os.unlink

        def flaky(path, *args, **kwargs):
            if os.path.basename(os.path.dirname(path)) == "sessions" and not self.flaky_done:
                self.flaky_done = True
                raise PermissionError("nope")
            return real(path, *args, **kwargs)
        self.flaky_done = False
        os.unlink = flaky
        try:
            status, reply, _ = self.call("/agent/settings/passkeys/remove", {"id": cred})
        finally:
            os.unlink = real
        self.assertEqual(status, 503, reply)
        self.assertTrue(reply["removed"])           # the page can refresh the list
        self.assertEqual(self.module.passkey_load()["credentials"], [])
        self.assertEqual(len(self.session_files()), 1)              # still on disk
        # The retry sweeps the leftover record instead of answering 404.
        status, reply, _ = self.call("/agent/settings/passkeys/remove", {"id": cred})
        self.assertEqual((status, reply), (200, {"ok": True}))
        self.assertEqual(self.session_files(), [])
        self.assertEqual(self.verify(cookie), 401)  # no passkey, no session
        self.assertEqual(self.call("/agent/settings/passkeys/remove", {"id": cred})[0], 404)

    def test_label_and_capacity_are_refused_before_the_device_makes_a_credential(self):
        status, reply, _ = self.call("/agent/settings/passkeys/options", {"label": "x" * 65})
        self.assertEqual(status, 400, reply)
        status, reply, _ = self.call("/agent/settings/passkeys/options", {"label": "ok"})
        self.assertEqual(status, 200, reply)
        self.module.PASSKEY_MAX = 1
        self.assertEqual(self.enroll()[0], 200)
        status, reply, _ = self.call("/agent/settings/passkeys/options", {"label": "ok"})
        self.assertEqual(status, 400, reply)

    def test_the_sign_in_link_waits_for_a_passkey(self):
        page = self.call("/agent/settings/")[1]
        self.assertIn('id="passkey-section"', page)
        self.assertNotIn('href="/agent/auth/passkey/"', page)
        self.assertIn("DNS name", page)
        self.assertEqual(self.enroll()[0], 200)
        self.assertIn('href="/agent/auth/passkey/"', self.call("/agent/settings/")[1])

    def test_a_passkey_works_on_the_name_it_was_added_on(self):
        # A box answers to several names (its own and a custom domain, #1235).
        # Each credential is bound to the host it was enrolled on.
        custom = "indigo.example.org"
        status, reply = self.enroll(host=custom)
        self.assertEqual(status, 200, reply)
        self.assertEqual(self.module.passkey_load()["credentials"][0]["rp_id"], custom)
        origin = "https://" + custom
        status, _, cookie, _ = self.login(self.assertion(origin=origin, rp_id=custom))
        self.assertEqual((status, self.verify(cookie)), (200, 204))
        self.assertEqual(self.login(self.assertion())[0], 401)         # the other name

    def test_the_sign_in_page_moves_to_the_name_the_passkey_belongs_to(self):
        import http.client
        custom = "indigo.example.org"
        self.assertEqual(self.enroll(host=custom)[0], 200)
        host, port = self.base.rsplit("//", 1)[1].split(":")

        def get(name, path, headers=None):
            conn = http.client.HTTPConnection(host, int(port), timeout=5)
            conn.putrequest("GET", path, skip_host=True)
            conn.putheader("Host", name)
            for key, value in (headers or {}).items():
                conn.putheader(key, value)
            conn.endheaders()
            reply = conn.getresponse()
            reply.read()
            conn.close()
            return reply
        moved = get(HOST, "/agent/auth/passkey/?next=/agent/terminal/x")
        self.assertEqual(moved.status, 302)
        self.assertEqual(
            moved.getheader("Location"),
            "https://%s/agent/auth/passkey/?next=/agent/terminal/x" % custom)
        self.assertEqual(get(custom, "/agent/auth/passkey/").status, 200)
        # The refusal pages' availability probe is answered in place.
        probe = get(HOST, "/agent/auth/passkey/?probe=1")
        self.assertEqual(probe.status, 200)
        # ...and only a passkey enrolled on the asking name allows the
        # automatic redirect; the other name gets the link, not the jump.
        self.assertIsNone(probe.getheader("X-Passkey-Local"))
        self.assertEqual(get(custom, "/agent/auth/passkey/?probe=1")
                         .getheader("X-Passkey-Local"), "1")
        # A name that only redirects to the primary is never a target.
        self.module.WEB_ALIASES.append(custom)
        self.assertEqual(get(HOST, "/agent/auth/passkey/").status, 200)
        self.module.WEB_ALIASES.remove(custom)
        # The settings page links the name the passkey works on.
        page = self.call("/agent/settings/")[1]
        self.assertIn('href="https://%s/agent/auth/passkey/"' % custom, page)

    def test_a_refused_session_challenges_only_clients_that_are_not_browsers(self):
        import http.client
        host, port = self.base.rsplit("//", 1)[1].split(":")

        def refused(headers):
            conn = http.client.HTTPConnection(host, int(port), timeout=5)
            conn.putrequest("GET", "/agent/auth/verify", skip_host=True)
            conn.putheader("Host", HOST)
            conn.putheader("Cookie", "__Host-agent_box_session_agent=expired0000")
            for key, value in headers.items():
                conn.putheader(key, value)
            conn.endheaders()
            reply = conn.getresponse()
            reply.read()
            conn.close()
            return reply
        plain = refused({})
        self.assertEqual(plain.status, 401)
        self.assertIn("Basic", plain.getheader("WWW-Authenticate"))
        for mode in ("navigate", "cors", "websocket"):
            reply = refused({"Sec-Fetch-Mode": mode})
            self.assertEqual(reply.status, 401)
            self.assertIsNone(reply.getheader("WWW-Authenticate"))
            self.assertIn("Max-Age=0", reply.getheader("Set-Cookie"))

    def test_a_large_declared_body_is_not_buffered_while_passkeys_are_off(self):
        import http.client
        host, port = self.base.rsplit("//", 1)[1].split(":")
        conn = http.client.HTTPConnection(host, int(port), timeout=5)
        conn.putrequest("POST", "/agent/auth/passkey/login", skip_host=True)
        conn.putheader("Host", HOST)
        conn.putheader("Sec-Fetch-Site", "same-origin")
        conn.putheader("Content-Length", str(10 ** 9))
        conn.endheaders()
        self.assertEqual(conn.getresponse().status, 404)               # no body was awaited
        conn.close()


    def test_a_lock_that_cannot_open_is_a_defined_error(self):
        self.assertEqual(self.enroll()[0], 200)
        real_open = open

        def no_lock(path, *args, **kwargs):
            if str(path).endswith(".lock"):
                raise PermissionError("no lock for you")
            return real_open(path, *args, **kwargs)
        self.module.open = no_lock
        try:
            status, reply, _ = self.call("/agent/settings/passkeys/options", {"label": "ok"})
            self.assertEqual(status, 503, reply)
            self.assertEqual(self.login(self.assertion())[0], 503)
            with self.assertRaises(self.module.PasskeyUnavailable):
                self.module.passkey_remove_all()
            # The password route has replaced the password by now: it must
            # still answer, not exit without a response.
            self.module.PASSWORD_CMD = "x"
            self.module.change_password = lambda *a: 0
            req = urllib.request.Request(
                self.base + "/agent/settings/password", method="POST", data=(
                    "previous_password=old-password-123456&new_password=new-password-1234567"
                    "&confirm_password=new-password-1234567").encode())
            req.add_header("Host", HOST)
            req.add_header("Sec-Fetch-Site", "same-origin")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req)
            self.assertEqual(ctx.exception.code, 500)
        finally:
            del self.module.open

    def test_options_asked_for_during_a_transfer_belong_to_the_new_owner(self):
        self.assertEqual(self.enroll()[0], 200)
        _, before, _ = self.call("/agent/settings/passkeys/options", {"label": "x"})
        result = {}
        with self.module.passkey_lock():                # the transfer holds this
            thread = threading.Thread(target=lambda: result.update(
                zip(("status", "options"), self.call(
                    "/agent/settings/passkeys/options", {"label": "x"})[:2])))
            thread.start()
            thread.join(0.5)
            self.assertTrue(thread.is_alive())          # it waits, it is not issued
            self.module.passkey_bump_epoch_locked(clear=True)
        thread.join(5)
        self.assertEqual(result["status"], 200)
        second = Authenticator(self.root, "new-owner")
        body = lambda options: {   # noqa: E731
            "id": b64u(second.id), "alg": -7, "label": "n", "spki": b64u(second.spki),
            "clientDataJSON": b64u(client_data("webauthn.create", options["challenge"])),
            "authenticatorData": b64u(second.auth_data(attested=True))}
        # Issued before the transfer: refused. Issued after it: fine.
        self.assertEqual(self.call("/agent/settings/passkeys/add", body(before))[0], 400)
        self.assertEqual(self.call("/agent/settings/passkeys/add", body(result["options"]))[0], 200)

    def test_a_transfer_is_not_complete_without_its_replay_marker(self):
        real = self.module.portal_spend_jti
        self.module.portal_spend_jti = lambda *a: False       # the write failed
        self.assertFalse(self.module.portal_transfer_marked("req-1", int(__import__("time").time()) + 60))
        self.module.portal_spend_jti = real
        self.assertTrue(self.module.portal_transfer_marked("req-1", int(__import__("time").time()) + 60))
        # Already present: an idempotent retry still succeeds.
        self.module.portal_spend_jti = lambda *a: False
        self.assertTrue(self.module.portal_transfer_marked("req-1", 0))


class PasswordHelperTest(unittest.TestCase):
    """password-helper.py exit codes, with its two crypto imports stubbed."""

    def run_helper(self, env_file_exists):
        import types
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = tmp.name
        for name, text in (("hash", "$2b$old\n"), ("cookie", "c\n")):
            with open(os.path.join(d, name), "w") as handle:
                handle.write(text)
        env = os.path.join(d, "env")
        if env_file_exists:
            with open(env, "w") as handle:
                handle.write("X=1\n")
        caddy = os.path.join(d, "caddy")
        with open(caddy, "w") as handle:
            handle.write("#!/bin/sh\necho '$argon2id$stub'\n")
        os.chmod(caddy, 0o755)
        stubs = {"argon2": types.ModuleType("argon2"), "bcrypt": types.ModuleType("bcrypt")}
        stubs["bcrypt"].checkpw = lambda *a: True
        saved = {k: sys.modules.get(k) for k in stubs}
        sys.modules.update(stubs)
        self.addCleanup(lambda: [sys.modules.pop(k) if v is None else sys.modules.__setitem__(k, v)
                                 for k, v in saved.items()])
        # The rendered helper (the check's sources hold the golden tree, not
        # modules/src); the constants appended below override its own.
        source = (REPO / "tests" / "golden" / "web" / "payloads" / "agent-box-password-agent"
                  / "bin" / "agent-box-password-agent").read_text()
        source += ("\nHASH_FILE = %r\nCOOKIE_FILE = %r\nENV_SUFFIX = 'AGENT'\nCADDY = %r\n"
                   "AUTH_ENV_FILE = %r\nAUTH_ENV_LOCK = %r\nSYSTEMCTL = '/bin/false'\n"
                   % (os.path.join(d, "hash"), os.path.join(d, "cookie"), caddy, env,
                      os.path.join(d, "lock")))
        scope = {"__name__": "helper"}
        exec(compile(source, "password-helper.py", "exec"), scope)
        saved_stdin = sys.stdin
        import io
        sys.stdin = io.StringIO(json.dumps({"previous": "old-password-123456",
                                            "new": "new-password-1234567"}))
        try:
            scope["main"]()
        except SystemExit as exc:
            return exc.code
        finally:
            sys.stdin = saved_stdin
        return 0

    def test_exit_codes_say_whether_the_password_was_replaced(self):
        # The reload (systemctl = /bin/false) fails AFTER the save: 6.
        self.assertEqual(self.run_helper(env_file_exists=True), 6)
        # The environment file cannot be read, also AFTER the hash is saved
        # (it used to escape as exit 5, so passkey sessions were kept): 6.
        self.assertEqual(self.run_helper(env_file_exists=False), 6)


if __name__ == "__main__":
    unittest.main()
