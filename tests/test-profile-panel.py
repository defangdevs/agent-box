#!/usr/bin/env python3
"""The settings page's agent-profile panel (issue #321, step 5).

#321 asked for an *Agent profile* concept and said what it is for: "we
need to pick an Agent profile to start a session". #337 shipped the
storage, the CLI and `agent-box-session add --profile`; this is the half a
user with no shell can reach, which on this box is most of them.

What these tests pin is the part that is easy to get quietly wrong:

* a profile is where a token ends up, so the panel lists environment KEY
  NAMES and never a value — the rule `agent-box-profile show` and
  `env ls` already keep, and the one whose failure is silent;
* the profile NAME is recorded on the session, not just the arguments it
  resolved to. The spawn wrapper re-reads that name at every start to
  apply the profile's environment, so a session created here with the
  name dropped would start with the right flags and none of the env, and
  nothing would say so;
* a blank field CLEARS its key rather than keeping the old value. An
  empty MODEL left in the file resolves to `--model ''`, which starts
  nothing;
* the name is a path component (one file per profile), so it is matched
  against PROFILE_NAME_RE before it reaches the filesystem.

The subject is tests/golden/web/payloads/.../agent-box-settings, not
modules/src/settings-daemon.py, for the reason test-webhook-panel-state.py
gives: the daemon ships with the env-store library prepended, so the
source file alone does not import. The golden payload is that assembled
article, and the golden-snapshot check fails if it stops matching.
"""
import http.server
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request

REPO = pathlib.Path(__file__).resolve().parent.parent
DAEMON = (REPO / "tests" / "golden" / "web" / "payloads"
          / "agent-box-settings" / "bin" / "agent-box-settings")

# A stand-in for `agent-box-profile launch`. The real resolver is a shell
# script that needs jq and the env-store CLI on its PATH; what the daemon
# depends on is its CONTRACT — {harness, args, envKeys, warnings} on
# stdout — and that is what this pins. The daemon must not grow its own
# copy of the key-to-flag mapping, so a test that let it pass without
# calling anything would be testing the wrong thing.
#
# The profiles directory is baked in at write time rather than read from
# the environment, because the daemon passes NONE: it runs this the way
# systemd runs the real one, on the unit's own environment. Reaching for
# an env var here made every route test fail with "could not resolve",
# which is exactly the answer a resolver that cannot find its files gives.
# The shebang is this interpreter's own path, not /usr/bin/env: the nix
# sandbox this runs in as a flake check has no /usr/bin, so an env shebang
# makes every exec fail — and the daemon reports that as "could not resolve
# profile", which reads like a bug in the code under test.
FAKE_LAUNCH = """#!%(python)s
import json, os, sys
name = sys.argv[2]
override = sys.argv[3] if len(sys.argv) > 3 else ""
path = os.path.join(%(profiles)r, name + ".env")
if not os.path.exists(path):
    sys.stderr.write("no such profile\\n")
    sys.exit(2)
store = {}
for line in open(path):
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        key, value = line.split("=", 1)
        store[key] = value.strip('"')
harness = override or store.get("HARNESS")
if not harness:
    # No box default left (issue #493): a profile names its harness or it
    # is not startable, and the real resolver says so here too.
    sys.stderr.write("no HARNESS set\\n")
    sys.exit(2)
args = []
if store.get("MODEL"):
    args += ["--model", store["MODEL"]]
warnings = []
if store.get("SYSTEM_PROMPT") and harness == "codex":
    warnings.append("codex takes no appended system prompt.")
print(json.dumps({"harness": harness, "args": args,
                  "envKeys": [], "warnings": warnings}))
"""


# A stand-in for `agent-box-secret`. The real CLI needs `cryptography` and a
# root broker; what the settings daemon depends on is its CONTRACT - `--json`
# answers, a value on stdin, a refusal as a non-zero exit with one line on
# stderr. State lives in a JSON file next to the stub, and every argv is
# logged so a test can prove a value never travelled through one.
FAKE_SECRET = """#!%(python)s
import json, os, sys
state_path = %(state)r
args = sys.argv[1:]
with open(%(log)r, "a") as log:
    log.write(json.dumps(args) + "\\n")
profile = args[args.index("--profile") + 1]
verb = args[args.index("--json") + 1]
state = json.load(open(state_path)) if os.path.exists(state_path) else {}
bucket = state.setdefault(profile, {})
if verb == "list":
    print(json.dumps({"ok": True, "secrets": [
        {"name": n, "version": 1, "configured": v is not None}
        for n, v in sorted(bucket.items())]}))
elif verb == "set":
    bucket[args[args.index("set") + 1]] = sys.stdin.read()
    json.dump(state, open(state_path, "w"))
    print(json.dumps({"ok": True, "version": 1}))
elif verb == "remove":
    bucket[args[args.index("remove") + 1]] = None
    json.dump(state, open(state_path, "w"))
    print(json.dumps({"ok": True, "version": 2}))
else:
    sys.stderr.write("agent-box-secret: unsupported\\n")
    sys.exit(1)
"""


# What a harness's `--help` looks like to the model-hint probe (issue
# #493). Shaped on the real ones: claude publishes its aliases in the
# `--model` option's own description and quotes values in two OTHER
# options as well, which is the case that decides whether the parser reads
# a block or the whole page.
CLAUDE_HELP = """Usage: claude [options]

Options:
  --fallback-model <model>              Enable automatic fallback to specified
                                        model(s), e.g. 'nope-not-a-model'.
  --model <model>                       Model for the current session. Provide
                                        an alias for the latest model (e.g.
                                        'fable', 'opus', or 'sonnet') or a
                                        model's full name (e.g.
                                        'claude-fable-5').
  -n, --name <name>                     Set a display name for this session
  -s, --sandbox <MODE>                  One of 'read-only', 'full'.
"""

# codex names no model anywhere: its `--model` carries a bare description,
# and its shell completion file-completes the value.
CODEX_HELP = """Options:
  -m, --model <MODEL>
          Model the agent should use

      --oss
          Use open-source provider
"""


def daemon_with(**env):
    """Import the settings daemon under exactly this environment.

    Its paths and its harness list are read at import, which is the whole
    point: what the unit hands the daemon is what the panel works with.
    """
    saved = dict(os.environ)
    os.environ.clear()
    os.environ["PATH"] = saved.get("PATH", "/usr/bin:/bin")
    os.environ["AGENT_BOX_SETTINGS_USER"] = "agent"
    os.environ.update(env)
    try:
        loader = importlib.machinery.SourceFileLoader(
            "agent_box_settings_under_test", str(DAEMON))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        return module
    finally:
        os.environ.clear()
        os.environ.update(saved)


class ProfileFixture(unittest.TestCase):
    """A throwaway ~/.config/agent-box with profiles in it, plus the fake
    resolver. Shared by both suites; it defines no tests of its own, so
    the rendering cases do not run a second time under the route ones."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conf = os.path.join(self.tmp.name, "agent-box")
        self.profiles = os.path.join(self.conf, "profiles")
        os.makedirs(self.profiles)
        self.env_file = os.path.join(self.conf, "env")
        open(self.env_file, "w").close()
        self.sessions_file = os.path.join(self.conf, "sessions.json")
        self.write_sessions({})
        self.launch = os.path.join(self.tmp.name, "fake-launch")
        with open(self.launch, "w") as handle:
            handle.write(FAKE_LAUNCH % {"profiles": self.profiles,
                                        "python": sys.executable})
        os.chmod(self.launch, 0o755)

    def write_sessions(self, sessions):
        with open(self.sessions_file, "w") as handle:
            json.dump({"sessions": sessions}, handle)

    def read_sessions(self):
        with open(self.sessions_file) as handle:
            return json.load(handle)["sessions"]

    def harness_stub(self, name, help_text):
        """A stand-in harness CLI that answers `--help` and nothing else.

        /bin/sh rather than an env shebang, for the reason FAKE_LAUNCH
        gives above: the nix sandbox this runs in as a flake check has no
        /usr/bin, and the failure would surface as "this harness suggests
        nothing" - which is also what a correct empty answer looks like.
        """
        path = os.path.join(self.tmp.name, name + "-stub")
        with open(path, "w") as handle:
            handle.write("#!/bin/sh\ncat <<'AGENTBOXHELP'\n"
                         + help_text + "AGENTBOXHELP\n")
        os.chmod(path, 0o755)
        return path

    def in_fixture(self, call, *args):
        """Run a render with HOME still pointing at the fixture.

        daemon_with() restores the process environment once the import is
        done, and connect_flows() expands "~" at CALL time - it looks for a
        CLI the box installed into the user profile when the pinned path
        has none (issue #416). So without this, a test that pins no binary
        for some harness silently probes the REAL one on the machine
        running the suite, and passes or fails on what that machine has
        installed.
        """
        saved = os.environ.get("HOME")
        os.environ["HOME"] = self.tmp.name
        try:
            return call(*args)
        finally:
            if saved is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = saved

    def write_profile(self, name, text):
        with open(os.path.join(self.profiles, name + ".env"), "w") as handle:
            handle.write(text)

    def daemon(self, **extra):
        env = {
            "AGENT_BOX_SETTINGS_ENV_FILE": self.env_file,
            "AGENT_BOX_SESSIONS_FILE": self.sessions_file,
            "AGENT_BOX_AGENTS": "claude,codex,shell",
            "AGENT_BOX_DEFAULT_AGENT": "claude",
            "AGENT_BOX_PROFILE_BIN": self.launch,
            "HOME": self.tmp.name,
        }
        env.update(extra)
        return daemon_with(**env)


class LoginProfile(ProfileFixture):
    def daemon(self, **extra):
        module = super().daemon(**extra)
        module.capacity_live = lambda: set()
        module.capacity_limit = lambda: 100
        return module

    def test_login_creates_a_launchable_profile_and_remote_session(self):
        module = self.daemon()
        module.ensure_harness_session("claude", True)
        session = self.read_sessions()["claude"]
        self.assertEqual(session["profile"], "claude")
        self.assertTrue(session["remoteControl"])
        self.assertEqual(session["extraArgs"], [])
        self.assertEqual(module.profile_launch("claude")["harness"], "claude")
        self.assertEqual(
            module.default_profile(module.read_profiles()), "claude")
        self.assertIn(
            'value="claude"',
            module.render_profile_options(module.read_profiles()))

    def test_agy_is_offered_and_resolves_to_its_own_harness(self):
        """A third harness shows in the assistant picker and the profile
        harness list."""
        module = self.daemon(AGENT_BOX_AGENTS="claude,codex,agy,shell")
        self.write_profile("gem", "HARNESS=agy\nMODEL=gemini-3.1-pro\n")
        self.assertIn('value="agy"', module.render_harness_options())
        self.assertIn("agy", module.PROFILE_AGENTS)
        self.assertIn('value="gem"',
                      module.render_profile_options(module.read_profiles()))

    def test_login_preserves_custom_settings_and_resolves_them(self):
        self.write_profile("claude", "HARNESS=claude\nMODEL=sonnet\nTOKEN=private\n")
        module = self.daemon()
        module.ensure_harness_session("claude", True)
        self.assertEqual(self.read_sessions()["claude"]["extraArgs"], ["--model", "sonnet"])
        self.assertEqual(module.as_dict(module.load(module.profile_path("claude")))["TOKEN"], "private")

    def test_existing_session_still_gets_a_profile_without_a_duplicate(self):
        self.write_sessions({"existing": {"agent": "claude", "profile": None}})
        module = self.daemon()
        module.ensure_harness_session("claude", True)
        module.ensure_harness_session("claude", True)
        self.assertEqual(list(self.read_sessions()), ["existing"])
        self.assertEqual(list(module.read_profiles()), ["claude"])
        self.assertEqual(module.default_profile(module.read_profiles()), "claude")

    def test_another_harness_profile_is_not_overwritten(self):
        self.write_profile("claude", "HARNESS=codex\n")
        module = self.daemon()
        module.ensure_harness_session("claude", True)
        self.assertEqual(self.read_sessions()["claude"]["profile"], "claude-2")
        self.assertEqual(module.profile_launch("claude")["harness"], "codex")
        self.assertEqual(module.default_profile(module.read_profiles()), "claude-2")

    def test_profile_storage_failure_still_starts_the_worker(self):
        module = self.daemon()
        module.PROFILES_DIR = self.env_file
        module.ensure_harness_session("claude", True)
        self.assertIsNone(self.read_sessions()["claude"]["profile"])

    def test_codex_login_creates_and_uses_a_default_profile(self):
        module = self.daemon()
        module.ensure_harness_session("codex", False)
        self.assertEqual(self.read_sessions()["codex"]["profile"], "codex")
        self.assertFalse(self.read_sessions()["codex"]["remoteControl"])
        self.assertEqual(module.profile_launch("codex")["harness"], "codex")
        self.assertEqual(
            module.default_profile(module.read_profiles()), "codex")

    def test_remote_control_codex_keeps_the_worker_profile_as_the_default(self):
        module = self.daemon()
        module.ensure_harness_session("codex", True)
        self.assertIsNone(self.read_sessions()["codex"]["profile"])
        self.assertEqual(module.profile_launch("codex")["harness"], "codex")
        self.assertEqual(
            module.default_profile(module.read_profiles()), "codex")

    def test_remote_control_claude_server_keeps_the_worker_profile_as_default(self):
        module = self.daemon()
        module.ensure_harness_session(
            "claude", True, remote_control_server=True)
        session = self.read_sessions()["claude"]
        self.assertIsNone(session["profile"])
        self.assertTrue(session["remoteControl"])
        self.assertTrue(session["remoteControlDaemon"])
        self.assertTrue(session["remoteControlServer"])
        self.assertEqual(module.profile_launch("claude")["harness"], "claude")
        self.assertEqual(
            module.default_profile(module.read_profiles()), "claude")

    def test_claude_server_default_is_runtime_opt_in(self):
        module = self.daemon()
        self.assertEqual(module.claude_session_default(), "tui")
        module.set_key("AGENT_BOX_CLAUDE_SESSION_DEFAULT", "remote-control")
        self.assertEqual(module.claude_session_default(), "daemon")
        module.set_key("AGENT_BOX_CLAUDE_SESSION_DEFAULT", "daemon")
        self.assertEqual(module.claude_session_default(), "daemon")
        module.connect_signed_in({"id": "claude"})
        session = self.read_sessions()["claude"]
        self.assertTrue(session["remoteControl"])
        self.assertTrue(session["remoteControlDaemon"])
        self.assertTrue(session["remoteControlServer"])
        self.assertIsNone(session["profile"])

    def test_later_harness_login_never_replaces_the_default(self):
        module = self.daemon()
        module.ensure_harness_session("claude", True)
        module.ensure_harness_session("codex", False)
        self.assertEqual(sorted(module.read_profiles()), ["claude", "codex"])
        self.assertEqual(module.default_profile(module.read_profiles()), "claude")

    def test_login_replaces_a_dangling_default_pointer(self):
        module = self.daemon()
        module.set_default_profile("gone")
        module.ensure_harness_session("codex", False)
        self.assertEqual(module.default_profile(module.read_profiles()), "codex")

    def test_login_preserves_an_existing_custom_default(self):
        self.write_profile("triage", "HARNESS=claude\n")
        module = self.daemon()
        module.set_default_profile("triage")
        module.ensure_harness_session("codex", False)
        self.assertEqual(module.default_profile(module.read_profiles()), "triage")

    def test_login_waits_for_and_preserves_a_concurrent_user_choice(self):
        self.write_profile("triage", "HARNESS=claude\n")
        module = self.daemon()
        done = threading.Event()
        with module.locked(module.DEFAULT_PROFILE_FILE):
            thread = threading.Thread(
                target=lambda: (
                    module.ensure_harness_session("codex", False), done.set()))
            thread.start()
            self.assertFalse(done.wait(0.5))
            # A user choice that lands while login is preparing its default.
            # Write under the lock already held by this test; the public
            # setter would correctly wait for the same lock.
            module._set_default_profile("triage")
        thread.join(5)
        self.assertTrue(done.is_set(), "the login worker never finished")
        self.assertEqual(module.default_profile(module.read_profiles()), "triage")

    def test_no_resolver_retains_the_login_worker(self):
        module = self.daemon(AGENT_BOX_PROFILE_BIN="")
        module.ensure_harness_session("claude", True)
        self.assertIsNone(self.read_sessions()["claude"]["profile"])
        self.assertEqual(module.default_profile(module.read_profiles()), "")


class ProfilePanel(ProfileFixture):
    """What the panel shows."""

    # --- reading -----------------------------------------------------

    def test_a_profile_is_read_through_the_env_stores_own_parser(self):
        """A SYSTEM_PROMPT spans lines for the same reason a PEM does
        (issue #212), so the panel must not parse the file itself."""
        self.write_profile("triage",
                           'HARNESS=claude\nMODEL=sonnet\n'
                           'SYSTEM_PROMPT="Triage only.\nDo not fix."\n')
        module = self.daemon()
        profiles = module.read_profiles()
        self.assertEqual(sorted(profiles), ["triage"])
        reserved = profiles["triage"]["reserved"]
        self.assertEqual(reserved["MODEL"], "sonnet")
        self.assertEqual(reserved["SYSTEM_PROMPT"], "Triage only.\nDo not fix.")

    def test_a_name_that_is_not_a_profile_name_is_not_listed(self):
        """The name is a path component, so the directory is filtered on
        the way OUT as well as on the way in."""
        self.write_profile("ok", "HARNESS=claude\n")
        with open(os.path.join(self.profiles, "not a profile.env"), "w") as fh:
            fh.write("HARNESS=claude\n")
        with open(os.path.join(self.profiles, "README"), "w") as fh:
            fh.write("ignored\n")
        self.assertEqual(sorted(self.daemon().read_profiles()), ["ok"])

    def test_a_missing_profiles_directory_is_empty_not_an_error(self):
        """A box where nobody has made a profile still renders a page."""
        module = self.daemon(AGENT_BOX_SETTINGS_ENV_FILE=os.path.join(
            self.tmp.name, "nowhere", "env"))
        self.assertEqual(module.read_profiles(), {})

    # --- rendering ---------------------------------------------------

    def test_the_panel_lists_env_key_names_and_never_a_value(self):
        """The rule that matters most here: a profile is exactly where a
        token ends up, and a leak would be silent."""
        self.write_profile("triage",
                           "HARNESS=claude\nGH_TOKEN=ghp_supersecret\n")
        module = self.daemon()
        html = module.render_profiles(module.read_profiles())
        self.assertIn("GH_TOKEN", html)
        self.assertNotIn("ghp_supersecret", html)

    def test_the_session_row_picker_asks_rather_than_defaulting(self):
        """The picker is the row's ONLY control now (issue #493), so it can
        no longer lead with a "no profile" value: there is no assistant
        <select> beside it to fall through to, and no box-wide default
        assistant behind that. It asks instead, and offers `shell` as the
        one entry that is not a profile file."""
        self.write_profile("triage", "HARNESS=claude\n")
        module = self.daemon()
        options = module.render_profile_options(module.read_profiles())
        self.assertTrue(options.startswith('<option value="" disabled selected>'))
        self.assertIn("Choose a profile", options)
        self.assertIn('<option value="triage">triage (claude)</option>', options)
        # `shell` is offered, and never as a profile file.
        self.assertIn('<option value=":shell">', options)
        # Nothing posts an empty profile any more.
        self.assertNotIn('<option value="">', options)

    def test_the_default_profile_is_preselected(self):
        """Issue #753: the one exception to asking. A pointer at a profile
        that no longer exists reads as no default, so the picker asks."""
        self.write_profile("triage", "HARNESS=claude\n")
        self.write_profile("review", "HARNESS=codex\n")
        with open(os.path.join(self.profiles, ".default"), "w") as handle:
            handle.write("triage\n")
        module = self.daemon()
        profiles = module.read_profiles()
        options = module.render_profile_options(profiles)
        self.assertIn('<option value="" disabled>Choose a profile</option>', options)
        self.assertIn('<option value="triage" selected>triage (claude), default</option>',
                      options)
        self.assertIn('<option value="review">review (codex)</option>', options)
        panel = module.render_profiles(profiles)
        self.assertEqual(panel.count('aria-pressed="true"'), 1)
        with open(os.path.join(self.profiles, ".default"), "w") as handle:
            handle.write("gone\n")
        options = module.render_profile_options(module.read_profiles())
        self.assertTrue(options.startswith('<option value="" disabled selected>'))
        self.assertNotIn(" selected>triage", options)

    def test_a_profile_may_be_named_shell_without_colliding(self):
        """A profile NAME of "shell" is legal - what #493 refuses is
        HARNESS=shell - so the pseudo-entry cannot use the bare word as its
        value. It uses ":shell", which PROFILE_NAME_RE can never match."""
        self.write_profile("shell", "HARNESS=claude\n")
        module = self.daemon()
        options = module.render_profile_options(module.read_profiles())
        self.assertIn('<option value="shell">shell (claude)</option>', options)
        self.assertIn('<option value=":shell">', options)
        self.assertFalse(module.PROFILE_NAME_RE.match(module.SHELL_PSEUDO_PROFILE))

    def test_a_session_started_from_a_profile_says_so(self):
        self.write_sessions({"main": {"agent": "claude", "profile": "triage"},
                             "other": {"agent": "codex"}})
        module = self.daemon()
        html = module.render_sessions()
        self.assertIn("prof-tag", html)
        self.assertIn(">triage<", html)
        # The tag is its own balanced fragment. It was once a
        # `</span><span…` splice appended to the harness name, correct only
        # while the caller wrapped that name in exactly one <span>.
        self.assertEqual(html.count("<span"), html.count("</span>"))

    def test_a_profile_name_is_escaped_into_the_page(self):
        """The name reaches an href-less attribute and a confirm() string,
        so it is data, not markup (the rule issue #277 states)."""
        self.write_profile("a-b_1", "HARNESS=claude\nMODEL=<script>\n")
        module = self.daemon()
        html = module.render_profiles(module.read_profiles())
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_the_summary_line_is_escaped_exactly_once(self):
        """Its parts are escaped as they go in, so escaping the join too
        turns "&" into visible entity text. The test above does not catch
        that on its own: the same value also reaches the edit form's value
        attribute, where it IS escaped once, so the assertion passes on
        that copy while the summary is wrong."""
        self.write_profile("p", "HARNESS=claude\nMODEL=a&b\n")
        module = self.daemon()
        html = module.render_profiles(module.read_profiles())
        # The summary is the <span class="meta"> in the row's <summary>.
        meta = html.split('<span class="meta">')[1].split("</span>")[0]
        self.assertIn("a&amp;b", meta)
        self.assertNotIn("&amp;amp;", meta)

    def test_no_resolver_means_no_picker_and_a_clear_refusal(self):
        """The settings unit is socket activated with stopIfChanged=false,
        so a daemon that survived an update can still be running on the
        environment it started with. Offering a picker that cannot work
        sends the operator hunting for a profile that is sitting right
        there in the list. The standalone servers remain usable because
        neither depends on profile resolution."""
        self.write_profile("triage", "HARNESS=claude\n")
        module = self.daemon(AGENT_BOX_PROFILE_BIN="")
        options = module.render_profile_options(module.read_profiles())
        self.assertNotIn("triage", options)
        self.assertIn('value=":claude-daemon"', options)
        self.assertIn('value=":codex-daemon"', options)
        self.assertIn('value=":shell"', options)

    # --- reasoning-level picker (issue #493's layout checklist) -----

    def test_the_reasoning_level_field_is_a_picker_not_free_text(self):
        """A blank value is "default" - a real, selectable option that
        means "no --effort of its own" - and is preselected when the
        profile carries none."""
        module = self.daemon()
        options = module.render_effort_options()
        self.assertIn('<option value="" selected>default</option>', options)
        for level in ("low", "medium", "high", "xhigh", "max"):
            self.assertIn(f'<option value="{level}">{level}</option>', options)

    def test_a_stored_effort_the_picker_does_not_know_survives_unselected(self):
        """A value written before the picker existed (or by
        agent-box-profile directly) must not vanish just because a save
        with nothing touched hits Save: showing "default" while the file
        still holds the old value would erase it on the next write."""
        module = self.daemon()
        options = module.render_effort_options("minimal")
        self.assertIn('<option value="minimal" selected>minimal</option>',
                     options)
        self.assertIn('<option value="">default</option>', options)
        self.assertNotIn('<option value="high" selected>', options)

    # --- model suggestions (issue #493) ------------------------------

    def test_the_model_field_is_an_open_picker_not_a_closed_one(self):
        """Free text over a popup, never a <select>: a model ID this box
        has never heard of has to stay typeable, and a profile already
        naming one has to survive a Save with nothing touched - the same
        rule render_effort_options() keeps one control along.

        And the popup is the page's OWN (.combo/.ac, the control the
        working-directory field already uses), not a <datalist> - the
        browser draws that one itself and no palette of ours reaches
        inside it."""
        module = self.daemon(
            AGENT_BOX_CONNECT_BINS="claude=" + self.harness_stub(
                "claude", CLAUDE_HELP))
        self.write_profile("deep", 'HARNESS=claude\nMODEL=opus\n')
        row = self.in_fixture(module.render_profiles, module.read_profiles())
        self.assertIn('<input type="text" name="MODEL" value="opus" ', row)
        self.assertIn("data-model-input", row)
        self.assertIn('<span class="combo">', row)
        self.assertIn('<ul class="ac" hidden></ul>', row)
        self.assertNotIn("datalist", row)
        self.assertNotIn("list=", row)

    def test_model_suggestions_are_read_off_the_harnesss_own_help(self):
        """The aliases are inspected, not written down: a box learns a new
        one the day its harness updates, and there is no table here to go
        stale behind the model IDs it would otherwise name."""
        module = self.daemon(
            AGENT_BOX_CONNECT_BINS="claude=" + self.harness_stub(
                "claude", CLAUDE_HELP))
        blob = self.in_fixture(module.render_model_hints,
                               module.read_profiles())
        self.assertIn('<script type="application/json" id="model-hints">',
                      blob)
        self.assertEqual(
            json.loads(blob.split(">", 1)[1].rsplit("<", 1)[0])["claude"],
            ["fable", "opus", "sonnet", "claude-fable-5"])

    def test_the_hints_blob_cannot_close_the_script_that_carries_it(self):
        """A saved profile's MODEL is operator text, and it rides into the
        page inside a <script>. The HTML parser looks for "</script" there
        and nothing else, so "<" is the whole of what has to go - and it
        has to go as a JSON escape, because the client parses this as JSON
        and html.escape() would hand it "&quot;" where it wants a quote."""
        module = self.daemon()
        self.write_profile(
            "sneaky", 'HARNESS=claude\nMODEL="</script><b>x"\n')
        blob = self.in_fixture(module.render_model_hints,
                               module.read_profiles())
        self.assertNotIn("</script><b>", blob)
        self.assertIn("\\u003c", blob)
        body = blob.split(">", 1)[1].rsplit("<", 1)[0]
        self.assertEqual(json.loads(body)["claude"], ["</script><b>x"])

    def test_only_the_model_options_own_block_is_harvested(self):
        """Other options quote values too. Harvesting the whole help would
        offer --fallback-model's example and --sandbox's modes as models,
        which is a suggestion that starts nothing."""
        module = self.daemon(
            AGENT_BOX_CONNECT_BINS="claude=" + self.harness_stub(
                "claude", CLAUDE_HELP))
        lists = self.in_fixture(module.render_model_hints, module.read_profiles())
        self.assertNotIn("nope-not-a-model", lists)
        self.assertNotIn("read-only", lists)

    def test_an_apostrophe_in_the_prose_does_not_pair_with_a_quote(self):
        """"a model's full name" sits between two examples, so a naive
        scan pairs that apostrophe with the opening quote of the next one
        and swallows both. The name charset is what stops it."""
        module = self.daemon(
            AGENT_BOX_CONNECT_BINS="claude=" + self.harness_stub(
                "claude", CLAUDE_HELP))
        binary = module.CONNECT_BINS["claude"]
        names = module.harness_model_aliases(
            binary, module.binary_stamp(binary))
        self.assertEqual(names, ("fable", "opus", "sonnet", "claude-fable-5"))

    def test_a_model_option_that_ends_the_help_cannot_run_away(self):
        """With no next option to stop at, the block runs to the end of
        the page - so the ceiling is what stops a help footer's quoted
        prose from arriving as a dozen more models."""
        tail = "  --model <M>  Try 'a1'.\n" + "".join(
            "  see 'x%d' below.\n" % i for i in range(30))
        module = self.daemon(
            AGENT_BOX_CONNECT_BINS="claude=" + self.harness_stub(
                "claude", tail))
        binary = module.CONNECT_BINS["claude"]
        names = module.harness_model_aliases(
            binary, module.binary_stamp(binary))
        self.assertEqual(names[0], "a1")
        self.assertEqual(len(names), module._MODEL_HINT_MAX)

    def test_a_harness_that_could_not_be_asked_is_asked_again(self):
        """A probe that FAILED is not a fact about the harness. Pinning it
        under the binary's own stamp - which never moves for an unchanged
        binary - would leave a box that timed out once offering nothing
        until the daemon restarted, with --help working the whole time."""
        stub = os.path.join(self.tmp.name, "flaky-stub")
        working = "#!/bin/sh\necho \"  --model <M>  e.g. 'opus'.\"\n"
        # Padded to the same byte count, so binary_stamp() cannot tell the
        # two apart and the cache key is genuinely unchanged.
        broken = "#!/bin/sh\nexit 1\n#"
        broken += "-" * (len(working) - len(broken) - 1) + "\n"
        self.assertEqual(len(broken), len(working))
        with open(stub, "w") as handle:
            handle.write(broken)
        os.chmod(stub, 0o755)
        module = self.daemon(AGENT_BOX_CONNECT_BINS="claude=" + stub)
        stamp = module.binary_stamp(stub)
        self.assertEqual(module.harness_model_aliases(stub, stamp), ())
        with open(stub, "w") as handle:
            handle.write(working)
        os.utime(stub, ns=(stamp[0], stamp[0]))       # and the same mtime
        self.assertEqual(module.binary_stamp(stub), stamp)
        # Still inside the retry window: held, so a CLI that always fails
        # is not re-forked on every render of a per-second live feed.
        self.assertEqual(module.harness_model_aliases(stub, stamp), ())
        module._MODEL_ALIAS_RETRY = 0.0
        module._model_alias_cache.clear()
        self.assertEqual(module.harness_model_aliases(stub, stamp), ("opus",))

    def test_an_answer_of_none_is_kept_and_a_non_answer_is_not(self):
        """() and None are different things: a CLI that ran and named no
        model is answered from cache forever, a CLI that could not be run
        is asked again."""
        module = self.daemon()
        quiet = self.harness_stub("quiet", CODEX_HELP)
        self.assertEqual(module.probe_model_aliases(quiet), ())
        silent = os.path.join(self.tmp.name, "silent-stub")
        with open(silent, "w") as handle:
            handle.write("#!/bin/sh\nexit 0\n")
        os.chmod(silent, 0o755)
        self.assertIsNone(module.probe_model_aliases(silent))
        self.assertIsNone(module.probe_model_aliases(
            os.path.join(self.tmp.name, "not-a-file")))

    def test_a_harness_that_documents_no_models_offers_none_of_ours(self):
        """codex's --model says only "Model the agent should use". It gets
        an empty list rather than a guessed one: a wrong suggestion here
        outlives every box we ship it to."""
        module = self.daemon(
            AGENT_BOX_CONNECT_BINS="codex=" + self.harness_stub(
                "codex", CODEX_HELP))
        profiles = module.read_profiles()
        self.assertEqual(
            self.in_fixture(module.model_hints, "codex", profiles), ())
        self.assertNotIn(
            "codex", self.in_fixture(module.render_model_hints, profiles))

    def codex_catalog_stub(self, catalog):
        """A codex that answers `debug models` with CATALOG and `--help`
        with CODEX_HELP, as codex-cli 0.165 does."""
        path = os.path.join(self.tmp.name, "codex-catalog-stub")
        with open(path, "w") as handle:
            handle.write(self.codex_catalog_text(catalog))
        os.chmod(path, 0o755)
        return path

    def codex_catalog_text(self, catalog):
        return ("#!/bin/sh\n"
                "if [ \"$1 $2\" = 'debug models' ]; then\n"
                "cat <<'AGENTBOXCATALOG'\n" + catalog
                + "\nAGENTBOXCATALOG\nexit 0\nfi\n"
                "cat <<'AGENTBOXHELP'\n" + CODEX_HELP + "AGENTBOXHELP\n")

    def test_codex_models_are_read_off_its_own_catalog(self):
        """codex's --help names no model, but `codex debug models` prints
        the catalog its own /model picker reads. The listed slugs are
        offered in codex's priority order; a hidden entry and a slug no
        model field could hold are not."""
        catalog = json.dumps({"models": [
            {"slug": "gpt-b", "visibility": "list", "priority": 2},
            {"slug": "internal-review", "visibility": "hide", "priority": 0},
            {"slug": "gpt-a", "visibility": "list", "priority": 1},
            {"slug": "bad slug", "visibility": "list", "priority": 3},
            {"slug": "gpt-c", "visibility": "list"},
        ]})
        module = self.daemon(
            AGENT_BOX_CONNECT_BINS="codex=" + self.codex_catalog_stub(catalog))
        self.write_profile("fast", 'HARNESS=codex\nMODEL=gpt-old\n')
        self.assertEqual(
            self.in_fixture(module.model_hints, "codex",
                            module.read_profiles()),
            ("gpt-a", "gpt-b", "gpt-c", "gpt-old"))

    def test_a_codex_without_a_catalog_falls_back_to_its_help(self):
        """An older codex has no `debug models`; a broken catalog is no
        better. Either way the help page is still asked, and what it says
        (nothing, for codex) is the answer."""
        module = self.daemon()
        old = os.path.join(self.tmp.name, "old-codex-stub")
        with open(old, "w") as handle:
            handle.write("#!/bin/sh\n[ \"$1\" = debug ] && exit 2\n"
                         "cat <<'AGENTBOXHELP'\n" + CODEX_HELP
                         + "AGENTBOXHELP\n")
        os.chmod(old, 0o755)
        self.assertEqual(module.probe_codex_catalog(old), ())
        self.assertEqual(module.probe_model_aliases(old, "codex"), ())

    def test_a_failed_codex_catalog_with_no_model_option_is_retryable(self):
        """Help text without any `--model` option is not a final answer
        either while the catalog could not be asked."""
        module = self.daemon()
        odd = os.path.join(self.tmp.name, "odd-codex-stub")
        with open(odd, "w") as handle:
            handle.write("#!/bin/sh\n"
                         "[ \"$1 $2\" = 'debug models' ] && "
                         "{ echo 'not json'; exit 0; }\n"
                         "echo 'usage: codex [--version]'\n")
        os.chmod(odd, 0o755)
        self.assertIsNone(module.probe_model_aliases(odd, "codex"))
        self.assertEqual(module.probe_model_aliases(odd, "claude"), ())

    def test_a_codex_catalog_that_failed_is_asked_again(self):
        """A catalog probe that could not answer, with a help page that
        names nothing, must not be cached as an empty list under the
        binary's unchanged stamp: it is retried after the retry window,
        while an old codex's definitive "no catalog" is kept."""
        module = self.daemon()
        flaky = self.codex_catalog_stub("not json")
        self.assertIsNone(module.probe_codex_catalog(flaky))
        self.assertIsNone(module.probe_model_aliases(flaky, "codex"))
        stamp = module.binary_stamp(flaky)
        self.assertEqual(
            module.harness_model_aliases(flaky, stamp, "codex"), ())
        with open(flaky, "w") as handle:
            handle.write(self.codex_catalog_text(
                json.dumps({"models": [
                    {"slug": "gpt-a", "visibility": "list", "priority": 1}
                ]})))
        os.utime(flaky, ns=(stamp[0], stamp[0]))
        self.assertEqual(
            module.harness_model_aliases(flaky, stamp, "codex"), ())
        module._MODEL_ALIAS_RETRY = 0.0
        module._model_alias_cache.clear()
        self.assertEqual(
            module.harness_model_aliases(flaky, stamp, "codex"), ("gpt-a",))

    def test_only_codex_is_asked_for_a_catalog(self):
        """`debug models` is codex's subcommand. Another CLI could read it
        as a prompt, so a claude probe never sends it."""
        log = os.path.join(self.tmp.name, "argv.log")
        path = os.path.join(self.tmp.name, "claude-argv-stub")
        with open(path, "w") as handle:
            handle.write("#!/bin/sh\necho \"$*\" >> '%s'\n"
                         "echo \"  --model <M>  e.g. 'opus'.\"\n" % log)
        os.chmod(path, 0o755)
        module = self.daemon()
        self.assertEqual(module.probe_model_aliases(path, "claude"),
                         ("opus",))
        with open(log) as handle:
            self.assertEqual(handle.read(), "--help\n")

    def test_a_model_already_in_use_is_offered_for_its_own_harness(self):
        """The second source, and the only one a harness with a silent
        --help has: what this box's own profiles already name. It is
        offered under that harness and no other."""
        module = self.daemon(
            AGENT_BOX_CONNECT_BINS="codex=" + self.harness_stub(
                "codex", CODEX_HELP))
        self.write_profile("fast", 'HARNESS=codex\nMODEL=gpt-5.1-codex-max\n')
        self.write_profile("deep", 'HARNESS=claude\nMODEL=opus\n')
        profiles = module.read_profiles()
        self.assertEqual(self.in_fixture(module.model_hints, "codex", profiles),
                         ("gpt-5.1-codex-max",))
        self.assertNotIn(
            "gpt-5.1-codex-max",
            self.in_fixture(module.model_hints, "claude", profiles))

    def test_the_new_profile_row_carries_the_popup_and_no_stale_list(self):
        """Nothing is preselected in that row's assistant picker (#493
        removed the box default), so the server cannot know which list
        applies. settings.js follows the picker instead; until it does,
        the field is the free text it always was."""
        module = self.daemon(
            AGENT_BOX_CONNECT_BINS="claude=" + self.harness_stub(
                "claude", CLAUDE_HELP))
        pane = module.PROFILES_SECTION_TPL.format(
            base="/x", harnesses="", effort="", profiles="", new_secrets="",
            kv_dialog="",
            modelhints=self.in_fixture(module.render_model_hints,
                                       module.read_profiles()))
        tag = re.search(r'<input[^>]*name="MODEL"[^>]*>', pane).group(0)
        self.assertIn("data-model-input", tag)
        self.assertNotIn("list=", tag)
        self.assertIn('<ul class="ac" hidden></ul>', pane)

    def test_a_probe_that_cannot_answer_costs_a_suggestion_not_the_field(self):
        """A harness the box has not installed yet is probed no more than
        its connection card is, and a CLI whose --help fails is the same
        answer as one with nothing to say. Either way the field stays what
        it already was - free text - so nothing here can cost a save."""
        broken = os.path.join(self.tmp.name, "broken-stub")
        with open(broken, "w") as handle:
            handle.write("#!/bin/sh\nexit 1\n")
        os.chmod(broken, 0o755)
        module = self.daemon(AGENT_BOX_CONNECT_BINS="claude=" + broken)
        self.write_profile("deep", 'HARNESS=claude\n')
        profiles = module.read_profiles()
        self.assertEqual(
            self.in_fixture(module.render_model_hints, profiles), "")
        row = self.in_fixture(module.render_profiles, profiles)
        self.assertIn('name="MODEL"', row)
        self.assertEqual(
            self.in_fixture(module.model_hints, "claude", profiles), ())


class ProfileRoutes(ProfileFixture):
    """The four POST verbs, driven over HTTP against the real handler.

    Rendering tests can be run on functions; these cannot: what is being
    pinned is what the handler WRITES, and the interesting failures live
    between the form and the file.
    """

    def serve(self, **extra):
        module = self.daemon(**extra)
        module.capacity_live = lambda: set()
        module.capacity_limit = lambda: 100
        self.module = module
        server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), module.Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return module, "http://127.0.0.1:%d/settings" % server.server_address[1]

    def post(self, base, path, **fields):
        """POST a form; return (status, body) WITHOUT following the
        redirect — the redirect target is the whole answer for a verb
        that succeeded."""
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None
        request = urllib.request.Request(
            base + path,
            data=urllib.parse.urlencode(fields).encode(), method="POST")
        try:
            response = urllib.request.build_opener(NoRedirect).open(request)
            return response.status, response.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode()

    def profile_text(self, name):
        path = os.path.join(self.profiles, name + ".env")
        return open(path).read() if os.path.exists(path) else None

    def test_saving_a_profile_writes_only_the_fields_that_were_filled_in(self):
        """A blank field CLEARS its key rather than storing "". An empty
        MODEL present in the file resolves to `--model ''`, which starts
        nothing — so the form is the whole truth about a profile."""
        _, base = self.serve()
        status, _ = self.post(base, "/profiles/set", name="review",
                              HARNESS="claude", MODEL="opus", EFFORT="",
                              SYSTEM_PROMPT="Review only.")
        self.assertEqual(status, 303)
        text = self.profile_text("review")
        self.assertIn("HARNESS=claude", text)
        self.assertIn("MODEL=opus", text)
        self.assertNotIn("EFFORT=", text)
        # Re-saving with the field blank drops it, rather than leaving the
        # value the form was showing a moment ago.
        self.post(base, "/profiles/set", name="review", HARNESS="claude",
                  MODEL="", EFFORT="", SYSTEM_PROMPT="")
        text = self.profile_text("review")
        self.assertNotIn("MODEL=", text)
        self.assertNotIn("Review only.", text)

    def default_pointer(self):
        path = os.path.join(self.profiles, ".default")
        return open(path).read().strip() if os.path.exists(path) else None

    def test_the_default_is_set_moved_cleared_and_dropped_with_its_profile(self):
        """Issue #753: at most one default, and deleting it leaves none
        rather than promoting another profile."""
        self.write_profile("triage", "HARNESS=claude\n")
        self.write_profile("review", "HARNESS=codex\n")
        _, base = self.serve()
        status, _ = self.post(base, "/profiles/default", name="triage", on="1")
        self.assertEqual(status, 303)
        self.assertEqual(self.default_pointer(), "triage")
        self.post(base, "/profiles/default", name="review", on="1")
        self.assertEqual(self.default_pointer(), "review")
        # A stale tab still showing triage as the default must not clear
        # the default somebody has since moved to review.
        self.post(base, "/profiles/default", name="triage", on="0")
        self.assertEqual(self.default_pointer(), "review")
        self.post(base, "/profiles/default", name="review", on="0")
        self.assertIsNone(self.default_pointer())
        self.post(base, "/profiles/default", name="triage", on="1")
        self.post(base, "/profiles/delete", name="triage")
        self.assertIsNone(self.default_pointer())
        # Deleting a profile that is NOT the default leaves the default alone.
        self.post(base, "/profiles/default", name="review", on="1")
        self.write_profile("other", "HARNESS=claude\n")
        self.post(base, "/profiles/delete", name="other")
        self.assertEqual(self.default_pointer(), "review")

    def test_a_missing_profile_cannot_become_the_default(self):
        _, base = self.serve()
        status, _ = self.post(base, "/profiles/default", name="nosuch", on="1")
        self.assertEqual(status, 404)
        self.assertIsNone(self.default_pointer())

    def test_a_key_the_harness_cannot_use_is_reported_when_it_is_saved(self):
        """Not at the next session start, which is where the operator has
        stopped looking. The resolver has the last word on this, so the
        answer comes from it and not from a second copy here."""
        _, base = self.serve()
        status, body = self.post(base, "/profiles/set", name="cx",
                                 HARNESS="codex", MODEL="", EFFORT="",
                                 SYSTEM_PROMPT="be brief")
        self.assertEqual(status, 200)
        self.assertIn("codex takes no appended system prompt", body)

    def test_environment_keys_are_added_and_removed_one_at_a_time(self):
        """Dropping a key and setting it to "" are different states in the
        store, and only one of them is what "remove this" means."""
        _, base = self.serve()
        self.post(base, "/profiles/set", name="review", HARNESS="claude")
        self.post(base, "/profiles/setkey", name="review",
                  key="API_TOKEN", value="hunter2")
        self.assertIn("hunter2", self.profile_text("review"))
        page = urllib.request.urlopen(base + "/").read().decode()
        self.assertIn("API_TOKEN", page)
        self.assertNotIn("hunter2", page)
        self.post(base, "/profiles/delkey", name="review", key="API_TOKEN")
        self.assertNotIn("API_TOKEN", self.profile_text("review"))

    def test_a_starting_environment_setting_rides_in_on_the_same_save(self):
        """The "New profile" pane has no fold to add a setting to until
        the profile exists (issue #493), so one pair travels in on the
        same POST as the launch config, written in the SAME profile_write
        call rather than a second round trip through /profiles/setkey's
        must_exist gate."""
        _, base = self.serve()
        status, _ = self.post(base, "/profiles/set", name="fresh",
                              HARNESS="claude", key="API_TOKEN",
                              value="hunter2")
        self.assertEqual(status, 303)
        text = self.profile_text("fresh")
        self.assertIn("HARNESS=claude", text)
        self.assertIn("API_TOKEN=hunter2", text)

    def test_multiple_starting_settings_are_paired_and_saved_atomically(self):
        _, base = self.serve()
        status, _ = self.post(base, "/profiles/set", name="multiple",
                              HARNESS="claude", env_key_0="FIRST",
                              env_value_0="", env_key_2="SECOND",
                              env_value_2="second-value")
        self.assertEqual(status, 303)
        text = self.profile_text("multiple")
        self.assertIn("FIRST=", text)
        self.assertIn("SECOND=second-value", text)
        page = urllib.request.urlopen(base + "/").read().decode()
        self.assertNotIn("second-value", page)
        status, _ = self.post(base, "/profiles/set", name="invalid",
                              HARNESS="claude", env_key_0="GOOD",
                              env_value_0="value", env_key_1="MODEL",
                              env_value_1="bad")
        self.assertEqual(status, 400)
        self.assertIsNone(self.profile_text("invalid"))

    def test_starting_value_without_name_is_refused(self):
        _, base = self.serve()
        status, body = self.post(base, "/profiles/set", name="missing",
                                 HARNESS="claude", env_key_0="GOOD",
                                 env_value_0="one", env_value_1="orphan")
        self.assertEqual(status, 400)
        self.assertIn("Enter a name", body)
        self.assertIsNone(self.profile_text("missing"))

    def test_duplicate_starting_settings_are_refused(self):
        _, base = self.serve()
        status, body = self.post(base, "/profiles/set", name="duplicate",
                                 HARNESS="claude", env_key_0="TOKEN",
                                 env_value_0="one", env_key_1="TOKEN",
                                 env_value_1="two")
        self.assertEqual(status, 400)
        self.assertIn("different name", body)
        self.assertIsNone(self.profile_text("duplicate"))

    def test_a_blank_starting_setting_is_simply_skipped(self):
        """The ordinary case: most profiles start with no environment
        setting of their own, and a bare Save with the field left empty
        must not fail or write an empty key."""
        _, base = self.serve()
        status, _ = self.post(base, "/profiles/set", name="plain",
                              HARNESS="claude")
        self.assertEqual(status, 303)
        self.assertEqual(self.module.read_profiles()["plain"]["env"], [])

    def test_a_reserved_name_in_the_starting_setting_is_refused(self):
        """The same rule /profiles/setkey enforces: a reserved key is
        launch config, cleared by leaving that field blank instead."""
        _, base = self.serve()
        status, body = self.post(base, "/profiles/set", name="clash",
                                 HARNESS="claude", key="MODEL", value="x")
        self.assertEqual(status, 400)
        self.assertIn("Model is already a profile option", body)
        self.assertIsNone(self.profile_text("clash"))

    def test_an_invalid_starting_setting_name_is_refused(self):
        _, base = self.serve()
        status, body = self.post(base, "/profiles/set", name="badkey",
                                 HARNESS="claude", key="1bad", value="x")
        self.assertEqual(status, 400)
        self.assertIn("Invalid setting name", body)
        self.assertIsNone(self.profile_text("badkey"))

    def test_a_reserved_key_cannot_be_set_as_environment(self):
        """It is launch config, and it is cleared by saving the form with
        that field blank. Two doors onto one state, with no reason to
        prefer either, is how they drift apart."""
        _, base = self.serve()
        self.post(base, "/profiles/set", name="review", HARNESS="claude")
        status, body = self.post(base, "/profiles/setkey", name="review",
                                 key="HARNESS", value="codex")
        self.assertEqual(status, 400)
        self.assertIn("Assistant is already a profile option", body)
        self.assertNotIn("HARNESS, MODEL, EFFORT, SYSTEM_PROMPT", body)

    def test_a_name_that_is_not_a_profile_name_never_reaches_the_disk(self):
        """One file per profile, so the name is a path component."""
        _, base = self.serve()
        for name in ("../escape", "has space", ""):
            status, _ = self.post(base, "/profiles/set", name=name,
                                  HARNESS="claude")
            self.assertEqual(status, 400, name)
        self.assertEqual(os.listdir(self.profiles), [])

    def test_an_unknown_harness_is_refused(self):
        """A profile cannot select an assistant unavailable on this box."""
        _, base = self.serve()
        status, body = self.post(base, "/profiles/set", name="ok",
                                 HARNESS="nosuch")
        self.assertEqual(status, 400)
        self.assertIn("Unknown assistant", body)

    def test_an_unknown_verb_is_a_404_not_a_traceback(self):
        _, base = self.serve()
        status, _ = self.post(base, "/profiles/nope", name="ok")
        self.assertEqual(status, 404)

    def test_login_profile_can_launch_another_remote_session(self):
        module, base = self.serve()
        module.ensure_harness_session("claude", True)
        status, _ = self.post(base, "/sessions/add", back="settings",
                              profile="claude", cwd="~", prompt="")
        self.assertEqual(status, 303)
        sessions = self.read_sessions()
        self.assertEqual(len(sessions), 2)
        for session in sessions.values():
            self.assertEqual(session["profile"], "claude")
            self.assertEqual(session["agent"], "claude")
            self.assertTrue(session["remoteControl"])
            self.assertEqual(session["extraArgs"], [])
        module.ensure_harness_session("claude", True)
        self.assertEqual(self.read_sessions(), sessions)

    def test_claude_remote_control_server_is_an_explicit_pseudo_profile(self):
        module, base = self.serve()
        options = module.render_profile_options(module.read_profiles())
        self.assertIn('value=":claude-daemon"', options)
        status, _ = self.post(
            base, "/sessions/add", back="settings",
            profile=":claude-daemon", cwd="~", prompt="")
        self.assertEqual(status, 303)
        session = self.read_sessions()["claude"]
        self.assertEqual(session["agent"], "claude")
        self.assertIsNone(session["profile"])
        self.assertTrue(session["remoteControl"])
        self.assertTrue(session["remoteControlDaemon"])
        self.assertTrue(session["remoteControlServer"])

    def test_claude_remote_control_server_rejects_one_conversation_inputs(self):
        _, base = self.serve()
        for fields, message in [
                ({"prompt": "do one task"}, "cannot target one kickoff prompt"),
                ({"prompt": "", "whatsapp": "on"}, "WhatsApp cannot target")]:
            status, body = self.post(
                base, "/sessions/add", back="settings",
                profile=":claude-daemon", cwd="~", **fields)
            self.assertEqual(status, 400)
            self.assertIn(message, body)
        self.assertEqual(self.read_sessions(), {})

    def test_existing_claude_remote_control_server_rejects_whatsapp(self):
        self.write_sessions({
            "claude": {
                "agent": "claude",
                "remoteControl": True,
                "remoteControlServer": True,
            },
        })
        _, base = self.serve()
        status, body = self.post(
            base, "/sessions/whatsapp", name="claude", state="on")
        self.assertEqual(status, 400)
        self.assertIn("WhatsApp cannot target", body)
        self.assertFalse(self.read_sessions()["claude"].get("whatsapp", False))

    def test_adding_a_session_records_the_profile_name_not_just_its_args(self):
        """The load-bearing one. The spawn wrapper re-reads the NAME at
        every start to apply the profile's environment (#337), so a
        session created with the name dropped starts with the right flags
        and none of the environment — and nothing says so."""
        _, base = self.serve()
        self.write_profile("triage", "HARNESS=claude\nMODEL=sonnet\n")
        status, _ = self.post(base, "/sessions/add", back="settings",
                              agent="shell", profile="triage", cwd="~",
                              prompt="")
        self.assertEqual(status, 303)
        entries = list(self.read_sessions().values())
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["profile"], "triage")
        self.assertEqual(entries[0]["extraArgs"], ["--model", "sonnet"])

    def test_the_auto_name_comes_from_the_profile_not_the_harness(self):
        """Two profiles on the same harness ("triage" and "reviewer", both
        claude) used to both mint from "claude" ("claude", then "claude-2")
        — indistinguishable in the row, for the same reason issue #277
        named. The profile is the more specific worker identity, so it is
        the name gen_session_name mints from."""
        _, base = self.serve()
        self.write_profile("triage", "HARNESS=claude\n")
        self.write_profile("reviewer", "HARNESS=claude\n")
        self.post(base, "/sessions/add", back="settings",
                  profile="triage", cwd="~", prompt="")
        self.post(base, "/sessions/add", back="settings",
                  profile="reviewer", cwd="~", prompt="")
        self.assertEqual(set(self.read_sessions()), {"triage", "reviewer"})

    def test_the_profiles_harness_wins_over_the_select_beside_it(self):
        """A <select> always posts a value, so this form cannot tell
        "chose claude" from "left it alone" — and a rule that turned on a
        difference the page cannot see would be a guess. The CLI's
        `--profile P --harness H` is still the way to say the other thing."""
        _, base = self.serve()
        self.write_profile("triage", "HARNESS=claude\n")
        self.post(base, "/sessions/add", back="settings", agent="shell",
                  profile="triage", cwd="~", prompt="")
        self.assertEqual(list(self.read_sessions().values())[0]["agent"],
                         "claude")

    def test_a_profile_with_no_harness_is_refused(self):
        """There is nothing left to rescue it with. The row's assistant
        <select> used to be handed to the resolver as an override for
        exactly this case; with the select gone (issue #493) a profile that
        names no assistant is simply not startable, and the resolver is
        what says so."""
        _, base = self.serve()
        self.write_profile("modelonly", "MODEL=opus\n")
        status, _ = self.post(base, "/sessions/add", back="settings",
                              profile="modelonly", cwd="~", prompt="")
        self.assertEqual(status, 400)
        self.assertEqual(self.read_sessions(), {})

    def test_a_profile_that_names_a_harness_still_wins(self):
        """The override is passed ONLY when the profile names none, so the
        rule above it is unchanged."""
        _, base = self.serve()
        self.write_profile("triage", "HARNESS=claude\n")
        self.post(base, "/sessions/add", back="settings", agent="codex",
                  profile="triage", cwd="~", prompt="")
        self.assertEqual(list(self.read_sessions().values())[0]["agent"],
                         "claude")

    def test_removing_a_key_never_creates_a_profile(self):
        """update() writes the file whether or not the load found one, so
        this used to create an empty profile — header only, no harness —
        and then list it in the panel and offer it in the picker. A stale
        tab whose profile was deleted in another one reaches this path."""
        module, base = self.serve()
        self.post(base, "/profiles/delkey", name="ghost", key="SOME_KEY")
        self.assertIsNone(self.profile_text("ghost"))
        # No PROFILE is created. Taking the store's lock does leave its own
        # ghost.env.lock sidecar behind, which is why this asserts on what
        # the page can see rather than on the directory being empty:
        # read_profiles() reads *.env, so a stray lock file is not a profile.
        self.assertEqual(module.read_profiles(), {})
        self.assertEqual([f for f in os.listdir(self.profiles)
                          if f.endswith(".env")], [])

    def test_a_delete_landing_mid_write_does_not_resurrect_the_profile(self):
        """The existence check has to be INSIDE the lock. Outside it, a
        concurrent /profiles/delete lands between the check and the write,
        and the write recreates the profile that was just removed — with
        values from a form that may itself be stale.

        Forced, not hoped for: the store's lock is held here, the write is
        started on a thread and blocks on it, the profile is deleted, and
        only then is the lock released. That is exactly the interleaving,
        every run."""
        module = self.daemon()
        self.write_profile("triage", "HARNESS=claude\n")
        path = module.profile_path("triage")
        result = {}
        with module.locked(path):
            thread = threading.Thread(
                target=lambda: result.update(
                    written=module.profile_write(
                        "triage", [("TOKEN", "x")], must_exist=True)))
            thread.start()
            # The writer is now blocked on the lock we hold. Delete the file
            # under it — the unlink needs no lock of its own to reach the
            # filesystem, which is the whole point of the race.
            thread.join(0.3)
            self.assertTrue(thread.is_alive(),
                            "the write did not block on the lock, so this "
                            "test is not exercising the race it names")
            os.unlink(path)
        thread.join(5)
        self.assertFalse(thread.is_alive(), "the write never finished")
        self.assertIs(result.get("written"), False)
        self.assertFalse(os.path.exists(path),
                         "the write recreated a deleted profile")

    def test_adding_a_key_to_a_missing_profile_is_a_404(self):
        """Creating a profile is /profiles/set's job. This form only ever
        appears inside an existing profile's fold, so reaching it for one
        that is gone means the page is stale."""
        module, base = self.serve()
        status, body = self.post(base, "/profiles/setkey", name="ghost",
                                 key="TOKEN", value="x")
        self.assertEqual(status, 404)
        self.assertIn("No profile named", body)
        self.assertEqual(module.read_profiles(), {})
        self.assertEqual([f for f in os.listdir(self.profiles)
                          if f.endswith(".env")], [])

    def test_adding_a_session_with_no_profile_is_refused(self):
        """It used to fall through to the row's assistant <select>, and
        behind that to the box default. Both are gone (issue #493), so a
        post naming no profile has nothing left to mean - and the page says
        so rather than picking an assistant on the operator's behalf."""
        _, base = self.serve()
        status, body = self.post(base, "/sessions/add", back="settings",
                                 profile="", cwd="~", prompt="")
        self.assertEqual(status, 400)
        self.assertIn("Pick a profile", body)
        self.assertEqual(self.read_sessions(), {})

    def test_the_shell_pseudo_profile_starts_a_bare_shell(self):
        """The one picker entry that is not a profile file: it records no
        profile name, because there is none to re-read at the next spawn."""
        _, base = self.serve()
        self.post(base, "/sessions/add", back="settings", profile=":shell",
                  cwd="~", prompt="")
        entry = list(self.read_sessions().values())[0]
        self.assertEqual(entry["agent"], "shell")
        self.assertIsNone(entry["profile"])
        self.assertEqual(entry["extraArgs"], [])

    def test_a_resolver_that_prints_a_non_object_is_not_a_500(self):
        """json.loads takes any JSON value; .get() on a list is an
        AttributeError, which would be a traceback in the journal and a 500
        on the page instead of the answer this path is written to give."""
        with open(self.launch, "w") as handle:
            handle.write("#!%s\nprint('[]')\n" % sys.executable)
        os.chmod(self.launch, 0o755)
        _, base = self.serve()
        self.write_profile("triage", "HARNESS=claude\n")
        status, body = self.post(base, "/sessions/add", back="settings",
                                 agent="claude", profile="triage", cwd="~",
                                 prompt="")
        self.assertEqual(status, 400)
        self.assertIn("Could not load profile", body)
        # Issue #549: this used to render in the same green as "Session
        # added" — indistinguishable from a success at a glance.
        self.assertIn('data-kind="error"', body)
        self.assertIn('role="alert"', body)

    def test_a_box_with_no_resolver_says_so_rather_than_blaming_the_profile(self):
        """The two are fixed differently: one is a restart of this daemon,
        the other is a hunt for a profile that was deleted."""
        _, base = self.serve(AGENT_BOX_PROFILE_BIN="")
        self.write_profile("triage", "HARNESS=claude\n")
        status, body = self.post(base, "/sessions/add", back="settings",
                                 agent="claude", profile="triage", cwd="~",
                                 prompt="")
        self.assertEqual(status, 503)
        self.assertIn("Profiles are temporarily unavailable", body)
        self.assertNotIn("may have just been deleted", body)
        self.assertIn('data-kind="error"', body)
        self.assertEqual(self.read_sessions(), {})

    def test_deleting_a_profile_waits_for_a_write_in_flight(self):
        """Otherwise a save can read the file, the delete can unlink it,
        and the save can write it back — a profile the operator deleted,
        quietly recreated. Asserted by holding the store's own lock and
        watching the delete wait for it, rather than by reading the source
        for the word "locked"."""
        module = self.daemon()
        self.write_profile("triage", "HARNESS=claude\n")
        path = module.profile_path("triage")
        done = threading.Event()
        with module.locked(path):
            thread = threading.Thread(
                target=lambda: (module.profile_remove("triage"), done.set()))
            thread.start()
            # While the lock is held the delete cannot have happened. A
            # generous wait, because proving a negative on a thread that is
            # meant to be blocked is the one case where a sleep is the test.
            self.assertFalse(done.wait(0.5))
            self.assertTrue(os.path.exists(path))
        thread.join(5)
        self.assertTrue(done.is_set(), "the delete never completed")
        self.assertIsNone(self.profile_text("triage"))

    def test_a_profile_that_vanished_between_render_and_submit_is_an_error(self):
        """Not a session quietly started as something else."""
        _, base = self.serve()
        status, body = self.post(base, "/sessions/add", back="settings",
                                 agent="claude", profile="gone", cwd="~",
                                 prompt="")
        self.assertEqual(status, 400)
        self.assertIn("Could not load profile", body)
        self.assertIn('data-kind="error"', body)
        self.assertEqual(self.read_sessions(), {})

    def test_deleting_a_profile_leaves_running_sessions_alone(self):
        """They keep the arguments they were created with, which is what
        the banner promises and what the registry entry already holds."""
        _, base = self.serve()
        self.write_profile("triage", "HARNESS=claude\nMODEL=sonnet\n")
        self.post(base, "/sessions/add", back="settings", agent="claude",
                  profile="triage", cwd="~", prompt="")
        self.post(base, "/profiles/delete", name="triage")
        self.assertIsNone(self.profile_text("triage"))
        entry = list(self.read_sessions().values())[0]
        self.assertEqual(entry["profile"], "triage")
        self.assertEqual(entry["extraArgs"], ["--model", "sonnet"])
        # And the page still renders, naming the profile the session was
        # started as even though it is gone.
        page = urllib.request.urlopen(base + "/").read().decode()
        self.assertIn('<h2 id="profiles">Profiles<a class="heading-anchor"', page)
        self.assertNotIn("harness plus the model", page)
        self.assertIn("reasoning level", page)
        self.assertIn("prof-tag", page)


class ProfileSecrets(ProfileFixture):
    """A profile carries two kinds of value, and the page keeps them apart:
    harness environment (the assistant starts with it) and broker secrets
    (it never does). The cases here are the ones that go wrong silently:
    a name in both lists (env-exec strips every broker name, so the harness
    setting would never arrive), a value in a process argv, a value in the
    page, and a box with no broker drawing a form that cannot work."""

    SECRET = "sk-canary-0123456789"

    # The HTTP helpers, without ProfileRoutes' own tests running a second
    # time under this class.
    serve = ProfileRoutes.serve
    post = ProfileRoutes.post
    profile_text = ProfileRoutes.profile_text

    def secret_daemon(self, **extra):
        state = os.path.join(self.tmp.name, "secret-state.json")
        self.secret_log = os.path.join(self.tmp.name, "secret-argv.log")
        stub = os.path.join(self.tmp.name, "fake-secret")
        with open(stub, "w") as handle:
            handle.write(FAKE_SECRET % {"python": sys.executable,
                                        "state": state, "log": self.secret_log})
        os.chmod(stub, 0o755)
        extra.setdefault("AGENT_BOX_SECRET_BIN", stub)
        extra.setdefault("AGENT_BOX_SECRET_SOCKET",
                         os.path.join(self.tmp.name, "broker.sock"))
        return self.serve(**extra)

    def argv_log(self):
        return open(self.secret_log).read() if os.path.exists(self.secret_log) else ""

    def row(self, module):
        return module.render_profiles(
            module.read_profiles(),
            secrets=module.read_profile_secrets(module.read_profiles()))

    def test_a_row_shows_the_two_kinds_under_separate_headings(self):
        self.write_profile("triage", "HARNESS=claude\nANTHROPIC_BASE_URL=https://x\n")
        module, base = self.secret_daemon()
        self.post(base, "/profiles/setsecret", name="triage",
                  key="GH_TOKEN", value=self.SECRET)
        html = self.row(module)
        harness = html.index("Harness environment")
        secrets = html.index("Secrets for tools")
        self.assertLess(harness, secrets)
        self.assertLess(html.index("ANTHROPIC_BASE_URL"), secrets)
        self.assertGreater(html.index("GH_TOKEN"), secrets)
        self.assertIn("1 harness setting", html)
        self.assertIn("1 secret", html)

    def test_a_secret_goes_to_the_broker_on_stdin_and_never_into_the_page(self):
        self.write_profile("triage", "HARNESS=claude\n")
        module, base = self.secret_daemon()
        status, _ = self.post(base, "/profiles/setsecret", name="triage",
                              key="GH_TOKEN", value=self.SECRET + "\r\n")
        self.assertEqual(status, 303)
        state = json.load(open(os.path.join(self.tmp.name, "secret-state.json")))
        self.assertEqual(state["triage"]["GH_TOKEN"], self.SECRET + "\n")
        self.assertNotIn(self.SECRET, self.argv_log())
        self.assertIn("--stdin", self.argv_log())
        # Not in the harness's profile file, and not in the page.
        self.assertNotIn("GH_TOKEN", self.profile_text("triage"))
        self.assertNotIn(self.SECRET, self.row(module))

    def test_a_harness_setting_is_never_sent_to_the_broker(self):
        self.write_profile("triage", "HARNESS=claude\n")
        _, base = self.secret_daemon()
        status, _ = self.post(base, "/profiles/setkey", name="triage",
                              key="ANTHROPIC_API_KEY", value=self.SECRET)
        self.assertEqual(status, 303)
        self.assertIn("ANTHROPIC_API_KEY=", self.profile_text("triage"))
        # The broker was only ASKED (its names, to refuse a clash); nothing
        # was stored there, and the value never travelled in an argv.
        for verb in ('"set"', '"remove"'):
            self.assertNotIn(verb, self.argv_log())
        self.assertNotIn(self.SECRET, self.argv_log())

    def test_a_name_cannot_be_a_secret_and_a_harness_setting_at_once(self):
        self.write_profile("triage", "HARNESS=claude\nBASE_URL=https://x\n")
        _, base = self.secret_daemon()
        self.post(base, "/profiles/setsecret", name="triage",
                  key="GH_TOKEN", value=self.SECRET)
        # Harness setting named like a secret.
        status, body = self.post(base, "/profiles/setkey", name="triage",
                                 key="GH_TOKEN", value="plain")
        self.assertEqual(status, 400)
        self.assertIn("already a secret", body)
        self.assertNotIn("GH_TOKEN", self.profile_text("triage"))
        # The same through the profile form's extra rows.
        status, body = self.post(base, "/profiles/set", name="triage",
                                 HARNESS="claude", env_key_0="GH_TOKEN",
                                 env_value_0="plain")
        self.assertEqual(status, 400)
        self.assertNotIn("GH_TOKEN", self.profile_text("triage"))
        # Secret named like a harness setting.
        status, body = self.post(base, "/profiles/setsecret", name="triage",
                                 key="BASE_URL", value=self.SECRET)
        self.assertEqual(status, 400)
        self.assertIn("already a harness setting", body)
        # Refused before the broker was asked to store anything.
        self.assertNotIn('"set"', "".join(
            line for line in self.argv_log().splitlines() if "BASE_URL" in line))

    def test_the_same_name_may_be_a_secret_in_one_profile_and_a_setting_in_another(self):
        self.write_profile("a", "HARNESS=claude\n")
        self.write_profile("b", "HARNESS=claude\n")
        _, base = self.secret_daemon()
        self.assertEqual(self.post(base, "/profiles/setsecret", name="a",
                                   key="TOKEN", value="1")[0], 303)
        self.assertEqual(self.post(base, "/profiles/setkey", name="b",
                                   key="TOKEN", value="2")[0], 303)

    def test_removing_a_secret_keeps_its_name_listed_as_reserved(self):
        self.write_profile("triage", "HARNESS=claude\n")
        module, base = self.secret_daemon()
        self.post(base, "/profiles/setsecret", name="triage", key="T", value="1")
        self.assertEqual(self.post(base, "/profiles/delsecret", name="triage",
                                   key="T")[0], 303)
        html = self.row(module)
        self.assertIn("removed; the name stays reserved", html)
        self.assertNotIn("0 secret", html)
        status, _ = self.post(base, "/profiles/setkey", name="triage",
                              key="T", value="plain")
        self.assertEqual(status, 400)

    def test_a_secret_may_be_named_like_a_launch_option(self):
        """MODEL is a profile launch option, not an environment name, and the
        broker accepts it as a secret name. The page must neither refuse to
        create it nor refuse to remove it once the list shows it."""
        self.write_profile("triage", "HARNESS=claude\nMODEL=opus\n")
        _, base = self.secret_daemon()
        self.assertEqual(self.post(base, "/profiles/setsecret", name="triage",
                                   key="MODEL", value="1")[0], 303)
        self.assertEqual(self.post(base, "/profiles/delsecret", name="triage",
                                   key="MODEL")[0], 303)
        # The harness option itself is untouched.
        self.assertIn("MODEL=opus", self.profile_text("triage"))
        status, body = self.post(base, "/profiles/setsecret", name="triage",
                                 key="1BAD", value="1")
        self.assertEqual(status, 400)
        self.assertIn("Invalid secret name", body)

    def test_the_clash_message_does_not_offer_a_recovery_that_cannot_work(self):
        self.write_profile("triage", "HARNESS=claude\n")
        _, base = self.secret_daemon()
        self.post(base, "/profiles/setsecret", name="triage", key="T", value="1")
        _, body = self.post(base, "/profiles/setkey", name="triage",
                            key="T", value="plain")
        self.assertIn("Pick another name", body)
        self.assertNotIn("remove the secret first", body)

    def test_a_missing_profile_cannot_gain_a_secret(self):
        _, base = self.secret_daemon()
        status, _ = self.post(base, "/profiles/setsecret", name="nosuch",
                              key="T", value="1")
        self.assertEqual(status, 404)
        self.assertEqual(self.argv_log(), "")

    def test_a_new_profile_can_carry_harness_settings_and_secrets(self):
        module, base = self.secret_daemon()
        status, _ = self.post(
            base, "/profiles/set", name="fresh", HARNESS="claude",
            env_key_0="ANTHROPIC_BASE_URL", env_value_0="https://x",
            secret_key_0="GH_TOKEN", secret_value_0=self.SECRET,
            secret_key_1="NPM_TOKEN", secret_value_1="npm-" + self.SECRET)
        self.assertEqual(status, 303)
        self.assertIn("ANTHROPIC_BASE_URL=", self.profile_text("fresh"))
        self.assertNotIn("GH_TOKEN", self.profile_text("fresh"))
        state = json.load(open(os.path.join(self.tmp.name, "secret-state.json")))
        self.assertEqual(state["fresh"]["GH_TOKEN"], self.SECRET)
        self.assertEqual(state["fresh"]["NPM_TOKEN"], "npm-" + self.SECRET)
        self.assertNotIn(self.SECRET, self.argv_log())

    def test_a_bad_secret_row_saves_nothing_on_a_new_profile(self):
        _, base = self.secret_daemon()
        for fields in (
                {"secret_key_0": "1BAD", "secret_value_0": "v"},
                {"secret_key_0": "", "secret_value_0": "orphan"},
                {"secret_key_0": "A", "secret_value_0": "1",
                 "secret_key_1": "A", "secret_value_1": "2"},
                {"secret_key_0": "TOK", "secret_value_0": "1",
                 "env_key_0": "TOK", "env_value_0": "2"},
                {"secret_key_0": "OK", "secret_value_0": "1",
                 "secret_key_1": "EMPTY", "secret_value_1": ""},
                {"secret_key_0": "N" * 65, "secret_value_0": "1"},
                {"secret_key_0": "BIG", "secret_value_0": "x" * (32 * 1024 + 1)},
                {"secret_key_0": "NUL", "secret_value_0": "a\0b"}):
            status, _ = self.post(base, "/profiles/set", name="fresh",
                                  HARNESS="claude", **fields)
            self.assertEqual(status, 400, fields)
            self.assertIsNone(self.profile_text("fresh"), fields)

    def test_the_add_form_offers_secrets_only_with_a_broker(self):
        module, _ = self.secret_daemon()
        page = module.render_page()
        self.assertIn('data-kv-add="secret" data-kv-stage', page)
        bare = self.daemon(AGENT_BOX_SECRET_BIN="", AGENT_BOX_SECRET_SOCKET="")
        self.assertNotIn('data-kv-add="secret" data-kv-stage', bare.render_page())

    def test_values_are_added_and_edited_in_one_dialog(self):
        """GitHub's environment-secrets pattern: one Add button per section
        header, edit and delete beside each name, a popup for name and value."""
        self.write_profile("triage", "HARNESS=claude\nTOKEN=x\n")
        module, _ = self.secret_daemon()
        page = module.render_page()
        self.assertEqual(page.count('id="kv-dialog"'), 1)
        for kind in ("env", "secret"):
            self.assertIn('data-kv-add="%s" data-kv-profile="triage"' % kind, page)
        self.assertIn('data-kv-edit="env" data-kv-profile="triage" data-kv-key="TOKEN"', page)
        # No inline add forms are left beside the lists.
        self.assertNotIn(">Add setting<", page)

    def test_an_unknown_watch_status_is_not_shown_as_unused(self):
        self.write_profile("triage", "HARNESS=claude\n")
        module, _ = self.serve()
        html = module.render_profiles(module.read_profiles(),
                                      usage_unknown=True)
        self.assertIn("standing-watch use unavailable", html)
        self.assertIn("could not be checked", html)

    def test_a_box_without_a_broker_draws_no_secrets_half_and_refuses_one(self):
        self.write_profile("triage", "HARNESS=claude\nBASE_URL=https://x\n")
        module, base = self.serve()
        html = module.render_profiles(module.read_profiles(),
                                      secrets=module.read_profile_secrets(
                                          module.read_profiles()))
        self.assertIn("Harness environment", html)
        self.assertNotIn("Secrets for tools", html)
        status, body = self.post(base, "/profiles/setsecret", name="triage",
                                 key="T", value="1")
        self.assertEqual(status, 400)
        self.assertIn("no secret broker", body)
        # Harness settings still work without one.
        self.assertEqual(self.post(base, "/profiles/setkey", name="triage",
                                   key="OTHER", value="1")[0], 303)

    def test_a_broker_that_cannot_answer_does_not_block_harness_settings(self):
        self.write_profile("triage", "HARNESS=claude\n")
        _, base = self.secret_daemon(
            AGENT_BOX_SECRET_BIN=os.path.join(self.tmp.name, "nope"))
        self.assertEqual(self.post(base, "/profiles/setkey", name="triage",
                                   key="OTHER", value="1")[0], 303)
        self.assertEqual(self.post(base, "/profiles/setsecret", name="triage",
                                   key="T", value="1")[0], 400)


class ProfilesAreNotBuiltAroundABoxDefault(ProfileFixture):
    """Issue #493, bullets 2 and 3.

    A profile is a WORKER: a harness plus the model, effort and prompt that
    tell two workers on that harness apart. Two things follow, and both used
    to be false.

    `shell` is not one of those harnesses. It has no model, effort or system
    prompt to configure, so a profile built around it configures nothing --
    the resolver could only warn that all three were ignored. It stays a
    session KIND (`--harness shell` still works); it stops being a profile
    answer.

    And there is no "box default" harness to fall back to. A box now starts
    with no harness installed and installs them on demand, so the default
    named nothing anybody chose, and a profile resolving through it would
    quietly become a different worker the day the box's configuration
    changed. The picker's blank entry is now a prompt, not a value.
    """

    # Borrowed, not inherited: subclassing ProfileRoutes would re-run its
    # own two dozen tests under this class's name for two helpers.
    serve = ProfileRoutes.serve
    post = ProfileRoutes.post

    def test_shell_is_not_offered_as_a_profile_harness(self):
        _, base = self.serve()
        page = urllib.request.urlopen(base + "/").read().decode()
        editor = page.split('id="profile-editor"', 1)[1].split("</form>", 1)[0]
        self.assertIn('<option value="claude"', editor)
        self.assertNotIn('<option value="shell"', editor)

    def test_shell_is_refused_as_a_profile_harness(self):
        _, base = self.serve()
        status, body = self.post(base, "/profiles/set", name="sh",
                                 HARNESS="shell")
        self.assertEqual(status, 400)
        self.assertIn("Unknown assistant", body)
        self.assertEqual(os.listdir(self.profiles), [])

    def test_the_picker_offers_no_box_default_entry(self):
        _, base = self.serve()
        page = urllib.request.urlopen(base + "/").read().decode()
        self.assertNotIn("default assistant", page)
        # The blank entry survives as a PROMPT, and cannot be submitted.
        self.assertIn('<option value="" disabled', page)
        self.assertIn('name="HARNESS" aria-label="Assistant" required', page)

    def test_a_profile_with_no_harness_is_refused(self):
        """The form asks; the handler is what actually enforces it, because
        a POST does not have to come from the form."""
        _, base = self.serve()
        status, body = self.post(base, "/profiles/set", name="empty",
                                 MODEL="opus")
        self.assertEqual(status, 400)
        self.assertIn("Pick an assistant", body)
        self.assertEqual(os.listdir(self.profiles), [])


class TrailingNewlineIsNotAName(unittest.TestCase):
    """`$` also matches before a final newline, so `^...$` with re.match let
    "name\n" through. The validators end in \\Z; pin every one."""

    def test_validators_refuse_a_trailing_newline(self):
        mod = daemon_with(AGENT_BOX_SETTINGS_ENV_FILE=os.devnull,
                          AGENT_BOX_SESSIONS_FILE=os.devnull)
        for rx, ok in ((mod.PROFILE_NAME_RE, "a-b_1"), (mod.SESSION_RE, "a-b_1"),
                       (mod.SOURCE_RE, "github"), (mod.KEY_RE, "A_1"),
                       (mod.TOPIC_RE, "o/r"), (mod.CODEX_CLIENT_ID_RE, "id.1"),
                       (mod.UUID_RE, "0" * 8 + "-" + "0" * 4 + "-" + "0" * 4
                        + "-" + "0" * 4 + "-" + "0" * 12)):
            self.assertTrue(rx.match(ok), (rx.pattern, ok))
            self.assertFalse(rx.match(ok + "\n"), (rx.pattern, ok))


if __name__ == "__main__":
    unittest.main(verbosity=2)
