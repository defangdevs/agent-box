#!/usr/bin/env python3
"""The settings daemon's web chat app and API (<base>/chat/).

What these tests pin, against the GOLDEN PAYLOAD (the daemon as it ships):

* the app page, manifest, service worker and icons are served under the
  settings base, so they sit behind the same Caddy auth as the settings page;
* the page carries a nonce CSP and asks for the manifest with credentials;
* send is JSON-only, CSRF-guarded, bounded, and idempotent per client id;
* history is an allow-list of record fields, incremental by offset, and a
  client on a stale epoch gets a full reload;
* only a message still waiting to route can be cancelled.
"""
import http.server
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

REPO = pathlib.Path(__file__).resolve().parent.parent
DAEMON = (REPO / "tests" / "golden" / "web" / "payloads"
          / "agent-box-settings" / "bin" / "agent-box-settings")


def daemon_with(**env):
    saved = dict(os.environ)
    os.environ.clear()
    os.environ["PATH"] = saved.get("PATH", "/usr/bin:/bin")
    os.environ["AGENT_BOX_SETTINGS_USER"] = "agent"
    os.environ.update(env)
    try:
        loader = importlib.machinery.SourceFileLoader(
            "agent_box_settings_chat_api_test", str(DAEMON))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        return module
    finally:
        os.environ.clear()
        os.environ.update(saved)


class ChatApi(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = self.tmp.name
        conf = os.path.join(root, "agent-box")
        os.makedirs(conf)
        env_file = os.path.join(conf, "env")
        open(env_file, "w").close()
        self.module = daemon_with(
            AGENT_BOX_SETTINGS_ENV_FILE=env_file,
            AGENT_BOX_SESSIONS_FILE=os.path.join(conf, "sessions.json"),
            AGENT_BOX_SETTINGS_BASE="/agent/settings",
            HOME=root)
        self.module.CHAT_DIR = os.path.join(root, ".local/state/agent-box/chat")
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self.module.Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d/agent/settings/chat/" % server.server_address[1]

    def call(self, path, body=None, content_type="application/json", site="same-origin", raw=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(self.base + path, data=data, method="POST" if data is not None else "GET")
        if data is not None:
            req.add_header("Content-Type", content_type)
        if site:
            req.add_header("Sec-Fetch-Site", site)
        try:
            response = urllib.request.urlopen(req)
            return response.status, response.read(), response.headers
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), exc.headers

    def send(self, text, **extra):
        status, body, _ = self.call("api/send", dict({"text": text}, **extra))
        return status, json.loads(body)

    def history(self, after=0, epoch=""):
        status, body, _ = self.call("api/history?after=%d&epoch=%s" % (after, epoch))
        self.assertEqual(status, 200)
        return json.loads(body)

    def test_app_shell_is_served_under_the_settings_base_with_a_nonce_csp(self):
        status, body, headers = self.call("")
        self.assertEqual(status, 200)
        page = body.decode()
        csp = headers["Content-Security-Policy"]
        nonce = csp.split("'nonce-")[1].split("'")[0]
        self.assertIn('<script nonce="%s">' % nonce, page)
        self.assertIn("default-src 'none'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn('rel="manifest" href="manifest.webmanifest" crossorigin="use-credentials"', page)
        self.assertNotIn("@@include", page)
        self.assertNotIn("@NONCE@", page)
        self.assertEqual(headers["Cache-Control"], "no-store")

    def test_manifest_is_scoped_to_this_workspace(self):
        status, body, headers = self.call("manifest.webmanifest")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("application/manifest+json"))
        manifest = json.loads(body)
        self.assertEqual(manifest["id"], "/agent/settings/chat/")
        self.assertEqual(manifest["scope"], "/agent/settings/chat/")
        self.assertEqual(manifest["start_url"], "/agent/settings/chat/")
        self.assertEqual(manifest["display"], "standalone")

    def test_service_worker_and_icons(self):
        status, body, headers = self.call("sw.js")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("text/javascript"))
        self.assertIn(b"notificationclick", body)
        for size in (180, 192, 512):
            status, body, headers = self.call("icon-%d.png" % size)
            self.assertEqual(status, 200)
            self.assertEqual(body[:8], b"\x89PNG\r\n\x1a\n")
            self.assertEqual(int.from_bytes(body[16:20], "big"), size)
        self.assertEqual(self.call("icon-64.png")[0], 404)
        self.assertEqual(self.call("nope")[0], 404)

    def test_send_accepts_durably_and_deduplicates_a_retry(self):
        status, first = self.send("hello box", cid="c1")
        self.assertEqual(status, 202)
        status, again = self.send("hello box", cid="c1")
        self.assertEqual(again["id"], first["id"])
        data = self.history()
        self.assertTrue(data["full"])
        self.assertEqual([(r["t"], r["id"], r["text"]) for r in data["records"]],
                         [("in", first["id"], "hello box")])

    def test_send_refuses_what_it_should(self):
        self.assertEqual(self.send("   ")[0], 400)
        self.assertEqual(self.send("x" * (self.module.CHAT_TEXT_MAX + 1))[0], 413)
        self.assertEqual(self.send("hi", re="../../etc")[0], 400)
        self.assertEqual(self.send("hi", cid="bad cid!")[0], 400)
        status, _, _ = self.call("api/send", raw=b"text=hi", content_type="application/x-www-form-urlencoded")
        self.assertEqual(status, 415)
        # The CSRF guard: a cross-site browser request never reaches the log.
        status, _, _ = self.call("api/send", {"text": "evil"}, site="cross-site")
        self.assertEqual(status, 403)
        self.assertEqual(self.history()["records"], [])

    def test_history_is_incremental_and_an_allow_list(self):
        _, one = self.send("one")
        data = self.history()
        self.module.chat_append({"t": "routed", "id": one["id"], "session": "web-one",
                                 "action": "NEW", "secret": "NEVER-SHOWN"})
        newer = self.history(data["next"], data["epoch"])
        self.assertFalse(newer["full"])
        self.assertEqual([r["t"] for r in newer["records"]], ["routed"])
        self.assertNotIn("secret", newer["records"][0])
        # A stale epoch (after a compaction) gets everything again.
        stale = self.history(data["next"], "not-the-epoch")
        self.assertTrue(stale["full"])
        self.assertEqual([r["t"] for r in stale["records"]], ["in", "routed"])

    def test_only_a_pending_message_can_be_cancelled(self):
        _, one = self.send("one")
        _, two = self.send("two")
        self.module.chat_append({"t": "routed", "id": two["id"], "session": "web-two", "action": "NEW"})
        status, _, _ = self.call("api/cancel", {"id": one["id"]})
        self.assertEqual(status, 200)
        status, _, _ = self.call("api/cancel", {"id": one["id"]})
        self.assertEqual(status, 409)
        status, _, _ = self.call("api/cancel", {"id": two["id"]})
        self.assertEqual(status, 409)
        status, _, _ = self.call("api/cancel", {"id": "x/y"})
        self.assertEqual(status, 400)

        # While the worker has claimed it for a route, a cancel is refused,
        # so it can never be reported cancelled and then delivered anyway.
        _, three = self.send("three")
        self.module.chat_append({"t": "claim", "id": three["id"]})
        status, _, _ = self.call("api/cancel", {"id": three["id"]})
        self.assertEqual(status, 409)

    def test_send_refuses_text_the_router_cannot_carry(self):
        self.assertEqual(self.send("nul \x00 inside")[0], 400)
        status, body, _ = self.call("api/send", raw=b'{"text": "lone \\ud800 surrogate"}')
        self.assertEqual(status, 400)
        self.assertEqual(self.send("valid \u00e9\u6c49 \U0001f600")[0], 202)
        self.assertEqual(len(self.history()["records"]), 1)

    def test_a_full_queue_refuses_instead_of_dropping(self):
        self.module.CHAT_MAX_PENDING = 2
        self.assertEqual(self.send("one")[0], 202)
        self.assertEqual(self.send("two")[0], 202)
        status, body = self.send("three")
        self.assertEqual(status, 429)
        self.assertIn("waiting to route", body["reason"])

    def test_a_retry_of_a_compacted_send_is_not_queued_again(self):
        self.module.chat_receipts = lambda: ["old-cid"]
        status, body = self.send("hello again", cid="old-cid")
        self.assertEqual((status, body["id"]), (202, None))
        self.assertEqual(self.history()["records"], [])

    def test_a_fresh_load_shows_an_old_message_still_waiting(self):
        self.module.CHAT_HISTORY_MESSAGES = 2
        ids = [self.send("m%d" % n)[1]["id"] for n in range(4)]
        self.module.chat_append({"t": "wait", "id": ids[0], "error": "router down"})
        for mid in ids[1:]:
            self.module.chat_append({"t": "routed", "id": mid, "session": "web-x", "action": "NEW"})
        records = self.history()["records"]
        shown = [r["id"] for r in records if r["t"] == "in"]
        self.assertEqual(shown, [ids[0], ids[2], ids[3]])
        self.assertIn(("wait", ids[0]), [(r["t"], r["id"]) for r in records])


if __name__ == "__main__":
    unittest.main()
