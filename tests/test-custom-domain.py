#!/usr/bin/env python3
"""The settings page's custom-domain row (issue #1235).

The daemon writes a Caddy snippet from a name the user typed, so what these
tests pin is the part that must not go wrong quietly:

* a name is refused unless it is a plain DNS name, because it is written into
  a Caddyfile (no braces, spaces, newlines, IPs, or the names Caddy already
  serves, which would make the whole reload fail);
* DNS that does not point at the box is refused BEFORE anything is written, so
  no certificate request is wasted;
* a reload caddy rejects puts the previous file back;
* a file Settings did not write is never replaced or deleted.

Subject: the golden payload, as in test-profile-panel.py.
"""
import importlib.machinery
import importlib.util
import os
import pathlib
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent
DAEMON = (REPO / "tests" / "golden" / "web" / "payloads"
          / "agent-box-settings" / "bin" / "agent-box-settings")


def load(sites):
    saved = dict(os.environ)
    os.environ.clear()
    os.environ.update({
        "PATH": saved.get("PATH", "/usr/bin:/bin"),
        "AGENT_BOX_SETTINGS_USER": "agent",
        "AGENT_BOX_SETTINGS_ENV_FILE": os.path.join(sites or "/tmp", "env"),
        "AGENT_BOX_SESSIONS_FILE": os.path.join(sites or "/tmp", "sessions"),
        "AGENT_BOX_AGENTS": "claude,shell",
        "AGENT_BOX_DEFAULT_AGENT": "claude",
        "HOME": sites or "/tmp",
        "AGENT_BOX_SITES_DIR": sites,
        "AGENT_BOX_WEB_DOMAIN": "203.0.113.7",
        "AGENT_BOX_WEB_ALIASES": "203-0-113-7.sslip.io",
    })
    try:
        loader = importlib.machinery.SourceFileLoader("daemon_cd", str(DAEMON))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod
    finally:
        os.environ.clear()
        os.environ.update(saved)


class CustomDomain(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.d = load(self.dir)
        self.reload_ok = True
        self.dns = (True, "")
        self.d.caddy_reload = lambda: self.reload_ok
        self.d.dns_points_here = lambda name: self.dns
        self.path = os.path.join(self.dir, "agent-box-domain.caddy")

    def test_refuses_names_that_are_not_plain_dns(self):
        for bad in ["", "box", "a b.example.com", "x.example.com {",
                    "x.example.com\nimport foo", "-a.example.com",
                    "1.2.3.4", "203.0.113.7", "203-0-113-7.sslip.io",
                    "{$X}.example.com", "a..example.com"]:
            self.assertTrue(self.d.normalize_custom_domain(bad)
                            .startswith("!"), bad)
        self.assertEqual(self.d.normalize_custom_domain(" Box.Example.COM. "),
                         "box.example.com")

    def test_writes_snippet_and_reports_it(self):
        msg, kind = self.d.set_custom_domain("box.example.com")
        self.assertEqual(kind, "ok", msg)
        with open(self.path) as fh:
            text = fh.read()
        self.assertIn("box.example.com {\n  import acme_alpn_only\n"
                      "  import agent_box_ui\n}", text)
        self.assertEqual(self.d.current_custom_domain(), "box.example.com")
        self.assertIn("box.example.com", self.d.render_domain_row())

    def test_dns_mismatch_writes_nothing(self):
        self.dns = (False, "DNS answered A: 198.51.100.1.")
        msg, kind = self.d.set_custom_domain("box.example.com")
        self.assertEqual(kind, "error")
        self.assertIn("198.51.100.1", msg)
        self.assertFalse(os.path.exists(self.path))

    def test_rejected_reload_restores_previous_file(self):
        self.d.set_custom_domain("old.example.com")
        self.reload_ok = False
        msg, kind = self.d.set_custom_domain("new.example.com")
        self.assertEqual(kind, "error")
        self.assertEqual(self.d.current_custom_domain(), "old.example.com")

    def test_rejected_reload_without_previous_leaves_no_file(self):
        self.reload_ok = False
        self.d.set_custom_domain("box.example.com")
        self.assertFalse(os.path.exists(self.path))

    def test_clear(self):
        self.d.set_custom_domain("box.example.com")
        msg, kind = self.d.clear_custom_domain()
        self.assertEqual(kind, "ok", msg)
        self.assertEqual(self.d.current_custom_domain(), "")

    def test_manual_file_is_never_replaced_or_deleted(self):
        with open(self.path, "w") as fh:
            fh.write("manual.example.com { respond 200 }\n")
        for call in (lambda: self.d.set_custom_domain("box.example.com"),
                     self.d.clear_custom_domain):
            msg, kind = call()
            self.assertEqual(kind, "error")
            self.assertIn("not written by Settings", msg)
        with open(self.path) as fh:
            self.assertIn("manual.example.com", fh.read())

    def test_unreadable_file_does_not_crash_the_page(self):
        with open(self.path, "wb") as fh:
            fh.write(b"\xff\xfe\x00")
        self.assertEqual(self.d.current_custom_domain(), "")
        self.assertIn("Custom domain", self.d.render_domain_row())
        msg, kind = self.d.set_custom_domain("box.example.com")
        self.assertEqual(kind, "error")
        self.assertIn("cannot be read", msg)

    def test_failed_remove_reload_restores_snippet(self):
        self.d.set_custom_domain("box.example.com")
        self.reload_ok = False
        msg, kind = self.d.clear_custom_domain()
        self.assertEqual(kind, "error")
        self.assertEqual(self.d.current_custom_domain(), "box.example.com")

    def test_private_box_uses_the_internal_ca(self):
        d = load(self.dir)
        d.WEB_DOMAIN = "192.168.1.10"
        self.assertIn("import internal_ca", d.custom_domain_snippet("a.example.com"))
        self.assertIn("import acme_alpn_only",
                      self.d.custom_domain_snippet("a.example.com"))

    def test_reload_waits_longer_than_systemd(self):
        import inspect
        self.assertIn("timeout=150", inspect.getsource(load(self.dir).caddy_reload))

    def test_dangling_symlink_and_fifo_are_not_ours(self):
        os.symlink(os.path.join(self.dir, "gone"), self.path)
        msg, kind = self.d.set_custom_domain("box.example.com")
        self.assertEqual(kind, "error")
        self.assertTrue(os.path.islink(self.path))
        self.assertEqual(self.d.clear_custom_domain()[1], "error")
        self.assertTrue(os.path.islink(self.path))
        os.unlink(self.path)
        os.mkfifo(self.path)
        msg, kind = self.d.set_custom_domain("box.example.com")  # must not hang
        self.assertEqual(kind, "error")
        self.assertIn("not a regular file", msg)

    def test_label_newline_is_refused(self):
        self.assertTrue(self.d.normalize_custom_domain("a.example.com\n.")
                        .startswith("!"))

    def test_aaaa_resolver_failure_is_not_absence(self):
        import socket
        from unittest import mock
        d = load(self.dir)
        d.box_ipv4 = lambda: "203.0.113.7"

        def lookup(err):
            def fake(name, port, family, kind):
                if family == socket.AF_INET:
                    return [(family, kind, 6, "", ("203.0.113.7", 443))]
                raise socket.gaierror(err, "x")
            return fake
        with mock.patch.object(socket, "getaddrinfo",
                               lookup(socket.EAI_AGAIN)):
            ok, problem = d.dns_points_here("box.example.com")
        self.assertFalse(ok)
        self.assertIn("Try again", problem)
        with mock.patch.object(socket, "getaddrinfo",
                               lookup(socket.EAI_NONAME)):
            self.assertEqual(d.dns_points_here("box.example.com"), (True, ""))

    def test_reload_uses_the_bound_systemctl(self):
        import inspect
        src = inspect.getsource(load(self.dir).caddy_reload)
        self.assertLess(src.index("SYSTEMCTL"), src.index("shutil.which"))

    def test_stale_remove_form_keeps_the_new_name(self):
        self.d.set_custom_domain("old.example.com")
        self.d.set_custom_domain("new.example.com")
        msg, kind = self.d.clear_custom_domain("old.example.com")
        self.assertEqual(kind, "error")
        self.assertEqual(self.d.current_custom_domain(), "new.example.com")
        self.assertEqual(self.d.clear_custom_domain("new.example.com")[1], "ok")
        self.assertIn('name="shown" value="x.example.com"',
                      (self.d.set_custom_domain("x.example.com"),
                       self.d.render_domain_row())[1])

    def test_row_hidden_without_sites_dir(self):
        self.assertEqual(load("").render_domain_row(), "")

    def test_row_names_the_dns_record(self):
        self.assertIn("203.0.113.7", self.d.render_domain_row())


if __name__ == "__main__":
    unittest.main()
