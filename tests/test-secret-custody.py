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
import io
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
LIB = PROTOCOL + "\n" + JOBS
BROKER = LIB + "\n" + (SRC / "secret-broker.py").read_text()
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
    def __init__(self, tmp, uid=None, user="agent", direct_launcher=True):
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
                         [{"name": "TOKEN", "version": 1, "configured": True,
                       "kind": "value", "origins": [], "fillOnly": False}])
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

    def test_refused_save_cookies_does_not_create_a_namespace(self):
        jobs = []
        for _ in range(ns["SECRET_MAX_JOBS_PER_USER"]):
            resp = self.broker.ask({"op": "exec", "argv": ["sleep", "5"], "secretNames": [],
                                    "cwd": self.tmp, "profile": "busy"})
            self.assertTrue(resp["ok"], resp)
            jobs.append(resp["jobId"])
        resp = self.broker.ask({"op": "save-cookies", "name": "S", "cdpPort": 9,
                                "origins": ["https://a.example"], "profile": "fresh"})
        # Jobs are capped per user, not per profile.
        self.assertFalse(resp["ok"], resp)
        self.assertFalse(os.path.exists(os.path.join(self.broker.root, "fresh")),
                         "a refused save-cookies created a namespace")
        for job_id in jobs:
            self.broker.ask({"op": "cancel", "jobId": job_id, "profile": "busy"})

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

    def test_capture_bytes_never_reach_stdout_even_when_written_late(self):
        """The worker exits 0 but a descendant keeps stdout open past the
        drain's join and writes cookie bytes after the capture is finished.
        Those bytes must never be stored, never appear in status, and not be
        retained on the job (CodeRabbit on PR 1076)."""
        late = "late-c00kie-bytes-" + CANARY

        class Launcher:
            def start(self, job, *args):
                job.handle = subprocess.Popen(
                    ["/bin/sh", "-c", "(sleep 7; printf '%s' \"$1\") 2>/dev/null & exit 0",
                     "sh", late],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, start_new_session=True)

            def poll(self, job):
                return job.handle.poll()

            def kill(self, job):
                pass

        stored = []
        manager = ns["JobManager"](Launcher(), 4096, 2)
        builtin = {"secretNames": [], "browser": {"mode": "save-cookies"},
                   "capture": lambda raw: stored.append(raw) or "saved\n"}
        job_id = manager.start("p", {"op": "save-cookies"}, lambda name: None, builtin)
        deadline = time.time() + 15
        while manager.status("p", job_id)["state"] in ("pending", "running"):
            self.assertLess(time.time(), deadline)
            time.sleep(0.1)
        status = manager.status("p", job_id)
        self.assertEqual(status["state"], "error", status)
        self.assertIn("not read to the end", status["stderr"])
        # Outlast the descendant's write and EOF.
        time.sleep(3)
        status = manager.status("p", job_id)
        self.assertNotIn(late, json.dumps(status))
        self.assertEqual(status["stdout"], "")
        self.assertEqual(stored, [])
        job = manager._jobs[job_id]
        self.assertEqual(job.capture_out, b"")
        self.assertEqual(job.stdout, b"")

    def test_capture_is_discarded_when_reading_it_fails(self):
        """A read error ends the stdout pump without EOF; the prefix it
        had read must not reach the sink (CodeRabbit on PR 1076)."""
        prefix = b'{"cookies": [{"name": "sid", "value": "' + CANARY.encode()

        class FailingStream:
            def __init__(self):
                self.chunks = [prefix]

            def read(self, size):
                if self.chunks:
                    return self.chunks.pop(0)
                raise OSError(5, "injected read failure")

            def close(self):
                pass

        class Handle:
            stdout = FailingStream()
            stderr = io.BytesIO(b"")

            def poll(self):
                return 0

        class Launcher:
            def start(self, job, *args):
                job.handle = Handle()

            def poll(self, job):
                return 0

            def kill(self, job):
                pass

        stored = []
        manager = ns["JobManager"](Launcher(), 4096, 2)
        builtin = {"secretNames": [], "browser": {"mode": "save-cookies"},
                   "capture": lambda raw: stored.append(raw) or "saved\n"}
        job_id = manager.start("p", {"op": "save-cookies"}, lambda name: None, builtin)
        deadline = time.time() + 10
        while manager.status("p", job_id)["state"] in ("pending", "running"):
            self.assertLess(time.time(), deadline)
            time.sleep(0.05)
        status = manager.status("p", job_id)
        self.assertEqual(status["state"], "error", status)
        self.assertIn("not read to the end", status["stderr"])
        self.assertNotIn(CANARY, json.dumps(status))
        self.assertEqual(stored, [])
        self.assertEqual(manager._jobs[job_id].capture_out, b"")

    def test_origin_metadata_never_makes_a_profile_unlistable(self):
        """Each record may carry 8 origins of up to 256 bytes, so enough of
        them would overflow one list reply; the write that would do that is
        refused instead (CodeRabbit on PR 1076)."""
        store = ns["Store"](os.path.join(self.tmp, "store"), "p", "agent", os.getuid(),
                            b"\x00" * 32)
        self.addCleanup(store.close)
        host = ".".join(["a" * 60] * 3)
        origins = [f"https://{host}{i}.example:{4430 + i}" for i in range(ns["SECRET_MAX_ORIGINS"])]
        for origin in origins:
            self.assertEqual(ns["normalize_origin"](origin), origin)
        meta = {"kind": "password", "origins": origins, "fillOnly": True}
        refused = None
        for index in range(ns["SECRET_MAX_NAMES"]):
            try:
                store.set(f"N{index}", "v", meta)
            except ns["SecretError"] as exc:
                refused = (index, str(exc))
                break
        self.assertIsNotNone(refused, "every write passed; the budget never bit")
        self.assertIn("origin", refused[1])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "store", "p", f"N{refused[0]}.rec")))
        listed = store.list()
        self.assertEqual(len(listed), refused[0])
        # The reply the broker sends for it fits in one frame.
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        ns["send_frame"](left, {"ok": True, "secrets": listed})
        # Rotating an existing record is measured against itself, not added
        # on top of it.
        store.set("N0", "w", meta)

    def test_snapshot_takes_meta_and_value_from_one_read(self):
        store = ns["Store"](os.path.join(self.tmp, "store"), "p", "agent", os.getuid(),
                            b"\x00" * 32)
        self.addCleanup(store.close)
        store.set("PW", CANARY, {"kind": "password", "origins": ["https://a.example"],
                                 "fillOnly": True})
        reads = []
        real_read = store._read
        store._read = lambda name: reads.append(name) or real_read(name)
        meta, value = store.snapshot("PW")
        self.assertEqual(reads, ["PW.rec"])
        self.assertEqual(value, CANARY)
        self.assertTrue(meta["fillOnly"])
        self.assertIsNone(store.snapshot("MISSING"))


TOTP_RFC_SEED = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # "12345678901234567890"


class WebsiteSecrets(unittest.TestCase):
    """Metadata, generated passwords, TOTP and fill-only (no browser)."""

    @classmethod
    def setUpClass(cls):
        check_crypto_available()

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.broker = Broker(self.tmp)
        self.addCleanup(self.broker.stop)

    def run_exec(self, names, script):
        resp = self.broker.ask({"op": "exec", "argv": ["sh", "-c", script],
                                "secretNames": names, "cwd": self.tmp})
        self.assertTrue(resp["ok"], resp)
        return self.broker.wait_job(resp["jobId"])

    def test_totp_matches_rfc6238_vectors(self):
        uri = f"otpauth://totp/x?secret={TOTP_RFC_SEED}&digits=8"
        self.assertEqual(ns["totp_code"](uri, now=59), "94287082")
        self.assertEqual(ns["totp_code"](uri, now=1111111109), "07081804")
        self.assertEqual(ns["totp_code"](TOTP_RFC_SEED.lower(), now=59), "287082")

    def test_normalize_origin(self):
        norm = ns["normalize_origin"]
        self.assertEqual(norm("https://Example.COM/login?x=1"), "https://example.com")
        self.assertEqual(norm("https://example.com:443"), "https://example.com")
        self.assertEqual(norm("https://example.com:8443/"), "https://example.com:8443")
        self.assertEqual(norm("http://127.0.0.1:8080/x"), "http://127.0.0.1:8080")
        for bad in ("http://example.com", "ftp://example.com", "https://user@example.com",
                    "https://exämple.com", "example.com", ""):
            with self.assertRaises(ns["SecretError"], msg=bad):
                norm(bad)

    def test_generate_stores_a_value_nobody_sees(self):
        resp = self.broker.ask({"op": "generate", "name": "PW", "length": 32})
        self.assertTrue(resp["ok"], resp)
        out = os.path.join(self.tmp, "pw")
        status = self.run_exec(["PW"], f'printf %s "$PW" > {out}')
        self.assertEqual(status["state"], "done", status)
        value = Path(out).read_text()
        self.assertEqual(len(value), 32)
        for cls in ("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "0123456789",
                    ns["SECRET_GENERATE_SYMBOLS"]):
            self.assertTrue(any(ch in cls for ch in value), cls)
        self.assertNotIn(value, json.dumps(resp))

    def test_origins_and_fill_only_show_in_list_and_block_exec(self):
        resp = self.broker.ask({"op": "generate", "name": "SITE_PW",
                                "origins": ["https://example.com"], "fillOnly": True})
        self.assertTrue(resp["ok"], resp)
        listed = self.broker.ask({"op": "list"})["secrets"]
        self.assertEqual(listed, [{"name": "SITE_PW", "version": 1, "configured": True,
                                   "kind": "value", "origins": ["https://example.com"],
                                   "fillOnly": True}])
        status = self.run_exec(["SITE_PW"], 'printf %s "$SITE_PW"')
        self.assertEqual(status["state"], "error")
        self.assertIn("fill-only", status["stderr"])
        self.assertEqual(status["stdout"], "")

    def test_meta_refusals(self):
        for req in (
            {"op": "set", "name": "A", "value": "v", "fillOnly": True},
            {"op": "set", "name": "A", "value": "v", "origins": ["https://Example.com/"]},
            {"op": "set", "name": "A", "value": "v", "kind": "bogus"},
            {"op": "set", "name": "A", "value": "not base32!", "kind": "totp"},
            {"op": "set", "name": "A", "value": "[]", "kind": "cookies"},
            {"op": "generate", "name": "A", "length": 4},
            {"op": "fill", "name": "A", "cdpPort": 0, "selector": "#p"},
            {"op": "fill", "name": "A", "cdpPort": 9222},
            {"op": "fill", "name": "A", "cdpPort": 9222, "selector": "#p", "targetId": "../x"},
            {"op": "save-cookies", "name": "A", "cdpPort": 9222},
        ):
            resp = self.broker.ask(req)
            self.assertFalse(resp["ok"], req)

    def test_totp_exec_gets_the_code_never_the_seed(self):
        self.broker.ask({"op": "set", "name": "OTP", "value": TOTP_RFC_SEED, "kind": "totp"})
        out = os.path.join(self.tmp, "otp")
        status = self.run_exec(["OTP"], f'printf %s "$OTP" > {out}')
        self.assertEqual(status["state"], "done", status)
        code = Path(out).read_text()
        self.assertRegex(code, r"^[0-9]{6}$")
        # Allow for a 30-second step boundary between the job and this check.
        now = time.time()
        self.assertIn(code, {ns["totp_code"](TOTP_RFC_SEED, now=t) for t in (now - 30, now)})

    def test_fill_needs_origins_and_the_right_kind(self):
        self.broker.ask({"op": "set", "name": "PLAIN", "value": "v"})
        resp = self.broker.ask({"op": "fill", "name": "PLAIN", "cdpPort": 9, "selector": "#p"})
        self.assertFalse(resp["ok"])
        self.assertIn("no origins", resp["error"])
        resp = self.broker.ask({"op": "load-cookies", "name": "PLAIN", "cdpPort": 9})
        self.assertFalse(resp["ok"])

    def test_cli_generate_with_origin_is_fill_only(self):
        cli = Path(self.tmp) / "cli.py"
        cli.write_text(CLI)

        def run(*args, stdin=None):
            return subprocess.run([PYBIN, "-I", str(cli), "--socket",
                                   self.broker.sock, "--profile", "testprofile", *args],
                                  input=stdin, capture_output=True, text=True)
        made = run("generate", "SITE_PW", "--origin", "https://Example.com/signup")
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertEqual(run("set", "OTP", "--stdin", "--totp", "--origin", "https://example.com",
                             stdin=TOTP_RFC_SEED + "\n").returncode, 0)
        self.assertEqual(run("generate", "DB_PW", "--no-symbols").returncode, 0)
        listed = run("list").stdout
        self.assertIn("SITE_PW\tv1\tconfigured\tfill-only\thttps://example.com", listed)
        self.assertIn("OTP\tv1\tconfigured\ttotp\tfill-only\thttps://example.com", listed)
        self.assertIn("DB_PW\tv1\tconfigured\n", listed)
        refused = run("exec", "--secret", "SITE_PW", "--", "true")
        self.assertEqual(refused.returncode, 0)  # exec only starts a job
        status = self.broker.wait_job(refused.stdout.strip())
        self.assertIn("fill-only", status["stderr"])
        bad = run("generate", "X", "--origin", "http://example.com")
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("https", bad.stderr)

    def test_fill_with_no_browser_fails_cleanly(self):
        self.broker.ask({"op": "set", "name": "PW", "value": CANARY,
                         "origins": ["https://example.com"], "fillOnly": True})
        port = socket.socket()
        port.bind(("127.0.0.1", 0))
        free = port.getsockname()[1]
        port.close()
        resp = self.broker.ask({"op": "fill", "name": "PW", "cdpPort": free, "selector": "#p"})
        self.assertTrue(resp["ok"], resp)
        status = self.broker.wait_job(resp["jobId"])
        self.assertEqual(status["state"], "error")
        self.assertIn("no DevTools endpoint", status["stderr"])
        self.assertNotIn(CANARY, json.dumps(status))


class WorkerCookies(unittest.TestCase):
    """The worker's cookie field handling, without a browser."""

    @classmethod
    def setUpClass(cls):
        cls.wns = {"__name__": "worker_lib"}
        exec(compile(WORKER, "worker.py", "exec"), cls.wns)

    def test_partition_keys_are_kept_or_the_cookie_is_refused(self):
        part = {"topLevelSite": "https://top.example", "hasCrossSiteAncestor": False}
        key = self.wns["_partition_key"]
        self.assertEqual(key({"name": "a"}), (True, None))
        self.assertEqual(key({"name": "a", "partitionKey": part}), (True, part))
        self.assertEqual(key({"name": "a", "partitionKeyOpaque": True})[0], False)
        self.assertEqual(key({"name": "a", "partitionKey": "https://top.example"})[0], False)

    def test_save_and_load_carry_the_partition_key(self):
        part = {"topLevelSite": "https://top.example", "hasCrossSiteAncestor": True}
        browser = [
            {"name": "p", "value": "1", "domain": "a.example", "path": "/", "partitionKey": part},
            {"name": "u", "value": "2", "domain": "a.example", "path": "/app"},
            {"name": "o", "value": "3", "domain": "a.example", "path": "/",
             "partitionKeyOpaque": True},
            {"name": "x", "value": "4", "domain": "other.example", "path": "/"},
        ]
        sent = []

        class FakeCdp:
            def call(self, method, **params):
                if method == "Storage.getCookies":
                    return {"cookies": browser}
                if method == "Network.setCookies":
                    sent.extend(params["cookies"])
                    return {}
                raise AssertionError(method)

        spec = {"origins": ["https://a.example"]}
        saved = self.wns["_browser_save_cookies"](FakeCdp(), spec)
        names = {c["name"]: c for c in saved["cookies"]}
        self.assertEqual(set(names), {"p", "u"})
        self.assertEqual(names["p"]["partitionKey"], part)
        self.assertEqual(names["u"]["path"], "/app")
        self.wns["_browser_load_cookies"](FakeCdp(), spec, json.dumps(saved))
        loaded = {c["name"]: c for c in sent}
        self.assertEqual(loaded["p"]["partitionKey"], part)
        self.assertNotIn("partitionKey", loaded["u"])


def find_chromium():
    for candidate in (os.environ.get("AGENT_BOX_TEST_CHROMIUM"),
                      os.path.expanduser("~/browser/chromium/bin/chromium"),
                      "/opt/pw-browsers/chromium",
                      shutil.which("chromium"), shutil.which("chromium-browser")):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


class BrowserJobs(unittest.TestCase):
    """fill / save-cookies / load-cookies against a real headless Chromium
    and a real local page. Skipped when no Chromium is found (set
    AGENT_BOX_TEST_CHROMIUM)."""

    @classmethod
    def setUpClass(cls):
        check_crypto_available()
        cls.chromium = find_chromium()
        if not cls.chromium:
            raise unittest.SkipTest("no chromium (set AGENT_BOX_TEST_CHROMIUM)")
        cls.tmp = tempfile.mkdtemp()
        page = os.path.join(cls.tmp, "site")
        os.mkdir(page)
        Path(page, "login.html").write_text(
            "<form><input id=user><input id=pw type=password><div id=d>x</div></form>")
        cls.http = subprocess.Popen(
            [sys.executable, "-I", "-c", (
                "import http.server, sys\n"
                "class H(http.server.SimpleHTTPRequestHandler):\n"
                "    def end_headers(self):\n"
                "        self.send_header('Set-Cookie', 'sid=s3ss10n-c00kie; Path=/; Max-Age=3600')\n"
                "        self.send_header('Set-Cookie', 'appsid=app-s3ss10n; Path=/app; Max-Age=3600')\n"
                "        super().end_headers()\n"
                "    def log_message(self, *a): pass\n"
                "s = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H)\n"
                "print(s.server_address[1], flush=True)\n"
                "s.serve_forever()\n")],
            cwd=page, stdout=subprocess.PIPE)
        cls.http_port = int(cls.http.stdout.readline())
        cls.origin = f"http://127.0.0.1:{cls.http_port}"
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        cls.cdp_port = sock.getsockname()[1]
        sock.close()
        cls.browser = subprocess.Popen(
            [cls.chromium, "--headless=new", "--no-sandbox", "--disable-gpu",
             f"--remote-debugging-port={cls.cdp_port}",
             f"--user-data-dir={os.path.join(cls.tmp, 'profile')}",
             f"{cls.origin}/login.html"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.wns = {"__name__": "worker_lib"}
        exec(compile(WORKER, "worker.py", "exec"), cls.wns)
        deadline = time.time() + 30
        while True:
            try:
                pages = [t for t in cls.wns["_http_json"](cls.cdp_port, "/json/list")
                         if t.get("type") == "page" and t.get("url", "").startswith(cls.origin)]
                if pages:
                    cls.target = pages[0]["id"]
                    break
            except Exception:  # noqa: BLE001 - not up yet
                pass
            if time.time() > deadline:
                raise RuntimeError("chromium did not come up")
            time.sleep(0.2)

    @classmethod
    def tearDownClass(cls):
        for proc in (cls.browser, cls.http):
            proc.kill()
            proc.wait()
        cls.http.stdout.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.btmp = tempfile.mkdtemp()
        self.broker = Broker(self.btmp)
        self.addCleanup(self.broker.stop)

    def cdp(self):
        conn = self.wns["Cdp"](self.cdp_port, self.target)
        self.addCleanup(conn.close)
        return conn

    def page_eval(self, expression):
        return self.cdp().call("Runtime.evaluate", expression=expression,
                               returnByValue=True)["result"].get("value")

    def run_job(self, req):
        req = dict(req, cdpPort=self.cdp_port, targetId=self.target)
        resp = self.broker.ask(req)
        self.assertTrue(resp["ok"], resp)
        return self.broker.wait_job(resp["jobId"], timeout=20)

    def test_fill_types_the_value_on_a_matching_origin(self):
        self.page_eval("document.getElementById('pw').value = 'old'")
        self.broker.ask({"op": "set", "name": "PW", "value": CANARY,
                         "origins": [self.origin], "fillOnly": True})
        status = self.run_job({"op": "fill", "name": "PW", "selector": "#pw"})
        self.assertEqual(status["state"], "done", status)
        self.assertNotIn(CANARY, json.dumps(status))
        # select() first, so the old text is replaced rather than appended to.
        self.assertEqual(self.page_eval("document.getElementById('pw').value"), CANARY)

    def test_fill_refuses_another_origin_and_types_nothing(self):
        self.page_eval("document.getElementById('user').value = ''")
        self.broker.ask({"op": "set", "name": "PW", "value": CANARY,
                         "origins": ["https://example.com"], "fillOnly": True})
        status = self.run_job({"op": "fill", "name": "PW", "selector": "#user"})
        self.assertEqual(status["state"], "error")
        self.assertEqual(status["exitCode"], 3)
        self.assertIn("refused", status["stderr"])
        self.assertIn(self.origin, status["stderr"])
        self.assertEqual(self.page_eval("document.getElementById('user').value"), "")

    def test_fill_writes_the_checked_node_even_if_page_script_moves_focus(self):
        """Page script that steals focus right after #pw takes it must not
        redirect the value into another field (CodeRabbit on PR 1076)."""
        self.page_eval(
            "(() => { const pw = document.getElementById('pw'), u = document.getElementById('user');"
            " pw.value = ''; u.value = '';"
            " pw.addEventListener('focus', () => setTimeout(() => u.focus(), 0), {once: true});"
            " u.focus(); })()")
        self.broker.ask({"op": "set", "name": "PW", "value": CANARY,
                         "origins": [self.origin], "fillOnly": True})
        status = self.run_job({"op": "fill", "name": "PW", "selector": "#pw"})
        self.assertEqual(status["state"], "done", status)
        self.assertEqual(self.page_eval("document.getElementById('pw').value"), CANARY)
        self.assertEqual(self.page_eval("document.getElementById('user').value"), "")

    def test_fill_rechecks_the_node_after_synchronous_focus_handlers(self):
        """focus() runs page focus handlers synchronously; one that makes the
        field read-only must stop the write (CodeRabbit on PR 1076)."""
        self.page_eval(
            "(() => { const pw = document.getElementById('pw');"
            " pw.readOnly = false; pw.value = '';"
            " pw.addEventListener('focus', () => { pw.readOnly = true; }, {once: true});"
            " document.getElementById('user').focus(); })()")
        self.addCleanup(self.page_eval, "document.getElementById('pw').readOnly = false")
        self.broker.ask({"op": "set", "name": "PW", "value": CANARY,
                         "origins": [self.origin], "fillOnly": True})
        status = self.run_job({"op": "fill", "name": "PW", "selector": "#pw"})
        self.assertEqual(status["state"], "error", status)
        self.assertIn("not editable", status["stderr"])
        self.assertNotIn(CANARY, json.dumps(status))
        self.assertEqual(self.page_eval("document.getElementById('pw').value"), "")

    def test_fill_refuses_a_non_input(self):
        self.broker.ask({"op": "set", "name": "PW", "value": CANARY,
                         "origins": [self.origin], "fillOnly": True})
        status = self.run_job({"op": "fill", "name": "PW", "selector": "#d"})
        self.assertEqual(status["state"], "error")
        self.assertIn("not an input", status["stderr"])

    def test_fill_totp_types_the_current_code(self):
        self.broker.ask({"op": "set", "name": "OTP", "value": TOTP_RFC_SEED, "kind": "totp",
                         "origins": [self.origin], "fillOnly": True})
        status = self.run_job({"op": "fill", "name": "OTP", "selector": "#user"})
        self.assertEqual(status["state"], "done", status)
        typed = self.page_eval("document.getElementById('user').value")
        now = time.time()
        self.assertIn(typed, {ns["totp_code"](TOTP_RFC_SEED, now=t) for t in (now - 30, now)})

    def all_cookies(self):
        return {c["name"]: c for c in self.cdp().call("Storage.getCookies")["cookies"]}

    def test_cookies_round_trip_and_never_reach_the_caller(self):
        self.cdp().call("Network.clearBrowserCookies")
        self.page_eval("location.reload()")
        time.sleep(1)
        # Another site's cookie in the same browser must stay out.
        self.cdp().call("Network.setCookie", name="other", value="not-ours",
                        domain="unrelated.example", path="/")
        status = self.run_job({"op": "save-cookies", "name": "SESSION",
                               "origins": [self.origin], "fillOnly": True})
        self.assertEqual(status["state"], "done", status)
        self.assertNotIn("s3ss10n", json.dumps(status))
        # sid (Path=/) AND appsid (Path=/app), which a query for origin + "/"
        # would miss; not the unrelated site's.
        self.assertIn("saved 2 cookies", status["stdout"])
        listed = self.broker.ask({"op": "list"})["secrets"]
        self.assertEqual(listed[0]["kind"], "cookies")
        self.assertTrue(listed[0]["fillOnly"])

        self.cdp().call("Network.clearBrowserCookies")
        self.assertNotIn("s3ss10n", self.page_eval("document.cookie"))
        status = self.run_job({"op": "load-cookies", "name": "SESSION"})
        self.assertEqual(status["state"], "done", status)
        self.assertIn("s3ss10n-c00kie", self.page_eval("document.cookie"))
        restored = self.all_cookies()
        self.assertEqual(restored["appsid"]["path"], "/app")
        self.assertNotIn("other", restored)

        # exec refuses a fill-only session...
        resp = self.broker.ask({"op": "exec", "argv": ["true"], "secretNames": ["SESSION"]})
        self.assertEqual(self.broker.wait_job(resp["jobId"])["state"], "error")


if __name__ == "__main__":
    unittest.main()
