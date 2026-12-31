#!/usr/bin/env python3
"""Render tests for bin/agentbox — the native backend (issue #154 Phase 4).

`agentbox apply --root DIR` renders the whole host state into a tree without
touching the host, which makes the native backend testable the same way the
NixOS one is: a committed fixture (tests/native/expected/) is the reviewable
record of what a box actually gets, and any change to it shows up as a diff
in the pull request rather than on a live box.

Hermetic on purpose: the shared assets come from a fake profile built out of
modules/src (the same files the real profile ships), and the profile path is
normalized to @PROFILE@, so this runs under a plain python3 with no Nix and
no network. Regenerate the fixture after an intended change with:

    python3 tests/test_agentbox.py --update
"""

import argparse
import ast
import contextlib
import importlib.util
import io
import ipaddress
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
AGENTBOX = REPO / "bin" / "agentbox"
FIXTURE = REPO / "tests" / "native" / "expected"
CONFIG_JSON = REPO / "tests" / "native" / "config.json"
CONFIG_YAML = REPO / "tests" / "native" / "config.yaml"
# File modes are recorded as data, not as the fixture's own permissions: the
# fixture reaches CI through the Nix store, which normalizes every file to
# 0444, so an on-disk mode could not survive the trip.
MODES = REPO / "tests" / "native" / "expected-modes.json"
SRC = REPO / "modules" / "src"

# Binaries the renderer names in units, wrappers and env files. Present as
# empty executables in the fake profile so a rendered path is real.
def profile_payload_names(webhook=True):
    """Every agent-box binary nix/runtime.nix puts in the profile.

    Read out of the expression rather than listed here: a hand-maintained
    copy of a list that already exists is how the settings page lost its
    Connections section (issue #392) and how `agent-box-session env` was
    promised on a box that could not run it (#394). The fake profile the
    render tests build has to be the real profile's shape, or a test can
    only prove the renderer agrees with the test.
    """
    text = (REPO / "nix" / "runtime.nix").read_text()

    def declared(chunk):
        return set(re.findall(
            r'(?:payload|writePython3Bin|writeShellScriptBin|runCommand)\s+"'
            r'(agent-box[a-z0-9-]*|agentbox)"', chunk)) - {"agent-box-assets"}

    names = declared(text)
    if not webhook:
        # Payloads runtime.nix adds only under `lib.optional(s)
        # webhookEnabled`. Including them unconditionally would let this
        # list vouch for a command a webhook-less box does not install —
        # the list would be right about the file and wrong about the box.
        for chunk in re.split(r"lib\.optionals?\s+webhookEnabled", text)[1:]:
            names -= declared(chunk.split("];")[0].split(");")[0])
    return names


# Third-party binaries the renderer names by path. Not derived: these are
# nixpkgs packages, not payloads, and the profile lists them as attributes
# (`with pkgs; [ tmux ttyd ... ]`) whose binary names are not the attribute
# names in every case.
FAKE_TOOLS = [
    "claude", "codex", "tmux", "ttyd", "caddy", "grep", "find", "flock",
    "hostname", "fail2ban-server", "fail2ban-client", "nft", "sysctl",
]
FAKE_BINS = sorted(profile_payload_names() | set(FAKE_TOOLS))


# What the fake profile's manifest claims it was installed from. The rev is
# deliberately NOT the one tests/native/config.json carries, so the fixture
# shows which of the two the renderer believes (issue #358: the profile is
# the ground truth, the config field is a fallback that can be stale).
FAKE_REPO = "defangdevs/agent-box"
FAKE_REV = "1" * 40


def load_agentbox():
    """Import bin/agentbox as a module, for unit tests of its internals.

    It has no .py suffix (it is a command), so the import machinery needs
    to be told what it is. Its `if __name__ == "__main__"` guard keeps the
    import from running main().
    """
    loader = SourceFileLoader("agentbox_cli", str(AGENTBOX))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def build_fake_profile(root):
    """A stand-in for the Nix runtime profile, with the real shared assets."""
    prof = Path(root) / "profile"
    (prof / "bin").mkdir(parents=True)
    (prof / "manifest.json").write_text(json.dumps({
        "version": 3,
        "elements": {
            "runtime": {
                "active": True,
                "attrPath": "packages.x86_64-linux.runtime",
                "originalUrl": f"github:{FAKE_REPO}",
                "url": f"github:{FAKE_REPO}/{FAKE_REV}",
                "storePaths": [str(prof)],
            },
        },
    }, indent=2) + "\n")
    for b in FAKE_BINS:
        p = prof / "bin" / b
        p.write_text("#!/bin/sh\n:\n")
        os.chmod(p, 0o755)
    share = prof / "share" / "agent-box"
    (share / "units").mkdir(parents=True)
    for u in (SRC / "units").iterdir():
        shutil.copy(u, share / "units" / u.name)
    (share / "caddy").mkdir()
    for c in SRC.glob("caddyfile-*.caddy"):
        shutil.copy(c, share / "caddy" / c.name)
    (share / "guides").mkdir()
    for g in ("default-agents.md", "default-agents-webhook.md",
              "default-agents-host-native.md",
              "default-agents-containers.md"):
        shutil.copy(SRC / g, share / "guides" / g)
    (share / "guides" / "topics").mkdir()
    for g in (SRC / "guide-topics").glob("*.md"):
        shutil.copy(g, share / "guides" / "topics" / g.name)
    (share / "contract").mkdir()
    for j in (SRC / "contract").glob("*.json"):
        shutil.copy(j, share / "contract" / j.name)
    shutil.copy(SRC / "cve-2026-98432.nft", share / "cve-2026-98432.nft")
    shutil.copy(SRC / "cve-2026-98432.sysctl", share / "cve-2026-98432.sysctl")
    shutil.copy(SRC / "tmux.conf", share / "tmux.conf")
    # The pinned local-webhook the profile ships (issue #425), and the pin it
    # came from. A box needs no webhook config because these are here — so a
    # fake profile without them would test the pre-#425 world.
    (share / "local-webhook").mkdir()
    (share / "local-webhook" / "webhook.py").write_text(
        "#!/usr/bin/env python3\n# stand-in for the pinned local-webhook\n")
    (share / "local-webhook" / "pin.json").write_text(json.dumps({
        "repo": "defangdevs/local-channels",
        "rev": "f" * 40,
        "sha256": "sha256-" + "A" * 43 + "=",
    }) + "\n")
    (prof / "libexec" / "agent-box").mkdir(parents=True)
    shutil.copy(SRC / "password-helper.py",
                prof / "libexec" / "agent-box" / "password-helper.py")
    return prof


def render(tmp, config):
    """Run `agentbox apply --root`, then normalize the paths that move.

    The profile lives in a temp dir, and so does nothing else — except the
    config path, which agent-box-update.service's ExecStart now carries so
    an update re-applies the same config (and which is tests/native/
    config.json or .yaml here, i.e. a checkout-dependent absolute path).
    Both are replaced with tokens so the fixture is a property of the
    renderer rather than of where the test happened to run.
    """
    prof = build_fake_profile(tmp)
    out = Path(tmp) / "out"
    proc = subprocess.run(
        [sys.executable, str(AGENTBOX), "apply", "--config", str(config),
         "--profile", str(prof), "--root", str(out)],
        capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(
            f"agentbox apply failed ({proc.returncode}):\n{proc.stderr}")
    for path in sorted(out.rglob("*")):
        if path.is_symlink():
            # A link into the profile is as much a rendered decision as a
            # file is (the fail2ban jail's action.d, issue #394), so it is
            # normalized and fixed the same way rather than left as a path
            # that only existed inside one test run.
            target = (os.readlink(path)
                      .replace(str(prof), "@PROFILE@")
                      .replace(str(config), "@CONFIG@"))
            if target != os.readlink(path):
                path.unlink()
                os.symlink(target, path)
            continue
        if path.is_file():
            text = (path.read_text()
                    .replace(str(prof), "@PROFILE@")
                    .replace(str(config), "@CONFIG@"))
            # Read-only assets (the verbatim units, 0444) have to be made
            # writable for the normalization pass, then set back — the mode
            # is part of what the fixture locks.
            mode = path.stat().st_mode & 0o7777
            os.chmod(path, 0o644)
            path.write_text(text)
            os.chmod(path, mode)
    return out


def tree_manifest(root):
    """path -> text."""
    manifest = {}
    for path in sorted(Path(root).rglob("*")):
        if path.is_symlink():
            # Recorded as its own kind of entry: a link that silently
            # became a file (or moved) has to show up in the fixture diff
            # like any other change to what the box gets.
            manifest[path.relative_to(root).as_posix()] = (
                "symlink -> " + os.readlink(path))
        elif path.is_file():
            manifest[path.relative_to(root).as_posix()] = path.read_text()
    return manifest


def tree_modes(root):
    """path -> mode string, read from the render (never from the fixture)."""
    return {
        path.relative_to(root).as_posix(): oct(path.stat().st_mode & 0o7777)
        for path in sorted(Path(root).rglob("*"))
        if path.is_file() and not path.is_symlink()
    }


class RenderTest(unittest.TestCase):
    def test_reboot_helper_pin_units_survive_word_splitting(self):
        # PR #1055 KVM test: an unquoted Environment= value is split at
        # spaces by systemd, and the helper then saw only caddy.service.
        import shlex
        text = (FIXTURE / "etc/systemd/system/agent-box-reboot-helper.service"
                ).read_text()
        env = {}
        for line in text.splitlines():
            if line.startswith("Environment="):
                for word in shlex.split(line[len("Environment="):]):
                    key, _, value = word.partition("=")
                    env[key] = value
        self.assertEqual(env.get("AGENT_BOX_REBOOT_PIN_UNITS", "").split(),
                         ["caddy.service", "agent-box-settings@agent.service"])
        self.assertIn("Wants=agent-box-settings@agent.service", text)

    def test_tls_policy_reaches_socket_and_timer_services_and_keeps_ownership(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = render(tmp, CONFIG_JSON)
            unit_root = out / "etc/systemd/system"
            for name in ["agent-box-settings@agent.service", "agent-box-update.service",
                         "agent-box-webhook@agent.service", "agent-box@agent.service",
                         "caddy.service", "nix-daemon.service"]:
                self.assertIn("EnvironmentFile=/etc/agent-box/tls.env",
                              (unit_root / (name + ".d") / "05-tls.conf").read_text())
            env = (out / "etc/agent-box/tls.env").read_text()
            self.assertIn("NODE_OPTIONS=--use-openssl-ca", env)
            self.assertIn("SSL_CERT_DIR=@PROFILE@/etc/agent-box/empty-ca-dir", env)
            wrapper = (out / "usr/local/bin/agent-box-session").read_text()
            self.assertIn("export NODE_OPTIONS=--use-openssl-ca", wrapper)
            self.assertTrue(load_agentbox().generated_by_us(out / "usr/local/bin/agent-box-session"))
            # Byte-for-byte unit copies remain recognizable by feature-off cleanup.
            shared = (out / "etc/systemd/system/agent-box-settings@.service").read_text()
            self.assertEqual(shared, (SRC / "units/agent-box-settings@.service").read_text())

    def test_private_ip_uses_internal_ca(self):
        # A Tailscale/Headscale or LAN address cannot get a public cert, and
        # Caddy rejects an ACME policy for it, so it must use `tls internal`
        # while keeping default_sni (clients connecting by IP send no SNI).
        mod = load_agentbox()
        for addr, private in [("100.64.0.13", True), ("100.127.255.1", True),
                              ("10.0.0.5", True), ("172.16.0.1", True),
                              ("172.31.255.1", True), ("192.168.1.10", True),
                              ("127.0.0.1", True), ("169.254.1.1", True),
                              ("100.63.255.255", False), ("100.128.0.1", False),
                              ("172.15.0.1", False), ("172.32.0.1", False),
                              ("203.0.113.7", False), ("8.8.8.8", False)]:
            self.assertEqual(
                mod.private_ipv4(ipaddress.ip_address(addr)), private, addr)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            cfg.write_text(json.dumps({
                "domain": "100.64.0.13",
                "web": {"enable": True},
                "users": {"agent": {"root": True}},
            }))
            caddyfile = (render(tmp, cfg) / "etc/agent-box/Caddyfile").read_text()
            self.assertIn("default_sni 100.64.0.13", caddyfile)
            site = caddyfile.split("\n100.64.0.13 {", 1)[1].split("\n}", 1)[0]
            self.assertIn("import internal_ca", site)
            self.assertNotIn("import acme_", site)

    def test_ip_certificate_and_optional_dns_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            cfg.write_text(json.dumps({
                "domain": "203.0.113.7",
                "web": {
                    "enable": True,
                    "aliases": [
                        "203-0-113-7.sslip.io",
                        "203-0-113-7.defangstation.com",
                    ],
                },
                "users": {"agent": {"root": True}},
            }))
            caddyfile = (render(tmp, cfg) / "etc/agent-box/Caddyfile").read_text()
            self.assertIn("default_sni 203.0.113.7", caddyfile)
            self.assertIn("203.0.113.7 {", caddyfile)
            self.assertIn("import acme_ip_shortlived", caddyfile)
            self.assertIn("profile shortlived", caddyfile)
            self.assertIn("203-0-113-7.sslip.io {", caddyfile)
            self.assertIn("203-0-113-7.defangstation.com {", caddyfile)
            self.assertIn("on_demand", caddyfile)
            self.assertIn("redir https://203.0.113.7{uri} permanent", caddyfile)
            # A sender does not follow a redirect, so every alias serves the
            # webhook route itself; only the rest redirects, and that
            # redirect is its own `handle` because `redir` outranks `handle`.
            for alias in ("203-0-113-7.sslip.io",
                          "203-0-113-7.defangstation.com"):
                block = caddyfile.split(f"\n{alias} {{", 1)[1].split("\n}", 1)[0]
                self.assertLess(block.index("handle /agent/webhook/*"),
                                block.index("redir https://203.0.113.7"))
                self.assertIn("reverse_proxy unix//run/agent-box-webhook/",
                              block)
                self.assertIn("  handle {\n    redir", block)
                # An alias must never serve a route that reads or sets the
                # login cookie: one cookie, one origin (#815). Only the
                # unauthenticated webhook proxy and the redirect may live
                # here, so no auth directive, no cookie, and no proxy to any
                # socket but the webhook receiver's.
                code = "\n".join(line for line in block.splitlines()
                                 if not line.lstrip().startswith("#"))
                for banned in ("cookie", "basic_auth", "forward_auth",
                               "@sess", "settings", "ttyd", "downloads"):
                    self.assertNotIn(banned, code.lower())
                for line in code.splitlines():
                    if "reverse_proxy" in line:
                        self.assertIn("unix//run/agent-box-webhook/", line)

            no_alias = Path(tmp) / "no-alias"
            no_alias.mkdir()
            cfg = no_alias / "config.json"
            cfg.write_text(json.dumps({
                "domain": "203.0.113.7",
                "web": {"enable": True},
                "users": {"agent": {"root": True}},
            }))
            without_alias = (render(no_alias, cfg) / "etc/agent-box/Caddyfile").read_text()
            self.assertNotIn("203-0-113-7.sslip.io", without_alias)

    def test_matches_committed_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = render(tmp, CONFIG_JSON)
            got = tree_manifest(out)
            modes = tree_modes(out)
        want = tree_manifest(FIXTURE)
        self.assertEqual(json.loads(MODES.read_text()), modes,
                         "a rendered file's mode changed — regenerate with "
                         "`python3 tests/test_agentbox.py --update`")
        self.assertEqual(
            sorted(want), sorted(got),
            "the set of rendered files changed — regenerate with "
            "`python3 tests/test_agentbox.py --update` and review the diff")
        for rel in sorted(want):
            self.assertEqual(want[rel], got[rel], f"{rel} changed")

    def test_yaml_and_json_agree(self):
        """The two config dialects must describe the same box."""
        try:
            import yaml  # noqa: F401
        except ImportError:
            self.skipTest("PyYAML not importable")
        with tempfile.TemporaryDirectory() as tmp:
            from_json = tree_manifest(render(tmp, CONFIG_JSON))
        with tempfile.TemporaryDirectory() as tmp:
            from_yaml = tree_manifest(render(tmp, CONFIG_YAML))
        self.assertEqual(from_json, from_yaml)

    def test_apply_is_idempotent(self):
        """A second apply over the same tree must report no changes."""
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "out"
            args = [sys.executable, str(AGENTBOX), "apply",
                    "--config", str(CONFIG_JSON), "--profile", str(prof),
                    "--root", str(out)]
            subprocess.run(args, check=True, capture_output=True, text=True)
            second = subprocess.run(args + ["--dry-run"], check=True,
                                    capture_output=True, text=True)
            self.assertNotIn("would write", second.stdout,
                             "a re-apply wanted to rewrite files:\n"
                             + second.stdout)

    def test_first_boot_carries_a_derived_label_to_the_resolved_domain(self):
        """A derived host label must move with an auto-resolved domain.

        host_label defaults from domain at spec-build time, but first_boot
        resolves an "auto" domain AFTER the spec is built. Leaving the label
        frozen ships the placeholder into the pointer seeded once into $HOME
        (~/AGENTS.md), which then reads "agent@auto" forever — the /etc
        pointer is re-rendered on the next apply, but the supervisor seeds
        the $HOME copy exactly once.
        """
        mod = load_agentbox()
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            cfg = Path(tmp) / "config.json"
            cfg.write_text(json.dumps(
                {"domain": "auto", "users": {"agent": {}}}))
            spec = mod.Spec(json.loads(cfg.read_text()), prof)
            self.assertEqual("auto", spec.host_label)  # frozen at build time
            args = type("A", (), {"settle_delay": 0, "config": str(cfg)})()
            orig = mod.settle_public_ip
            mod.settle_public_ip = lambda **k: "203.0.113.7"
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    mod.first_boot(spec, args)
            finally:
                mod.settle_public_ip = orig
            self.assertEqual("203-0-113-7.sslip.io", spec.domain)
            self.assertEqual(spec.domain, spec.host_label,
                             "a derived label must move with the domain")
            self.assertEqual("203-0-113-7.sslip.io",
                             json.loads(cfg.read_text())["domain"])

    def test_first_boot_leaves_an_explicit_label_alone(self):
        """A hostLabel pinned in config is not a placeholder — keep it."""
        mod = load_agentbox()
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            cfg = Path(tmp) / "config.json"
            cfg.write_text(json.dumps(
                {"domain": "auto", "hostLabel": "my-box",
                 "users": {"agent": {}}}))
            spec = mod.Spec(json.loads(cfg.read_text()), prof)
            args = type("A", (), {"settle_delay": 0, "config": str(cfg)})()
            orig = mod.settle_public_ip
            mod.settle_public_ip = lambda **k: "203.0.113.7"
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    mod.first_boot(spec, args)
            finally:
                mod.settle_public_ip = orig
            self.assertEqual("my-box", spec.host_label)
            self.assertEqual("203-0-113-7.sslip.io", spec.domain)

    def test_first_boot_honors_a_custom_domain_suffix(self):
        """domainSuffix (issue #647) whitelabels a self-hosted sslip.io.

        The dashed-IP encoding is unchanged; only the literal ".sslip.io"
        this used to hard-code is now the configured suffix.
        """
        mod = load_agentbox()
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            cfg = Path(tmp) / "config.json"
            cfg.write_text(json.dumps(
                {"domain": "auto", "domainSuffix": "sslip.example.com",
                 "users": {"agent": {}}}))
            spec = mod.Spec(json.loads(cfg.read_text()), prof)
            args = type("A", (), {"settle_delay": 0, "config": str(cfg)})()
            orig = mod.settle_public_ip
            mod.settle_public_ip = lambda **k: "203.0.113.7"
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    mod.first_boot(spec, args)
            finally:
                mod.settle_public_ip = orig
            self.assertEqual("203-0-113-7.sslip.example.com", spec.domain)
            self.assertEqual(spec.domain, spec.host_label,
                             "a derived label must move with the domain")
            self.assertEqual("203-0-113-7.sslip.example.com",
                             json.loads(cfg.read_text())["domain"])

    def test_first_boot_derives_domain_aliases_from_suffix_list(self):
        mod = load_agentbox()
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            cfg = Path(tmp) / "config.json"
            cfg.write_text(json.dumps({
                "domain": "auto",
                "domainSuffixes": ["sslip.io", "defangstation.com"],
                "users": {"agent": {}},
            }))
            spec = mod.Spec(json.loads(cfg.read_text()), prof)
            args = type("A", (), {"settle_delay": 0, "config": str(cfg)})()
            orig = mod.settle_public_ip
            mod.settle_public_ip = lambda **k: "203.0.113.7"
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    mod.first_boot(spec, args)
            finally:
                mod.settle_public_ip = orig
            self.assertEqual("203-0-113-7.sslip.io", spec.domain)
            self.assertEqual(
                ["203-0-113-7.defangstation.com"], spec.web_aliases)

            # A later ordinary apply reconstructs the aliases from the
            # persisted primary name and the retained suffix list.
            reapplied = mod.Spec(json.loads(cfg.read_text()), prof)
            self.assertEqual(spec.web_aliases, reapplied.web_aliases)

    def test_domain_suffix_defaults_to_sslip_io(self):
        """No domainSuffix in config.yaml must behave exactly as before."""
        mod = load_agentbox()
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            spec = mod.Spec({"domain": "auto", "users": {"agent": {}}}, prof)
            self.assertEqual("sslip.io", spec.domain_suffix)

    def test_domain_suffix_rejects_a_malformed_suffix(self):
        """A domainSuffix that is not a DNS suffix must fail BOX_SCHEMA.

        Otherwise it reaches first_boot() unvalidated, gets appended to the
        dashed public IP, and lands in the Caddyfile - "not a domain" becomes
        multiple Caddy site addresses instead of a config-time error.
        """
        mod = load_agentbox()
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            for bad in ("not a domain", "-leading-hyphen.example.com",
                        "no-dot-at-all", "trailing-dot.example.com."):
                with self.assertRaises(mod.ConfigError, msg=repr(bad)):
                    mod.Spec({"domain": "auto", "domainSuffix": bad,
                              "users": {"agent": {}}}, prof)

    def test_every_supported_harness_whatever_agents_says(self):
        """Issue #1146: `agents` is ignored. A template wrote it once into a
        root-owned file, so a new harness never reached an existing box."""
        mod = load_agentbox()
        nix = (REPO / "modules/agent-box.nix.in").read_text()
        match = re.search(r"supportedAgents = \[([^\]]*)\];", nix)
        self.assertIsNotNone(match)
        self.assertEqual(tuple(re.findall(r'"([^"]+)"', match.group(1))),
                         mod.SUPPORTED_AGENTS)
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            for data in ({}, {"agents": ["claude", "codex"]},
                         {"agents": ["claude"]}):
                spec = mod.Spec(dict(data, domain="auto",
                                     users={"agent": {}}), prof)
                self.assertEqual(list(mod.SUPPORTED_AGENTS), spec.agents)
                self.assertEqual("claude", spec.default_agent)
                self.assertTrue(spec.codex_full_access)
            with self.assertRaises(mod.ConfigError):
                mod.Spec({"domain": "auto", "users": {"agent": {"sessions": {
                    "main": {"agent": "gemini"}}}}}, prof)

    def test_domain_suffix_accepts_empty_string(self):
        """Empty is not malformed - Spec's own fallback already treats it as
        absent (see test_domain_suffix_defaults_to_sslip_io)."""
        mod = load_agentbox()
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            spec = mod.Spec(
                {"domain": "auto", "domainSuffix": "",
                 "users": {"agent": {}}}, prof)
            self.assertEqual("sslip.io", spec.domain_suffix)

    def test_rejects_bad_config(self):
        cases = [
            ({"users": {}}, "at least one user"),
            ({"defaultAgent": "opencode",
              "users": {"a": {}}}, "not a supported harness"),
            ({"users": {"a": {"root": True}, "b": {"root": True}}},
             "at most one user"),
            ({"users": {"Bad Name": {}}}, "invalid user name"),
            ({"domainSuffix": "not a domain", "users": {"a": {}}},
             "must be empty/null or a DNS suffix"),
            ({"domainSuffixes": ["not a domain"], "users": {"a": {}}},
             "domainSuffixes entries must be DNS suffixes"),
            ({"domainSuffixes": ["sslip.io", "sslip.io"],
              "users": {"a": {}}},
             "domainSuffixes must not contain duplicates"),
            ({"domain": "203.0.113.7", "web": {"alias": "203.0.113.9"},
              "users": {"a": {}}}, "web.aliases entries must be DNS names"),
            ({"web": {"alias": True}, "users": {"a": {}}},
             "web.alias must be empty/null or a DNS suffix"),
            ({"web": {"alias": 42}, "users": {"a": {}}},
             "web.alias must be empty/null or a DNS suffix"),
            ({"web": {"aliases": "example.com"}, "users": {"a": {}}},
             "web.aliases must be a list of strings"),
            ({"web": {"aliases": ["not a domain"]}, "users": {"a": {}}},
             "web.aliases entries must be DNS names with at least two labels"),
            ({"domain": "example.com", "web": {"aliases": ["example.com"]},
              "users": {"a": {}}}, "web.aliases must differ from domain"),
            ({"web": {"alias": "one.example.com",
                       "aliases": ["one.example.com"]},
              "users": {"a": {}}}, "web.aliases must not contain duplicates"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            for i, (data, expect) in enumerate(cases):
                cfg = Path(tmp) / f"bad{i}.json"
                cfg.write_text(json.dumps(data))
                proc = subprocess.run(
                    [sys.executable, str(AGENTBOX), "apply", "--config",
                     str(cfg), "--profile", str(prof), "--root",
                     str(Path(tmp) / f"o{i}")],
                    capture_output=True, text=True)
                self.assertEqual(proc.returncode, 2, proc.stdout)
                self.assertIn(expect, proc.stderr)

    def test_caddy_cannot_start_without_the_secrets_oneshot(self):
        """Reboot safety, locked as a property of the rendered units.

        /run/agent-box-web/env is on tmpfs and caddy.service reads it with an
        unprefixed EnvironmentFile=, so something has to rewrite it on every
        boot. Before agent-web-auth-secrets.service existed, only
        `apply --first-boot` did — and cloud-init runs that once, so the
        first reboot left caddy in an auto-restart loop and the box with no
        terminal, settings page or downloads. Verified on live hardware.
        """
        caddy = (FIXTURE / "etc/systemd/system/caddy.service").read_text()
        oneshot = FIXTURE / "etc/systemd/system/agent-web-auth-secrets.service"
        self.assertIn("EnvironmentFile=/run/agent-box-web/env", caddy)
        self.assertTrue(
            oneshot.exists(),
            "caddy.service requires /run/agent-box-web/env, which is on "
            "tmpfs — something must rebuild it every boot")
        unit = oneshot.read_text()
        self.assertIn("RequiredBy=caddy.service", unit)
        self.assertIn("Before=caddy.service", unit)
        self.assertIn("web-secrets", unit)

    def test_web_secrets_rebuilds_the_env_file(self):
        """`agentbox web-secrets` reprojects /run from what persisted.

        Run against a fake root: the persistent inputs are a hash file and
        (optionally) a cookie secret, and the output has to be the three
        keys the Caddyfile binds, with the algorithm sniffed from the hash
        rather than assumed.
        """
        import importlib.util
        spec = importlib.util.spec_from_loader(
            "agentbox", importlib.machinery.SourceFileLoader(
                "agentbox", str(AGENTBOX)))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod.AUTH_ENV_DIR = str(root / "run")
            mod.AUTH_ENV_FILE = str(root / "run" / "env")
            mod.COOKIE_DIR = str(root / "var")
            argon = "$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$aGFzaA"
            bcrypt = "$2a$14$abcdefghijklmnopqrstuv"
            for name, hashed in (("agent", argon), ("web-two", bcrypt)):
                (root / f"{name}.hash").write_text(hashed + "\n")
            users = [(n, str(root / f"{n}.hash"))
                     for n in ("agent", "web-two")]
            mod.write_auth_env(users)
            env = dict(
                line.split("=", 1)
                for line in Path(mod.AUTH_ENV_FILE).read_text().splitlines())
            self.assertEqual(env["WEB_PASSWORD_HASH_AGENT"], argon)
            self.assertEqual(env["WEB_PASSWORD_ALGORITHM_AGENT"], "argon2id")
            # "-" is not legal in an env var name; it becomes "_".
            self.assertEqual(env["WEB_PASSWORD_ALGORITHM_WEB_TWO"], "bcrypt")
            self.assertEqual(len(env["WEB_COOKIE_SECRET_AGENT"]), 64)
            self.assertEqual(oct(Path(mod.AUTH_ENV_FILE).stat().st_mode
                                 & 0o777), "0o640")

            # A cookie secret is minted once and then kept: rotating it on
            # every boot would sign every viewer out at each reboot.
            first = env["WEB_COOKIE_SECRET_AGENT"]
            mod.write_auth_env(users)
            again = dict(
                line.split("=", 1)
                for line in Path(mod.AUTH_ENV_FILE).read_text().splitlines())
            self.assertEqual(first, again["WEB_COOKIE_SECRET_AGENT"])

            # An unrecognized hash is refused, not written out as if caddy
            # could use it.
            (root / "agent.hash").write_text("plaintext-oops\n")
            with self.assertRaises(mod.ConfigError):
                mod.write_auth_env(users)

    def test_instances_come_back_after_a_reboot(self):
        """The %i instances must be wanted by a target, not just started.

        They carry no [Install] section, so `systemctl enable` does nothing
        for them: on the live box every instance ran until the reboot and
        then never came back — caddy alone, / answering 502, no terminal and
        no agent session. Enablement therefore has to be a Wants= on the
        target, the same mechanism the NixOS backend uses.
        """
        mu = (FIXTURE / "etc/systemd/system/multi-user.target.d"
                        "/10-agent-box.conf").read_text()
        sk = (FIXTURE / "etc/systemd/system/sockets.target.d"
                        "/10-agent-box.conf").read_text()
        for user in ("agent", "robot"):
            self.assertIn(f"Wants=agent-box@{user}.service", mu)
            self.assertIn(f"Wants=agent-web-terminal@{user}.service", mu)
            self.assertIn(f"Wants=agent-box-settings@{user}.service", mu)
            self.assertIn(f"Wants=agent-box-settings@{user}.socket", sk)
        # Every template instance the renderer starts must also be named in
        # one of the two drop-ins, or it is a unit that does not survive a
        # reboot.
        wanted = set()
        for text in (mu, sk):
            for line in text.splitlines():
                if line.startswith("Wants="):
                    wanted.add(line.split("=", 1)[1].strip())
        for unit in self._rendered_units():
            if "@" in unit:
                self.assertIn(
                    unit, wanted,
                    f"{unit} is started by apply but nothing wants it at "
                    "boot — it would vanish on the first reboot")

    def _rendered_units(self):
        """The unit list `apply` would act on, for this fixture's config."""
        import importlib.util
        spec = importlib.util.spec_from_loader(
            "agentbox", importlib.machinery.SourceFileLoader(
                "agentbox", str(AGENTBOX)))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            spec_obj = mod.Spec(json.loads(CONFIG_JSON.read_text()), prof)
            rend = mod.Renderer(spec_obj, prof, root=Path(tmp) / "o")
            return list(rend.render().units)

    def test_the_shipped_guide_describes_THIS_host(self):
        """The guide is shared; the host it describes is not.

        Both backends install the same default-agents.md and bind
        @HOST_SECTION@ to their own half — NixOS on the module side, a
        distro box with agent-box in a Nix profile here. Shipping the NixOS
        text on a native box is not a cosmetic slip: an agent that believes
        it runs NixOS reaches for nixos-rebuild, reads /etc/nixos, and
        mistakes what it is able to change.
        """
        guide = (FIXTURE / "etc/agent-box-guides/AGENTS.agent.md").read_text()
        self.assertIn("Your host: a distro box", guide)
        self.assertNotIn("NixOS host", guide)
        self.assertNotIn("nixos-rebuild", guide)
        # An unbound token ships as literal "@NAME@" in the text an agent
        # reads — which is exactly how @WEBHOOK_SECTION@ shipped before the
        # native side ever bound it.
        leaked = re.findall(r"@[A-Z][A-Z_]*@", guide)
        self.assertEqual([], leaked, f"unbound guide token(s): {leaked}")

    def test_the_always_loaded_guide_fits_every_harness(self):
        """Issue #1150: agy loads at most 24 KB of ~/.gemini/GEMINI.md and
        Codex 32 KiB of an AGENTS.md, and both link to this file. At 71 KB
        agy saw about a third of it. Detail lives in topic files the guide
        names by path; 20,000 bytes leaves room for a deployment's notes."""
        guide = (FIXTURE / "etc/agent-box-guides/AGENTS.agent.md").read_bytes()
        self.assertLessEqual(len(guide), 20000)
        topics = FIXTURE / "etc/agent-box-guides/topics"
        shipped = {p.name for p in topics.glob("*.md")}
        self.assertEqual({p.name for p in (SRC / "guide-topics").glob("*.md")},
                         shipped)
        text = guide.decode()
        named = set(re.findall(r"`(?:/etc/agent-box-guides/)?(?:topics/)?"
                               r"([a-z-]+\.md)`", text))
        named -= {"AGENTS.md", "GEMINI.md"}
        self.assertTrue(named)
        self.assertEqual(set(), named - shipped,
                         "the guide names a topic file that is not shipped")
        self.assertEqual(set(), shipped - named,
                         "a topic file is shipped but the guide never names it")

    def test_the_deployment_notes_reach_the_guide(self):
        """A template writes its AgentsMd text to AGENTS.stack.md at first
        boot. Nothing loaded that file, so no agent ever read it (#1150)."""
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            stack = out / "etc/agent-box-guides/AGENTS.stack.md"
            stack.parent.mkdir(parents=True)
            stack.write_text("## This Station\n\n- Provisioned as Test.\n")
            prof = build_fake_profile(tmp)
            proc = subprocess.run(
                [sys.executable, str(AGENTBOX), "apply", "--config",
                 str(CONFIG_JSON), "--profile", str(prof), "--root", str(out)],
                capture_output=True, text=True)
            self.assertEqual(0, proc.returncode, proc.stderr)
            guide = (out / "etc/agent-box-guides/AGENTS.agent.md").read_text()
            self.assertTrue(guide.endswith("## This Station\n\n"
                                           "- Provisioned as Test.\n"))

    def test_webhooks_need_no_config_at_all(self):
        """A box with no `webhook:` key still gets webhooks (issue #425).

        The Lightsail template writes exactly such a config, and
        webhook_enable used to be `bool(repo and script)` — both
        hand-declared — so every box it launched had the receiver, the
        Caddy route, the CLI and the whole settings panel silently absent,
        while the NixOS template (webhook.enable default true) had them.

        The profile now ships the pinned script and its pin, so both values
        have a source. What must NOT come back is a path from the config
        that nothing installs: the rendered script is the profile's own.
        """
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "bare.json"
            cfg.write_text(json.dumps({
                "domain": "bare.example.org",
                "agents": ["claude"],
                "web": {"enable": True},
                "users": {"agent": {"root": True}},
            }) + "\n")
            out = render(tmp, cfg)
            units = out / "etc" / "systemd" / "system"
            assert (units / "agent-box-webhook@agent.service.d").is_dir(), \
                "no receiver drop-in: webhooks off on a config that says nothing"
            settings = (units / "agent-box-settings@agent.service.d"
                        / "10-host.conf").read_text()
            want = ('Environment="AGENT_BOX_WEBHOOK_SCRIPT=@PROFILE@'
                    '/share/agent-box/local-webhook/webhook.py"')
            assert want in settings, settings
            env = (out / "etc" / "agent-box" / "units"
                   / "agent-box-settings-agent.env").read_text()
            assert "AGENT_BOX_WEBHOOK_STATE_DIR=" in env, env
            # The marketplace repo the supervisor pins claude's plugin to
            # comes from the pin beside the script, not from a config key.
            agent_unit = (units / "agent-box@agent.service.d"
                          / "10-host.conf").read_text()
            assert ("AGENT_BOX_WEBHOOK_REPO=defangdevs/local-channels"
                    in agent_unit), agent_unit

    def test_webhooks_can_still_be_turned_off(self):
        """`webhook.enable = false` is the opt-out, matching the module."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "off.json"
            cfg.write_text(json.dumps({
                "domain": "off.example.org",
                "agents": ["claude"],
                "web": {"enable": True},
                "webhook": {"enable": False},
                "users": {"agent": {"root": True}},
            }) + "\n")
            out = render(tmp, cfg)
            units = out / "etc" / "systemd" / "system"
            assert not (units / "agent-box-webhook@agent.service.d").exists(), \
                "webhook.enable = false still rendered the receiver"
            settings = (units / "agent-box-settings@agent.service.d"
                        / "10-host.conf").read_text()
            assert "AGENT_BOX_WEBHOOK_SCRIPT" not in settings, settings

    def test_web_off_takes_webhooks_with_it(self):
        """web.enable = false must gate webhook_enable too (CodeRabbit
        finding on PR #431): the receiver, CLI and settings panel are all
        native-web features, so `_webhook_enable` alone is not enough."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "noweb.json"
            cfg.write_text(json.dumps({
                "domain": "noweb.example.org",
                "agents": ["claude"],
                "web": {"enable": False},
                "users": {"agent": {"root": True}},
            }) + "\n")
            out = render(tmp, cfg)
            units = out / "etc" / "systemd" / "system"
            assert not (units / "agent-box-webhook@agent.service.d").exists(), \
                "web.enable = false still rendered the webhook receiver"

    def test_a_quoted_false_does_not_turn_webhooks_loose(self):
        """`bool("false")` is `True` — same trap as codexFullAccess
        (issue #404 review), now caught for webhook.enable too
        (CodeRabbit finding on PR #431). null is kept meaning off."""
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            for bad in ("false", "true", 0, 1, [], {}):
                config["webhook"] = {"enable": bad}
                with self.assertRaises(mod.ConfigError):
                    mod.Spec(config, prof)
            for ok in (True, False, None):
                config["webhook"] = {"enable": ok}
                mod.Spec(config, prof)  # must not raise
            config["webhook"] = {"enable": None}
            spec = mod.Spec(config, prof)
            self.assertFalse(spec.webhook_enable)

    def test_a_quoted_false_does_not_turn_the_web_front_door_loose(self):
        """Same trap, same fix, for `web.enable` (CodeRabbit finding on PR
        #431): it now gates webhook_enable too, so a stringly-typed
        "false" must not slip past bool() and enable both."""
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            for bad in ("false", "true", 0, 1, [], {}):
                config["web"] = {"enable": bad}
                with self.assertRaises(mod.ConfigError):
                    mod.Spec(config, prof)
            for ok in (True, False, None):
                config["web"] = {"enable": ok}
                mod.Spec(config, prof)  # must not raise
            config["web"] = {"enable": None}
            spec = mod.Spec(config, prof)
            self.assertFalse(spec.web_enable)
            self.assertFalse(spec.webhook_enable)

    def test_the_store_has_a_janitor(self):
        """Issue #394: a full root wedges the box — no journal, no profile
        swap, no working agent — and on a native box nobody is around to
        run nix-collect-garbage by hand. The NixOS deployments get this
        from their host config; here the renderer owns it, so assert the
        three pieces exist rather than trusting the byte fixture, which a
        --update would happily regenerate without them.
        """
        units = FIXTURE / "etc/systemd/system"
        timer = (units / "agent-box-nix-gc.timer").read_text()
        self.assertIn("OnCalendar=daily", timer)
        # A box that was off at the scheduled hour must still collect:
        # stop/start and Spot boxes are off a lot.
        self.assertIn("Persistent=true", timer)
        self.assertIn("WantedBy=timers.target", timer)
        service = (units / "agent-box-nix-gc.service").read_text()
        # The runtime profile is kept by COUNT: an age rule leaves a box
        # that has not updated in a week with no previous release to roll
        # back to. nix-collect-garbage must not carry its own age rule, or
        # it deletes those generations by age again.
        self.assertIn("--delete-generations +3", service)
        self.assertRegex(
            service, r"(?m)^ExecStart=\S*nix-collect-garbage$")
        self.assertNotIn("--delete-older-than", service)
        # The prune comes first so the collection sees the freed roots.
        self.assertLess(service.index("--delete-generations +3"),
                        service.index("nix-collect-garbage"))
        # nix is NOT in the runtime profile — it comes from the Determinate
        # installer's default profile — and a unit inherits no PATH.
        self.assertIn("/nix/var/nix/profiles/default/bin/nix-collect-garbage",
                      service)
        journald = (FIXTURE / "etc/systemd/journald.conf.d/agent-box.conf")
        self.assertIn("SystemMaxUse=200M", journald.read_text())
        nixconf = (FIXTURE / "etc/nix/nix.custom.conf").read_text()
        self.assertIn("min-free = 1073741824", nixconf)
        self.assertIn("max-free = 5368709120", nixconf)

    def test_nixpkgs_registry_follows_the_box_pin(self):
        """`nixpkgs#` must name the jitNixpkgs pin, not the global
        registry's moving target, so a user install lands on the revision
        the harnesses use and that the binary cache has built."""
        reg = json.loads((FIXTURE / "etc/nix/registry.json").read_text())
        self.assertEqual(2, reg["version"])
        entry = reg["flakes"][0]
        self.assertEqual({"type": "indirect", "id": "nixpkgs"}, entry["from"])
        self.assertEqual("tarball", entry["to"]["type"])
        # The fixture renders with no pin file under its root, so the pin
        # is the channel default - the same URL jitNixpkgs falls back to.
        self.assertEqual(load_agentbox().CHANNEL_NIXPKGS, entry["to"]["url"])

    def _render_registry(self, existing=None, stamp=None, config=None,
                         prepare=None):
        """Render against a root holding `existing` as the registry and
        `stamp` as agent-box's record of its last write. Returns the parsed
        registry it would write (None for none), the notes, the out root
        and the tree."""
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "out"
            (out / "etc/nix").mkdir(parents=True)
            (out / "etc/agent-box").mkdir(parents=True)
            reg = out / "etc/nix/registry.json"
            if existing is not None:
                (reg.write_bytes if isinstance(existing, bytes)
                 else reg.write_text)(existing)
            if stamp is not None:
                (out / "etc/agent-box/nix-registry-nixpkgs.json").write_text(
                    json.dumps(stamp))
            if prepare:
                prepare(out)
            mod = load_agentbox()
            data = json.loads(CONFIG_JSON.read_text())
            data.update(config or {})
            rend = mod.Renderer(mod.Spec(data, prof), prof, root=out)
            tree = rend.render()
            target = reg.resolve() if reg.is_symlink() else reg
            written = tree.files.get(str(target))
            return ((json.loads(written[0]) if written else None),
                    rend.notes, written, tree, out)

    @staticmethod
    def _pin(url):
        return {"from": {"type": "indirect", "id": "nixpkgs"},
                "to": {"type": "tarball", "url": url}}

    OLD = ("https://releases.nixos.org/nixos/unstable/old/nixexprs.tar.xz")

    def test_a_registry_keeps_other_entries_and_moves_our_pin(self):
        other = {"from": {"type": "indirect", "id": "mine"},
                 "to": {"type": "github", "owner": "o", "repo": "r"}}
        stale = self._pin(self.OLD)
        reg, *_ = self._render_registry(
            json.dumps({"version": 2, "flakes": [other, stale]}),
            stamp=stale["to"])
        self.assertIn(other, reg["flakes"], "dropped somebody else's entry")
        pins = [f for f in reg["flakes"] if f["from"].get("id") == "nixpkgs"]
        self.assertEqual(1, len(pins), "left the stale pin beside the new one")
        self.assertNotEqual(stale["to"], pins[0]["to"])

    def test_an_explicit_jit_pin_reaches_the_registry(self):
        """A renderer that hardcoded the channel URL would pass the fixture
        test; this one would not."""
        url = "https://example.org/nixpkgs/pinned.tar.gz"
        reg, *_ = self._render_registry(config={"jitNixpkgs": url})
        self.assertEqual({"type": "tarball", "url": url},
                         reg["flakes"][0]["to"])

    def test_a_pin_agent_box_wrote_moves_whatever_its_host(self):
        """Ownership is the record, not the URL's host: pin A on a host that
        is not nixos.org is still ours, and moves to pin B."""
        a = "https://example.org/a.tar.gz"
        b = "https://example.org/b.tar.gz"
        reg, *_ = self._render_registry(
            json.dumps({"version": 2, "flakes": [self._pin(a)]}),
            stamp={"type": "tarball", "url": a}, config={"jitNixpkgs": b})
        self.assertEqual(b, reg["flakes"][0]["to"]["url"])

    def test_an_operator_nixpkgs_mapping_is_left_alone(self):
        """Even one on releases.nixos.org: with no record that agent-box
        wrote it, it is an operator's choice."""
        for to in ({"type": "github", "owner": "NixOS", "repo": "nixpkgs",
                    "ref": "nixos-25.11"},
                   {"type": "tarball", "url": self.OLD}):
            with self.subTest(to=to):
                theirs = {"version": 2, "flakes": [
                    {"from": {"type": "indirect", "id": "nixpkgs"},
                     "to": to}]}
                reg, notes, *_ = self._render_registry(json.dumps(theirs))
                self.assertIsNone(reg, "overruled an operator's mapping")
                self.assertTrue(any("registry.json" in n for n in notes),
                                "skipped the pin without saying so")

    def test_an_operator_edit_after_our_write_is_left_alone(self):
        mine = {"type": "tarball", "url": self.OLD}
        theirs = {"type": "github", "owner": "NixOS", "repo": "nixpkgs"}
        reg, notes, *_ = self._render_registry(
            json.dumps({"version": 2, "flakes": [
                {"from": {"type": "indirect", "id": "nixpkgs"},
                 "to": theirs}]}), stamp=mine)
        self.assertIsNone(reg)
        self.assertTrue(any("registry.json" in n for n in notes))

    def test_an_unreadable_registry_is_left_alone(self):
        for bad in ("not json", b"\xff\xfe not utf-8",
                    json.dumps({"version": 1, "flakes": []})):
            with self.subTest(bad=bad):
                reg, notes, *_ = self._render_registry(bad)
                self.assertIsNone(reg)
                self.assertTrue(any("registry.json" in n for n in notes))

    def test_a_malformed_entry_is_kept_not_fatal(self):
        odd = {"from": None, "to": None}
        reg, *_ = self._render_registry(
            json.dumps({"version": 2, "flakes": [odd, "junk"]}))
        self.assertIn(odd, reg["flakes"])
        self.assertIn("junk", reg["flakes"])

    def test_a_non_tarball_jit_ref_leaves_the_registry(self):
        reg, notes, *_ = self._render_registry(
            config={"jitNixpkgs": "github:NixOS/nixpkgs/nixos-unstable"})
        self.assertIsNone(reg, "wrote a github: ref as a tarball URL")
        self.assertTrue(any("not an https archive" in n for n in notes))

    def test_flake_params_leave_the_url_for_attributes(self):
        reg, *_ = self._render_registry(config={"jitNixpkgs": (
            "https://example.org/n.tar.xz"
            "?narHash=sha256-a%2Bb%2Fc%3D&x=1&dir=sub")})
        self.assertEqual(
            {"type": "tarball", "url": "https://example.org/n.tar.xz?x=1",
             "narHash": "sha256-a+b/c=", "dir": "sub"},
            reg["flakes"][0]["to"])

    def test_a_registry_keeps_its_mode_and_symlink(self):
        def prepare(out):
            real = out / "elsewhere.json"
            real.write_text(json.dumps({"version": 2, "flakes": []}))
            real.chmod(0o600)
            reg = out / "etc/nix/registry.json"
            reg.unlink(missing_ok=True)
            reg.symlink_to(real)
        reg, _, written, tree, out = self._render_registry(prepare=prepare)
        self.assertIsNotNone(reg)
        self.assertEqual(0o600, written[1], "widened a root-only registry")
        self.assertNotIn(str(out / "etc/nix/registry.json"), tree.files,
                         "would replace the symlink with a plain file")

    def test_a_settled_registry_is_not_rewritten(self):
        reg, _, _, tree, out = self._render_registry()
        stamp = json.loads(tree.files[
            str(out / "etc/agent-box/nix-registry-nixpkgs.json")][0])
        again, notes, *_ = self._render_registry(
            json.dumps(reg, indent=2) + "\n", stamp=stamp)
        self.assertIsNone(again, "rewrote a settled registry")
        self.assertFalse([n for n in notes if "registry.json" in n])

    def test_write_if_changed_never_widens_a_temp_file(self):
        """The temp file is CREATED at the target mode, so a 0600 file is
        never readable by others, not even between the write and a chmod."""
        mod = load_agentbox()
        modes = []
        real_open = os.open

        def spy(path, flags, mode=0o777, *a, **k):
            modes.append(mode)
            return real_open(path, flags, mode, *a, **k)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "secret.json"
            with mock.patch.object(mod.os, "open", spy):
                mod.write_if_changed(target, "x\n", 0o600)
            self.assertEqual(0o600, stat.S_IMODE(target.stat().st_mode))
        self.assertEqual([0o600], modes)

    def test_rollback_puts_our_registry_pin_back(self):
        """A rolled-back update restores the pin file and re-applies with
        the OLD release, which may predate the registry - so the registry
        is moved back too, but only off the pin the failed run wrote."""
        mod = load_agentbox()
        new_pin = "https://releases.nixos.org/nixos/unstable/new/nixexprs.tar.xz"
        with tempfile.TemporaryDirectory() as tmp:
            reg = Path(tmp) / "registry.json"
            stamp = Path(tmp) / "stamp.json"
            reg.write_text(json.dumps(
                {"version": 2, "flakes": [self._pin(new_pin)]}))
            stamp.write_text(json.dumps(self._pin(new_pin)["to"]))
            with mock.patch.object(mod, "NIX_REGISTRY", str(reg)), \
                    mock.patch.object(mod, "NIX_REGISTRY_STAMP", str(stamp)):
                # Not ours to move: the registry names some other ref.
                mod.retarget_nix_registry("https://x.org/other.tar.gz",
                                          self.OLD)
                self.assertIn(new_pin, reg.read_text())
                mod.retarget_nix_registry(new_pin, self.OLD)
            back = json.loads(reg.read_text())
            self.assertEqual(self.OLD, back["flakes"][0]["to"]["url"])
            self.assertEqual(self.OLD, json.loads(stamp.read_text())["url"])

    def test_a_foreign_nix_custom_conf_keeps_its_scalars(self):
        """/etc/nix/nix.custom.conf is what Determinate tells a HUMAN to
        edit, so a value somebody set there is not ours to overrule.
        min-free is a SCALAR — nix takes the last occurrence — so appending
        ours would silently win. It is skipped, and the render says so: a
        silently skipped setting looks exactly like one that was never
        implemented.
        """
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "out"
            (out / "etc/nix").mkdir(parents=True)
            mine = "min-free = 42\n"
            (out / "etc/nix/nix.custom.conf").write_text(mine)
            mod = load_agentbox()
            spec_obj = mod.Spec(json.loads(CONFIG_JSON.read_text()), prof)
            rend = mod.Renderer(spec_obj, prof, root=out)
            tree = rend.render()
            written = tree.files[str(out / "etc/nix/nix.custom.conf")][0]
            self.assertIn(mine, written, "clobbered a human's own setting")
            self.assertEqual(1, written.count("min-free"),
                             "appended a scalar that would win by being last")
            self.assertTrue(any("min-free" in n for n in rend.notes),
                            "skipped the scalars without saying so")

    def test_a_determinate_nix_custom_conf_gets_the_scalars(self):
        """The file the Determinate installer writes is foreign but has no
        OPINION about min-free, and that is the file on essentially every
        real box (issue #467). Skipping the scalars there left every
        Lightsail and Azure box without the store-fill protection while the
        setting read as implemented. A file that names neither key gets
        them; the test above covers the file that names one.
        """
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "out"
            (out / "etc/nix").mkdir(parents=True)
            theirs = ("# Written by https://github.com/DeterminateSystems/"
                      "nix-installer.\n# The contents below are based on "
                      "options specified at installation time.\n")
            (out / "etc/nix/nix.custom.conf").write_text(theirs)
            mod = load_agentbox()
            spec_obj = mod.Spec(json.loads(CONFIG_JSON.read_text()), prof)
            rend = mod.Renderer(spec_obj, prof, root=out)
            tree = rend.render()
            written = tree.files[str(out / "etc/nix/nix.custom.conf")][0]
            self.assertIn(theirs, written, "clobbered the installer's file")
            self.assertIn("min-free = 1073741824", written)
            self.assertIn("max-free = 5368709120", written)
            self.assertIn("#467", written, "added scalars without saying who")
            self.assertFalse(
                any("left unset" in n for n in rend.notes),
                "still reporting the scalars as skipped after adding them")
            # A second apply sees its own min-free in there. It must read
            # that as "already done", not as a human's value to defer to,
            # or every later apply appends a duplicate or argues with
            # itself in the notes.
            (out / "etc/nix/nix.custom.conf").write_text(written)
            again = mod.Renderer(spec_obj, prof, root=out)
            again.render()
            self.assertNotIn(str(out / "etc/nix/nix.custom.conf"),
                             again.render().files, "rewrote a settled file")
            self.assertFalse([n for n in again.notes if "min-free" in n],
                             "re-reported its own block as somebody else's")

    def test_a_foreign_nix_custom_conf_still_gets_the_defang_cache(self):
        """The substituter is ADDITIVE, so unlike the scalars above it can
        be added to a file we do not own without taking anything away.

        It has to be. The Determinate installer writes this file on
        essentially every box, so the foreign path is the NORMAL one — a
        substituter that only landed on a file agentbox owns would never
        reach a real box, and every Defang card would compile ~100 MB of Go
        instead of fetching it (issues #461, #373).
        """
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "out"
            (out / "etc/nix").mkdir(parents=True)
            theirs = "# Written by the Determinate installer\nmax-jobs = 2\n"
            conf = out / "etc/nix/nix.custom.conf"
            conf.write_text(theirs)
            mod = load_agentbox()
            spec_obj = mod.Spec(json.loads(CONFIG_JSON.read_text()), prof)
            rend = mod.Renderer(spec_obj, prof, root=out)
            written = rend.render().files[str(conf)][0]
            self.assertIn("max-jobs = 2", written)
            self.assertIn("extra-substituters = https://defanglabs.cachix.org",
                          written)
            # Idempotent: a second apply must not stack the block up again.
            conf.write_text(written)
            again = mod.Renderer(spec_obj, prof, root=out).render()
            self.assertNotIn(str(conf), again.files,
                             "appended the substituter a second time")

    def test_a_symlinked_nix_custom_conf_keeps_the_symlink(self):
        """/etc/nix/nix.custom.conf can itself be a symlink to a file some
        other config tool manages (CodeRabbit review, PR #738) — appending
        must write through the link, not replace it with a plain file, or
        the operator's tool stops seeing the config it thinks it owns.
        """
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "out"
            (out / "etc/nix").mkdir(parents=True)
            real = out / "etc/nix/real-nix.conf"
            theirs = "# managed elsewhere\nmax-jobs = 2\n"
            real.write_text(theirs)
            conf = out / "etc/nix/nix.custom.conf"
            conf.symlink_to("real-nix.conf")
            mod = load_agentbox()
            spec_obj = mod.Spec(json.loads(CONFIG_JSON.read_text()), prof)
            rend = mod.Renderer(spec_obj, prof, root=out)
            tree = rend.render()
            self.assertNotIn(str(conf), tree.files,
                             "queued a rewrite at the symlink itself")
            written = tree.files[str(real)][0]
            self.assertIn(theirs, written, "clobbered the managed file")
            self.assertIn("min-free = 1073741824", written)

    def test_a_foreign_nix_custom_conf_keeps_its_mode(self):
        """A root-owned nix.custom.conf can carry access-tokens and be
        mode 0600 (CodeRabbit review, PR #738, CWE-732) — appending must
        not fall back to the 0644 every generated file here otherwise gets.
        """
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "out"
            (out / "etc/nix").mkdir(parents=True)
            conf = out / "etc/nix/nix.custom.conf"
            conf.write_text("# theirs\nmax-jobs = 2\n")
            conf.chmod(0o600)
            mod = load_agentbox()
            spec_obj = mod.Spec(json.loads(CONFIG_JSON.read_text()), prof)
            rend = mod.Renderer(spec_obj, prof, root=out)
            tree = rend.render()
            self.assertEqual(0o600, tree.files[str(conf)][1],
                             "widened a foreign file's mode to the default")

    def test_a_half_configured_defang_cache_is_completed(self):
        """A substituter without its public key is REFUSED by nix, which
        falls back to building — the ~100 MB compile the cache exists to
        avoid. So the two lines are probed separately: a file carrying only
        one of them looks configured to a single probe and behaves
        unconfigured in practice.
        """
        mod = load_agentbox()
        sub = "extra-substituters = https://defanglabs.cachix.org"
        key = "extra-trusted-public-keys = defanglabs.cachix.org-1:"
        for name, present, missing in (("key only", key, sub),
                                       ("substituter only", sub, key)):
            with self.subTest(name):
                with tempfile.TemporaryDirectory() as tmp:
                    prof = build_fake_profile(tmp)
                    out = Path(tmp) / "out"
                    (out / "etc/nix").mkdir(parents=True)
                    conf = out / "etc/nix/nix.custom.conf"
                    conf.write_text("# theirs\n" + present + "whatever\n")
                    spec_obj = mod.Spec(json.loads(CONFIG_JSON.read_text()),
                                        prof)
                    rend = mod.Renderer(spec_obj, prof, root=out)
                    written = rend.render().files[str(conf)][0]
                    self.assertIn(missing, written,
                                  "left the box half-configured")
                    self.assertEqual(
                        1, written.count(present),
                        "duplicated the half that was already there")

    def test_a_foreign_tmux_conf_is_left_alone(self):
        """/etc/tmux.conf is a general system file, not one of agentbox's
        own names, so a box can already have one — an administrator's own
        settings, or a distro default — before `apply` ever runs. Clobbering
        it would discard that on the very first run (CodeRabbit review,
        PR #496), so a foreign file is left in place and the render says so.
        """
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "out"
            out.mkdir(parents=True)
            theirs = "# my own tmux settings\nset -g history-limit 100000\n"
            conf = out / "etc/tmux.conf"
            conf.parent.mkdir(parents=True)
            conf.write_text(theirs)
            mod = load_agentbox()
            spec_obj = mod.Spec(json.loads(CONFIG_JSON.read_text()), prof)
            rend = mod.Renderer(spec_obj, prof, root=out)
            tree = rend.render()
            self.assertNotIn(str(conf), tree.files,
                             "clobbered a foreign /etc/tmux.conf")
            self.assertEqual(theirs, conf.read_text(),
                             "clobbered a foreign /etc/tmux.conf")
            self.assertTrue(any("tmux.conf" in n for n in rend.notes),
                            "skipped the foreign file without saying so")

    def test_a_generated_tmux_conf_is_kept_current(self):
        """Once agentbox owns the file (it carries the generated header),
        re-applying still overwrites it — the header is what proves a
        previous render, not a human, owns the content.
        """
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "out"
            out.mkdir(parents=True)
            mod = load_agentbox()
            conf = out / "etc/tmux.conf"
            conf.parent.mkdir(parents=True)
            conf.write_text(mod.GENERATED_HEADER + "set -g mouse off\n")
            spec_obj = mod.Spec(json.loads(CONFIG_JSON.read_text()), prof)
            rend = mod.Renderer(spec_obj, prof, root=out)
            written = rend.render().files[str(conf)][0]
            self.assertEqual(
                mod.GENERATED_HEADER + (SRC / "tmux.conf").read_text(),
                written)
            self.assertIn("unbind-key -T prefix s", written,
                          "web clients can still switch session (choose-tree)")

    def test_a_foreign_gitconfig_is_left_alone(self):
        """/etc/gitconfig is a general system file, not one of agentbox's
        own names, so a box can already have one — an administrator's own
        settings, or a distro default — before `apply` ever runs. Clobbering
        it would discard that on the very first run, so a foreign file is
        left in place and the render says so.
        """
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "out"
            out.mkdir(parents=True)
            theirs = "[user]\n\tname = someone\n"
            conf = out / "etc/gitconfig"
            conf.parent.mkdir(parents=True)
            conf.write_text(theirs)
            mod = load_agentbox()
            spec_obj = mod.Spec(json.loads(CONFIG_JSON.read_text()), prof)
            rend = mod.Renderer(spec_obj, prof, root=out)
            tree = rend.render()
            self.assertNotIn(str(conf), tree.files,
                             "clobbered a foreign /etc/gitconfig")
            self.assertEqual(theirs, conf.read_text(),
                             "clobbered a foreign /etc/gitconfig")
            self.assertTrue(any("gitconfig" in n for n in rend.notes),
                            "skipped the foreign file without saying so")

    def test_a_generated_gitconfig_is_kept_current(self):
        """Once agentbox owns the file (it carries the generated header),
        re-applying still overwrites it — the header is what proves a
        previous render, not a human, owns the content.
        """
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "out"
            out.mkdir(parents=True)
            mod = load_agentbox()
            conf = out / "etc/gitconfig"
            conf.parent.mkdir(parents=True)
            conf.write_text(mod.GENERATED_HEADER + "[user]\n\tname = stale\n")
            spec_obj = mod.Spec(json.loads(CONFIG_JSON.read_text()), prof)
            rend = mod.Renderer(spec_obj, prof, root=out)
            written = rend.render().files[str(conf)][0]
            self.assertIn('helper = !', written)
            self.assertNotIn("stale", written)

    def test_a_dangling_gitconfig_symlink_is_left_alone(self):
        """`Path.exists()` follows a symlink and is False for a DANGLING
        one — an administrator's own link to a not-yet-created target. That
        must not read as empty ground: without a symlink-aware check the
        foreign-file branch is skipped and the render replaces their link
        with a plain file, exactly the failure `generated_by_us` (used for
        every other rendered file) already refuses for a live symlink
        (CodeRabbit review, PR #498).
        """
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "out"
            out.mkdir(parents=True)
            conf = out / "etc/gitconfig"
            conf.parent.mkdir(parents=True)
            conf.symlink_to(out / "etc/gitconfig.d/nonexistent")
            mod = load_agentbox()
            spec_obj = mod.Spec(json.loads(CONFIG_JSON.read_text()), prof)
            rend = mod.Renderer(spec_obj, prof, root=out)
            tree = rend.render()
            self.assertNotIn(str(conf), tree.files,
                             "clobbered a dangling /etc/gitconfig symlink")
            self.assertTrue(conf.is_symlink(), "the symlink was removed")
            self.assertTrue(any("gitconfig" in n for n in rend.notes),
                            "skipped the foreign symlink without saying so")

    def test_a_dangling_tmux_conf_symlink_is_left_alone(self):
        """Same failure as the gitconfig case above, in the method it was
        first found next to: `Path.exists()` is False for a dangling
        symlink, so without a symlink-aware check the render would replace
        an administrator's own not-yet-resolved link with a plain file
        (CodeRabbit review, PR #498).
        """
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "out"
            out.mkdir(parents=True)
            conf = out / "etc/tmux.conf"
            conf.parent.mkdir(parents=True)
            conf.symlink_to(out / "etc/tmux.conf.d/nonexistent")
            mod = load_agentbox()
            spec_obj = mod.Spec(json.loads(CONFIG_JSON.read_text()), prof)
            rend = mod.Renderer(spec_obj, prof, root=out)
            tree = rend.render()
            self.assertNotIn(str(conf), tree.files,
                             "clobbered a dangling /etc/tmux.conf symlink")
            self.assertTrue(conf.is_symlink(), "the symlink was removed")
            self.assertTrue(any("tmux.conf" in n for n in rend.notes),
                            "skipped the foreign symlink without saying so")

    def test_an_empty_config_file_is_not_foreign(self):
        """`path.exists()` is true for an EMPTY regular file, but it never
        carries our header — so treating "exists and not ours" as foreign
        would leave a zero-byte /etc/tmux.conf or /etc/gitconfig unconfigured
        forever, indistinguishable from an administrator's real file. An
        empty file has no content to lose, so it is empty ground, the same
        as no file at all (CodeRabbit review, PR #498).
        """
        for name, marker in (("etc/tmux.conf", "set -g mouse on"),
                             ("etc/gitconfig", "helper = !")):
            with self.subTest(name):
                with tempfile.TemporaryDirectory() as tmp:
                    prof = build_fake_profile(tmp)
                    out = Path(tmp) / "out"
                    out.mkdir(parents=True)
                    conf = out / name
                    conf.parent.mkdir(parents=True)
                    conf.write_text("")
                    mod = load_agentbox()
                    spec_obj = mod.Spec(json.loads(CONFIG_JSON.read_text()),
                                        prof)
                    rend = mod.Renderer(spec_obj, prof, root=out)
                    written = rend.render().files[str(conf)][0]
                    self.assertIn(marker, written,
                                 "left an empty file unconfigured")

    def test_the_base_os_patches_itself_without_a_reboot(self):
        """The distro still owns its packages, but nobody here can answer
        the two questions an unattended patch run asks: may I restart this
        service, and may I reboot? Both answers are rendered, because
        leaving them to the defaults is the silent failure — an
        interactive needrestart run non-interactively (which is how
        unattended-upgrades runs it) falls back to list-only, so the patch
        lands and the vulnerable process keeps running until a reboot
        this box has no way to perform.
        """
        apt = (FIXTURE / "etc/apt/apt.conf.d/52-agent-box-unattended"
               ).read_text()
        # A box whose periodic jobs were never turned on patches nothing
        # and looks exactly like one that is up to date.
        self.assertIn('APT::Periodic::Update-Package-Lists "1";', apt)
        self.assertIn('APT::Periodic::Unattended-Upgrade "1";', apt)
        self.assertIn('Unattended-Upgrade::Automatic-Reboot "false";', apt)
        # Which pockets count as security pockets is the distro's call,
        # and an apt list assignment APPENDS — restating it here could
        # only duplicate the distro's list or, with a #clear, narrow it.
        self.assertNotIn("Allowed-Origins", apt)
        # `#` is a comment in apt.conf too (only #include and #clear are
        # directives), so the file keeps the header that makes it ours to
        # remove again.
        self.assertTrue(apt.startswith("# Generated by `agentbox apply`"))

        nr = (FIXTURE / "etc/needrestart/conf.d/50-agent-box.conf").read_text()
        self.assertIn("$nrconf{restart} = 'a';", nr)
        # Merged into needrestart's hash, never assigned over it: conf.d
        # is eval'd after the shipped config, so `$nrconf{override_rc} =
        # {...}` here would drop its own exclusions (dbus, the display
        # managers, the network stack) on the way past.
        self.assertIn("$nrconf{override_rc}->{qr(^agent-box@)} = 0;", nr)
        self.assertNotIn("$nrconf{override_rc} =", nr)

    def test_an_apt_run_can_never_kill_a_session(self):
        """The one unit automatic restarts must not touch.

        `agent-box@%i.service` stops with `tmux -L agent-box kill-server`,
        so needrestart deciding it is outdated because libc moved is every
        session on the box dying mid-task at whatever hour apt woke up.
        The exclusion is asserted against the unit's OWN ExecStop, so a
        future unit that stops some gentler way still has to come past
        this test.
        """
        unit = (FIXTURE / "etc/systemd/system/agent-box@.service").read_text()
        self.assertIn("ExecStop=tmux -L agent-box kill-server", unit)
        nr = (FIXTURE / "etc/needrestart/conf.d/50-agent-box.conf").read_text()
        self.assertIn("qr(^agent-box@)", nr)

    def test_the_guide_says_a_pending_reboot_is_not_the_agents_to_take(self):
        """A kernel patch only takes effect at a boot, and this box does
        not reboot itself. The guide has to name the file that says one is
        waiting AND say who can act on it — an agent that reads "reboot
        required" with no such grant otherwise goes looking for a way.
        """
        guide = (FIXTURE / "etc/agent-box-guides/AGENTS.agent.md").read_text()
        self.assertIn("/var/run/reboot-required", guide)
        self.assertIn("52-agent-box-unattended", guide)

    def test_a_reboot_time_is_the_only_way_to_get_an_automatic_reboot(self):
        """`automaticReboot: true` is unattended-upgrades' "now" — a
        reboot the moment a kernel patch lands, at an hour nobody chose.
        A deployment that wants the trade has to name the hour.
        """
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            for bad in (True, "now", "3:00", "25:00", "03:60"):
                config["osUpdates"] = {"automaticReboot": bad}
                with self.assertRaises(mod.ConfigError, msg=repr(bad)):
                    mod.Spec(config, prof)
            config["osUpdates"] = {"automaticReboot": "03:00"}
            spec = mod.Spec(config, prof)
            out = Path(tmp) / "rebooting"
            mod.Renderer(spec, prof, root=out).render()
            tree = mod.Renderer(spec, prof, root=out).render()
            apt = tree.files[str(out / "etc/apt/apt.conf.d"
                                 / "52-agent-box-unattended")][0]
            self.assertIn('Unattended-Upgrade::Automatic-Reboot "true";', apt)
            self.assertIn('Unattended-Upgrade::Automatic-Reboot-Time '
                          '"03:00";', apt)
            # An agent session IS a logged-in user, so without this the
            # reboot is skipped for as long as anyone is attached — which
            # on this box is always, making the knob look broken.
            self.assertIn('Unattended-Upgrade::Automatic-Reboot-WithUsers '
                          '"true";', apt)

    def test_a_quoted_false_does_not_decide_the_patch_policy(self):
        """The trap the other booleans here already guard: a string is
        truthy, so `enable: "false"` would render the policy the config
        was trying to turn off. A quoted value is a typo in either
        direction, and the config must not guess which.
        """
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            for bad in ("false", "true", 1):
                config["osUpdates"] = {"enable": bad}
                with self.assertRaises(mod.ConfigError, msg=repr(bad)):
                    mod.Spec(config, prof)
            # A FALSY non-mapping is the dangerous half: `osUpdates:
            # false` is the obvious way to write "off", and folding it
            # into an empty mapping (`data.get(...) or {}`) would default
            # `enable` back to true — the one spelling meaning "leave my
            # box's patching alone" turning it on. Only an absent key is
            # absent.
            for bad in ("yes", False, 0, [], ""):
                config["osUpdates"] = bad
                with self.assertRaises(mod.ConfigError, msg=repr(bad)):
                    mod.Spec(config, prof)

    def test_turning_os_updates_off_takes_the_policy_with_it(self):
        """apply never deletes what a render merely stops emitting, so
        the off switch has to name both files. Otherwise a box applied
        once with osUpdates on and then off keeps patching — and keeps
        restarting daemons — under rules its configuration no longer
        mentions. One root, two renders: two output trees cannot see it.
        """
        config = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "one-root"
            owned = [out / "etc/apt/apt.conf.d/52-agent-box-unattended",
                     out / "etc/needrestart/conf.d/50-agent-box.conf"]

            def render(enable):
                config["osUpdates"] = {"enable": enable}
                cfg = Path(tmp) / "config.json"
                cfg.write_text(json.dumps(config))
                proc = subprocess.run(
                    [sys.executable, str(AGENTBOX), "apply",
                     "--config", str(cfg), "--profile", str(prof),
                     "--root", str(out)], capture_output=True, text=True)
                self.assertEqual(0, proc.returncode, proc.stderr)

            render(True)
            for f in owned:
                self.assertTrue(f.exists(), f"{f.name} not rendered")
            render(False)
            for f in owned:
                self.assertFalse(f.exists(),
                                 f"{f.name} survived osUpdates.enable: false")

    def test_a_patch_policy_we_did_not_write_is_never_removed(self):
        """An administrator's own file at either name keeps it: the
        generated header is what makes a file ours, not the path (the
        rule remove_if_ours already enforces for every other rendered
        file).
        """
        config = json.loads(CONFIG_JSON.read_text())
        config["osUpdates"] = {"enable": False}
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "one-root"
            mine = "// mine, thanks\n"
            for rel in ("etc/apt/apt.conf.d/52-agent-box-unattended",
                        "etc/needrestart/conf.d/50-agent-box.conf"):
                (out / rel).parent.mkdir(parents=True, exist_ok=True)
                (out / rel).write_text(mine)
            cfg = Path(tmp) / "config.json"
            cfg.write_text(json.dumps(config))
            proc = subprocess.run(
                [sys.executable, str(AGENTBOX), "apply",
                 "--config", str(cfg), "--profile", str(prof),
                 "--root", str(out)], capture_output=True, text=True)
            self.assertEqual(0, proc.returncode, proc.stderr)
            for rel in ("etc/apt/apt.conf.d/52-agent-box-unattended",
                        "etc/needrestart/conf.d/50-agent-box.conf"):
                self.assertEqual(mine, (out / rel).read_text())

    def test_a_foreign_action_d_without_nftables_multiport_is_left_alone(self):
        """action.d is normally agentbox's own symlink into the profile. A
        pre-existing real directory there instead is left alone the same
        way — but if it lacks nftables-multiport.conf, banaction =
        nftables-multiport can never fire, so the jail would run and log
        bans it never enforces. Refuse to enable the unit rather than ship
        that, and say why in a note.
        """
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "out"
            action_dir = out / "etc/agent-box/fail2ban/action.d"
            action_dir.mkdir(parents=True)
            (action_dir / "some-other-action.conf").write_text("")
            mod = load_agentbox()
            spec_obj = mod.Spec(json.loads(CONFIG_JSON.read_text()), prof)
            rend = mod.Renderer(spec_obj, prof, root=out)
            tree = rend.render()
            self.assertNotIn(mod.FAIL2BAN_UNIT, tree.units)
            self.assertTrue(
                any("nftables-multiport" in n for n in rend.notes),
                "skipped the jail without saying so")

    def test_the_terminal_has_a_jail_in_front_of_it(self):
        """Issue #394: the browser terminal is one password on the open
        internet. The module has always jailed repeated 401s; the native
        backend shipped the fail2ban BINARY in its runtime profile and
        never configured or started it, which is the worst of the three
        states — the tool is there, so nothing looks missing.

        The jail's policy is asserted here; that it PARSES and that its
        regex matches a real Caddy 401 line is the `fail2ban-jail` flake
        check, which needs the real package.
        """
        jail = (FIXTURE / "etc/agent-box/fail2ban/jail.conf").read_text()
        for setting in ("maxretry = 5", "findtime = 10m", "bantime = 1h",
                        "backend = systemd", "[agent-web-auth]",
                        "enabled = true"):
            self.assertIn(setting, jail)
        filt = (FIXTURE / "etc/agent-box/fail2ban/filter.d"
                / "agent-web-auth.conf").read_text()
        self.assertIn("_SYSTEMD_UNIT=caddy.service", filt)
        # One jail, one regex, whichever backend rendered it: the module's
        # failregex and this one must stay the same string.
        module = (REPO / "modules/agent-box.nix.in").read_text()
        regex = [x for x in filt.splitlines() if x.startswith("failregex")]
        self.assertTrue(regex, "no failregex in the shipped filter")
        body = regex[0].split("=", 1)[1].strip()
        self.assertIn(body, module,
                      "the native failregex has drifted from the module's")
        # action.d is a link into the profile rather than 40 copied files.
        link = FIXTURE / "etc/agent-box/fail2ban/action.d"
        self.assertTrue(link.is_symlink(), "action.d is not a symlink")
        self.assertEqual("@PROFILE@/etc/fail2ban/action.d",
                         os.readlink(link))
        unit = (FIXTURE / "etc/systemd/system"
                / "agent-box-fail2ban.service").read_text()
        self.assertIn("-c /etc/agent-box/fail2ban", unit)

    def test_the_documented_caddy_reload_has_one_narrow_polkit_grant(self):
        """The Caddyfile's command works without a setuid transition.

        Issue #726 is specifically that sudo cannot cross Codex's command
        namespace. The replacement authorization must name the documented
        command's exact unit and verb, and must not leave the old broad
        setuid path in sudoers.
        """
        mod = load_agentbox()
        caddyfile = (FIXTURE / "etc/agent-box/Caddyfile").read_text()
        sudoers = (FIXTURE / "etc/sudoers.d/agent-box").read_text()
        policy = (FIXTURE / mod.CADDY_RELOAD_POLICY.lstrip("/")).read_text()
        documented = re.findall(
            r"(?m)^#\s+(\S*systemctl reload caddy\.service)$", caddyfile)
        self.assertTrue(documented,
                        "the rendered Caddyfile documents no reload command")
        for cmd in set(documented):
            self.assertNotIn(cmd, sudoers,
                             "Caddy reload still crosses setuid sudo")
            self.assertTrue(cmd.startswith("/"),
                            f"`{cmd}` is a bare command name")
        self.assertIn('action.lookup("unit") == "caddy.service"', policy)
        self.assertIn('action.lookup("verb") == "reload"', policy)
        self.assertIn('"org.freedesktop.systemd1.manage-units"', policy)
        self.assertIn('var agentBoxUsers = ["agent", "robot"]', policy)
        self.assertNotIn('"stop"', policy)
        self.assertNotIn('"restart"', policy)

    def test_a_snippet_in_sites_is_actually_served(self):
        """The ~/sites extension point (issue #40) is four pieces: the
        caddy-readable snippet dir, the symlink into $HOME, the polkit grant
        to reload caddy — and the `import` that makes caddy read the
        snippet. The native backend rendered the first three and not the
        fourth, which is the failure that looks like success: the dir is
        there, the reload exits 0, and the agent's vhost is never served
        (caddy answers the TLS handshake for that hostname with an
        internal error, since no such site exists).

        One `import` per user, because a Caddyfile glob takes a single
        `*`, and at the TOP level — an import inside the front-door block
        would be a snippet spliced into that vhost instead of a vhost of
        its own.
        """
        caddyfile = (FIXTURE / "etc/agent-box/Caddyfile").read_text()
        tmpfiles = (FIXTURE / "etc/tmpfiles.d/agent-box.conf").read_text()
        config = json.loads(CONFIG_JSON.read_text())
        closing = caddyfile.rindex("\n}\n")
        for user in config["users"]:
            line = f"import /var/lib/agent-box-sites/{user}/*.caddy"
            self.assertIn(line, caddyfile,
                          f"{user}'s ~/sites snippets are never imported, "
                          f"so their vhost is never served")
            self.assertGreater(caddyfile.index(line), closing,
                               "the snippet import is nested inside the "
                               "front-door block")
            # The glob names the directory tmpfiles actually creates, not
            # a near-miss path that would silently match nothing.
            self.assertIn(f"d /var/lib/agent-box-sites/{user} 0750 {user} "
                          "caddy", tmpfiles)
        # The rendered file promises this workflow to every agent that
        # reads it, and both backends bind the same fragment for the
        # comment AND the imports, so promise and wiring cannot drift.
        self.assertIn("drop a *.caddy snippet into ~/sites/", caddyfile)
        module = (REPO / "modules/agent-box.nix.in").read_text()
        self.assertIn("@@include:src/caddyfile-sites.caddy@@", module)

    def test_the_guide_promises_only_commands_this_box_has(self):
        """The guide is shipped to every box and names commands by hand.

        `agent-box-session env set` and `agent-box-profile` were promised
        to agents on a box where neither worked: the profile shipped no
        envstore CLI, and the generated wrapper pinned neither, so the
        first verb read ${AGENT_BOX_ENVSTORE_BIN:?} and died (issue #394).
        A promise in the shipped guide is a contract with the agent, so
        check it the same way the rest of the render is checked.
        """
        guide = (FIXTURE / "etc/agent-box-guides/AGENTS.agent.md").read_text()
        for topic in sorted((FIXTURE / "etc/agent-box-guides/topics")
                            .glob("*.md")):
            guide += topic.read_text()
        promised = set(re.findall(r"`(agent-box-[a-z-]+)", guide))
        self.assertTrue(promised, "no agent-box-* commands found in the guide")
        wrappers = {p.name for p
                    in (FIXTURE / "usr/local/bin").iterdir()}
        # Anything the guide names is either a generated wrapper or a
        # payload the profile installs under its own name.
        config = json.loads(CONFIG_JSON.read_text())
        webhook = bool(config.get("webhook", {}).get("enable", False))
        payloads = profile_payload_names(webhook) | set(FAKE_TOOLS)
        for cmd in sorted(promised):
            self.assertTrue(cmd in wrappers or cmd in payloads,
                            f"the guide promises `{cmd}`, which this box "
                            f"does not have")

    def test_every_cli_a_payload_looks_up_on_path_is_installed(self):
        """A shared payload that resolves an agent-box CLI from PATH
        (`shutil.which(...)` or `command -v ...`) degrades silently when
        the profile does not ship it: env-exec found no
        agent-box-webhook-self on native boxes, so no session got
        LOCAL_WEBHOOK_SELF, "@self" muted nobody, and a hook session
        received and eyes-reacted to its own PR comment. Every name a
        payload probes for must be a wrapper or a profile payload."""
        probed = set()
        for path in SRC.iterdir():
            if path.suffix not in (".py", ".sh"):
                continue
            text = path.read_text()
            probed |= set(re.findall(
                r'shutil\.which\("(agent-box-[a-z0-9-]+)"\)', text))
            probed |= set(re.findall(
                r'command -v (agent-box-[a-z0-9-]+)', text))
        self.assertIn("agent-box-webhook-self", probed)
        wrappers = {p.name for p in (FIXTURE / "usr/local/bin").iterdir()}
        payloads = profile_payload_names()
        for cmd in sorted(probed):
            self.assertTrue(cmd in wrappers or cmd in payloads,
                            f"a payload looks up `{cmd}` on PATH, which "
                            f"the native profile does not install")

    def test_the_session_cli_can_reach_the_env_store(self):
        """session-cli.sh reads AGENT_BOX_ENVSTORE_BIN with ${VAR:?}, so an
        unset value is not a degraded `env` verb — it is an error message
        instead of a secret being stored."""
        wrapper = (FIXTURE / "usr/local/bin/agent-box-session").read_text()
        self.assertIn("AGENT_BOX_ENVSTORE_BIN=", wrapper)
        self.assertIn("AGENT_BOX_PROFILE_BIN=", wrapper)
        profile = (FIXTURE / "usr/local/bin/agent-box-profile").read_text()
        self.assertIn("AGENT_BOX_ENVSTORE_BIN=", profile)
        acp = (FIXTURE / "usr/local/bin/agent-box-acp").read_text()
        self.assertIn("AGENT_BOX_ENV_EXEC=", acp)
        self.assertIn("AGENT_BOX_ENVSTORE_BIN=", acp)
        self.assertIn("AGENT_BOX_PROFILE_BIN=", acp)
        self.assertIn("AGENT_BOX_ACP_SELF=", acp)

    def test_wrappers_generated_without_web(self):
        """Interactive agent-box CLIs must exist even with
        web.enable: false — the shipped guide tells every agent to run
        them regardless, and the module's own agentRuntimePackages carries
        both unconditionally. Their generation used to live inside
        self.caddy(), which a web-disabled box never calls, so a native
        box with web.enable: false shipped neither (review on #403)."""
        data = json.loads(CONFIG_JSON.read_text())
        data["web"] = {"enable": False}
        del data["webhook"]
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "no-web.json"
            cfg.write_text(json.dumps(data))
            out = render(tmp, cfg)
            self.assertFalse((out / "etc/agent-box/Caddyfile").exists(),
                             "web.enable: false should render no Caddyfile")
            session = (out / "usr/local/bin/agent-box-session").read_text()
            self.assertIn("AGENT_BOX_ENVSTORE_BIN=", session)
            self.assertIn("AGENT_BOX_PROFILE_BIN=", session)
            profile = (out / "usr/local/bin/agent-box-profile").read_text()
            self.assertIn("AGENT_BOX_ENVSTORE_BIN=", profile)
            acp = (out / "usr/local/bin/agent-box-acp").read_text()
            self.assertIn("AGENT_BOX_ACP_SELF=", acp)

    def test_every_user_gets_their_own_canonical_guide(self):
        """Issue #394. Two things were wrong at once here.

        The guide was written to a hardcoded AGENTS.agent.md from inside
        the per-user loop, so a second user overwrote the first's copy and
        both pointers named a file describing one of them. And nothing set
        AGENT_BOX_GUIDE_TARGET, so supervisor.sh never symlinked the guide
        into ~/.claude/CLAUDE.md or $CODEX_HOME/AGENTS.md — which is the
        scope that survives an agent working inside a checkout BELOW $HOME,
        i.e. what a session doing real work does.
        """
        for user in ("agent", "robot"):
            canonical = FIXTURE / f"etc/agent-box-guides/AGENTS.{user}.md"
            self.assertTrue(canonical.is_file(),
                            f"{user} has no canonical guide")
            pointer = (FIXTURE / "etc/agent-box/guides"
                       / f"{user}-agents-pointer.md").read_text()
            self.assertIn(f"@/etc/agent-box-guides/AGENTS.{user}.md", pointer)
            env = (FIXTURE / "etc/agent-box/units" / f"{user}.env").read_text()
            self.assertIn(
                f"AGENT_BOX_GUIDE_TARGET=/etc/agent-box-guides/"
                f"AGENTS.{user}.md", env)
        # The host label names the user, so the two guides' pointers must
        # not be byte-identical — that was the symptom of the overwrite.
        self.assertNotEqual(
            (FIXTURE / "etc/agent-box/guides/agent-agents-pointer.md").read_text(),
            (FIXTURE / "etc/agent-box/guides/robot-agents-pointer.md").read_text())

    def test_the_agent_clis_get_their_own_config(self):
        """Issue #394, gaps 4 and 5.

        Both are files the agent CLIs read for themselves, and both were
        missing natively:

          claude  supervisor.sh passes --settings only when
                  AGENT_BOX_CLAUDE_SETTINGS names a file, so the
                  SessionStart hook (issue #223) never fired on a native
                  box — silently, since a missing hook looks like a hook
                  with nothing to say.
          codex   /etc/codex/config.toml is codex's system layer and the
                  ONLY way to reach the app-server daemon behind a
                  remote-controlled session, which is spawned with a fixed
                  argv. Without it a native codex box asked for approvals
                  where a NixOS one did not.

        The env var and the file go together on purpose: supervisor.sh
        treats the var as "the box wrote a system-wide codex config", and
        a session opting OUT of full access pins the restricted values back
        because of it.
        """
        settings = json.loads(
            (FIXTURE / "etc/agent-box/claude-hook-settings.json").read_text())
        hook = (settings["hooks"]["SessionStart"][0]["hooks"][0]["command"])
        self.assertTrue(hook.endswith("agent-box-claude-session-start-hook"),
                        f"SessionStart hook is {hook!r}")
        self.assertTrue(hook.startswith("@PROFILE@/bin/"),
                        "the hook must be named by absolute path — the "
                        "agent CLI does not inherit the unit's PATH")
        toml = (FIXTURE / "etc/codex/config.toml").read_text()
        self.assertIn('approval_policy = "never"', toml)
        # Both keys, or the box opens the filesystem and still stops to ask.
        self.assertIn('sandbox_mode = "danger-full-access"', toml)
        self.assertIn('[[hooks.SessionStart.hooks]]', toml)
        self.assertIn('command = "@PROFILE@/bin/agent-box-claude-session-start-hook codex"', toml)
        for user in ("agent", "robot"):
            env = (FIXTURE / "etc/agent-box/units" / f"{user}.env").read_text()
            self.assertIn("AGENT_BOX_CLAUDE_SETTINGS="
                          "/etc/agent-box/claude-hook-settings.json", env)
            self.assertIn("AGENT_BOX_CODEX_FULL_ACCESS=1", env)

    def test_turning_codex_full_access_off_keeps_only_the_hook(self):
        """The dangerous transition, applied to ONE root.

        A box rendered with codexFullAccess: true and later false kept
        sandbox_mode = "danger-full-access" on disk — apply never deletes
        what a render stops emitting — while AGENT_BOX_CODEX_FULL_ACCESS
        disappeared. Full access still in force, and the flag a session
        uses to pin the restricted values back gone with it: the contract
        the file/flag pair exists to keep, inverted. Two separate output
        roots cannot see this, which is why this test reuses one.
        """
        config = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "one-root"
            conf = out / "etc/codex/config.toml"

            def apply(full_access):
                config["codexFullAccess"] = full_access
                args = [sys.executable, str(AGENTBOX), "apply",
                        "--config", str(CONFIG_JSON), "--profile", str(prof),
                        "--root", str(out)]
                cfg = Path(tmp) / "config.json"
                cfg.write_text(json.dumps(config))
                args[args.index("--config") + 1] = str(cfg)
                proc = subprocess.run(args, capture_output=True, text=True)
                self.assertEqual(0, proc.returncode, proc.stderr)

            def env_text(user):
                return (out / "etc/agent-box/units" / f"{user}.env").read_text()

            apply(True)
            self.assertIn("danger-full-access", conf.read_text())
            for user in ("agent", "robot"):
                self.assertIn("AGENT_BOX_CODEX_FULL_ACCESS=1", env_text(user))
            apply(False)
            self.assertNotIn("danger-full-access", conf.read_text(),
                             "stale full-access config survived the flip")
            self.assertNotIn('approval_policy = "never"', conf.read_text())
            self.assertIn('[[hooks.SessionStart.hooks]]', conf.read_text())
            for user in ("agent", "robot"):
                self.assertNotIn("AGENT_BOX_CODEX_FULL_ACCESS", env_text(user),
                                 "stale full-access flag survived the flip")

    def test_a_file_we_did_not_write_is_never_removed(self):
        """Removal is scoped to the generated header. A human who takes a
        rendered file over keeps it — a renderer that deletes files it did
        not write is a footgun aimed at exactly the person least likely to
        expect it."""
        mod = load_agentbox()
        with tempfile.TemporaryDirectory() as tmp:
            mine = Path(tmp) / "config.toml"
            mine.write_text('approval_policy = "on-request"\n')
            self.assertFalse(mod.remove_if_ours(mine))
            self.assertTrue(mine.exists())
            ours = Path(tmp) / "ours.toml"
            ours.write_text(mod.GENERATED_HEADER + "x = 1\n")
            self.assertTrue(mod.remove_if_ours(ours))
            self.assertFalse(ours.exists())
            # A generated SCRIPT carries the header on line TWO — the
            # shebang has to be first or the kernel will not run it. Held
            # by name because the strict first-line test read every
            # rendered helper as someone else's file, and the first one
            # that ever needed removing (the zram helper, protectMemory
            # flipped off) was silently left running.
            script = Path(tmp) / "ours.sh"
            script.write_text("#!/bin/sh\n" + mod.GENERATED_HEADER + "true\n")
            self.assertTrue(mod.remove_if_ours(script))
            self.assertFalse(script.exists())
            theirs = Path(tmp) / "theirs.sh"
            theirs.write_text("#!/bin/sh\necho mine\n")
            self.assertFalse(mod.remove_if_ours(theirs))
            self.assertTrue(theirs.exists())
            # A symlink at the name is never ours, no matter what it
            # points at: read_text() follows it, so without a dedicated
            # check an administrator's OWN symlink into a file that
            # happens to carry our header would read as generated and get
            # unlinked out from under them (issue #404 review).
            elsewhere = Path(tmp) / "elsewhere.toml"
            elsewhere.write_text(mod.GENERATED_HEADER + "x = 1\n")
            link = Path(tmp) / "linked.toml"
            link.symlink_to(elsewhere)
            self.assertFalse(mod.remove_if_ours(link))
            self.assertTrue(link.is_symlink())
            # The target is an administrator's file too, reached only
            # through their own symlink — leaving the link alone is not
            # enough if the target got touched on the way.
            self.assertTrue(elsewhere.exists())
            self.assertEqual(mod.GENERATED_HEADER + "x = 1\n",
                             elsewhere.read_text())

    def test_codex_hook_preserves_foreign_restricted_configuration(self):
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        config["codexFullAccess"] = False
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "root"
            conf = out / "etc/codex/config.toml"
            conf.parent.mkdir(parents=True)
            content = 'model = "custom-model"\n'
            conf.write_text(content)
            renderer = mod.Renderer(mod.Spec(config, prof), prof, root=out)
            tree = renderer.render()
            self.assertNotIn(str(conf), tree.files)
            self.assertEqual(conf.read_text(), content)
            self.assertTrue(any("SessionStart" in note for note in renderer.notes))

    def test_codex_full_access_is_file_and_flag_together(self):
        """Never the flag without the file. supervisor.sh reads the flag as
        evidence the file exists, so setting one alone would make a
        session's skipPermissions = false opt-out fight a default nobody
        wrote."""
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            for want in (False, True):
                config["codexFullAccess"] = want
                spec = mod.Spec(config, prof)
                rend = mod.Renderer(spec, prof, root=Path(tmp) / f"o{want}")
                tree = rend.render()
                toml = [text for path, (text, _) in tree.files.items()
                        if path.endswith("codex/config.toml")][0]
                env = [text for path, (text, _) in tree.files.items()
                       if path.endswith("/agent.env")][0]
                self.assertEqual(want, 'sandbox_mode = "danger-full-access"' in toml)
                self.assertIn('[[hooks.SessionStart.hooks]]', toml)
                self.assertEqual(want, "AGENT_BOX_CODEX_FULL_ACCESS" in env)

    def test_a_quoted_false_does_not_turn_codex_loose(self):
        """`bool("false")` is True — a quoted string here would silently
        grant danger-full-access instead of the false the author wrote
        (issue #404 review). null is kept meaning off, same as bool(None)
        always made it; only a type this knob has no business carrying
        is rejected."""
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            for bad in ("false", "true", 0, 1, [], {}):
                config["codexFullAccess"] = bad
                with self.assertRaises(mod.ConfigError):
                    mod.Spec(config, prof)
            for ok in (True, False, None):
                config["codexFullAccess"] = ok
                mod.Spec(config, prof)  # must not raise
            # null has to actually BEHAVE like off, not just be accepted:
            # bool(None) is False, but only a render proves nothing reads
            # it the other way.
            config["codexFullAccess"] = None
            spec = mod.Spec(config, prof)
            tree = mod.Renderer(spec, prof, root=Path(tmp) / "null").render()
            toml = [text for path, (text, _) in tree.files.items()
                    if path.endswith("codex/config.toml")][0]
            self.assertNotIn('sandbox_mode = "danger-full-access"', toml,
                             "codexFullAccess: null rendered full-access defaults")
            env = [text for path, (text, _) in tree.files.items()
                   if path.endswith("/agent.env")][0]
            self.assertNotIn("AGENT_BOX_CODEX_FULL_ACCESS", env)

    def test_new_privileges_directive_is_never_omitted(self):
        """NoNewPrivileges must be an explicit true/false, never absent.

        The shared agent-box@ unit carries no NoNewPrivileges line of its
        own, so an omitted line quietly falls back to systemd's permissive
        default instead of a deliberate choice — this renderer's behavior
        before the #451 contract migration named the gap: it emitted the
        line only when sudoAllowlist was non-empty.

        Always renders false here, regardless of the configured allowlist:
        UPDATE_TRIGGER is granted to every user unconditionally (native has
        no selfUpdate.enable to gate it on, unlike the module), so a
        native box's session always has a real sudo escape hatch. The
        "locked down, no escape hatch at all" branch the module can reach
        (selfUpdate.enable = web.enable = false, no custom allowlist) is
        not reachable on native at all — a real, permanent asymmetry
        between the two backends' update architectures (#154), not
        something this renderer needs to close (see
        Renderer.implied_sudo_commands)."""
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            for allowlist in ([], ["some-cmd"]):
                config["sudoAllowlist"] = allowlist
                spec = mod.Spec(config, prof)
                rend = mod.Renderer(
                    spec, prof, root=Path(tmp) / f"o{len(allowlist)}")
                tree = rend.render()
                dropin = next(
                    text for path, (text, _) in tree.files.items()
                    if path.endswith(
                        "agent-box@agent.service.d/10-host.conf"))
                self.assertIn("NoNewPrivileges=false", dropin)

    def test_a_web_box_seeds_no_session_and_a_console_box_still_does(self):
        """The front door (issue #416). A user with a browser terminal and
        no declared sessions gets an EMPTY seed — the settings page is
        where a session is started, which is what lets the agent CLIs be
        fetched on demand instead of shipped in the image. A box with no
        web has no front door, so it keeps the "main" it always seeded:
        neither a settings page nor a session leaves no way in but the
        console. This must match seedMain in modules/agent-box.nix.in — two
        backends answering it differently is the same box behaving two
        ways."""
        mod = load_agentbox()
        base = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            for web, want in ((True, []), (False, ["main"])):
                config = json.loads(json.dumps(base))
                config["web"] = {"enable": web}
                # No "sessions" key at all: this is the defaulting path.
                config["users"] = {"agent": {}}
                spec = mod.Spec(config, prof)
                rend = mod.Renderer(spec, prof, root=Path(tmp) / f"w{web}")
                tree = rend.render()
                seed = [text for path, (text, _) in tree.files.items()
                        if path.endswith("agent-sessions.json")][0]
                self.assertEqual(
                    want, sorted(json.loads(seed)["sessions"]),
                    f"web.enable={web} seeded the wrong sessions")

    def test_seed_main_session_overrides_the_front_door_either_way(self):
        """The escape hatch, and the type check on it. `seedMainSession:
        true` keeps the pre-#416 session on a web box; false removes it
        from a console box. A quoted "false" is truthy, so it would
        silently seed the session the author asked not to have — the same
        trap codexFullAccess had."""
        mod = load_agentbox()
        base = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            for web, seed_main, want in ((True, True, ["main"]),
                                         (False, False, [])):
                config = json.loads(json.dumps(base))
                config["web"] = {"enable": web}
                config["users"] = {"agent": {"seedMainSession": seed_main}}
                spec = mod.Spec(config, prof)
                tree = mod.Renderer(
                    spec, prof,
                    root=Path(tmp) / f"o{web}{seed_main}").render()
                seed = [text for path, (text, _) in tree.files.items()
                        if path.endswith("agent-sessions.json")][0]
                self.assertEqual(want, sorted(json.loads(seed)["sessions"]))
            for bad in ("false", "true", 0, 1, []):
                config = json.loads(json.dumps(base))
                config["users"] = {"agent": {"seedMainSession": bad}}
                with self.assertRaises(mod.ConfigError):
                    mod.Spec(config, prof)

    def test_user_seed_remote_control_defaults_off_for_codex_and_agy(self):
        """Native seed defaults mirror modules/agent-box.nix.in: omitted
        remoteControl defaults false for codex and agy, true for claude,
        while explicit values are preserved."""
        mod = load_agentbox()
        base = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            config = json.loads(json.dumps(base))
            config["agents"] = ["claude", "codex", "agy"]
            config["users"] = {
                "agent": {
                    "sessions": {
                        "c": {"agent": "claude"},
                        "x": {"agent": "codex"},
                        "g": {"agent": "agy"},
                        "g-explicit": {"agent": "agy", "remoteControl": True},
                    }
                }
            }
            spec = mod.Spec(config, prof)
            tree = mod.Renderer(spec, prof, root=Path(tmp) / "rc").render()
            seed = json.loads([
                text for path, (text, _) in tree.files.items()
                if path.endswith("agent-sessions.json")
            ][0])["sessions"]
            self.assertTrue(seed["c"]["remoteControl"])
            self.assertFalse(seed["x"]["remoteControl"])
            self.assertFalse(seed["g"]["remoteControl"])
            self.assertTrue(seed["g-explicit"]["remoteControl"])

    def test_the_jit_source_is_pinned_and_carries_no_host_store_path(self):
        """Lazy harnesses fetch from the box's OWN pinned nixpkgs, not the
        flake registry — that one follows nixpkgs-unstable and was measured
        resolving gh 2.98.0 on a box shipping 2.97.0. And nothing here may
        name a /nix/store path: resolving `nix` at apply time baked the
        BUILDING host's store path into a generated file, so the fixture
        differed per machine and would break on the next nix upgrade.
        agents.sh resolves it at runtime instead."""
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            spec = mod.Spec(config, prof)
            tree = mod.Renderer(spec, prof, root=Path(tmp) / "jit").render()
            env = [text for path, (text, _) in tree.files.items()
                   if path.endswith("/agent.env")][0]
            self.assertIn("AGENT_BOX_NIXPKGS=", env)
            self.assertNotIn("AGENT_BOX_NIX_BIN", env)
            line = [ln for ln in env.splitlines()
                    if ln.startswith("AGENT_BOX_NIXPKGS=")][0]
            self.assertNotIn("/nix/store/", line)
            # An override has to actually reach the unit.
            config["jitNixpkgs"] = "https://example.invalid/pinned.tar.xz"
            spec = mod.Spec(config, prof)
            tree = mod.Renderer(spec, prof, root=Path(tmp) / "jit2").render()
            env = [text for path, (text, _) in tree.files.items()
                   if path.endswith("/agent.env")][0]
            self.assertIn(
                "AGENT_BOX_NIXPKGS=https://example.invalid/pinned.tar.xz", env)

    def test_both_backends_expose_the_same_jit_pin_knob(self):
        """`jitNixpkgs` exists on BOTH backends (issue #416). The default
        fallback is the mutable nixos-unstable channel, which is the right
        default but not reproducible — so an operator who needs the lazy
        path pinned must be able to pin it whichever backend they deploy.
        Native having the knob and the module not would have been an
        asymmetry this PR introduced."""
        mod = load_agentbox()
        module_src = (REPO / "modules" / "agent-box.nix.in").read_text()
        self.assertIn("jitNixpkgs = lib.mkOption", module_src)
        self.assertIn("cfg.jitNixpkgs", module_src)
        config = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            # root=tmp, not the default "/": the channel fallback is only
            # reached when no pin FILE is found, and on a real agent-box that
            # has updated there is one. Without a root this assertion read
            # the host's own pin and failed there while passing on CI, which
            # has no pin to find.
            self.assertEqual(
                "https://channels.nixos.org/nixos-unstable/nixexprs.tar.xz",
                mod.Spec(config, prof, root=tmp).jit_nixpkgs)
            config["jitNixpkgs"] = "https://example.invalid/p.tar.xz"
            self.assertEqual("https://example.invalid/p.tar.xz",
                             mod.Spec(config, prof, root=tmp).jit_nixpkgs)

    def test_the_agent_pin_is_read_from_the_render_root(self):
        """A `--root` render must not reach past its root to read /etc.

        `agentbox apply --root DIR` renders a tree instead of configuring
        the host, and its output is supposed to be a property of the config
        it was handed. The agent-nixpkgs pin was the one render input still
        read from an absolute host path, so regenerating
        tests/native/expected on any box that had updated silently rewrote
        five committed files with that box's own immutable release URL.

        AGENT_PIN_FILE is repointed at a real file here rather than trusting
        the machine to have one: on CI nothing exists at the true path, so a
        test that merely asserted "no pin found" would pass just as happily
        with the rooting removed.
        """
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            host_pin = Path(tmp) / "host-pin"
            host_pin.write_text("https://example.invalid/HOST.tar.xz\n")
            rooted = Path(tmp) / "root"
            (rooted / "etc" / "agent-box").mkdir(parents=True)
            original = mod.AGENT_PIN_FILE
            mod.AGENT_PIN_FILE = str(host_pin)
            try:
                # Sanity: unrooted, the "host" pin is what wins - so the
                # assertions below are about rooting, not about an
                # unreadable file.
                self.assertEqual("https://example.invalid/HOST.tar.xz",
                                 mod.read_agent_pin())
                # A root with no pin in it must NOT fall back to the host's.
                # This is the assertion that fails if the rooting is removed.
                self.assertIsNone(mod.read_agent_pin(root=str(rooted)))
                self.assertEqual(
                    "https://channels.nixos.org/nixos-unstable/nixexprs.tar.xz",
                    mod.Spec(config, prof, root=str(rooted)).jit_nixpkgs)
            finally:
                mod.AGENT_PIN_FILE = original
            # And with the real constant back: a pin INSIDE the root is the
            # one a rooted render reads, so rooting redirects rather than
            # merely disabling the lookup.
            (rooted / mod.AGENT_PIN_FILE.lstrip("/")).parent.mkdir(
                parents=True, exist_ok=True)
            (rooted / mod.AGENT_PIN_FILE.lstrip("/")).write_text(
                "https://example.invalid/ROOTED.tar.xz\n")
            self.assertEqual("https://example.invalid/ROOTED.tar.xz",
                             mod.read_agent_pin(root=str(rooted)))
            self.assertEqual(
                "https://example.invalid/ROOTED.tar.xz",
                mod.Spec(config, prof, root=str(rooted)).jit_nixpkgs)

    def test_hook_session_args_rejects_a_bare_string(self):
        """A bare string is iterable, so list() would silently turn
        "--model foo" into one argument per CHARACTER instead of raising —
        exactly the shape a YAML author reaches for by mistake when they
        mean a single-element list (issue #404 review)."""
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            for bad in ("--model foo", [1, 2], {"a": "b"}, 5):
                config["webhook"] = {"hookSessionArgs": bad}
                with self.assertRaises(mod.ConfigError):
                    mod.Spec(config, prof)
            for ok in (["--model", "foo"], [], None):
                config["webhook"] = {"hookSessionArgs": ok}
                mod.Spec(config, prof)  # must not raise

    def test_the_webhook_dispatcher_is_fully_wired(self):
        """Issue #394, gap 6. Per-session delivery worked natively; the
        pieces around it did not, each failing quietly in its own way:

          HOOK_SPAWN_CMD          the standing-watch panel could not print
                                  the prompt the next match would launch.
          WEBHOOK_PYTHON          the panel fell back to the daemon's own
                                  interpreter, which need not carry
                                  local-webhook's dependencies.
          WEBHOOK_PINNED_SCRIPT   claude sessions tracked the marketplace's
                                  default branch instead of the plugin
                                  version the box pins.
          HOOK_SESSION_ARGS       no box-wide default for the hook-*
                                  sessions a watch spawns (issue #216's
                                  cheaper triage model).

        HOOK_SESSION_ARGS is unset here (the fixture's hookSessionArgs is
        `[]`) — issue #471: it must be exported only when non-empty, the
        same "unset when empty" rule the module follows, or webhook-spawn.sh
        always reports its box-wide default as set. The wrapper still names
        WHERE that default lives (AGENT_BOX_HOOK_ARGS_OPTION_NAME)
        unconditionally, so --preamble's report can say so even when nothing
        is configured; see test_a_hook_arg_with_an_apostrophe_survives_the_
        wrapper for the non-empty case.

        AGENT_BOX_HOOK_SPAWN_CMD and LOCAL_WEBHOOK_SPAWN_CMD must both point
        at the GENERATED wrapper under /etc/agent-box/bin, not the bare
        profile binary (issue #471 review): the receiver and the settings
        panel's --preamble preview invoke a spawn command directly, never
        through agent-box-webhook above, so pointing either at the bare
        binary would mean the box-wide hookSessionArgs default never
        reaches an actual automated spawn on native — only a hand-run
        `agent-box-webhook` call would see it.
        """
        settings = (FIXTURE / "etc/systemd/system"
                    / "agent-box-settings@agent.service.d"
                    / "10-host.conf").read_text()
        self.assertIn(
            "AGENT_BOX_HOOK_SPAWN_CMD=/etc/agent-box/bin/"
            "agent-box-webhook-spawn", settings)
        self.assertIn("AGENT_BOX_WEBHOOK_PYTHON=", settings)
        webhook_dropin = (FIXTURE / "etc/systemd/system"
                          / "agent-box-webhook@agent.service.d"
                          / "10-host.conf").read_text()
        self.assertIn(
            "LOCAL_WEBHOOK_SPAWN_CMD=/etc/agent-box/bin/"
            "agent-box-webhook-spawn", webhook_dropin)
        env = (FIXTURE / "etc/agent-box/units/agent.env").read_text()
        self.assertIn("AGENT_BOX_WEBHOOK_PINNED_SCRIPT=", env)
        wrapper = (FIXTURE / "usr/local/bin/agent-box-webhook").read_text()
        self.assertIn("AGENT_BOX_HOOK_ARGS_OPTION_NAME=", wrapper)
        self.assertNotIn("AGENT_BOX_HOOK_SESSION_ARGS=", wrapper)
        spawn_wrapper = (FIXTURE / "etc/agent-box/bin"
                        / "agent-box-webhook-spawn").read_text()
        self.assertIn("AGENT_BOX_HOOK_ARGS_OPTION_NAME=", spawn_wrapper)
        self.assertNotIn("AGENT_BOX_HOOK_SESSION_ARGS=", spawn_wrapper)

    def test_a_hook_arg_with_an_apostrophe_survives_the_wrapper(self):
        """The wrapper is generated shell. JSON does not escape an
        apostrophe, so `don't` closed the quoted value and broke
        agent-box-webhook for every caller — not just the one who set it.
        Also covers webhook: null and hookSessionArgs: null, either of
        which used to raise in Spec before anything was rendered.

        Both generated wrappers get checked (agent-box-webhook and the
        narrower agent-box-webhook-spawn one the receiver and the settings
        panel actually invoke, issue #471 review) — the apostrophe hazard
        is in shlex.quote's output, shared by both.
        """
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        config["webhook"]["hookSessionArgs"] = [
            "--append-system-prompt", "don't guess; ask"]
        with tempfile.TemporaryDirectory() as tmp:
            custom_config = Path(tmp) / "custom-config.json"
            prof = build_fake_profile(tmp)
            spec = mod.Spec(config, prof)
            tree = mod.Renderer(spec, prof, root=Path(tmp) / "o",
                                config=custom_config).render()
            for name in ("usr/local/bin/agent-box-webhook",
                         "etc/agent-box/bin/agent-box-webhook-spawn"):
                wrapper = [text for path, (text, _) in tree.files.items()
                           if path.endswith(name)][0]
                # The option-name label follows the actual --config path
                # (issue #471 review), not a hard-coded "config.yaml" —
                # load_config() also accepts JSON and a custom path.
                self.assertIn(str(custom_config), wrapper)
                # ...but only the spawn wrapper carries the VALUE. Nothing
                # in webhook-cli.sh reads AGENT_BOX_HOOK_SESSION_ARGS, and
                # that CLI never invokes the spawn payload — it delegates to
                # webhook.py — so the copy this renderer used to put in the
                # CLI wrapper was read by no one. The module never had it
                # there either, which made it a divergence in the direction
                # nothing complains about; rendering both prologues from
                # modules/src/contract/wrappers.json removed it.
                if not name.endswith("agent-box-webhook-spawn"):
                    self.assertNotIn("AGENT_BOX_HOOK_SESSION_ARGS", wrapper)
                    continue
                line = [x for x in wrapper.splitlines()
                        if "AGENT_BOX_HOOK_SESSION_ARGS" in x][0]
                # What the shell would actually assign, per the shell.
                out = subprocess.run(
                    ["sh", "-c",
                     line + "\nprintf %s \"$AGENT_BOX_HOOK_SESSION_ARGS\""],
                    capture_output=True, text=True, check=True)
                self.assertEqual(config["webhook"]["hookSessionArgs"],
                                 json.loads(out.stdout))
        for empty in ({"webhook": None},
                      {"webhook": {"enable": True, "script": "/x",
                                   "hookSessionArgs": None}}):
            cfg = dict(json.loads(CONFIG_JSON.read_text()), **empty)
            with tempfile.TemporaryDirectory() as tmp:
                prof = build_fake_profile(tmp)
                self.assertEqual([], mod.Spec(cfg, prof).hook_session_args)

    def test_the_root_daemon_knows_every_terminal_user(self):
        """AGENT_BOX_WEB_USERS is what GET / offers. Only the root daemon
        serves that page, so only it gets the list."""
        root = (FIXTURE / "etc/agent-box/units"
                / "agent-box-settings-agent.env").read_text()
        self.assertIn("AGENT_BOX_WEB_USERS=agent,robot", root)
        other = (FIXTURE / "etc/agent-box/units"
                 / "agent-box-settings-robot.env").read_text()
        self.assertNotIn("AGENT_BOX_WEB_USERS", other)

    def test_memory_pressure_has_all_three_answers(self):
        """Issue #62, and #394 gap 9.

        The incident: a swapless box under agent memory pressure never
        OOM-killed. It thrashed the page cache instead — every fault
        reading pages straight back off disk — and userspace froze for
        hours while the health checks stayed green. Nothing was out of
        memory; everything was too slow to say so.

        Natively this was ONE of the three knobs: OOMScoreAdjust told the
        kernel which process to kill in a situation the kernel was never
        going to notice, while the earlyoom binary sat unused in the
        runtime profile.
        """
        units = FIXTURE / "etc/systemd/system"
        zram = (units / "agent-box-zram.service").read_text()
        self.assertIn("RemainAfterExit=yes", zram)
        helper = (FIXTURE / "etc/agent-box/bin/agent-box-zram").read_text()
        self.assertIn("--algorithm zstd", helper)
        # Above any disk swap the deployment made (the Lightsail template
        # writes a 2 GiB file): compressed RAM first, disk when it fills.
        self.assertIn("--priority 100", helper)
        early = (units / "agent-box-earlyoom.service").read_text()
        for arg in ("-m 10", "-s 10", "-r 3600", "--avoid", "--prefer"):
            self.assertIn(arg, early)
        # It must outlive what it arbitrates, and start after the swap it
        # measures.
        self.assertIn("OOMScoreAdjust=-100", early)
        self.assertIn("After=agent-box-zram.service", early)
        sysctl = (FIXTURE / "etc/sysctl.d/60-agent-box-memory.conf").read_text()
        self.assertIn("vm.swappiness = 180", sysctl)
        self.assertIn("vm.page-cluster = 0", sysctl)

    def test_zram_module_available(self):
        """Issue #435: Azure's linux-azure kernel ships no zram module, so
        `modprobe zram` fails and agent-box-zram.service dies at boot with
        nothing else to say why. `apply` has to ask first, with a --dry-run
        that never actually loads a module a caller may not want loaded."""
        mod = load_agentbox()
        with mock.patch.object(mod.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0)
            self.assertTrue(mod.zram_module_available())
            self.assertIn("--dry-run", run.call_args.args[0])

            run.return_value = subprocess.CompletedProcess([], 1)
            self.assertFalse(mod.zram_module_available())

            run.side_effect = FileNotFoundError("no modprobe")
            self.assertTrue(mod.zram_module_available())

            # A different OSError (e.g. permissions) is not proof the
            # module is fine — staying quiet there is exactly the
            # silent-degradation this check exists to catch.
            run.side_effect = PermissionError("denied")
            self.assertFalse(mod.zram_module_available())

    def test_protect_memory_false_renders_none_of_it(self):
        """The knob has to actually be a knob: a host that turns it off
        gets no units, not units that are installed and idle."""
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        config["protectMemory"] = False
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            spec = mod.Spec(config, prof)
            tree = mod.Renderer(spec, prof, root=Path(tmp) / "o").render()
            for name in ("agent-box-zram.service",
                         "agent-box-earlyoom.service",
                         "60-agent-box-memory.conf"):
                self.assertFalse([f for f in tree.files if f.endswith(name)],
                                 f"{name} rendered with protectMemory off")

    def test_turning_protect_memory_off_takes_the_daemon_with_it(self):
        """The dangerous transition, applied to ONE root.

        The knob rendering nothing is only half of it. A box applied with
        protectMemory: true and later false kept the zram device swapped
        in and earlyoom RUNNING — apply never deletes what a render stops
        emitting — so a daemon whose whole job is to kill the agent CLIs
        went on doing it with nothing left in the config that named it.
        Two separate output roots cannot see this, which is why this test
        reuses one, exactly as the codexFullAccess test above does.
        """
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "one-root"
            owned = [out / "etc/systemd/system/agent-box-zram.service",
                     out / "etc/systemd/system/agent-box-earlyoom.service",
                     out / "etc/agent-box/bin/agent-box-zram",
                     out / "etc/sysctl.d/60-agent-box-memory.conf"]

            def render(protect):
                config["protectMemory"] = protect
                cfg = Path(tmp) / "config.json"
                cfg.write_text(json.dumps(config))
                spec = mod.Spec(config, prof)
                tree = mod.Renderer(spec, prof, root=out).render()
                proc = subprocess.run(
                    [sys.executable, str(AGENTBOX), "apply",
                     "--config", str(cfg), "--profile", str(prof),
                     "--root", str(out)], capture_output=True, text=True)
                self.assertEqual(0, proc.returncode, proc.stderr)
                return tree

            render(True)
            for f in owned:
                self.assertTrue(f.exists(), f"{f.name} not rendered")
            tree = render(False)
            for f in owned:
                self.assertFalse(f.exists(),
                                 f"{f.name} survived protectMemory: false")
            # Removing the unit FILE is not stopping the daemon. The units
            # have to be named for disabling too, or earlyoom keeps running
            # from the copy systemd already loaded — and named in THIS
            # order: earlyoom is what kills, so it has to be the one
            # already stopped when zram's swapoff creates a memory spike
            # bringing the compressed pages back to RAM, not the one still
            # running to react to it.
            self.assertEqual(["agent-box-earlyoom.service",
                              "agent-box-zram.service"],
                             tree.disable)

    def test_containers_render_the_host_half_and_only_that(self):
        """What `containers.enable` puts on a box (issue #600).

        The point of the option is the part an unprivileged session cannot
        arrange for itself, so each of these is asserted for what it is
        rather than as a file list: the AppArmor exemption without which no
        unprivileged user namespace exists at all, the capped
        newuidmap/newgidmap that apply the subuid range, the runtime dir
        the socket lives in, and DOCKER_HOST so a session needs no setup.

        And the negative: docker itself must NOT be rendered or referenced
        as something the box installs. Its closure is larger than the whole
        runtime profile, and a change that quietly starts shipping it would
        pass every other check here.
        """
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "o"
            tree = mod.Renderer(mod.Spec(config, prof), prof,
                                root=out).render()
            files = {k: v[0] for k, v in tree.files.items()}

            profile = files[str(out) + "/etc/apparmor.d/agent-box-containers"]
            # A glob over the store, not a resolved path: these binaries
            # come from the USER's own profile, which the renderer never
            # reads, and their store paths move on every docker bump.
            self.assertIn(
                "profile agent-box-rootlesskit /nix/store/*/bin/rootlesskit "
                "flags=(unconfined) {", profile)
            self.assertIn("profile agent-box-slirp4netns "
                          "/nix/store/*/bin/slirp4netns", profile)
            self.assertEqual(2, profile.count("\n  userns,\n"))

            helper = files[str(out) + "/etc/agent-box/bin/agent-box-uidmap"]
            # setcap TAKES "cap_setuid+ep" and getcap PRINTS
            # "cap_setuid=ep". Grepping getcap's output for setcap's
            # spelling never matches, so the helper re-caps on every apply.
            self.assertIn('"$setcap" "$cap+ep"', helper)
            self.assertIn('grep "$cap=ep"', helper)
            for program in ("newuidmap", "newgidmap"):
                self.assertIn(f"{program}:cap_set", helper)

            # NO tmpfiles rule for the runtime dir, deliberately: it is
            # the unit's own RuntimeDirectory=, kept across a stop with
            # RuntimeDirectoryPreserve=yes. A rule here races user
            # creation on a fresh boot ("Failed to resolve group 'agent':
            # Unknown group") and /run gets no second chance - measured in
            # tests/containers.nix before this moved. Asserted as absent
            # so a silent return to tmpfiles shows up as a test failure
            # and not as a race nobody can reproduce.
            rules = files[str(out) + "/etc/tmpfiles.d/agent-box.conf"]
            self.assertNotIn("agent-box-docker", rules)

            env = files[str(out) + "/etc/agent-box/units/agent.env"]
            self.assertIn(
                "DOCKER_HOST=unix:///run/agent-box-docker/agent/docker.sock",
                env)

            sudoers = files[str(out) + "/etc/sudoers.d/agent-box"]
            for line in sudoers.splitlines():
                if not line.startswith("agent "):
                    continue
                self.assertIn("/usr/bin/systemctl restart "
                              "agent-box-docker@agent.service", line)
                # And nobody else's. A rootless daemon is root over its
                # user's containers and home, so one user stopping
                # another's would be exactly the cross-user power the
                # per-user password grant exists to avoid.
                self.assertNotIn("agent-box-docker@robot", line)

            # The unit comes from the profile byte-for-byte, and names the
            # user's own profile rather than anything the box installs.
            unit = files[str(out) + "/etc/systemd/system/"
                         "agent-box-docker@.service"]
            self.assertEqual(
                (SRC / "units" / "agent-box-docker@.service").read_text(),
                unit)
            # ConditionFileIsExecutable, and NOT the plausible
            # ConditionPathIsExecutable, which is not a systemd key:
            # systemd warns "Unknown key ... ignoring" and runs the unit,
            # turning the no-op into a 203/EXEC restart loop against a
            # binary that is not there. That shipped until the VM test
            # first ran.
            self.assertIn("ConditionFileIsExecutable=/home/%i/.nix-profile"
                          "/bin/dockerd-rootless", unit)
            # As a DIRECTIVE, not as a word: the comment above that line
            # names the wrong key in order to warn about it.
            self.assertNotIn("\nConditionPathIsExecutable=", unit)
            # The runtime dir the unit owns, and the reason it is the
            # unit's and not a tmpfiles rule (see above).
            self.assertIn("RuntimeDirectory=agent-box-docker/%i", unit)
            self.assertIn("RuntimeDirectoryPreserve=yes", unit)

            # The negative. Nothing rendered may name a docker BINARY the
            # box would have to ship - only the user profile path above.
            for path, text in files.items():
                for bad in ("/bin/dockerd\n", "bin/docker-compose"):
                    self.assertNotIn(
                        bad, text,
                        f"{path} names a docker binary agent-box would "
                        "have to ship; docker comes from the user's own "
                        "profile (its closure is larger than the runtime "
                        "profile)")

    def test_turning_containers_off_takes_the_daemon_with_it(self):
        """The same reconcile contract protectMemory and web have.

        `apply` never deletes what a render stops emitting, so without an
        off path a box applied once with containers on and then off keeps
        every user's rootless daemon running, keeps the AppArmor exemption
        loaded and keeps two capped binaries in /etc - the capability
        entirely in force with nothing left in the config that mentions it.
        One output root, applied twice, is what can see that.
        """
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "one-root"
            owned = [
                out / "etc/apparmor.d/agent-box-containers",
                out / "etc/agent-box/bin/agent-box-uidmap",
                out / "etc/systemd/system/agent-box-docker@.service",
            ]

            def render(enable):
                config["containers"] = {"enable": enable}
                cfg = Path(tmp) / "config.json"
                cfg.write_text(json.dumps(config))
                tree = mod.Renderer(mod.Spec(config, prof), prof,
                                    root=out).render()
                proc = subprocess.run(
                    [sys.executable, str(AGENTBOX), "apply",
                     "--config", str(cfg), "--profile", str(prof),
                     "--root", str(out)], capture_output=True, text=True)
                self.assertEqual(0, proc.returncode, proc.stderr)
                return tree

            render(True)
            for f in owned:
                self.assertTrue(f.exists(), f"{f.name} not rendered")
            self.assertIn("DOCKER_HOST", (
                out / "etc/agent-box/units/agent.env").read_text())

            # The capped copies are made by the helper at ACTIVATION, which
            # a --root render never runs - so stand them up by hand, with
            # the bytes the profile would have been copied from. They are
            # the one thing here with no header and no reproducible TEXT to
            # witness them, and getting that wrong is invisible from the
            # render side: `remove_if_ours` compared the bytes witness with
            # read_text(), so a real binary raised UnicodeDecodeError, was
            # ruled "not ours", and survived the switch with cap_setuid
            # still on it (CodeRabbit, PR #603). The fake profile stubs
            # every binary as ASCII, which is exactly why the first version
            # of this test passed over it - hence the deliberate non-UTF-8
            # byte below.
            capped = out / "etc/agent-box/uidmap"
            capped.mkdir(parents=True, exist_ok=True)
            for program in ("newuidmap", "newgidmap"):
                src = Path(prof) / "bin" / program
                src.write_bytes(b"\x7fELF fake \xff\xfe not utf-8\n")
                (capped / program).write_bytes(src.read_bytes())
            owned += [capped / "newuidmap", capped / "newgidmap"]

            render(False)
            for f in owned:
                self.assertFalse(f.exists(),
                                 f"{f.name} survived containers: false")
            # The grant and the session variable go too, or the box still
            # tells every session to talk to a socket nothing serves.
            self.assertNotIn("agent-box-docker", (
                out / "etc/sudoers.d/agent-box").read_text())
            self.assertNotIn("DOCKER_HOST", (
                out / "etc/agent-box/units/agent.env").read_text())
            self.assertNotIn("agent-box-docker", (
                out / "etc/tmpfiles.d/agent-box.conf").read_text())

    def test_turning_web_off_takes_the_public_listener_with_it(self):
        """Issue #413, and the worst instance of this defect class.

        The %i instances stop on their own (cmd_apply walks those unit
        prefixes), but caddy, the fail2ban jail and agent-web-auth-secrets
        are PLAIN units nothing reconciled — so a box whose owner set
        web.enable: false kept a public listener on 80/443, with the
        terminal's basic auth in front of an upstream that no longer
        existed, and a jail watching a log nobody wrote. Two output roots
        cannot see this; one root, applied twice, can.
        """
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "one-root"
            owned = [
                out / "etc/systemd/system/caddy.service",
                out / "etc/systemd/system/agent-web-auth-secrets.service",
                out / "etc/systemd/system/agent-box-fail2ban.service",
                out / "etc/systemd/system/agent-web-terminal@.service",
                out / "etc/systemd/system/agent-box-settings@.service",
                # Issue #1054: the reboot helper exists only with the
                # Reboot button, which needs the settings page.
                out / "etc/systemd/system/agent-box-reboot-helper.service",
                out / "etc/agent-box/Caddyfile",
                out / mod.CADDY_RELOAD_POLICY.lstrip("/"),
                out / "etc/agent-box/web-users",
                out / "etc/agent-box/fail2ban/jail.conf",
                out / "etc/agent-box/fail2ban/fail2ban.conf",
                out / "etc/agent-box/bin/agent-box-password-agent",
                out / "etc/agent-box/units/agent-web-terminal-agent.env",
                out / "etc/agent-box/units/agent-box-settings-agent.env",
                out / ("etc/systemd/system/agent-web-terminal@agent"
                       ".service.d/10-host.conf"),
            ]

            def render(enable):
                config["web"] = dict(config["web"], enable=enable)
                cfg = Path(tmp) / "config.json"
                cfg.write_text(json.dumps(config))
                tree = mod.Renderer(mod.Spec(config, prof), prof,
                                    root=out).render()
                proc = subprocess.run(
                    [sys.executable, str(AGENTBOX), "apply",
                     "--config", str(cfg), "--profile", str(prof),
                     "--root", str(out)], capture_output=True, text=True)
                self.assertEqual(0, proc.returncode, proc.stderr)
                return tree

            render(True)
            for f in owned:
                self.assertTrue(f.exists(), f"{f.name} not rendered")
            # The credentials, as a live box would have them after
            # --first-boot and a password change.
            hash_file = out / "etc/agent-box/agent.hash"
            cookie_file = out / "var/lib/agent-box-web/cookie-secret-agent"
            for f in (hash_file, cookie_file):
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text("kept\n")
            tree = render(False)
            for f in owned:
                self.assertFalse(f.exists(),
                                 f"{f.name} survived web.enable: false")
            # Removing a unit file is not stopping the daemon. The three
            # plain units have to be named for disabling too, in the order
            # that never leaves a dependant running without what it
            # requires: the jail (PartOf=caddy) first, the secrets caddy
            # Requires= last.
            self.assertEqual(["agent-box-fail2ban.service",
                              "caddy.service",
                              "agent-web-auth-secrets.service",
                              "agent-box-reboot-helper.service"],
                             tree.disable)
            # The password and cookie secrets are deliberately NOT removed:
            # turning the terminal off must not throw away the credential
            # needed to turn it back on. `apply` never writes these (
            # --first-boot and the password helper do), so the test has to
            # put them there before asserting they survive — an assertion
            # about a file this render never creates would pass for the
            # wrong reason.
            for f in (hash_file, cookie_file):
                self.assertTrue(f.exists(),
                                f"{f.name} was removed with the terminal")
                self.assertEqual("kept\n", f.read_text())

    def test_turning_webhooks_off_removes_the_cli_that_promises_them(self):
        """The same shape, smaller (#413).

        What survived here was a wrapper on every agent's PATH telling it to
        subscribe to a receiver that is not listening — the failure mode is
        an agent waiting for deliveries that can never arrive.
        """
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "one-root"
            owned = [
                out / "usr/local/bin/agent-box-webhook",
                out / "etc/systemd/system/agent-box-webhook@.service",
                out / "etc/systemd/system/agent-box-webhook@.socket",
                out / "etc/agent-box/units/agent-box-webhook-agent.env",
                out / ("etc/systemd/system/agent-box-webhook@agent"
                       ".service.d/10-host.conf"),
            ]

            def render(enable):
                config["webhook"] = dict(config.get("webhook", {}),
                                         enable=enable)
                cfg = Path(tmp) / "config.json"
                cfg.write_text(json.dumps(config))
                proc = subprocess.run(
                    [sys.executable, str(AGENTBOX), "apply",
                     "--config", str(cfg), "--profile", str(prof),
                     "--root", str(out)], capture_output=True, text=True)
                self.assertEqual(0, proc.returncode, proc.stderr)

            render(True)
            for f in owned:
                self.assertTrue(f.exists(), f"{f.name} not rendered")
            render(False)
            for f in owned:
                self.assertFalse(f.exists(),
                                 f"{f.name} survived webhook.enable: false")

    def test_an_edited_web_file_survives_the_teardown(self):
        """The witness is narrower than the header, not wider.

        A file with no comment syntax (web-users) and one shared verbatim
        with the NixOS backend (a %i template) are removed on a
        byte-identical match rather than a generated header. That must
        still refuse an administrator's edit — otherwise the second proof
        of ownership is a way around the first.
        """
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "one-root"
            manifest = out / "etc/agent-box/web-users"
            template = out / "etc/systemd/system/agent-web-terminal@.service"

            def render(enable):
                config["web"] = dict(config["web"], enable=enable)
                cfg = Path(tmp) / "config.json"
                cfg.write_text(json.dumps(config))
                proc = subprocess.run(
                    [sys.executable, str(AGENTBOX), "apply",
                     "--config", str(cfg), "--profile", str(prof),
                     "--root", str(out)], capture_output=True, text=True)
                self.assertEqual(0, proc.returncode, proc.stderr)
                return proc.stdout

            render(True)
            manifest.write_text("mine\t/srv/mine.hash\n")
            # The templates land 0444, so taking one over means making it
            # writable first — which is exactly what an administrator does.
            template.chmod(0o644)
            template.write_text("[Unit]\nDescription=mine\n")
            out_text = render(False)
            self.assertTrue(manifest.exists(),
                            "an edited web-users was deleted")
            self.assertTrue(template.exists(),
                            "an edited template unit was deleted")
            self.assertIn("no longer ours to remove", out_text)

    def test_a_symlinked_web_unit_is_not_disabled(self):
        """A symlink is never ours, and this path stops a service.

        `same_text` reads through a symlink, so an administrator who
        replaced caddy.service with a link into their own config could have
        had a byte-identical target satisfy the witness and the unit
        `disable --now`-d out from under them — while remove_if_ours, which
        refuses symlinks, correctly left the link alone. The half that
        stops a daemon must be at least as careful as the half that deletes
        a file (CodeRabbit on #465).
        """
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "one-root"
            unit = out / "etc/systemd/system/caddy.service"

            def render(enable):
                config["web"] = dict(config["web"], enable=enable)
                cfg = Path(tmp) / "config.json"
                cfg.write_text(json.dumps(config))
                spec = mod.Spec(config, prof)
                tree = mod.Renderer(spec, prof, root=out).render()
                proc = subprocess.run(
                    [sys.executable, str(AGENTBOX), "apply",
                     "--config", str(cfg), "--profile", str(prof),
                     "--root", str(out)], capture_output=True, text=True)
                self.assertEqual(0, proc.returncode, proc.stderr)
                return tree

            render(True)
            # Their own copy, byte-identical, reached through a link.
            theirs = Path(tmp) / "their-caddy.service"
            theirs.write_text(unit.read_text())
            unit.unlink()
            unit.symlink_to(theirs)
            tree = render(False)
            self.assertNotIn("caddy.service", tree.disable)
            self.assertTrue(unit.is_symlink(), "the link was removed")

    def test_a_unit_this_box_never_had_is_not_disabled(self):
        """The teardown must be quiet on a box that always had the knob
        off: `systemctl disable` on a name that was never installed is an
        error on every apply, and output nobody reads is output that hides
        the next real problem."""
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        config["protectMemory"] = False
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            spec = mod.Spec(config, prof)
            tree = mod.Renderer(spec, prof, root=Path(tmp) / "fresh").render()
            self.assertEqual([], tree.disable)

    def test_an_administrator_edited_unit_is_not_disabled(self):
        """Existence alone is not ownership.

        A unit file present at the name we generate is not necessarily
        one we generated — an administrator may have taken it over, the
        same case remove_if_ours already respects. Queuing that unit for
        disable-and-stop because a file merely exists at its path would
        stop a service whose file remove_if_ours goes on to leave in
        place: this box's render deciding a customized unit is torn down,
        which nothing about protectMemory: false authorizes.
        """
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "one-root"
            config["protectMemory"] = True
            cfg = Path(tmp) / "config.json"
            cfg.write_text(json.dumps(config))
            spec = mod.Spec(config, prof)
            mod.Renderer(spec, prof, root=out).render()
            proc = subprocess.run(
                [sys.executable, str(AGENTBOX), "apply",
                 "--config", str(cfg), "--profile", str(prof),
                 "--root", str(out)], capture_output=True, text=True)
            self.assertEqual(0, proc.returncode, proc.stderr)

            unit = out / "etc/systemd/system/agent-box-earlyoom.service"
            unit.write_text("# hand-edited by an administrator\n")

            config["protectMemory"] = False
            spec = mod.Spec(config, prof)
            tree = mod.Renderer(spec, prof, root=out).render()
            self.assertNotIn("agent-box-earlyoom.service", tree.disable)

    def test_only_an_oomd_we_disabled_is_ever_re_enabled(self):
        """systemd-oomd is the one piece of memory protection that is the
        DISTRO's, not ours: apply turns it off so it does not race
        earlyoom. Giving it back on the way down is only correct for a box
        where we were the one who took it — `is-enabled` reporting
        "masked", "disabled" or nothing at all means an admin decided
        this, and apply leaves their decision alone."""
        mod = load_agentbox()

        def fake_run(cmd, check=True, capture=False):
            return subprocess.CompletedProcess(cmd, 0, stdout=reply, stderr="")

        with contextlib.ExitStack() as stack:
            stack.callback(setattr, mod, "run", mod.run)
            mod.run = fake_run
            for reply, want in (("enabled\n", True),
                                ("disabled\n", False),
                                ("masked\n", False),
                                ("static\n", False),
                                ("", False)):
                self.assertIs(want, mod.unit_is_enabled(mod.OOMD_UNIT),
                              f"is-enabled said {reply!r}")

    def test_units_are_installed_verbatim(self):
        """The %i template units must be the shared asset, byte for byte."""
        for unit in (SRC / "units").iterdir():
            got = FIXTURE / "etc/systemd/system" / unit.name
            if not got.exists():
                continue
            self.assertEqual(unit.read_text(), got.read_text(),
                             f"{unit.name} was rewritten, not installed")

    def test_settings_gets_connect_bins_for_every_agent(self):
        """Issue #392: the settings page hides its whole Connections
        section when AGENT_BOX_CONNECT_BINS is empty, so a renderer that
        forgets it silently costs the box its guided sign-in — which is
        exactly how native boxes shipped without one. Asserted by name,
        not left to the byte fixture: a `--update` regenerates the fixture
        around whatever the renderer currently emits, so the fixture alone
        would ratify the variable's removal.
        """
        conf = (FIXTURE / "etc/systemd/system"
                / "agent-box-settings@agent.service.d" / "10-host.conf")
        line = next((x for x in conf.read_text().splitlines()
                     if "AGENT_BOX_CONNECT_BINS=" in x), "")
        self.assertTrue(line, "no AGENT_BOX_CONNECT_BINS in the settings "
                              "drop-in: the Connections section would be "
                              "hidden on every native box")
        cards = dict(
            pair.split("=", 1)
            for pair in line.split("AGENT_BOX_CONNECT_BINS=", 1)[1]
                            .rstrip('"').split())
        agents = json.loads(CONFIG_JSON.read_text())["agents"]
        # The path matters as much as the id: the daemon execs these
        # verbatim, so an id mapped to a relative or empty path is a card
        # that fails the moment it is clicked.
        want = {a: f"@PROFILE@/bin/{a}" for a in agents}
        want["github"] = "@PROFILE@/bin/gh"
        want["whatsapp"] = "@PROFILE@/bin/agent-box-whatsapp"
        self.assertEqual(want, cards)

    def test_ttyd_override_keeps_every_flag_the_template_sets(self):
        """The terminal drop-in overrides ExecStart only to absolutize two
        binaries — `ttyd` and `agent-box-attach` are bare in the shared
        template and this unit carries no agent PATH — so every `-t` client
        option is a RESTATEMENT of
        modules/src/units/agent-web-terminal@.service and must match it.

        Restating drops things: macOptionClickForcesSelection (#327, the Mac
        Option-drag selection the shipped guide tells every user to use) was
        in the template and in the module's override, and missing from this
        one, for as long as the three spellings were maintained by hand. The
        backend-parity check cannot see that class — it is keyed on
        AGENT_BOX_* names and these are bare ttyd flags — and neither can the
        byte fixture, which `--update` regenerates around whatever the
        renderer currently emits. Hence a test that reads the template.
        """
        def options(execstart):
            # A LIST, not a dict: a restatement can also gain a duplicate
            # `-t`, and ttyd takes the last one — which a dict would hide by
            # collapsing the pair silently (CodeRabbit, PR #454).
            return re.findall(r"-t ([\w-]+)=(\S+)", execstart)

        def switches(execstart):
            # The bare flags, which carry the security posture: --writable
            # is why the transport needs protecting at all, and
            # --check-origin is half of that protection (issue #628).
            # Restating them by hand is how one goes missing on one backend
            # only, which is the whole reason this test reads the template.
            return sorted(re.findall(r"(?<!\S)--[a-z-]+", execstart))

        template = next(
            x for x in (SRC / "units" / "agent-web-terminal@.service")
            .read_text().splitlines() if x.startswith("ExecStart="))
        for user in ("agent", "robot"):
            conf = (FIXTURE / "etc/systemd/system"
                    / f"agent-web-terminal@{user}.service.d" / "10-host.conf")
            # The LAST ExecStart= line: the first is the empty reset that
            # systemd requires before a template's own value can be replaced.
            override = [x for x in conf.read_text().splitlines()
                        if x.startswith("ExecStart=")][-1]
            self.assertEqual(
                switches(template), switches(override),
                f"agent-web-terminal@{user} drops or invents a bare ttyd "
                f"flag the shared template sets")
            got, want = options(override), options(template)
            self.assertEqual(
                sorted(n for n, _ in want), sorted(n for n, _ in got),
                f"agent-web-terminal@{user} drops or invents a ttyd option "
                f"the shared template does not have")
            # Values too, wherever the template's is a literal. Only the
            # interpolating ones (%i, ${VAR}) may differ — the renderer
            # substitutes those — so comparing names alone would accept
            # `macOptionClickForcesSelection=false`, which is the same bug
            # this test exists for with one word changed.
            literal = {n: v for n, v in want
                       if "%i" not in v and "${" not in v}
            self.assertEqual(
                literal, {n: v for n, v in got if n in literal},
                f"agent-web-terminal@{user} changes the VALUE of a ttyd "
                f"option the shared template pins")


class ResolveWebPasswordSourceTest(unittest.TestCase):
    """Issue #25: first boot now prefers an already-hashed password -
    generated client-side by the launch page - over plaintext, which it
    only hashes itself as a fallback for a hand-provisioned box. It
    reports which KIND it found rather than hashing inline, because the
    two kinds are applied differently: see MultiUserPasswordHashTest for
    why that distinction has to survive into first_boot().
    """

    ENV_KEYS = ("AGENT_BOX_WEB_PASSWORD_HASH",
                "AGENT_BOX_WEB_PASSWORD_HASH_FILE",
                "AGENT_BOX_WEB_PASSWORD",
                "AGENT_BOX_WEB_PASSWORD_FILE")

    def _env(self, **overrides):
        base = {k: "" for k in self.ENV_KEYS}
        base.update(overrides)
        return mock.patch.dict(os.environ, base)

    def test_returns_none_when_nothing_is_set(self):
        mod = load_agentbox()
        with self._env():
            self.assertEqual(
                (None, None), mod.resolve_web_password_source())

    def test_prefers_the_provided_hash_over_a_plaintext_password(self):
        mod = load_agentbox()
        given = "$argon2id$v=19$m=65536,t=3,p=1$c2FsdA$aGFzaA"
        with self._env(AGENT_BOX_WEB_PASSWORD_HASH=given,
                        AGENT_BOX_WEB_PASSWORD="should-be-ignored"):
            result = mod.resolve_web_password_source()
        self.assertEqual(("hash", given), result)

    def test_reads_the_hash_from_a_file(self):
        mod = load_agentbox()
        with tempfile.TemporaryDirectory() as tmp:
            hash_file = Path(tmp) / "hash"
            hash_file.write_text("$argon2id$v=19$x\n")
            with self._env(AGENT_BOX_WEB_PASSWORD_HASH_FILE=str(hash_file)):
                self.assertEqual(
                    ("hash", "$argon2id$v=19$x"),
                    mod.resolve_web_password_source())

    def test_falls_back_to_a_plaintext_password(self):
        mod = load_agentbox()
        with self._env(AGENT_BOX_WEB_PASSWORD="a-plaintext-password"):
            self.assertEqual(
                ("password", "a-plaintext-password"),
                mod.resolve_web_password_source())


class HashWebPasswordTest(unittest.TestCase):
    def test_hashes_a_plaintext_password_via_caddy(self):
        mod = load_agentbox()
        with mock.patch.object(mod.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="$argon2id$hashed\n")
            result = mod.hash_web_password(
                "/fake/profile", "a-plaintext-password")
        self.assertEqual("$argon2id$hashed", result)
        args, kwargs = run.call_args
        self.assertEqual(
            ["/fake/profile/bin/caddy", "hash-password",
             "--algorithm", "argon2id"], args[0])
        self.assertEqual("a-plaintext-password\n", kwargs["input"])


class MultiUserPasswordHashTest(unittest.TestCase):
    """A hash from CloudFormation is one fixed value shared by every user -
    the same way they already shared one plaintext password before this
    hash existed - but a plaintext password must still be hashed FRESH per
    user, or every account's stored salt collides for no reason (a
    regression a hoisted single hash call introduced and this guards
    against).
    """

    def _first_boot(self, tmp, env):
        mod = load_agentbox()
        prof = build_fake_profile(tmp)
        cfg = Path(tmp) / "config.json"
        cfg.write_text(json.dumps({
            "domain": "my-box.example",
            "web": {"enable": True},
            "users": {"agent": {}, "robot": {}},
        }))
        spec = mod.Spec(json.loads(cfg.read_text()), prof)
        args = type("A", (), {"settle_delay": 0, "config": str(cfg)})()
        with mock.patch.dict(os.environ, env):
            with contextlib.redirect_stdout(io.StringIO()):
                mod.first_boot(spec, args)
        return {
            name: Path(f"/etc/agent-box/{name}.hash").read_text()
            for name in ("agent", "robot")
        }

    def test_a_provided_hash_is_shared_by_every_user(self):
        # first_boot() writes literal /etc/agent-box paths (no --root
        # support - see AGENT_BOX_WEB_PASSWORD's own test file for the same
        # constraint), so this asserts on the write CALLS via a mocked
        # Path.write_text rather than on real files under /etc.
        given = "$argon2id$v=19$m=65536,t=3,p=1$c2FsdA$aGFzaA"
        mod = load_agentbox()
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            cfg = Path(tmp) / "config.json"
            cfg.write_text(json.dumps({
                "domain": "my-box.example",
                "web": {"enable": True},
                "users": {"agent": {}, "robot": {}},
            }))
            spec = mod.Spec(json.loads(cfg.read_text()), prof)
            args = type("A", (), {"settle_delay": 0, "config": str(cfg)})()
            writes = {}

            def fake_write_text(self, text, *a, **k):
                writes[self.name] = text

            with mock.patch.dict(os.environ, {
                    "AGENT_BOX_WEB_PASSWORD_HASH": given}), \
                 mock.patch.object(Path, "mkdir"), \
                 mock.patch.object(Path, "write_text", fake_write_text), \
                 mock.patch("os.chmod"), \
                 mock.patch.object(mod, "write_auth_env"):
                with contextlib.redirect_stdout(io.StringIO()):
                    mod.first_boot(spec, args)
        self.assertEqual(given + "\n", writes["agent.hash"])
        self.assertEqual(given + "\n", writes["robot.hash"])

    def test_a_plaintext_password_is_hashed_separately_per_user(self):
        mod = load_agentbox()
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            cfg = Path(tmp) / "config.json"
            cfg.write_text(json.dumps({
                "domain": "my-box.example",
                "web": {"enable": True},
                "users": {"agent": {}, "robot": {}},
            }))
            spec = mod.Spec(json.loads(cfg.read_text()), prof)
            args = type("A", (), {"settle_delay": 0, "config": str(cfg)})()
            writes = {}

            def fake_write_text(self, text, *a, **k):
                writes[self.name] = text

            # hash_web_password() always returns a STRIPPED hash (it
            # strips caddy's own stdout) - no trailing newline, matching
            # the real function's contract.
            hashes = iter(["$argon2id$one", "$argon2id$two"])
            with mock.patch.dict(os.environ, {
                    "AGENT_BOX_WEB_PASSWORD": "shared-plaintext"}), \
                 mock.patch.object(Path, "mkdir"), \
                 mock.patch.object(Path, "write_text", fake_write_text), \
                 mock.patch("os.chmod"), \
                 mock.patch.object(mod, "write_auth_env"), \
                 mock.patch.object(mod, "hash_web_password",
                                    side_effect=lambda *a: next(hashes)):
                with contextlib.redirect_stdout(io.StringIO()):
                    mod.first_boot(spec, args)
        self.assertEqual("$argon2id$one\n", writes["agent.hash"])
        self.assertEqual("$argon2id$two\n", writes["robot.hash"])
        self.assertNotEqual(writes["agent.hash"], writes["robot.hash"])


class ConfigSchemaTest(unittest.TestCase):
    """The typed config boundary (issue #525).

    Every field of config.yaml is declared in BOX_SCHEMA and checked before
    Spec reads a value out of it. What is under test here is the REFUSALS:
    the boundary used to coerce instead of validate, and the coercions ran
    the wrong way round on precisely the fields where that is dangerous -
    `protectMemory: "false"` turned the protection on, `root: "false"` made
    a user root-capable. A test that only proved valid configs still work
    would not have caught any of that.
    """

    def setUp(self):
        self.mod = load_agentbox()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.prof = build_fake_profile(self.tmp.name)

    def spec(self, mutate):
        """Build a Spec from the golden config with one thing changed."""
        config = json.loads(CONFIG_JSON.read_text())
        mutate(config)
        return self.mod.Spec(config, self.prof)

    def refused(self, mutate):
        """The ConfigError text a mutated golden config is refused with."""
        with self.assertRaises(self.mod.ConfigError) as caught:
            self.spec(mutate)
        return str(caught.exception)

    def test_session_limit_is_positive_and_defaults_to_automatic(self):
        self.assertIsNone(self.spec(lambda c: c.pop("sessionLimit", None)).session_limit)
        self.assertIsNone(self.spec(lambda c: c.update(sessionLimit=None)).session_limit)
        self.assertEqual(self.spec(lambda c: c.update(sessionLimit=2)).session_limit, 2)
        for value in [0, -1, True, "four", 1.5]:
            self.assertIn("sessionLimit", self.refused(lambda c: c.update(sessionLimit=value)))

    def test_session_hibernation_grace_is_non_negative(self):
        self.assertEqual(
            self.spec(lambda c: c.pop("sessionHibernationGraceSeconds", None))
            .session_hibernation_grace_seconds, 30)
        self.assertEqual(
            self.spec(lambda c: c.update(sessionHibernationGraceSeconds=None))
            .session_hibernation_grace_seconds, 30)
        self.assertEqual(
            self.spec(lambda c: c.update(sessionHibernationGraceSeconds=0))
            .session_hibernation_grace_seconds, 0)
        self.assertEqual(
            self.spec(lambda c: c.update(sessionHibernationGraceSeconds=90))
            .session_hibernation_grace_seconds, 90)
        for value in [-1, True, "thirty", 1.5]:
            self.assertIn(
                "sessionHibernationGraceSeconds",
                self.refused(lambda c: c.update(
                    sessionHibernationGraceSeconds=value)))

    def test_claude_remote_control_server_has_one_unambiguous_shape(self):
        # The valid form is accepted and rendered by the golden fixture.
        self.spec(lambda c: c["users"]["agent"]["sessions"]["main"].update(
            remoteControlServer=True))
        for message, mutate in [
            ("only for a Claude session with remoteControl: true",
             lambda c: c["users"]["agent"]["sessions"]["review"].update(
                 remoteControlServer=True)),
            ("only for a Claude session with remoteControl: true",
             lambda c: c["users"]["agent"]["sessions"]["main"].update(
                 remoteControl=False, remoteControlServer=True)),
            ("only for a Claude session with remoteControl: true",
             lambda c: c["users"]["agent"]["sessions"]["main"].update(
                 remoteControl=None, remoteControlServer=True)),
            ("cannot set a prompt in Claude daemon mode",
             lambda c: c["users"]["agent"]["sessions"]["main"].update(
                 remoteControlServer=True, prompt="one task")),
        ]:
            self.assertIn(message, self.refused(mutate))

    def test_remote_control_daemon_is_harness_neutral(self):
        for agent in ("claude", "codex"):
            spec = self.spec(
                lambda c, agent=agent: c["users"]["agent"]["sessions"]
                ["main"].update(agent=agent, remoteControlDaemon=True))
            user = next(user for user in spec.users if user.name == "agent")
            session = user.sessions["main"]
            self.assertTrue(session["remoteControlDaemon"])
        self.assertIn(
            "remoteControlDaemon only for Claude or Codex",
            self.refused(lambda c: (
                c["users"]["agent"]["sessions"]["main"].update(
                    agent="agy", remoteControlDaemon=True))))

    def test_the_reported_coercions_are_refused_with_the_field_named(self):
        """Every example from issue #525, each with the path in the message.

        The first two are the reason this is a P1: `bool("false")` is True,
        so a config saying "off" configured a box that was on - and for
        `root` that is the account the settings page and the root vhost
        belong to. The next two are `list("claude")`, which is six
        one-character agents rather than one agent named claude.
        """
        for message, mutate in [
            ("protectMemory must be true, false or null, got 'false'",
             lambda c: c.update(protectMemory="false")),
            ("users.agent.root must be true, false or null, got 'false'",
             lambda c: c["users"]["agent"].update(root="false")),
            ("agents must be a list of strings, got 'claude'",
             lambda c: c.update(agents="claude")),
            ("sudoAllowlist must be a list of strings, got '/bin/true'",
             lambda c: c.update(sudoAllowlist="/bin/true")),
            ("unknown top-level key 'protectMemry'",
             lambda c: c.update(protectMemry=False)),
        ]:
            self.assertIn(message, self.refused(mutate))

    def test_a_bad_value_never_reads_as_its_default(self):
        """The refusal is the point, not a fallback.

        Falling back to the default on a bad value would leave the box
        running the setting the operator was trying to change, which is the
        failure this issue is about wearing a different hat.
        """
        self.assertTrue(self.spec(lambda c: None).protect_memory)
        self.assertIn("protectMemory must be",
                      self.refused(lambda c: c.update(protectMemory=0)))
        self.assertIn("protectMemory must be",
                      self.refused(lambda c: c.update(protectMemory=[])))

    def test_unknown_keys_are_refused_at_every_object(self):
        """A typo must not read as a default, however deep it is.

        The message lists the keys that DO exist, because "unknown key
        'sesions'" on its own leaves the operator guessing at the spelling.
        """
        for path, mutate in [
            ("unknown top-level key 'webhoook'",
             lambda c: c.update(webhoook={})),
            ("web: unknown key 'rebootbutton'",
             lambda c: c["web"].update(rebootbutton=True)),
            ("webhook: unknown key 'sript'",
             lambda c: c["webhook"].update(sript="/etc/x.py")),
            ("osUpdates: unknown key 'reboot'",
             lambda c: c.update(osUpdates={"reboot": "03:00"})),
            ("users.robot: unknown key 'agnet'",
             lambda c: c["users"]["robot"].update(agnet="codex")),
            ("users.robot.sessions.main: unknown key 'cwdd'",
             lambda c: c["users"]["robot"]["sessions"]["main"].update(
                 cwdd="/tmp")),
        ]:
            text = self.refused(mutate)
            self.assertIn(path, text)
            self.assertIn("known keys:", text)

    def test_a_malformed_nesting_is_a_config_error_not_a_traceback(self):
        """These used to escape as AttributeError / TypeError / ValueError.

        `assertRaises(ConfigError)` is the assertion, and it is a narrow
        one on purpose: those three are what a `.get()`, a `dict()` and an
        `items()` on the wrong type raise, and each of them reached the
        operator as a traceback with no field name anywhere in it.
        """
        for message, mutate in [
            ("users must be an object of users",
             lambda c: c.update(users=["agent"])),
            ("users: user name must be a string, got 7",
             lambda c: c["users"].update({7: {}})),
            ("users.robot.sessions must be an object of sessions",
             lambda c: c["users"]["robot"].update(sessions=["main"])),
            ("users.robot.sessions.main must be an object",
             lambda c: c["users"]["robot"]["sessions"].update(main="codex")),
            ("users.robot.environment must be an object of environment "
             "variables",
             lambda c: c["users"]["robot"].update(environment="A=1")),
            ("users.robot.environment.PORT must be a string, got 8080",
             lambda c: c["users"]["robot"]["environment"].update(PORT=8080)),
            ("users.robot.environmentFiles must be a list of strings",
             lambda c: c["users"]["robot"].update(environmentFiles="/x.env")),
            ("users.robot.ttydPort must be a TCP port (1-65535)",
             lambda c: c["users"]["robot"].update(ttydPort="7681")),
            ("web must be an object",
             lambda c: c.update(web=["enable"])),
            ("webhook must be an object",
             lambda c: c.update(webhook="on")),
            ("webhook.hookSessionArgs must be a list of strings",
             lambda c: c["webhook"].update(hookSessionArgs="--model sonnet")),
        ]:
            self.assertIn(message, self.refused(mutate))

    def test_os_updates_still_names_the_spelling_that_turns_it_off(self):
        """`osUpdates: false` is the obvious way to write "off", and
        folding it into `{}` defaults `enable` back to true (CodeRabbit on
        PR #453). Refusing it is only half an answer without the hint."""
        text = self.refused(lambda c: c.update(osUpdates=False))
        self.assertIn("osUpdates must be an object, got False", text)
        self.assertIn("`osUpdates: {enable: false}`", text)

    def test_null_still_means_written_down_as_nothing(self):
        """An explicit null is not a type error - every backend that
        renders this config writes one for an unset value, and for the
        booleans it has always meant off (bool(None)). Changing that with
        the schema would have turned working configs into failures."""
        spec = self.spec(lambda c: c.update(
            hostLabel=None, sudoAllowlist=None, osUpdates=None,
            web={"enable": None}, webhook={"enable": None}))
        self.assertFalse(spec.web_enable)
        self.assertFalse(spec.webhook_enable)
        self.assertEqual([], spec.sudo_allowlist)
        self.assertTrue(spec.os_updates_enable)
        for user in ("agent", "robot"):
            spec = self.spec(
                lambda c, u=user: c["users"][u].update(
                    home=None, agent=None, ttydPort=None, root=None,
                    environment=None, environmentFiles=None, sessions=None))
            self.assertTrue(spec.users)

    def test_the_schema_version_is_optional_and_pinned(self):
        """No config in the field carries the key, so absent means 1. A
        version this agentbox has never heard of is refused rather than
        half-rendered - which is the whole point of having the field
        before an incompatible change needs it."""
        self.assertEqual(1, self.mod.CONFIG_SCHEMA_VERSION)
        self.spec(lambda c: c.update(schemaVersion=1))  # must not raise
        for bad in (2, 0, "1", True, 1.0):
            self.assertIn("schemaVersion must be 1",
                          self.refused(lambda c, b=bad: c.update(
                              schemaVersion=b)))

    def test_a_file_that_is_not_a_mapping_names_the_file(self):
        """The schema only ever sees a parsed value, so load_config keeps
        its own check: the operator needs the path of the file to open."""
        for text in ("[]", '"just a string"', ""):
            path = Path(self.tmp.name) / "bad.json"
            path.write_text(text)
            with self.assertRaises(self.mod.ConfigError) as caught:
                self.mod.load_config(str(path))
            self.assertIn(str(path), str(caught.exception))

    def test_nothing_is_written_when_the_config_is_refused(self):
        """The acceptance criterion that cannot be tested from Spec alone:
        validation happens before apply creates a directory, writes a file,
        adds a user or touches a unit. Rendering under `--root` is the only
        one of those a test may exercise, so it stands in for all of them -
        and the render root not existing afterwards is the assertion.
        """
        config = json.loads(CONFIG_JSON.read_text())
        config["users"]["agent"]["root"] = "false"
        cfg = Path(self.tmp.name) / "bad-root.json"
        cfg.write_text(json.dumps(config))
        out = Path(self.tmp.name) / "never-rendered"
        proc = subprocess.run(
            [sys.executable, str(AGENTBOX), "apply", "--config", str(cfg),
             "--profile", str(self.prof), "--root", str(out)],
            capture_output=True, text=True)
        self.assertEqual(2, proc.returncode, proc.stderr)
        self.assertEqual(
            ["agentbox: users.agent.root must be true, false or null, "
             "got 'false'"],
            proc.stderr.splitlines(),
            "a config error must be one line, not a traceback")
        self.assertFalse(out.exists(),
                         "apply rendered into the tree after refusing the "
                         "config")

    def test_every_config_field_the_code_reads_is_declared(self):
        """The drift guard: an undeclared field is a REFUSED config.

        Adding `data.get("newKnob")` to Spec without declaring newKnob in
        the schema does not quietly ignore it any more - the schema rejects
        every config that sets it, so the knob is unusable and every box
        configured with it fails to apply. Read out of the source rather
        than listed here, for the reason profile_payload_names is: a
        hand-copied list of a list that already exists drifts.

        The receiver table is deliberately exhaustive - a `.get()` on a
        local this test has never seen fails it, so a new one has to be
        classified as config (which schema?) or not.
        """
        mod = self.mod
        webhook = mod.BOX_SCHEMA.fields["webhook"]
        table = {
            ("Spec", "__init__"): {
                "data": mod.BOX_SCHEMA,
                "wh": webhook,
                "email": mod.BOX_SCHEMA.fields["email"],
                "web": mod.BOX_SCHEMA.fields["web"],
                "os_updates": mod.BOX_SCHEMA.fields["osUpdates"],
                "containers": mod.BOX_SCHEMA.fields["containers"],
                "secrets": mod.BOX_SCHEMA.fields["secrets"],
                "oidc": mod.BOX_SCHEMA.fields["secrets"].fields["oidc"],
                # Not config: the webhook pin shipped beside the profile's
                # own webhook.py, read from the profile's asset directory.
                "pin": None,
            },
            ("User", "__init__"): {
                "data": mod.USER_SCHEMA,
                "s or {}": mod.SESSION_SCHEMA,
            },
            ("Renderer", "user_seed"): {"s": mod.SESSION_SCHEMA},
        }
        tree = ast.parse(AGENTBOX.read_text())
        seen = set()
        for cls in [n for n in tree.body if isinstance(n, ast.ClassDef)]:
            for fn in [n for n in cls.body
                       if isinstance(n, ast.FunctionDef)]:
                where = (cls.name, fn.name)
                if where not in table:
                    continue
                for node in ast.walk(fn):
                    if not (isinstance(node, ast.Call)
                            and isinstance(node.func, ast.Attribute)
                            and node.func.attr == "get"
                            and node.args
                            and isinstance(node.args[0], ast.Constant)
                            and isinstance(node.args[0].value, str)):
                        continue
                    who = ast.unparse(node.func.value)
                    self.assertIn(
                        who, table[where],
                        f"{cls.name}.{fn.name} reads {node.args[0].value!r} "
                        f"off {who}, which this test cannot classify - is it "
                        "config? then say which schema declares it")
                    seen.add((where, who))
                    schema = table[where][who]
                    if schema is None:
                        continue
                    self.assertIn(
                        node.args[0].value, schema.fields,
                        f"{cls.name}.{fn.name} reads config field "
                        f"{node.args[0].value!r}, which no schema declares - "
                        "every config that sets it would be refused")
        self.assertEqual(
            {(w, who) for w, r in table.items() for who in r}, seen,
            "the receiver table names a local that no longer exists")


class OidcIssuerRenderTest(unittest.TestCase):
    """secrets.oidc: off by default; on, it wires broker env, dirs and caddy."""

    def render(self, oidc, domain="203.0.113.7", aliases=()):
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        config["domain"] = domain
        config["web"] = dict(config["web"], aliases=list(aliases))
        if oidc is not None:
            config["secrets"] = {"oidc": oidc}
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "root"
            cfg = Path(tmp) / "config.json"
            cfg.write_text(json.dumps(config))
            proc = subprocess.run(
                [sys.executable, str(AGENTBOX), "apply", "--config", str(cfg),
                 "--profile", str(prof), "--root", str(out)],
                capture_output=True, text=True)
            if proc.returncode != 0:
                raise mod.ConfigError(proc.stderr)
            read = lambda *p: out.joinpath(*p).read_text() if out.joinpath(*p).exists() else ""
            return (read("etc/systemd/system/agent-box-secret-broker@agent.service.d/10-host.conf"),
                    read("etc/tmpfiles.d/agent-box.conf"),
                    read("etc/agent-box/Caddyfile"))

    def test_off_by_default_renders_nothing(self):
        dropin, tmpfiles, caddy = self.render(None)
        for text in (dropin, tmpfiles, caddy):
            # The rendered tmp path may itself contain the word, so look only
            # at what the renderer wrote.
            text = text.replace(str(tempfile.gettempdir()), "")
            self.assertNotIn("OIDC", text.upper().replace("WEB-OIDC", ""))
            self.assertNotIn("agent-box-oidc", text)

    def test_on_wires_env_dirs_and_routes_on_primary_and_alias(self):
        dropin, tmpfiles, caddy = self.render(
            {"enable": True}, aliases=["box.example.org"])
        # No explicit issuer: the broker gets the default and picks the custom
        # domain (if Settings wrote one) itself, pinned at the first token.
        self.assertIn('AGENT_BOX_OIDC_DEFAULT_ISSUER=https://box.example.org/oidc', dropin)
        self.assertNotIn('AGENT_BOX_OIDC_ISSUER=', dropin)
        self.assertIn("AGENT_BOX_OIDC_PUBLIC_DIR=/var/lib/agent-box-oidc/public", dropin)
        self.assertIn("AGENT_BOX_OIDC_TARGETS_PATH=/etc/agent-box/oidc-targets.json", dropin)
        self.assertIn("AGENT_BOX_OIDC_PIN_PATH=/var/lib/agent-box-oidc/issuer", dropin)
        self.assertIn("/var/lib/agent-box-sites/agent/agent-box-domain.caddy", dropin)
        self.assertIn("ReadWritePaths=/var/lib/agent-box-oidc /run/agent-box-secrets", dropin)
        self.assertIn("d /var/lib/agent-box-oidc 0755 root root", tmpfiles)
        self.assertIn("d /var/lib/agent-box-oidc/public 0755 root root", tmpfiles)
        # The public discovery routes sit once, in the (agent_box_ui) snippet,
        # so the primary, every alias and a custom domain all serve them.
        self.assertEqual(1, caddy.count("handle /oidc/.well-known/jwks.json"))
        self.assertEqual(1, caddy.count("handle /oidc/.well-known/openid-configuration"))
        self.assertLess(caddy.index("handle /oidc/.well-known/jwks.json"),
                        caddy.index("# Delete separately"))

    def test_issuer_defaults_to_the_domain_and_can_be_set(self):
        dropin, _, _ = self.render({"enable": True}, domain="box.example.org")
        self.assertIn("AGENT_BOX_OIDC_DEFAULT_ISSUER=https://box.example.org/oidc", dropin)
        dropin, _, _ = self.render(
            {"enable": True, "issuer": "https://idp.example.org/oidc"})
        self.assertIn("AGENT_BOX_OIDC_ISSUER=https://idp.example.org/oidc", dropin)
        self.assertNotIn("AGENT_BOX_OIDC_DEFAULT_ISSUER", dropin)

    def test_targets_are_written_once_as_json(self):
        targets = {"aws:prod": {"roleArn": "arn:aws:iam::123456789012:role/box", "windowSeconds": 3600}}
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        config["secrets"] = {"oidc": {"enable": True, "targets": targets}}
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "root"
            cfg = Path(tmp) / "config.json"
            cfg.write_text(json.dumps(config))
            proc = subprocess.run(
                [sys.executable, str(AGENTBOX), "apply", "--config", str(cfg),
                 "--profile", str(prof), "--root", str(out)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            doc = json.loads(out.joinpath("etc/agent-box/oidc-targets.json").read_text())
        self.assertEqual(doc, {"targets": targets})

    def test_bad_issuer_and_missing_prerequisites_are_refused(self):
        mod = load_agentbox()
        for bad in ("http://x.example.org/oidc", "https://x.example.org/oidc?a=b",
                    "https://x.example.org/other"):
            with self.assertRaisesRegex(Exception, "secrets.oidc.issuer"):
                self.render({"enable": True, "issuer": bad})
        config = json.loads(CONFIG_JSON.read_text())
        config["secrets"] = {"enable": False, "oidc": {"enable": True}}
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(Exception, "secrets.oidc needs"):
                mod.Spec(config, build_fake_profile(tmp))


class SelfUpdateRenderTest(unittest.TestCase):
    """What `apply` puts on the box so an update can be triggered (#358)."""

    def setUp(self):
        self.mod = load_agentbox()
        self.unit = (FIXTURE / "etc/systemd/system"
                     / self.mod.UPDATE_UNIT).read_text()

    def test_update_unit_is_rendered_but_never_enabled(self):
        """On-demand only: enabling it would update on every apply.

        `cmd_apply` runs `systemctl enable --now` over Tree.units and
        `start` over the %i instances, so an update unit that appeared in
        either list would fire a fast-forward every single time the host
        configuration is applied — including the apply that an update
        itself runs, which is a loop.
        """
        self.assertIn("[Service]", self.unit)
        self.assertNotIn("[Install]", self.unit)
        self.assertIn("ExecStart=@PROFILE@/bin/agentbox update "
                      "--config @CONFIG@", self.unit)
        units = RenderTest()._rendered_units()
        self.assertNotIn(self.mod.UPDATE_UNIT, units)
        for target in ("multi-user", "sockets"):
            drop = (FIXTURE / "etc/systemd/system"
                    / f"{target}.target.d" / "10-agent-box.conf").read_text()
            self.assertNotIn(self.mod.UPDATE_UNIT, drop)

    def test_the_trigger_is_spelled_identically_everywhere(self):
        """Three places have to agree on the command, or sudo prompts.

        The sudoers grant matches on the exact command line, so the
        settings page's Update button and the command the shipped guide
        tells the agent to run must both be that same string. When they
        drifted on the NixOS side the symptom was not an error but a
        password prompt no agent can answer (issue #353).
        """
        trigger = self.mod.UPDATE_TRIGGER
        sudoers = (FIXTURE / "etc/sudoers.d/agent-box").read_text()
        guide = (FIXTURE / "etc/agent-box-guides/AGENTS.agent.md").read_text()
        for user in ("agent", "robot"):
            line = [x for x in sudoers.splitlines()
                    if x.startswith(f"{user} ALL=")]
            self.assertTrue(line, f"no sudoers line for {user}")
            self.assertIn(trigger, line[0])
        settings = (FIXTURE / "etc/systemd/system"
                    / "agent-box-settings@agent.service.d"
                    / "10-host.conf").read_text()
        self.assertIn(f'Environment="AGENT_BOX_UPDATE_CMD=/usr/bin/sudo -n '
                      f'{trigger}"', settings)
        self.assertIn(
            f'Environment="AGENT_BOX_UPDATE_UNIT={self.mod.UPDATE_UNIT}"',
            settings)
        self.assertIn("## Updating", guide)
        self.assertIn(trigger, guide)

    def test_only_the_root_user_may_reboot_the_box(self):
        """Maintenance's "Restart agent-box", and the boundary it respects.

        "Restart all" bounces the caller's OWN unit and needs no sudo at
        all; a reboot takes every user's sessions down with it. So the
        grant and the variable that unlocks the card go to the root user
        alone — otherwise a second terminal user's page is a button that
        kills the first user's work, which is the same thing the per-user
        password helper grant exists to prevent.
        """
        trigger = self.mod.REBOOT_TRIGGER
        sudoers = (FIXTURE / "etc/sudoers.d/agent-box").read_text()
        lines = {line.split()[0]: line for line in sudoers.splitlines()
                 if " ALL=" in line}
        self.assertIn(trigger, lines["agent"])
        self.assertNotIn(trigger, lines["robot"],
                         "a non-root terminal user was granted the reboot")
        # Same string on both sides of sudo, or the grant does not match
        # the command and sudo asks for a password instead (issue #353).
        want = f'Environment="AGENT_BOX_REBOOT_CMD=/usr/bin/sudo -n {trigger}"'
        for user, present in (("agent", True), ("robot", False)):
            conf = (FIXTURE / "etc/systemd/system"
                    / f"agent-box-settings@{user}.service.d"
                    / "10-host.conf").read_text()
            self.assertEqual(present, want in conf,
                             f"AGENT_BOX_REBOOT_CMD for {user}")
        # --no-block is not decoration: the daemon has to answer the
        # request before systemd starts stopping units, and it is one of
        # the units being stopped.
        self.assertIn("--no-block", trigger)

    def test_turning_the_reboot_button_off_takes_the_grant_with_it(self):
        """The knob is not just cosmetic. A box that hides the card while
        keeping `sudo systemctl reboot` in sudoers would have given away
        the whole point of turning it off — the button is the visible
        half, the grant is the half that matters."""
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        config["web"] = dict(config.get("web") or {}, rebootButton=False)
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "no-reboot"
            spec = mod.Spec(config, prof)
            self.assertFalse(spec.reboot_button)
            tree = mod.Renderer(spec, prof, root=out).render()
            sudoers = tree.files[str(out / "etc/sudoers.d/agent-box")][0]
            self.assertNotIn(mod.REBOOT_TRIGGER, sudoers)
            conf = tree.files[str(out / "etc/systemd/system"
                                  / "agent-box-settings@agent.service.d"
                                  / "10-host.conf")][0]
            self.assertNotIn("AGENT_BOX_REBOOT_CMD", conf)

    def test_a_quoted_false_does_not_hand_out_the_reboot(self):
        """The trap the other booleans here guard: a string is truthy, so
        `rebootButton: "false"` would grant the very thing it was written
        to withhold. null still means off."""
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            for bad in ("false", "true", 1):
                config["web"] = dict(config.get("web") or {},
                                     rebootButton=bad)
                with self.assertRaises(mod.ConfigError, msg=repr(bad)):
                    mod.Spec(config, prof)

    def test_a_console_box_has_no_reboot_button_to_gate(self):
        """No web, no settings page, no card — and therefore no reason to
        hand anyone a root reboot. The grant follows the button, not the
        default."""
        mod = load_agentbox()
        config = json.loads(CONFIG_JSON.read_text())
        config["web"] = {"enable": False}
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "console"
            spec = mod.Spec(config, prof)
            self.assertFalse(spec.reboot_button)
            tree = mod.Renderer(spec, prof, root=out).render()
            self.assertNotIn(
                mod.REBOOT_TRIGGER,
                tree.files[str(out / "etc/sudoers.d/agent-box")][0])

    def test_repo_and_rev_come_from_the_profile_not_the_config(self):
        """The profile records what is installed; the config can be stale.

        tests/native/config.json still carries the placeholder `repo:`/
        `rev:` pair, and the fake profile's manifest disagrees with it —
        the manifest has to win, or a native box goes on advertising a rev
        of forty zeroes on its settings page (issue #358's second open
        question).
        """
        settings = (FIXTURE / "etc/systemd/system"
                    / "agent-box-settings@agent.service.d"
                    / "10-host.conf").read_text()
        config = json.loads(CONFIG_JSON.read_text())
        self.assertEqual(config["rev"], "0" * 40)
        self.assertIn(f'Environment="AGENT_BOX_REV={FAKE_REV}"', settings)
        self.assertIn(f'Environment="AGENT_BOX_REPO={FAKE_REPO}"', settings)


class SelfUpdateLogicTest(unittest.TestCase):
    """The refusals and the verification, without a network or a nix."""

    def setUp(self):
        self.mod = load_agentbox()
        self.calls = []
        self.mod.run = self._record

    @contextlib.contextmanager
    def quiet(self):
        """An update narrates itself to the journal; a test need not.

        Without this the progress lines are the last thing in the build
        log, which is exactly what the flake check shows on a failure.
        """
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            yield buf

    def _record(self, cmd, check=True, capture=False):
        self.calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def _source(self, target=None, fail=None):
        """Stand in for agent-box-source, and record how it was driven.

        The tree manager is a shell payload with its own test file
        (tests/test-source-tree.sh, flake check `source-tree`), which is
        where the fast-forward guard and the realign are pinned. What
        belongs HERE is the other half: that cmd_update asks it the right
        question, and that its refusal reaches the journal as a reason
        rather than a traceback.
        """
        self.source_calls = []

        def call(profile, verb, *rest, **kw):
            self.source_calls.append((verb, list(rest), kw))
            if fail:
                raise self.mod.UpdateError(fail)
            return target
        self.mod.source_tree = call

    def _args(self, prof, **over):
        import argparse
        base = dict(profile=str(prof), post_switch=False, repo=None, rev=None,
                    branch=None, src="/var/lib/agent-box/src", force=False,
                    check=False, config="/etc/agent-box/x.json",
                    no_restart_sessions=False, from_generation=None,
                    from_rev=None)
        base.update(over)
        return argparse.Namespace(**base)

    def test_flake_url_parsing(self):
        parse = self.mod.parse_flake_url
        self.assertEqual(parse(f"github:{FAKE_REPO}/{FAKE_REV}"),
                         (FAKE_REPO, FAKE_REV))
        # The locked `url` nix records in manifest.json carries a narHash
        # query after the rev; the rev must still be found.
        self.assertEqual(
            parse(f"github:{FAKE_REPO}/{FAKE_REV}?narHash=sha256-abc%3D"),
            (FAKE_REPO, FAKE_REV))
        self.assertEqual(
            parse(f"github:{FAKE_REPO}?narHash=sha256-abc%3D"),
            (FAKE_REPO, None))
        self.assertEqual(
            parse(f"github:{FAKE_REPO}/master?narHash=sha256-abc%3D"),
            (FAKE_REPO, None))
        # An unlocked entry: a repo, but no rev to compare against.
        self.assertEqual(parse("github:defangdevs/agent-box"),
                         ("defangdevs/agent-box", None))
        # A branch is a ref, not a rev — it must not be mistaken for one.
        self.assertEqual(parse("github:defangdevs/agent-box/master"),
                         ("defangdevs/agent-box", None))
        self.assertEqual(parse("path:/etc/agent-box"), (None, None))
        self.assertEqual(parse(None), (None, None))
        # A box that has updated at least once is installed from its own
        # source tree (issue #242). That URL names a rev and no repo — half
        # the answer, which is why profile_origin asks source_repo for the
        # other half rather than treating this as "unknown".
        self.assertEqual(
            parse(f"git+file:///var/lib/agent-box/src?rev={FAKE_REV}"),
            (None, FAKE_REV))
        self.assertEqual(
            parse(f"git+file:///var/lib/agent-box/src?ref=master&rev={FAKE_REV}"),
            (None, FAKE_REV))
        # No rev in the query: nothing to compare a target against, and it
        # must not be confused for one.
        self.assertEqual(parse("git+file:///var/lib/agent-box/src"),
                         (None, None))
        self.assertEqual(parse("git+file:///var/lib/agent-box/src?ref=master"),
                         (None, None))

    def test_manifest_element_handles_both_nix_shapes(self):
        """nix >= 2.20 keys elements by name; older nix uses a list."""
        element = {"attrPath": "packages.x86_64-linux.runtime",
                   "url": f"github:{FAKE_REPO}/{FAKE_REV}"}
        name, got = self.mod.manifest_element(
            {"version": 3, "elements": {"runtime": element}})
        self.assertEqual((name, got), ("runtime", element))
        name, got = self.mod.manifest_element(
            {"version": 2, "elements": [element]})
        self.assertEqual((name, got), ("0", element),
                         "an indexed element must yield the index `nix "
                         "profile remove` takes")
        self.assertEqual(self.mod.manifest_element({}), (None, None))

    def test_already_current_is_not_an_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            self._source(FAKE_REV)
            with self.quiet():
                self.assertEqual(self.mod.cmd_update(self._args(prof)), 0)
        self.assertEqual(self.calls, [],
                         "an already-current box must not touch its profile")
        self.assertEqual(self.source_calls[0][0], "pull")
        self.assertEqual(self.source_calls[0][2]["rev"], FAKE_REV,
                         "the running rev is the fast-forward baseline")

    def test_non_fast_forward_is_refused(self):
        """A refusal from the tree manager stops the update, here too.

        A target that is not strictly ahead means rewritten history or a
        replay of an older, possibly vulnerable rev. `git merge --ff-only`
        inside agent-box-source is what says so now (issue #242); what this
        pins is that its non-zero exit reaches the profile switch as a
        refusal and not as a rev to install.
        """
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            self._source(fail="refusing update: 2222 is not a fast-forward")
            with self.quiet(), self.assertRaises(self.mod.UpdateError) as cm:
                self.mod.cmd_update(self._args(prof))
        self.assertIn("fast-forward", str(cm.exception))
        self.assertEqual(self.calls, [],
                         "a refused update must not touch the profile")

    def test_force_skips_the_check_but_check_mode_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            self._source("2" * 40)
            with self.quiet():
                self.assertEqual(
                    self.mod.cmd_update(self._args(prof, check=True)), 0)
            self.assertEqual(self.calls, [])
            # --check asks a question. It must not be the verb that MOVES
            # the tree, or "is there an update" would half-apply one.
            self.assertEqual([c[0] for c in self.source_calls], ["check"])
            # And it must ask about the SAME branch the update would take,
            # or `--check --branch stable` reports the default branch's tip
            # and the update that follows moves somewhere else.
            self._source("2" * 40)
            with self.quiet():
                self.mod.cmd_update(
                    self._args(prof, check=True, branch="stable"))
            self.assertEqual(self.source_calls[0][2]["branch"], "stable")
            # --force is carried through to the tree manager, which owns the
            # guard it skips; the renderer does not second-guess ancestry.
            self._source("2" * 40)
            with self.quiet(), self.assertRaises(self.mod.UpdateError):
                self.mod.cmd_update(self._args(prof, force=True))
            self.assertTrue(self.source_calls[0][2]["force"])
            self.assertTrue(any("build" in c for c in self.calls))

    def test_a_no_op_install_is_reported_as_a_failure(self):
        """"Still on the old rev" must never be reported as success.

        Installing over an existing entry can exit non-fatally and leave
        the old profile in place; the following `apply` then says "0
        change(s)" and the box looks updated while running the previous
        release (observed by hand on a live native box, issue #358). The
        profile is therefore re-read afterwards and disagreement is fatal.
        """
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)   # manifest keeps saying FAKE_REV
            self._source("2" * 40)
            with self.quiet(), self.assertRaises(self.mod.UpdateError) as cm:
                self.mod.cmd_update(self._args(prof))
        self.assertIn("refusing to call that an update", str(cm.exception))
        installs = [c for c in self.calls if "install" in c]
        removes = [c for c in self.calls if "remove" in c]
        # The box installs out of its OWN tree, not out of GitHub (issue
        # #242) — and ?rev= is what makes the profile manifest record which
        # commit that was, which is how the next run reads its own baseline.
        self.assertTrue(
            any("git+file:///var/lib/agent-box/src"
                f"?rev={'2' * 40}#runtime" in a
                for c in self.calls for a in c),
            f"no local-tree flake in {self.calls}")
        self.assertTrue(removes and installs,
                        "the switch is remove-then-install, not a bare "
                        "install")
        self.assertLess(self.calls.index(removes[0]),
                        self.calls.index(installs[0]))

    def test_the_live_profile_never_loses_its_runtime_during_a_switch(self):
        """Issue #957: the supervisor reads <profile>/bin while we update.

        remove + install on the live profile left it empty between the two,
        so sleep and flock vanished. The edits belong on a staging profile;
        the live one may only be moved by the single closing `--set`.
        """
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            self._source("2" * 40)
            with self.quiet(), self.assertRaises(self.mod.UpdateError):
                self.mod.cmd_update(self._args(prof))
        live = str(prof)
        for call in self.calls:
            if "remove" in call or "install" in call:
                self.assertNotIn(live, call, call)
        touching = [c for c in self.calls
                    if c[:3] == ["nix-env", "--profile", live]]
        self.assertEqual(len(touching), 1, touching)
        self.assertIn("--set", touching[0])

    def test_each_switch_stages_on_its_own_profile_name(self):
        """A fixed `<profile>-staging` let concurrent updates (or a sibling
        profile of that name) clear each other's links."""
        stages = []
        for _ in range(2):
            self.calls.clear()
            with tempfile.TemporaryDirectory() as tmp:
                prof = build_fake_profile(tmp)
                self.mod.switch_profile(prof, "agent-box", "flake")
            stages.append(self.calls[0][2])
        self.assertNotEqual(stages[0], stages[1])
        for stage in stages:
            self.assertIn("-staging-", stage)

    def test_a_failed_build_is_reported_and_leaves_the_profile_alone(self):
        """`main` catches ConfigError and UpdateError — nothing else.

        A substitution or evaluation failure is the likeliest way an update
        stops, and it must read as a reason in the journal rather than a
        traceback. The profile is untouched at that point, so the "services
        restart" notice must not have been sent yet either.
        """
        def fail_on_build(cmd, check=True, capture=False):
            self.calls.append(list(cmd))
            if "build" in cmd:
                raise subprocess.CalledProcessError(1, cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        self.mod.run = fail_on_build
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            self._source("2" * 40)
            with self.quiet() as out, \
                    self.assertRaises(self.mod.UpdateError) as cm:
                self.mod.cmd_update(self._args(prof))
        self.assertIn("failed", str(cm.exception))
        self.assertNotIn("services restart", out.getvalue())
        for call in self.calls:
            self.assertNotIn("remove", call)
            self.assertNotIn("install", call)

    def test_restart_covers_every_daemon_the_profile_swap_invalidated(self):
        """apply reports no change after a swap, so this list is the fix.

        Unit text names <profile>/bin/..., a path that does not move, so
        nothing looks changed while every daemon still runs the old code.
        What is live is read from systemd, not derived from the config —
        the recovery path has to work when the config is the very thing the
        new release choked on.
        """
        live = {
            "agent-web-auth-secrets.service": ["agent-web-auth-secrets.service"],
            "agent-web-terminal@*.service": ["agent-web-terminal@agent.service"],
            "agent-box-settings@*.socket": ["agent-box-settings@agent.socket"],
            "agent-box-settings@*.service": ["agent-box-settings@agent.service"],
            "agent-box-webhook@*.socket": ["agent-box-webhook@agent.socket"],
            # Deliberately stopped by the operator: not listed, not restarted.
            "agent-box-webhook@*.service": [],
            "agent-box-reboot-helper.service": [
                "agent-box-reboot-helper.service"],
            "caddy.service": ["caddy.service"],
            "agent-box@*.service": ["agent-box@agent.service",
                                    "agent-box@robot.service"],
        }
        self.mod.active_units = lambda pattern: live[pattern]
        with self.quiet():
            restarted = self.mod.restart_units()
        self.assertNotIn("agent-box-webhook@agent.service", restarted)
        for unit in ("agent-web-auth-secrets.service",
                     "agent-web-terminal@agent.service",
                     "agent-box-settings@agent.socket",
                     "agent-box-webhook@agent.socket",
                     "agent-box-reboot-helper.service",
                     "caddy.service"):
            self.assertIn(unit, restarted)
        # Sessions last: the agent that asked for the update is in one.
        self.assertEqual(
            restarted[-2:],
            ["agent-box@agent.service", "agent-box@robot.service"])
        with self.quiet():
            skipped = self.mod.restart_units(restart_sessions=False)
        self.assertNotIn("agent-box@agent.service", skipped)

    def test_restart_skips_a_unit_a_dependency_already_restarted(self):
        """Restarting auth-secrets restarts caddy; a second restart is an outage.

        Issue #809: caddy is RequiredBy agent-web-auth-secrets, so the first
        restart already bounced it (and fail2ban, PartOf caddy). The explicit
        restart that followed stopped fail2ban mid-start and hung for 3 min.
        """
        live = {p: [] for p in self.mod.RESTART_PATTERNS}
        live["agent-web-auth-secrets.service"] = [
            "agent-web-auth-secrets.service"]
        live["caddy.service"] = ["caddy.service"]
        live["agent-box@*.service"] = []
        self.mod.active_units = lambda pattern: live[pattern]
        self.mod.started_since = (
            lambda unit, mark: unit == "caddy.service")
        with self.quiet():
            restarted = self.mod.restart_units()
        self.assertEqual(restarted, ["agent-web-auth-secrets.service"])

    def test_a_profile_with_no_generation_still_recovers(self):
        """`--from-generation None` must not reach phase two.

        profile_generation() is None when the profile path is not a
        generation symlink. Passing str(None) would make phase two's
        rollback raise ValueError inside the except handler that exists to
        recover the box — no rollback, no re-apply, no wall notice, and a
        traceback where an operator wanted a working box.

        The flag is built at the very end of phase one, so the switch has
        to VERIFY for the assertion to see anything: a fake install that
        lands the target rev gets us there, and the handover is captured
        from subprocess.run, which is what phase one starts the child with.
        """
        target = "2" * 40
        child = []
        real_run = subprocess.run
        self.addCleanup(setattr, subprocess, "run", real_run)
        subprocess.run = lambda cmd, *a, **k: (
            child.extend(cmd) or subprocess.CompletedProcess(cmd, 0))
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)          # a plain dir, no symlink
            self.assertIsNone(self.mod.profile_generation(prof))
            self._source(target)

            def install(cmd, check=True, capture=False):
                self.calls.append(list(cmd))
                if "install" in cmd:
                    manifest = prof / "manifest.json"
                    data = json.loads(manifest.read_text())
                    data["elements"]["runtime"]["url"] = (
                        f"github:{FAKE_REPO}/{target}")
                    manifest.write_text(json.dumps(data))
                return subprocess.CompletedProcess(cmd, 0, "", "")

            self.mod.run = install
            with self.quiet():
                self.assertEqual(self.mod.cmd_update(self._args(prof)), 0)
        self.assertTrue(child, "phase one never handed over to phase two")
        self.assertIn("--post-switch", child)
        self.assertNotIn("--from-generation", child)
        for arg in child:
            self.assertNotEqual(arg, "None")
        for call in self.calls:
            self.assertNotIn("None", call)

    def test_a_stalled_source_tree_is_bounded(self):
        """The update unit sets TimeoutStartSec=infinity, so nothing else is.

        A fetch that hangs rather than fails would leave
        agent-box-update.service active forever and the settings page
        reporting an update in progress. The bound belongs here, and its
        expiry has to read like every other refused update.
        """
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            self.mod.SOURCE_TIMEOUT = 0.2
            cli = prof / "bin" / "agent-box-source"
            cli.write_text("#!/bin/sh\nsleep 30\n")
            os.chmod(cli, 0o755)
            with self.quiet(), self.assertRaises(self.mod.UpdateError) as cm:
                self.mod.cmd_update(self._args(prof))
        self.assertIn("timed out", str(cm.exception))
        self.assertEqual(self.calls, [],
                         "a stalled pull must not touch the profile")

    def test_a_source_tree_failure_is_reported_not_raised(self):
        """`main` catches ConfigError and UpdateError — nothing else.

        The real source_tree, against a real (failing) agent-box-source, so
        this covers the wrapper rather than the stub: a tree that cannot be
        fetched must read as a reason in the journal, and must not reach the
        profile switch with an empty rev.
        """
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            cli = prof / "bin" / "agent-box-source"
            cli.write_text("#!/bin/sh\n"
                           "echo 'agent-box-source: fetch failed' >&2\n"
                           "exit 1\n")
            os.chmod(cli, 0o755)
            err = io.StringIO()
            with self.quiet(), contextlib.redirect_stderr(err), \
                    self.assertRaises(self.mod.UpdateError) as cm:
                self.mod.cmd_update(self._args(prof))
        self.assertIn("agent-box-source", str(cm.exception))
        self.assertIn("fetch failed", err.getvalue(),
                      "the payload's own reason has to reach the journal")
        self.assertEqual(self.calls, [],
                         "a failed pull must not touch the profile")


class WorkspaceTest(unittest.TestCase):
    """`agentbox workspace add` (issue #1088): extra users merge into apply."""

    def setUp(self):
        self.mod = load_agentbox()

    def test_add_records_and_merges_without_touching_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = str(Path(tmp) / "workspaces.json")
            with mock.patch("pwd.getpwnam", side_effect=KeyError):
                rc = self.mod.cmd_workspace(argparse.Namespace(
                    action="add", name="research", config=str(CONFIG_JSON),
                    profile=None, state=state, no_apply=True))
            self.assertEqual(rc, 0)
            self.assertEqual(self.mod.load_workspaces(state), ["research"])
            data = self.mod.load_config(str(CONFIG_JSON))
            merged = self.mod.merge_workspaces(data, state)
            self.assertIn("research", merged["users"])
            self.assertNotIn("research", data["users"])
            self.mod.Spec(merged, str(Path(tmp)))  # still a valid box

    def test_recorded_names_do_not_change_the_root_user(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "workspaces.json"
            state.write_text('{"workspaces": ["aardvark"]}')
            data = {"users": {"agent": {}, "zed": {}}}
            merged = self.mod.merge_workspaces(data, str(state))
            self.assertTrue(merged["users"]["agent"]["root"])
            self.assertNotIn("root", merged["users"]["aardvark"])
            self.assertEqual(data, {"users": {"agent": {}, "zed": {}}})

    def test_projects_secrets_for_users_with_a_hash(self):
        spec = mock.Mock(web_enable=True)
        spec.users = [mock.Mock(), mock.Mock()]
        spec.users[0].name, spec.users[1].name = "agent", "research"
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "agent.hash").write_text("H\n")
            (Path(tmp) / "research.hash").write_text("H\n")
            with mock.patch.object(self.mod, "write_auth_env") as wae:
                self.mod.project_web_secrets(spec, etc=tmp)
            self.assertEqual([n for n, _ in wae.call_args[0][0]],
                             ["agent", "research"])
            spec.web_enable = False
            with mock.patch.object(self.mod, "write_auth_env") as wae:
                self.mod.project_web_secrets(spec, etc=tmp)
            wae.assert_not_called()

    def test_bad_and_taken_names_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = str(Path(tmp) / "workspaces.json")
            for name in ("Bad Name", "../x", "", "research\n"):
                with self.assertRaises(self.mod.ConfigError):
                    self.mod.cmd_workspace(argparse.Namespace(
                        action="add", name=name, config=str(CONFIG_JSON),
                        profile=None, state=state, no_apply=True))
            with mock.patch("pwd.getpwnam", return_value=object()):
                with self.assertRaises(self.mod.ConfigError):
                    self.mod.cmd_workspace(argparse.Namespace(
                        action="add", name="nobody", config=str(CONFIG_JSON),
                        profile=None, state=state, no_apply=True))
            self.assertFalse(Path(state).exists())


class WorkspaceWebHashTest(unittest.TestCase):
    """A new web user gets a hash before apply lists it (CodeRabbit, #1091)."""

    def test_copies_root_hash_once_and_never_overwrites(self):
        mod = load_agentbox()
        spec = mock.Mock(web_enable=True)
        spec.root_user.name = "agent"
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "agent.hash").write_text("HASH\n")
            mod.ensure_web_hash(spec, "research", etc=tmp)
            new = Path(tmp) / "research.hash"
            self.assertEqual(new.read_text(), "HASH\n")
            self.assertEqual(new.stat().st_mode & 0o777, 0o600)
            new.write_text("OWN\n")
            mod.ensure_web_hash(spec, "research", etc=tmp)
            self.assertEqual(new.read_text(), "OWN\n")

    def test_refuses_without_a_source_hash_and_skips_when_web_off(self):
        mod = load_agentbox()
        spec = mock.Mock(web_enable=True)
        spec.root_user.name = "agent"
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(mod.ConfigError):
                mod.ensure_web_hash(spec, "research", etc=tmp)
            spec.web_enable = False
            mod.ensure_web_hash(spec, "research", etc=tmp)
            self.assertFalse((Path(tmp) / "research.hash").exists())


class ApplyActivationTest(unittest.TestCase):
    """What `agentbox apply` does when a host command says no (issue #526).

    Applying used to run its systemctl calls with `check=False` and then
    print "apply complete" over whatever they had said, so a first boot, an
    update or an operator at a prompt got a green line for a box whose
    caddy never came up. These tests inject a failure at each phase and
    assert both halves of the fix: the exit status, and that the reason
    survives into the output instead of being swallowed.

    Nothing here touches the host. The live path writes to absolute paths
    under /etc, so the render's file, link and removal lists are emptied
    before `cmd_apply` sees them (`extra_files` is how a test puts one
    back, for the validation phase) and every command is answered from a
    table rather than run.
    """

    # What `systemctl show` says about a unit that is doing its job.
    LIVE = ("LoadState=loaded\nActiveState=active\nSubState=running\n"
            "Type=simple\nRemainAfterExit=no\n")

    def setUp(self):
        self.mod = load_agentbox()
        self.calls = []
        self.fail_when = []      # substrings of a command line that fails
        self.raise_when = []     # ... and of one whose binary is missing
        self.unit_show = {}      # unit -> `systemctl show` output
        self.stale = []          # what systemd_units_live reports
        self.extra_files = {}    # path -> text, the only files rendered
        self.caddy_stub = None   # shell body for the profile's caddy
        self.mod.run = self._run
        self.mod.write_if_changed = lambda *a, **k: False
        self.mod.remove_if_ours = lambda *a, **k: False
        self.mod.link_if_changed = lambda *a, **k: False
        # Two questions about the box this test is running on, pinned so
        # the answers are the test's own: whether the kernel has a zram
        # module, and whether the web secrets have been projected into
        # /run yet. A real /run/agent-box-web/env would also drag a live
        # box's password hash into the test environment.
        self.mod.zram_module_available = lambda: True
        self.mod.AUTH_ENV_FILE = "/nonexistent/agent-box-web/env"
        real_render = self.mod.Renderer.render
        extra = self.extra_files

        def render_into_memory(rend):
            tree = real_render(rend)
            tree.files.clear()
            tree.dirs.clear()
            tree.links.clear()
            tree.remove.clear()
            for path, text in extra.items():
                tree.files[path] = (text, 0o440)
            return tree

        self.mod.Renderer.render = render_into_memory

    def _run(self, cmd, check=True, capture=False):
        cmd = [str(c) for c in cmd]
        self.calls.append(cmd)
        text = " ".join(cmd)
        if cmd[0] == "visudo":
            # Really run: the point of the validation tests is what visudo
            # itself makes of the rendered file, so this one command is not
            # answered from the table.
            return subprocess.run(cmd, text=True, capture_output=True)
        if cmd[:2] == ["systemctl", "show"]:
            return subprocess.CompletedProcess(
                cmd, 0, self.unit_show.get(cmd[2], self.LIVE), "")
        if cmd[:2] == ["systemctl", "list-unit-files"]:
            prefix = cmd[-1].rstrip("*")
            return subprocess.CompletedProcess(
                cmd, 0, "".join(f"{u} enabled\n" for u in self.stale
                                if u.startswith(prefix)), "")
        for pattern in self.raise_when:
            if pattern in text:
                raise FileNotFoundError(2, "No such file or directory",
                                        cmd[0])
        for pattern in self.fail_when:
            if pattern in text:
                if check:
                    raise subprocess.CalledProcessError(1, cmd)
                return subprocess.CompletedProcess(
                    cmd, 1, "", f"{cmd[0]}: it did not work\n")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def apply(self, **over):
        """Run the live apply and return (rc, stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            if self.caddy_stub is not None:
                (prof / "bin" / "caddy").write_text(self.caddy_stub)
                os.chmod(prof / "bin" / "caddy", 0o755)
            args = argparse.Namespace(
                config=str(CONFIG_JSON), profile=str(prof), root=None,
                dry_run=False, first_boot=False, settle_delay=0)
            for key, value in over.items():
                setattr(args, key, value)
            # Every login reads as missing, so `useradd` is classified on
            # every run rather than only on a box that lacks these users.
            with contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err), \
                    mock.patch("pwd.getpwnam", side_effect=KeyError):
                rc = self.mod.cmd_apply(args)
        return rc, out.getvalue(), err.getvalue()

    def assertFailed(self, rc, out, err, *expected):
        self.assertEqual(rc, 1, f"apply should have failed\n{out}\n{err}")
        self.assertNotIn("apply complete", out,
                         "the success line must never be printed over a "
                         "required failure")
        self.assertIn("apply FAILED", err)
        for text in expected:
            self.assertIn(text, err)

    def systemctl_calls(self):
        return [c for c in self.calls if c[0] == "systemctl"]

    # -- the baseline --------------------------------------------------------

    def test_a_clean_apply_still_reports_complete(self):
        rc, out, err = self.apply()
        self.assertEqual(rc, 0, err)
        self.assertIn("apply complete", out)
        self.assertNotIn("apply FAILED", err)

    # -- phase 4: activation -------------------------------------------------

    def test_existing_apply_activates_and_refreshes_tcp_mitigation(self):
        rc, out, err = self.apply()
        self.assertEqual(rc, 0, err)
        unit = self.mod.CVE_2026_98432_UNIT
        self.assertIn(["systemctl", "enable", "--now", unit], self.calls)
        self.assertIn(["systemctl", "reload-or-restart", unit], self.calls)
        self.assertIn(["systemctl", "show", unit],
                      [call[:3] for call in self.calls])

    def test_changed_settings_environment_refreshes_only_active_daemons(self):
        path = "/etc/agent-box/units/agent-box-settings-agent.env"
        self.extra_files[path] = "AGENT_BOX_PORTAL_REDIRECT_URL=https://x.test/new\n"
        self.mod.write_if_changed = lambda p, *args: p == path
        self.mod.active_units = lambda pattern: (
            ["agent-box-settings@agent.service"]
            if pattern == "agent-box-settings@agent.service" else [])
        rc, out, err = self.apply()
        self.assertEqual(rc, 0, err)
        self.assertIn(["systemctl", "restart", "agent-box-settings@agent.service"], self.calls)
        self.calls.clear()
        self.mod.write_if_changed = lambda *args: False
        rc, out, err = self.apply()
        self.assertEqual(rc, 0, err)
        self.assertNotIn(["systemctl", "restart", "agent-box-settings@agent.service"], self.calls)
        self.calls.clear()
        self.mod.write_if_changed = lambda p, *args: p == path
        self.mod.active_units = lambda pattern: []
        rc, out, err = self.apply()
        self.assertEqual(rc, 0, err)
        self.assertNotIn(["systemctl", "restart", "agent-box-settings@agent.service"], self.calls)

    def test_changed_settings_dropin_refreshes_only_active_daemons(self):
        # The secret broker bindings live in the unit's host drop-in, so
        # toggling secrets must reach a daemon that is already running.
        unit = "agent-box-settings@agent.service"
        path = "/etc/systemd/system/agent-box-settings@agent.service.d/10-host.conf"
        self.extra_files[path] = "[Service]\nEnvironment=\"X=1\"\n"
        self.mod.write_if_changed = lambda p, *args: p == path
        self.mod.active_units = lambda pattern: [unit] if pattern == unit else []
        rc, out, err = self.apply()
        self.assertEqual(rc, 0, err)
        self.assertIn(["systemctl", "restart", unit], self.calls)
        self.calls.clear()
        # Unchanged re-apply: no restart.
        self.mod.write_if_changed = lambda *args: False
        rc, out, err = self.apply()
        self.assertEqual(rc, 0, err)
        self.assertNotIn(["systemctl", "restart", unit], self.calls)
        self.calls.clear()
        # Changed but not running: left to the start that follows.
        self.mod.write_if_changed = lambda p, *args: p == path
        self.mod.active_units = lambda pattern: []
        rc, out, err = self.apply()
        self.assertEqual(rc, 0, err)
        self.assertNotIn(["systemctl", "restart", unit], self.calls)

    def test_changed_reboot_helper_unit_restarts_an_active_helper(self):
        # Issue #1054 review: the helper authorizes one uid read from its
        # unit's environment at start, and `enable --now` leaves an active
        # unit alone, so a changed root user needs an explicit restart.
        unit = self.mod.REBOOT_HELPER_UNIT
        path = "/etc/systemd/system/" + unit
        self.extra_files[path] = "[Service]\n"
        self.mod.write_if_changed = lambda p, *args: p == path
        self.mod.active_units = lambda pattern: (
            [unit] if pattern == unit else [])
        rc, out, err = self.apply()
        self.assertEqual(rc, 0, err)
        self.assertIn(["systemctl", "restart", unit], self.calls)
        self.calls.clear()
        self.mod.write_if_changed = lambda *args: False
        rc, out, err = self.apply()
        self.assertEqual(rc, 0, err)
        self.assertNotIn(["systemctl", "restart", unit], self.calls)

    def test_a_failed_settings_environment_refresh_fails_apply(self):
        path = "/etc/agent-box/units/agent-box-settings-agent.env"
        self.extra_files[path] = "AGENT_BOX_PORTAL_REDIRECT_URL=https://x.test/new\n"
        self.mod.write_if_changed = lambda p, *args: p == path
        self.mod.active_units = lambda pattern: (
            ["agent-box-settings@agent.service"]
            if pattern == "agent-box-settings@agent.service" else [])
        self.fail_when = ["restart agent-box-settings@agent.service"]
        rc, out, err = self.apply()
        self.assertFailed(rc, out, err, "refresh agent-box-settings@agent.service")

    def test_invalid_tcp_mitigation_fails_before_activation(self):
        self.extra_files[self.mod.CVE_2026_98432_RULES] = (
            SRC / "cve-2026-98432.nft").read_text()
        self.fail_when = ["nft --check --file"]
        rc, out, err = self.apply()
        self.assertFailed(rc, out, err, "validate IPv4 TCP IP-options mitigation")
        self.assertNotIn(["systemctl", "daemon-reload"], self.calls)

    def test_tcp_mitigation_failure_fails_existing_apply(self):
        self.fail_when = ["reload-or-restart agent-box-cve-2026-98432.service"]
        rc, out, err = self.apply()
        self.assertFailed(rc, out, err, "refresh IPv4 TCP IP-options mitigation")

    def test_a_required_unit_that_will_not_start_fails_apply(self):
        self.fail_when = ["enable --now caddy.service"]
        rc, out, err = self.apply()
        self.assertFailed(rc, out, err, "start caddy.service",
                          "it did not work")

    def test_a_session_instance_that_will_not_start_fails_apply(self):
        """A %i instance is started, never enabled - same requirement."""
        self.fail_when = ["start agent-box@agent.service"]
        rc, out, err = self.apply()
        self.assertFailed(rc, out, err, "start agent-box@agent.service")

    def test_a_reload_that_fails_restarts_caddy_instead(self):
        """The #608 transition: a reload cannot move the admin endpoint.

        `caddy reload` with no --address reads the endpoint out of the
        config it is handed, so the commit that moved the admin API to a
        unix socket made every reload on an already-running caddy talk to
        a socket nothing was listening on. That is a required action, so
        apply exited non-zero and every native box rolled its update back.
        A restart is what moves an endpoint, and apply must reach for it.
        """
        self.fail_when = ["reload caddy.service"]
        rc, out, err = self.apply()
        self.assertEqual(rc, 0, f"apply should have recovered:\n{out}\n{err}")
        ran = [" ".join(c) for c in self.calls]
        self.assertIn("systemctl restart caddy.service", ran,
                      f"a failed reload must be followed by a restart: {ran}")

    def test_a_failed_caddy_reload_and_restart_fails_apply(self):
        """The restart is the REQUIRED half: if it cannot come up, say so."""
        self.fail_when = ["reload caddy.service", "restart caddy.service"]
        rc, out, err = self.apply()
        self.assertFailed(rc, out, err, "restart caddy.service")

    def test_failed_tmpfiles_fails_apply(self):
        """The runtime dirs, ~/sites and the downloads tree come from it."""
        self.fail_when = ["systemd-tmpfiles"]
        rc, out, err = self.apply()
        self.assertFailed(rc, out, err, "systemd-tmpfiles")

    def test_failed_daemon_reload_fails_apply_without_a_traceback(self):
        """It used to raise: check=True, with nothing catching it."""
        self.fail_when = ["daemon-reload"]
        rc, out, err = self.apply()
        self.assertFailed(rc, out, err, "systemctl daemon-reload")
        self.assertNotIn("Traceback", err)

    def test_failed_useradd_fails_apply(self):
        self.fail_when = ["useradd --create-home"]
        rc, out, err = self.apply()
        self.assertFailed(rc, out, err, "create user agent")
        self.assertNotIn("created user agent", out,
                         "a useradd that failed must not report a user")

    def test_a_missing_systemctl_is_a_failure_not_a_traceback(self):
        self.raise_when = ["systemctl enable --now caddy.service"]
        rc, out, err = self.apply()
        self.assertFailed(rc, out, err, "start caddy.service")
        self.assertNotIn("Traceback", err)

    # -- phase 4: what stays best-effort -------------------------------------

    def test_cleanup_failures_are_notes_not_failures(self):
        """Stopping a dropped instance, and taking systemd-oomd away.

        Neither is a capability the config asked for: the first is the
        config no longer asking for something, and the second is a distro
        daemon this box may not have at all.
        """
        self.stale = ["agent-box@ghost.service"]
        self.fail_when = ["stop agent-box@ghost.service",
                          "disable --now systemd-oomd.service"]
        rc, out, err = self.apply()
        self.assertEqual(rc, 0, err)
        self.assertIn("apply complete", out)
        self.assertIn("note: stop agent-box@ghost.service", out)
        self.assertIn("note: disable systemd-oomd.service", out)
        self.assertIn("best effort", out)

    def test_sysctl_failure_is_a_note(self):
        """`sysctl --system` applies every OTHER file in sysctl.d too."""
        self.fail_when = ["sysctl --system"]
        rc, out, err = self.apply()
        self.assertEqual(rc, 0, err)
        self.assertIn("note: sysctl --system", out)

    def test_zram_is_advisory_only_on_a_kernel_without_the_module(self):
        """Issue #435: linux-azure images ship no zram module.

        That is a diagnosis apply already prints, not a box that was
        misconfigured - but on a kernel that HAS the module, a zram unit
        that will not start is a required failure like any other.
        """
        self.fail_when = ["enable --now agent-box-zram.service"]
        self.mod.zram_module_available = lambda: False
        rc, out, err = self.apply()
        self.assertEqual(rc, 0, err)
        self.assertIn("note: start agent-box-zram.service", out)
        self.assertIn("zram unavailable on this kernel", out)

        self.mod.zram_module_available = lambda: True
        rc, out, err = self.apply()
        self.assertFailed(rc, out, err, "start agent-box-zram.service")

    # -- phase 5: verification -----------------------------------------------

    def test_a_unit_that_started_and_then_died_fails_apply(self):
        """`systemctl start` reports on the start, not on the outcome."""
        self.unit_show["caddy.service"] = (
            "LoadState=loaded\nActiveState=failed\nSubState=failed\n"
            "Type=notify\nRemainAfterExit=no\n")
        rc, out, err = self.apply()
        self.assertFailed(rc, out, err, "caddy.service", "is failed")

    def test_failed_required_unit_logs_recent_journal(self):
        """Failed required units emit a journal tail into stderr/update log."""
        self.unit_show["caddy.service"] = (
            "LoadState=loaded\nActiveState=failed\nSubState=failed\n"
            "Type=notify\nRemainAfterExit=no\n")
        orig_run = self.mod.run

        def run_with_journal(cmd, check=True, capture=False):
            if cmd and str(cmd[0]) == "journalctl":
                self.calls.append([str(c) for c in cmd])
                return subprocess.CompletedProcess(
                    cmd, 0, "2026-12-03T21:03:06Z caddy[1]: bind: address in use\n", "")
            return orig_run(cmd, check=check, capture=capture)

        self.mod.run = run_with_journal
        rc, out, err = self.apply()
        self.assertFailed(rc, out, err, "caddy.service",
                          "recent journal for caddy.service",
                          "bind: address in use")

    def test_missing_journalctl_does_not_mask_unit_failure(self):
        """A box without journalctl still reports the unit failure cleanly."""
        self.fail_when = ["enable --now caddy.service"]
        self.raise_when = ["journalctl"]
        rc, out, err = self.apply()
        self.assertFailed(rc, out, err, "start caddy.service")
        self.assertNotIn("Traceback", err)

    def test_unloaded_required_unit_logs_recent_journal(self):
        """LoadState failures on required units also dump recent journal."""
        self.unit_show["agent-box-settings@agent.socket"] = (
            "LoadState=not-found\nActiveState=inactive\nSubState=dead\n")
        orig_run = self.mod.run

        def run_with_journal(cmd, check=True, capture=False):
            if cmd and str(cmd[0]) == "journalctl":
                self.calls.append([str(c) for c in cmd])
                return subprocess.CompletedProcess(
                    cmd, 0, "2026-12-03T21:03:06Z systemd[1]: unit not found\n", "")
            return orig_run(cmd, check=check, capture=capture)

        self.mod.run = run_with_journal
        rc, out, err = self.apply()
        self.assertFailed(rc, out, err, "agent-box-settings@agent.socket",
                          "not loaded",
                          "recent journal for agent-box-settings@agent.socket",
                          "unit not found")

    def test_resolve_source_cli_falls_back_to_sibling_for_old_profiles(self):
        """A pre-#242 profile without agent-box-source falls back to our sibling."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_prof = root / "old-profile"
            (old_prof / "bin").mkdir(parents=True)
            # Mirror a Nix buildEnv runtime where agentbox and agent-box-source
            # live in separate store derivations symlinked into runtime/bin/.
            agentbox_pkg = root / "store" / "agentbox" / "bin"
            source_pkg = root / "store" / "source" / "bin"
            agentbox_pkg.mkdir(parents=True)
            source_pkg.mkdir(parents=True)
            real_agentbox = agentbox_pkg / "agentbox"
            real_agentbox.write_text("#!/bin/sh\n")
            real_source = source_pkg / self.mod.SOURCE_CLI
            real_source.write_text("#!/bin/sh\n")

            new_bin = root / "new-runtime" / "bin"
            new_bin.mkdir(parents=True)
            new_agentbox = new_bin / "agentbox"
            new_agentbox.symlink_to(real_agentbox)
            new_source = new_bin / self.mod.SOURCE_CLI
            new_source.symlink_to(real_source)
            with mock.patch.object(sys, "argv", [str(new_agentbox)]):
                self.assertEqual(
                    self.mod.resolve_source_cli(old_prof), new_source)
                # Once the profile itself ships agent-box-source, prefer it.
                prof_source = old_prof / "bin" / self.mod.SOURCE_CLI
                prof_source.write_text("#!/bin/sh\n")
                self.assertEqual(
                    self.mod.resolve_source_cli(old_prof), prof_source)

            # Without a sibling helper anywhere, keep returning the profile path.
            empty_prof = root / "empty-profile"
            (empty_prof / "bin").mkdir(parents=True)
            with mock.patch.object(sys, "argv", [str(real_agentbox)]):
                self.assertEqual(
                    self.mod.resolve_source_cli(empty_prof),
                    empty_prof / "bin" / self.mod.SOURCE_CLI)

    def test_a_unit_systemd_never_loaded_fails_apply(self):
        self.unit_show["agent-box-settings@agent.socket"] = (
            "LoadState=not-found\nActiveState=inactive\nSubState=dead\n")
        rc, out, err = self.apply()
        self.assertFailed(rc, out, err, "agent-box-settings@agent.socket",
                          "not loaded")

    def test_a_oneshot_that_ran_and_exited_is_not_a_failure(self):
        """systemd reports it inactive; for a oneshot that IS success."""
        self.unit_show["agent-web-auth-secrets.service"] = (
            "LoadState=loaded\nActiveState=inactive\nSubState=dead\n"
            "Type=oneshot\nRemainAfterExit=no\n")
        rc, out, err = self.apply()
        self.assertEqual(rc, 0, err)

    def test_one_fault_is_reported_once(self):
        """Its start already failed; asking systemd adds no second line."""
        self.fail_when = ["enable --now caddy.service"]
        self.unit_show["caddy.service"] = (
            "LoadState=loaded\nActiveState=failed\nSubState=failed\n")
        rc, out, err = self.apply()
        self.assertEqual(rc, 1)
        self.assertNotIn("is failed", err)
        self.assertNotIn(["systemctl", "show", "caddy.service",
                          "--property=LoadState", "--property=ActiveState",
                          "--property=SubState", "--property=Type",
                          "--property=RemainAfterExit"],
                         self.calls)

    # -- phase 2: validation, before anything is committed -------------------

    def test_a_sudoers_drop_in_visudo_rejects_stops_the_apply(self):
        """And stops it while the box is still running what it was.

        A malformed sudoers file can lock an administrator out of sudo, so
        this is the one that must never reach disk.
        """
        if not shutil.which("visudo"):
            self.skipTest("no visudo on this box")
        self.extra_files["/etc/sudoers.d/agent-box"] = "not ( sudoers\n"
        rc, out, err = self.apply()
        self.assertFailed(rc, out, err, "validate /etc/sudoers.d/agent-box")
        self.assertEqual(self.systemctl_calls(), [],
                         "a refused render must not have been activated")

    def test_a_valid_sudoers_drop_in_passes(self):
        if not shutil.which("visudo"):
            self.skipTest("no visudo on this box")
        self.extra_files["/etc/sudoers.d/agent-box"] = (
            "agent ALL=(root) NOPASSWD: /usr/bin/systemctl reload "
            "caddy.service\n")
        rc, out, err = self.apply()
        self.assertEqual(rc, 0, err)

    def test_the_rendered_sudoers_drop_in_is_one_visudo_accepts(self):
        """The real thing, not an injected sample.

        The fixture keeps @PROFILE@ where a store path would be, which is
        a perfectly ordinary command path as far as sudoers grammar goes.
        """
        if not shutil.which("visudo"):
            self.skipTest("no visudo on this box")
        rendered = FIXTURE / "etc/sudoers.d/agent-box"
        with tempfile.TemporaryDirectory() as tmp:
            candidate = Path(tmp) / "sudoers"
            candidate.write_text(rendered.read_text())
            os.chmod(candidate, 0o440)
            out = subprocess.run(["visudo", "-c", "-f", str(candidate)],
                                 capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_a_caddyfile_caddy_refuses_stops_the_apply(self):
        """The profile's own caddy is the judge, and it said no."""
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / "env"
            env.write_text("WEB_PASSWORD_HASH_AGENT=$argon2id$v=19$x\n")
            self.mod.AUTH_ENV_FILE = str(env)
            self.extra_files[self.mod.CADDYFILE] = "whatever the render said\n"
            self.caddy_stub = (
                "#!/bin/sh\n"
                'echo "Error: adapting config using caddyfile: '
                'unrecognized hash algorithm: agent" >&2\n'
                "exit 1\n")
            rc, out, err = self.apply()
        self.assertFailed(rc, out, err, "validate " + self.mod.CADDYFILE,
                          "unrecognized hash algorithm")
        self.assertEqual(self.systemctl_calls(), [],
                         "a refused render must not have been activated")

    def test_the_caddyfile_check_gets_the_units_own_environment(self):
        """Because the rendered file is a template over it.

        The per-user hash and cookie secret reach caddy through
        EnvironmentFile=/run/agent-box-web/env, so a validate run without
        them fails on its own missing inputs. HOME and the XDG variables
        are the unit's too, so certmagic does not scatter a certificate
        directory into root's home.
        """
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / "env"
            env.write_text("WEB_PASSWORD_HASH_AGENT=hashed\n"
                           "WEB_COOKIE_SECRET_AGENT=deadbeef\n")
            self.mod.AUTH_ENV_FILE = str(env)
            self.extra_files[self.mod.CADDYFILE] = "irrelevant\n"
            seen = Path(tmp) / "seen"
            self.caddy_stub = (
                "#!/bin/sh\n"
                f'env > {seen}\n'
                "exit 0\n")
            rc, out, err = self.apply()
            passed = dict(
                line.split("=", 1) for line in
                seen.read_text().splitlines() if "=" in line)
        self.assertEqual(rc, 0, err)
        self.assertEqual(passed.get("WEB_PASSWORD_HASH_AGENT"), "hashed")
        self.assertEqual(passed.get("WEB_COOKIE_SECRET_AGENT"), "deadbeef")
        self.assertEqual(passed.get("XDG_DATA_HOME"), "/var/lib")
        self.assertEqual(passed.get("HOME"), "/var/lib/caddy")
        self.assertNotIn("written unchecked", out)

    def test_the_caddyfile_check_is_skipped_when_the_secrets_are_absent(self):
        """Skipped with a note, never silently treated as a pass."""
        self.extra_files[self.mod.CADDYFILE] = "irrelevant\n"
        rc, out, err = self.apply()
        self.assertEqual(rc, 0, err)
        self.assertIn("written unchecked", out)

    def test_a_caddy_that_will_not_run_is_a_skip_not_a_failure(self):
        """The CHECK's input is missing, which is not a bad config.

        And the same box points caddy.service at that binary, so the front
        door not coming up is reported as the required failure it is,
        against the unit that needs it (CodeRabbit, PR #539).
        """
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / "env"
            env.write_text("WEB_PASSWORD_HASH_AGENT=hashed\n")
            self.mod.AUTH_ENV_FILE = str(env)
            self.extra_files[self.mod.CADDYFILE] = "irrelevant\n"
            self.caddy_stub = "#!/nonexistent/sh\n"      # ENOENT on exec
            rc, out, err = self.apply()
        self.assertEqual(rc, 0, err)
        self.assertIn("written unchecked", out)
        self.assertNotIn("apply FAILED", err)


class PostSwitchFailureTest(unittest.TestCase):
    """An update whose apply fails puts the profile back (issue #526).

    `post_switch` already rolled back on a non-zero apply; what changed is
    that a partially-activated box now RETURNS non-zero. These pin the two
    halves together, because the rollback is what that exit status is for.
    """

    def setUp(self):
        self.mod = load_agentbox()
        self.calls = []
        self.rolled_back = []
        self.restarted = []
        self.walls = []
        self.rollback_works = True
        self.reapply_rc = 0
        self.mod.run = self._record
        self.mod.restart_units = self._restart
        self.mod.wall = self.walls.append
        self.mod.rollback_to = self._rollback

    def _record(self, cmd, check=True, capture=False):
        self.calls.append([str(c) for c in cmd])
        rc = (self.reapply_rc
              if len(cmd) > 1 and str(cmd[1]) == "apply" else 0)
        return subprocess.CompletedProcess(cmd, rc, "", "")

    def _restart(self, restart_sessions=True):
        self.restarted.append(restart_sessions)
        return []

    def _rollback(self, profile, generation):
        self.rolled_back.append(generation)
        return self.rollback_works

    def _post_switch(self, rc):
        self.mod.cmd_apply = lambda args: rc
        args = argparse.Namespace(
            config="/etc/agent-box/config.json", no_restart_sessions=False,
            from_generation="7", from_rev="a" * 40)
        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            with contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                got = self.mod.post_switch(args, prof)
        return got, err.getvalue()

    def test_a_failed_apply_rolls_the_profile_back(self):
        got, err = self._post_switch(1)
        self.assertEqual(got, 1)
        self.assertEqual(self.rolled_back, [7])
        self.assertIn("exited 1", err)
        self.assertIn([str(Path("bin/agentbox").name)],
                      [[Path(c[0]).name] for c in self.calls],
                      "the rolled-back release has to re-apply")
        self.assertTrue(any("rolled back to the previous release." in w
                            for w in self.walls))

    def test_a_failed_rollback_reapply_is_reported(self):
        self.reapply_rc = 1
        got, err = self._post_switch(1)
        self.assertEqual(got, 1)
        self.assertEqual(self.rolled_back, [7])
        self.assertIn("rollback re-apply exited 1", err)
        self.assertTrue(any("re-applying the previous release exited 1" in w
                            for w in self.walls))

    def test_a_failed_rollback_does_not_reapply_broken_profile(self):
        self.rollback_works = False
        got, _ = self._post_switch(1)
        self.assertEqual(got, 1)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.restarted, [])
        self.assertTrue(any("COULD NOT be rolled back" in w
                            for w in self.walls))

    def test_a_clean_apply_keeps_the_new_release(self):
        got, _ = self._post_switch(0)
        self.assertEqual(got, 0)
        self.assertEqual(self.rolled_back, [])


class HandoverFailureTest(unittest.TestCase):
    """Phase one rolls back when phase two never got to RUN.

    post_switch() rolls back its own failures, but it is the new release's
    own code. A release whose agentbox cannot start rolls nothing back:
    argparse exits 2 on an argument this release no longer takes, before
    the handler it would have called; an import fails; the interpreter or
    the file is not there. The profile is switched by then, so phase one
    used to return that exit status and leave the box on a release that
    cannot run its own updater — recoverable only by hand-driving nix.

    Phase one cannot read the child's intent from its exit status (1 from
    post_switch, 2 from argparse, neither reserved), so it asks the
    profile whether a rollback actually happened. These pin that question
    and both of its answers.
    """

    def setUp(self):
        self.mod = load_agentbox()
        self.calls = []
        self.rolled_back = []
        self.restarted = []
        self.walls = []
        self.mod.run = self._record
        self.mod.wall = self.walls.append
        self.mod.restart_units = self._restart
        self.mod.rollback_to = self._rollback
        self.rollback_works = True

    def _record(self, cmd, check=True, capture=False):
        self.calls.append([str(c) for c in cmd])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def _restart(self, restart_sessions=True):
        self.restarted.append(restart_sessions)
        return []

    def _rollback(self, profile, generation):
        self.rolled_back.append(generation)
        if self.rollback_works:
            # Move the symlink the way a real rollback would, so a caller
            # that re-reads the generation sees the profile come back.
            self._point_at(generation)
        return self.rollback_works

    def _point_at(self, generation):
        link = self.tmp / f"profile-{generation}-link"
        if not link.exists():
            link.mkdir()
        self.prof.unlink()
        self.prof.symlink_to(link)

    def _profile(self, tmp, generation):
        """A profile that is a generation SYMLINK, the way the real one is.

        build_fake_profile makes a plain directory, for which
        profile_generation() is None — the case that keeps
        --from-generation off the child's argv. Here the number has to be
        readable, and has to move, because it is the whole signal.
        """
        self.tmp = Path(tmp)
        built = build_fake_profile(tmp)
        link = self.tmp / f"profile-{generation}-link"
        built.rename(link)
        self.prof = self.tmp / "profile"
        self.prof.symlink_to(link)
        return self.prof

    def _args(self, **over):
        base = dict(config="/etc/agent-box/config.json",
                    no_restart_sessions=False)
        base.update(over)
        return argparse.Namespace(**base)

    def _recover(self, rc=2, at=9, frm=8, **over):
        """Run the recovery with the profile sitting at generation `at`."""
        with tempfile.TemporaryDirectory() as tmp:
            prof = self._profile(tmp, at)
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                got = self.mod.recover_handover(
                    self._args(**over), prof, frm, "b" * 40, rc)
            return got, err.getvalue()

    def test_a_child_that_never_rolled_back_is_rolled_back_by_phase_one(self):
        """The profile is still ahead, so the rollback is phase one's."""
        got, err = self._recover(rc=2, at=9, frm=8)
        self.assertEqual(got, 2, "the child's exit status is preserved")
        self.assertEqual(self.rolled_back, [8])
        self.assertIn("rolled back", err)
        # The rolled-back release has to re-apply, or the box keeps the
        # units the half-finished update rendered.
        self.assertIn("agentbox", [Path(c[0]).name for c in self.calls])
        self.assertIn("apply", [c[1] for c in self.calls if len(c) > 1])
        self.assertEqual(self.restarted, [True])

    def test_a_child_that_already_rolled_back_is_left_alone(self):
        """Phase two's own rollback must not be repeated.

        post_switch() returns non-zero AFTER putting the profile back, so
        the profile is already at the generation phase one recorded. Going
        again would walk it PAST the release the box was running.
        """
        got, _ = self._recover(rc=1, at=8, frm=8)
        self.assertEqual(got, 1)
        self.assertEqual(self.rolled_back, [])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.restarted, [])

    def test_a_profile_with_no_generation_attempts_nothing(self):
        """No generation number is no rollback target, and no traceback."""
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)       # a plain dir, not a symlink
            self.assertIsNone(self.mod.profile_generation(prof))
            with contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                got = self.mod.recover_handover(
                    self._args(), prof, None, "b" * 40, 2)
        self.assertEqual(got, 2)
        self.assertEqual(self.rolled_back, [])

    def test_a_rollback_that_fails_says_so_and_does_not_re_apply(self):
        """Nothing safe is left to run, so say it loudly instead."""
        self.rollback_works = False
        got, err = self._recover(rc=2, at=9, frm=8)
        self.assertEqual(got, 2)
        self.assertEqual(self.rolled_back, [8])
        self.assertIn("NOT rolled back", err)
        self.assertEqual(self.calls, [], "nothing re-applies over a switched "
                                         "profile")
        self.assertEqual(self.restarted, [])
        self.assertTrue(any("COULD NOT be rolled back" in w
                            for w in self.walls))

    def test_no_restart_sessions_is_carried_into_the_recovery(self):
        self._recover(rc=2, at=9, frm=8, no_restart_sessions=True)
        self.assertEqual(self.restarted, [False])


class HandoverExitStatusTest(unittest.TestCase):
    """Phase one's wiring: which child outcomes reach the recovery.

    Separate from the recovery's own behaviour above, because the bug was
    in the WIRING — `return subprocess.run(child).returncode` never asked
    the question at all.
    """

    def setUp(self):
        self.mod = load_agentbox()
        self.recovered = []
        self.mod.recover_handover = self._recover

    def _recover(self, args, profile, generation, target, rc):
        self.recovered.append(rc)
        return rc

    def _update(self, child_rc=None, exc=None):
        """Drive cmd_update to the handover with a fake install + child."""
        target = "2" * 40
        real_run = subprocess.run
        self.addCleanup(setattr, subprocess, "run", real_run)

        def fake_child(cmd, *a, **k):
            if exc is not None:
                raise exc
            return subprocess.CompletedProcess(cmd, child_rc)
        subprocess.run = fake_child

        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            self.mod.source_tree = lambda *a, **k: target

            def install(cmd, check=True, capture=False):
                if "install" in cmd:
                    manifest = prof / "manifest.json"
                    data = json.loads(manifest.read_text())
                    data["elements"]["runtime"]["url"] = (
                        f"github:{FAKE_REPO}/{target}")
                    manifest.write_text(json.dumps(data))
                return subprocess.CompletedProcess(cmd, 0, "", "")

            self.mod.run = install
            self.mod.wall = lambda message: None
            args = argparse.Namespace(
                profile=str(prof), post_switch=False, repo=None, rev=None,
                branch=None, src="/var/lib/agent-box/src", force=False,
                check=False, config="/etc/agent-box/x.json",
                no_restart_sessions=False, from_generation=None,
                from_rev=None)
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                got = self.mod.cmd_update(args)
            return got, err.getvalue()

    def test_a_clean_handover_never_recovers(self):
        got, _ = self._update(child_rc=0)
        self.assertEqual(got, 0)
        self.assertEqual(self.recovered, [])

    def test_a_rejected_argument_reaches_the_recovery(self):
        """The regression: argparse exits 2 before the handler runs.

        A release that renames or drops --post-switch or --from-generation
        fails exactly here, and it is the change an agent-box-on-agent-box
        developer is most likely to make.
        """
        got, _ = self._update(child_rc=2)
        self.assertEqual(got, 2)
        self.assertEqual(self.recovered, [2])

    def test_an_unstartable_child_reaches_the_recovery(self):
        """No file, no interpreter, no execute bit — an OSError, not a rc.

        Before this it escaped cmd_update as a traceback: FileNotFoundError
        is neither ConfigError nor UpdateError, so main() did not catch it
        either, and the profile stayed switched.
        """
        got, err = self._update(exc=FileNotFoundError(2, "no such file"))
        self.assertEqual(got, 127)
        self.assertEqual(self.recovered, [127])
        self.assertIn("cannot execute the new agentbox", err)


def update_fixture():
    with tempfile.TemporaryDirectory() as tmp:
        out = render(tmp, CONFIG_JSON)
        modes = tree_modes(out)
        if FIXTURE.exists():
            shutil.rmtree(FIXTURE)
        shutil.copytree(out, FIXTURE, symlinks=True)
    MODES.write_text(json.dumps(modes, indent=2, sort_keys=True) + "\n")
    print(f"wrote {FIXTURE} and {MODES.name} — review the diff and commit")



class PortalHandoff(unittest.TestCase):
    """Portal session handover, native side (issue #541).

    The renderer decides two things that must agree: whether the settings
    daemon is TOLD about handover, and whether caddy serves the
    unauthenticated route that reaches it. Disagreement is not a cosmetic
    bug in either direction — a route with no env behind it is an
    unauthenticated endpoint that can admit nobody, and env with no route is
    provisioning that silently never applies.
    """

    def _render(self, users, web=None):
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "out"
            mod = load_agentbox()
            data = json.loads(CONFIG_JSON.read_text())
            data["users"] = users
            data.setdefault("web", {})
            data["web"]["enable"] = True
            data["web"].update(web or {})
            spec_obj = mod.Spec(data, prof)
            tree = mod.Renderer(spec_obj, prof, root=out).render()
            return {str(k).replace(str(out), ""): v[0]
                    for k, v in tree.files.items()}

    PORTAL_WEB = {"portalIssuer": "https://station.example.com"}
    MAPPED = {"root": True, "portalUser": "usr_2Nk9x",
              "portalProject": "acme-prod"}

    def test_a_mapped_user_gets_the_env_and_the_route(self):
        files = self._render({"agent": dict(self.MAPPED)}, self.PORTAL_WEB)
        env = files["/etc/agent-box/units/agent-box-settings-agent.env"]
        self.assertIn("AGENT_BOX_PORTAL_ISSUER=https://station.example.com",
                      env)
        self.assertIn("AGENT_BOX_PORTAL_USER=usr_2Nk9x", env)
        self.assertIn("AGENT_BOX_PORTAL_PROJECT=acme-prod", env)
        # Nothing about keys: they are fetched from the issuer's well-known
        # path, so a rotation never reaches a box's env at all.
        self.assertNotIn("AGENT_BOX_PORTAL_JWKS_URL", env)
        # Verification shells out to openssl, and the unit has systemd's
        # default PATH — so an absolute path or it never runs at all.
        self.assertRegex(env, r"AGENT_BOX_OPENSSL=/.*/openssl")
        self.assertIn("handle /agent/auth/*",
                      files["/etc/agent-box/Caddyfile"])

    def test_the_401_page_links_the_portal_only_when_an_issuer_is_set(self):
        """Issue #937: a hint for users who arrive without a login."""
        hint = "Open this box from your portal page"
        with_issuer = self._render({"agent": dict(self.MAPPED)},
                                   self.PORTAL_WEB)["/etc/agent-box/Caddyfile"]
        self.assertIn("<a href='https://station.example.com'", with_issuer)
        self.assertIn(hint, with_issuer)
        without = self._render({"agent": {"root": True}})[
            "/etc/agent-box/Caddyfile"]
        self.assertNotIn(hint, without)
        self.assertNotIn("@PORTAL_HINT@", without)
        # Only the origin is linked, and a value that is not a plain origin
        # renders no link rather than a broken string.
        odd = self._render({"agent": {"root": True}},
                           {"portalIssuer": "https://x.test/a?b=1"})[
            "/etc/agent-box/Caddyfile"]
        self.assertIn("href='https://x.test'", odd)
        v6 = self._render({"agent": {"root": True}},
                          {"portalIssuer": "https://[2001:db8::1]:8443/x"})[
            "/etc/agent-box/Caddyfile"]
        self.assertIn("href='https://[2001:db8::1]:8443'", v6)
        bad = self._render({"agent": {"root": True}},
                           {"portalIssuer": "https://x.test'\"{"})[
            "/etc/agent-box/Caddyfile"]
        self.assertNotIn(hint, bad)

    def test_401_redirect_preserves_the_destination_without_changing_trust(self):
        target = "https://station.example.com/app/stations/42?a=1&b=2#connect"
        web = dict(self.PORTAL_WEB, portalRedirectUrl=target)
        files = self._render({"agent": dict(self.MAPPED)}, web)
        self.assertIn("href='" + target.replace("&", "&amp;") + "'",
                      files["/etc/agent-box/Caddyfile"])
        env = files["/etc/agent-box/units/agent-box-settings-agent.env"]
        self.assertIn("AGENT_BOX_PORTAL_ISSUER=https://station.example.com\n", env)
        # The daemon's own 401 page needs the same destination (CodeRabbit,
        # PR #1007); trust still comes from the issuer alone.
        self.assertIn("AGENT_BOX_PORTAL_REDIRECT_URL=" + json.dumps(target) + "\n", env)
        # The informational link can also be used without handover configured.
        without_issuer = self._render({"agent": {"root": True}},
                                     {"portalRedirectUrl": target})
        self.assertIn("/app/stations/42", without_issuer["/etc/agent-box/Caddyfile"])

    def test_401_redirect_keeps_template_marker_text_literal(self):
        target = "https://station.example.com/@DOMAIN@/@MANAGED_BY@?x=@PORTALUSERID@"
        files = self._render({"agent": {"root": True}},
                             dict(self.PORTAL_WEB, portalRedirectUrl=target))
        self.assertIn("href='" + target + "'", files["/etc/agent-box/Caddyfile"])

    def test_invalid_redirect_cannot_add_environment_assignments(self):
        for target in ('""', " ", "\n", "\r", "\t", "\\\n",
                       "https://x.test/\nAGENT_BOX_PORTAL_ISSUER=https://other.test"):
            with self.subTest(target=target):
                files = self._render({"agent": dict(self.MAPPED)},
                                     dict(self.PORTAL_WEB, portalRedirectUrl=target))
                env = files["/etc/agent-box/units/agent-box-settings-agent.env"]
                lines = env.splitlines()
                redirects = [line for line in lines
                             if line.startswith("AGENT_BOX_PORTAL_REDIRECT_URL=")]
                self.assertEqual(len(redirects), 1)
                self.assertEqual(json.loads(redirects[0].split("=", 1)[1]), target)
                self.assertEqual([line for line in lines
                                  if line.startswith("AGENT_BOX_PORTAL_ISSUER=")],
                                 ["AGENT_BOX_PORTAL_ISSUER=https://station.example.com"])
                self.assertNotIn("Open this box from your portal page",
                                 files["/etc/agent-box/Caddyfile"])

    def test_401_redirect_falls_back_only_when_unset(self):
        for target in (None, ""):
            web = dict(self.PORTAL_WEB, portalRedirectUrl=target)
            files = self._render({"agent": {"root": True}}, web)
            self.assertIn("href='https://station.example.com'",
                          files["/etc/agent-box/Caddyfile"])
        for target in ("javascript:alert(1)", "//evil.test/", "https://x.test/'",
                       'https://x.test/"', "https://x.test/\nnext",
                       "https://x.test/{http.request.host}", "https://x.test/\\path",
                       "https://x.test:65536/", "https://x.test:99999/"):
            with self.subTest(target=target):
                files = self._render({"agent": {"root": True}},
                                     dict(self.PORTAL_WEB, portalRedirectUrl=target))
                self.assertNotIn("Open this box from your portal page",
                                 files["/etc/agent-box/Caddyfile"])

    def test_the_jwks_url_is_passed_only_when_overridden(self):
        """Keys are FETCHED, so there is nothing to configure per rotation.

        The daemon derives <issuer>/.well-known/jwks.json itself, so passing
        the URL unconditionally would be a second place the default could
        drift from. An override is passed through verbatim.
        """
        def env_of(web):
            return self._render({"agent": dict(self.MAPPED)}, web)[
                "/etc/agent-box/units/agent-box-settings-agent.env"]
        self.assertNotIn("AGENT_BOX_PORTAL_JWKS_URL", env_of(self.PORTAL_WEB))
        override = dict(self.PORTAL_WEB,
                        portalJwksUrl="https://keys.example.com/jwks.json")
        self.assertIn(
            "AGENT_BOX_PORTAL_JWKS_URL=https://keys.example.com/jwks.json",
            env_of(override))

    def test_portal_user_alone_is_a_complete_mapping(self):
        """The MVP shape: a portal account and no project.

        `portalUser` IS the mapping. The route is /<user>/auth/handoff and
        each user's daemon serves its own, so the URL has already named the
        linux user before a claim is read — the token authorizes the user
        addressed rather than selecting one, which is what lets the project
        claim be dropped without becoming ambiguous.
        """
        files = self._render(
            {"agent": {"root": True, "portalUser": "usr_2Nk9x"}},
            self.PORTAL_WEB)
        env = files["/etc/agent-box/units/agent-box-settings-agent.env"]
        self.assertIn("AGENT_BOX_PORTAL_USER=usr_2Nk9x", env)
        # Not passed at all when unset, so the daemon reads no project and
        # ignores the claim. env_file drops an empty value; the module is
        # conditional for the same reason, or the two backends would render
        # different env files.
        self.assertNotIn("AGENT_BOX_PORTAL_PROJECT", env)
        self.assertIn("handle /agent/auth/*",
                      files["/etc/agent-box/Caddyfile"])

    def test_a_project_without_a_user_maps_nothing(self):
        """portalProject NARROWS a mapping; it cannot create one.

        Declared alone there is no portal account to admit, so the route
        must not be served — otherwise an unauthenticated endpoint would
        stand with nothing behind it to authorize against.
        """
        files = self._render(
            {"agent": {"root": True, "portalProject": "acme-prod"}},
            self.PORTAL_WEB)
        env = files["/etc/agent-box/units/agent-box-settings-agent.env"]
        self.assertNotIn("AGENT_BOX_PORTAL", env)
        self.assertNotIn(
            "handle /agent/auth/*",
            files["/etc/agent-box/Caddyfile"],
            "served an unauthenticated handover route anyway")

    def test_no_issuer_serves_no_handover_at_all(self):
        """A box nobody wired to a portal must expose no unauthenticated
        endpoint, even if a user declares a mapping.

        The issuer is the whole of it now: it is both the trust anchor for
        `iss` and where the signing keys are fetched from, so without one
        there is nothing to verify against and nothing to serve.
        """
        for web in ({}, {"portalJwksUrl": "https://keys.example.com/j.json"}):
            with self.subTest(web=sorted(web)):
                files = self._render({"agent": dict(self.MAPPED)}, web)
                env = files["/etc/agent-box/units/agent-box-settings-agent.env"]
                self.assertNotIn("AGENT_BOX_PORTAL", env)
                self.assertNotIn(
                    "handle /agent/auth/*",
                    files["/etc/agent-box/Caddyfile"],
                    "served an unauthenticated handover route anyway")

    def test_one_users_mapping_is_not_anothers(self):
        """Two projects on one box: each gets its own route, its own env, and
        neither inherits the other's portal identity."""
        files = self._render(
            {"agent": dict(self.MAPPED),
             "bob": {"portalUser": "usr_bob", "portalProject": "bob-proj"}},
            self.PORTAL_WEB)
        agent_env = files["/etc/agent-box/units/agent-box-settings-agent.env"]
        bob_env = files["/etc/agent-box/units/agent-box-settings-bob.env"]
        self.assertIn("AGENT_BOX_PORTAL_PROJECT=acme-prod", agent_env)
        self.assertIn("AGENT_BOX_PORTAL_PROJECT=bob-proj", bob_env)
        self.assertNotIn("bob-proj", agent_env)
        self.assertNotIn("acme-prod", bob_env)
        caddyfile = files["/etc/agent-box/Caddyfile"]
        self.assertIn("handle /agent/auth/*", caddyfile)
        self.assertIn("handle /bob/auth/*", caddyfile)


class DoctorTest(unittest.TestCase):
    """Read-only `agentbox doctor` drop-in diagnostics (issue #1130)."""

    def _run_doctor(self, prof, root, config=CONFIG_JSON):
        return subprocess.run(
            [sys.executable, str(AGENTBOX), "doctor",
             "--config", str(config),
             "--profile", str(prof),
             "--root", str(root)],
            capture_output=True, text=True, check=False,
        )

    def test_clean_rendered_tree_reports_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "root"
            subprocess.run(
                [sys.executable, str(AGENTBOX), "apply",
                 "--config", str(CONFIG_JSON),
                 "--profile", str(prof),
                 "--root", str(out)],
                check=True, capture_output=True, text=True,
            )
            before = tree_manifest(out)
            proc = self._run_doctor(prof, out)
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertIn("doctor: ok", proc.stdout)
            self.assertEqual(before, tree_manifest(out))

    def test_reports_only_unmanaged_agent_box_dropins_and_exits_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            out = Path(tmp) / "root"
            subprocess.run(
                [sys.executable, str(AGENTBOX), "apply",
                 "--config", str(CONFIG_JSON),
                 "--profile", str(prof),
                 "--root", str(out)],
                check=True, capture_output=True, text=True,
            )
            sysd = out / "etc" / "systemd" / "system"

            # Unmanaged drop-ins under agent-box concrete, template, and
            # instance unit .d/ directories must be reported.
            expected = [
                sysd / "agent-box-docker@agent.service.d" / "override.conf",
                sysd / "agent-box@.service.d" / "override.conf",
                sysd / "agent-box@agent.service.d" / "99-local.conf",
                sysd / "caddy.service.d" / "override.conf",
            ]
            for p in expected:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("[Service]\nEnvironment=FOO=1\n")

            # Non-.conf files and drop-ins on non-agent-box system units
            # (including units where agentbox only contributes a drop-in)
            # must NOT be flagged.
            ignored = [
                sysd / "caddy.service.d" / "README.txt",
                sysd / "multi-user.target.d" / "99-local.conf",
                sysd / "nix-daemon.service.d" / "99-local.conf",
                sysd / "sshd.service.d" / "override.conf",
            ]
            for p in ignored:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("[Service]\n")

            proc = self._run_doctor(prof, out)
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertIn("found 4 unmanaged systemd drop-in(s)", proc.stdout)
            for p in expected:
                self.assertIn(str(p), proc.stdout)
            for p in ignored:
                self.assertNotIn(str(p), proc.stdout)
            # Managed drop-ins rendered by apply must not be flagged.
            self.assertNotIn("05-tls.conf", proc.stdout)
            self.assertNotIn("10-host.conf", proc.stdout)

    def test_missing_systemd_dir_exits_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            prof = build_fake_profile(tmp)
            empty_root = Path(tmp) / "empty"
            empty_root.mkdir()
            proc = self._run_doctor(prof, empty_root)
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertIn("doctor: ok", proc.stdout)


class RollbackDiscardsFailedGenerationTest(unittest.TestCase):
    """A rollback must not leave the failed release's generation behind.

    `nix-env --delete-generations +N` (the daily GC) counts back from the
    CURRENT generation and never deletes a newer one, so a generation left
    by a failed update stays rooted until some later update succeeds.
    """

    def setUp(self):
        self.mod = load_agentbox()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.profile = Path(self.tmp.name) / "agent-box"
        self.deleted = []
        self.mod.run = self._run

    def _make(self, gens, current):
        for n in gens:
            link = Path(f"{self.profile}-{n}-link")
            link.symlink_to(f"/nix/store/fake-{n}")
        self.profile.symlink_to(f"agent-box-{current}-link")

    def _run(self, cmd, check=True, capture=False):
        cmd = [str(c) for c in cmd]
        if "rollback" in cmd:
            # What `nix profile rollback` does: move the symlink one back.
            cur = self.mod.profile_generation(self.profile)
            self.profile.unlink()
            self.profile.symlink_to(f"agent-box-{cur - 1}-link")
        elif "--delete-generations" in cmd:
            self.deleted.append(cmd[cmd.index("--delete-generations") + 1:])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def test_the_failed_generation_is_deleted_after_a_rollback(self):
        self._make([3, 4, 5], current=5)
        self.assertTrue(self.mod.rollback_to(self.profile, 4))
        self.assertEqual([["5"]], self.deleted)

    def test_every_generation_walked_past_is_deleted(self):
        self._make([3, 4, 5, 6], current=6)
        self.assertTrue(self.mod.rollback_to(self.profile, 4))
        self.assertEqual([["5", "6"]], self.deleted)

    def test_a_profile_already_at_the_target_keeps_older_and_newer_alone(self):
        # Nothing newer: no delete call at all (and never an older one).
        self._make([3, 4], current=4)
        self.assertTrue(self.mod.rollback_to(self.profile, 4))
        self.assertEqual([], self.deleted)

    def test_nothing_is_deleted_when_the_rollback_did_not_get_there(self):
        self._make([3, 4, 5], current=5)
        self.mod.run = lambda cmd, check=True, capture=False: (
            self.deleted.append(["unexpected"]) if "--delete-generations"
            in [str(c) for c in cmd] else None) or subprocess.CompletedProcess(
                cmd, 0, "", "")
        # `nix profile rollback` that does not move: rollback_to gives up.
        self.assertFalse(self.mod.rollback_to(self.profile, 4))
        self.assertEqual([], self.deleted)


if __name__ == "__main__":
    if "--update" in sys.argv:
        update_fixture()
    else:
        unittest.main()
