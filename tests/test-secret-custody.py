#!/usr/bin/env python3
"""Unit tests for the secret custodian (issue #922).

The broker, worker, and CLI are composed the way the generated module
composes them (library text, then program text) and run as real processes
over a real Unix socket. These tests prove the protocol, the store, the
encryption, and the job engine (with DirectLauncher, which runs a job as
THIS process's own uid). The OS boundary itself - a systemd transient unit
really dropping to another uid, root really being unreadable by the agent
user, two Linux users - needs the VM test (tests/secrets.nix) and is NOT
claimed here.

Needs a python3 that has the `cryptography` package (the broker's pinned
interpreter always does; a bare system python3 usually does not). Point
AGENT_BOX_TEST_PYBIN at one if `sys.executable` lacks it, e.g.:
  nix build --no-link --print-out-paths \
    '.#legacyPackages.$(nix eval --raw --impure --expr builtins.currentSystem).python3.withPackages(ps: [ps.cryptography])'
"""
import json
import os
import socket
import struct
import subprocess
import sys
import shutil
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "modules" / "src"
ENVSTORE = (SRC / "lib" / "envstore.py").read_text()
PROTOCOL = (SRC / "lib" / "secret-protocol.py").read_text()
JOBS = (SRC / "lib" / "secret-jobs.py").read_text()
CANDIDATES = (SRC / "lib" / "secret-candidates.py").read_text()
OIDC = (SRC / "lib" / "oidc.py").read_text()
LIB = PROTOCOL + "\n" + JOBS
BROKER = LIB + "\n" + OIDC + "\n" + (SRC / "secret-broker.py").read_text()
CLI = ENVSTORE + "\n" + PROTOCOL + "\n" + CANDIDATES + "\n" + (SRC / "secret-cli.py").read_text()
# secret-worker.py is standalone (see its own header) and runs under a bare
# python3, deliberately without `cryptography` - do not prepend PROTOCOL here.
WORKER = (SRC / "secret-worker.py").read_text()
CANARY = "canary-7f3a9-not-a-real-secret"

PYBIN = os.environ.get("AGENT_BOX_TEST_PYBIN", sys.executable)

# Run under the selected interpreter BEFORE importing the composed library,
# which needs `cryptography`: otherwise a bare invoking python3 dies with
# ModuleNotFoundError and AGENT_BOX_TEST_PYBIN never gets a say.
if PYBIN != sys.executable and not os.environ.get("AGENT_BOX_TEST_REEXEC"):
    os.environ["AGENT_BOX_TEST_REEXEC"] = "1"
    os.execvp(PYBIN, [PYBIN, *sys.argv])

ns = {"__name__": "secret_lib"}
# LIB (protocol + jobs) is also what composes BROKER below, so it stays
# minimal; ENVSTORE/CANDIDATES are only for this process's own direct calls
# (ns["scan"](...), etc.), not for anything shipped to a subprocess.
exec(compile(ENVSTORE + "\n" + LIB + "\n" + CANDIDATES, "secret-lib.py", "exec"), ns)


def check_crypto_available():
    try:
        subprocess.run([PYBIN, "-I", "-c", "import cryptography"],
                      check=True, capture_output=True)
    except Exception as exc:
        raise unittest.SkipTest(
            f"{PYBIN} has no `cryptography` package; set AGENT_BOX_TEST_PYBIN "
            f"to an interpreter that does ({exc})")


class Broker:
    def __init__(self, tmp, uid=None, user="agent", direct_launcher=True, extra_env=None):
        self.tmp = tmp
        self.sock = os.path.join(tmp, "b.sock")
        self.root = os.path.join(tmp, "store")
        self.uid = os.getuid() if uid is None else uid
        script = os.path.join(tmp, "broker.py")
        Path(script).write_text(BROKER)
        worker = os.path.join(tmp, "worker.py")
        Path(worker).write_text(WORKER)
        args = [PYBIN, "-I", script, "--user", user, "--uid", str(self.uid),
               "--store-root", self.root, "--socket", self.sock,
               "--worker", worker]
        env = dict(os.environ)
        env.update(extra_env or {})
        if direct_launcher:
            args.append("--dev-direct-launcher")
            env["AGENT_BOX_SECRET_BROKER_ALLOW_DEV_LAUNCHER"] = "1"
        self.proc = subprocess.Popen(args, stderr=subprocess.PIPE, env=env)
        # Ready means a connection is ACCEPTED, not that the socket file
        # exists: the broker creates the file in bind() and only starts
        # accepting at listen(), so a request sent in between is refused
        # (ECONNREFUSED), which made test_symlinked_record_is_not_followed
        # flaky on a loaded runner.
        for _ in range(200):
            if self.proc.poll() is not None:
                raise RuntimeError(self.proc.stderr.read().decode())
            probe = socket.socket(socket.AF_UNIX)
            try:
                probe.connect(self.sock)
                break
            except OSError:
                time.sleep(0.05)
            finally:
                probe.close()
        else:
            self.proc.kill()
            raise RuntimeError(self.proc.stderr.read().decode())

    def ask(self, req):
        # Every request now names a concrete profile (no more "global";
        # see resolve_profile). These tests exercise the wire protocol
        # directly, under one fixed namespace unless a test overrides it.
        req = dict(req)
        req.setdefault("profile", "testprofile")
        conn = socket.socket(socket.AF_UNIX)
        conn.settimeout(15)
        conn.connect(self.sock)
        ns["send_frame"](conn, req)
        out = ns["recv_frame"](conn)
        conn.close()
        return out

    def wait_job(self, job_id, timeout=5, profile="testprofile"):
        deadline = time.time() + timeout
        while time.time() < deadline:
            resp = self.ask({"op": "status", "jobId": job_id, "profile": profile})
            if resp["state"] not in ("pending", "running"):
                return resp
            time.sleep(0.05)
        raise AssertionError(f"job {job_id} did not finish in {timeout}s")

    def stop(self):
        self.proc.kill()
        self.proc.wait()
        self.proc.stderr.close()


class Custody(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        check_crypto_available()

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.broker = Broker(self.tmp)
        self.addCleanup(self.broker.stop)

    def test_set_list_remove_never_returns_the_value(self):
        seen = [self.broker.ask({"op": "set", "name": "TOKEN", "value": CANARY}),
                self.broker.ask({"op": "list"})]
        seen.append(self.broker.ask({"op": "remove", "name": "TOKEN"}))
        seen.append(self.broker.ask({"op": "list"}))
        self.assertNotIn(CANARY, repr(seen))
        self.assertEqual(seen[1]["secrets"],
                         [{"name": "TOKEN", "version": 1, "configured": True}])
        self.assertEqual(seen[3]["secrets"],
                         [{"name": "TOKEN", "version": 2, "configured": False}])

    def test_records_are_private_files_and_hold_no_plaintext(self):
        self.broker.ask({"op": "set", "name": "TOKEN", "value": CANARY})
        rec_path = Path(self.broker.root) / "testprofile" / "TOKEN.rec"
        self.assertEqual(rec_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual((Path(self.broker.root) / "testprofile").stat().st_mode & 0o777, 0o700)
        raw = rec_path.read_bytes()
        self.assertNotIn(CANARY.encode(), raw)
        rec = json.loads(raw)
        self.assertIn("nonce", rec)
        self.assertIn("ct", rec)
        self.assertNotIn("value", rec)

    def test_root_key_file_is_root_only_and_shared_across_profiles(self):
        self.broker.ask({"op": "set", "name": "TOKEN", "value": CANARY})
        self.broker.ask({"op": "set", "profile": "worka", "name": "TOKEN", "value": "other"})
        key_path = Path(self.broker.root).parent / ".rootkey"
        self.assertTrue(key_path.exists())
        self.assertEqual(key_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(key_path.read_bytes()), 32)

    def test_ciphertext_cannot_be_swapped_between_slots(self):
        # AAD binds (user, namespace, name, version); copying one record's
        # ciphertext onto another name's file must fail to decrypt rather
        # than silently returning the wrong plaintext.
        self.broker.ask({"op": "set", "name": "A", "value": "value-a"})
        self.broker.ask({"op": "set", "name": "B", "value": "value-b"})
        rec_a = Path(self.broker.root) / "testprofile" / "A.rec"
        rec_b = Path(self.broker.root) / "testprofile" / "B.rec"
        rec_b.write_bytes(rec_a.read_bytes())
        resp = self.broker.ask({"op": "exec", "argv": ["echo", "hi"], "secretNames": ["B"]})
        status = self.broker.wait_job(resp["jobId"])
        self.assertEqual(status["state"], "error")

    def test_schema_refusals(self):
        for req in ({"op": "get", "name": "TOKEN"},
                    {"op": "list", "uid": 0},
                    {"op": "set", "name": "../x", "value": "v"},
                    {"op": "set", "name": "A", "value": "a\0b"},
                    {"op": "set", "name": "A", "value": ""},
                    {"op": "set", "name": "A", "value": "x" * 40000},
                    {"op": "set", "name": "A", "value": "v", "path": "/etc"},
                    {"op": "remove", "name": "MISSING"},
                    {"op": "set", "profile": "../etc", "name": "A", "value": "v"},
                    {"op": "exec", "argv": ["echo"], "command": "echo"},
                    {"op": "exec", "command": "echo hi"},
                    {"op": "exec", "argv": ["echo"], "secretNames": ["not valid!"]},
                    {"op": "exec", "argv": ["echo"], "env": {"TOKEN": "x"},
                     "secretNames": ["TOKEN"]},
                    {"op": "exec", "argv": ["echo"], "secretNames": [],
                     "idempotencyKey": 5},
                    {"op": "exec", "argv": ["echo"], "secretNames": [],
                     "idempotencyKey": None}):
            self.assertFalse(self.broker.ask(req)["ok"], req)
        # A wrong-typed field must refuse the ONE request, not kill the
        # broker: every refusal above shared one connection with the next.
        self.assertTrue(self.broker.ask({"op": "list"})["ok"])

    def test_oversize_frame_is_refused_without_allocating(self):
        conn = socket.socket(socket.AF_UNIX)
        conn.connect(self.broker.sock)
        conn.sendall(struct.pack(">I", 0x7FFFFFFF))
        conn.settimeout(5)
        reply = ns["recv_frame"](conn)
        self.assertFalse(reply["ok"])
        conn.close()
        self.assertTrue(self.broker.ask({"op": "list"})["ok"])

    def test_wrong_peer_uid_is_forbidden(self):
        other = Broker(tempfile.mkdtemp(), uid=os.getuid() + 1)
        self.addCleanup(other.stop)
        for _ in range(30):
            self.assertEqual(other.ask({"op": "list"}), {"ok": False, "error": "forbidden"})

    def test_peer_that_vanishes_does_not_stop_the_broker(self):
        for send in (b"", b"\x00\x00", struct.pack(">I", 10) + b"abc"):
            conn = socket.socket(socket.AF_UNIX)
            conn.connect(self.broker.sock)
            conn.sendall(send)
            conn.close()
            self.assertIsNone(self.broker.proc.poll(), "broker exited")
            self.assertTrue(self.broker.ask({"op": "list"})["ok"])

    # --- resolve_profile: "no --profile" means the box's default profile,
    # not a separate global bucket (deprecated 2026-11-13) ------------------

    # --- secret-candidates: advisory plaintext detection, never an action -

    def test_scan_finds_a_secret_shaped_name_in_the_env_file(self):
        home = tempfile.mkdtemp()
        config = Path(home) / ".config" / "agent-box"
        config.mkdir(parents=True)
        (config / "env").write_text("GH_TOKEN=ghp_notreal\nHARNESS=claude\n")
        found = ns["scan"](home)
        self.assertEqual([c["name"] for c in found], ["GH_TOKEN"])
        self.assertEqual(found[0]["scope"], "env")

    def test_scan_finds_a_secret_shaped_name_in_a_profile(self):
        home = tempfile.mkdtemp()
        profiles = Path(home) / ".config" / "agent-box" / "profiles"
        profiles.mkdir(parents=True)
        (profiles / "work.env").write_text("ANTHROPIC_API_KEY=sk-notreal\n")
        found = ns["scan"](home)
        self.assertEqual([c["name"] for c in found], ["ANTHROPIC_API_KEY"])
        self.assertEqual(found[0]["scope"], "profile:work")

    def test_scan_excludes_names_already_known_to_the_broker(self):
        home = tempfile.mkdtemp()
        config = Path(home) / ".config" / "agent-box"
        config.mkdir(parents=True)
        (config / "env").write_text("GH_TOKEN=ghp_notreal\n")
        found = ns["scan"](home, known_by_namespace={None: {"GH_TOKEN"}})
        self.assertEqual(found, [])

    def test_scan_excludes_names_already_in_the_store_root(self):
        home = tempfile.mkdtemp()
        config = Path(home) / ".config" / "agent-box"
        config.mkdir(parents=True)
        (config / "env").write_text("GH_TOKEN=ghp_notreal\n")
        store_root = tempfile.mkdtemp()
        namespace_dir = Path(store_root) / "work"
        namespace_dir.mkdir()
        (namespace_dir / "GH_TOKEN.rec").write_text("{}")  # names only, never read
        found = ns["scan"](home, store_root=store_root, default_profile="work")
        self.assertEqual(found, [])

    def test_scan_against_store_root_with_no_default_profile_reports_env_candidates(self):
        # No default_profile given: the env file's own candidates cannot be
        # checked against any particular namespace, so they are reported
        # (the documented "safe over-estimate", never an under-one).
        home = tempfile.mkdtemp()
        config = Path(home) / ".config" / "agent-box"
        config.mkdir(parents=True)
        (config / "env").write_text("GH_TOKEN=ghp_notreal\n")
        store_root = tempfile.mkdtemp()
        found = ns["scan"](home, store_root=store_root)
        self.assertEqual([c["name"] for c in found], ["GH_TOKEN"])

    def test_scan_ignores_ordinary_names(self):
        home = tempfile.mkdtemp()
        config = Path(home) / ".config" / "agent-box"
        config.mkdir(parents=True)
        (config / "env").write_text("HARNESS=claude\nMODEL=sonnet\n")
        self.assertEqual(ns["scan"](home), [])

    def test_format_hint_never_includes_a_value(self):
        hint = ns["format_hint"]([{"name": "GH_TOKEN", "scope": "env", "path": "/x"}])
        self.assertIn("GH_TOKEN", hint)
        self.assertNotIn("ghp_", hint)
        self.assertIn("rotate", hint.lower())
        self.assertEqual(ns["format_hint"]([]), "")

    def test_cli_list_prints_the_hint_for_an_unprotected_plaintext_secret(self):
        home = tempfile.mkdtemp()
        config = Path(home) / ".config" / "agent-box"
        config.mkdir(parents=True)
        (config / "env").write_text("GH_TOKEN=ghp_notreal\n")
        cli = Path(self.tmp) / "cli.py"
        cli.write_text(CLI)
        result = subprocess.run(
            [PYBIN, "-I", str(cli), "--socket", self.broker.sock,
             "--profile", "testprofile", "list"],
            capture_output=True, text=True, env=dict(os.environ, HOME=home))
        self.assertIn("GH_TOKEN", result.stderr)
        self.assertIn("rotate", result.stderr.lower())
        self.assertNotIn("ghp_notreal", result.stderr)

    def test_cli_list_json_mode_has_no_hint_text(self):
        # --json output must stay machine-parseable; the hint is stderr-only
        # and only in the human-readable path.
        home = tempfile.mkdtemp()
        config = Path(home) / ".config" / "agent-box"
        config.mkdir(parents=True)
        (config / "env").write_text("GH_TOKEN=ghp_notreal\n")
        cli = Path(self.tmp) / "cli.py"
        cli.write_text(CLI)
        result = subprocess.run(
            [PYBIN, "-I", str(cli), "--json", "--profile", "testprofile",
             "--socket", self.broker.sock, "list"],
            capture_output=True, text=True, env=dict(os.environ, HOME=home))
        json.loads(result.stdout)  # must still be valid, bare JSON
        self.assertNotIn("GH_TOKEN", result.stdout)

    def test_resolve_profile_explicit_name_passes_through(self):
        self.assertEqual(ns["resolve_profile"]("work"), "work")
        with self.assertRaises(ns["SecretError"]):
            ns["resolve_profile"]("../etc")

    def test_resolve_profile_refuses_with_no_default_set(self):
        home = tempfile.mkdtemp()
        with self.assertRaises(ns["SecretError"]):
            ns["resolve_profile"](None, home=home)

    def test_resolve_profile_resolves_the_default_profile(self):
        home = tempfile.mkdtemp()
        profiles = Path(home) / ".config" / "agent-box" / "profiles"
        profiles.mkdir(parents=True)
        (profiles / "work.env").write_text("HARNESS=claude\n")
        (profiles / ".default").write_text("work\n")
        self.assertEqual(ns["resolve_profile"](None, home=home), "work")

    def test_resolve_profile_refuses_a_stale_default_pointer(self):
        # The profile the pointer names was since deleted - profile-cli.sh's
        # own default_name() treats that as "no default", not as the dead
        # name; resolve_profile must agree.
        home = tempfile.mkdtemp()
        profiles = Path(home) / ".config" / "agent-box" / "profiles"
        profiles.mkdir(parents=True)
        (profiles / ".default").write_text("deleted-profile\n")
        with self.assertRaises(ns["SecretError"]):
            ns["resolve_profile"](None, home=home)

    def test_cli_uses_the_default_profile_when_none_given(self):
        home = tempfile.mkdtemp()
        profiles = Path(home) / ".config" / "agent-box" / "profiles"
        profiles.mkdir(parents=True)
        (profiles / "work.env").write_text("HARNESS=claude\n")
        (profiles / ".default").write_text("work\n")
        cli = Path(self.tmp) / "cli.py"
        cli.write_text(CLI)
        env = dict(os.environ, HOME=home)

        def run(*args, stdin=None):
            return subprocess.run([PYBIN, "-I", str(cli), "--socket",
                                   self.broker.sock, *args], input=stdin,
                                  capture_output=True, text=True, env=env)
        self.assertEqual(run("set", "TOKEN", "--stdin", stdin="v\n").returncode, 0)
        listed = run("list")
        self.assertIn("TOKEN\tv1\tconfigured", listed.stdout)
        # It really did land in "work"'s own bucket, not a separate one.
        direct = self.broker.ask({"op": "list", "profile": "work"})
        self.assertEqual([s["name"] for s in direct["secrets"]], ["TOKEN"])

    def test_cli_refuses_a_name_that_is_a_harness_setting_of_the_profile(self):
        """A plain KEY=VALUE in the profile file is harness environment, and
        env-exec strips every broker name from it - so the same name in both
        would leave the harness setting silently unset."""
        home = tempfile.mkdtemp()
        profiles = Path(home) / ".config" / "agent-box" / "profiles"
        profiles.mkdir(parents=True)
        (profiles / "work.env").write_text(
            "HARNESS=claude\nMODEL=opus\nBASE_URL=https://x\n")
        cli = Path(self.tmp) / "cli.py"
        cli.write_text(CLI)

        def run(name, profile="work"):
            return subprocess.run(
                [PYBIN, "-I", str(cli), "--socket", self.broker.sock,
                 "--profile", profile, "set", name, "--stdin"],
                input=CANARY + "\n", capture_output=True, text=True,
                env=dict(os.environ, HOME=home))
        refused = run("BASE_URL")
        self.assertEqual(refused.returncode, 2)
        self.assertIn("already a harness setting", refused.stderr)
        self.assertNotIn(CANARY, refused.stdout + refused.stderr)
        self.assertEqual(
            self.broker.ask({"op": "list", "profile": "work"})["secrets"], [])
        # A different name, a different profile, and a reserved key name
        # (launch config, not environment) are all fine.
        self.assertEqual(run("OTHER").returncode, 0)
        self.assertEqual(run("BASE_URL", profile="elsewhere").returncode, 0)
        self.assertEqual(run("MODEL").returncode, 0)

    def test_cli_refuses_when_the_profile_exists_but_cannot_be_read(self):
        """A missing profile has no harness keys; one that exists and cannot
        be read is UNKNOWN, and a secret stored against it could later strip
        a real harness setting. A directory in the file's place raises the
        same OSError a permission failure does, without needing a uid."""
        home = tempfile.mkdtemp()
        profiles = Path(home) / ".config" / "agent-box" / "profiles"
        (profiles / "work.env").mkdir(parents=True)
        cli = Path(self.tmp) / "cli.py"
        cli.write_text(CLI)
        result = subprocess.run(
            [PYBIN, "-I", str(cli), "--socket", self.broker.sock,
             "--profile", "work", "set", "A", "--stdin"],
            input=CANARY + "\n", capture_output=True, text=True,
            env=dict(os.environ, HOME=home))
        self.assertEqual(result.returncode, 2)
        self.assertIn("cannot read profile work", result.stderr)
        self.assertNotIn(CANARY, result.stdout + result.stderr)
        self.assertEqual(
            self.broker.ask({"op": "list", "profile": "work"})["secrets"], [])

    def test_cli_refuses_cleanly_with_no_profile_and_no_default(self):
        home = tempfile.mkdtemp()
        cli = Path(self.tmp) / "cli.py"
        cli.write_text(CLI)
        result = subprocess.run(
            [PYBIN, "-I", str(cli), "--socket", self.broker.sock, "list"],
            capture_output=True, text=True, env=dict(os.environ, HOME=home))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no default profile", result.stderr)

    def test_namespace_bound_to_identity(self):
        self.broker.ask({"op": "set", "name": "A", "value": "v"})
        with self.assertRaises(ns["SecretError"]):
            ns["Store"](self.broker.root, "testprofile", "agent", os.getuid() + 1, b"\x00" * 32)

    def test_symlinked_record_is_not_followed(self):
        self.broker.ask({"op": "set", "name": "A", "value": "v"})
        victim = Path(self.tmp) / "victim"
        victim.write_text("untouched")
        rec = Path(self.broker.root) / "testprofile" / "A.rec"
        rec.unlink()
        rec.symlink_to(victim)
        self.broker.ask({"op": "set", "name": "A", "value": "w"})
        self.assertEqual(victim.read_text(), "untouched")

    def test_cli_round_trip_and_value_stays_off_argv(self):
        cli = Path(self.tmp) / "cli.py"
        cli.write_text(CLI)

        def run(*args, stdin=None):
            return subprocess.run([PYBIN, "-I", str(cli), "--socket",
                                   self.broker.sock, "--profile", "testprofile", *args],
                                  input=stdin, capture_output=True, text=True)
        self.assertEqual(run("set", "TOKEN", "--stdin", stdin=CANARY + "\n").returncode, 0)
        listed = run("list")
        self.assertIn("TOKEN\tv1\tconfigured", listed.stdout)
        self.assertNotIn(CANARY, listed.stdout + listed.stderr)
        self.assertNotEqual(run("set", "TOKEN", CANARY).returncode, 0)
        self.assertEqual(run("remove", "TOKEN").returncode, 0)

    def test_cli_with_explicit_profile_never_needs_a_default(self):
        # An explicit --profile must not depend on ~/.config/agent-box
        # existing at all - resolve_profile's explicit-name path never
        # touches the filesystem. A HOME with nothing in it proves it.
        cli = Path(self.tmp) / "cli.py"
        cli.write_text(CLI)
        env = dict(os.environ, HOME=tempfile.mkdtemp())
        result = subprocess.run(
            [PYBIN, "-I", str(cli), "--socket", self.broker.sock,
             "--profile", "work", "set", "A", "--stdin"],
            input="v\n", capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)

    # --- Per-profile isolation --------------------------------------------

    def test_profiles_do_not_see_each_others_secrets(self):
        self.broker.ask({"op": "set", "profile": "work", "name": "TOKEN", "value": "work-value"})
        self.broker.ask({"op": "set", "profile": "play", "name": "TOKEN", "value": "play-value"})
        self.broker.ask({"op": "set", "name": "TOKEN", "value": "default-value"})  # profile="testprofile"
        work = self.broker.ask({"op": "list", "profile": "work"})["secrets"]
        play = self.broker.ask({"op": "list", "profile": "play"})["secrets"]
        default = self.broker.ask({"op": "list"})["secrets"]
        self.assertEqual([s["name"] for s in work], ["TOKEN"])
        self.assertEqual([s["name"] for s in play], ["TOKEN"])
        self.assertEqual([s["name"] for s in default], ["TOKEN"])
        # Each namespace's own version counter is independent.
        self.assertEqual(work[0]["version"], 1)
        self.assertEqual(play[0]["version"], 1)

    # --- exec_with_secrets --------------------------------------------------

    def test_exec_delivers_secret_to_child_env_only(self):
        self.broker.ask({"op": "set", "name": "TOKEN", "value": CANARY})
        out_file = os.path.join(self.tmp, "out.txt")
        resp = self.broker.ask({
            "op": "exec",
            "argv": ["sh", "-c", f'printf %s "$TOKEN" > {out_file}'],
            "secretNames": ["TOKEN"], "cwd": self.tmp,
        })
        self.assertTrue(resp["ok"], resp)
        status = self.broker.wait_job(resp["jobId"])
        self.assertEqual(status["state"], "done")
        self.assertEqual(status["exitCode"], 0)
        # The value never appears in anything the broker hands back...
        self.assertNotIn(CANARY, json.dumps(status))
        # ...but it really did reach the child, which wrote it to a file the
        # broker never saw.
        self.assertEqual(Path(out_file).read_text(), CANARY)

    def test_exec_redacts_secret_from_captured_output(self):
        self.broker.ask({"op": "set", "name": "TOKEN", "value": CANARY})
        resp = self.broker.ask({
            "op": "exec", "argv": ["sh", "-c", 'echo "token is $TOKEN"'],
            "secretNames": ["TOKEN"], "cwd": self.tmp,
        })
        status = self.broker.wait_job(resp["jobId"])
        self.assertEqual(status["state"], "done")
        self.assertNotIn(CANARY, status["stdout"])
        self.assertIn("***redacted***", status["stdout"])

    def test_split_secret_prefix_is_never_published_while_running(self):
        self.broker.ask({"op": "set", "name": "TOKEN", "value": CANARY})
        script = ('import os,sys,time; v=os.environ["TOKEN"]; '
                  'sys.stdout.write("x"*10+v[:-1]); sys.stdout.flush(); time.sleep(1.5); '
                  'sys.stdout.write(v[-1]); sys.stdout.flush()')
        resp = self.broker.ask({"op": "exec", "argv": [PYBIN, "-c", script],
                                "secretNames": ["TOKEN"], "cwd": self.tmp})
        deadline = time.time() + 1.0
        while time.time() < deadline:
            status = self.broker.ask({"op": "status", "jobId": resp["jobId"]})
            self.assertNotIn(CANARY[:-1], status["stdout"])
            self.assertNotIn(CANARY[:8], status["stdout"])
            time.sleep(0.05)
        final = self.broker.wait_job(resp["jobId"])
        self.assertNotIn(CANARY, final["stdout"])
        self.assertIn("***redacted***", final["stdout"])

    def test_store_refuses_more_names_than_a_list_can_carry(self):
        for index in range(ns["SECRET_MAX_NAMES"]):
            self.assertTrue(self.broker.ask({"op": "set", "name": f"N{index}", "value": "v"})["ok"])
        over = self.broker.ask({"op": "set", "name": "ONE_TOO_MANY", "value": "v"})
        self.assertFalse(over["ok"])
        # An existing name can still be rotated.
        self.assertTrue(self.broker.ask({"op": "set", "name": "N0", "value": "w"})["ok"])

    def test_scan_skips_a_fifo_instead_of_blocking(self):
        home = tempfile.mkdtemp()
        config = Path(home) / ".config" / "agent-box"
        config.mkdir(parents=True)
        os.mkfifo(config / "env")
        started = time.time()
        self.assertEqual(ns["scan"](home), [])
        self.assertLess(time.time() - started, 5)

    def test_truncated_capture_never_releases_a_partial_secret(self):
        self.broker.ask({"op": "set", "name": "TOKEN", "value": CANARY})
        # Enough copies that the raw cap cuts one in half, offset by a
        # 3-byte pad so the cut cannot land on a copy boundary.
        script = ('import os,sys; v=os.environ["TOKEN"]; '
                  'sys.stdout.write("yyy"+v*(70000//len(v)+5))')
        resp = self.broker.ask({"op": "exec", "argv": [PYBIN, "-c", script],
                                "secretNames": ["TOKEN"], "cwd": self.tmp})
        final = self.broker.wait_job(resp["jobId"])
        self.assertTrue(final["stdoutTruncated"])
        self.assertNotIn(CANARY[:8], final["stdout"])

    def test_scan_skips_a_symlinked_env_file(self):
        home = tempfile.mkdtemp()
        config = Path(home) / ".config" / "agent-box"
        config.mkdir(parents=True)
        target = Path(home) / "elsewhere"
        target.write_text("API_TOKEN=x\n")
        os.symlink(target, config / "env")
        self.assertEqual(ns["scan"](home), [])

    def test_oversize_status_reply_keeps_its_output_and_marks_truncation(self):
        self.broker.ask({"op": "set", "name": "TOKEN", "value": "t"})
        resp = self.broker.ask({"op": "exec", "argv": [PYBIN, "-c", "import sys; sys.stdout.write('a'*65536)"],
                                "secretNames": ["TOKEN"], "cwd": self.tmp})
        status = self.broker.wait_job(resp["jobId"])
        self.assertTrue(status["ok"], status)
        self.assertTrue(status["stdout"].startswith("aaaa"))
        self.assertTrue(status["stdoutTruncated"])

    def test_exec_rejects_unknown_secret_name(self):
        resp = self.broker.ask({"op": "exec", "argv": ["echo", "hi"],
                                "secretNames": ["NOPE"]})
        status = self.broker.wait_job(resp["jobId"])
        self.assertEqual(status["state"], "error")

    def test_exec_idempotency_key_replays_the_same_job(self):
        first = self.broker.ask({
            "op": "exec", "argv": ["echo", "hi"], "secretNames": [], "cwd": self.tmp,
            "idempotencyKey": "run-1",
        })
        second = self.broker.ask({
            "op": "exec", "argv": ["echo", "hi"], "secretNames": [], "cwd": self.tmp,
            "idempotencyKey": "run-1",
        })
        self.assertEqual(first["jobId"], second["jobId"])
        conflicting = self.broker.ask({
            "op": "exec", "argv": ["echo", "different"], "secretNames": [], "cwd": self.tmp,
            "idempotencyKey": "run-1",
        })
        self.assertFalse(conflicting["ok"])
        status = self.broker.wait_job(first["jobId"])
        self.assertEqual(status["state"], "done")

    def test_exec_timeout_kills_the_job(self):
        resp = self.broker.ask({
            "op": "exec", "argv": ["sleep", "30"], "secretNames": [], "cwd": self.tmp,
            "timeoutMs": 300,
        })
        status = self.broker.wait_job(resp["jobId"], timeout=10)
        self.assertEqual(status["state"], "timeout")

    def test_exec_cancel_stops_a_running_job(self):
        resp = self.broker.ask({"op": "exec", "argv": ["sleep", "30"], "secretNames": [],
                                "cwd": self.tmp})
        time.sleep(0.2)
        cancelled = self.broker.ask({"op": "cancel", "jobId": resp["jobId"]})
        self.assertIn(cancelled["state"], ("cancelled", "done", "error"))
        status = self.broker.wait_job(resp["jobId"], timeout=10)
        # Not strictly "cancelled": cancel() and _drain() race to set the
        # final state after the kill signal lands (see secret-jobs.py's
        # cancel()), so "error" (exit code from the SIGKILL) is an
        # acceptable outcome too - the job is dead either way.
        self.assertIn(status["state"], ("cancelled", "error"))

    def test_corrupt_record_refuses_the_request_without_crashing_broker(self):
        self.broker.ask({"op": "set", "name": "TOKEN", "value": "v"})
        rec = Path(self.broker.root) / "testprofile" / "TOKEN.rec"
        for garbage in (b"not json at all", b'"a json string, not an object"',
                       b'{"version": 1}',  # missing nonce/ct
                       b'{"version": "not an int", "nonce": "AA==", "ct": "AA=="}'):
            rec.write_bytes(garbage)
            resp = self.broker.ask({"op": "exec", "argv": ["echo", "hi"],
                                    "secretNames": ["TOKEN"], "cwd": self.tmp})
            self.assertTrue(resp["ok"], resp)
            status = self.broker.wait_job(resp["jobId"])
            self.assertEqual(status["state"], "error")
            self.assertIsNone(self.broker.proc.poll(), "broker exited on a corrupt record")
        self.assertTrue(self.broker.ask({"op": "list"})["ok"])

    def test_large_job_output_does_not_crash_the_broker(self):
        # Every byte a control character is close to worst-case for JSON
        # escaping (each can become a 6-byte \\u00NN), which can make an
        # already-capped stream's reply bigger than the wire frame limit.
        resp = self.broker.ask({
            "op": "exec", "cwd": self.tmp, "secretNames": [],
            "argv": ["python3", "-c",
                    "import sys; sys.stdout.buffer.write(b'\\x01' * 70000); "
                    "sys.stderr.buffer.write(b'\\x01' * 70000)"],
        })
        self.assertTrue(resp["ok"], resp)
        status = self.broker.wait_job(resp["jobId"], timeout=10)
        self.assertIn(status["state"], ("done", "error"))
        self.assertIsNone(self.broker.proc.poll(), "broker exited on oversized job output")
        self.assertTrue(self.broker.ask({"op": "list"})["ok"])

    def test_failed_job_start_does_not_leak_a_job_slot(self):
        # A worker path that cannot be exec'd at all, the way a
        # misconfigured unit or a missing systemd-run would look.
        tmp = tempfile.mkdtemp()
        script = os.path.join(tmp, "broker.py")
        Path(script).write_text(BROKER)
        sock = os.path.join(tmp, "b.sock")
        env = dict(os.environ, AGENT_BOX_SECRET_BROKER_ALLOW_DEV_LAUNCHER="1")
        proc = subprocess.Popen(
            [PYBIN, "-I", script, "--user", "agent", "--uid", str(os.getuid()),
             "--store-root", os.path.join(tmp, "store"), "--socket", sock,
             "--worker", os.path.join(tmp, "does-not-exist.py"),
             "--dev-direct-launcher"],
            stderr=subprocess.PIPE, env=env)
        self.addCleanup(lambda: (proc.kill(), proc.wait(), proc.stderr.close()))
        for _ in range(100):
            if os.path.exists(sock):
                break
            time.sleep(0.05)
        else:
            raise RuntimeError(proc.stderr.read().decode())

        def ask(req):
            conn = socket.socket(socket.AF_UNIX)
            conn.settimeout(15)
            conn.connect(sock)
            ns["send_frame"](conn, req)
            out = ns["recv_frame"](conn)
            conn.close()
            return out

        for _ in range(ns["SECRET_MAX_JOBS_PER_USER"] + 1):
            resp = ask({"op": "exec", "argv": ["echo", "hi"], "secretNames": [], "cwd": tmp, "profile": "testprofile"})
            self.assertTrue(resp["ok"], resp)
            deadline = time.time() + 5
            status = {"state": "pending"}
            while status["state"] in ("pending", "running") and time.time() < deadline:
                status = ask({"op": "status", "jobId": resp["jobId"], "profile": "testprofile"})
                time.sleep(0.05)
            self.assertEqual(status["state"], "error")
        # If a failed start had left its job "running" forever, this next
        # one would be refused with "too many active jobs".
        last = ask({"op": "exec", "argv": ["echo", "hi"], "secretNames": [], "cwd": tmp, "profile": "testprofile"})
        self.assertTrue(last["ok"], last)

    def test_read_only_ops_do_not_create_a_namespace(self):
        ghost = os.path.join(self.broker.root, "ghost")
        resp = self.broker.ask({"op": "list", "profile": "ghost"})
        self.assertEqual(resp, {"ok": True, "secrets": []})
        resp = self.broker.ask({"op": "remove", "name": "K", "profile": "ghost"})
        self.assertFalse(resp["ok"], resp)
        # exec without secrets still runs; with one, it is "no such secret".
        resp = self.broker.ask({"op": "exec", "argv": ["echo", "hi"], "secretNames": [],
                                "cwd": self.tmp, "profile": "ghost"})
        self.assertTrue(resp["ok"], resp)
        done = self.broker.wait_job(resp["jobId"], profile="ghost")
        self.assertEqual(done["state"], "done", done)
        resp = self.broker.ask({"op": "exec", "argv": ["true"], "secretNames": ["K"],
                                "cwd": self.tmp, "profile": "ghost"})
        done = self.broker.wait_job(resp["jobId"], profile="ghost")
        self.assertEqual(done["state"], "error", done)
        self.assertIn("no such secret", done["stderr"])
        self.assertFalse(os.path.exists(ghost), "a read-only op created a namespace")
        # set is what creates it.
        resp = self.broker.ask({"op": "set", "name": "K", "value": "v", "profile": "ghost"})
        self.assertTrue(resp["ok"], resp)
        self.assertTrue(os.path.isdir(ghost))

    def test_exec_concurrency_cap_per_user(self):
        jobs = []
        for _ in range(ns["SECRET_MAX_JOBS_PER_USER"]):
            resp = self.broker.ask({"op": "exec", "argv": ["sleep", "5"], "secretNames": [],
                                    "cwd": self.tmp})
            self.assertTrue(resp["ok"], resp)
            jobs.append(resp["jobId"])
        over = self.broker.ask({"op": "exec", "argv": ["sleep", "5"], "secretNames": [],
                                "cwd": self.tmp})
        self.assertFalse(over["ok"])
        for job_id in jobs:
            self.broker.ask({"op": "cancel", "jobId": job_id})


class Bounds(unittest.TestCase):
    """In-process checks of the broker's persistent and in-memory bounds."""

    def setUp(self):
        check_crypto_available()
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_namespace_quota_refuses_new_keeps_existing(self):
        root = os.path.join(self.tmp, "nested", "store")
        key = b"\x00" * 32
        limit = ns["SECRET_MAX_NAMESPACES_PER_USER"]
        for i in range(limit):
            ns["Store"](root, f"p{i}", "agent", os.getuid(), key).close()
        with self.assertRaises(ns["SecretError"]):
            ns["Store"](root, "one-too-many", "agent", os.getuid(), key)
        self.assertFalse(os.path.exists(os.path.join(root, "one-too-many")))
        # An existing namespace stays reachable at the cap.
        ns["Store"](root, "p0", "agent", os.getuid(), key).close()

    def test_retry_after_failed_parent_sync_still_syncs(self):
        """A parent fsync that fails after mkdir leaves the directories in
        place; the retry finds them existing and must sync the parents
        anyway, or a later write is acknowledged without durable entries."""
        root = os.path.join(self.tmp, "u", "store")
        # Fail the sync of each level in turn: the namespace's parent (the
        # user root), the user root's parent, and the parent of the first
        # directory the failed attempt created.
        for target in (root, os.path.dirname(root), self.tmp):
            with self.subTest(failed_sync=target):
                self._retry_after_failed_sync(root, target)

    def _retry_after_failed_sync(self, root, target):
        shutil.rmtree(os.path.join(self.tmp, "u"), ignore_errors=True)
        key = b"\x00" * 32
        real_fsync = os.fsync
        synced = []

        def path_of(fd):
            return os.readlink(f"/proc/self/fd/{fd}")

        def failing(fd):
            if path_of(fd) == target:
                raise OSError(5, "injected fsync failure")
            real_fsync(fd)

        def recording(fd):
            synced.append(path_of(fd))
            real_fsync(fd)

        os.fsync = failing
        try:
            with self.assertRaises(OSError):
                ns["Store"](root, "p", "agent", os.getuid(), key)
        finally:
            os.fsync = real_fsync
        self.assertTrue(os.path.isdir(root),
                        "the failed attempt was expected to leave its directories")
        os.fsync = recording
        try:
            ns["Store"](root, "p", "agent", os.getuid(), key).close()
        finally:
            os.fsync = real_fsync
        for level in (root, os.path.dirname(root), self.tmp):
            self.assertIn(level, synced, f"retry did not sync {level}")

    def test_retained_job_results_are_bounded(self):
        class Launcher:
            def start(self, job, *args):
                job.state = "done"
                job.exit_code = 0
                job.finished_at = time.time()

            def kill(self, job):
                pass

        manager = ns["JobManager"](Launcher(), 1024, 2, max_retained=3)
        manager._drain = lambda *a: None
        req = {"op": "exec", "argv": ["true"], "secretNames": [], "cwd": self.tmp}
        for _ in range(3):
            manager.start("p", dict(req), lambda name: None)
        with self.assertRaises(ns["SecretError"]):
            manager.start("p", dict(req), lambda name: None)
        # The retention sweep frees the slots again.
        manager.sweep(-1)
        manager.start("p", dict(req), lambda name: None)


AWS_ROLE = "arn:aws:iam::123456789012:role/agent-box-test"
AZ_ID = "11111111-2222-3333-4444-555555555555"
GCP_AUD = "//iam.googleapis.com/projects/123/locations/global/workloadIdentityPools/p/providers/box"
TARGETS = {"targets": {
    "aws:test": {"roleArn": AWS_ROLE},
    "aws:once": {"roleArn": AWS_ROLE, "windowSeconds": 0},
    "aws:scoped": {"roleArn": AWS_ROLE, "profiles": ["deploy"]},
    "aws:envtoo": {"roleArn": AWS_ROLE, "deliverEnv": True, "ttlSeconds": 120},
    "azure:dev": {"clientId": AZ_ID, "tenantId": AZ_ID, "deliverEnv": True},
    "gcp:ci": {"audience": GCP_AUD, "serviceAccount": "ci@proj.iam.gserviceaccount.com"},
}}


class OidcIssuer(unittest.TestCase):
    ISSUER = "https://box.example.test/oidc"
    # Prints each variable the job sees, plus the contents and mode of the token file.
    SCRIPT = ('printf "%s\\n" "$AWS_WEB_IDENTITY_TOKEN_FILE" > "$OUT.file"; '
              'printf "%s" "$AGENT_BOX_OIDC_TOKEN" > "$OUT.env"; '
              'for v in AWS_ROLE_ARN AWS_ROLE_SESSION_NAME AZURE_CLIENT_ID AZURE_FEDERATED_TOKEN_FILE '
              'GOOGLE_APPLICATION_CREDENTIALS ARM_OIDC_TOKEN; do eval "printf \'%s=%s\\n\' $v \\"\\${$v}\\""; done > "$OUT.vars"; '
              'for f in "$AWS_WEB_IDENTITY_TOKEN_FILE" "$AZURE_FEDERATED_TOKEN_FILE"; do '
              '[ -n "$f" ] && cp "$f" "$OUT.tok" && stat -c %a "$f" > "$OUT.mode" && dirname "$f" > "$OUT.dir"; done; '
              '[ -n "$GOOGLE_APPLICATION_CREDENTIALS" ] && cp "$GOOGLE_APPLICATION_CREDENTIALS" "$OUT.gcp"; '
              'echo "t=$(cat "$OUT.tok" 2>/dev/null)"')

    @classmethod
    def setUpClass(cls):
        check_crypto_available()

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.public = os.path.join(self.tmp, "public")
        self.run_dir = os.path.join(self.tmp, "run-oidc")
        self.targets = os.path.join(self.tmp, "targets.json")
        Path(self.targets).write_text(json.dumps(TARGETS))
        self.broker = self.start_broker()

    def start_broker(self, **extra):
        broker = Broker(self.tmp, extra_env={
            "AGENT_BOX_OIDC_ISSUER": self.ISSUER,
            "AGENT_BOX_OIDC_PUBLIC_DIR": self.public,
            "AGENT_BOX_OIDC_TARGETS_PATH": self.targets,
            "AGENT_BOX_OIDC_RUN_DIR": self.run_dir,
            "AGENT_BOX_OIDC_PRESENCE": "off", **extra})
        self.addCleanup(broker.stop)
        return broker

    def out(self, suffix):
        return Path(self.tmp, "out" + suffix)

    def run_job(self, target="aws:test", **extra):
        req = {"op": "exec", "argv": ["sh", "-c", self.SCRIPT],
               "secretNames": [], "cwd": self.tmp,
               "env": {"OUT": os.path.join(self.tmp, "out")}, "oidc": {"target": target}}
        req.update(extra)
        resp = self.broker.ask(req)
        self.assertTrue(resp["ok"], resp)
        return self.broker.wait_job(resp["jobId"])

    def decode(self, token):
        import base64
        head, body, sig = token.split(".")
        pad = lambda v: base64.urlsafe_b64decode(v + "=" * (-len(v) % 4))
        return json.loads(pad(head)), json.loads(pad(body)), pad(sig), head + "." + body

    def test_aws_target_gives_the_sdk_variables_and_a_token_file_not_an_env_token(self):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        status = self.run_job("aws:test")
        self.assertEqual(status["state"], "done", status)
        token = self.out(".tok").read_text()
        # Redacted from captured output, never in the broker's reply, NOT in the env.
        self.assertNotIn(token, json.dumps(status))
        self.assertIn("t=***redacted***", status["stdout"])
        self.assertEqual(self.out(".env").read_text(), "")
        self.assertEqual(self.out(".mode").read_text().strip(), "400")
        variables = self.out(".vars").read_text()
        self.assertIn("AWS_ROLE_ARN=" + AWS_ROLE, variables)
        self.assertIn("AWS_ROLE_SESSION_NAME=agent-box-", variables)
        self.assertIn("ARM_OIDC_TOKEN=\n", variables)
        header, claims, sig, signing_input = self.decode(token)
        jwks = json.loads(Path(self.public, "jwks.json").read_text())
        jwk = jwks["keys"][0]
        self.assertNotIn("d", jwk)
        self.assertEqual((header["alg"], header["kid"]), ("ES256", jwk["kid"]))
        import base64
        num = lambda v: int.from_bytes(base64.urlsafe_b64decode(v + "=" * (-len(v) % 4)), "big")
        public = ec.EllipticCurvePublicNumbers(num(jwk["x"]), num(jwk["y"]), ec.SECP256R1()).public_key()
        public.verify(encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")),
                      signing_input.encode(), ec.ECDSA(hashes.SHA256()))
        self.assertEqual((claims["iss"], claims["aud"]), (self.ISSUER, "sts.amazonaws.com"))
        self.assertEqual(claims["sub"], "box:box.example.test:user:agent:profile:testprofile")
        self.assertEqual(claims["exp"] - claims["iat"], 300)
        discovery = json.loads(Path(self.public, "openid-configuration.json").read_text())
        self.assertEqual(discovery["jwks_uri"], self.ISSUER + "/.well-known/jwks.json")

    def test_the_token_file_is_gone_when_the_job_ends(self):
        self.run_job("aws:test")
        job_dir = self.out(".dir").read_text().strip()
        for _ in range(100):
            if not os.path.exists(job_dir):
                break
            time.sleep(0.05)
        self.assertFalse(os.path.exists(job_dir))

    def test_env_delivery_is_opt_in_and_ttl_comes_from_the_target(self):
        status = self.run_job("aws:envtoo")
        self.assertEqual(status["state"], "done", status)
        env_token = self.out(".env").read_text()
        self.assertEqual(env_token, self.out(".tok").read_text())
        _, claims, _, _ = self.decode(env_token)
        self.assertEqual(claims["exp"] - claims["iat"], 120)
        self.assertNotIn(env_token, json.dumps(status))

    def test_azure_target_uses_the_azure_audience_and_variables(self):
        status = self.run_job("azure:dev")
        self.assertEqual(status["state"], "done", status)
        variables = self.out(".vars").read_text()
        self.assertIn("AZURE_CLIENT_ID=" + AZ_ID, variables)
        self.assertIn("AZURE_FEDERATED_TOKEN_FILE=/", variables)
        _, claims, _, _ = self.decode(self.out(".tok").read_text())
        self.assertEqual(claims["aud"], "api://AzureADTokenExchange")
        self.assertEqual(self.out(".env").read_text(), claims and self.out(".tok").read_text())

    def test_gcp_target_writes_an_external_account_config_pointing_at_the_file(self):
        status = self.run_job("gcp:ci")
        self.assertEqual(status["state"], "done", status)
        config = json.loads(self.out(".gcp").read_text())
        self.assertEqual(config["type"], "external_account")
        self.assertEqual(config["audience"], GCP_AUD)
        self.assertTrue(os.path.isabs(config["credential_source"]["file"]))
        self.assertIn("ci@proj.iam.gserviceaccount.com", config["service_account_impersonation_url"])

    def test_signing_key_is_private_and_stable_across_restart(self):
        key_path = os.path.join(self.tmp, ".oidc-key.pem")
        self.assertEqual(os.stat(key_path).st_mode & 0o777, 0o600)
        first = json.loads(Path(self.public, "jwks.json").read_text())
        self.broker.stop()
        os.unlink(self.broker.sock)
        self.broker = self.start_broker()
        self.assertEqual(json.loads(Path(self.public, "jwks.json").read_text()), first)

    def test_a_request_may_only_name_a_declared_target(self):
        for bad in ({"audience": "sts.amazonaws.com"}, {"target": "aws:test", "audience": "x"},
                    {"target": "aws:test", "ttlSeconds": 600}, {"target": "aws:nope"},
                    {"target": "a b"}, {"target": ""}, {}):
            resp = self.broker.ask({"op": "exec", "argv": ["true"], "oidc": bad})
            self.assertFalse(resp["ok"], bad)

    def test_the_reserved_env_names_cannot_be_set_or_named_as_secrets(self):
        self.broker.ask({"op": "set", "name": "AGENT_BOX_OIDC_TOKEN", "value": CANARY})
        for name in ("AGENT_BOX_OIDC_TOKEN", "AWS_ROLE_ARN", "AWS_WEB_IDENTITY_TOKEN_FILE",
                     "AZURE_FEDERATED_TOKEN_FILE", "GOOGLE_APPLICATION_CREDENTIALS", "ARM_OIDC_TOKEN"):
            for extra in ({"secretNames": [name]}, {"env": {name: "x"}}):
                resp = self.broker.ask({"op": "exec", "argv": ["true"],
                                        "oidc": {"target": "aws:test"}, **extra})
                self.assertFalse(resp["ok"], (name, extra))

    def test_a_request_cannot_choose_the_subject(self):
        for extra in ({"user": "root"}, {"oidc": {"target": "aws:test", "sub": "root"}}):
            req = {"op": "exec", "argv": ["true"], "oidc": {"target": "aws:test"}}
            req.update(extra)
            self.assertFalse(self.broker.ask(req)["ok"])

    def test_profile_is_part_of_the_subject(self):
        resp = self.broker.ask({"op": "exec", "profile": "other-1", "argv": ["sh", "-c", self.SCRIPT],
                                "env": {"OUT": os.path.join(self.tmp, "out")},
                                "oidc": {"target": "aws:test"}, "cwd": self.tmp})
        self.broker.wait_job(resp["jobId"], profile="other-1")
        _, claims, _, _ = self.decode(self.out(".tok").read_text())
        self.assertTrue(claims["sub"].endswith(":profile:other-1"))

    def test_a_bad_targets_file_stops_the_broker(self):
        self.broker.stop()
        os.unlink(self.broker.sock)
        for doc in ({"targets": {"aws:x": {"roleArn": "not-an-arn"}}},
                    {"targets": {"aws:x": {"roleArn": AWS_ROLE, "audience": "evil"}}},
                    {"targets": {"aws:x": {"roleArn": AWS_ROLE, "windowSeconds": 10 ** 9}}},
                    {"targets": {"nope": {}}}, {"targets": []}):
            Path(self.targets).write_text(json.dumps(doc))
            with self.assertRaises(RuntimeError, msg=doc):
                self.start_broker()


class OidcPresence(unittest.TestCase):
    """The tap: a software WebAuthn authenticator stands in for the YubiKey."""
    ISSUER = "https://box.example.test/oidc"
    RP = "box.example.test"

    @classmethod
    def setUpClass(cls):
        check_crypto_available()

    def setUp(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        self.ec = ec
        self.tmp = tempfile.mkdtemp()
        self.priv = ec.generate_private_key(ec.SECP256R1())
        self.cred = self.b64u(b"credential-one")
        spki = self.priv.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        self.passkeys = os.path.join(self.tmp, "passkeys.json")
        Path(self.passkeys).write_text(json.dumps({"credentials": [
            {"id": self.cred, "spki": self.b64u(spki), "rp_id": self.RP, "label": "k", "sign_count": 0}]}))
        self.targets = os.path.join(self.tmp, "targets.json")
        Path(self.targets).write_text(json.dumps(TARGETS))
        self.count = 0
        self.broker = Broker(self.tmp, extra_env={
            "AGENT_BOX_OIDC_ISSUER": self.ISSUER,
            "AGENT_BOX_OIDC_PUBLIC_DIR": os.path.join(self.tmp, "public"),
            "AGENT_BOX_OIDC_TARGETS_PATH": self.targets,
            "AGENT_BOX_OIDC_RUN_DIR": os.path.join(self.tmp, "run-oidc"),
            "AGENT_BOX_OIDC_PASSKEYS_PATH": self.passkeys})
        self.addCleanup(self.broker.stop)

    @staticmethod
    def b64u(raw):
        import base64
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    def sha(self, data):
        import hashlib
        return hashlib.sha256(data).digest()

    def assertion(self, challenge, flags=0x05, rp=None, origin=None, kind="webauthn.get",
                  count=None, priv=None):
        self.count = self.count + 1 if count is None else count
        auth = self.sha((rp or self.RP).encode()) + bytes([flags]) + self.count.to_bytes(4, "big")
        client = json.dumps({"type": kind, "challenge": challenge,
                             "origin": origin or "https://" + self.RP}).encode()
        sig = (priv or self.priv).sign(auth + self.sha(client), self.ec.ECDSA(__import__("cryptography.hazmat.primitives.hashes", fromlist=["SHA256"]).SHA256()))
        return {"authenticator_data": self.b64u(auth), "client_data_json": self.b64u(client),
                "signature": self.b64u(sig)}

    def exec_req(self, target):
        return {"op": "exec", "argv": ["sh", "-c", 'cat "$AWS_WEB_IDENTITY_TOKEN_FILE" > "$OUT"'],
                "secretNames": [], "cwd": self.tmp, "env": {"OUT": os.path.join(self.tmp, "tok")},
                "oidc": {"target": target}}

    def need_approval(self, target="aws:test"):
        resp = self.broker.ask(self.exec_req(target))
        self.assertEqual((resp["ok"], resp["error"]), (False, "approval required"), resp)
        pending = self.broker.ask({"op": "oidc_pending"})["pending"]
        item = [p for p in pending if p["id"] == resp["approvalId"]][0]
        self.assertEqual(item["target"], target)
        return item

    def tap(self, item, **kw):
        body = self.assertion(item["challenge"], **kw)
        return self.broker.ask({"op": "oidc_answer", "id": item["id"], "credentialId": self.cred, **body})

    def run_ok(self, target="aws:test"):
        resp = self.broker.ask(self.exec_req(target))
        self.assertTrue(resp["ok"], resp)
        self.assertEqual(self.broker.wait_job(resp["jobId"])["state"], "done")
        return json.loads(__import__("base64").urlsafe_b64decode(
            (lambda b: b + "=" * (-len(b) % 4))(Path(self.tmp, "tok").read_text().split(".")[1])))

    def test_no_token_without_a_tap_then_a_window_opens(self):
        item = self.need_approval()
        self.assertEqual(self.broker.ask({"op": "oidc_state", "id": item["id"]})["state"], "pending")
        self.assertTrue(self.tap(item)["ok"])
        self.assertEqual(self.broker.ask({"op": "oidc_state", "id": item["id"]})["state"], "approved")
        claims = self.run_ok()
        self.assertEqual(claims["amr"], ["hwk", "user"])
        self.assertEqual(claims["key"], __import__("hashlib").sha256(self.cred.encode()).hexdigest()[:16])
        self.run_ok()  # inside the window: no second tap
        windows = self.broker.ask({"op": "oidc_windows"})["windows"]
        self.assertEqual([w["target"] for w in windows], ["aws:test"])
        self.assertGreater(windows[0]["expiresIn"], 3500)

    def ask_as(self, profile, target):
        return self.broker.ask({**self.exec_req(target), "profile": profile})

    def test_a_window_belongs_to_one_profile(self):
        self.tap(self.need_approval())          # profile "testprofile"
        self.run_ok()
        resp = self.ask_as("other-1", "aws:test")
        self.assertEqual((resp["ok"], resp["error"]), (False, "approval required"), resp)
        pending = self.broker.ask({"op": "oidc_pending"})["pending"]
        self.assertEqual([p["profile"] for p in pending], ["other-1"])
        windows = self.broker.ask({"op": "oidc_windows"})["windows"]
        self.assertEqual([(w["profile"], w["target"]) for w in windows], [("testprofile", "aws:test")])

    def test_revoke_can_be_limited_to_one_profile(self):
        self.tap(self.need_approval())
        self.assertTrue(self.broker.ask({"op": "oidc_revoke", "forProfile": "other-1"})["ok"])
        self.run_ok()                            # testprofile's window is still open
        self.assertTrue(self.broker.ask({"op": "oidc_revoke", "forProfile": "testprofile"})["ok"])
        self.need_approval()

    def test_a_target_can_be_limited_to_named_profiles(self):
        resp = self.broker.ask(self.exec_req("aws:scoped"))
        self.assertEqual((resp["ok"], resp["error"]), (False, "this profile may not use that oidc target"))
        resp = self.ask_as("deploy", "aws:scoped")
        self.assertEqual(resp["error"], "approval required")

    def test_a_zero_second_window_is_single_use(self):
        self.tap(self.need_approval("aws:once"))
        self.run_ok("aws:once")
        self.need_approval("aws:once")

    def test_revoke_closes_the_window(self):
        self.tap(self.need_approval())
        self.run_ok()
        self.assertTrue(self.broker.ask({"op": "oidc_revoke", "target": "aws:test"})["ok"])
        self.need_approval()

    def test_a_bad_assertion_never_opens_a_window(self):
        item = self.need_approval()
        other = self.ec.generate_private_key(self.ec.SECP256R1())
        cases = {
            "no user verification": dict(flags=0x01),
            "no user presence": dict(flags=0x04),
            "wrong type": dict(kind="webauthn.create"),
            "wrong origin": dict(origin="https://evil.example"),
            "wrong rp": dict(rp="evil.example"),
            "other key": dict(priv=other),
        }
        for name, kw in cases.items():
            self.assertFalse(self.tap(item, **kw)["ok"], name)
        body = self.assertion(self.b64u(b"another challenge"))
        self.assertFalse(self.broker.ask({"op": "oidc_answer", "id": item["id"],
                                          "credentialId": self.cred, **body})["ok"])
        resp = self.broker.ask({"op": "oidc_answer", "id": item["id"], "credentialId": "unknown",
                                **self.assertion(item["challenge"])})
        self.assertFalse(resp["ok"])
        self.assertIsNone(self.broker.ask({"op": "oidc_windows"})["windows"] or None)
        self.assertTrue(self.tap(item)["ok"])  # still pending: a real tap works

    def test_a_replayed_assertion_is_refused(self):
        item = self.need_approval()
        body = self.assertion(item["challenge"], count=5)
        ask = {"op": "oidc_answer", "id": item["id"], "credentialId": self.cred, **body}
        self.assertTrue(self.broker.ask(ask)["ok"])
        self.broker.ask({"op": "oidc_revoke"})
        again = self.need_approval()
        # The same counter value again (a captured assertion re-sent) must fail.
        self.assertFalse(self.broker.ask({"op": "oidc_answer", "id": again["id"],
                                          "credentialId": self.cred,
                                          **self.assertion(again["challenge"], count=5)})["ok"])

    def test_a_tap_for_one_target_does_not_open_another(self):
        item = self.need_approval("aws:test")
        self.tap(item)
        self.need_approval("aws:envtoo")

    def test_the_challenge_is_bound_to_the_request(self):
        first = self.need_approval("aws:test")
        second = self.need_approval("aws:envtoo")
        self.assertNotEqual(first["challenge"], second["challenge"])
        wrong = self.assertion(first["challenge"])
        resp = self.broker.ask({"op": "oidc_answer", "id": second["id"], "credentialId": self.cred, **wrong})
        self.assertFalse(resp["ok"])

    def test_deny_ends_the_request(self):
        item = self.need_approval()
        self.assertTrue(self.broker.ask({"op": "oidc_deny", "id": item["id"]})["ok"])
        self.assertEqual(self.broker.ask({"op": "oidc_state", "id": item["id"]})["state"], "denied")
        self.assertFalse(self.tap(item)["ok"])

    def test_no_enrolled_passkey_means_no_token(self):
        Path(self.passkeys).write_text(json.dumps({"credentials": []}))
        resp = self.broker.ask(self.exec_req("aws:test"))
        self.assertFalse(resp["ok"])
        self.assertIn("no passkey enrolled", resp["error"])

    def test_a_removed_passkey_stops_counting_at_once(self):
        item = self.need_approval()
        Path(self.passkeys).write_text(json.dumps({"credentials": []}))
        self.assertFalse(self.tap(item)["ok"])

    def test_approval_ops_are_strict(self):
        self.assertFalse(self.broker.ask({"op": "oidc_pending", "extra": 1})["ok"])
        self.assertFalse(self.broker.ask({"op": "oidc_answer", "id": "x"})["ok"])


class OidcIssuerChoice(unittest.TestCase):
    """Which issuer URL: explicit, else the custom domain, else the default; pinned at the first token."""

    @classmethod
    def setUpClass(cls):
        check_crypto_available()
        cls.lib = dict(ns)
        exec(compile(OIDC, "oidc.py", "exec"), cls.lib)

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def snippet(self, name, first_line):
        path = os.path.join(self.tmp, name)
        Path(path).write_text(first_line + "\nbox.example {\n}\n")
        return path

    def test_custom_domain_beats_the_default_and_explicit_beats_both(self):
        good = self.snippet("a.caddy", "# agent-box custom domain: Box.Example.COM")
        resolve = self.lib["resolve_issuer"]
        self.assertEqual(resolve(None, "https://d.test/oidc", [good], None)[0], "https://box.example.com/oidc")
        self.assertEqual(resolve("https://x.test/oidc", "https://d.test/oidc", [good], None)[0], "https://x.test/oidc")
        self.assertEqual(resolve(None, "https://d.test/oidc", [], None)[0], "https://d.test/oidc")

    def test_only_a_settings_written_dns_name_counts(self):
        resolve = self.lib["resolve_issuer"]
        for first in ("# something else: box.example.com", "# agent-box custom domain: 10.1.2.3",
                      "# agent-box custom domain: bad_name.example", "# agent-box custom domain: a b.example",
                      "# agent-box custom domain: "):
            path = self.snippet("b.caddy", first)
            self.assertEqual(resolve(None, "https://d.test/oidc", [path], None)[0], "https://d.test/oidc", first)
        first_user = self.snippet("u1.caddy", "# agent-box custom domain: one.example.com")
        second_user = self.snippet("u2.caddy", "# agent-box custom domain: two.example.com")
        self.assertEqual(resolve(None, "https://d.test/oidc", [os.path.join(self.tmp, "none"), first_user, second_user], None)[0],
                         "https://one.example.com/oidc")

    def test_the_first_token_pins_the_issuer(self):
        pin = os.path.join(self.tmp, "issuer")
        lib = self.lib
        key = lib["load_oidc_key"](os.path.join(self.tmp, "k.pem"))
        issuer = lib["OidcIssuer"]("https://one.example.com/oidc", key, None, pin)
        self.assertIsNone(lib["read_pin"](pin))
        issuer.mint("agent", "p", "aud")
        self.assertEqual(lib["read_pin"](pin), "https://one.example.com/oidc")
        # A later custom domain is not adopted, and the reason is reported.
        chosen, note = lib["resolve_issuer"](None, "https://d.test/oidc",
                                             [self.snippet("c.caddy", "# agent-box custom domain: two.example.com")], pin)
        self.assertEqual(chosen, "https://one.example.com/oidc")
        self.assertIn("pinned", note)
        # An issuer object for another URL refuses to mint under the pin.
        other = lib["OidcIssuer"]("https://two.example.com/oidc", key, None, pin)
        with self.assertRaises(lib["SecretError"]):
            other.mint("agent", "p", "aud")

    def test_before_the_first_token_the_custom_domain_is_followed(self):
        pin = os.path.join(self.tmp, "issuer")
        chosen, note = self.lib["resolve_issuer"](None, "https://d.test/oidc",
                                                  [self.snippet("c.caddy", "# agent-box custom domain: now.example.com")], pin)
        self.assertEqual((chosen, note), ("https://now.example.com/oidc", None))

    def test_the_broker_publishes_the_custom_domain_issuer(self):
        domain = self.snippet("d.caddy", "# agent-box custom domain: box.example.org")
        public = os.path.join(self.tmp, "public")
        broker = Broker(self.tmp, extra_env={
            "AGENT_BOX_OIDC_DEFAULT_ISSUER": "https://default.test/oidc",
            "AGENT_BOX_OIDC_CUSTOM_DOMAIN_FILES": domain,
            "AGENT_BOX_OIDC_PUBLIC_DIR": public,
            "AGENT_BOX_OIDC_PIN_PATH": os.path.join(self.tmp, "pin"),
            "AGENT_BOX_OIDC_PRESENCE": "off"})
        self.addCleanup(broker.stop)
        doc = json.loads(Path(public, "openid-configuration.json").read_text())
        self.assertEqual(doc["issuer"], "https://box.example.org/oidc")


class OidcHardening(unittest.TestCase):
    """Review findings (PR 1272): files an agent user controls, root-owned job dirs, gcloud env."""

    @classmethod
    def setUpClass(cls):
        check_crypto_available()
        cls.lib = dict(ns)
        exec(compile(OIDC, "oidc.py", "exec"), cls.lib)

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_a_fifo_never_blocks_the_broker(self):
        fifo = os.path.join(self.tmp, "passkeys.json")
        os.mkfifo(fifo)
        with self.assertRaises(ns["SecretError"]):
            self.lib["load_web_passkeys"](fifo)
        snippet = os.path.join(self.tmp, "agent-box-domain.caddy")
        os.mkfifo(snippet)
        self.assertIsNone(self.lib["custom_domain_issuer"]([snippet]))

    def test_a_huge_file_is_refused(self):
        big = os.path.join(self.tmp, "big.json")
        Path(big).write_text("x" * (self.lib["OIDC_MAX_FILE"] + 10))
        with self.assertRaises(ns["SecretError"]):
            self.lib["read_small_file"](big)

    def test_malformed_base64_is_a_secret_error_not_a_crash(self):
        with self.assertRaises(ns["SecretError"]):
            self.lib["_unb64u"]("A")

    def test_job_dir_is_not_writable_by_the_job(self):
        path = self.lib["make_oidc_job_dir"](os.path.join(self.tmp, "run"))
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o711)

    def test_gcloud_uses_the_same_credential_file(self):
        self.assertIn("CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE", ns["OIDC_RESERVED_ENV"])


class OidcDisabled(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        check_crypto_available()

    def test_oidc_request_is_refused_when_no_issuer_is_configured(self):
        tmp = tempfile.mkdtemp()
        broker = Broker(tmp)
        self.addCleanup(broker.stop)
        resp = broker.ask({"op": "exec", "argv": ["true"], "oidc": {"target": "aws:x"}})
        self.assertEqual(resp, {"ok": False, "error": "oidc is not enabled on this box"})
        self.assertFalse(os.path.exists(os.path.join(tmp, ".oidc-key.pem")))

    def test_a_non_https_issuer_stops_the_broker(self):
        with self.assertRaises(RuntimeError):
            Broker(tempfile.mkdtemp(), extra_env={"AGENT_BOX_OIDC_ISSUER": "http://box.example.test/oidc"})


if __name__ == "__main__":
    unittest.main()
