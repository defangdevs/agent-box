#!/usr/bin/env python3
"""Partial page renders and the multi-topic live feed.

Two costs this pins down, both seen on a live box while rotating a token:

  * Every form post and every live refresh fetched the WHOLE settings page
    and kept one or two regions of it. Rendering that page forks the webhook
    CLI once per session, the email CLI and the WhatsApp bridge, so saving a
    single secret took one to several seconds, with nothing on screen to say
    it was under way. A request may now name the regions it keeps in
    X-Agent-Box-Sections; the daemon renders only those.

  * The page polled {BASE}/resources every 5s and, while a sign-in card was
    busy, {BASE}/status every 2.5s. Both now travel on the session feed's
    existing SSE stream as the "resources" and "connect" topics.

The subject is the golden payload, as in test-settings-json.py: the daemon
ships with the env-store library prepended, so the source file alone does not
import.
"""
import http.client
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import re
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.request

REPO = pathlib.Path(__file__).resolve().parent.parent
DAEMON = (REPO / "tests" / "golden" / "web" / "payloads"
          / "agent-box-settings" / "bin" / "agent-box-settings")


def load_daemon(env_file):
    saved = dict(os.environ)
    os.environ.clear()
    os.environ["PATH"] = saved.get("PATH", "/usr/bin:/bin")
    os.environ["AGENT_BOX_SETTINGS_ENV_FILE"] = env_file
    os.environ["AGENT_BOX_SETTINGS_USER"] = "agent"
    os.environ["AGENT_BOX_SETTINGS_BASE"] = "/agent/settings"
    os.environ["AGENT_BOX_SETTINGS_PORT"] = "0"
    os.environ["AGENT_BOX_TMUX_TMPDIR"] = tempfile.mkdtemp(prefix="abx-tmux.")
    try:
        loader = importlib.machinery.SourceFileLoader(
            "agent_box_settings_under_test_sections", str(DAEMON))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        return module
    finally:
        os.environ.clear()
        os.environ.update(saved)


def region(page, region_id):
    """The opening tag of one region and what follows it, or None."""
    match = re.search(r'<[a-z]+ [^>]*id="%s"[^>]*>' % re.escape(region_id), page)
    return page[match.start():] if match else None


class Expensive(Exception):
    """Raised by a probe that a partial render must not reach."""


class SectionsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handle, cls.env_file = tempfile.mkstemp(prefix="abx-env.")
        os.close(handle)
        cls.daemon = load_daemon(cls.env_file)
        cls.daemon.set_key("GH_TOKEN", "ghp_old_value")
        cls.server = cls.daemon.make_server()
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()
        cls.port = cls.server.server_address[1]
        cls.base = "http://127.0.0.1:%d/agent/settings" % cls.port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        os.unlink(cls.env_file)

    def request(self, method, path, sections=None, body=None):
        headers = {}
        if sections is not None:
            headers["X-Agent-Box-Sections"] = sections
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(self.base + path, method=method,
                                     headers=headers,
                                     data=body.encode() if body else None)
        with urllib.request.urlopen(req, timeout=10) as answer:
            return answer.status, answer.read().decode("utf-8")

    def forbid_expensive(self):
        """Patch every slow probe of the page to raise."""
        stack = []
        for name in ("webhook_view", "webhook_unavailable", "render_webhooks",
                     "render_email_addresses", "connect_flows",
                     "profile_usage", "render_model_hints",
                     "render_update_line", "render_reboot_line",
                     "render_sites_section"):
            patcher = mock.patch.object(self.daemon, name,
                                        side_effect=Expensive(name))
            patcher.start()
            stack.append(patcher)
        self.addCleanup(lambda: [p.stop() for p in stack])

    def test_parse_sections_keeps_known_ids_only(self):
        parse = self.daemon.parse_sections
        self.assertIsNone(parse(None))
        self.assertIsNone(parse(""))
        self.assertIsNone(parse("tab-bar nonsense"))
        self.assertEqual(parse("msg-slot, secrets-list tab-bar"),
                         frozenset({"msg-slot", "secrets-list"}))

    def test_no_header_is_the_full_page(self):
        _, page = self.request("GET", "/")
        for region_id in ("msg-slot", "secrets-list", "sessions-list",
                          "profiles-list", "profile-picker"):
            self.assertIsNotNone(region(page, region_id), region_id)
        self.assertIn("GH_TOKEN", region(page, "secrets-list"))

    def test_secrets_region_renders_without_the_slow_probes(self):
        self.forbid_expensive()
        status, page = self.request("GET", "/", "msg-slot secrets-list")
        self.assertEqual(status, 200)
        self.assertIn("GH_TOKEN", region(page, "secrets-list"))
        # The regions nobody asked for are not rendered at all.
        self.assertIsNone(region(page, "sessions-list"))
        self.assertIsNone(region(page, "profiles-list"))

    def test_unknown_names_fall_back_to_the_full_page(self):
        # The workspace's tab-bar is not a settings region: a request naming
        # only that must not get an empty settings page.
        _, page = self.request("GET", "/", "tab-bar")
        self.assertIsNotNone(region(page, "sessions-list"))

    def test_saving_a_secret_answers_with_the_requested_regions(self):
        # The case from the field: rotate GH_TOKEN. The POST is followed to
        # the page by urllib (as by fetch()), carrying the header along.
        with mock.patch.object(self.daemon, "webhook_view",
                               side_effect=Expensive("webhook_view")), \
                mock.patch.object(self.daemon, "render_email_addresses",
                                  side_effect=Expensive("email")):
            status, page = self.request(
                "POST", "/set", "msg-slot secrets-list connect-list",
                "key=GH_TOKEN&value=ghp_new_value")
        self.assertEqual(status, 200)
        self.assertIn('data-kind="ok"', region(page, "msg-slot"))
        self.assertIn("GH_TOKEN", region(page, "secrets-list"))
        self.assertNotIn("ghp_new_value", page)
        with open(self.env_file) as handle:
            self.assertIn("ghp_new_value", handle.read())

    def test_a_rejected_post_also_answers_partially(self):
        self.forbid_expensive()
        req = urllib.request.Request(
            self.base + "/set", method="POST",
            headers={"X-Agent-Box-Sections": "msg-slot secrets-list",
                     "Content-Type": "application/x-www-form-urlencoded"},
            data=b"key=1BAD&value=x")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(req, timeout=10)
        page = caught.exception.read().decode("utf-8")
        caught.exception.close()
        self.assertEqual(caught.exception.code, 400)
        self.assertIn("Invalid key name", region(page, "msg-slot"))

    def test_sign_in_feedback_is_consumed_only_with_the_banner(self):
        # Promoting a notice consumes it. A cards-only answer cannot show the
        # banner, so it must leave the notice for a response that can.
        cards = ('<div id="connect-list"></div>', [("claude", "Restarted 1")])
        with mock.patch.object(self.daemon, "connect_flows",
                               return_value=[{"id": "claude"}]), \
                mock.patch.object(self.daemon, "render_connect",
                                  return_value=cards), \
                mock.patch.object(self.daemon, "take_connect_feedback",
                                  return_value="Restarted 1") as take:
            page = self.daemon.render_page(sections=frozenset({"connect-list"}))
            take.assert_not_called()
            self.assertIn('id="connect-list"', page)
            page = self.daemon.render_page(
                sections=frozenset({"msg-slot", "connect-list"}))
            take.assert_called_once()
            self.assertIn("Restarted 1", region(page, "msg-slot"))

    def test_the_header_does_not_leak_into_the_next_request(self):
        # Keep-alive reuses one handler thread; each request sets its own.
        self.request("GET", "/", "secrets-list")
        _, page = self.request("GET", "/")
        self.assertIsNotNone(region(page, "sessions-list"))


class WatcherTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handle, cls.env_file = tempfile.mkstemp(prefix="abx-env.")
        os.close(handle)
        cls.daemon = load_daemon(cls.env_file)

    @classmethod
    def tearDownClass(cls):
        os.unlink(cls.env_file)

    def setUp(self):
        d = self.daemon
        self.connect_calls = 0
        self.resource_calls = 0
        self.busy = False

        def connect_sample():
            self.connect_calls += 1
            return "fp%d" % self.connect_calls, self.busy

        def resources_payload():
            self.resource_calls += 1
            return {"ok": True, "n": self.resource_calls}

        for name, value in (("session_fingerprint", lambda: "sess"),
                            ("connect_sample", connect_sample),
                            ("resources_payload", resources_payload),
                            ("EVENTS_TICK", 0.01),
                            ("EVENTS_RESOURCES_TICK", 0.05),
                            ("EVENTS_CONNECT_TICK", 0.02),
                            ("EVENTS_CONNECT_ACTIVE", 0.2)):
            patcher = mock.patch.object(d, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_for(self, watcher, topics, seconds):
        self.assertIsNotNone(watcher.subscribe(topics))
        try:
            time.sleep(seconds)
            return dict(watcher.values)
        finally:
            watcher.release(topics)
            time.sleep(0.05)   # let the sampler notice and exit

    def test_parse_topics(self):
        parse = self.daemon.parse_topics
        self.assertEqual(parse(None), ("sessions",))
        self.assertEqual(parse("bogus"), ("sessions",))
        self.assertEqual(parse("connect,resources,sessions"),
                         ("sessions", "resources", "connect"))

    def test_sessions_only_stream_samples_nothing_else(self):
        watcher = self.daemon.SessionWatcher()
        watcher.connect_active()
        values = self.run_for(watcher, ("sessions",), 0.2)
        self.assertEqual(values["sessions"], "sess")
        self.assertEqual(self.resource_calls, 0)
        self.assertEqual(self.connect_calls, 0)

    def test_a_resources_only_stream_does_not_sample_sessions(self):
        # A session sample forks tmux; nobody would receive this one.
        with mock.patch.object(self.daemon, "session_fingerprint",
                               side_effect=AssertionError("sampled")) as fp:
            values = self.run_for(self.daemon.SessionWatcher(),
                                  ("resources",), 0.15)
        fp.assert_not_called()
        self.assertTrue(values["resources"])

    def test_resources_follow_their_own_clock(self):
        watcher = self.daemon.SessionWatcher()
        values = self.run_for(watcher, ("sessions", "resources"), 0.3)
        self.assertEqual(json.loads(values["resources"])["ok"], True)
        # ~0.3s at a 0.05s clock: several samples, far fewer than ticks.
        self.assertGreaterEqual(self.resource_calls, 3)
        self.assertLessEqual(self.resource_calls, 10)

    def test_connect_is_not_sampled_until_a_sign_in_is_active(self):
        # connect_state() answers prompts and reaps panes: an idle page must
        # not drive it just by being open.
        watcher = self.daemon.SessionWatcher()
        self.run_for(watcher, ("sessions", "connect"), 0.15)
        self.assertEqual(self.connect_calls, 0)

    def test_connect_window_closes_once_the_cards_settle(self):
        watcher = self.daemon.SessionWatcher()
        watcher.connect_active()
        self.run_for(watcher, ("sessions", "connect"), 0.6)
        # Sampled during the 0.2s window, then stopped.
        self.assertGreaterEqual(self.connect_calls, 2)
        self.assertLessEqual(self.connect_calls, 15)

    def test_a_busy_card_keeps_the_window_open(self):
        self.busy = True
        watcher = self.daemon.SessionWatcher()
        watcher.connect_active()
        values = self.run_for(watcher, ("sessions", "connect"), 0.6)
        # Well past the 0.2s window, still sampling at the 0.02s clock.
        self.assertGreater(self.connect_calls, 15)
        self.assertEqual(json.loads(values["connect"]),
                         {"fp": "fp%d" % self.connect_calls})

    def test_a_failing_topic_does_not_stop_the_session_feed(self):
        watcher = self.daemon.SessionWatcher()
        fingerprints = iter(["a", "b", "c", "d"] + ["d"] * 1000)
        with mock.patch.object(self.daemon, "resources_payload",
                               side_effect=RuntimeError("boom")), \
                mock.patch.object(self.daemon, "session_fingerprint",
                                  side_effect=lambda: next(fingerprints)):
            values = self.run_for(watcher, ("sessions", "resources"), 0.2)
        self.assertEqual(values["sessions"], "d")
        self.assertEqual(values["resources"], "")


class StreamTest(unittest.TestCase):
    """The frames on the wire, through the real handler."""

    @classmethod
    def setUpClass(cls):
        handle, cls.env_file = tempfile.mkstemp(prefix="abx-env.")
        os.close(handle)
        cls.daemon = load_daemon(cls.env_file)
        cls.server = cls.daemon.make_server()
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        os.unlink(cls.env_file)

    def frames(self, query, topics, hold=0.0):
        """The latest frame per topic, read until every topic in `topics`
        has sent one. The watcher is module-wide, so a stream can also see
        a fingerprint left over from the previous test first. `hold` keeps
        the stream open that much longer, so the sampler runs for it."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/agent/settings/sessions/events" + query)
        answer = conn.getresponse()
        self.assertEqual(answer.status, 200)
        found = {}
        event = None
        deadline = time.monotonic() + 8
        while not set(topics) <= set(found):
            self.assertLess(time.monotonic(), deadline, found)
            line = answer.fp.readline().decode("utf-8").rstrip("\n")
            if line.startswith("event: "):
                event = line[len("event: "):]
            elif line.startswith("data: ") and event:
                found[event] = json.loads(line[len("data: "):])
                event = None
        time.sleep(hold)
        conn.close()
        return found

    def test_default_stream_is_sessions_only(self):
        # The sampler swallows a failing topic, so an exception would prove
        # nothing: count calls instead, across more than one sampler tick.
        with mock.patch.object(self.daemon, "session_fingerprint",
                               return_value="s1"), \
                mock.patch.object(self.daemon, "resources_payload",
                                  return_value={"ok": True}) as resources:
            got = self.frames("", ["sessions"],
                              hold=self.daemon.EVENTS_TICK * 2.5)
        self.assertEqual(set(got), {"sessions"})
        resources.assert_not_called()

    def test_resources_frames_carry_the_reading(self):
        with mock.patch.object(self.daemon, "session_fingerprint",
                               return_value="s2"), \
                mock.patch.object(self.daemon, "resources_payload",
                                  return_value={"ok": True, "cpu": None}):
            got = self.frames("?topics=sessions,resources",
                              ["sessions", "resources"])
        self.assertEqual(got["resources"], {"ok": True, "cpu": None})


class SitesServicesPanelTest(unittest.TestCase):
    """Read-only ~/sites/*.caddy and systemd --user panel (issue #1131)."""

    @classmethod
    def setUpClass(cls):
        handle, cls.env_file = tempfile.mkstemp(prefix="abx-sites-env.")
        os.close(handle)
        cls.daemon = load_daemon(cls.env_file)

    @classmethod
    def tearDownClass(cls):
        os.unlink(cls.env_file)

    def test_parse_caddy_snippet_extracts_sites_and_upstreams(self):
        snippet = """
        # Comment line
        (shared_auth) {
            forward_auth localhost:9000
        }
        app.example.com, https://demo.ts.net:8443 {
            import shared_auth
            reverse_proxy /api/* 127.0.0.1:4401 {
                header_up Host {upstream_hostport}
            }
            reverse_proxy --from /static localhost:4402
        }
        :8080 {
            reverse_proxy unix//run/app.sock
        }
        """
        sites, upstreams = self.daemon.parse_caddy_snippet(snippet)
        self.assertEqual(sites, ["app.example.com", "https://demo.ts.net:8443", ":8080"])
        self.assertEqual(upstreams, ["127.0.0.1:4401", "localhost:4402", "unix//run/app.sock"])
        self.assertEqual(self.daemon.site_preview_href("app.example.com"), "https://app.example.com")
        self.assertEqual(
            self.daemon.site_preview_href("https://demo.ts.net:8443"),
            "https://demo.ts.net:8443",
        )
        self.assertIsNone(self.daemon.site_preview_href(":8080"))
        self.assertIsNone(self.daemon.site_preview_href("*.example.com"))
        self.assertIsNone(self.daemon.site_preview_href("javascript:alert(1)"))

    def test_render_sites_and_user_services_with_memory(self):
        with tempfile.TemporaryDirectory(prefix="abx-sites.") as tmpdir:
            with open(os.path.join(tmpdir, "app.caddy"), "w", encoding="utf-8") as fh:
                fh.write("preview.example.com {\n  reverse_proxy 127.0.0.1:4405\n}\n")
            with open(os.path.join(tmpdir, "notes.txt"), "w", encoding="utf-8") as fh:
                fh.write("ignored.example.com {\n  reverse_proxy 127.0.0.1:9999\n}\n")

            list_out = (
                "preview-big.service loaded active running Big Preview\n"
                "preview-small.service loaded active running Small Preview\n"
                "preview-idle.service loaded inactive dead Idle Preview\n"
                "ghost.service not-found inactive dead Missing\n"
            )
            show_out = (
                "Id=preview-big.service\n"
                "ActiveState=active\n"
                "SubState=running\n"
                "MemoryCurrent=268435456\n\n"
                "Id=preview-small.service\n"
                "ActiveState=active\n"
                "SubState=running\n"
                "MemoryCurrent=10485760\n\n"
                "Id=preview-idle.service\n"
                "ActiveState=inactive\n"
                "SubState=dead\n"
                "MemoryCurrent=18446744073709551615\n"
            )

            def fake_run(cmd, **kwargs):
                if cmd and cmd[0] == "/bin/systemctl":
                    if "list-units" in cmd:
                        return mock.Mock(returncode=0, stdout=list_out, stderr="")
                    if "show" in cmd:
                        return mock.Mock(returncode=0, stdout=show_out, stderr="")
                    raise AssertionError(f"unexpected systemctl command: {cmd}")
                return mock.Mock(returncode=1, stdout="", stderr="")

            with mock.patch.object(self.daemon, "SITES_DIR", tmpdir), \
                    mock.patch.object(self.daemon, "SYSTEMCTL", "/bin/systemctl"), \
                    mock.patch.object(self.daemon, "_user_bus_env",
                                      return_value={"XDG_RUNTIME_DIR": "/run/user/1000"}), \
                    mock.patch.object(self.daemon.subprocess, "run", side_effect=fake_run):
                page = self.daemon.render_page()

            self.assertIn('id="sites-and-services"', page)
            self.assertIn("app.caddy", page)
            self.assertIn('href="https://preview.example.com"', page)
            self.assertIn("127.0.0.1:4405", page)
            self.assertNotIn("notes.txt", page)
            self.assertNotIn("ghost.service", page)
            self.assertIn("preview-big.service", page)
            self.assertIn("256.0 MiB", page)
            self.assertIn("preview-small.service", page)
            self.assertIn("10.0 MiB", page)
            self.assertIn("preview-idle.service", page)
            self.assertIn("--", page)
            # Active services sorted by memory descending, before inactive.
            self.assertLess(page.index("preview-big.service"),
                            page.index("preview-small.service"))
            self.assertLess(page.index("preview-small.service"),
                            page.index("preview-idle.service"))

    def test_empty_state_without_sites_or_user_bus(self):
        with mock.patch.object(self.daemon, "SITES_DIR", ""), \
                mock.patch.object(self.daemon, "_user_bus_env", return_value=None), \
                mock.patch.object(self.daemon.subprocess, "run",
                                  side_effect=AssertionError("should not run systemctl")):
            section = self.daemon.render_sites_section()
        self.assertIn("No ~/sites/*.caddy snippets.", section)
        self.assertIn("No systemd --user services found.", section)


class ProbeCacheTest(unittest.TestCase):
    """The slow probes of the full page: webhook CLI per session, email CLI.

    Opening the settings page cost about 1s warm (3-5s cold) because each
    probe was a fork, run one after the other. Each is now tied to the files
    it reads, shared between concurrent callers and run side by side.
    """

    @classmethod
    def setUpClass(cls):
        handle, cls.env_file = tempfile.mkstemp(prefix="abx-env.")
        os.close(handle)
        cls.daemon = load_daemon(cls.env_file)

    @classmethod
    def tearDownClass(cls):
        os.unlink(cls.env_file)

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="abx-probe.")
        self.cache = self.daemon.ProbeCache(workers=4)
        self.addCleanup(lambda: self.cache._pool.shutdown(wait=True))
        self.file = os.path.join(self.dir, "state.json")
        self.calls = []

    def compute(self, value="v"):
        def run():
            self.calls.append(value)
            return value
        return run

    def rewrite(self, text):
        # Publication the way the writers do it: a new inode every time.
        tmp = self.file + ".tmp"
        with open(tmp, "w") as out:
            out.write(text)
        os.replace(tmp, self.file)

    def test_an_unchanged_signature_is_answered_without_a_fork(self):
        self.rewrite("1")
        for _ in range(3):
            self.assertEqual(
                self.cache.get("k", [self.file], self.compute()), "v")
        self.assertEqual(len(self.calls), 1)

    def test_a_changed_file_is_seen_on_the_next_read(self):
        self.rewrite("1")
        self.cache.get("k", [self.file], self.compute("old"))
        self.rewrite("1")        # same bytes, same size: still a change
        self.assertEqual(
            self.cache.get("k", [self.file], self.compute("new")), "new")

    def test_a_file_appearing_or_vanishing_is_a_change(self):
        self.assertEqual(
            self.cache.get("k", [self.file], self.compute("absent")), "absent")
        self.rewrite("1")
        self.assertEqual(
            self.cache.get("k", [self.file], self.compute("there")), "there")
        os.unlink(self.file)
        self.assertEqual(
            self.cache.get("k", [self.file], self.compute("gone")), "gone")

    def test_a_failed_probe_is_not_kept(self):
        self.assertIsNone(self.cache.get("k", [self.file], lambda: None))
        self.assertEqual(
            self.cache.get("k", [self.file], self.compute("ok")), "ok")

    def test_waiters_reuse_a_failed_probe_that_finished_under_them(self):
        started = threading.Event()
        release = threading.Event()
        runs = []

        def failing():
            runs.append(1)
            started.set()
            release.wait(10)
            return None

        results = []
        arrivals = []
        arrived = threading.Event()
        real_lock_for = self.cache._lock_for

        def counting_lock_for(name):
            arrivals.append(name)
            if len(arrivals) == 4:      # first + three waiters
                arrived.set()
            return real_lock_for(name)

        self.cache._lock_for = counting_lock_for
        first = threading.Thread(target=lambda: results.append(
            self.cache._compute("k", [self.file], failing)))
        first.start()
        self.assertTrue(started.wait(10))
        waiters = [threading.Thread(target=lambda: results.append(
            self.cache._compute("k", [self.file], failing)))
            for _ in range(3)]
        for thread in waiters:
            thread.start()
        # Arrival handshake: each waiter has recorded `entered` once it has
        # asked for the lock, so release only after all three have.
        self.assertTrue(arrived.wait(10))
        release.set()
        for thread in [first] + waiters:
            thread.join(10)
        self.assertEqual(results, [None] * 4)
        self.assertEqual(len(runs), 1)
        # Nothing was kept: the next request starts a fresh probe.
        self.assertEqual(
            self.cache.get("k", [self.file], self.compute("ok")), "ok")

    def test_names_do_not_share_an_entry(self):
        self.cache.get("a", [self.file], self.compute("a"))
        self.assertEqual(
            self.cache.get("b", [self.file], self.compute("b")), "b")

    def test_an_aged_entry_is_served_while_one_refresh_runs(self):
        self.cache.FRESH = 0.0
        self.cache.get("k", [self.file], self.compute("first"))
        release = threading.Event()
        refreshed = threading.Event()

        def slow():
            release.wait(10)
            refreshed.set()
            return "second"

        started = time.monotonic()
        self.assertEqual(self.cache.get("k", [self.file], slow), "first")
        self.assertEqual(self.cache.get("k", [self.file], slow), "first")
        self.assertLess(time.monotonic() - started, 5)
        release.set()
        self.assertTrue(refreshed.wait(10))
        deadline = time.monotonic() + 10
        while "k" in self.cache._refreshing and time.monotonic() < deadline:
            time.sleep(0.01)
        self.cache.FRESH = 30.0
        self.assertEqual(
            self.cache.get("k", [self.file], self.compute("third")), "second")

    def test_an_entry_past_max_stale_is_waited_for(self):
        self.cache.FRESH = 0.0
        self.cache.MAX_STALE = 0.0
        self.cache.get("k", [self.file], self.compute("first"))
        self.assertEqual(
            self.cache.get("k", [self.file], self.compute("second")), "second")

    def test_concurrent_readers_share_one_probe(self):
        gate = threading.Event()

        def slow():
            self.calls.append("x")
            gate.wait(10)
            return "v"

        results = []
        threads = [threading.Thread(
            target=lambda: results.append(
                self.cache.get("k", [self.file], slow))) for _ in range(6)]
        for thread in threads:
            thread.start()
        time.sleep(0.2)
        gate.set()
        for thread in threads:
            thread.join(10)
        self.assertEqual(results, ["v"] * 6)
        self.assertEqual(len(self.calls), 1)

    def test_map_runs_side_by_side_and_keeps_order(self):
        # Three workers must be inside the function at the same time for
        # any of them to leave it: serial execution would time out.
        barrier = threading.Barrier(3, timeout=10)

        def meet(item):
            barrier.wait()
            return item * 2

        self.assertEqual(self.cache.map(meet, [1, 2, 3]), [2, 4, 6])

    def test_the_cache_is_bounded(self):
        self.cache.LIMIT = 4
        for n in range(10):
            self.cache.get("k%d" % n, [self.file], self.compute(str(n)))
        self.assertLessEqual(len(self.cache._entries), 4)
        self.assertIn("k9", self.cache._entries)

    def webhook_fixture(self):
        d = self.daemon
        patchers = [
            mock.patch.object(d, "WEBHOOK_STATE_DIR", self.dir),
            mock.patch.object(d, "PROBES", self.cache),
            mock.patch.object(d, "read_sessions",
                              return_value={"one": {}, "two": {}, "three": {}}),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        forks = []

        def fake_cli(key, args):
            forks.append(key)
            body = json.dumps({"enabled": True, "topics": [
                {"topic": "github:o/r", "note": key}],
                "dispatch": {"topics": [{"topic": "github:o/*"}]}})
            return mock.Mock(returncode=0, stdout=body)

        cli = mock.patch.object(d, "webhook_cli", side_effect=fake_cli)
        cli.start()
        self.addCleanup(cli.stop)
        return forks

    def test_the_sessions_pass_forks_once_per_session_then_not_at_all(self):
        forks = self.webhook_fixture()
        first = self.daemon.webhook_view()
        # One probe per session, and one under the user key for the
        # standing watches.
        self.assertEqual(sorted(forks), ["agent", "agent-one", "agent-three",
                                         "agent-two"])
        again = self.daemon.webhook_view()
        self.assertEqual(len(forks), 4)
        self.assertEqual(first, again)
        sessions, watches = again
        self.assertEqual(sorted(sessions), ["one", "three", "two"])
        self.assertEqual(sessions["two"]["state"], "listening")
        self.assertEqual(sessions["two"]["topics"][0]["note"], "agent-two")
        self.assertEqual(watches, [{"topic": "github:o/*"}])

    def test_one_sessions_change_forks_that_session_only(self):
        forks = self.webhook_fixture()
        self.daemon.webhook_view()
        del forks[:]
        path = os.path.join(self.dir, "filter.agent-two.json")
        with open(path, "w") as out:
            out.write("{}")
        self.daemon.webhook_view()
        self.assertEqual(forks, ["agent-two"])

    def test_a_standing_watch_change_forks_once_not_per_session(self):
        forks = self.webhook_fixture()
        self.daemon.webhook_view()
        del forks[:]
        with open(os.path.join(self.dir, "filter.dispatch.json"), "w") as out:
            out.write("{}")
        self.daemon.webhook_view()
        self.assertEqual(forks, ["agent"])

    def test_the_watches_come_from_the_user_key_never_a_session_entry(self):
        d = self.daemon
        self.webhook_fixture()
        self.assertIn("dispatch", d.webhook_subscriptions("agent"))
        self.assertNotIn("dispatch", d.webhook_subscriptions("agent-one"))
        # A session's entry may be older than the dispatch file, so even
        # one that answers first must not supply the watches.
        with mock.patch.object(d, "webhook_subscriptions", side_effect=lambda k: (
                {"dispatch": {"topics": [{"topic": "github:old/*"}]},
                 "enabled": True, "topics": []} if k != "agent" else
                {"dispatch": {"topics": [{"topic": "github:new/*"}]}})):
            _, watches = d.webhook_view()
        self.assertEqual(watches, [{"topic": "github:new/*"}])

    def test_the_cache_is_warmed_without_raising(self):
        d = self.daemon
        forks = self.webhook_fixture()
        with mock.patch.object(d, "WEBHOOKS", True), \
                mock.patch.object(d, "webhook_unavailable", return_value=None), \
                mock.patch.object(d, "EMAIL_CONFIG", "/nonexistent"):
            d.warm_probes()
        self.assertEqual(len(forks), 4)
        with mock.patch.object(d, "WEBHOOKS", True), \
                mock.patch.object(d, "webhook_unavailable",
                                  side_effect=RuntimeError("boom")):
            d.warm_probes()

    def test_a_cli_that_cannot_run_is_asked_again_each_time(self):
        d = self.daemon
        self.webhook_fixture()
        with mock.patch.object(d, "webhook_cli", return_value=None) as cli:
            self.assertEqual(d.webhook_subscriptions("agent-one"), {})
            self.assertEqual(d.webhook_subscriptions("agent-one"), {})
        self.assertEqual(cli.call_count, 2)

    def test_the_email_listing_is_kept_until_the_registry_changes(self):
        d = self.daemon
        registry = os.path.join(self.dir, "addresses.json")
        calls = []

        def fake(args):
            calls.append(args)
            return mock.Mock(returncode=0, stdout=json.dumps(
                {"user": "agent", "domains": ["box.example"], "addresses": {}}))

        with mock.patch.object(d, "PROBES", self.cache), \
                mock.patch.object(d, "EMAIL_CONFIG", registry), \
                mock.patch.object(d, "email_list_files",
                                  return_value=[registry]), \
                mock.patch.object(d, "email_cli", side_effect=fake):
            with open(registry, "w") as out:
                out.write("{}")
            d.render_email_addresses()
            d.render_email_addresses()
            self.assertEqual(calls, [["list"]])
            self.cache.forget("email")
            d.render_email_addresses()
            self.assertEqual(len(calls), 2)

    def test_a_prefetch_is_joined_not_repeated(self):
        started = threading.Event()
        gate = threading.Event()

        def slow():
            self.calls.append("x")
            started.set()
            gate.wait(10)
            return "v"

        self.cache.prefetch("k", [self.file], slow)
        self.assertTrue(started.wait(10))
        threading.Timer(0.2, gate.set).start()
        self.assertEqual(self.cache.get("k", [self.file], slow), "v")
        self.assertEqual(len(self.calls), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
